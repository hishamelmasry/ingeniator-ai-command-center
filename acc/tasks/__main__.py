"""Local operator CLI for the Ingeniator AI task registry."""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from typing import Optional

from acc.tasks import (
    DEFAULT_DB_PATH,
    STATUSES,
    TRANSITIONS,
    Database,
    MemoryStore,
    TaskStore,
    TaskStoreError,
)
from acc.policy import escape_display_controls
from acc.tasks.errors import TASK_CLAIM_TOKEN_INVALID
from acc.tasks.registry import GATED_TRANSITIONS


def _print(text: str = "", *, file=None) -> None:
    """Print one line. Stored text may predate input validation, so control
    characters are shown escaped and cannot add lines, colors or reordering.
    """
    print(escape_display_controls(text), file=file)


def _open_task_store(db_path: Optional[str]) -> TaskStore:
    return TaskStore(db_path)


def _open_memory_store(db_path: Optional[str]) -> MemoryStore:
    return MemoryStore(db_path)


def _print_task(task: dict) -> None:
    _print(
        f"{task['task_id']}  [{task['status']}]  priority={task['priority']}"
        f"  sensitivity={task['sensitivity']}"
        f"  review={'yes' if task['review_required'] else 'no'}"
        f"  project={task['project_id']}"
        + (f"  agent={task['assigned_agent']}" if task["assigned_agent"] else "")
    )
    _print(f"    title: {task['title']}")
    _print(f"    created: {task['created_at']}  updated: {task['updated_at']}")


def _cmd_init(args) -> int:
    database = Database(args.db)  # initializes the schema; nothing else needed
    database.close()
    _print(f"database initialized: {args.db or DEFAULT_DB_PATH}")
    return 0


def _cmd_task_create(args) -> int:
    store = _open_task_store(args.db)
    try:
        task = store.create_task(
            args.id,
            args.title,
            args.project,
            assigned_agent=args.agent,
            priority=args.priority,
            sensitivity=args.sensitivity,
            parent_task_id=args.parent,
            review_required=args.review_required,
            actor=args.actor,
        )
    finally:
        store.close()
    _print_task(task)
    return 0


def _cmd_task_list(args) -> int:
    store = _open_task_store(args.db)
    try:
        tasks = store.list_tasks(project_id=args.project, status=args.status)
    finally:
        store.close()
    if not tasks:
        _print("no tasks")
        return 0
    for task in tasks:
        _print_task(task)
    return 0


def _cmd_task_show(args) -> int:
    store = _open_task_store(args.db)
    try:
        task = store.get_task(args.id)
        if task is None:
            _print(f"task not found: {args.id}", file=sys.stderr)
            return 1
        dependencies = store.get_dependencies(args.id)
        claim = store.get_active_claim(args.id)
        events = store.get_events(args.id)
    finally:
        store.close()
    _print_task(task)
    if task["parent_task_id"]:
        _print(f"    parent: {task['parent_task_id']}")
    if dependencies:
        _print("    dependencies:")
        for dep in dependencies:
            _print(f"      - {dep['depends_on_task_id']}")
    if claim:
        _print(f"    active claim: agent={claim['agent']}")
    _print(f"    events: {len(events)}")
    for event in events:
        detail = event["detail"] or ""
        _print(f"      {event['occurred_at']}  {event['event_type']}  {detail}")
    memory = _open_memory_store(args.db)
    try:
        records = memory.list_records(task_id=args.id)
    finally:
        memory.close()
    if records:
        _print("    linked memory records:")
        for record in records:
            _print(
                f"      - [{record['category']}] {record['record_id']}:"
                f" {record['title']}"
            )
    return 0


def _read_claim_token(args) -> Optional[str]:
    if not args.token_stdin:
        return None
    if sys.stdin.isatty():
        token = getpass.getpass("Claim token: ")
    else:
        token = sys.stdin.readline(131).rstrip("\r\n")
    if not token.strip() or len(token) > 128:
        raise TaskStoreError(
            TASK_CLAIM_TOKEN_INVALID, "Invalid claim token on standard input."
        )
    return token


def _cmd_task_status(args) -> int:
    token = _read_claim_token(args)
    store = _open_task_store(args.db)
    try:
        task = store.set_status(
            args.id, args.status, actor=args.actor, claim_token=token
        )
    finally:
        store.close()
    _print_task(task)
    return 0


def _cmd_approve(args) -> int:
    store = _open_task_store(args.db)
    try:
        task = store.approve_task(args.id, actor=args.actor, note=args.note or "")
    finally:
        store.close()
    _print_task(task)
    return 0


def _cmd_reject(args) -> int:
    store = _open_task_store(args.db)
    try:
        task = store.reject_task(args.id, actor=args.actor, reason=args.reason)
    finally:
        store.close()
    _print_task(task)
    return 0


def _cmd_review(args) -> int:
    store = _open_task_store(args.db)
    try:
        task = store.record_review(
            args.id, actor=args.actor, outcome=args.outcome, note=args.note or ""
        )
    finally:
        store.close()
    _print_task(task)
    return 0


def _cmd_claim(args) -> int:
    token = _read_claim_token(args)
    store = _open_task_store(args.db)
    try:
        task = store.claim_task(args.id, agent=args.agent, claim_token=token)
    finally:
        store.close()
    _print_task(task)
    return 0


def _cmd_release(args) -> int:
    token = _read_claim_token(args)
    store = _open_task_store(args.db)
    try:
        task = store.release_claim(
            args.id, actor=args.actor, claim_token=token
        )
    finally:
        store.close()
    _print_task(task)
    return 0


def _cmd_recover(args) -> int:
    store = _open_task_store(args.db)
    try:
        task = store.recover_abandoned_claim(
            args.id,
            operator=args.operator,
            previous_executor_stopped=args.previous_executor_stopped,
            reason=args.reason,
        )
    finally:
        store.close()
    _print_task(task)
    _print("recovery recorded; a new claim with a new token is required")
    return 0


def _cmd_decision_register(args) -> int:
    return _register_memory_record(args, "decision")


def _cmd_blocker_register(args) -> int:
    return _register_memory_record(args, args.category)


def _register_memory_record(args, category: str) -> int:
    store = _open_memory_store(args.db)
    try:
        body = json.loads(args.body)
        record = store.add_record(
            category, args.title, body,
            project_id=args.project, task_id=args.task, actor=args.actor,
        )
    finally:
        store.close()
    _print(f"{category} recorded: record_id={record['record_id']}")
    if args.task:
        _print(f"linked to task: {args.task}")
    return 0


def _cmd_blocker_list(args) -> int:
    store = _open_memory_store(args.db)
    try:
        records = store.list_records(
            category="blocker", project_id=args.project, task_id=args.task
        )
        deferred = store.list_records(
            category="deferred_work", project_id=args.project, task_id=args.task
        )
    finally:
        store.close()
    for record in records:
        _print(f"blocker {record['record_id']}: {record['title']}")
    for record in deferred:
        _print(f"deferred {record['record_id']}: {record['title']}")
    if not records and not deferred:
        _print("no blockers or deferred work recorded")
    return 0


def _cmd_status_summary(args) -> int:
    store = _open_task_store(args.db)
    try:
        summary = store.project_summary(project_id=args.project)
    finally:
        store.close()
    _print(f"tasks: {summary['tasks']}")
    for status, count in sorted(summary["by_status"].items()):
        _print(f"  {status}: {count}")
    for project, count in sorted(summary["by_project"].items()):
        _print(f"  project {project}: {count}")
    return 0


class OperatorParser(argparse.ArgumentParser):
    def error(self, message):
        # Invalid arguments may contain sensitive values.
        super().error("Invalid arguments. Use --help for the command syntax.")


def build_parser() -> argparse.ArgumentParser:
    parser = OperatorParser(
        prog="acc.tasks",
        description="Ingeniator AI task queue and engineering memory "
        "(local bookkeeping only; never launches agents).",
    )
    parser.add_argument("--db", default=None, help="Database path override.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser("init", help="Initialize the database.")
    init_parser.set_defaults(func=_cmd_init)

    create_parser = subparsers.add_parser("task-create", help="Create a task.")
    create_parser.add_argument("--id", required=True)
    create_parser.add_argument("--title", required=True)
    create_parser.add_argument("--project", required=True)
    create_parser.add_argument("--agent", default=None)
    create_parser.add_argument(
        "--priority", default="medium",
        choices=["low", "medium", "high", "critical"],
    )
    create_parser.add_argument(
        "--sensitivity", default="public", choices=["public", "private", "sensitive"]
    )
    create_parser.add_argument("--parent", default=None)
    create_parser.add_argument("--review-required", action="store_true")
    create_parser.add_argument("--actor", default=None)
    create_parser.set_defaults(func=_cmd_task_create)

    list_parser = subparsers.add_parser("task-list", help="List tasks.")
    list_parser.add_argument("--project", default=None)
    list_parser.add_argument("--status", default=None, choices=STATUSES)
    list_parser.set_defaults(func=_cmd_task_list)

    show_parser = subparsers.add_parser("task-show", help="Inspect one task.")
    show_parser.add_argument("--id", required=True)
    show_parser.set_defaults(func=_cmd_task_show)

    status_parser = subparsers.add_parser(
        "task-status", help="Apply a valid status transition."
    )
    status_parser.add_argument("--id", required=True)
    status_parser.add_argument("--status", required=True, choices=STATUSES)
    status_parser.add_argument("--actor", required=True)
    status_parser.add_argument(
        "--token-stdin", action="store_true",
        help="Read the claim token from standard input for transitions out of RUNNING.",
    )
    status_parser.set_defaults(func=_cmd_task_status)

    approve_parser = subparsers.add_parser(
        "approve", help="Record approval (AWAITING_APPROVAL -> APPROVED)."
    )
    approve_parser.add_argument("--id", required=True)
    approve_parser.add_argument(
        "--actor", required=True,
        help="Approver attribution label (operator-supplied; not an "
        "authenticated identity).",
    )
    approve_parser.add_argument("--note", default="")
    approve_parser.set_defaults(func=_cmd_approve)

    reject_parser = subparsers.add_parser(
        "reject", help="Record a rejected approval (AWAITING_APPROVAL -> PLANNED)."
    )
    reject_parser.add_argument("--id", required=True)
    reject_parser.add_argument(
        "--actor", required=True,
        help="Approver attribution label (operator-supplied; not an "
        "authenticated identity).",
    )
    reject_parser.add_argument("--reason", required=True)
    reject_parser.set_defaults(func=_cmd_reject)

    review_parser = subparsers.add_parser(
        "review", help="Record a review outcome (approved | revision_required)."
    )
    review_parser.add_argument("--id", required=True)
    review_parser.add_argument(
        "--actor", required=True,
        help="Reviewer attribution label (operator-supplied; not an "
        "authenticated identity).",
    )
    review_parser.add_argument(
        "--outcome", required=True, choices=["approved", "revision_required"]
    )
    review_parser.add_argument("--note", default="")
    review_parser.set_defaults(func=_cmd_review)

    claim_parser = subparsers.add_parser(
        "claim", help="Acquire the single execution claim (APPROVED -> RUNNING)."
    )
    claim_parser.add_argument("--id", required=True)
    claim_parser.add_argument("--agent", required=True)
    claim_parser.add_argument("--token-stdin", action="store_true", required=True)
    claim_parser.set_defaults(func=_cmd_claim)

    release_parser = subparsers.add_parser(
        "release", help="Release the active execution claim (claim token required)."
    )
    release_parser.add_argument("--id", required=True)
    release_parser.add_argument("--actor", required=True)
    release_parser.add_argument("--token-stdin", action="store_true", required=True)
    release_parser.set_defaults(func=_cmd_release)

    recover_parser = subparsers.add_parser(
        "recover",
        help="Manual recovery of an abandoned claim (operator must confirm "
        "the previous executor has stopped and give a reason).",
    )
    recover_parser.add_argument("--id", required=True)
    recover_parser.add_argument("--operator", required=True)
    recover_parser.add_argument("--reason", required=True)
    recover_parser.add_argument(
        "--previous-executor-stopped", action="store_true",
        help="Required operator confirmation that the previous executor "
        "has stopped.",
    )
    recover_parser.set_defaults(func=_cmd_recover)

    decision_parser = subparsers.add_parser(
        "decision-register", help="Register an engineering decision record."
    )
    decision_parser.add_argument("--title", required=True)
    decision_parser.add_argument(
        "--body", required=True, help="JSON object with structured metadata."
    )
    decision_parser.add_argument("--project", default=None)
    decision_parser.add_argument(
        "--task", default=None,
        help="Link the record to an existing task ID (the record inherits "
        "the task's project).",
    )
    decision_parser.add_argument("--actor", default=None)
    decision_parser.set_defaults(func=_cmd_decision_register)

    blocker_parser = subparsers.add_parser(
        "blocker-register", help="Register a blocker or deferred-work record."
    )
    blocker_parser.add_argument("--title", required=True)
    blocker_parser.add_argument(
        "--body", required=True, help="JSON object with structured metadata."
    )
    blocker_parser.add_argument(
        "--category", default="blocker", choices=["blocker", "deferred_work"]
    )
    blocker_parser.add_argument("--project", default=None)
    blocker_parser.add_argument(
        "--task", default=None,
        help="Link the record to an existing task ID.",
    )
    blocker_parser.add_argument("--actor", default=None)
    blocker_parser.set_defaults(func=_cmd_blocker_register)

    blocker_parser = subparsers.add_parser(
        "blocker-list", help="List blockers and deferred work."
    )
    blocker_parser.add_argument("--project", default=None)
    blocker_parser.add_argument(
        "--task", default=None,
        help="Only records linked to this task ID.",
    )
    blocker_parser.set_defaults(func=_cmd_blocker_list)

    summary_parser = subparsers.add_parser(
        "status-summary", help="Project status summary."
    )
    summary_parser.add_argument("--project", default=None)
    summary_parser.set_defaults(func=_cmd_status_summary)

    transitions_parser = subparsers.add_parser(
        "transitions", help="Print the allowed state transitions."
    )
    transitions_parser.set_defaults(func=_print_transitions)

    return parser


def _print_transitions(args) -> int:
    for status, targets in TRANSITIONS.items():
        shown = sorted(targets) + [
            f"{target} ({command})"
            for target, command in sorted(GATED_TRANSITIONS.get(status, {}).items())
        ]
        _print(f"{status}: {', '.join(shown) if shown else '(terminal)'}")
    return 0


def main(argv: Optional[list] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except TaskStoreError as exc:
        _print(f"error: {exc}", file=sys.stderr)
        return 2
    except json.JSONDecodeError:
        _print("error: --body must be a valid JSON object", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
