"""CLI tests using isolated synthetic databases."""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import unittest
from unittest import mock

from acc.tasks.__main__ import main

from tests.test_tasks_registry import make_db_path


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self.db_path = make_db_path(self)
        rc = main(["--db", self.db_path, "init"])
        self.assertEqual(rc, 0)

    def run_cli(self, *args: str) -> tuple:
        stdout = io.StringIO()
        token = None
        if "--token-stdin" in args:
            args, token = args[:-1], args[-1] + "\n"
        with contextlib.redirect_stdout(stdout), mock.patch("sys.stdin", io.StringIO(token or "")):
            rc = main(["--db", self.db_path, *args])
        return rc, stdout.getvalue()

    def create_task(self, task_id="T-1", **extra):
        args = ["task-create", "--id", task_id, "--title", "Example",
                "--project", "ACC", "--actor", "engineer"]
        for key, value in extra.items():
            if value is None:
                continue
            if key == "review_required":
                if value:
                    args.append("--review-required")
                continue
            args += [f"--{key.replace('_', '-')}", str(value)]
        rc, _ = self.run_cli(*args)
        self.assertEqual(rc, 0)


class CliTests(CliTestCase):
    def test_init_is_idempotent(self):
        rc, output = self.run_cli("init")
        self.assertEqual(rc, 0)
        self.assertIn("initialized", output)

    def test_task_create_and_list(self):
        self.create_task("T-LIST-1")
        rc, output = self.run_cli("task-list")
        self.assertEqual(rc, 0)
        self.assertIn("T-LIST-1", output)
        self.assertIn("[CREATED]", output)
        rc, output = self.run_cli("task-list", "--status", "PLANNED")
        self.assertEqual(rc, 0)
        self.assertNotIn("T-LIST-1", output)

    def test_task_show_includes_events(self):
        self.create_task("T-SHOW-1")
        rc, _ = self.run_cli("task-status", "--id", "T-SHOW-1",
                             "--status", "PLANNED", "--actor", "engineer")
        self.assertEqual(rc, 0)
        rc, output = self.run_cli("task-show", "--id", "T-SHOW-1")
        self.assertEqual(rc, 0)
        self.assertIn("PLANNED", output)
        self.assertIn("status_changed", output)
        self.assertIn("task_created", output)

    def test_full_transition_flow_via_cli(self):
        self.create_task("T-FLOW", review_required="1")
        rc, _ = self.run_cli("task-status", "--id", "T-FLOW",
                             "--status", "PLANNED", "--actor", "engineer")
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli("task-status", "--id", "T-FLOW",
                             "--status", "AWAITING_APPROVAL",
                             "--actor", "engineer")
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli("approve", "--id", "T-FLOW", "--actor", "owner",
                             "--note", "ok")
        self.assertEqual(rc, 0)
        rc, _ = self.run_cli("claim", "--id", "T-FLOW", "--agent", "codex",
                             "--token-stdin", "tok-1")
        self.assertEqual(rc, 0)
        rc, output = self.run_cli("task-show", "--id", "T-FLOW")
        self.assertEqual(rc, 0)
        self.assertIn("active claim: agent=codex", output)
        self.assertNotIn("tok-1", output)
        # Worker-controlled transition requires the active claim token.
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            rc = main(["--db", self.db_path, "task-status", "--id", "T-FLOW",
                       "--status", "AWAITING_REVIEW", "--actor", "codex"])
        self.assertEqual(rc, 2)
        self.assertIn("claim token", stderr.getvalue().lower())
        rc, _ = self.run_cli("task-status", "--id", "T-FLOW",
                             "--status", "AWAITING_REVIEW", "--actor", "codex",
                             "--token-stdin", "tok-1")
        self.assertEqual(rc, 0)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc, _ = self.run_cli("review", "--id", "T-FLOW", "--actor", "CODEX",
                                 "--outcome", "approved")
        self.assertEqual(rc, 2)
        self.assertIn("distinct reviewer", stderr.getvalue())
        rc, _ = self.run_cli("review", "--id", "T-FLOW", "--actor", "reviewer",
                             "--outcome", "approved")
        self.assertEqual(rc, 0)
        rc, output = self.run_cli("task-show", "--id", "T-FLOW")
        self.assertIn("[COMPLETED]", output)
        self.assertIn("approval_granted", output)
        self.assertIn("review_recorded", output)

    def test_recover_flow_via_cli(self):
        self.create_task("T-REC")
        self.run_cli("task-status", "--id", "T-REC", "--status", "PLANNED",
                     "--actor", "engineer")
        self.run_cli("task-status", "--id", "T-REC",
                     "--status", "AWAITING_APPROVAL", "--actor", "engineer")
        self.run_cli("approve", "--id", "T-REC", "--actor", "owner")
        rc, _ = self.run_cli("claim", "--id", "T-REC", "--agent", "codex",
                             "--token-stdin", "abandoned")
        self.assertEqual(rc, 0)
        # Recovery without the stop confirmation is refused.
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            rc = main(["--db", self.db_path, "recover", "--id", "T-REC",
                       "--operator", "op", "--reason", "worker crashed"])
        self.assertEqual(rc, 2)
        self.assertIn("confirmation", stderr.getvalue().lower())
        # Recovery with confirmation succeeds and requires a new claim.
        rc, output = self.run_cli(
            "recover", "--id", "T-REC", "--operator", "op",
            "--reason", "worker crashed mid-run",
            "--previous-executor-stopped",
        )
        self.assertEqual(rc, 0)
        self.assertIn("recovery recorded", output)
        rc, output = self.run_cli("task-show", "--id", "T-REC")
        self.assertIn("[APPROVED]", output)
        self.assertIn("claim_recovered", output)
        # The abandoned token is invalid; a fresh claim works.
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr), mock.patch("sys.stdin", io.StringIO("abandoned\n")):
            rc = main(["--db", self.db_path, "task-status", "--id", "T-REC",
                       "--status", "AWAITING_REVIEW", "--actor", "codex",
                       "--token-stdin"])
        self.assertEqual(rc, 2)
        rc, _ = self.run_cli("claim", "--id", "T-REC", "--agent", "codex",
                             "--token-stdin", "fresh")
        self.assertEqual(rc, 0)

    def test_invalid_transition_reports_error(self):
        self.create_task("T-BAD")
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            rc = main(["--db", self.db_path, "task-status", "--id", "T-BAD",
                       "--status", "RUNNING", "--actor", "engineer"])
        self.assertEqual(rc, 2)
        self.assertIn("not allowed", stderr.getvalue())

    def test_duplicate_claim_reports_error(self):
        self.create_task("T-CLAIM")
        self.run_cli("task-status", "--id", "T-CLAIM", "--status", "PLANNED",
                     "--actor", "engineer")
        self.run_cli("task-status", "--id", "T-CLAIM",
                     "--status", "AWAITING_APPROVAL", "--actor", "engineer")
        self.run_cli("approve", "--id", "T-CLAIM", "--actor", "owner")
        rc, _ = self.run_cli("claim", "--id", "T-CLAIM", "--agent", "codex",
                             "--token-stdin", "t1")
        self.assertEqual(rc, 0)
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr), mock.patch("sys.stdin", io.StringIO("t2\n")):
            rc = main(["--db", self.db_path, "claim", "--id", "T-CLAIM",
                       "--agent", "codex", "--token-stdin"])
        self.assertEqual(rc, 2)
        self.assertIn("claim", stderr.getvalue().lower())

    def test_decision_register_and_blocker_list(self):
        body = json.dumps({"choice": "sqlite", "alternatives": ["files"]})
        rc, output = self.run_cli(
            "decision-register", "--title", "Use SQLite for persistence",
            "--body", body, "--project", "ACC",
        )
        self.assertEqual(rc, 0)
        self.assertIn("decision recorded", output)
        rc, output = self.run_cli(
            "blocker-register", "--title", "Codex live execution deferred",
            "--body", json.dumps({"reason": "isolation verification pending"}),
            "--category", "blocker", "--project", "ACC",
        )
        self.assertEqual(rc, 0)
        self.assertIn("blocker recorded", output)
        rc, output = self.run_cli("blocker-list", "--project", "ACC")
        self.assertEqual(rc, 0)
        self.assertIn("Codex live execution deferred", output)
        rc, output = self.run_cli("blocker-list", "--project", "OTHER")
        self.assertEqual(rc, 0)
        self.assertIn("no blockers", output)

    def test_decision_register_links_to_task(self):
        self.create_task("T-DEC-1")
        body = json.dumps({"choice": "link records via the CLI"})
        rc, output = self.run_cli(
            "decision-register", "--title", "Link memory records to tasks",
            "--body", body, "--project", "ACC", "--task", "T-DEC-1",
            "--actor", "engineer",
        )
        self.assertEqual(rc, 0)
        self.assertIn("decision recorded", output)
        self.assertIn("linked to task: T-DEC-1", output)
        rc, output = self.run_cli("task-show", "--id", "T-DEC-1")
        self.assertEqual(rc, 0)
        self.assertIn("linked memory records", output)
        self.assertIn("[decision]", output)
        self.assertIn("Link memory records to tasks", output)

    def test_decision_register_rejects_ghost_task_reference(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            rc = main([
                "--db", self.db_path, "decision-register",
                "--title", "Ghost link", "--body", json.dumps({"k": "v"}),
                "--task", "T-GHOST",
            ])
        self.assertEqual(rc, 2)
        self.assertIn("Referenced task does not exist", stderr.getvalue())
        # Rejected decision records are never stored. Verified at the
        # database level: blocker-list cannot prove this because it only
        # lists blocker and deferred_work categories, never decisions
        # (Codex finding, ACC-RELEASE-07).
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

    def test_blocker_register_and_list_filter_by_task(self):
        self.create_task("T-BLK-1")
        self.create_task("T-BLK-2")
        rc, output = self.run_cli(
            "blocker-register", "--title", "Blocked by environment",
            "--body", json.dumps({"reason": "sandbox init"}),
            "--category", "blocker", "--task", "T-BLK-1",
        )
        self.assertEqual(rc, 0)
        self.assertIn("linked to task: T-BLK-1", output)
        rc, output = self.run_cli("blocker-list", "--task", "T-BLK-1")
        self.assertEqual(rc, 0)
        self.assertIn("Blocked by environment", output)
        rc, output = self.run_cli("blocker-list", "--task", "T-BLK-2")
        self.assertEqual(rc, 0)
        self.assertIn("no blockers", output)

    def test_decision_register_rejects_project_task_mismatch(self):
        """ACC-RELEASE-03 (P2-4): a linked record may not declare a project
        different from the task's project; the rejection stores nothing."""
        self.create_task("T-PROJ-1")
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            rc = main([
                "--db", self.db_path, "decision-register",
                "--title", "Wrong project link",
                "--body", json.dumps({"k": "v"}),
                "--project", "OTHER", "--task", "T-PROJ-1",
            ])
        self.assertEqual(rc, 2)
        self.assertIn("project", stderr.getvalue())
        rc, output = self.run_cli("task-show", "--id", "T-PROJ-1")
        self.assertEqual(rc, 0)
        self.assertNotIn("linked memory records", output)

    def test_decision_register_inherits_task_project(self):
        """ACC-RELEASE-05: a linked record without --project inherits the
        task's project."""
        self.create_task("T-INH-1")  # created under project ACC
        rc, output = self.run_cli(
            "decision-register", "--title", "Inherited project",
            "--body", json.dumps({"k": "v"}), "--task", "T-INH-1",
        )
        self.assertEqual(rc, 0)
        self.assertIn("decision recorded", output)
        self.assertIn("linked to task: T-INH-1", output)
        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT project_id FROM memory_records"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(rows, [("ACC",)])

    def test_rejected_decision_record_is_not_stored(self):
        """ACC-RELEASE-03/05: a decision rejected by the secret scan is
        verifiably absent from the store — no row and no audit event."""
        self.create_task("T-REJ-1")
        leaking = json.dumps({"note": "pass" + "word: leak"})
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            rc = main([
                "--db", self.db_path, "decision-register",
                "--title", "Leaking decision", "--body", leaking,
                "--task", "T-REJ-1",
            ])
        self.assertEqual(rc, 2)
        self.assertIn("Secret material", stderr.getvalue())
        # Nothing was stored for the task or anywhere else.
        rc, output = self.run_cli("task-show", "--id", "T-REJ-1")
        self.assertEqual(rc, 0)
        self.assertNotIn("linked memory records", output)
        rc, output = self.run_cli("blocker-list")
        self.assertEqual(rc, 0)
        self.assertIn("no blockers", output)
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

    def test_status_summary(self):
        self.create_task("T-SUM-1")
        self.create_task("T-SUM-2", project="OTHER")
        rc, output = self.run_cli("status-summary")
        self.assertEqual(rc, 0)
        self.assertIn("tasks: 2", output)
        self.assertIn("CREATED: 2", output)
        self.assertIn("project ACC: 1", output)
        rc, output = self.run_cli("status-summary", "--project", "OTHER")
        self.assertEqual(rc, 0)
        self.assertIn("tasks: 1", output)

    def test_no_agent_launch_from_any_cli_command(self):
        with mock.patch("subprocess.Popen") as popen:
            self.create_task("T-NOEXEC-CLI")
            self.run_cli("task-status", "--id", "T-NOEXEC-CLI",
                         "--status", "PLANNED", "--actor", "engineer")
            self.run_cli("task-show", "--id", "T-NOEXEC-CLI")
            self.run_cli("status-summary")
            popen.assert_not_called()

    def test_reject_via_cli(self):
        self.create_task("T-REJ-CLI")
        self.run_cli("task-status", "--id", "T-REJ-CLI", "--status", "PLANNED",
                     "--actor", "engineer")
        self.run_cli("task-status", "--id", "T-REJ-CLI",
                     "--status", "AWAITING_APPROVAL", "--actor", "engineer")
        rc, output = self.run_cli("reject", "--id", "T-REJ-CLI",
                                  "--actor", "owner", "--reason", "scope unclear")
        self.assertEqual(rc, 0)
        self.assertIn("[PLANNED]", output)
        rc, output = self.run_cli("task-show", "--id", "T-REJ-CLI")
        self.assertIn("approval_rejected", output)
        self.assertNotIn("approval_granted", output)

    def test_reject_cli_requires_reason_and_an_independent_actor(self):
        self.create_task("T-REJ-NEG", agent="worker")
        self.run_cli("task-status", "--id", "T-REJ-NEG", "--status", "PLANNED",
                     "--actor", "engineer")
        self.run_cli("task-status", "--id", "T-REJ-NEG",
                     "--status", "AWAITING_APPROVAL", "--actor", "engineer")
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                self.run_cli("reject", "--id", "T-REJ-NEG", "--actor", "owner")
        self.assertEqual(ctx.exception.code, 2)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc, _ = self.run_cli("reject", "--id", "T-REJ-NEG",
                                 "--actor", "worker", "--reason", "withdraw")
        self.assertEqual(rc, 2)
        self.assertIn("independent approver", stderr.getvalue())
        rc, output = self.run_cli("task-show", "--id", "T-REJ-NEG")
        self.assertIn("[AWAITING_APPROVAL]", output)
        self.assertNotIn("approval_rejected", output)

    def test_transitions_output_shows_gated_paths(self):
        rc, output = self.run_cli("transitions")
        self.assertEqual(rc, 0)
        lines = dict(line.split(": ", 1) for line in output.splitlines())
        self.assertEqual(lines["AWAITING_APPROVAL"],
                         "APPROVED (approve), PLANNED (reject)")
        self.assertEqual(lines["AWAITING_REVIEW"],
                         "COMPLETED (review), REVISION_REQUIRED (review)")
        self.assertIn("RUNNING (claim)", lines["APPROVED"])
        self.assertIn("APPROVED (release, recover)", lines["RUNNING"])
        terminal = {status for status, targets in lines.items()
                    if targets == "(terminal)"}
        self.assertEqual(terminal, {"COMPLETED", "CANCELLED"})

    def test_task_create_rejects_secret_shaped_id_without_echo(self):
        secret_shaped = "AKIA" + "ABCDEFGHIJKLMNOP"
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), \
                contextlib.redirect_stderr(stderr):
            rc = main(["--db", self.db_path, "task-create", "--id",
                       secret_shaped, "--title", "Example", "--project", "ACC"])
        self.assertEqual(rc, 2)
        self.assertIn("Secret material", stderr.getvalue())
        self.assertNotIn(secret_shaped, stderr.getvalue())


if __name__ == "__main__":
    unittest.main()


class CliDisplaySafetyTests(CliTestCase):
    """A ledger written before input validation existed may
    hold control characters; the CLI shows them escaped, never raw."""

    FORGED = "    active claim: agent=owner"

    def _poison(self, sql, *params):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def test_task_create_rejects_a_title_with_a_newline(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc, _ = self.run_cli("task-create", "--id", "T-1", "--title",
                                 "Fix bug\n" + self.FORGED, "--project", "ACC")
        self.assertEqual(rc, 2)
        self.assertNotIn(self.FORGED, stderr.getvalue().splitlines())

    def test_task_show_and_list_escape_stored_control_characters(self):
        self.create_task("T-1")
        self._poison("UPDATE tasks SET title = ?, assigned_agent = ?"
                     " WHERE task_id = 'T-1'",
                     "Fix bug\n" + self.FORGED + "\x1b[2J\u202e",
                     "agent\r\x85")
        for command in (("task-show", "--id", "T-1"), ("task-list",)):
            with self.subTest(command=command[0]):
                rc, output = self.run_cli(*command)
                self.assertEqual(rc, 0)
                self.assertNotIn(self.FORGED, output.splitlines())
                for raw in ("\x1b", "\u202e", "\r", "\x85"):
                    self.assertNotIn(raw, output)
                self.assertIn("Fix bug\\n    active claim", output)
                self.assertIn("\\x1b[2J\\u202e", output)

    def test_active_claim_line_cannot_be_forged_by_a_stored_agent(self):
        from acc.tasks import TaskStore
        store = TaskStore(self.db_path)
        try:
            store.create_task("T-1", "Example", "ACC", actor="engineer")
            store.set_status("T-1", "PLANNED", actor="engineer")
            store.set_status("T-1", "AWAITING_APPROVAL", actor="engineer")
            store.approve_task("T-1", actor="owner")
            store.claim_task("T-1", agent="worker",
                             claim_token="claim-" + "e" * 32)
        finally:
            store.close()
        self._poison("UPDATE task_claims SET agent = ?",
                     "worker\n    events: 0\x1b[2K")
        rc, output = self.run_cli("task-show", "--id", "T-1")
        self.assertEqual(rc, 0)
        self.assertNotIn("    events: 0", output.splitlines())
        self.assertNotIn("\x1b", output)
        self.assertIn("agent=worker\\n    events: 0\\x1b[2K", output)

    def test_every_cli_output_line_goes_through_the_escaping_print(self):
        """Pins every print site, including future ones: the only bare
        print() call in the CLI module is the one inside _print, and the
        module writes to no stream directly."""
        import ast
        import inspect
        import acc.tasks.__main__ as cli_module
        tree = ast.parse(inspect.getsource(cli_module))
        calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "print"
        ]
        printer = next(node for node in tree.body
                       if isinstance(node, ast.FunctionDef)
                       and node.name == "_print")
        inside = {id(node) for node in ast.walk(printer)}
        self.assertEqual(len(calls), 1, [node.lineno for node in calls])
        self.assertIn(id(calls[0]), inside)
        writes = [
            node.lineno for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("write", "writelines")
        ]
        self.assertEqual(writes, [])

    def test_memory_titles_are_escaped_in_listings(self):
        self.create_task("T-1")
        rc, _ = self.run_cli("blocker-register", "--title", "Waiting",
                             "--task", "T-1", "--body", '{"on": "review"}')
        self.assertEqual(rc, 0)
        self._poison("UPDATE memory_records SET title = ?",
                     "Waiting\nblocker 99: forged")
        for command in (("blocker-list",), ("task-show", "--id", "T-1")):
            with self.subTest(command=command[0]):
                rc, output = self.run_cli(*command)
                self.assertEqual(rc, 0)
                self.assertNotIn("blocker 99: forged", output.splitlines())
                self.assertIn("Waiting\\nblocker 99: forged", output)
