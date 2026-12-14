"""Task sensitivity and heuristic screening of stored text."""

import re
from enum import Enum
from typing import Optional, Tuple


class Sensitivity(str, Enum):
    """Declared sensitivity of task data."""

    PUBLIC = "public"
    PRIVATE = "private"
    SENSITIVE = "sensitive"


_SENSITIVE_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("PEM_PRIVATE_KEY", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("SECRET_KEY_VALUE", re.compile(
        r"(?i)\b(api[_-]?key|api[_-]?secret|access[_-]?token|auth[_-]?token"
        r"|secret[_-]?key|client[_-]?secret)\b\s*[:=]\s*\S+"
    )),
    ("PASSWORD_VALUE", re.compile(
        r"(?i)\b(password|passwd|pwd|passphrase)\b\s*[:=]\s*\S+"
    )),
    ("BEARER_TOKEN", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}")),
    ("AWS_ACCESS_KEY_ID", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("OPENAI_STYLE_KEY", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("EMAIL_ADDRESS", re.compile(
        r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
    )),
)


def scan_for_sensitive_data(*texts: Optional[str]) -> Tuple[str, ...]:
    """Return labels of sensitive patterns found in the given texts."""
    hits = []
    for text in texts:
        if not text:
            continue
        for label, pattern in _SENSITIVE_PATTERNS:
            if pattern.search(text) and label not in hits:
                hits.append(label)
    return tuple(hits)
