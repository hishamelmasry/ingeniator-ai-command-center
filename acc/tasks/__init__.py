"""ACC persistent task queue and central engineering memory (ACC TASK 026).

SQLite-backed (``data/acc.sqlite3``): versioned schema, foreign-key
enforcement, append-only audit history, strict task state machine, duplicate
and concurrent claim prevention, dependency enforcement, and structured
engineering memory records.

BOUNDARY: creating, approving, or claiming a task NEVER launches an agent.
This package has no subprocess, bridge, or provider imports; local approval
records are bookkeeping and audit evidence, not authenticated multi-user
authorization.
"""

from acc.tasks.database import DEFAULT_DB_PATH, Database
from acc.tasks.errors import TaskStoreError
from acc.tasks.memory import CATEGORIES, MemoryStore
from acc.tasks.registry import (
    PRIORITIES,
    STATUSES,
    TRANSITIONS,
    TaskStore,
)

__version__ = "0.1.0"

__all__ = [
    "CATEGORIES",
    "DEFAULT_DB_PATH",
    "Database",
    "MemoryStore",
    "PRIORITIES",
    "STATUSES",
    "TRANSITIONS",
    "TaskStore",
    "TaskStoreError",
    "__version__",
]
