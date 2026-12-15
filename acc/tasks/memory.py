"""Engineering memory for ACC (ACC TASK 026, hardened per ACC TASK 028): persistent,
structured records for decisions, milestones, test summaries, review findings,
approved Git baseline references, agent capability metadata, blockers, and
deferred work.

Validation policy (ACC TASK 028):

- Bodies are JSON OBJECTS with strictly bounded serialization (64 KiB) and
  bounded nesting (depth 32). Raw conversation storage is rejected by type.
- Before serialization, every key must be a string and every value must be a
  JSON scalar, object, or array; non-finite floats (NaN/Infinity), unsupported
  types (bytes, sets, objects with custom serialization), excessive nesting,
  and oversized values are rejected.
- A record linked to a task inherits the task's project when it declares
  none; a conflicting explicit project is rejected (ACC-RELEASE-03/05
  consistency rules).
- The sensitive-content scanner is HEURISTIC (regex patterns for secret
  material); it is defense in depth. Callers must still avoid persisting
  prompts, model responses, credentials, or sensitive project content — the
  scanner lowers the chance of accidental leakage, it does not prove absence.
"""

from __future__ import annotations

import json
import math
from typing import Optional

from acc.policy import contains_display_controls, scan_for_sensitive_data
from acc.tasks.database import Database, _json_dumps, _utc_now
from acc.tasks.errors import (
    TASK_INVALID_INPUT,
    TASK_NOT_FOUND,
    TASK_SECRET_DETECTED,
    TaskStoreError,
)

CATEGORIES = (
    "decision",
    "milestone",
    "test_summary",
    "review_finding",
    "git_baseline",
    "agent_capability",
    "blocker",
    "deferred_work",
)

MAX_BODY_BYTES = 65536  # mirrored by a database CHECK constraint
MAX_METADATA_BYTES = 16384
MAX_JSON_DEPTH = 32
SUPPORTED_SCALARS = (str, int, float, bool, type(None))

# Credential-bearing field-name detection (ACC TASK 030). Matching is
# deliberately conservative to avoid false positives on legitimate keys
# (e.g. "tokenizer" is allowed): a key matches when its normalized form
# (lower-case, '-'/'_' removed) EQUALS a marker or ENDS with one.
_CREDENTIAL_KEY_MARKERS = (
    "password",
    "passwd",
    "pwd",
    "passphrase",
    "apikey",
    "secret",
    "token",
    "privatekey",
    "credential",
)


def _is_credential_field(name: str) -> bool:
    normalized = name.lower().replace("-", "").replace("_", "")
    return any(
        normalized == marker or normalized.endswith(marker)
        for marker in _CREDENTIAL_KEY_MARKERS
    )


def _validate_json_value(value, *, depth: int = 0) -> None:
    """Strictly validate one JSON-able value before serialization.

    Inspects structured KEYS and VALUES recursively (TASK 030): credential-
    bearing field names are rejected regardless of value; string values are
    additionally scanned for secret material; non-finite floats,
    unsupported types, and excessive nesting are rejected."""
    if depth > MAX_JSON_DEPTH:
        raise TaskStoreError(
            TASK_INVALID_INPUT,
            f"Structured value nesting exceeds the depth limit of "
            f"{MAX_JSON_DEPTH}.",
            retryable=False,
        )
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TaskStoreError(
                    TASK_INVALID_INPUT,
                    "Structured object keys must be strings.",
                    retryable=False,
                )
            if _is_credential_field(key):
                # The field NAME is not echoed; only the fact of rejection.
                raise TaskStoreError(
                    TASK_SECRET_DETECTED,
                    "Credential-bearing field detected in structured data; "
                    "the record was rejected and nothing was stored.",
                    retryable=False,
                )
            _validate_json_value(item, depth=depth + 1)
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _validate_json_value(item, depth=depth + 1)
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise TaskStoreError(
                TASK_INVALID_INPUT,
                "Structured values must not contain non-finite numbers "
                "(NaN or Infinity).",
                retryable=False,
            )
        return
    if value is None or isinstance(value, (str, int, bool)):
        if isinstance(value, str):
            hits = scan_for_sensitive_data(value)
            if hits:
                # Labels only; the value itself is never echoed.
                raise TaskStoreError(
                    TASK_SECRET_DETECTED,
                    "Secret material detected ("
                    + ", ".join(hits)
                    + "); the record was rejected and nothing was stored.",
                    retryable=False,
                )
        return
    raise TaskStoreError(
        TASK_INVALID_INPUT,
        "Unsupported type in structured value: " + type(value).__name__,
        retryable=False,
    )


def _validate_task_reference(task_id: str) -> str:
    """A memory record may reference an existing task; ghost references are
    rejected before insert so foreign-key violations never escape raw."""
    if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 128:
        raise TaskStoreError(
            TASK_INVALID_INPUT,
            "Task reference must be a non-empty string of at most 128 "
            "characters.",
            retryable=False,
        )
    return task_id


_SQL_INSERT_RECORD = (
    "INSERT INTO memory_records (category, title, body, metadata, project_id,"
    " task_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
)


def prepare_record(
    category: str,
    title: str,
    body: dict,
    *,
    project_id: Optional[str] = None,
    task_id: Optional[str] = None,
    metadata: Optional[dict] = None,
    actor: Optional[str] = None,
    conn=None,
) -> dict:
    """Validate one structured record and return its INSERT parameters.

    Performs the SAME validation as ``MemoryStore.add_record`` but opens no
    transaction and creates no connection, so a caller that already holds one
    transaction (ACC TASK 056 atomic batch) can reuse it without duplicating
    any security logic. ``conn`` is used only for the task-reference check.
    """
    if category not in CATEGORIES:
        raise TaskStoreError(
            TASK_INVALID_INPUT,
            f"Category must be one of {', '.join(CATEGORIES)}.",
            retryable=False,
        )
    if not isinstance(title, str) or not title.strip() or len(title) > 200:
        raise TaskStoreError(
            TASK_INVALID_INPUT,
            "Title must be a non-empty string of at most 200 characters.",
            retryable=False,
        )
    # Titles, project IDs and actors are printed by the CLI.
    if contains_display_controls(title):
        raise TaskStoreError(
            TASK_INVALID_INPUT,
            "Title must not contain control, line-separator or "
            "bidirectional-override characters.",
            retryable=False,
        )
    if not isinstance(body, dict):
        raise TaskStoreError(
            TASK_INVALID_INPUT,
            "Body must be a JSON object (structured metadata).",
            retryable=False,
        )
    if not body:
        raise TaskStoreError(
            TASK_INVALID_INPUT, "Body must not be empty.", retryable=False
        )
    _validate_json_value(body)
    metadata_text = None
    if metadata is not None:
        if not isinstance(metadata, dict):
            raise TaskStoreError(
                TASK_INVALID_INPUT, "Metadata must be a JSON object.",
                retryable=False,
            )
        _validate_json_value(metadata)
        metadata_text = _json_dumps(metadata)
        if len(metadata_text.encode("utf-8")) > MAX_METADATA_BYTES:
            raise TaskStoreError(
                TASK_INVALID_INPUT,
                f"Metadata exceeds the {MAX_METADATA_BYTES} byte limit.",
                retryable=False,
            )
    body_text = _json_dumps(body)
    if len(body_text.encode("utf-8")) > MAX_BODY_BYTES:
        raise TaskStoreError(
            TASK_INVALID_INPUT,
            f"Body exceeds the {MAX_BODY_BYTES} byte limit.",
            retryable=False,
        )
    # The project ID is validated before screening so a non-string value
    # is reported as invalid input, not raised as a TypeError.
    if project_id is not None:
        if (not isinstance(project_id, str) or not project_id.strip()
                or len(project_id) > 128):
            raise TaskStoreError(
                TASK_INVALID_INPUT,
                "Project ID must be a non-empty string of at most 128 "
                "characters.",
                retryable=False,
            )
        if contains_display_controls(project_id):
            raise TaskStoreError(
                TASK_INVALID_INPUT,
                "Project ID must not contain control, line-separator or "
                "bidirectional-override characters.",
                retryable=False,
            )
    _scan = scan_for_sensitive_data(title, body_text, metadata_text,
                                    project_id)
    if _scan:
        raise TaskStoreError(
            TASK_SECRET_DETECTED,
            "Secret material detected (" + ", ".join(_scan) + "); the "
            "record was rejected and nothing was stored.",
            retryable=False,
        )
    if task_id is not None:
        task_id = _validate_task_reference(task_id)
        if conn is not None:
            task_row = conn.execute(
                "SELECT project_id FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if task_row is None:
                raise TaskStoreError(
                    TASK_NOT_FOUND,
                    "Referenced task does not exist.",
                    retryable=False,
                )
            if project_id is None:
                # ACC-RELEASE-05 (P2-3): a record linked to a task without
                # an explicit project INHERITS the task's project.
                project_id = task_row["project_id"]
            elif task_row["project_id"] != project_id:
                # A conflicting explicit project is rejected.
                raise TaskStoreError(
                    TASK_INVALID_INPUT,
                    "Record project does not match the referenced task's "
                    "project.",
                    retryable=False,
                )
    if actor is not None:
        if not isinstance(actor, str) or len(actor) > 64:
            raise TaskStoreError(
                TASK_INVALID_INPUT,
                "Actor must be a string of at most 64 characters.",
                retryable=False,
            )
        if contains_display_controls(actor):
            raise TaskStoreError(
                TASK_INVALID_INPUT,
                "Actor must not contain control, line-separator or "
                "bidirectional-override characters.",
                retryable=False,
            )
        hits = scan_for_sensitive_data(actor)
        if hits:
            raise TaskStoreError(
                TASK_SECRET_DETECTED,
                "Secret material detected in actor identifier; the "
                "record was rejected and nothing was stored.",
                retryable=False,
            )
    return {
        "category": category,
        "title": title,
        "body": body_text,
        "metadata": metadata_text,
        "project_id": project_id,
        "task_id": task_id,
        "created_at": _utc_now(),
    }


class MemoryStore:
    """Persistent structured engineering memory records."""

    def __init__(self, db_path=None, *, must_exist: bool = False) -> None:
        self.db = Database(db_path, must_exist=must_exist)

    def close(self) -> None:
        self.db.close()

    def add_record(
        self,
        category: str,
        title: str,
        body: dict,
        *,
        project_id: Optional[str] = None,
        task_id: Optional[str] = None,
        metadata: Optional[dict] = None,
        actor: Optional[str] = None,
    ) -> dict:
        """Append one structured memory record. The body must be a strictly
        validated JSON object within the size bound; secret material is
        rejected."""
        now = _utc_now()
        with self.db.transaction() as conn:
            row = prepare_record(
                category, title, body, project_id=project_id,
                task_id=task_id, metadata=metadata, actor=actor, conn=conn,
            )
            cursor = conn.execute(
                _SQL_INSERT_RECORD,
                (row["category"], row["title"], row["body"],
                 row["metadata"], row["project_id"], row["task_id"],
                 row["created_at"]),
            )
            record_id = cursor.lastrowid
            self.db.record_event(
                "memory_recorded", task_id=row["task_id"], actor=actor,
                detail={"record_id": record_id,
                        "category": row["category"],
                        "title_length": len(row["title"])},
            )
        return self.get_record(record_id)

    def get_record(self, record_id: int) -> Optional[dict]:
        if isinstance(record_id, bool) or not isinstance(record_id, int) \
                or record_id <= 0:
            raise TaskStoreError(
                TASK_INVALID_INPUT, "Record ID must be a positive integer.",
                retryable=False,
            )
        row = self.db.query_one(
            "SELECT * FROM memory_records WHERE record_id = ?", (record_id,)
        )
        return self._with_parsed(row)

    def list_records(
        self,
        *,
        category: Optional[str] = None,
        project_id: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> list:
        clauses, parameters = [], []
        if category is not None:
            if category not in CATEGORIES:
                raise TaskStoreError(
                    TASK_INVALID_INPUT, "Unknown category filter.",
                    retryable=False,
                )
            clauses.append("category = ?")
            parameters.append(category)
        if project_id is not None:
            clauses.append("project_id = ?")
            parameters.append(project_id)
        if task_id is not None:
            clauses.append("task_id = ?")
            parameters.append(task_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.db.query_all(
            "SELECT * FROM memory_records" + where + " ORDER BY record_id",
            tuple(parameters),
        )
        return [self._with_parsed(row) for row in rows]

    @staticmethod
    def _with_parsed(row: Optional[dict]) -> Optional[dict]:
        if row is None:
            return None
        row = dict(row)
        row["body"] = json.loads(row["body"]) if row.get("body") else {}
        row["metadata"] = (
            json.loads(row["metadata"]) if row.get("metadata") else None
        )
        return row