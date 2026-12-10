"""Defensive, reusable coercers for messy enterprise payloads.

Every helper is pure and raises ``ValueError`` on input it cannot safely
interpret, so Pydantic turns it into a field-level validation error (and the
record lands in the dead-letter queue instead of crashing the run).

``note()`` records every value that was *changed* during normalization into the
Pydantic validation context, which is what powers the "before -> after" logs.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from pydantic import ValidationInfo

NULLISH = {"", "n/a", "na", "null", "none", "nil", "-", "--", "unknown", "?", "tbd"}

DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%Y%m%d",
    "%m/%d/%Y",
    "%m/%d/%y",
    "%m-%d-%Y",
    "%d-%b-%Y",
    "%d %b %Y",
    "%b %d, %Y",
    "%B %d, %Y",
)


def note(info: ValidationInfo, field: str, before: Any, after: Any) -> None:
    """Record a normalization change into the validation context (if any)."""
    ctx = info.context
    if ctx is None or before == after:
        return
    ctx.setdefault("notes", []).append((field, before, after))


def is_nullish(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value.strip().lower() in NULLISH)


def clean_str(value: Any) -> str | None:
    """Unicode-normalize, collapse whitespace, and map null-ish tokens to None."""
    if is_nullish(value):
        return None
    s = unicodedata.normalize("NFKC", str(value))
    s = re.sub(r"\s+", " ", s).strip()
    return None if is_nullish(s) else s


def remap_keys(raw: Mapping[str, Any], aliases: Mapping[str, str]) -> dict[str, Any]:
    """Canonicalize keys: 'Patient Name' / 'patientName' / 'PATIENT_NAME' -> 'patient_name',
    then apply the adapter's alias table. Unknown keys pass through untouched."""
    out: dict[str, Any] = {}
    for key, value in raw.items():
        k = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", str(key).strip())
        k = re.sub(r"[^0-9a-zA-Z]+", "_", k).strip("_").lower()
        k = aliases.get(k, k)
        if k in out and is_nullish(value):
            continue  # never let an empty duplicate column clobber a real value
        out[k] = value
    return out


def parse_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    s = clean_str(value)
    if s is None:
        raise ValueError("date is missing")
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"unparseable date {value!r}")


def parse_money(value: Any) -> Decimal:
    """'$1,250.00' / '125' / '(40.00)' / 125.5 -> Decimal('1250.00')."""
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        amount = Decimal(str(value))
    else:
        s = clean_str(value)
        if s is None:
            raise ValueError("amount is missing")
        negative = s.startswith("(") and s.endswith(")")
        s = re.sub(r"[^0-9.\-]", "", s)
        try:
            amount = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"unparseable amount {value!r}") from exc
        if negative:
            amount = -abs(amount)
    return amount.quantize(Decimal("0.01"))


def normalize_us_phone(value: Any) -> str | None:
    """Return E.164 (+14155550134) or None if absent. Raises on garbage."""
    s = clean_str(value)
    if s is None:
        return None
    s = re.split(r"(?i)\s*(?:x|ext\.?)\s*\d+$", s)[0]
    digits = re.sub(r"\D", "", s)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        raise ValueError(f"not a valid US phone number {value!r}")
    return f"+1{digits}"


_NAME_PART = re.compile(r"([A-Za-z])([A-Za-z]*)")


def title_name(value: str) -> str:
    """'o'BRIEN-SMITH' -> "O'Brien-Smith", 'mcdonald' -> 'McDonald'."""
    s = _NAME_PART.sub(lambda m: m.group(1).upper() + m.group(2).lower(), value.strip())
    return re.sub(r"\bMc([a-z])", lambda m: "Mc" + m.group(1).upper(), s)


def split_person_name(value: Any) -> tuple[str, str]:
    """'DOE, JANE A' -> ('Jane A', 'Doe');  'jane doe' -> ('Jane', 'Doe')."""
    s = clean_str(value)
    if s is None:
        raise ValueError("name is missing")
    if "," in s:
        last, first = (p.strip() for p in s.split(",", 1))
    else:
        parts = s.split(" ")
        if len(parts) < 2:
            raise ValueError(f"cannot split full name {value!r}")
        first, last = " ".join(parts[:-1]), parts[-1]
    if not first or not last:
        raise ValueError(f"cannot split full name {value!r}")
    return title_name(first), title_name(last)


def split_list(value: Any) -> list[str]:
    """'E119, i10;Z00.00' or ['E119', ' i10 '] -> ['E119', 'i10', 'Z00.00']."""
    if is_nullish(value):
        return []
    items = value if isinstance(value, (list, tuple)) else re.split(r"[,;|]", str(value))
    return [s for s in (clean_str(i) for i in items) if s]
