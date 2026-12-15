"""SQLite database layer for the ACC task registry and engineering memory
(ACC TASK 026, hardened per ACC TASK 028).

- Database location: ``<workspace>/data/acc.sqlite3`` (the ``data/`` directory
  is gitignored). Paths are restricted to the approved ignored workspace
  directories (``data/`` and ``tests/.tmp/``); traversal, symlinks, and
  reparse points are rejected (``TASK_DB_PATH_REJECTED``).
- Schema initialization and the schema-version update are ATOMIC: all DDL and
  the ``user_version`` write happen inside a single BEGIN IMMEDIATE
  transaction, so an interrupted or failing initialization leaves no partial
  schema and version 0.
- Every connection enables ``PRAGMA foreign_keys = ON`` and WAL journaling;
  durability settings (synchronous=FULL, the SQLite default) are preserved.
- All statements are parameterized; callers never interpolate values into SQL.
- A transaction helper provides BEGIN IMMEDIATE / COMMIT / ROLLBACK.
- The audit ``events`` table is append-only, enforced by SQLite triggers.

Credentials are never stored: title/body/notes are scanned for secret
material by the registry before they reach this layer.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from typing import Iterator, Optional

from acc.tasks.errors import (
    TASK_DB_PATH_REJECTED,
    TASK_DB_UNSUPPORTED,
    TaskStoreError,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = REPO_ROOT / "data" / "acc.sqlite3"

SCHEMA_VERSION = 1
_BUSY_TIMEOUT_MS = 2000

# Approved locations for prototype databases: the ignored workspace data
# directory and the test scratch directory.
_APPROVED_DB_ROOTS = (REPO_ROOT / "data", REPO_ROOT / "tests" / ".tmp")

_REPARSE_POINT_FLAG = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

# Atomic schema: every statement is IF NOT EXISTS, executed inside one
# transaction together with the version write.
_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tasks (
        task_id          TEXT PRIMARY KEY,
        title            TEXT NOT NULL,
        project_id       TEXT NOT NULL,
        assigned_agent   TEXT,
        priority         TEXT NOT NULL DEFAULT 'medium'
                         CHECK (priority IN ('low', 'medium', 'high', 'critical')),
        sensitivity      TEXT NOT NULL DEFAULT 'public'
                         CHECK (sensitivity IN ('public', 'private', 'sensitive')),
        parent_task_id   TEXT REFERENCES tasks(task_id),
        status           TEXT NOT NULL DEFAULT 'CREATED'
                         CHECK (status IN (
                             'CREATED', 'PLANNED', 'AWAITING_APPROVAL', 'APPROVED',
                             'RUNNING', 'AWAITING_REVIEW', 'REVISION_REQUIRED',
                             'COMPLETED', 'FAILED', 'CANCELLED')),
        review_required  INTEGER NOT NULL DEFAULT 0 CHECK (review_required IN (0, 1)),
        created_at       TEXT NOT NULL,
        updated_at       TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task_dependencies (
        task_id            TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        depends_on_task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        created_at         TEXT NOT NULL,
        PRIMARY KEY (task_id, depends_on_task_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task_claims (
        claim_id     INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id      TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
        agent        TEXT NOT NULL,
        claim_token  TEXT NOT NULL UNIQUE,
        claimed_at   TEXT NOT NULL,
        released_at  TEXT
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_active_claim_per_task
        ON task_claims(task_id) WHERE released_at IS NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_records (
        record_id   INTEGER PRIMARY KEY AUTOINCREMENT,
        category    TEXT NOT NULL CHECK (category IN (
                        'decision', 'milestone', 'test_summary', 'review_finding',
                        'git_baseline', 'agent_capability', 'blocker',
                        'deferred_work')),
        title       TEXT NOT NULL,
        body        TEXT NOT NULL CHECK (length(body) <= 65536),
        metadata    TEXT,
        project_id  TEXT,
        task_id     TEXT REFERENCES tasks(task_id),
        created_at  TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
        occurred_at TEXT NOT NULL,
        event_type  TEXT NOT NULL,
        task_id     TEXT,
        actor       TEXT,
        detail      TEXT
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS events_append_only_update
        BEFORE UPDATE ON events
    BEGIN
        SELECT RAISE(ABORT, 'events are append-only');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS events_append_only_delete
        BEFORE DELETE ON events
    BEGIN
        SELECT RAISE(ABORT, 'events are append-only');
    END
    """,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _json_dumps(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _validate_root_chain(root) -> None:
    """Validate an approved root directory and every ancestor component
    BEFORE any path resolution or SQLite open (ACC TASK 030).

    Each existing component is lstat'ed WITHOUT following links: symlinks,
    junctions/reparse points, and non-directory components anywhere in the
    chain reject the root (fail closed). Components that do not exist yet
    are skipped — they will be created as real directories by mkdir."""
    absolute = os.path.abspath(str(root))
    parts = Path(absolute).parts
    walked = Path(parts[0])
    for part in parts[1:]:
        walked = walked / part
        if not os.path.lexists(str(walked)):
            continue
        st = os.lstat(str(walked))
        if stat.S_ISLNK(st.st_mode):
            raise TaskStoreError(
                TASK_DB_PATH_REJECTED,
                "Approved database root chain contains a symlink component; "
                "storage redirection is not permitted.",
                retryable=False,
            )
        if getattr(st, "st_file_attributes", 0) & _REPARSE_POINT_FLAG:
            raise TaskStoreError(
                TASK_DB_PATH_REJECTED,
                "Approved database root chain contains a junction or "
                "reparse point; storage redirection is not permitted.",
                retryable=False,
            )
        if not stat.S_ISDIR(st.st_mode):
            raise TaskStoreError(
                TASK_DB_PATH_REJECTED,
                "Approved database root chain contains a component that is "
                "not a directory.",
                retryable=False,
            )


def _is_reserved_component(part: str) -> bool:
    """Windows reserved-name check for one path component.

    Python 3.13+ provides ``os.path.isreserved``; ``PurePath.is_reserved()``
    is deprecated in 3.13 and removed in 3.15, so it is used only on 3.12."""
    isreserved = getattr(os.path, "isreserved", None)
    if isreserved is not None:
        return isreserved(part)
    return PureWindowsPath(part).is_reserved()


def _validate_db_path(path) -> Path:
    """Restrict database paths to the approved ignored workspace
    directories. Rejects traversal, symlinks, junctions/reparse points,
    hard-linked database files and sidecars, and locations outside ``data/`` and
    ``tests/.tmp/``."""
    raw = str(path)
    if not raw or ".." in Path(raw).parts:
        raise TaskStoreError(
            TASK_DB_PATH_REJECTED, "Invalid database path."
        )
    candidate = Path(os.path.abspath(raw))
    # SQLite paths on Windows must not select NTFS alternate data streams,
    # reserved device names, or spellings Win32 normalizes differently.
    if os.name == "nt" and any(
        ":" in part or part.endswith((".", " ")) or _is_reserved_component(part)
        for part in candidate.parts[1:]
    ):
        raise TaskStoreError(TASK_DB_PATH_REJECTED, "Invalid database path.")
    if not any(root in candidate.parents for root in _APPROVED_DB_ROOTS):
        raise TaskStoreError(
            TASK_DB_PATH_REJECTED,
            "Database path must be inside data/ or tests/.tmp/.",
        )
    _validate_root_chain(candidate.parent)
    for suffix in ("", "-wal", "-shm", "-journal"):
        path = candidate.with_name(candidate.name + suffix)
        try:
            metadata = os.lstat(path)
        except FileNotFoundError:
            continue
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or getattr(metadata, "st_file_attributes", 0) & _REPARSE_POINT_FLAG
        ):
            raise TaskStoreError(
                TASK_DB_PATH_REJECTED,
                "Database and sidecars must be regular files with one link.",
            )
    return candidate


class Database:
    """Owns one SQLite connection for the task/memory store."""

    def __init__(self, db_path=None, *, must_exist: bool = False) -> None:
        # Root and ancestor validation happens BEFORE any path resolution or
        # SQLite open (TASK 030).
        for root in _APPROVED_DB_ROOTS:
            _validate_root_chain(root)
        self.path = _validate_db_path(
            db_path if db_path is not None else DEFAULT_DB_PATH
        )
        if must_exist and not self.path.exists():
            raise TaskStoreError(
                TASK_DB_UNSUPPORTED,
                "Database does not exist; run initialization first.",
                retryable=False,
            )
        parent = self.path.parent
        if str(parent):
            parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self.path), isolation_level=None  # explicit transaction control
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        self._conn.execute("PRAGMA journal_mode = WAL")
        try:
            self.initialize()
        except BaseException:
            # A failed initialization must not leak the connection (Windows
            # would keep the WAL sidecar locked and block cleanup).
            self._conn.close()
            raise

    # -- schema ---------------------------------------------------------------

    def initialize(self) -> int:
        """Create the schema and set the version ATOMICALLY. Idempotent.
        A failure at any point rolls back everything: no partial schema and
        version 0. Returns the schema version."""
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise TaskStoreError(
                TASK_DB_UNSUPPORTED,
                f"Database schema version {version} is newer than the "
                f"supported version {SCHEMA_VERSION}; refusing to open.",
                retryable=False,
            )
        if version == SCHEMA_VERSION:
            return version
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA_STATEMENTS:
                self._conn.execute(statement)
            self._conn.execute(
                "INSERT INTO schema_meta (key, value)"
                " VALUES ('schema_version', ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(SCHEMA_VERSION),),
            )
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self._conn.execute("COMMIT")
        except BaseException:
            # Rollback is best-effort but must never mask the original error.
            try:
                self._conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        return SCHEMA_VERSION

    # -- transactions ----------------------------------------------------------

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE transaction with rollback on any failure."""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise

    # -- helpers ----------------------------------------------------------------

    def execute(self, sql: str, parameters: tuple = ()) -> sqlite3.Cursor:
        """Parameterized statement execution. SQL text is always a module-level
        constant — values are bound, never interpolated."""
        return self._conn.execute(sql, parameters)

    def query_all(self, sql: str, parameters: tuple = ()) -> list:
        return [dict(row) for row in self._conn.execute(sql, parameters).fetchall()]

    def query_one(self, sql: str, parameters: tuple = ()) -> Optional[dict]:
        row = self._conn.execute(sql, parameters).fetchone()
        return dict(row) if row is not None else None

    def record_event(
        self,
        event_type: str,
        *,
        task_id: Optional[str] = None,
        actor: Optional[str] = None,
        detail: Optional[dict] = None,
    ) -> int:
        """Append one audit event (append-only; triggers block updates/deletes)."""
        cursor = self._conn.execute(
            "INSERT INTO events (occurred_at, event_type, task_id, actor, detail)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                _utc_now(),
                event_type,
                task_id,
                actor,
                _json_dumps(detail) if detail else None,
            ),
        )
        return cursor.lastrowid

    def close(self) -> None:
        self._conn.close()
