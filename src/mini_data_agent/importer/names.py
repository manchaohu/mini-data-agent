"""Safe identifiers from untrusted column names and the allowed column types.

Source column names are data. They are never placed in SQL text and never
reach the policy unchanged: each one becomes a lower-case ASCII identifier
that matches the kernel identifier rule. The original name is kept only as an
escaped, truncated display string for the operator.
"""

from __future__ import annotations

import re
import unicodedata

MAX_IDENT = 48
_TYPE_ALLOWED = re.compile(
    r"^(?:BIGINT|INTEGER|SMALLINT|TINYINT|UBIGINT|UINTEGER|USMALLINT|UTINYINT|DOUBLE|FLOAT|BOOLEAN|DATE|TIMESTAMP|VARCHAR"
    r"|DECIMAL\(\d{1,2},\d{1,2}\))$"
)


def display_text(value: str, limit: int = 64) -> str:
    """Printable ASCII rendering for operator output. Never used as an identifier."""

    text = unicodedata.normalize("NFKC", value)[:limit]
    return "".join(ch if (ch.isascii() and ch.isprintable()) else "?" for ch in text)


def safe_identifiers(raw_names: list[str]) -> list[str]:
    """One distinct kernel-safe identifier per source column, in order."""

    used: set[str] = set()
    result: list[str] = []
    for index, raw in enumerate(raw_names):
        folded = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii").lower()
        cleaned = re.sub(r"[^a-z0-9_]+", "_", folded).strip("_")
        if not cleaned:
            cleaned = f"col_{index + 1}"
        if cleaned[0].isdigit():
            cleaned = "c_" + cleaned
        cleaned = cleaned[:MAX_IDENT].rstrip("_") or f"col_{index + 1}"
        candidate = cleaned
        suffix = 2
        while candidate in used:
            tail = f"_{suffix}"
            candidate = cleaned[: MAX_IDENT - len(tail)] + tail
            suffix += 1
        used.add(candidate)
        result.append(candidate)
    return result


def normalize_type(type_name: str) -> str | None:
    """Canonical allowed type text, or None when the type is not importable."""

    upper = " ".join(type_name.upper().split())
    return upper if _TYPE_ALLOWED.fullmatch(upper) else None
