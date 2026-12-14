"""Structured errors for task and memory operations."""

TASK_INVALID_INPUT = "TASK_INVALID_INPUT"
TASK_NOT_FOUND = "TASK_NOT_FOUND"
TASK_INVALID_TRANSITION = "TASK_INVALID_TRANSITION"
TASK_APPROVAL_REQUIRED = "TASK_APPROVAL_REQUIRED"
TASK_REVIEW_REQUIRED = "TASK_REVIEW_REQUIRED"
TASK_DEPENDENCY_BLOCKED = "TASK_DEPENDENCY_BLOCKED"
TASK_CLAIM_CONFLICT = "TASK_CLAIM_CONFLICT"
TASK_CLAIM_TOKEN_INVALID = "TASK_CLAIM_TOKEN_INVALID"
TASK_RECOVERY_REQUIRES_CONFIRMATION = "TASK_RECOVERY_REQUIRES_CONFIRMATION"
TASK_SECRET_DETECTED = "TASK_SECRET_DETECTED"
TASK_DB_UNSUPPORTED = "TASK_DB_UNSUPPORTED"
TASK_DB_PATH_REJECTED = "TASK_DB_PATH_REJECTED"


class TaskStoreError(Exception):
    """Task-store failure with a stable error code."""

    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable

    def __str__(self) -> str:
        return f"[{self.code}] {self.message}"
