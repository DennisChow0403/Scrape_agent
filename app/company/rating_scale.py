"""Long-term rating symbol -> score, on the PCI scale.

Copied from pci-2026 `pipeline/common/ratings.py` on 2026-11-28, where the PCI
workbook is the source of truth: AA+ is 95.5 and AA is 91, not the 95/90 an evenly
spaced scale would give. If that file changes, change this one to match.

Only S&P, Fitch (same symbols) and Moody's (mapped to the S&P equivalent) are
scored, and only long-term ratings: short-term symbols (A-1+, P-1, F1) have no
place on this scale and get no score.
"""

from __future__ import annotations

import re

RATING_MAP = {
    "AAA": 100, "AA+": 95.5, "AA": 91, "AA-": 86.5,
    "A+": 82, "A": 77.5, "A-": 73,
    "BBB+": 68.5, "BBB": 64, "BBB-": 59.5,
    "BB+": 55, "BB": 50.5, "BB-": 46,
    "B+": 41.5, "B": 37, "B-": 32.5,
    "CCC+": 28, "CCC": 23.5, "CCC-": 19,
    "CC": 14.5, "C": 10, "D": 0,
}

MOODYS_TO_SP = {
    "Aaa": "AAA", "Aa1": "AA+", "Aa2": "AA", "Aa3": "AA-",
    "A1": "A+", "A2": "A", "A3": "A-",
    "Baa1": "BBB+", "Baa2": "BBB", "Baa3": "BBB-",
    "Ba1": "BB+", "Ba2": "BB", "Ba3": "BB-",
    "B1": "B+", "B2": "B", "B3": "B-",
    "Caa1": "CCC+", "Caa2": "CCC", "Caa3": "CCC-",
    "Ca": "CC", "C": "C",
}

SCORED_AGENCIES = {"S&P", "Fitch", "Moody's"}

# A symbol must end at a boundary, so the short-term "A-1+" never reads as "A-".
_SP_RE = re.compile(r"^(AAA|AA[+-]?|A[+-]?|BBB[+-]?|BB[+-]?|B[+-]?|CCC[+-]?|CC|C|D)(?=$|[\s(/*,;])")
_MOODYS_RE = re.compile(r"^\(?P?\)?\s*(Aaa|Aa[1-3]|A[1-3]|Baa[1-3]|Ba[1-3]|B[1-3]|Caa[1-3]|Ca|C)(?=$|[\s(/*,;])")


def normalize(agency: str, rating: str) -> str | None:
    """The bare long-term symbol, e.g. 'A1' from '(P)A1 *-', or None if it is not one."""
    text = (rating or "").strip()
    if agency == "Moody's":
        m = _MOODYS_RE.match(text)
    elif agency in ("S&P", "Fitch"):
        m = _SP_RE.match(text.upper())
    else:
        return None
    return m.group(1) if m else None


def score(agency: str, rating: str) -> float | None:
    symbol = normalize(agency, rating)
    if symbol is None:
        return None
    if agency == "Moody's":
        symbol = MOODYS_TO_SP.get(symbol)
    return RATING_MAP.get(symbol) if symbol else None
