"""Task registry and engineering memory tests (ACC TASK 026, hardened per
ACC TASK 028).

Isolated databases under tests/.tmp/. Covers initialization (including atomic
rollback), persistence across restarts, state transitions, claim ownership
(tokens, assigned-agent consistency, stale workers), manual crash recovery,
dependency enforcement, transaction rollback, SQL injection resistance, input
validation, structured-memory validation, database path safety, secret
exclusion, audit history, and the no-agent-execution boundary.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

from acc.tasks import (
    Database,
    MemoryStore,
    TaskStore,
    TaskStoreError,
)
from acc.tasks import __main__ as tasks_cli  # noqa: F401 (import surface)
from acc.tasks.errors import (
    TASK_APPROVAL_REQUIRED,
    TASK_CLAIM_CONFLICT,
    TASK_CLAIM_TOKEN_INVALID,
    TASK_DB_PATH_REJECTED,
    TASK_DB_UNSUPPORTED,
    TASK_DEPENDENCY_BLOCKED,
    TASK_INVALID_INPUT,
    TASK_INVALID_TRANSITION,
    TASK_NOT_FOUND,
    TASK_RECOVERY_REQUIRES_CONFIRMATION,
    TASK_REVIEW_REQUIRED,
    TASK_SECRET_DETECTED,
)
from acc.tasks.registry import STATUSES, TRANSITIONS

SYNTHETIC_KEY = "sk-" + "test" * 5
_TMP_DIR = Path(__file__).resolve().parent / ".tmp"


def make_db_path(testcase: unittest.TestCase) -> str:
    _TMP_DIR.mkdir(exist_ok=True)
    import uuid

    path = _TMP_DIR / f"acc-test-{uuid.uuid4().hex}.sqlite3"
    testcase.addCleanup(lambda: _cleanup_db(path))
    return str(path)


def _cleanup_db(path) -> None:
    # Windows can hold the handle briefly after close (AV/indexer); retry a
    # few times before giving up so scratch files do not accumulate.
    import time as _time

    for suffix in ("", "-wal", "-shm"):
        target = str(path) + suffix
        for _ in range(5):
            try:
                os.unlink(target)
                break
            except FileNotFoundError:
                break
            except OSError:
                _time.sleep(0.1)


class RegistryTestCase(unittest.TestCase):
    def setUp(self):
        self.db_path = make_db_path(self)
        self.store = TaskStore(self.db_path)

    def tearDown(self):
        self.store.close()

    def make_task(self, task_id="TASK-1", **overrides):
        base = dict(
            title="Example task",
            project_id="ACC",
            actor="engineer",
        )
        base.update(overrides)
        return self.store.create_task(task_id, **base)

    def _drive_existing_to_approved(self, task_id):
        """Drive an EXISTING task to APPROVED (no re-creation)."""
        self.store.set_status(task_id, "PLANNED", actor="engineer")
        self.store.set_status(task_id, "AWAITING_APPROVAL", actor="engineer")
        self.store.approve_task(task_id, actor="owner", note="ok")

    def drive_to_approved(self, task_id="TASK-1", review_required=False):
        self.make_task(task_id, review_required=review_required)
        self._drive_existing_to_approved(task_id)
        return task_id


class DatabaseTests(RegistryTestCase):
    def test_initialization_creates_schema_and_version(self):
        database = Database(self.db_path)
        try:
            version = database.initialize()
        finally:
            database.close()
        self.assertEqual(version, 1)
        row = self.store.db.query_one(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        )
        self.assertEqual(row["value"], "1")

    def test_reinitialization_is_idempotent(self):
        store2 = TaskStore(self.db_path)  # reopen: same version, no error
        self.assertEqual(store2.db.initialize(), 1)
        store2.close()

    def test_newer_schema_fails_closed(self):
        connection = sqlite3.connect(self.db_path)
        connection.execute("PRAGMA user_version = 99")
        connection.close()
        with self.assertRaises(TaskStoreError) as ctx:
            TaskStore(self.db_path)
        self.assertEqual(ctx.exception.code, TASK_DB_UNSUPPORTED)

    def test_foreign_keys_enforced(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.db.execute(
                "INSERT INTO task_dependencies (task_id, depends_on_task_id,"
                " created_at) VALUES ('ghost-a', 'ghost-b', 'now')"
            )

    def test_events_are_append_only(self):
        self.make_task()
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.db.execute("DELETE FROM events")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.db.execute("UPDATE events SET actor = 'tamper'")

    def test_persistence_across_restart(self):
        self.make_task("PERSIST-1", title="survives restarts")
        self.store.close()
        reopened = TaskStore(self.db_path)
        try:
            task = reopened.get_task("PERSIST-1")
            self.assertIsNotNone(task)
            self.assertEqual(task["title"], "survives restarts")
            self.assertEqual(task["status"], "CREATED")
        finally:
            reopened.close()


class AtomicInitializationTests(unittest.TestCase):
    """Schema initialization must be atomic: a failure mid-script leaves no
    partial schema and version 0."""

    def test_failed_initialization_rolls_back_everything(self):
        db_path = make_db_path(self)
        import acc.tasks.database as database_module

        broken_statements = list(database_module._SCHEMA_STATEMENTS)
        broken_statements.insert(1, "CREATE TABLE broken (")  # syntax error
        with mock.patch.object(
            database_module, "_SCHEMA_STATEMENTS", tuple(broken_statements)
        ):
            with self.assertRaises(sqlite3.Error):
                Database(db_path)
        # Fresh connection: no tables, version still 0.
        connection = sqlite3.connect(db_path)
        try:
            tables = connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
            self.assertEqual(tables, [])
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(version, 0)
        finally:
            connection.close()


class DatabasePathTests(unittest.TestCase):
    """Database paths are restricted to the approved ignored workspace
    directories; traversal and redirected paths are rejected. Approved
    roots and their ancestor chains are validated before any resolution."""

    def test_default_and_scratch_paths_accepted(self):
        from acc.tasks.database import DEFAULT_DB_PATH

        self.assertTrue(str(DEFAULT_DB_PATH).endswith("acc.sqlite3"))
        scratch = make_db_path(self)
        store = TaskStore(scratch)  # must not raise
        store.close()

    def test_path_outside_approved_roots_rejected(self):
        with self.assertRaises(TaskStoreError) as ctx:
            Database(Path(__file__).parent / "outside.sqlite3")
        self.assertEqual(ctx.exception.code, TASK_DB_PATH_REJECTED)

    def test_traversal_rejected(self):
        traversal = os.path.join(
            str(Path(__file__).resolve().parents[1]), "data", "..", "..", "x.sqlite3"
        )
        with self.assertRaises(TaskStoreError) as ctx:
            Database(traversal)
        self.assertEqual(ctx.exception.code, TASK_DB_PATH_REJECTED)

    def test_paths_with_spaces_are_supported(self):
        path = Path(make_db_path(self)).with_name("sample " + uuid.uuid4().hex + ".sqlite3")
        self.addCleanup(_cleanup_db, path)
        db = Database(path)
        db.close()

    def test_file_symlink_rejected(self):
        path = Path(make_db_path(self))
        with self._patch_lstat_for(str(path), 0o120777):
            with self.assertRaises(TaskStoreError) as ctx:
                Database(path)
        self.assertEqual(ctx.exception.code, TASK_DB_PATH_REJECTED)

    def test_hard_link_sidecar_is_rejected(self):
        path = Path(make_db_path(self))
        other = Path(make_db_path(self))
        other.touch()
        sidecar = path.with_name(path.name + "-wal")
        self.addCleanup(sidecar.unlink, missing_ok=True)
        os.link(other, sidecar)
        with self.assertRaises(TaskStoreError) as ctx:
            Database(path)
        self.assertEqual(ctx.exception.code, TASK_DB_PATH_REJECTED)

    def _patch_lstat_for(self, target: str, st_mode: int, attrs: int = 0):
        import acc.tasks.database as database_module
        import stat as stat_module

        real_lstat = os.lstat
        target_norm = os.path.normcase(os.path.abspath(target))

        def fake_lstat(path, *args, **kwargs):
            if os.path.normcase(os.path.abspath(path)) == target_norm:
                return mock.Mock(
                    st_mode=st_mode, st_file_attributes=attrs, st_size=0, st_nlink=1
                )
            return real_lstat(path, *args, **kwargs)

        return mock.patch.object(database_module.os, "lstat",
                                 side_effect=fake_lstat)

    def test_redirected_approved_root_rejected(self):
        """A symlinked approved root (data/) is rejected before any SQLite
        open, even though the link target would stay inside the workspace."""
        import acc.tasks.database as database_module
        import stat as stat_module

        data_root = str(database_module.REPO_ROOT / "data")
        with self._patch_lstat_for(data_root, stat_module.S_IFLNK | 0o777):
            with self.assertRaises(TaskStoreError) as ctx:
                Database(make_db_path(self))
        self.assertEqual(ctx.exception.code, TASK_DB_PATH_REJECTED)

    def test_junction_approved_root_rejected(self):
        import acc.tasks.database as database_module
        import stat as stat_module

        scratch_root = str(database_module.REPO_ROOT / "tests" / ".tmp")
        with self._patch_lstat_for(scratch_root, stat_module.S_IFDIR, attrs=0x400):
            with self.assertRaises(TaskStoreError) as ctx:
                Database(make_db_path(self))
        self.assertEqual(ctx.exception.code, TASK_DB_PATH_REJECTED)

    def test_unsafe_ancestor_rejected(self):
        """A symlinked ancestor component (the workspace root itself) is
        rejected even though the final path would resolve inside."""
        import stat as stat_module

        workspace_root = str(Path(__file__).resolve().parents[1])
        with self._patch_lstat_for(workspace_root, stat_module.S_IFLNK | 0o777):
            with self.assertRaises(TaskStoreError) as ctx:
                Database(make_db_path(self))
        self.assertEqual(ctx.exception.code, TASK_DB_PATH_REJECTED)

    def test_file_in_root_chain_rejected(self):
        import stat as stat_module

        data_root = str(Path(__file__).resolve().parents[1] / "data")
        with self._patch_lstat_for(data_root, stat_module.S_IFREG | 0o666):
            with self.assertRaises(TaskStoreError) as ctx:
                Database(make_db_path(self))
        self.assertEqual(ctx.exception.code, TASK_DB_PATH_REJECTED)

    @unittest.skipUnless(os.name == "nt", "Windows reserved device names")
    def test_reserved_device_name_rejected(self):
        for name in ("NUL.sqlite3", "con.sqlite3"):
            with self.subTest(name=name):
                with self.assertRaises(TaskStoreError) as ctx:
                    Database(_TMP_DIR / name)
                self.assertEqual(ctx.exception.code, TASK_DB_PATH_REJECTED)

    @unittest.skipUnless(os.name == "nt", "Windows reserved device names")
    def test_validation_survives_removed_pathlib_is_reserved(self):
        """Simulates Python 3.15, where PurePath.is_reserved() no longer
        exists and os.path.isreserved() is the supported check."""
        import pathlib

        def removed(_self):
            raise AttributeError("is_reserved was removed in Python 3.15")

        def isreserved(part):
            return part.upper().startswith(("NUL.", "CON."))

        with mock.patch.object(pathlib.PurePath, "is_reserved", removed,
                               create=True), \
                mock.patch.object(os.path, "isreserved", isreserved,
                                  create=True):
            Database(make_db_path(self)).close()
            with self.assertRaises(TaskStoreError) as ctx:
                Database(_TMP_DIR / "NUL.sqlite3")
        self.assertEqual(ctx.exception.code, TASK_DB_PATH_REJECTED)

    def test_reserved_check_prefers_os_path_isreserved(self):
        import acc.tasks.database as database_module

        calls = []

        def isreserved(part):
            calls.append(part)
            return part.upper().startswith("NUL.")

        with mock.patch.object(os.path, "isreserved", isreserved,
                               create=True), \
                mock.patch.object(
                    database_module, "PureWindowsPath",
                    side_effect=AssertionError("fallback must not run")):
            self.assertTrue(database_module._is_reserved_component("NUL.sqlite3"))
            self.assertFalse(database_module._is_reserved_component("acc.sqlite3"))
        self.assertEqual(calls, ["NUL.sqlite3", "acc.sqlite3"])

    @unittest.skipUnless(
        hasattr(__import__("pathlib").PurePath, "is_reserved"),
        "the Python 3.12 fallback needs PurePath.is_reserved()",
    )
    def test_reserved_check_falls_back_on_python_312(self):
        import acc.tasks.database as database_module

        with mock.patch.object(os.path, "isreserved", None, create=True):
            self.assertTrue(database_module._is_reserved_component("NUL.sqlite3"))
            self.assertFalse(database_module._is_reserved_component("acc.sqlite3"))


class TransitionTests(RegistryTestCase):
    def test_happy_path_through_review(self):
        self.drive_to_approved("T-REV", review_required=True)
        claimed = self.store.claim_task(
            "T-REV", agent="codex", claim_token="token-1"
        )
        self.assertEqual(claimed["status"], "RUNNING")
        self.store.set_status(
            "T-REV", "AWAITING_REVIEW", actor="codex", claim_token="token-1"
        )
        completed = self.store.record_review(
            "T-REV", actor="reviewer", outcome="approved"
        )
        self.assertEqual(completed["status"], "COMPLETED")

    def test_happy_path_without_review(self):
        self.drive_to_approved("T-NOREV")
        self.store.claim_task("T-NOREV", agent="codex", claim_token="t")
        completed = self.store.set_status(
            "T-NOREV", "COMPLETED", actor="codex", claim_token="t"
        )
        self.assertEqual(completed["status"], "COMPLETED")

    def test_all_listed_states_exist_in_transitions(self):
        self.assertEqual(set(TRANSITIONS), set(STATUSES))

    def test_invalid_transitions_rejected(self):
        self.make_task("T-INV")
        invalid = [
            ("CREATED", "RUNNING"),
            ("CREATED", "COMPLETED"),
            ("CREATED", "APPROVED"),
            ("PLANNED", "RUNNING"),
        ]
        for current, target in invalid:
            with self.subTest(transition=f"{current}->{target}"):
                with self.assertRaises(TaskStoreError) as ctx:
                    self.store.set_status("T-INV", target, actor="engineer")
                self.assertEqual(ctx.exception.code, TASK_INVALID_TRANSITION)

    def test_terminal_states_are_frozen(self):
        self.make_task("T-CANCEL")
        self.store.set_status("T-CANCEL", "CANCELLED", actor="engineer")
        for target in STATUSES:
            if target == "CANCELLED":
                continue
            with self.assertRaises(TaskStoreError) as ctx:
                self.store.set_status("T-CANCEL", target, actor="engineer")
            self.assertEqual(ctx.exception.code, TASK_INVALID_TRANSITION)

    def test_unknown_status_rejected(self):
        self.make_task("T-UNK")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.set_status("T-UNK", "DEPLOYED", actor="engineer")
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)

    def test_missing_task_rejected(self):
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.set_status("GHOST", "PLANNED", actor="engineer")
        self.assertEqual(ctx.exception.code, TASK_NOT_FOUND)

    def test_review_required_blocks_direct_completion(self):
        self.drive_to_approved("T-NEEDREV", review_required=True)
        self.store.claim_task("T-NEEDREV", agent="codex", claim_token="t1")
        self.store.set_status(
            "T-NEEDREV", "FAILED", actor="codex", claim_token="t1"
        )
        self.store.set_status("T-NEEDREV", "PLANNED", actor="engineer")
        self.store.set_status("T-NEEDREV", "AWAITING_APPROVAL", actor="engineer")
        self.store.approve_task("T-NEEDREV", actor="owner")
        self.store.claim_task("T-NEEDREV", agent="codex", claim_token="t2")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.set_status(
                "T-NEEDREV", "COMPLETED", actor="codex", claim_token="t2"
            )
        self.assertEqual(ctx.exception.code, TASK_REVIEW_REQUIRED)

    def test_approval_requires_awaiting_approval_state(self):
        self.make_task("T-EARLY")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.approve_task("T-EARLY", actor="owner")
        self.assertEqual(ctx.exception.code, TASK_INVALID_TRANSITION)

    def test_direct_approval_transition_rejected(self):
        self.make_task("T-DIRECT")
        self.store.set_status("T-DIRECT", "PLANNED", actor="engineer")
        self.store.set_status("T-DIRECT", "AWAITING_APPROVAL", actor="engineer")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.set_status("T-DIRECT", "APPROVED", actor="engineer")
        self.assertEqual(ctx.exception.code, TASK_APPROVAL_REQUIRED)

    def test_direct_running_transition_rejected(self):
        self.make_task("T-NODECL")
        self.store.set_status("T-NODECL", "PLANNED", actor="engineer")
        self.store.set_status("T-NODECL", "AWAITING_APPROVAL", actor="engineer")
        self.store.approve_task("T-NODECL", actor="owner")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.set_status("T-NODECL", "RUNNING", actor="engineer")
        self.assertEqual(ctx.exception.code, TASK_CLAIM_CONFLICT)

    def test_review_outcome_requires_awaiting_review_state(self):
        self.make_task("T-NOREVIEWSTATE")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.record_review(
                "T-NOREVIEWSTATE", actor="reviewer", outcome="approved"
            )
        self.assertEqual(ctx.exception.code, TASK_INVALID_TRANSITION)

    def test_only_completed_and_cancelled_are_terminal(self):
        from acc.tasks.registry import GATED_TRANSITIONS

        self.assertLessEqual(set(GATED_TRANSITIONS), set(STATUSES))
        terminal = {
            status for status in STATUSES
            if not TRANSITIONS[status] and not GATED_TRANSITIONS.get(status)
        }
        self.assertEqual(terminal, {"COMPLETED", "CANCELLED"})


class ApprovalRejectionTests(RegistryTestCase):
    """An approval decision can be negative: reject_task returns the task
    to PLANNED with its own audit event, and set_status cannot bypass it."""

    def _awaiting(self, task_id="T-REJ", **overrides):
        self.make_task(task_id, **overrides)
        self.store.set_status(task_id, "PLANNED", actor="engineer")
        self.store.set_status(task_id, "AWAITING_APPROVAL", actor="engineer")
        return task_id

    def _event_types(self, task_id):
        return [event["event_type"] for event in self.store.get_events(task_id)]

    def test_reject_returns_task_to_planned_with_audit_event(self):
        task_id = self._awaiting()
        task = self.store.reject_task(task_id, actor="owner",
                                      reason="scope unclear")
        self.assertEqual(task["status"], "PLANNED")
        events = self.store.get_events(task_id)
        self.assertEqual([e["event_type"] for e in events[-2:]],
                         ["approval_rejected", "status_changed"])
        self.assertEqual(events[-2]["actor"], "owner")
        self.assertEqual(json.loads(events[-2]["detail"]),
                         {"reason_length": len("scope unclear")})
        self.assertEqual(json.loads(events[-1]["detail"]),
                         {"from": "AWAITING_APPROVAL", "to": "PLANNED"})
        self.assertNotIn("approval_granted", self._event_types(task_id))

    def test_reject_requires_awaiting_approval(self):
        self.make_task("T-REJ-EARLY")
        self.drive_to_approved("T-REJ-LATE")
        for task_id in ("T-REJ-EARLY", "T-REJ-LATE"):
            with self.subTest(task=task_id):
                with self.assertRaises(TaskStoreError) as ctx:
                    self.store.reject_task(task_id, actor="owner", reason="no")
                self.assertEqual(ctx.exception.code, TASK_INVALID_TRANSITION)
        self.assertEqual(self.store.get_task("T-REJ-LATE")["status"], "APPROVED")

    def test_reject_refused_from_every_other_status(self):
        # Test setup writes the status directly; the tasks table has no
        # append-only trigger and only the refusal itself is under test.
        for status in STATUSES:
            if status == "AWAITING_APPROVAL":
                continue
            task_id = f"T-REJ-{status}"
            self.make_task(task_id)
            conn = sqlite3.connect(self.db_path)
            try:
                with conn:
                    conn.execute("UPDATE tasks SET status = ? WHERE task_id = ?",
                                 (status, task_id))
            finally:
                conn.close()
            with self.subTest(status=status):
                with self.assertRaises(TaskStoreError) as ctx:
                    self.store.reject_task(task_id, actor="owner", reason="no")
                self.assertEqual(ctx.exception.code, TASK_INVALID_TRANSITION)
                self.assertEqual(self.store.get_task(task_id)["status"], status)
                self.assertNotIn("approval_rejected", self._event_types(task_id))

    def test_reject_accepts_reason_at_the_limit(self):
        task_id = self._awaiting()
        self.store.reject_task(task_id, actor="owner", reason="x" * 1000)
        event = self.store.get_events(task_id)[-2]
        self.assertEqual(event["event_type"], "approval_rejected")
        self.assertEqual(json.loads(event["detail"]), {"reason_length": 1000})

    def test_reject_is_atomic(self):
        task_id = self._awaiting()
        real_record_event = self.store.db.record_event
        calls = []

        def fail_second_event(*args, **kwargs):
            calls.append(args[0])
            if len(calls) == 2:
                raise sqlite3.OperationalError("simulated failure")
            return real_record_event(*args, **kwargs)

        with mock.patch.object(self.store.db, "record_event",
                               side_effect=fail_second_event):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.reject_task(task_id, actor="owner", reason="no")
        self.assertEqual(calls, ["approval_rejected", "status_changed"])
        self.assertEqual(self.store.get_task(task_id)["status"],
                         "AWAITING_APPROVAL")
        self.assertNotIn("approval_rejected", self._event_types(task_id))

    def test_reject_missing_task(self):
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.reject_task("T-GHOST", actor="owner", reason="no")
        self.assertEqual(ctx.exception.code, TASK_NOT_FOUND)

    def test_assigned_agent_cannot_reject(self):
        task_id = self._awaiting(assigned_agent="worker")
        for actor in ("worker", " WORKER "):
            with self.subTest(actor=actor):
                with self.assertRaises(TaskStoreError) as ctx:
                    self.store.reject_task(task_id, actor=actor,
                                           reason="withdraw")
                self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)
        self.assertEqual(self.store.get_task(task_id)["status"],
                         "AWAITING_APPROVAL")

    def test_reject_requires_actor_and_screened_reason(self):
        task_id = self._awaiting()
        cases = (
            ("", "reason", TASK_INVALID_INPUT),
            (None, "reason", TASK_INVALID_INPUT),
            ("owner", "   ", TASK_INVALID_INPUT),
            ("owner", "x" * 1001, TASK_INVALID_INPUT),
            # Runtime-constructed so this file text stays scanner-clean.
            ("owner", "pass" + "word: synthetic-example", TASK_SECRET_DETECTED),
        )
        for actor, reason, code in cases:
            with self.subTest(actor=actor, reason=reason[:12]):
                with self.assertRaises(TaskStoreError) as ctx:
                    self.store.reject_task(task_id, actor=actor, reason=reason)
                self.assertEqual(ctx.exception.code, code)
                self.assertNotIn("synthetic-example", ctx.exception.message)
        self.assertEqual(self.store.get_task(task_id)["status"],
                         "AWAITING_APPROVAL")
        self.assertNotIn("approval_rejected", self._event_types(task_id))

    def test_no_side_door_out_of_awaiting_approval(self):
        task_id = self._awaiting()
        for target in ("PLANNED", "CANCELLED"):
            with self.subTest(target=target):
                with self.assertRaises(TaskStoreError) as ctx:
                    self.store.set_status(task_id, target, actor="owner")
                self.assertEqual(ctx.exception.code, TASK_INVALID_TRANSITION)
        self.assertEqual(self.store.get_task(task_id)["status"],
                         "AWAITING_APPROVAL")

    def test_rejected_task_can_be_cancelled(self):
        task_id = self._awaiting()
        self.store.reject_task(task_id, actor="owner", reason="not needed")
        cancelled = self.store.set_status(task_id, "CANCELLED", actor="owner")
        self.assertEqual(cancelled["status"], "CANCELLED")

    def test_rejected_task_can_be_resubmitted_approved_and_claimed(self):
        task_id = self._awaiting()
        self.store.reject_task(task_id, actor="owner", reason="split it")
        self.store.set_status(task_id, "AWAITING_APPROVAL", actor="engineer")
        self.store.approve_task(task_id, actor="owner")
        claimed = self.store.claim_task(task_id, agent="codex",
                                        claim_token="fresh")
        self.assertEqual(claimed["status"], "RUNNING")


class ClaimOwnershipTests(RegistryTestCase):
    def test_claim_requires_nonempty_token(self):
        self.drive_to_approved("T-EMPTY")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.claim_task("T-EMPTY", agent="codex", claim_token="")
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)

    def test_assigned_agent_consistency_enforced(self):
        self.make_task("T-ASSIGN", assigned_agent="codex")
        self.store.set_status("T-ASSIGN", "PLANNED", actor="engineer")
        self.store.set_status("T-ASSIGN", "AWAITING_APPROVAL", actor="engineer")
        self.store.approve_task("T-ASSIGN", actor="owner")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.claim_task("T-ASSIGN", agent="zcode", claim_token="t")
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)
        claimed = self.store.claim_task("T-ASSIGN", agent="codex", claim_token="t")
        self.assertEqual(claimed["status"], "RUNNING")

    def test_unassigned_task_claimable_by_any_agent(self):
        self.drive_to_approved("T-UNASSIGNED")
        claimed = self.store.claim_task(
            "T-UNASSIGNED", agent="whoever", claim_token="t"
        )
        self.assertEqual(claimed["status"], "RUNNING")

    def test_worker_state_changes_require_active_token(self):
        self.drive_to_approved("T-TOKEN")
        self.store.claim_task("T-TOKEN", agent="codex", claim_token="good")
        for bad_token in (None, "", "wrong", "unrelated-token"):
            with self.subTest(token=bad_token):
                with self.assertRaises(TaskStoreError) as ctx:
                    self.store.set_status(
                        "T-TOKEN", "AWAITING_REVIEW", actor="codex",
                        claim_token=bad_token,
                    )
                self.assertEqual(ctx.exception.code, TASK_CLAIM_TOKEN_INVALID)
        # The correct token still works.
        self.store.set_status(
            "T-TOKEN", "AWAITING_REVIEW", actor="codex", claim_token="good"
        )

    def test_completion_requires_active_token(self):
        self.drive_to_approved("T-COMPLETE")
        self.store.claim_task("T-COMPLETE", agent="codex", claim_token="good")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.set_status("T-COMPLETE", "COMPLETED", actor="codex")
        self.assertEqual(ctx.exception.code, TASK_CLAIM_TOKEN_INVALID)
        self.store.set_status(
            "T-COMPLETE", "COMPLETED", actor="codex", claim_token="good"
        )

    def test_stale_worker_cannot_modify_reclaimed_task(self):
        self.drive_to_approved("T-STALE")
        self.store.claim_task("T-STALE", agent="codex", claim_token="old")
        self.store.set_status("T-STALE", "FAILED", actor="codex", claim_token="old")
        self.store.set_status("T-STALE", "PLANNED", actor="engineer")
        self.store.set_status("T-STALE", "AWAITING_APPROVAL", actor="engineer")
        self.store.approve_task("T-STALE", actor="owner")
        self.store.claim_task("T-STALE", agent="codex", claim_token="new")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.set_status(
                "T-STALE", "AWAITING_REVIEW", actor="codex",
                claim_token="old",  # stale token from the previous claim
            )
        self.assertEqual(ctx.exception.code, TASK_CLAIM_TOKEN_INVALID)

    def test_release_requires_active_token(self):
        self.drive_to_approved("T-RELEASE")
        self.store.claim_task("T-RELEASE", agent="codex", claim_token="good")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.release_claim("T-RELEASE", actor="codex", claim_token="bad")
        self.assertEqual(ctx.exception.code, TASK_CLAIM_TOKEN_INVALID)
        released = self.store.release_claim(
            "T-RELEASE", actor="codex", claim_token="good"
        )
        self.assertEqual(released["status"], "APPROVED")

    def test_duplicate_claim_rejected(self):
        self.drive_to_approved("T-CLAIM")
        self.store.claim_task("T-CLAIM", agent="codex", claim_token="token-1")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.claim_task("T-CLAIM", agent="codex", claim_token="token-2")
        self.assertEqual(ctx.exception.code, TASK_CLAIM_CONFLICT)

    def test_claim_of_unapproved_task_rejected(self):
        self.make_task("T-DRAFT")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.claim_task("T-DRAFT", agent="codex", claim_token="t")
        self.assertEqual(ctx.exception.code, TASK_CLAIM_CONFLICT)

    def test_release_allows_reclaim(self):
        self.drive_to_approved("T-RECLAIM")
        self.store.claim_task("T-RECLAIM", agent="codex", claim_token="token-1")
        released = self.store.release_claim(
            "T-RECLAIM", actor="codex", claim_token="token-1"
        )
        self.assertEqual(released["status"], "APPROVED")
        reclaimed = self.store.claim_task(
            "T-RECLAIM", agent="codex", claim_token="token-2"
        )
        self.assertEqual(reclaimed["status"], "RUNNING")

    def test_concurrent_claims_single_winner(self):
        task_id = self.drive_to_approved("T-RACE")
        barrier = threading.Barrier(2)
        results = []

        def claim():
            barrier.wait()
            store = TaskStore(self.db_path)  # fresh per-thread connection
            try:
                store.claim_task(task_id, agent="racer", claim_token="tok")
                results.append("claimed")
            except TaskStoreError:
                results.append("rejected")
            finally:
                store.close()

        threads = [threading.Thread(target=claim) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertEqual(results.count("claimed"), 1)
        self.assertEqual(results.count("rejected"), 1)
        claim = self.store.get_active_claim(task_id)
        self.assertIsNotNone(claim)
        self.assertEqual(self.store.get_task(task_id)["status"], "RUNNING")


class ClaimAssignmentTests(RegistryTestCase):
    """ACC-MCP-03: optional strict claim/release authorization bindings.
    Both parameters default OFF and must preserve TASK 028 semantics."""

    def test_require_assigned_rejects_unassigned_claim(self):
        self.drive_to_approved("T-UNASSIGNED")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.claim_task(
                "T-UNASSIGNED", agent="codex", claim_token="tok",
                require_assigned=True,
            )
        self.assertEqual(ctx.exception.code, TASK_CLAIM_CONFLICT)
        self.assertNotIn("T-UNASSIGNED", str(ctx.exception))

    def test_require_assigned_preserves_default_semantics(self):
        # Without the flag the historic behavior is unchanged: any
        # agent may claim an unassigned APPROVED task.
        self.drive_to_approved("T-DEFAULT")
        task = self.store.claim_task(
            "T-DEFAULT", agent="codex", claim_token="tok"
        )
        self.assertEqual(task["status"], "RUNNING")

    def test_require_assigned_allows_explicit_assignment(self):
        self.make_task("T-ASSIGNED", assigned_agent="codex")
        self._drive_existing_to_approved("T-ASSIGNED")
        task = self.store.claim_task(
            "T-ASSIGNED", agent="codex", claim_token="tok",
            require_assigned=True,
        )
        self.assertEqual(task["status"], "RUNNING")

    def test_require_assigned_rejects_foreign_assignment(self):
        self.make_task("T-FOREIGN", assigned_agent="other-worker")
        self._drive_existing_to_approved("T-FOREIGN")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.claim_task(
                "T-FOREIGN", agent="codex", claim_token="tok",
                require_assigned=True,
            )
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)

    def test_require_assigned_validates_its_flag_type(self):
        self.drive_to_approved("T-FLAG")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.claim_task(
                "T-FLAG", agent="codex", claim_token="tok",
                require_assigned="yes",
            )
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)


class ReleaseOwnershipTests(RegistryTestCase):
    """ACC-MCP-03: release optionally bound to the claiming agent
    identity, enforced inside the release transaction."""

    def test_expected_agent_rejects_foreign_release(self):
        self.drive_to_approved("T-OWNER")
        self.store.claim_task("T-OWNER", agent="codex", claim_token="good")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.release_claim(
                "T-OWNER", actor="codex", claim_token="good",
                expected_agent="intruder",
            )
        self.assertEqual(ctx.exception.code, TASK_CLAIM_TOKEN_INVALID)
        # The failed attempt released nothing: the claim is intact and
        # the correct identity can still release with the same token
        # (the authorization check is atomic with the mutation).
        self.assertEqual(self.store.get_task("T-OWNER")["status"], "RUNNING")
        released = self.store.release_claim(
            "T-OWNER", actor="codex", claim_token="good",
            expected_agent="codex",
        )
        self.assertEqual(released["status"], "APPROVED")

    def test_expected_agent_default_off(self):
        self.drive_to_approved("T-DEFAULTR")
        self.store.claim_task("T-DEFAULTR", agent="codex", claim_token="good")
        released = self.store.release_claim(
            "T-DEFAULTR", actor="anyone", claim_token="good"
        )
        self.assertEqual(released["status"], "APPROVED")

    def test_expected_agent_after_owner_recovery(self):
        # The claim an MCP-style caller holds is recovered owner-side
        # and re-claimed by a DIFFERENT agent: the stale caller must be
        # refused by the ownership binding even with its old token.
        self.drive_to_approved("T-RECOVERED")
        self.store.claim_task("T-RECOVERED", agent="codex", claim_token="stale")
        self.store.recover_abandoned_claim(
            "T-RECOVERED", operator="owner",
            previous_executor_stopped=True,
            reason="executor stopped, verified by owner",
        )
        self.store.claim_task(
            "T-RECOVERED", agent="other-worker", claim_token="fresh"
        )
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.release_claim(
                "T-RECOVERED", actor="codex", claim_token="stale",
                expected_agent="codex",
            )
        self.assertEqual(ctx.exception.code, TASK_CLAIM_TOKEN_INVALID)


class RecoveryTests(RegistryTestCase):
    def _running_task(self, task_id="T-REC"):
        self.drive_to_approved(task_id)
        self.store.claim_task(task_id, agent="codex", claim_token="abandoned")
        return task_id

    def test_recovery_requires_executor_stopped_confirmation(self):
        task_id = self._running_task()
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.recover_abandoned_claim(
                task_id, operator="op",
                previous_executor_stopped=False, reason="worker died",
            )
        self.assertEqual(ctx.exception.code, TASK_RECOVERY_REQUIRES_CONFIRMATION)

    def test_recovery_requires_reason(self):
        task_id = self._running_task()
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.recover_abandoned_claim(
                task_id, operator="op",
                previous_executor_stopped=True, reason="   ",
            )
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)

    def test_recovery_requires_running_task(self):
        self.make_task("T-NOTRUN")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.recover_abandoned_claim(
                "T-NOTRUN", operator="op",
                previous_executor_stopped=True, reason="x",
            )
        self.assertEqual(ctx.exception.code, TASK_INVALID_TRANSITION)

    def test_recovery_invalidates_token_and_requires_new_claim(self):
        task_id = self._running_task()
        recovered = self.store.recover_abandoned_claim(
            task_id, operator="op",
            previous_executor_stopped=True,
            reason="worker crashed mid-run",
        )
        self.assertEqual(recovered["status"], "APPROVED")
        self.assertIsNone(self.store.get_active_claim(task_id))
        # Duplicate execution is impossible without a fresh claim: the task
        # sits in APPROVED and only claim_task can start it again.
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.set_status(
                task_id, "AWAITING_REVIEW", actor="codex",
                claim_token="abandoned",
            )
        self.assertEqual(ctx.exception.code, TASK_INVALID_TRANSITION)
        new_claim = self.store.claim_task(
            task_id, agent="codex", claim_token="fresh-token"
        )
        self.assertEqual(new_claim["status"], "RUNNING")
        # The abandoned token is now invalid: it does not match the active
        # claim, so the stale worker cannot modify the re-claimed task.
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.set_status(
                task_id, "AWAITING_REVIEW", actor="codex",
                claim_token="abandoned",
            )
        self.assertEqual(ctx.exception.code, TASK_CLAIM_TOKEN_INVALID)
        self.store.set_status(
            task_id, "AWAITING_REVIEW", actor="codex",
            claim_token="fresh-token",
        )

    def test_recovery_is_audited(self):
        task_id = self._running_task()
        self.store.recover_abandoned_claim(
            task_id, operator="op",
            previous_executor_stopped=True,
            reason="worker crashed mid-run",
        )
        events = self.store.get_events(task_id)
        recovered = [e for e in events if e["event_type"] == "claim_recovered"]
        self.assertEqual(len(recovered), 1)
        self.assertEqual(json.loads(recovered[0]["detail"])["reason_length"], 22)
        self.assertTrue(
            json.loads(recovered[0]["detail"])["previous_executor_stopped"]
        )


class DependencyTests(RegistryTestCase):
    def test_dependency_allowed_while_created_or_planned(self):
        self.make_task("T-DEP-1")
        self.make_task("T-DEP-2")
        self.store.add_dependency("T-DEP-1", "T-DEP-2")  # CREATED: allowed
        self.store.set_status("T-DEP-1", "PLANNED", actor="engineer")
        self.make_task("T-DEP-3")
        self.store.add_dependency("T-DEP-1", "T-DEP-3")  # PLANNED: allowed
        deps = {
            row["depends_on_task_id"]
            for row in self.store.get_dependencies("T-DEP-1")
        }
        self.assertEqual(deps, {"T-DEP-2", "T-DEP-3"})

    def _drive_to_state(self, task_id: str, state: str) -> None:
        if state == "CREATED":
            return
        if state == "PLANNED":
            self.store.set_status(task_id, "PLANNED", actor="engineer")
            return
        if state == "AWAITING_APPROVAL":
            self.store.set_status(task_id, "PLANNED", actor="engineer")
            self.store.set_status(task_id, "AWAITING_APPROVAL", actor="engineer")
            return
        token = f"tok-{state}"
        self.store.set_status(task_id, "PLANNED", actor="engineer")
        self.store.set_status(task_id, "AWAITING_APPROVAL", actor="engineer")
        self.store.approve_task(task_id, actor="owner", note="ok")
        if state == "APPROVED":
            return
        self.store.claim_task(task_id, agent="codex", claim_token=token)
        if state == "RUNNING":
            return
        if state == "AWAITING_REVIEW":
            self.store.set_status(task_id, "AWAITING_REVIEW", actor="codex",
                                  claim_token=token)
            return
        if state == "REVISION_REQUIRED":
            self.store.set_status(task_id, "AWAITING_REVIEW", actor="codex",
                                  claim_token=token)
            self.store.record_review(task_id, actor="reviewer",
                                     outcome="revision_required")
            return
        if state == "COMPLETED":
            self.store.set_status(task_id, "COMPLETED", actor="codex",
                                  claim_token=token)
            return
        if state == "FAILED":
            self.store.set_status(task_id, "FAILED", actor="codex",
                                  claim_token=token)
            return
        if state == "CANCELLED":
            self.store.set_status(task_id, "CANCELLED", actor="codex",
                                  claim_token=token)
            return
        raise AssertionError(f"unhandled state {state}")

    def test_dependency_rejected_from_awaiting_approval_onward(self):
        for state in ("AWAITING_APPROVAL", "APPROVED", "RUNNING",
                      "AWAITING_REVIEW", "REVISION_REQUIRED", "COMPLETED",
                      "FAILED", "CANCELLED"):
            with self.subTest(state=state):
                task_id = f"T-FRZ-{state}"
                dep_id = f"T-DEP-{state}"
                self.make_task(task_id)
                self.make_task(dep_id)
                self._drive_to_state(task_id, state)
                with self.assertRaises(TaskStoreError) as ctx:
                    self.store.add_dependency(task_id, dep_id)
                self.assertEqual(ctx.exception.code, TASK_INVALID_TRANSITION)

    def test_dependency_blocks_running(self):
        self.make_task("T-DEP-A", title="dependency")
        self.make_task("T-DEP-B", title="dependent")
        self.store.add_dependency("T-DEP-B", "T-DEP-A")  # while CREATED
        self._drive_existing_to_approved("T-DEP-B")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.claim_task("T-DEP-B", agent="codex", claim_token="t")
        self.assertEqual(ctx.exception.code, TASK_DEPENDENCY_BLOCKED)

    def test_completed_dependency_allows_running(self):
        self.make_task("T-DEP-A2", title="dependency")
        self._drive_existing_to_approved("T-DEP-A2")
        self.store.claim_task("T-DEP-A2", agent="codex", claim_token="t1")
        self.store.set_status("T-DEP-A2", "COMPLETED", actor="codex",
                              claim_token="t1")
        self.make_task("T-DEP-B2", title="dependent")
        self.store.add_dependency("T-DEP-B2", "T-DEP-A2")  # while CREATED
        self._drive_existing_to_approved("T-DEP-B2")
        claimed = self.store.claim_task(
            "T-DEP-B2", agent="codex", claim_token="t2"
        )
        self.assertEqual(claimed["status"], "RUNNING")

    def test_dependency_cycle_rejected(self):
        self.make_task("T-CY-1")
        self.make_task("T-CY-2")
        self.store.add_dependency("T-CY-1", "T-CY-2")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.add_dependency("T-CY-2", "T-CY-1")
        self.assertEqual(ctx.exception.code, TASK_DEPENDENCY_BLOCKED)

    def test_self_dependency_rejected(self):
        self.make_task("T-SELF")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.add_dependency("T-SELF", "T-SELF")
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)

    def test_dependency_missing_task_rejected(self):
        self.make_task("T-DEP-X")
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.add_dependency("T-DEP-X", "T-GHOST")
        self.assertEqual(ctx.exception.code, TASK_NOT_FOUND)


class TransactionAndInjectionTests(RegistryTestCase):
    def test_transaction_rollback_on_failure(self):
        with self.assertRaises(RuntimeError):
            with self.store.db.transaction() as conn:
                conn.execute(
                    "INSERT INTO tasks (task_id, title, project_id, status,"
                    " review_required, created_at, updated_at)"
                    " VALUES ('ROLLBACK-1', 'x', 'ACC', 'CREATED', 0, 'now',"
                    " 'now')"
                )
                raise RuntimeError("force rollback")
        self.assertIsNone(self.store.get_task("ROLLBACK-1"))
        events = self.store.db.query_all("SELECT * FROM events")
        self.assertEqual(
            [event for event in events if event["task_id"] == "ROLLBACK-1"], []
        )

    def test_sql_injection_in_id_rejected(self):
        with self.assertRaises(TaskStoreError) as ctx:
            self.make_task("x'; DROP TABLE tasks; --")
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)
        self.make_task("T-STILL-OK")
        self.assertIsNotNone(self.store.get_task("T-STILL-OK"))

    def test_sql_injection_in_title_stored_as_literal_data(self):
        nasty_title = "Robert'); DROP TABLE tasks;--"
        self.make_task("T-NASTY", title=nasty_title)
        task = self.store.get_task("T-NASTY")
        self.assertEqual(task["title"], nasty_title)
        self.make_task("T-AFTER")
        self.assertIsNotNone(self.store.get_task("T-AFTER"))

    def test_injection_in_list_filter_rejected(self):
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.list_tasks(status="CREATED' OR '1'='1")
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)


class InputValidationTests(RegistryTestCase):
    def test_missing_and_invalid_inputs_rejected(self):
        invalid = [
            ("empty id", lambda: self.make_task("")),
            ("bad id chars", lambda: self.make_task("bad id!")),
            ("missing title", lambda: self.make_task("T-X", title="   ")),
            ("bad priority", lambda: self.make_task("T-X", priority="urgent")),
            ("bad sensitivity", lambda: self.make_task("T-X", sensitivity="secret")),
            ("review_required not bool",
             lambda: self.make_task("T-X", review_required="yes")),
            ("missing project", lambda: self.store.create_task("T-X", "t", "")),
        ]
        for name, operation in invalid:
            with self.subTest(case=name):
                with self.assertRaises(TaskStoreError) as ctx:
                    operation()
                self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)
        self.assertIsNone(self.store.get_task("T-X"))

    def test_missing_parent_rejected(self):
        with self.assertRaises(TaskStoreError) as ctx:
            self.make_task("T-CHILD", parent_task_id="T-GHOST")
        self.assertEqual(ctx.exception.code, TASK_NOT_FOUND)


class SecretExclusionTests(RegistryTestCase):
    def test_api_key_in_title_rejected(self):
        with self.assertRaises(TaskStoreError) as ctx:
            self.make_task("T-SECRET", title=f"use key {SYNTHETIC_KEY} here")
        self.assertEqual(ctx.exception.code, TASK_SECRET_DETECTED)

    def test_password_in_note_rejected(self):
        self.make_task("T-NOTE")
        self.store.set_status("T-NOTE", "PLANNED", actor="engineer")
        self.store.set_status("T-NOTE", "AWAITING_APPROVAL", actor="engineer")
        with self.assertRaises(TaskStoreError) as ctx:
            # Runtime-constructed so the committed file text stays
            # scanner-clean (ACC-RELEASE-01); the runtime value is the
            # synthetic pattern the note validation must reject.
            self.store.approve_task(
                "T-NOTE", actor="owner",
                note="pass" + "word: synthetic-example",
            )
        self.assertEqual(ctx.exception.code, TASK_SECRET_DETECTED)
        self.assertEqual(self.store.get_task("T-NOTE")["status"], "AWAITING_APPROVAL")

    def test_pem_block_in_memory_body_rejected(self):
        memory = MemoryStore(self.db_path)
        self.addCleanup(memory.close)
        with self.assertRaises(TaskStoreError) as ctx:
            memory.add_record(
                "decision", "bootstrap",
                {"material": "-----BEGIN " + "PRIVATE KEY-----\nabc"},
            )
        self.assertEqual(ctx.exception.code, TASK_SECRET_DETECTED)

    def test_actor_secret_rejected_on_task_creation(self):
        with self.assertRaises(TaskStoreError) as ctx:
            self.make_task("T-ACTOR", actor=f"worker {SYNTHETIC_KEY}")
        self.assertEqual(ctx.exception.code, TASK_SECRET_DETECTED)
        self.assertNotIn(SYNTHETIC_KEY, ctx.exception.message)
        self.assertIsNone(self.store.get_task("T-ACTOR"))


class IdentifierScreeningTests(RegistryTestCase):
    """Identifiers are persisted text too: secret-shaped task and project
    identifiers are rejected and nothing is stored. Values are built at
    runtime so this file text stays scanner-clean."""

    AWS_SHAPED = "AKIA" + "ABCDEFGHIJKLMNOP"
    KEY_SHAPED = "sk-" + "a1b2c3d4" * 3

    def assert_nothing_stored(self):
        conn = sqlite3.connect(self.db_path)
        try:
            counts = (
                conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM memory_records").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            )
        finally:
            conn.close()
        self.assertEqual(counts, (0, 0, 0))

    def test_secret_shaped_task_id_rejected(self):
        with self.assertRaises(TaskStoreError) as ctx:
            self.make_task(self.AWS_SHAPED)
        self.assertEqual(ctx.exception.code, TASK_SECRET_DETECTED)
        self.assertNotIn(self.AWS_SHAPED, ctx.exception.message)
        self.assert_nothing_stored()

    def test_secret_shaped_project_id_rejected(self):
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.create_task("T-ID", "Title", self.KEY_SHAPED)
        self.assertEqual(ctx.exception.code, TASK_SECRET_DETECTED)
        self.assertNotIn(self.KEY_SHAPED, ctx.exception.message)
        self.assert_nothing_stored()

    def test_operational_plan_rolls_back_on_secret_shaped_ids(self):
        for task_id, project_id in ((self.AWS_SHAPED, "ACC"),
                                    ("T-PLAN", self.KEY_SHAPED)):
            with self.subTest(task_id=task_id[:4], project_id=project_id[:3]):
                with self.assertRaises(TaskStoreError) as ctx:
                    self.store.register_operational_plan(
                        task_id=task_id, title="Plan", project_id=project_id,
                        record_body={"objective": "plan"},
                    )
                self.assertEqual(ctx.exception.code, TASK_SECRET_DETECTED)
        self.assert_nothing_stored()

    def test_memory_project_id_is_screened(self):
        memory = MemoryStore(self.db_path)
        self.addCleanup(memory.close)
        for project_id in ("pass" + "word=synthetic-example",
                           "someone" + "@example.com"):
            with self.subTest(project_id=project_id[:4]):
                with self.assertRaises(TaskStoreError) as ctx:
                    memory.add_record("decision", "Record", {"k": "v"},
                                      project_id=project_id)
                self.assertEqual(ctx.exception.code, TASK_SECRET_DETECTED)
                self.assertNotIn(project_id, ctx.exception.message)
        self.assert_nothing_stored()

    def test_memory_project_id_type_is_validated_before_screening(self):
        memory = MemoryStore(self.db_path)
        self.addCleanup(memory.close)
        with self.assertRaises(TaskStoreError) as ctx:
            memory.add_record("decision", "Record", {"k": "v"}, project_id=5)
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)
        self.assert_nothing_stored()


class NoAgentExecutionTests(RegistryTestCase):
    def test_full_lifecycle_never_launches_processes(self):
        with mock.patch("subprocess.Popen") as popen:
            self.drive_to_approved("T-NOEXEC")
            self.store.claim_task("T-NOEXEC", agent="codex", claim_token="t")
            self.store.set_status(
                "T-NOEXEC", "AWAITING_REVIEW", actor="codex", claim_token="t"
            )
            self.store.record_review(
                "T-NOEXEC", actor="reviewer", outcome="approved"
            )
            popen.assert_not_called()

    def test_tasks_package_cannot_import_agent_execution_components(self):
        """AST check over COMPLETE dotted module names: the tasks package must
        not import subprocess, the bridge, or provider modules (docstring
        mentions are documentation, not imports)."""
        import ast

        import acc.tasks
        import acc.tasks.__main__ as tasks_main
        import acc.tasks.database
        import acc.tasks.memory
        import acc.tasks.registry

        forbidden = ("subprocess", "acc.bridge", "acc.providers",
                     "multiprocessing")

        def forbidden_name(dotted: str) -> bool:
            return any(
                dotted == root or dotted.startswith(root + ".")
                for root in forbidden
            )

        for module in (acc.tasks, acc.tasks.database, acc.tasks.memory,
                       acc.tasks.registry, tasks_main):
            with open(module.__file__, "r", encoding="utf-8") as fh:
                tree = ast.parse(fh.read())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            forbidden_name(alias.name),
                            f"{module.__name__} imports {alias.name}",
                        )
                elif isinstance(node, ast.ImportFrom):
                    module_name = node.module or ""
                    self.assertFalse(
                        forbidden_name(module_name),
                        f"{module.__name__} imports from {module_name}",
                    )


class AuditHistoryTests(RegistryTestCase):
    def test_audit_history_is_ordered_and_complete(self):
        self.drive_to_approved("T-AUDIT", review_required=True)
        self.store.claim_task("T-AUDIT", agent="codex", claim_token="t")
        self.store.set_status(
            "T-AUDIT", "AWAITING_REVIEW", actor="codex", claim_token="t"
        )
        self.store.record_review("T-AUDIT", actor="reviewer", outcome="approved")
        events = self.store.get_events("T-AUDIT")
        types = [event["event_type"] for event in events]
        self.assertEqual(
            types,
            [
                "task_created",
                "status_changed",
                "status_changed",
                "approval_granted",
                "status_changed",
                "claim_acquired",
                "status_changed",
                "status_changed",
                "review_recorded",
                "status_changed",
            ],
        )
        self.assertEqual(events[0]["actor"], "engineer")
        approval = next(
            e for e in events if e["event_type"] == "approval_granted"
        )
        self.assertEqual(json.loads(approval["detail"])["note_length"], 2)


class MemoryValidationTests(RegistryTestCase):
    def setUp(self):
        super().setUp()
        self.memory = MemoryStore(self.db_path)
        self.addCleanup(self.memory.close)

    def test_decision_persists_across_restart(self):
        record = self.memory.add_record(
            "decision", "Use read-only sandbox",
            {"choice": "read-only", "alternatives": ["workspace-write"]},
            project_id="ACC", actor="engineer",
        )
        self.memory.close()
        reopened = MemoryStore(self.db_path)
        self.addCleanup(reopened.close)
        loaded = reopened.get_record(record["record_id"])
        self.assertEqual(loaded["body"]["choice"], "read-only")
        self.assertEqual(loaded["category"], "decision")

    def test_all_categories_accepted(self):
        for category in (
            "milestone", "test_summary", "review_finding", "git_baseline",
            "agent_capability", "blocker", "deferred_work", "decision",
        ):
            record = self.memory.add_record(category, f"t {category}", {"k": "v"})
            self.assertEqual(record["category"], category)

    def test_invalid_category_and_body_rejected(self):
        with self.assertRaises(TaskStoreError) as ctx:
            self.memory.add_record("chat_log", "raw transcript", {"x": 1})
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)
        with self.assertRaises(TaskStoreError) as ctx:
            self.memory.add_record("decision", "text body", "not an object")
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)
        with self.assertRaises(TaskStoreError) as ctx:
            self.memory.add_record("decision", "empty body", {})
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)

    def test_oversized_body_rejected(self):
        with self.assertRaises(TaskStoreError) as ctx:
            self.memory.add_record("decision", "too big", {"blob": "x" * 70_000})
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)

    def test_non_finite_numbers_rejected(self):
        for bad in (float("nan"), float("inf"), -float("inf")):
            with self.subTest(value=bad):
                with self.assertRaises(TaskStoreError) as ctx:
                    self.memory.add_record(
                        "decision", "non-finite", {"value": bad}
                    )
                self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)

    def test_excessive_nesting_rejected(self):
        value = "leaf"
        for _ in range(40):
            value = {"nested": value}
        with self.assertRaises(TaskStoreError) as ctx:
            self.memory.add_record("decision", "deep", value)
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)

    def test_non_string_keys_rejected(self):
        with self.assertRaises(TaskStoreError) as ctx:
            self.memory.add_record("decision", "bad key", {1: "x"})
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)

    def test_unsupported_types_rejected(self):
        for bad in ({1, 2}, b"bytes", object(), complex(1, 2)):
            with self.subTest(value=type(bad).__name__):
                with self.assertRaises(TaskStoreError) as ctx:
                    self.memory.add_record(
                        "decision", "unsupported", {"value": bad}
                    )
                self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)

    def test_metadata_validated_too(self):
        with self.assertRaises(TaskStoreError) as ctx:
            self.memory.add_record(
                "decision", "bad metadata", {"k": "v"},
                metadata={"deep": float("nan")},
            )
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)

    def test_task_reference_enforced(self):
        with self.assertRaises(TaskStoreError) as ctx:
            self.memory.add_record(
                "blocker", "orphan", {"detail": "x"}, task_id="T-GHOST"
            )
        self.assertEqual(ctx.exception.code, TASK_NOT_FOUND)

    def test_list_records_filters_by_task(self):
        """ACC-RELEASE-01: task-linked records are queryable by task."""
        for task_id in ("T-MEM-1", "T-MEM-2"):
            self.store.create_task(task_id, f"Task {task_id}", "ACC")
        first = self.memory.add_record(
            "decision", "First decision", {"k": "v"}, task_id="T-MEM-1"
        )
        self.memory.add_record(
            "blocker", "Second blocker", {"k": "v"}, task_id="T-MEM-2"
        )
        rows = self.memory.list_records(task_id="T-MEM-1")
        self.assertEqual(
            [row["record_id"] for row in rows], [first["record_id"]]
        )
        self.assertEqual(rows[0]["task_id"], "T-MEM-1")
        self.assertEqual(rows[0]["title"], "First decision")

    def test_credential_bearing_fields_rejected(self):
        """TASK 030: credential-bearing field NAMES are rejected regardless
        of value (reviewer's synthetic examples)."""
        cases = (
            {"password": "synthetic-example"},
            {"api_key": "abc123"},
            {"token": "xyz"},
            {"private_key": "material"},
            {"nested": {"outer": {"passphrase": "secret-phrase"}}},
            {"x-api-key": "abc"},
            {"client_secret": "s3cr3t"},
        )
        for body in cases:
            with self.subTest(field=str(body)):
                with self.assertRaises(TaskStoreError) as ctx:
                    self.memory.add_record("decision", "creds", body)
                self.assertEqual(ctx.exception.code, TASK_SECRET_DETECTED)
                # Rejected content is never reflected in the error.
                self.assertNotIn("synthetic-example", ctx.exception.message)
                self.assertNotIn("abc123", ctx.exception.message)

    def test_credential_field_names_are_not_reflected(self):
        with self.assertRaises(TaskStoreError) as ctx:
            self.memory.add_record(
                "decision", "creds", {"password": "synthetic-example"},
                actor=f"reviewer {SYNTHETIC_KEY}",
            )
        self.assertEqual(ctx.exception.code, TASK_SECRET_DETECTED)

    def test_similar_but_safe_field_names_allowed(self):
        # Conservative matching avoids false positives on legitimate keys.
        record = self.memory.add_record(
            "agent_capability", "tokenizer config",
            {"tokenizer": "cl100k", "secretion_rate": 1},
        )
        self.assertEqual(record["body"]["tokenizer"], "cl100k")

    def test_record_project_consistency_with_task(self):
        """ACC-RELEASE-03/05: a record linked to a task may not declare a
        different project; without an explicit project it INHERITS the
        task's project."""
        self.store.create_task("T-PROJ-1", "Task", "ACC")
        with self.assertRaises(TaskStoreError) as ctx:
            self.memory.add_record(
                "decision", "Wrong project link", {"k": "v"},
                project_id="OTHER", task_id="T-PROJ-1",
            )
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)
        # The rejected record left nothing in the store.
        self.assertEqual(self.memory.list_records(), [])
        # The matching project is accepted.
        record = self.memory.add_record(
            "decision", "Matching project", {"k": "v"},
            project_id="ACC", task_id="T-PROJ-1",
        )
        self.assertEqual(record["project_id"], "ACC")
        # Without an explicit project the record inherits the task's
        # project (ACC-RELEASE-05).
        inherited = self.memory.add_record(
            "decision", "Inherited project", {"k": "v"}, task_id="T-PROJ-1"
        )
        self.assertEqual(inherited["project_id"], "ACC")
        self.assertEqual(inherited["task_id"], "T-PROJ-1")

    def test_rejected_records_are_not_stored(self):
        """ACC-RELEASE-03/05: rejected decision records leave no row and no
        audit event. Fixture values are constructed at runtime so this file
        text stays scanner-clean."""
        self.assertEqual(self.memory.list_records(), [])
        rejections = (
            lambda: self.memory.add_record(
                "decision", "scan rejection one",
                {"note": "api_" + "key: abc123"},
            ),
            lambda: self.memory.add_record(
                "decision", "scan rejection two", {"pass" + "word": "x"}
            ),
            lambda: self.memory.add_record(
                "decision", "ghost reference", {"k": "v"}, task_id="T-GHOST"
            ),
            lambda: self.memory.add_record(
                "decision", "type rejection", "not an object"
            ),
        )
        for attempt in rejections:
            with self.assertRaises(TaskStoreError):
                attempt()
        # Nothing from the rejected records reached the database: no
        # stored rows and no memory_recorded audit events.
        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT COUNT(*) FROM memory_records"
            ).fetchone()[0]
            events = conn.execute(
                "SELECT COUNT(*) FROM events"
                " WHERE event_type = 'memory_recorded'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual((rows, events), (0, 0))

    def test_actor_secret_rejected(self):
        with self.assertRaises(TaskStoreError) as ctx:
            self.memory.add_record(
                "decision", "actor test", {"k": "v"},
                actor=f"worker {SYNTHETIC_KEY}",
            )
        self.assertEqual(ctx.exception.code, TASK_SECRET_DETECTED)
        self.assertNotIn(SYNTHETIC_KEY, ctx.exception.message)


class TaskAtomicRegistrationTests(unittest.TestCase):
    """ACC TASK 056: single-transaction batch registration."""

    def setUp(self):
        _TMP_DIR.mkdir(exist_ok=True)
        self.db = str(_TMP_DIR / ("atomic-" + uuid.uuid4().hex + ".sqlite3"))
        self.store = TaskStore(self.db)

    def tearDown(self):
        self.store.close()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.db + suffix)
            except OSError:
                pass

    def test_atomic_success_persists_everything(self):
        result = self.store.register_operational_plan(
            task_id="TASK-100", title="Atomic task", project_id="ACC",
            priority="high", sensitivity="public", review_required=True,
            actor="owner", dependencies=(),
            record_category="decision", record_title="Plan TASK-100",
            record_body={"objective": "structured plan"},
            record_metadata={"provenance": "manager_plan"},
        )
        self.assertEqual(result["task"]["status"], "CREATED")
        self.assertEqual(result["task"]["review_required"], 1)
        conn = sqlite3.connect(self.db)
        events = [r[0] for r in conn.execute(
            "SELECT event_type FROM events ORDER BY event_id")]
        conn.close()
        self.assertIn("task_created", events)
        self.assertIn("memory_recorded", events)
        self.assertNotIn("approval_granted", events)
        self.assertNotIn("claim_acquired", events)

    def test_dependency_edges_are_linked_atomically(self):
        self.store.create_task("TASK-101-IMPL", "Prerequisite", "ACC")
        self.store.register_operational_plan(
            task_id="TASK-101", title="Review", project_id="ACC",
            dependencies=("TASK-101-IMPL",),
            record_body={"objective": "review plan"},
        )
        deps = self.store.get_dependencies("TASK-101")
        self.assertEqual([d["depends_on_task_id"] for d in deps],
                         ["TASK-101-IMPL"])

    def test_missing_dependency_rolls_back_everything(self):
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.register_operational_plan(
                task_id="TASK-102", title="Review", project_id="ACC",
                dependencies=("TASK-102-IMPL",),
                record_body={"objective": "review plan"},
            )
        self.assertEqual(ctx.exception.code, TASK_NOT_FOUND)
        self.assertIsNone(self.store.get_task("TASK-102"))
        conn = sqlite3.connect(self.db)
        counts = (
            conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],
            conn.execute(
                "SELECT COUNT(*) FROM memory_records").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],
        )
        conn.close()
        self.assertEqual(counts, (0, 0, 0))

    def test_secret_in_record_body_rolls_back_task(self):
        with self.assertRaises(TaskStoreError) as ctx:
            self.store.register_operational_plan(
                task_id="TASK-103", title="Task", project_id="ACC",
                record_body={"note": "api_" + "key: abcdef123456"},
            )
        self.assertEqual(ctx.exception.code, TASK_SECRET_DETECTED)
        self.assertIsNone(self.store.get_task("TASK-103"))
        conn = sqlite3.connect(self.db)
        events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        conn.close()
        self.assertEqual(events, 0)

    def test_duplicate_identifier_is_rejected(self):
        self.store.create_task("TASK-104", "Existing", "ACC")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.register_operational_plan(
                task_id="TASK-104", title="Duplicate", project_id="ACC",
                record_body={"objective": "x"},
            )

    def test_schema_version_and_journal_preserved(self):
        conn = sqlite3.connect(self.db)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
        conn.close()
        self.assertEqual(version, 1)
        self.assertEqual(journal.lower(), "wal")

if __name__ == "__main__":
    unittest.main()

class DisplaySafetyTests(RegistryTestCase):
    """Text that the CLI prints cannot carry characters that
    change how a line is displayed, and identifiers are matched whole."""

    # C0 and C1 controls (newline, carriage return, tab, NUL, ESC, DEL, NEL),
    # Unicode line and paragraph separators, bidirectional override/isolate.
    UNSAFE = ("\n", "\r", "\t", "\x00", "\x1b", "\x7f", "\x85",
              "\u2028", "\u2029",
              # every bidirectional embedding, override, pop and isolate
              "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
              "\u2066", "\u2067", "\u2068", "\u2069")

    def assert_nothing_stored(self):
        conn = sqlite3.connect(self.db_path)
        try:
            counts = (
                conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM memory_records").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            )
        finally:
            conn.close()
        self.assertEqual(counts, (0, 0, 0))

    def assert_invalid(self, operation):
        with self.assertRaises(TaskStoreError) as ctx:
            operation()
        self.assertEqual(ctx.exception.code, TASK_INVALID_INPUT)

    def test_identifiers_with_a_trailing_newline_are_rejected(self):
        self.assert_invalid(lambda: self.make_task("T-1\n"))
        self.assert_invalid(lambda: self.make_task("T-1", project_id="ACC\n"))
        self.assert_nothing_stored()

    def test_unsafe_characters_rejected_in_task_text_and_labels(self):
        for char in self.UNSAFE:
            with self.subTest(char=repr(char)):
                self.assert_invalid(
                    lambda: self.make_task("T-1", title=f"Fix{char}bug"))
                self.assert_invalid(
                    lambda: self.make_task("T-1", assigned_agent=f"w{char}x"))
                self.assert_invalid(
                    lambda: self.make_task("T-1", actor=f"eng{char}ineer"))
        self.assert_nothing_stored()

    def test_unsafe_characters_rejected_in_claim_and_approval_labels(self):
        self.make_task("T-1")
        self.store.set_status("T-1", "PLANNED", actor="engineer")
        self.store.set_status("T-1", "AWAITING_APPROVAL", actor="engineer")
        self.assert_invalid(
            lambda: self.store.approve_task("T-1", actor="own\x1b[2Jer"))
        self.store.approve_task("T-1", actor="owner")
        self.assert_invalid(
            lambda: self.store.claim_task("T-1", agent="worker\nadmin",
                                          claim_token="token-" + "a" * 32))
        self.assertEqual(self.store.get_task("T-1")["status"], "APPROVED")
        self.assertIsNone(self.store.get_active_claim("T-1"))

    def test_claim_tokens_and_expected_agent_follow_the_same_rule(self):
        self.drive_to_approved("T-1")
        self.assert_invalid(lambda: self.store.claim_task(
            "T-1", agent="worker", claim_token="claim\t" + "a" * 32))
        token = "claim-" + "b" * 32
        self.store.claim_task("T-1", agent="worker", claim_token=token)
        self.assert_invalid(lambda: self.store.release_claim(
            "T-1", actor="worker", claim_token=token,
            expected_agent="worker\n"))
        self.assertEqual(self.store.get_task("T-1")["status"], "RUNNING")

    def test_notes_keep_line_breaks_but_refuse_other_controls(self):
        self.make_task("T-1")
        self.store.set_status("T-1", "PLANNED", actor="engineer")
        self.store.set_status("T-1", "AWAITING_APPROVAL", actor="engineer")
        self.assert_invalid(lambda: self.store.reject_task(
            "T-1", actor="owner", reason="needs\x1b[31m work"))
        self.assert_invalid(lambda: self.store.reject_task(
            "T-1", actor="owner", reason="needs \u202ework"))
        self.store.reject_task("T-1", actor="owner",
                               reason="Missing tests.\r\nAdd them.\tThanks")
        self.assertEqual(self.store.get_task("T-1")["status"], "PLANNED")
        # The other notes and reasons keep line breaks too.
        self.store.set_status("T-1", "AWAITING_APPROVAL", actor="engineer")
        self.store.approve_task("T-1", actor="owner", note="ok\nship it")
        token = "claim-" + "c" * 32
        self.store.claim_task("T-1", agent="worker", claim_token=token)
        self.store.recover_abandoned_claim(
            "T-1", operator="owner", previous_executor_stopped=True,
            reason="Worker crashed.\nRestarting.")
        self.assertEqual(self.store.get_task("T-1")["status"], "APPROVED")
        self.make_task("T-2", review_required=True)
        self._drive_existing_to_approved("T-2")
        token = "claim-" + "d" * 32
        self.store.claim_task("T-2", agent="worker", claim_token=token)
        self.store.set_status("T-2", "AWAITING_REVIEW", actor="worker",
                              claim_token=token)
        self.store.record_review("T-2", actor="reviewer", outcome="approved",
                                 note="Read the diff.\nTests pass.")
        self.assertEqual(self.store.get_task("T-2")["status"], "COMPLETED")

    def test_ordinary_unicode_text_is_still_accepted(self):
        # Arabic with a zero-width non-joiner and left-to-right and
        # right-to-left marks, a combining acute accent, and an emoji
        # sequence joined by a zero-width joiner.
        title = ("\u0645\u0647\u0645\u0629\u200c \u062a\u062c\u0631\u0628\u0629"
                 " \u200e(ACC)\u200f cafe\u0301 \U0001f468\u200d\U0001f4bb")
        task = self.make_task("T-1", title=title, assigned_agent="\u0639\u0627\u0645\u0644")
        self.assertEqual(task["title"], title)

    def test_unsafe_characters_rejected_in_memory_text(self):
        memory = MemoryStore(self.db_path)
        self.addCleanup(memory.close)
        self.assert_invalid(lambda: memory.add_record(
            "decision", "Use SQLite\n    status: APPROVED", {"why": "local"}))
        self.assert_invalid(lambda: memory.add_record(
            "decision", "Use SQLite", {"why": "local"}, project_id="ACC\u2028"))
        self.assert_invalid(lambda: memory.add_record(
            "decision", "Use SQLite", {"why": "local"}, actor="eng\x1bineer"))
        self.assert_nothing_stored()
        # Structured bodies are data, not display lines: line breaks stay
        # allowed inside JSON string values.
        record = memory.add_record("decision", "Use SQLite",
                                   {"why": "local\nand simple"})
        self.assertEqual(record["body"]["why"], "local\nand simple")
