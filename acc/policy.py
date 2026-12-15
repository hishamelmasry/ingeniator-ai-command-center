"""Task sensitivity, heuristic screening of stored text, and display safety."""

import re
import unicodedata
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


# Characters that change how a line of text is displayed: C0 and C1 controls
# (newline, carriage return, tab, and the escape that starts ANSI sequences
# among them), the Unicode line and paragraph separators, and the
# bidirectional embedding, override and isolate controls that can reorder a
# line. Ordinary letters, combining marks, zero-width joiners and the
# left-to-right and right-to-left marks are not affected.
_DISPLAY_CONTROL_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})
_BIDI_CONTROLS = frozenset(
    chr(code) for code in (*range(0x202A, 0x202F), *range(0x2066, 0x206A))
)
_LINE_BREAKS = frozenset("\n\r\t")


def _is_display_control(char: str) -> bool:
    return (char in _BIDI_CONTROLS
            or unicodedata.category(char) in _DISPLAY_CONTROL_CATEGORIES)


def contains_display_controls(text: str, *, multiline: bool = False) -> bool:
    """True if the text holds a display-control character. With
    ``multiline``, newline, carriage return and tab are allowed."""
    for char in text:
        if multiline and char in _LINE_BREAKS:
            continue
        if _is_display_control(char):
            return True
    return False


def escape_display_controls(text: str) -> str:
    """Show display-control characters as escapes (for example a newline as
    the two characters backslash and n) so stored text cannot add lines,
    colors or reordering to terminal output."""
    return "".join(
        char.encode("unicode_escape").decode("ascii")
        if _is_display_control(char) else char
        for char in text
    )
