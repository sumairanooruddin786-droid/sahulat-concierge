"""PII redaction used by logs, traces and anything persisted for debugging."""
from __future__ import annotations

import re

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
CNIC = re.compile(r"(?<!\d)\d{5}-?\d{7}-?\d(?!\d)")
CARD = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
PHONE = re.compile(r"(?<!\d)(?:\+?92|0)[\s-]?3\d{2}[\s-]?\d{7}(?!\d)")


def redact(text: str, names: tuple[str, ...] | list[str] = ()) -> str:
    """Mask emails, CNIC, card numbers, PK mobile numbers and any given personal names."""
    if not text:
        return text
    out = EMAIL.sub("[EMAIL]", text)
    out = CNIC.sub("[CNIC]", out)
    out = PHONE.sub("[PHONE]", out)
    out = CARD.sub("[CARD]", out)
    for name in names:
        for part in str(name).split():
            if len(part) >= 3:
                out = re.sub(rf"\b{re.escape(part)}\b", "[NAME]", out, flags=re.IGNORECASE)
    return out


def contains_pii(text: str) -> bool:
    return any(p.search(text or "") for p in (EMAIL, CNIC, PHONE, CARD))
