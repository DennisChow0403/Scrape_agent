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


# National-scale ratings rank issuers within one country and are not on the global
# scale: Ecopetrol's Fitch "AAA(col)" sits beside its global "BB". The marker is a
# country suffix in brackets (Fitch), a lowercase country prefix (S&P "mxAAA") or a
# dotted country suffix (Moody's "Aaa.mx"). Expected (EXP), provisional (P) and
# structured-finance (sf) markers, and bracketed outlooks, are not countries.
_NATIONAL_SUFFIX_RE = re.compile(r"\(\s*(?!(?:exp|sf|p|neg|pos|sta|dev)\s*\))[a-z]{2,4}\s*\)", re.I)
_NATIONAL_PREFIX_RE = re.compile(r"^[a-z]{2}(?=[A-D])")
_NATIONAL_DOT_RE = re.compile(r"\.[a-z]{2,3}\b")
_NATIONAL_WORDS_RE = re.compile(r"\bnational(?:[\s-]+scale|\s+(?:long|short)[\s-]term)\b", re.I)


def is_national(rating: str, rating_type: str | None = None) -> bool:
    """True for a national-scale rating, by its symbol or by the source's name for it."""
    text = (rating or "").strip()
    return bool(_NATIONAL_SUFFIX_RE.search(text) or _NATIONAL_PREFIX_RE.match(text)
                or _NATIONAL_DOT_RE.search(text) or _NATIONAL_WORDS_RE.search(rating_type or ""))


def normalize(agency: str, rating: str) -> str | None:
    """The bare long-term symbol, e.g. 'A1' from '(P)A1 *-', or None if it is not one.

    A national-scale rating is not one, and neither is an S&P or Fitch label in
    lowercase: "bbb-" is a stand-alone credit profile or viability rating, not an
    issuer rating.
    """
    text = (rating or "").strip()
    if is_national(text):
        return None
    if agency == "Moody's":
        m = _MOODYS_RE.match(text)
    elif agency in ("S&P", "Fitch"):
        if not any(c.isupper() for c in text):
            return None
        m = _SP_RE.match(text.upper())
    else:
        return None
    return m.group(1) if m else None


# Short-term symbols come back in several spellings ("A1" or "A-1" at S&P, "P1" or
# "Prime-1" at Moody's, "F-1" at Fitch); store each in the agency's own form.
_SHORT_FORMS = {
    "S&P": (re.compile(r"^A-?([123]\+?)(?=$|[\s(/*,;])"), r"A-\1"),
    "Fitch": (re.compile(r"^F-?([123]\+?)(?=$|[\s(/*,;])"), r"F\1"),
    "Moody's": (re.compile(r"^(?:P|Prime)[\s-]?([123])(?=$|[\s(/*,;])", re.I), r"P-\1"),
}
_NOT_PRIME_RE = re.compile(r"^(?:NP|Not[\s-]+Prime)(?=$|[\s(/*,;])", re.I)


def normalize_short(agency: str, rating: str) -> str:
    """A short-term symbol in the agency's own form: 'A1' -> 'A-1', 'Prime-2' -> 'P-2'."""
    text = (rating or "").strip()
    if agency == "Moody's" and _NOT_PRIME_RE.match(text):
        return _NOT_PRIME_RE.sub("NP", text, count=1)
    form = _SHORT_FORMS.get(agency)
    return form[0].sub(form[1], text, count=1) if form else text


# The short-term scales, for a symbol already in the agency's own form. Moody's "SGL-1"
# (a liquidity rating) and "WR" (withdrawn) are not on them.
_SHORT_SCALE = {
    "S&P": re.compile(r"^(?:A-1\+|A-[123]|B|C|SD|D)(?=$|[\s(/*,;])"),
    "Fitch": re.compile(r"^(?:F1\+|F[123]|B|C|RD|D)(?=$|[\s(/*,;])"),
    "Moody's": re.compile(r"^(?:P-[123]|NP)(?=$|[\s(/*,;])"),
}


def is_short_symbol(agency: str, rating: str) -> bool:
    """Is this (normalized) short-term rating a symbol on the agency's short-term scale?"""
    scale = _SHORT_SCALE.get(agency)
    return scale is None or bool(scale.match((rating or "").strip()))


def short_spellings(agency: str, rating: str) -> list[str]:
    """Every way a source may print this short-term symbol, the stored form first."""
    text = (rating or "").strip()
    spellings = [text]
    if agency == "S&P" and (m := re.match(r"^A-([123]\+?)$", text)):
        spellings.append(f"A{m.group(1)}")
    elif agency == "Fitch" and (m := re.match(r"^F([123]\+?)$", text)):
        spellings.append(f"F-{m.group(1)}")
    elif agency == "Moody's" and (m := re.match(r"^P-([123])$", text)):
        spellings += [f"P{m.group(1)}", f"Prime-{m.group(1)}", f"Prime {m.group(1)}", f"Prime{m.group(1)}"]
    elif agency == "Moody's" and text == "NP":
        spellings += ["Not Prime", "Not-Prime"]
    return spellings


def score(agency: str, rating: str) -> float | None:
    symbol = normalize(agency, rating)
    if symbol is None:
        return None
    if agency == "Moody's":
        symbol = MOODYS_TO_SP.get(symbol)
    return RATING_MAP.get(symbol) if symbol else None
