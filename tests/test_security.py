"""Security regressions for the local operator boundary."""

import contextlib
import io
import secrets
import unittest
from pathlib import Path

from acc.tasks import TaskStore, TaskStoreError
from acc.tasks.__main__ import main
from tests.test_tasks_registry import make_db_path


class OperatorTests(unittest.TestCase):
    def setUp(self):
        self.store = TaskStore(make_db_path(self))
        self.addCleanup(self.store.close)
        self.store.create_task("DEMO", "Greeting", "PROJECT", assigned_agent="worker")
        for state in ("PLANNED", "AWAITING_APPROVAL"):
            self.store.set_status("DEMO", state, actor="manager")

    def test_worker_cannot_approve(self):
        for actor in (" Worker ", "", None):
            with self.assertRaises(TaskStoreError):
                self.store.approve_task("DEMO", actor=actor)
        self.assertEqual(self.store.get_task("DEMO")["status"], "AWAITING_APPROVAL")

    def test_approver_cannot_claim_unassigned_task(self):
        # Unassigned on purpose: on an assigned task the assigned-agent check
        # would also reject the approver and hide a regression of this rule.
        self.store.create_task("SEP", "Separation", "PROJECT")
        for state in ("PLANNED", "AWAITING_APPROVAL"):
            self.store.set_status("SEP", state, actor="manager")
        self.store.approve_task("SEP", actor="owner")
        for agent in ("owner", " OWNER "):
            with self.assertRaises(TaskStoreError) as ctx:
                self.store.claim_task("SEP", agent=agent,
                                      claim_token=secrets.token_hex(16))
            self.assertIn("approver cannot claim", ctx.exception.message)
        self.assertEqual(self.store.get_task("SEP")["status"], "APPROVED")
        self.assertIsNone(self.store.get_active_claim("SEP"))
        self.assertNotIn("claim_acquired",
                         [e["event_type"] for e in self.store.get_events("SEP")])
        self.store.claim_task("SEP", agent="worker",
                              claim_token=secrets.token_hex(16))

    def test_claim_secret_is_private_and_single_use(self):
        token = secrets.token_hex(32)
        self.store.approve_task("DEMO", actor="owner")
        self.store.claim_task("DEMO", agent="worker", claim_token=token)
        self.assertNotIn("claim_token", self.store.get_active_claim("DEMO"))
        row = self.store.db.query_one("SELECT claim_token FROM task_claims")
        self.assertNotEqual(row["claim_token"], token)
        self.store.release_claim("DEMO", actor="worker", claim_token=token)
        self.assertNotIn(token[:8], str(self.store.get_events("DEMO")))
        with self.assertRaises(TaskStoreError):
            self.store.claim_task("DEMO", agent="worker", claim_token=token)

    def test_legacy_token_option_is_rejected_without_echo(self):
        stderr = io.StringIO()
        token = secrets.token_hex(32)
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            main(["claim", "--id", "DEMO", "--agent", "worker", "--token", token])
        self.assertNotIn(token, stderr.getvalue())

    def test_manifest_paths_are_explicit_regular_files(self):
        root = Path(__file__).resolve().parents[1]
        # Validate every file allowlist present in this tree
        # (ACC-RELEASE-07): release-files.txt is the development-repository
        # manifest; public-files.txt is the reviewed allowlist for the
        # minimal source-only distribution. A list absent from this tree
        # (release-files.txt in the public source) is skipped.
        for allowlist_name in ("release-files.txt", "public-files.txt"):
            allowlist = root / allowlist_name
            if not allowlist.is_file():
                continue
            entries = allowlist.read_text(encoding="utf-8").splitlines()
            self.assertEqual(entries, sorted(set(entries)), allowlist_name)
            for entry in entries:
                path = root / entry
                self.assertTrue(path.is_file() and not path.is_symlink())
                self.assertEqual(
                    path.resolve().relative_to(root).as_posix(), entry
                )
