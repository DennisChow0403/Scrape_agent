"""Ratings from pricing term sheets (SEC form FWP), read by code: free, no agent.

A company that sells bonds files a term sheet the same day, and most state the notes' expected
ratings: "Expected Ratings (Moody's / S&P)* Baa1 (Stable) / BBB (Stable)". EDGAR full-text
search does not return these filings, so they are taken from the company's filing list.

The reader would rather find nothing than guess. It wants the company itself as the issuer (not
a subsidiary with a similar name), plain senior notes (no subordinated, secured or preferred
security in the document), and every symbol tied to a named agency: "Baa1 / BBB / BBB" with no
agencies named (AutoZone) is left alone.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.company import rating_scale

WINDOW = 260  # characters after "Rating(s)" in which the agencies and symbols must sit

_MOODYS = r"Aaa|Aa[123]|A[123]|Baa[123]|Ba[123]|B[123]|Caa[123]|Ca"
_LETTER = r"AAA|AA[+-]?|A[+-]?|BBB[+-]?|BB[+-]?|B[+-]?|CCC[+-]?|CC"
_TOKEN_RE = re.compile(
    r"(?P<moodys>Moody's)|(?P<sp>S&P|Standard (?:&|and) Poor's)|(?P<fitch>Fitch)"
    rf"|(?<![\w&.+-])(?P<symbol>{_MOODYS}|{_LETTER})(?![\w&+-])")
_AGENCY = {"moodys": "Moody's", "sp": "S&P", "fitch": "Fitch"}
_FIELD_RE = re.compile(r"\b(?:(?:Expected|Anticipated|Security|Securities|Credit|Issue|Note|Long-term Debt)\s+)*Ratings?\b")
_OUTLOOK = r"(stable|positive|negative|developing)"
# "(Stable)", "/Stable", " stable"; not "(Stable Outlook / Negative Outlook)", which covers two agencies, nor a watch
_OUTLOOK_RE = re.compile(rf"\s*[\"\u201d]?\s*(?:\(\s*{_OUTLOOK}(?:\s+outlook)?\s*\)|/?\s*{_OUTLOOK}\b(?!\s+watch))", re.I)
_SENIOR_RE = re.compile(r"\bsenior\s+unsecured\b|\bsenior\s+(?:(?:fixed|floating|medium|rate|term|to|-)[\s-]*)*(?:notes?|debentures?)\b", re.I)
_NOT_PLAIN_RE = re.compile(r"\bsubordinated\b|\bsenior secured\b|\bfirst mortgage\b|\bpreferred (?:stock|shares?)\b|"
                           r"\bdepositary shares?\b|\bconvertible\b", re.I)
_LEGAL = {"inc", "incorporated", "corp", "corporation", "company", "co", "ltd", "limited", "plc", "llc", "lp"}


@dataclass(frozen=True)
class SheetRating:
    agency: str
    rating: str
    outlook: str | None
    evidence: str


def _clean(text: str) -> str:
    text = text.replace("\u2019", "'").replace("\u2018", "'").replace("\u2212", "-").replace("\u2011", "-")
    return " ".join(text.replace("\u200b", " ").split())


def _words(name: str) -> list[str]:
    name = _clean(name).lower().replace("'", "").replace("&", " and ")
    return re.sub(r"[^a-z0-9 ]", " ", name).split()


def issued_by(text: str, company: str) -> bool:
    """Does an "Issuer" field name this very company? "Duke Energy Carolinas, LLC" is not Duke Energy Corp."""
    want = _words(re.sub(r"\s*/[A-Z]{2,3}/?\s*$", "", company))
    while want and want[-1] in _LEGAL:
        want.pop()
    want = want[1:] if want[:1] == ["the"] else want
    name = "".join(want)  # joined: SEC writes "O REILLY" and "LOWES" for O'Reilly and Lowe's
    if not name:
        return False
    text = _clean(text)
    for m in re.finditer(r"\bIssuer\b\s*:?", text):
        got = _words(text[m.end():m.end() + 120])
        got = got[1:] if got[:1] == ["the"] else got
        if any("".join(got[:n]) == name and got[n] in _LEGAL for n in range(1, len(got))):
            return True
    return False


def plain_senior(text: str) -> bool:
    return bool(_SENIOR_RE.search(text)) and not _NOT_PLAIN_RE.search(text)


def _on_scale(agency: str, symbol: str) -> bool:
    return rating_scale.score(agency, symbol) is not None


def read_ratings(text: str) -> list[SheetRating]:
    """Agency and symbol pairs from the first ratings field that names its agencies."""
    text = _clean(text)
    for field in _FIELD_RE.finditer(text):
        found = _read_field(text, field.start(), field.end())
        if found:
            return found
    return []


def _read_field(text: str, start: int, body: int) -> list[SheetRating]:
    # runs of agencies and runs of symbols, in the order printed
    runs: list[tuple[str, list[tuple[str, int]]]] = []
    for m in _TOKEN_RE.finditer(text, body, body + WINDOW):
        kind = "symbol" if m.lastgroup == "symbol" else "agency"
        value = m.group() if kind == "symbol" else _AGENCY[m.lastgroup]
        if runs and runs[-1][0] == kind:
            if kind == "agency" and runs[-1][1][-1][0] == value:  # "S&P Global Ratings, a division of S&P Global"
                continue
            runs[-1][1].append((value, m.end()))
        else:
            runs.append((kind, [(value, m.end())]))
    pairs: list[tuple[str, str, int]] = []
    last = body
    for (kind, first), (_, second) in zip(runs[::2], runs[1::2]):
        # "(Moody's / S&P): Baa1 / BBB" or "Moody's: A2; S&P: A", and the same with symbols first
        if kind == "agency":  # a later word may look like a symbol ("Fitch, A Note: A securities rating is ...")
            second = second[:len(first)]
        if len(first) != len(second) or (pairs and len(first) > 1):
            break
        agencies, symbols = (first, second) if kind == "agency" else (second, first)
        new = [(a, s, end) for (a, _), (s, end) in zip(agencies, symbols)]
        if any(not _on_scale(a, s) for a, s, _ in new) or {a for a, *_ in new} & {a for a, *_ in pairs} \
                or len({a for a, *_ in new}) != len(new):
            break
        pairs += new
        last = second[-1][1]
        if len(first) > 1:
            break
    out = []
    for agency, symbol, end in pairs:
        o = _OUTLOOK_RE.match(text, end)
        out.append((agency, symbol, (o.group(1) or o.group(2)).lower() if o else None))
        last = max(last, o.end() if o else end)
    evidence = text[start:last + (text[last:last + 1] == ")")].strip()
    return [SheetRating(a, s, o, evidence) for a, s, o in out]
