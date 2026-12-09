"""Book identifiers: ISBN-13 (from ISBN-10 or EAN) and ASIN, normalised and checked."""
from __future__ import annotations

import re


def isbn13(raw: str | None) -> str | None:
    if raw is None:
        return None
    s = re.sub(r"[\s\-]", "", str(raw)).upper()
    if not s:
        return None
    if re.fullmatch(r"\d{9}[\dX]", s):                        # ISBN-10 -> 13
        core = "978" + s[:9]
        s = core + str((10 - sum((1 if i % 2 == 0 else 3) * int(d) for i, d in enumerate(core)) % 10) % 10)
    if not re.fullmatch(r"97[89]\d{10}", s):
        raise ValueError(f"keine ISBN-13/EAN: {raw!r}")
    check = (10 - sum((1 if i % 2 == 0 else 3) * int(d) for i, d in enumerate(s[:12])) % 10) % 10
    if int(s[12]) != check:
        raise ValueError(f"falsche Prüfziffer in {raw!r}")
    return s


def asin(raw: str | None) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip().upper()
    if not s:
        return None
    if not re.fullmatch(r"[0-9A-Z]{10}", s):
        raise ValueError(f"keine ASIN (10 Buchstaben/Ziffern): {raw!r}")
    return s
