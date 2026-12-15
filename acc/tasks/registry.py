"""Task registry for ACC (ACC TASK 026, hardened per ACC TASK 028): persistent
tasks, strict state transitions, dependency enforcement, claim ownership, and
an append-only audit trail.

Authorization boundary (documented, not assumed):

- Local approval/claim records are INTENT AND BOOKKEEPING, not authenticated
  multi-user authorization. Any local process can write rows here; the value
  is an auditable decision trail, not access control.
- Creating, approving, or claiming a task NEVER launches an agent. This
  package contains no subprocess, bridge, or provider imports; execution is a
  separate, explicitly authorized step performed elsewhere.

Claim ownership (ACC TASK 028):

- A claim is identified by its token. Worker-controlled state changes
  (any transition out of RUNNING), completion, and normal claim release all
  require the ACTIVE claim token; missing, incorrect, released/stale, or
  unrelated tokens are rejected. A stale worker holding a token from a
  previous claim cannot modify a task that has since been re-claimed.
- ``claim_task`` requires the claiming agent to match ``assigned_agent`` when
  one is set.
- Manual crash recovery (``recover_abandoned_claim``) requires the operator to
  confirm the previous executor has stopped and to give a reason; it releases
  the old claim (invalidating its token) and returns the task to APPROVED so a
  NEW claim with a NEW token is required. There is no automatic claim
  expiration and no distributed lease.

State machine (fail closed; transitions not listed are invalid):

    CREATED           -> PLANNED | CANCELLED
    PLANNED           -> AWAITING_APPROVAL | CANCELLED
    AWAITING_APPROVAL -> (APPROVED only via approve_task | PLANNED only via
                          reject_task)
    APPROVED          -> (RUNNING only via claim_task) | CANCELLED
    RUNNING           -> AWAITING_REVIEW | COMPLETED | FAILED | CANCELLED
    AWAITING_REVIEW   -> (COMPLETED | REVISION_REQUIRED only via record_review)
    REVISION_REQUIRED -> PLANNED | CANCELLED
    FAILED            -> PLANNED | CANCELLED
    COMPLETED, CANCELLED -> terminal

Every lifecycle mutation (validation, dependency and claim checks, state
update, claim release, audit insertion) happens inside ONE BEGIN IMMEDIATE
transaction, so validation and update cannot race.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from typing import Optional

from acc.policy import (
    Sensitivity,
    contains_display_controls,
    scan_for_sensitive_data,
)
from acc.tasks.database import Database, _utc_now
from acc.tasks.errors import (
    TASK_APPROVAL_REQUIRED,
    TASK_CLAIM_CONFLICT,
    TASK_CLAIM_TOKEN_INVALID,
    TASK_DEPENDENCY_BLOCKED,
    TASK_INVALID_INPUT,
    TASK_INVALID_TRANSITION,
    TASK_NOT_FOUND,
    TASK_RECOVERY_REQUIRES_CONFIRMATION,
    TASK_REVIEW_REQUIRED,
    TASK_SECRET_DETECTED,
    TaskStoreError,
)

MAX_TEXT_LENGTH = 200
MAX_NOTE_LENGTH = 1000
# Matched with fullmatch: "$" alone would also accept a trailing newline.
_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")

PRIORITIES = ("low", "medium", "high", "critical")
SENSITIVITIES = tuple(item.value for item in Sensitivity)

STATUSES = (
    "CREATED",
    "PLANNED",
    "AWAITING_APPROVAL",
    "APPROVED",
    "RUNNING",
    "AWAITING_REVIEW",
    "REVISION_REQUIRED",
    "COMPLETED",
    "FAILED",
    "CANCELLED",
)

TRANSITIONS: dict = {
    "CREATED": {"PLANNED", "CANCELLED"},
    "PLANNED": {"AWAITING_APPROVAL", "CANCELLED"},
    "AWAITING_APPROVAL": set(),         # via approve_task / reject_task only
    "APPROVED": {"CANCELLED"},          # RUNNING only via claim_task
    "RUNNING": {"AWAITING_REVIEW", "COMPLETED", "FAILED", "CANCELLED"},
    "AWAITING_REVIEW": set(),           # via record_review only
    "REVISION_REQUIRED": {"PLANNED", "CANCELLED"},
    "COMPLETED": set(),
    "FAILED": {"PLANNED", "CANCELLED"},
    "CANCELLED": set(),
}

# Transitions that exist only through their dedicated audited operation
# (set_status refuses them). Used for display; not consulted by set_status.
GATED_TRANSITIONS: dict = {
    "AWAITING_APPROVAL": {"APPROVED": "approve", "PLANNED": "reject"},
    "APPROVED": {"RUNNING": "claim"},
    "RUNNING": {"APPROVED": "release, recover"},
    "AWAITING_REVIEW": {"COMPLETED": "review", "REVISION_REQUIRED": "review"},
}

_TERMINAL_STATUSES = ("COMPLETED", "CANCELLED")

_SQL_INSERT_TASK = (
    "INSERT INTO tasks (task_id, title, project_id, assigned_agent, priority,"
    " sensitivity, parent_task_id, status, review_required, created_at,"
    " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'CREATED', ?, ?, ?)"
)
_SQL_GET_TASK = "SELECT * FROM tasks WHERE task_id = ?"
_SQL_INSERT_DEPENDENCY = (
    "INSERT INTO task_dependencies (task_id, depends_on_task_id, created_at)"
    " VALUES (?, ?, ?)"
)
_SQL_INSERT_CLAIM = (
    "INSERT INTO task_claims (task_id, agent, claim_token, claimed_at,"
    " released_at) VALUES (?, ?, ?, ?, NULL)"
)
_SQL_SET_STATUS = (
    "UPDATE tasks SET status = ?, updated_at = ? WHERE task_id = ?"
)
_SQL_RELEASE_CLAIM = (
    "UPDATE task_claims SET released_at = ? WHERE task_id = ?"
    " AND released_at IS NULL"
)
_SQL_ACTIVE_CLAIM = (
    "SELECT claim_id, task_id, agent, claimed_at FROM"
    " task_claims WHERE task_id = ? AND released_at IS NULL"
)


def _validate_identifier(value, what: str, *, max_length: int = 128) -> str:
    if not isinstance(value, str) or not _ID_PATTERN.fullmatch(value):
        raise TaskStoreError(
            TASK_INVALID_INPUT,
            f"{what} must be 1-128 characters of letters, digits, '.', '_' "
            "or '-' starting with an alphanumeric character.",
            retryable=False,
        )
    if len(value) > max_length:
        raise TaskStoreError(
            TASK_INVALID_INPUT, f"{what} exceeds the length limit.",
            retryable=False,
        )
    return value


def _validate_text(value, what: str, *, max_length: int = MAX_TEXT_LENGTH,
                   allow_empty: bool = False, multiline: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        raise TaskStoreError(
            TASK_INVALID_INPUT, f"{what} must be a non-empty string.",
            retryable=False,
        )
    if len(value) > max_length:
        raise TaskStoreError(
            TASK_INVALID_INPUT, f"{what} exceeds the {max_length} character "
            "limit.",
            retryable=False,
        )
    # Stored text is printed by the CLI: refuse characters that could forge
    # lines, colors or reordering there. Notes may keep line breaks.
    if contains_display_controls(value, multiline=multiline):
        raise TaskStoreError(
            TASK_INVALID_INPUT,
            f"{what} must not contain control, line-separator or "
            "bidirectional-override characters.",
            retryable=False,
        )
    return value


def _validate_secret_free(*texts: Optional[str]) -> None:
    hits = scan_for_sensitive_data(*texts)
    if hits:
        # Fail closed: secret material never reaches the database. Labels are
        # echoed (they carry no secret content); the text itself is not.
        raise TaskStoreError(
            TASK_SECRET_DETECTED,
            "Secret material detected (" + ", ".join(hits) + "); the record "
            "was rejected and nothing was stored.",
            retryable=False,
        )


def _validate_actor(actor: Optional[str], what: str = "Actor") -> Optional[str]:
    """Validate a persisted actor identifier: bounded text, secret-free
    (TASK 030: every persisted textual field is validated)."""
    if actor is None:
        return None
    actor = _validate_text(actor, what, max_length=64, allow_empty=True)
    _validate_secret_free(actor)
    return actor


class TaskStore:
    """Persistent task registry with strict transitions and audit history."""

    def __init__(self, db_path=None, *, must_exist: bool = False) -> None:
        self.db = Database(db_path, must_exist=must_exist)

    def close(self) -> None:
        self.db.close()

    # -- creation ----------------------------------------------------------

    def create_task(
        self,
        task_id: str,
        title: str,
        project_id: str,
        *,
        assigned_agent: Optional[str] = None,
        priority: str = "medium",
        sensitivity: str = Sensitivity.PUBLIC.value,
        parent_task_id: Optional[str] = None,
        review_required: bool = False,
        actor: Optional[str] = None,
    ) -> dict:
        with self.db.transaction() as conn:
            self._insert_task(
                conn, task_id, title, project_id,
                assigned_agent=assigned_agent, priority=priority,
                sensitivity=sensitivity, parent_task_id=parent_task_id,
                review_required=review_required, actor=actor,
            )
        return self.get_task(task_id)

    def _insert_task(
        self,
        conn,
        task_id: str,
        title: str,
        project_id: str,
        *,
        assigned_agent: Optional[str] = None,
        priority: str = "medium",
        sensitivity: str = Sensitivity.PUBLIC.value,
        parent_task_id: Optional[str] = None,
        review_required: bool = False,
        actor: Optional[str] = None,
    ) -> None:
        """Validate and INSERT one task on an EXISTING transaction.

        Contains the same validation and audit event as ``create_task``; it
        opens no transaction of its own so an atomic batch (ACC TASK 056) can
        reuse it without duplicating security logic.
        """
        task_id = _validate_identifier(task_id, "Task ID")
        title = _validate_text(title, "Task title")
        project_id = _validate_identifier(
            project_id, "Project ID", max_length=128
        )
        # Identifiers are persisted text too: screen them like titles.
        _validate_secret_free(task_id, project_id)
        if assigned_agent is not None:
            assigned_agent = _validate_text(
                assigned_agent, "Assigned agent", max_length=64, allow_empty=True
            )
            _validate_secret_free(assigned_agent)
        if priority not in PRIORITIES:
            raise TaskStoreError(
                TASK_INVALID_INPUT,
                f"Priority must be one of {', '.join(PRIORITIES)}.",
                retryable=False,
            )
        if sensitivity not in SENSITIVITIES:
            raise TaskStoreError(
                TASK_INVALID_INPUT,
                f"Sensitivity must be one of {', '.join(SENSITIVITIES)}.",
                retryable=False,
            )
        if not isinstance(review_required, bool):
            raise TaskStoreError(
                TASK_INVALID_INPUT,
                "review_required must be exactly True or False.",
                retryable=False,
            )
        _validate_secret_free(title)
        actor = _validate_actor(actor)
        if parent_task_id is not None:
            parent_task_id = _validate_identifier(parent_task_id, "Parent task ID")
        if parent_task_id is not None and conn.execute(
            "SELECT 1 FROM tasks WHERE task_id = ?", (parent_task_id,)
        ).fetchone() is None:
            raise TaskStoreError(
                TASK_NOT_FOUND, "Parent task does not exist.", retryable=False
            )
        now = _utc_now()
        conn.execute(
            _SQL_INSERT_TASK,
            (
                task_id,
                title,
                project_id,
                assigned_agent,
                priority,
                sensitivity,
                parent_task_id,
                1 if review_required else 0,
                now,
                now,
            ),
        )
        self.db.record_event(
            "task_created",
            task_id=task_id,
            actor=actor,
            detail={"title_length": len(title), "priority": priority,
                    "sensitivity": sensitivity,
                    "review_required": review_required},
        )

    # -- queries -------------------------------------------------------------

    def get_task(self, task_id: str) -> Optional[dict]:
        return self.db.query_one(_SQL_GET_TASK, (task_id,))

    def list_tasks(
        self, *, project_id: Optional[str] = None, status: Optional[str] = None
    ) -> list:
        clauses, parameters = [], []
        if project_id is not None:
            clauses.append("project_id = ?")
            parameters.append(project_id)
        if status is not None:
            if status not in STATUSES:
                raise TaskStoreError(
                    TASK_INVALID_INPUT, "Unknown status filter.",
                    retryable=False,
                )
            clauses.append("status = ?")
            parameters.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return self.db.query_all(
            "SELECT * FROM tasks" + where + " ORDER BY created_at, task_id",
            tuple(parameters),
        )

    def get_dependencies(self, task_id: str) -> list:
        return self.db.query_all(
            "SELECT depends_on_task_id, created_at FROM task_dependencies"
            " WHERE task_id = ? ORDER BY created_at",
            (task_id,),
        )

    def get_active_claim(self, task_id: str) -> Optional[dict]:
        return self.db.query_one(_SQL_ACTIVE_CLAIM, (task_id,))

    def get_events(self, task_id: str) -> list:
        return self.db.query_all(
            "SELECT event_id, occurred_at, event_type, task_id, actor, detail"
            " FROM events WHERE task_id = ? ORDER BY event_id",
            (task_id,),
        )

    def add_dependency(self, task_id: str, depends_on_task_id: str) -> None:
        task_id = _validate_identifier(task_id, "Task ID")
        depends_on_task_id = _validate_identifier(
            depends_on_task_id, "Dependency task ID"
        )
        if task_id == depends_on_task_id:
            raise TaskStoreError(
                TASK_INVALID_INPUT, "A task cannot depend on itself.",
                retryable=False,
            )
        with self.db.transaction() as conn:
            self._insert_dependency(conn, task_id, depends_on_task_id)

    def _insert_dependency(self, conn, task_id: str,
                           depends_on_task_id: str) -> None:
        """Validate and INSERT one dependency edge on an EXISTING transaction.

        Same rules and audit event as ``add_dependency``; opens no transaction
        of its own so the atomic batch can reuse it (ACC TASK 056).
        """
        task_row = conn.execute(
            "SELECT status FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        if task_row is None:
            raise TaskStoreError(
                TASK_NOT_FOUND, "Task does not exist.", retryable=False
            )
        # Dependency mutations are only permitted while the task is
        # CREATED or PLANNED; once approval is pending or the task has
        # started/finished, the dependency graph is frozen (TASK 030).
        if task_row["status"] not in ("CREATED", "PLANNED"):
            raise TaskStoreError(
                TASK_INVALID_TRANSITION,
                "Dependency changes are only allowed while the task is "
                "CREATED or PLANNED.",
                retryable=False,
            )
        if conn.execute(
            "SELECT 1 FROM tasks WHERE task_id = ?", (depends_on_task_id,)
        ).fetchone() is None:
            raise TaskStoreError(
                TASK_NOT_FOUND, "Dependency task does not exist.",
                retryable=False,
            )
        if self._would_create_cycle(conn, task_id, depends_on_task_id):
            raise TaskStoreError(
                TASK_DEPENDENCY_BLOCKED,
                "Dependency would create a cycle.",
                retryable=False,
            )
        conn.execute(
            _SQL_INSERT_DEPENDENCY, (task_id, depends_on_task_id, _utc_now())
        )
        self.db.record_event(
            "dependency_added", task_id=task_id, actor=None,
            detail={"depends_on": depends_on_task_id},
        )

    def register_operational_plan(
        self,
        *,
        task_id: str,
        title: str,
        project_id: str,
        priority: str = "medium",
        sensitivity: str = "public",
        review_required: bool = False,
        actor: Optional[str] = None,
        dependencies: tuple = (),
        record_category: str = "decision",
        record_title: Optional[str] = None,
        record_body: dict = None,
        record_metadata: dict = None,
    ) -> dict:
        """Atomically register ONE operational task with its plan record.

        Persists, inside a SINGLE ``BEGIN IMMEDIATE`` transaction: the task,
        every dependency edge, the structured plan record, and the
        corresponding audit events. Any failure rolls back every insertion.

        Reuses ``_insert_task`` / ``_insert_dependency`` / ``prepare_record``
        so no validation or security logic is duplicated. Schema version, WAL
        journaling and FULL durability are untouched; no nested commits occur.
        """
        from acc.tasks.memory import _SQL_INSERT_RECORD, prepare_record

        deps = list(dict.fromkeys(dependencies))
        with self.db.transaction() as conn:
            self._insert_task(
                conn, task_id, title, project_id, priority=priority,
                sensitivity=sensitivity, review_required=review_required,
                actor=actor,
            )
            for dep in deps:
                # Validated inside this same transaction: existence, status
                # freeze, self-reference and cycle rules all apply.
                self._insert_dependency(conn, task_id, dep)
            row = prepare_record(
                record_category,
                record_title or ("Plan " + task_id),
                record_body if record_body is not None else {},
                project_id=project_id, task_id=task_id,
                metadata=record_metadata, actor=actor, conn=conn,
            )
            cursor = conn.execute(
                _SQL_INSERT_RECORD,
                (row["category"], row["title"], row["body"], row["metadata"],
                 row["project_id"], row["task_id"], row["created_at"]),
            )
            record_id = cursor.lastrowid
            self.db.record_event(
                "memory_recorded", task_id=task_id, actor=actor,
                detail={"record_id": record_id, "category": row["category"],
                        "title_length": len(row["title"])},
            )
        return {
            "task": self.get_task(task_id),
            "record_id": record_id,
            "dependencies": deps,
        }

    def _would_create_cycle(self, conn, task_id: str, depends_on: str) -> bool:
        seen = set()
        stack = [depends_on]
        while stack:
            current = stack.pop()
            if current == task_id:
                return True
            if current in seen:
                continue
            seen.add(current)
            rows = conn.execute(
                "SELECT depends_on_task_id FROM task_dependencies"
                " WHERE task_id = ?",
                (current,),
            ).fetchall()
            stack.extend(row["depends_on_task_id"] for row in rows)
        return False

    def _incomplete_dependencies(self, conn, task_id: str) -> list:
        rows = conn.execute(
            "SELECT d.depends_on_task_id AS dep, t.status AS status"
            " FROM task_dependencies d LEFT JOIN tasks t"
            " ON t.task_id = d.depends_on_task_id WHERE d.task_id = ?",
            (task_id,),
        ).fetchall()
        return [row["dep"] for row in rows if row["status"] != "COMPLETED"]

    # -- status transitions (claim-owned while RUNNING) ------------------------

    def set_status(self, task_id: str, new_status: str, *, actor: str,
                   claim_token: Optional[str] = None) -> dict:
        """Apply a status transition. Worker-controlled transitions (any
        transition out of RUNNING, including completion) require the ACTIVE
        claim token; orchestrator transitions (before RUNNING, and
        re-planning) do not. All validation and mutation happen inside one
        transaction."""
        if new_status not in STATUSES:
            raise TaskStoreError(
                TASK_INVALID_INPUT, "Unknown target status.", retryable=False
            )
        actor = _validate_actor(actor)
        with self.db.transaction() as conn:
            task = self.db.query_one(_SQL_GET_TASK, (task_id,))
            if task is None:
                raise TaskStoreError(
                    TASK_NOT_FOUND, "Task does not exist.", retryable=False
                )
            current = task["status"]
            if current in _TERMINAL_STATUSES:
                raise TaskStoreError(
                    TASK_INVALID_TRANSITION,
                    f"'{current}' is a terminal status; no transitions are "
                    "allowed.",
                    retryable=False,
                )
            # Gated transitions carry specific codes and are checked before
            # the generic table so callers know the required path.
            if current == "AWAITING_APPROVAL" and new_status == "APPROVED":
                raise TaskStoreError(
                    TASK_APPROVAL_REQUIRED,
                    "Approvals must be recorded via approve_task so the approval "
                    "event is captured.",
                    retryable=False,
                )
            if current == "AWAITING_REVIEW":
                raise TaskStoreError(
                    TASK_REVIEW_REQUIRED,
                    "Review outcomes must be recorded via record_review so the "
                    "review event is captured.",
                    retryable=False,
                )
            if current == "APPROVED" and new_status == "RUNNING":
                raise TaskStoreError(
                    TASK_CLAIM_CONFLICT,
                    "Execution claims must be acquired via claim_task so "
                    "duplicate and concurrent execution are prevented.",
                    retryable=False,
                )
            if new_status not in TRANSITIONS[current]:
                raise TaskStoreError(
                    TASK_INVALID_TRANSITION,
                    f"Transition {current} -> {new_status} is not allowed.",
                    retryable=False,
                )
            if current == "RUNNING":
                # Worker-controlled state change: the ACTIVE claim token is
                # required. A stale worker holding a released/rotated token
                # cannot modify a re-claimed task.
                self._require_active_claim_token(conn, task_id, claim_token)
            if new_status == "COMPLETED" and task["review_required"]:
                raise TaskStoreError(
                    TASK_REVIEW_REQUIRED,
                    "This task requires review; it must pass AWAITING_REVIEW and "
                    "receive an approved review event before completion.",
                    retryable=False,
                )
            if new_status == "RUNNING":
                blocked = self._incomplete_dependencies(conn, task_id)
                if blocked:
                    raise TaskStoreError(
                        TASK_DEPENDENCY_BLOCKED,
                        "Task cannot start while dependencies are incomplete: "
                        + ", ".join(blocked),
                        retryable=False,
                    )
            self._apply_status(conn, task_id, current, new_status, actor)
        return self.get_task(task_id)

    def _require_active_claim_token(self, conn, task_id: str,
                                    claim_token: Optional[str]) -> None:
        if not isinstance(claim_token, str) or not claim_token.strip():
            raise TaskStoreError(
                TASK_CLAIM_TOKEN_INVALID,
                "A valid non-empty claim token is required for worker-"
                "controlled state changes while the task is RUNNING.",
                retryable=False,
            )
        row = conn.execute(
            "SELECT claim_token FROM task_claims WHERE task_id = ?"
            " AND released_at IS NULL",
            (task_id,),
        ).fetchone()
        if row is None:
            raise TaskStoreError(
                TASK_CLAIM_TOKEN_INVALID,
                "Task has no active claim; token rejected.",
                retryable=False,
            )
        if not hmac.compare_digest(row["claim_token"], hashlib.sha256(claim_token.encode()).hexdigest()):
            raise TaskStoreError(
                TASK_CLAIM_TOKEN_INVALID,
                "Claim token does not match the active claim; rejected "
                "(stale, expired, or unrelated token).",
                retryable=False,
            )

    def _apply_status(self, conn, task_id: str, current: str, new_status: str,
                      actor: str) -> None:
        conn.execute(_SQL_SET_STATUS, (new_status, _utc_now(), task_id))
        self.db.record_event(
            "status_changed", task_id=task_id, actor=actor,
            detail={"from": current, "to": new_status},
        )
        # Leaving RUNNING for a terminal/failure state releases the active
        # claim in the SAME transaction so the task can be re-planned and
        # re-claimed. The claim is HELD through AWAITING_REVIEW (the work is
        # under review) and released by record_review.
        if current == "RUNNING" and new_status != "AWAITING_REVIEW":
            conn.execute(_SQL_RELEASE_CLAIM, (_utc_now(), task_id))

    # -- approval and review (separate, audited events; owner/reviewer actions) ----

    def approve_task(self, task_id: str, *, actor: str, note: str = "") -> dict:
        if not isinstance(actor, str) or not actor.strip():
            raise TaskStoreError(TASK_INVALID_INPUT, "An approver is required.")
        note = _validate_text(note, "Approval note", max_length=MAX_NOTE_LENGTH,
                              allow_empty=True, multiline=True)
        _validate_secret_free(note)
        actor = _validate_actor(actor)
        with self.db.transaction() as conn:
            task = self.db.query_one(_SQL_GET_TASK, (task_id,))
            if task is None:
                raise TaskStoreError(
                    TASK_NOT_FOUND, "Task does not exist.", retryable=False
                )
            if task["status"] != "AWAITING_APPROVAL":
                raise TaskStoreError(
                    TASK_INVALID_TRANSITION,
                    "Only tasks in AWAITING_APPROVAL can be approved.",
                    retryable=False,
                )
            assigned = task["assigned_agent"]
            if assigned and assigned.strip().casefold() == actor.strip().casefold():
                raise TaskStoreError(TASK_INVALID_INPUT, "An independent approver is required.")
            conn.execute(_SQL_SET_STATUS, ("APPROVED", _utc_now(), task_id))
            self.db.record_event(
                "approval_granted", task_id=task_id, actor=actor,
                detail={"note_length": len(note)},
            )
            self.db.record_event(
                "status_changed", task_id=task_id, actor=actor,
                detail={"from": "AWAITING_APPROVAL", "to": "APPROVED"},
            )
        return self.get_task(task_id)

    def reject_task(self, task_id: str, *, actor: str, reason: str) -> dict:
        """Record a negative approval decision: AWAITING_APPROVAL -> PLANNED.

        Same independence rule as approve_task (the assigned agent label
        cannot decide on its own task). The reason is required and screened;
        only its length is stored. From PLANNED the task can be revised and
        resubmitted, or cancelled through the normal transitions."""
        if not isinstance(actor, str) or not actor.strip():
            raise TaskStoreError(TASK_INVALID_INPUT, "An approver is required.")
        reason = _validate_text(reason, "Rejection reason",
                                max_length=MAX_NOTE_LENGTH, multiline=True)
        _validate_secret_free(reason)
        actor = _validate_actor(actor)
        with self.db.transaction() as conn:
            task = self.db.query_one(_SQL_GET_TASK, (task_id,))
            if task is None:
                raise TaskStoreError(
                    TASK_NOT_FOUND, "Task does not exist.", retryable=False
                )
            if task["status"] != "AWAITING_APPROVAL":
                raise TaskStoreError(
                    TASK_INVALID_TRANSITION,
                    "Only tasks in AWAITING_APPROVAL can be rejected.",
                    retryable=False,
                )
            assigned = task["assigned_agent"]
            if assigned and assigned.strip().casefold() == actor.strip().casefold():
                raise TaskStoreError(TASK_INVALID_INPUT, "An independent approver is required.")
            conn.execute(_SQL_SET_STATUS, ("PLANNED", _utc_now(), task_id))
            self.db.record_event(
                "approval_rejected", task_id=task_id, actor=actor,
                detail={"reason_length": len(reason)},
            )
            self.db.record_event(
                "status_changed", task_id=task_id, actor=actor,
                detail={"from": "AWAITING_APPROVAL", "to": "PLANNED"},
            )
        return self.get_task(task_id)

    def record_review(
        self, task_id: str, *, actor: str, outcome: str, note: str = ""
    ) -> dict:
        note = _validate_text(note, "Review note", max_length=MAX_NOTE_LENGTH,
                              allow_empty=True, multiline=True)
        _validate_secret_free(note)
        actor = _validate_actor(actor)
        if outcome not in ("approved", "revision_required"):
            raise TaskStoreError(
                TASK_INVALID_INPUT,
                "Review outcome must be 'approved' or 'revision_required'.",
                retryable=False,
            )
        with self.db.transaction() as conn:
            task = self.db.query_one(_SQL_GET_TASK, (task_id,))
            if task is None:
                raise TaskStoreError(
                    TASK_NOT_FOUND, "Task does not exist.", retryable=False
                )
            if task["status"] != "AWAITING_REVIEW":
                raise TaskStoreError(
                    TASK_INVALID_TRANSITION,
                    "Only tasks in AWAITING_REVIEW can receive a review outcome.",
                    retryable=False,
                )
            claim = self.get_active_claim(task_id)
            if not actor or not actor.strip() or claim is None or actor.strip().casefold() == claim["agent"].strip().casefold():
                raise TaskStoreError(
                    TASK_INVALID_INPUT,
                    "Review requires an active claim and a distinct reviewer.",
                    retryable=False,
                )
            new_status = "COMPLETED" if outcome == "approved" else "REVISION_REQUIRED"
            conn.execute(_SQL_SET_STATUS, (new_status, _utc_now(), task_id))
            self.db.record_event(
                "review_recorded", task_id=task_id, actor=actor,
                detail={"outcome": outcome, "note_length": len(note)},
            )
            self.db.record_event(
                "status_changed", task_id=task_id, actor=actor,
                detail={"from": "AWAITING_REVIEW", "to": new_status},
            )
            # The execution claim ends with the review outcome (the work is
            # done or going back for re-planning); a new claim is required for
            # the next execution round.
            conn.execute(_SQL_RELEASE_CLAIM, (_utc_now(), task_id))
        return self.get_task(task_id)

    # -- claims (duplicate/concurrent prevention, assigned-agent consistency) ---

    def claim_task(self, task_id: str, *, agent: str, claim_token: str,
                   require_assigned: bool = False) -> dict:
        """Claim an APPROVED task for execution.

        ``require_assigned`` (ACC-MCP-03) optionally refuses claims on
        tasks with no ``assigned_agent``: callers that treat the agent
        identity as an authorization boundary (the MCP interface) must
        see an explicit assignment to the claiming agent before a claim
        is allowed.  Default False preserves the TASK 028 semantics
        (any agent may claim an unassigned task).
        """
        if not isinstance(require_assigned, bool):
            raise TaskStoreError(
                TASK_INVALID_INPUT, "require_assigned must be a boolean.",
                retryable=False,
            )
        agent = _validate_text(agent, "Claiming agent", max_length=64)
        _validate_secret_free(agent)
        claim_token = _validate_text(claim_token, "Claim token", max_length=128)
        with self.db.transaction() as conn:
            task = self.db.query_one(_SQL_GET_TASK, (task_id,))
            if task is None:
                raise TaskStoreError(
                    TASK_NOT_FOUND, "Task does not exist.", retryable=False
                )
            if task["status"] == "RUNNING":
                raise TaskStoreError(
                    TASK_CLAIM_CONFLICT,
                    "Task is already running under an active claim.",
                    retryable=False,
                )
            if task["status"] != "APPROVED":
                raise TaskStoreError(
                    TASK_CLAIM_CONFLICT,
                    "Only APPROVED tasks can be claimed for execution.",
                    retryable=False,
                )
            approval = conn.execute(
                "SELECT actor FROM events WHERE task_id = ? AND event_type = 'approval_granted' "
                "ORDER BY rowid DESC LIMIT 1", (task_id,)
            ).fetchone()
            if not approval or agent.strip().casefold() == approval["actor"].strip().casefold():
                raise TaskStoreError(TASK_INVALID_INPUT, "The approver cannot claim the task.")
            assigned = task["assigned_agent"]
            if require_assigned and assigned is None:
                raise TaskStoreError(
                    TASK_CLAIM_CONFLICT,
                    "Unassigned tasks cannot be claimed in this mode; the "
                    "task must be explicitly assigned to the claiming "
                    "agent.",
                    retryable=False,
                )
            if assigned is not None and agent != assigned:
                raise TaskStoreError(
                    TASK_INVALID_INPUT,
                    "Claiming agent must match the task's assigned agent.",
                    retryable=False,
                )
            blocked = self._incomplete_dependencies(conn, task_id)
            if blocked:
                raise TaskStoreError(
                    TASK_DEPENDENCY_BLOCKED,
                    "Task cannot start while dependencies are incomplete: "
                    + ", ".join(blocked),
                    retryable=False,
                )
            now = _utc_now()
            digest = hashlib.sha256(claim_token.encode()).hexdigest()
            if conn.execute("SELECT 1 FROM task_claims WHERE claim_token = ?", (digest,)).fetchone():
                raise TaskStoreError(
                    TASK_CLAIM_TOKEN_INVALID, "A fresh claim token is required."
                )
            conn.execute(_SQL_INSERT_CLAIM, (task_id, agent, digest, now))
            conn.execute(_SQL_SET_STATUS, ("RUNNING", now, task_id))
            self.db.record_event(
                "claim_acquired", task_id=task_id, actor=agent,
            )
            self.db.record_event(
                "status_changed", task_id=task_id, actor=agent,
                detail={"from": "APPROVED", "to": "RUNNING"},
            )
        return self.get_task(task_id)

    def release_claim(self, task_id: str, *, actor: str,
                      claim_token: str,
                      expected_agent: Optional[str] = None) -> dict:
        """Normal claim release by the claiming worker: the ACTIVE token is
        required.

        ``expected_agent`` (ACC-MCP-03) optionally requires the ACTIVE
        claim to be held by that agent identity, checked inside the same
        transaction as the release so the authorization cannot race the
        mutation.  Default None preserves the TASK 028 semantics (the
        token alone authorizes the release).
        """
        if expected_agent is not None:
            expected_agent = _validate_text(
                expected_agent, "Expected agent", max_length=64
            )
            _validate_secret_free(expected_agent)
        actor = _validate_actor(actor)
        with self.db.transaction() as conn:
            task = self.db.query_one(_SQL_GET_TASK, (task_id,))
            if task is None:
                raise TaskStoreError(
                    TASK_NOT_FOUND, "Task does not exist.", retryable=False
                )
            if task["status"] != "RUNNING":
                raise TaskStoreError(
                    TASK_CLAIM_TOKEN_INVALID,
                    "Only RUNNING tasks have an active claim to release.",
                    retryable=False,
                )
            if expected_agent is not None:
                claim = conn.execute(
                    _SQL_ACTIVE_CLAIM, (task_id,)
                ).fetchone()
                if claim is None or claim["agent"] != expected_agent:
                    raise TaskStoreError(
                        TASK_CLAIM_TOKEN_INVALID,
                        "The active claim is not held by the expected "
                        "agent.",
                        retryable=False,
                    )
            self._require_active_claim_token(conn, task_id, claim_token)
            now = _utc_now()
            conn.execute(_SQL_RELEASE_CLAIM, (now, task_id))
            conn.execute(_SQL_SET_STATUS, ("APPROVED", now, task_id))
            self.db.record_event(
                "claim_released", task_id=task_id, actor=actor, detail=None
            )
            self.db.record_event(
                "status_changed", task_id=task_id, actor=actor,
                detail={"from": "RUNNING", "to": "APPROVED"},
            )
        return self.get_task(task_id)

    # -- manual crash recovery (explicit, audited; no auto-expiry) ----------------

    def recover_abandoned_claim(
        self, task_id: str, *, operator: str,
        previous_executor_stopped: bool, reason: str,
    ) -> dict:
        """Manual recovery of an abandoned claim (ACC TASK 028).

        The operator must confirm the previous executor has stopped and give
        a reason. The previous claim is released (its token invalidated) and
        the task returns to APPROVED, so a NEW claim with a NEW token is
        required — duplicate execution is prevented. There is no automatic
        expiration and no distributed lease.
        """
        operator = _validate_actor(operator, "Operator")
        reason = _validate_text(reason, "Recovery reason",
                                max_length=MAX_NOTE_LENGTH, multiline=True)
        _validate_secret_free(reason)
        if previous_executor_stopped is not True:
            raise TaskStoreError(
                TASK_RECOVERY_REQUIRES_CONFIRMATION,
                "Recovery requires explicit operator confirmation "
                "(previous_executor_stopped=True) that the previous "
                "executor has stopped.",
                retryable=False,
            )
        with self.db.transaction() as conn:
            task = self.db.query_one(_SQL_GET_TASK, (task_id,))
            if task is None:
                raise TaskStoreError(
                    TASK_NOT_FOUND, "Task does not exist.", retryable=False
                )
            if task["status"] != "RUNNING":
                raise TaskStoreError(
                    TASK_INVALID_TRANSITION,
                    "Only RUNNING tasks with an active claim can be recovered.",
                    retryable=False,
                )
            claim = conn.execute(
                _SQL_ACTIVE_CLAIM, (task_id,)
            ).fetchone()
            if claim is None:
                raise TaskStoreError(
                    TASK_INVALID_TRANSITION,
                    "No active claim to recover.",
                    retryable=False,
                )
            now = _utc_now()
            conn.execute(_SQL_RELEASE_CLAIM, (now, task_id))
            conn.execute(_SQL_SET_STATUS, ("APPROVED", now, task_id))
            self.db.record_event(
                "claim_recovered", task_id=task_id, actor=operator,
                detail={"reason_length": len(reason),
                        "previous_executor_stopped": True},
            )
            self.db.record_event(
                "status_changed", task_id=task_id, actor=operator,
                detail={"from": "RUNNING", "to": "APPROVED"},
            )
        return self.get_task(task_id)

    # -- project summary -----------------------------------------------------------

    def project_summary(self, project_id: Optional[str] = None) -> dict:
        rows = self.list_tasks(project_id=project_id) if project_id \
            else self.list_tasks()
        summary: dict = {"tasks": len(rows), "by_status": {}, "by_project": {}}
        for row in rows:
            summary["by_status"][row["status"]] = (
                summary["by_status"].get(row["status"], 0) + 1
            )
            summary["by_project"][row["project_id"]] = (
                summary["by_project"].get(row["project_id"], 0) + 1
            )
        return summary