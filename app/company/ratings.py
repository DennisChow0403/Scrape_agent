"""Credit ratings down the ladder, until every agency in `agencies` is covered.

SEC does not publish ratings as data, so there is no level 1. What SEC does have
is what the company says about its own ratings:

  2 sec_document    EDGAR full-text search (free) finds the company's filings in the
                    window that name a rating agency; the agent reads at most three of
                    them, locked to those URLs. No hits = no agent run, no credits.
  3 official_web    rating agency press releases (Fitch, Moody's, S&P, DBRS Morningstar,
                    KBRA, AM Best) and the company's own IR credit-ratings page. If some
                    agencies are found and others are not, one targeted retry names only
                    the missing ones and their own sites (a single run can miss an agency).
  4 open_web        news coverage of rating actions, only if levels 2 and 3 found no
                    agency at all; an agency still missing after the retry is taken as
                    not rating the company, unless a term sheet names it (below).

Once level 3 has run, an agency still missing is looked up in the company's own pricing
term sheets (SEC form FWP) of the past year, read by code at no cost (`term_sheets`).
They give the expected rating of new senior notes, so they only fill a gap: read first,
they would end the search before the agencies' own issuer ratings are found.

Each record says who is rated (`rated_entity`, `entity_role`) and what is rated
(`rating_class`). Code then grades the evidence: a record is weak when its URL is a
site homepage, when the quote does not contain the rating symbol, when a level-2
record does not come from sec.gov, when an agency's rating is sourced from a
different agency's site, or when the label is not on the agency's scale.

A company's range wording ("Fitch and Moody's maintain a 'high-A' debt rating, while
S&P maintains a 'mid-A'") is converted to the notch it names: low / mid / high are the
three notches of a letter grade, so mid-A is A (A2 at Moody's) and high-A is A+ (A1).
Such a record is provisional, and so is one that is undated or older than
`rating_fresh_after`: it fills a cell when nothing better turns up, but the ladder goes
on looking for the agency's own symbol or a newer action, and a non-provisional record
always wins. `rating_drop_before` drops undated and older records outright.

An agency counts as covered only by a strong, non-provisional, long-term (issuer or
senior unsecured) rating of the parent company; weak records are kept in the output
but never stop the ladder. Anything dated after the window is dropped.

A date counts only if the source shows it. Agency sites and SEC documents date what
they say; anywhere else (a company IR page, news, an aggregator) the quote or the URL
must show the date, or the record is undated: IR ratings tables often carry no date,
and the agent then fills in the day it ran or a quarter end from elsewhere on the page.
Short-term symbols are stored in the agency's own form ("A-1", "P-1", "F1").
"""

from __future__ import annotations

import calendar
import re
from datetime import date, timedelta
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from app.company import rating_scale, term_sheets
from app.company.ladder import TIER_NAMES, Context, parse_date
from app.company.models import Provenance, RatingItem, RatingSummary
from app.company.sec import norm_name

SECTION = "ratings"
AGENCIES = ["S&P", "Moody's", "Fitch", "DBRS Morningstar", "KBRA", "AM Best", "Other"]
RATING_CLASSES = ["issuer_long_term", "senior_unsecured", "senior_secured", "subordinated", "short_term", "other"]
COVERING_CLASSES = ("issuer_long_term", "senior_unsecured")
ENTITY_ROLES = ["parent", "subsidiary", "debt_issue", "unknown"]
ACTIONS = ["affirmed", "upgraded", "downgraded", "assigned", "outlook_changed", "placed_on_watch", "withdrawn", "stated"]
AGENCY_DOMAINS = {
    "S&P": ("spglobal.com", "standardandpoors.com"),
    "Moody's": ("moodys.com",),
    "Fitch": ("fitchratings.com",),
    "DBRS Morningstar": ("dbrs.morningstar.com", "dbrsmorningstar.com"),
    "KBRA": ("kbra.com",),
    "AM Best": ("ambest.com",),
}
FTS_QUERY = '"Moody\'s" OR "Fitch Ratings" OR "S&P Global Ratings" OR "Standard & Poor\'s"'
FTS_FORMS = ["10-K", "10-Q", "8-K", "20-F", "40-F", "6-K"]
_STATE_SUFFIX = re.compile(r"\s*/[A-Z]{2}/?\s*$")  # SEC names carry "/MN", "/DE/"


def collect(ctx: Context) -> tuple[list[RatingItem], list[RatingSummary]]:
    p = ctx.period
    # A 10-Q filed ~40 days after the quarter states the ratings as of then; allow for it.
    window_end = max(p.end + timedelta(days=75), p.filing.filing_date if p.filing is not None else p.end)
    targets = set(ctx.settings.agencies)
    need_short = ctx.settings.need_short_term
    items: list[RatingItem] = []
    seen: set[tuple] = set()

    name = ctx.company.name

    def long_covered() -> set[str]:
        return {r.agency for r in items
                if (counts(r) or own_note(r, name) or debt_issuer(r, name)) and not r.provisional}

    def covered() -> set[str]:
        long = long_covered()
        return long & {r.agency for r in items if counts_short(r) and not r.provisional} if need_short else long

    ctx.record(SECTION, 1, "skipped", message="SEC publishes no ratings data; starting at level 2")

    def absorb(tier: int, result, note: str | None = None) -> None:
        before = long_covered()
        dropped = 0
        batch: list[RatingItem] = []
        for row in (result.data or {}).get("ratings", []) if isinstance(result.data, dict) else []:
            item = to_item(ctx, tier, row, window_end)
            if item is None:
                dropped += 1
                continue
            key = (item.agency, item.rating_class, (item.rated_entity or "").lower(), item.rating, item.date)
            if key in seen:
                continue
            seen.add(key)
            batch.append(item)
        borrow_evidence(batch)
        weak = sum(i.evidence_strength == "weak" for i in batch)
        items.extend(batch)
        newly = sorted(long_covered() - before)
        status = "failed" if not result.ok else ("ok" if targets <= covered() else ("partial" if newly else "empty"))
        short_missing = sorted(long_covered() - covered()) if need_short else []
        msg = "; ".join(filter(None, [
            note,
            result.error,
            f"no short-term rating found for {', '.join(short_missing)}" if short_missing else None,
            f"{weak} weak record(s) kept but not counted" if weak else None,
            f"dropped {dropped} (unknown agency, no rating, dated after {window_end}"
            + (f", or undated / dated before {ctx.settings.rating_drop_before}" if ctx.settings.rating_drop_before else "")
            + ")" if dropped else None]))
        ctx.record(SECTION, tier, status, found=newly, message=msg or None, result=result)

    def from_term_sheets() -> None:
        missing = targets - long_covered()
        if not missing or not level3_ran or ctx.cid is None:
            return
        before = long_covered()
        sheets = _term_sheets(ctx, window_end)
        for filing in sheets:
            for item in _sheet_items(ctx, filing, targets - long_covered(), window_end):
                items.append(item)
        newly = sorted(long_covered() - before)
        ctx.record(SECTION, 2, "ok" if newly and targets <= long_covered() else ("partial" if newly else "empty"),
                   found=newly, message=f"{len(sheets)} pricing term sheet(s) (FWP) read for "
                                        f"{', '.join(sorted(missing))}")

    level3_ran = sheets_read = False
    for tier, retry in ((2, False), (3, False), (3, True), (4, False)):
        if targets <= covered() or not ctx.allows(tier):
            break
        missing = sorted(targets - covered())
        if retry:
            # One agent run can miss an agency that does rate the company (Tesla: Moody's Baa3 was
            # found on one run and not on the next). Before concluding anything, look once more on
            # official sources, naming only the missing agencies and their own sites.
            if not level3_ran or not long_covered():
                continue  # level 3 never ran, or found nothing at all: the open web decides
            result = ctx.run_agent(SECTION, 3, _retry_prompt(ctx, missing, long_covered(), window_end), SCHEMA)
            if result is not None:
                absorb(3, result, note=f"targeted retry for {', '.join(missing)}")
            continue
        if tier == 4 and long_covered():
            from_term_sheets()
            sheets_read = True
            missing = sorted(targets - covered())
            if not missing:
                break
            # Agencies publish their own ratings. An agency still missing after a targeted look at
            # its own site most likely does not rate the company, and the open web only turns up
            # ratings of other entities (Tesla: 32 Fitch ABS tranche ratings, 65 credits).
            unrated = sorted(targets - long_covered())
            short_only = sorted(set(missing) - set(unrated))
            ctx.record(SECTION, 4, "skipped", message="; ".join(filter(None, [
                f"official sources found {', '.join(sorted(long_covered()))}",
                f"{', '.join(unrated)} still missing after a targeted retry, most likely not rating the company"
                if unrated else None,
                f"no short-term rating found for {', '.join(short_only)}" if short_only else None])))
            break
        if tier == 2:
            urls = _fts_documents(ctx, window_end)
            if not urls:
                ctx.record(SECTION, 2, "empty" if ctx.cid else "skipped",
                           message="no filing in the window names a rating agency" if ctx.cid else "not an SEC registrant")
                continue
            result = ctx.run_agent(SECTION, 2, _prompt(ctx, tier, missing, window_end, urls), SCHEMA,
                                   urls=urls, strict_urls=True)
        else:
            result = ctx.run_agent(SECTION, tier, _prompt(ctx, tier, missing, window_end, None), SCHEMA)
        if result is None:
            continue
        level3_ran = level3_ran or tier == 3
        absorb(tier, result)
    if not sheets_read:
        from_term_sheets()

    items.sort(key=lambda r: (AGENCIES.index(r.agency), not r.is_parent, r.rating_class, r.date or "", r.provenance.tier))
    return items, summarize(items, ctx.company.name)


# ---------------------------------------------------------------------- checking one record

def to_item(ctx: Context, tier: int, row: dict, window_end: date) -> RatingItem | None:
    """Turn one agent row into a graded record, or None if it must be dropped outright."""
    agency, rating = row.get("agency"), (row.get("rating") or "").strip()
    if agency not in AGENCIES or not rating or rating.lower() in ("n/a", "none", "not rated", "nr"):
        return None
    when = parse_date(row.get("date"))
    if when is not None and when > window_end:
        return None
    url = (row.get("source_url") or "").strip() or None
    evidence = (row.get("evidence") or "").strip() or None
    when, unshown = check_date(when, url, evidence)
    if too_old(when, ctx.settings.rating_drop_before):
        return None
    rating_class = row.get("rating_class") if row.get("rating_class") in RATING_CLASSES else "other"
    if rating_class == "other":
        rating_class = classify(row.get("rating_type") or "")
    rating_class = source_class(url, rating_class)
    rating, converted_from = convert_if_range(agency, rating, rating_class)
    if rating_class == "short_term":
        rating = rating_scale.normalize_short(agency, rating)
    role = row.get("entity_role") if row.get("entity_role") in ENTITY_ROLES else "unknown"
    entity = (row.get("rated_entity") or "").strip() or None
    reasons = weak_reasons(tier, agency, rating, url, evidence, rating_class, quoted=converted_from,
                           rating_type=row.get("rating_type"), rated_entity=entity)
    return RatingItem(
        agency=agency, rating=rating, rating_class=rating_class, rating_type=row.get("rating_type"),
        rated_entity=entity, entity_role=role, is_parent=_is_parent(role, entity, ctx.company.name, rating_class),
        outlook=row.get("outlook") or None, action=row.get("action") if row.get("action") in ACTIONS else None,
        date=when.isoformat() if when else None,
        score=rating_scale.score(agency, rating) if rating_class != "short_term" else None,
        url=url, evidence=evidence, evidence_strength="weak" if reasons else "strong", weak_reasons=reasons,
        provisional=provisional_reasons(when, converted_from, ctx.settings.rating_fresh_after, unshown),
        provenance=ctx.provenance(tier, "agent", url))


def classify(rating_type: str) -> str:
    """Class from the source's own wording, for rows the agent left as 'other'.

    The agent tends to keep a plain "Senior debt" row (bank 10-Q rating tables) as
    'other'; in rating tables that line means senior unsecured debt.
    """
    t = rating_type.lower()
    if re.search(r"short[- ]term|commercial paper", t):
        return "short_term"
    if "subordinat" in t:
        return "subordinated"
    if re.search(r"\bsenior\b", t):
        return "senior_secured" if re.search(r"\bsecured\b", t) and "unsecured" not in t else "senior_unsecured"
    if re.search(r"\bissuer\b|corporate credit|issuer default|long[- ]term rating", t):
        return "issuer_long_term"
    return "other"


def too_old(when: date | None, floor_date: str | None) -> bool:
    """With a floor set: is the rating undated, or dated before it?"""
    floor = parse_date(floor_date) if floor_date else None
    return floor is not None and (when is None or when < floor)


_RANGE_RE = re.compile(r"^(low|mid|high)[\s-]*[\"'\u201c\u201d\u2018\u2019]?(AA|A|BBB|BB|B|CCC)"
                       r"[\"'\u201c\u201d\u2018\u2019]?(?:\s+range)?$", re.I)
_RANGE_SUFFIX = {"low": "-", "mid": "", "high": "+"}
_MOODYS_GRADE = {"AA": "Aa", "A": "A", "BBB": "Baa", "BB": "Ba", "B": "B", "CCC": "Caa"}
_MOODYS_NOTCH = {"low": "3", "mid": "2", "high": "1"}


def convert_range(agency: str, label: str) -> str | None:
    """'mid-A' -> A at S&P and Fitch, A2 at Moody's; None if the label is not range wording."""
    m = _RANGE_RE.match(label.strip())
    if not m or agency not in rating_scale.SCORED_AGENCIES:
        return None
    position, grade = m.group(1).lower(), m.group(2).upper()
    if agency == "Moody's":
        return _MOODYS_GRADE[grade] + _MOODYS_NOTCH[position]
    return grade + _RANGE_SUFFIX[position]


def convert_if_range(agency: str, rating: str, rating_class: str) -> tuple[str, str | None]:
    """(rating to use, the original wording if it was converted)."""
    if rating_class == "short_term" or rating_scale.score(agency, rating) is not None:
        return rating, None
    symbol = convert_range(agency, rating)
    return (symbol, rating) if symbol else (rating, None)


def provisional_reasons(when: date | None, converted_from: str | None, fresh_after: str | None,
                        unshown: str | None = None) -> list[str]:
    reasons = []
    if converted_from:
        reasons.append(f"converted from the company's range wording '{converted_from}'")
    if too_old(when, fresh_after):
        if when is not None:
            reasons.append(f"dated {when.isoformat()}, before {fresh_after}")
        elif unshown:
            reasons.append(f"undated: the source shows no date (the agent gave {unshown})")
        else:
            reasons.append("undated")
    return reasons


# ---------------------------------------------------------------------- is the date on the page?

_MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
_MONTHS.update({name.lower(): i for i, name in enumerate(calendar.month_abbr) if name})
_MONTHS["sept"] = 9
_NUM_DATE_RE = re.compile(r"(?<!\d)(\d{1,4})[-/._](\d{1,2})[-/._](\d{1,4})(?!\d)")
_COMPACT_DATE_RE = re.compile(r"(?<!\d)((?:19|20)\d\d)(\d\d)(\d\d)(?!\d)")
_DAY_MONTH_YEAR_RE = re.compile(r"(?<!\d)(\d{1,2})(?:st|nd|rd|th)?[\s.\-]+([A-Za-z]{3,9})\.?,?[\s.\-]+(\d{4})(?!\d)")
_MONTH_DAY_YEAR_RE = re.compile(r"\b([A-Za-z]{3,9})\.?[\s\-]+(\d{1,2})(?:st|nd|rd|th)?,?[\s\-]+(\d{4})(?!\d)")
_MONTH_YEAR_RE = re.compile(r"\b([A-Za-z]{3,9})\.?,?[\s\-]+(\d{4})(?!\d)")


def dates_in(text: str | None) -> set[tuple[int, int, int | None]]:
    """(year, month, day) of every date written in the text; day is None for 'September 2026'."""
    found: set[tuple[int, int, int | None]] = set()

    def add(y, m, d=None):
        y, m, d = int(y), int(m), (int(d) if d is not None else None)
        if 1900 <= y <= 2100 and 1 <= m <= 12 and (d is None or 1 <= d <= 31):
            found.add((y, m, d))

    text = text or ""
    for a, b, c in _NUM_DATE_RE.findall(text):
        if len(a) == 4:
            add(a, b, c)
        elif len(c) == 4:  # 09-25-2026 (US) or 24-11-2026 (day first): either reading
            add(c, a, b)
            add(c, b, a)
    for y, m, d in _COMPACT_DATE_RE.findall(text):
        add(y, m, d)
    for d, mon, y in _DAY_MONTH_YEAR_RE.findall(text):
        if mon.lower() in _MONTHS:
            add(y, _MONTHS[mon.lower()], d)
    for mon, d, y in _MONTH_DAY_YEAR_RE.findall(text):
        if mon.lower() in _MONTHS:
            add(y, _MONTHS[mon.lower()], d)
    for mon, y in _MONTH_YEAR_RE.findall(text):
        if mon.lower() in _MONTHS:
            add(y, _MONTHS[mon.lower()])
    return found


def official_source(url: str | None) -> bool:
    """A rating agency's own site or an SEC document: the page itself dates what it says."""
    host = urlparse(url or "").netloc.lower().removeprefix("www.")
    if host == "sec.gov" or host.endswith(".sec.gov"):
        return True
    return any(host == d or host.endswith("." + d) for domains in AGENCY_DOMAINS.values() for d in domains)


def check_date(when: date | None, url: str | None, evidence: str | None) -> tuple[date | None, str | None]:
    """(date to keep, date the agent gave but the source does not show).

    A company IR page often lists ratings with no date, and the agent then fills in
    one anyway: the day it ran, or a quarter end from elsewhere on the page. Outside
    agency sites and SEC documents, a date counts only if the quote or the URL shows
    it (the day, or at least its month and year); otherwise the record is undated.
    """
    if when is None or official_source(url):
        return when, None
    shown = dates_in(evidence) | dates_in(url)
    if (when.year, when.month, when.day) in shown or (when.year, when.month, None) in shown:
        return when, None
    return None, when.isoformat()


def weak_reasons(tier: int, agency: str, rating: str, url: str | None, evidence: str | None,
                 rating_class: str | None = None, quoted: str | None = None,
                 rating_type: str | None = None, rated_entity: str | None = None) -> list[str]:
    """`quoted` is the label the source printed when it differs from `rating` (range wording)."""
    reasons = []
    if rating_scale.is_national(rating, rating_type):
        reasons.append(NATIONAL)
    elif agency in rating_scale.SCORED_AGENCIES and (
            not rating_scale.is_short_symbol(agency, rating) if rating_class == "short_term"
            else rating_scale.score(agency, rating) is None):
        reasons.append(NOT_ON_SCALE)
    if says_withdrawn(evidence) or url_says_withdrawn(url, rated_entity):
        reasons.append(WITHDRAWN)
    if evidence and _GRID_RE.search(evidence):
        reasons.append(PRICING_GRID)
    if (bank := bank_table_reason(rating, evidence, rated_entity) or bank_issuer_reason(evidence, rated_entity)):
        reasons.append(bank)
    parsed = urlparse(url or "")
    host = parsed.netloc.lower().removeprefix("www.")
    if not host:
        reasons.append("no source URL")
    elif not parsed.path.strip("/") and not parsed.query:
        reasons.append("URL is a site homepage, not the page with the rating")
    elif _FEED_RE.search(host + parsed.path):
        reasons.append(FEED)
    if tier == 2 and host and not (host == "sec.gov" or host.endswith(".sec.gov")):
        reasons.append("level-2 record not from an SEC document")
    for other, domains in AGENCY_DOMAINS.items():
        if other != agency and any(host == d or host.endswith("." + d) for d in domains):
            reasons.append(f"{agency} rating sourced from a {other} site")
    # Case-sensitive on purpose: symbols are (Aaa vs AAA), and "A" must not match the word "a".
    # A short-term symbol stored as "A-1" may be printed "A1" ("P-1" as "Prime-1").
    printed = [quoted] if quoted else (rating_scale.short_spellings(agency, rating)
                                       if rating_class == "short_term" else [rating])
    symbol = "|".join(re.escape(p) for p in printed)
    if not evidence or not re.search(rf"(?<![A-Za-z0-9+\-])(?:{symbol})(?![A-Za-z0-9+\-])", evidence):
        reasons.append(NO_SYMBOL)
    return reasons


NO_SYMBOL = "evidence does not quote the rating symbol"
NOT_ON_SCALE = "not a rating symbol on the agency's scale"
NATIONAL = "national-scale rating, not the agency's global scale"
WITHDRAWN = "the source says the rating was withdrawn"
PRICING_GRID = "a credit agreement's pricing grid: rating levels that set the loan margin, not the company's rating"
FEED = "URL is a rolling news list, not the page with the rating"
_GRID_RE = re.compile(r"\bPricing (?:Level|Tier|Grid)\b|\bApplicable (?:Rate|Margin)\b|\bPublic Debt Rating\b", re.I)
_FEED_RE = re.compile(r"^ratings\.moodys\.com/ratings-news?/?$")
# Fitch titles a release that ends its coverage "Fitch Affirms X; Withdraws Ratings", and the
# URL slug carries the title. The quote then often holds only the affirmation.
_WITHDRAW_SLUG_RE = re.compile(r"withdraws?-(?P<rest>[a-z0-9-]*)")
_SLUG_FILLER = {"rating", "ratings", "all", "its", "the", "idr", "idrs"}
_SLUG_ISSUE = {"notes", "note", "bonds", "short", "cp", "commercial", "paper", "loan", "loans", "facility",
               "preferred", "debentures", "series", "tranche", "hybrid", "subordinated"}
_WITHDREW_RE = re.compile(r"\bwithdr(?:ew|awn|aws|aw|awing|awal)\b", re.I)
# A withdrawal of all the company's ratings, or of the issuer rating ...
_ALL_RE = re.compile(r"\ball\b[^.;]*\bratings\b", re.I)
_ISSUER_RE = re.compile(r"\bissuer\b|\bIDRs?\b|\bCFR\b|corporate (?:credit|family)", re.I)
# ... or of "the rating" / "its ratings", unless the sentence is about a debt issue.
_THE_RATING_RE = re.compile(r"\b(?:the|its|our)\s+ratings?\b", re.I)
_ISSUE_RE = re.compile(r"\bnotes?\b|\bbonds?\b|debentures?|issue[- ]level|issue ratings?|facility|\bloans?\b|"
                       r"\bpaper\b|tranche|\bseries\b|\bshort[- ]term\b", re.I)


def source_class(url: str | None, rating_class: str) -> str:
    """The class a source fixes whatever the agent called it: the CDS tables in Moody's
    Weekly Market Outlook print each issuer's "Senior Ratings", a senior unsecured rating."""
    if rating_class == "issuer_long_term" and "weekly-market-outlook" in urlparse(url or "").path.lower():
        return "senior_unsecured"
    return rating_class


def url_says_withdrawn(url: str | None, rated_entity: str | None) -> bool:
    """Does the URL slug say this action withdrew the rated entity's ratings?

    "fitch-affirms-walt-disney-at-a-withdraws-ratings-29-09-2025" and
    "fitch-affirms-withdraws-accenture-ratings-08-08-2025" do; "...-withdraws-spirit-ratings"
    on a Boeing record does not (another company), nor does "...-withdraws-notes-rating"
    (one issue).
    """
    m = _WITHDRAW_SLUG_RE.search(urlparse(url or "").path.lower().rsplit("/", 1)[-1])
    if not m:
        return False
    rest = re.sub(r"-?\d{2}-\d{2}-\d{4}$", "", m.group("rest"))
    words = [w for w in rest.split("-") if w and w not in _SLUG_FILLER]
    if any(w in _SLUG_ISSUE for w in words):
        return False
    lead = _lead_word(rated_entity) if rated_entity else None
    return not words or (lead is not None and lead in words)


def says_withdrawn(evidence: str | None) -> bool:
    """Does the quote say the agency withdrew this rating (Fitch's "affirmed ... and
    simultaneously withdrawn all of its ratings", S&P's "withdrew all its ratings on X")?

    A withdrawn rating is no longer current, so it must not fill a cell. A sentence that
    withdraws only an issue rating ("we withdrew our ratings on the redeemed notes") or a
    short-term rating leaves the issuer rating standing and does not count.
    """
    for sentence in re.split(r"(?<=[.;!?])\s+|\s\.\.\.\s", evidence or ""):
        if not _WITHDREW_RE.search(sentence):
            continue
        if _ALL_RE.search(sentence):
            return True
        if _ISSUER_RE.search(sentence) and not re.search(r"\bshort[- ]term\b", sentence, re.I):
            return True
        if _THE_RATING_RE.search(sentence) and not _ISSUE_RE.search(sentence):
            return True
    return False


# Moody's bank tables (its US banking outlooks) list each group under the holding company's
# name, but most columns rate the bank: only "Hold Co Sr Rating" rates the holding company.
_HOLDCO_COL_RE = re.compile(r"\bhold(?:ing)?\s*co\b", re.I)
_HOLDCO_NAME_RE = re.compile(r"\b(?:banc\w*|bankshares|financial|holdings?|corp(?:oration)?|inc(?:orporated)?|"
                             r"group|company|co)\b", re.I)


def bank_table_reason(rating: str, evidence: str | None, rated_entity: str | None) -> str | None:
    """A holding company's rating read off the bank's column of a Moody's bank table.

    Commerce Bancshares' row reads "a2 | a2 | Aa3 | P-1 | A3 | A1(cr) | P-1(cr) | - | STA":
    the A3 is Commerce Bank's issuer rating, and the holding-company column is empty. A
    bank with no holding company (Bank OZK) has no holding-company name and is left alone.
    """
    if not evidence or not rated_entity or not _HOLDCO_NAME_RE.search(rated_entity):
        return None
    segments = [seg for seg in re.split(r"\s+\.\.\.\s+|\n", evidence) if "|" in seg]
    header = next((seg for seg in segments if _HOLDCO_COL_RE.search(seg)), None)
    if header is None:
        return None
    columns = [c.strip() for c in header.split("|")]
    at = next(i for i, c in enumerate(columns) if _HOLDCO_COL_RE.search(c))
    for row in segments:
        cells = [c.strip() for c in row.split("|")]
        if row is header or len(cells) != len(columns) or rating not in cells:
            continue
        if cells[at] != rating:
            return f"a bank's rating in a Moody's bank table; the holding-company column shows '{cells[at]}'"
    return None


_ISSUER_LINE_RE = re.compile(r"\bIssuer:\s*([^\n|]+?)\s*(?:\n|\.\.|\||$)")
_BANK_NAME_RE = re.compile(r"\bbank\b|trust company|\bN\.\s?A\.|national association", re.I)


def bank_issuer_reason(evidence: str | None, rated_entity: str | None) -> str | None:
    """A holding company's record whose quote names a bank as the issuer.

    Moody's rating-action lists start "Issuer: Bank of New York Mellon (The)": that is the
    bank; the holding company is "Bank of New York Mellon Corporation (The)".
    """
    if not evidence or not rated_entity or not _HOLDCO_NAME_RE.search(rated_entity):
        return None
    for name in _ISSUER_LINE_RE.findall(evidence):
        if _BANK_NAME_RE.search(name) and not _HOLDCO_NAME_RE.search(name):
            return f"a bank's rating: the quote names '{name}' as the issuer"
    return None


# A borrowed quote must name the kind of rating it is used for, so an issue-level
# "AA+ on the new notes" never stands in for an issuer rating.
CLASS_WORDS = {
    "issuer_long_term": re.compile(r"issuer|corporate credit", re.I),
    "senior_unsecured": re.compile(r"senior|unsecured", re.I),
}


def borrow_evidence(batch: list[RatingItem]) -> None:
    """Rescue a record whose only flaw is a quote without the symbol, using a sibling's quote.

    S&P writes an issuer rating as "Issuer Credit Rating AA+/Stable/A-1+", and the agent
    often attaches that one quote to the short-term row only, leaving the long-term row
    with prose that does not name the symbol. A sibling's quote is borrowed only if the
    sibling is the same agency, rates the parent, has no URL problem of its own, quotes
    the symbol, and names the kind of rating (issuer / senior) the record claims.
    """
    for item in batch:
        if item.weak_reasons != [NO_SYMBOL]:
            continue
        words = CLASS_WORDS.get(item.rating_class)
        for other in batch:
            if other is item or other.agency != item.agency or not other.evidence or not other.is_parent:
                continue
            if any(r != NO_SYMBOL for r in other.weak_reasons):
                continue
            if words is not None and not words.search(other.evidence):
                continue
            if re.search(rf"(?<![A-Za-z0-9+\-]){re.escape(item.rating)}(?![A-Za-z0-9+\-])", other.evidence):
                item.evidence, item.url = other.evidence, other.url
                item.weak_reasons, item.evidence_strength = [], "strong"
                item.provenance.source_url = other.url
                item.provenance.detail = f"evidence taken from the {other.agency} {other.rating} record at {other.url}"
                break


def _same_company(entity: str | None, company_name: str | None) -> bool:
    return bool(entity and company_name) and \
        norm_name(_STATE_SUFFIX.sub("", entity)) == norm_name(_STATE_SUFFIX.sub("", company_name))


def _is_parent(role: str, entity: str | None, company_name: str, rating_class: str | None = None) -> bool:
    if role == "parent":
        return True
    # The company asked for can itself be a subsidiary (7-Eleven, Inc. of Seven & i), and the agent
    # then may label its own rating "subsidiary". Only the exact name counts here: norm_name drops
    # "Holdings", so it would also match an operating company to its holding company.
    if role == "subsidiary":
        return bool(entity) and _plain(entity) == _plain(company_name)
    return role == "unknown" and _same_company(entity, company_name)


def _plain(name: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", name.lower()).split())


def own_note(r: RatingItem, company_name: str | None) -> bool:
    """A strong rating of a senior unsecured note the company itself issued.

    It is the company's senior unsecured rating, whatever note it is printed for: AutoZone's
    bond prospectus reads "Ratings (Moody's / S&P / Fitch): Baa1 / BBB / BBB". It stands in
    only when no issuer or senior unsecured rating of the company is found, since an
    agency may notch a note below the issuer (Fitch: Corebridge IDR A-, notes BBB+).

    Only notes and bonds: a rating of a credit facility or loan ("assigned a Baa3 rating ...
    to the facility") is left out, since a loan is often secured and rated above the notes.
    """
    return (r.evidence_strength == "strong" and not r.is_parent and r.entity_role == "debt_issue"
            and r.rating_class == "senior_unsecured" and _same_company(r.rated_entity, company_name)
            and not (_LOAN_RE.search(r.evidence or "") and not _NOTE_RE.search(r.evidence or "")))


_LOAN_RE = re.compile(r"\bfacilit(?:y|ies)\b|\bloans?\b|\brevolv", re.I)
_NOTE_RE = re.compile(r"\bnotes?\b|\bbonds?\b|\bdebentures?\b|\bprospectus\b", re.I)
SPECULATIVE_NOTE = ("rating of the company's notes, below investment grade: it may sit a notch or two "
                    "under the issuer rating")


# A subsidiary that issues the group's debt: an operating company named for the group
# (Enterprise Products Operating LLC issues all of Enterprise Products Partners' debt), the
# issuer of notes the quote calls the company's own ("Moody's assigns Baa2 rating to HCA's
# proposed notes", issued by HCA Inc.), or one whose debt the quote says the company
# guarantees. A name alone ("... Finance", "... Capital") is not enough: Rolls-Royce &
# Partners Finance is an engine-leasing joint venture, and captive finance arms are rated
# on their own. Regulated operating subsidiaries (banks, insurers, utilities) never stand in
# for the holding company.
_REGULATED_RE = re.compile(r"\bbank\b|\bbanco\b|\bN\.\s?A\.|national association|savings|trust company|"
                           r"insurance|assurance|\blife\b|reinsurance|casualty|indemnity|electric|\bpower\b|"
                           r"\bgas\b|\blight\b|edison|utilit|\bwater\b", re.I)
_OPERATING_RE = re.compile(r"\boperating\b|\bopco\b", re.I)
_POSSESSIVE_RE = re.compile(r"((?:[A-Z][\w&.\-]*\s+){0,5}[A-Z][\w&.\-]*)['\u2019]s\b")
_GENERIC_LEAD = {"first", "american", "united", "national", "general", "international", "global", "new"}


def _lead_word(name: str) -> str | None:
    words = norm_name(_STATE_SUFFIX.sub("", name)).split()
    return next((w for w in words if len(w) >= 3 and w not in _GENERIC_LEAD), None)


STAND_IN = "debt_issuer"  # entity_role only a review gives: checked to be the group's debt issuer


def debt_issuer(r: RatingItem, company_name: str | None) -> bool:
    """A strong long-term rating of the company's debt-issuing subsidiary, which stands in
    for the company when no rating of the company itself is found. Short-term ratings of
    subsidiaries never stand in. A reviewer may name the stand-in outright (role STAND_IN)."""
    if r.entity_role == STAND_IN:
        return r.evidence_strength == "strong" and r.rating_class in COVERING_CLASSES
    if not company_name or r.is_parent or r.evidence_strength != "strong" or not r.rated_entity \
            or _same_company(r.rated_entity, company_name) or r.rating_class not in COVERING_CLASSES:
        return False
    if r.entity_role not in ("subsidiary", "debt_issue") or _REGULATED_RE.search(r.rated_entity):
        return False
    lead = _lead_word(company_name)
    if lead is None or lead not in norm_name(r.rated_entity).split():
        return False
    if _OPERATING_RE.search(r.rated_entity):
        return True
    evidence = r.evidence or ""
    if re.search(rf"guarantee\w*\s+(?:\w+\s+){{0,6}}?by\s+(?:\w+\s+){{0,3}}?{re.escape(lead)}\b", evidence, re.I):
        return True
    if r.entity_role != "debt_issue" or r.rating_class != "senior_unsecured":
        return False
    # "HCA's proposed notes": the possessive names the company, not the subsidiary
    # ("Vista Energy Argentina S.A.U.'s bonds" names the subsidiary itself).
    company = set(norm_name(_STATE_SUFFIX.sub("", company_name)).split())
    own = {w for w in norm_name(r.rated_entity).split() if len(w) >= 2} - company
    for phrase in _POSSESSIVE_RE.findall(evidence):
        words = set(norm_name(phrase).split())
        if lead in words and not words & own:
            return True
    return False


def counts(r: RatingItem) -> bool:
    """A strong long-term (issuer or senior unsecured) rating of the parent."""
    return r.evidence_strength == "strong" and r.is_parent and r.rating_class in COVERING_CLASSES


def counts_short(r: RatingItem) -> bool:
    """A strong short-term rating of the parent."""
    return r.evidence_strength == "strong" and r.is_parent and r.rating_class == "short_term"


REVIEW_ACTIONS = ("drop", "entity", "class", "date", "rating", "outlook", "stand_in")
ADDED_BASIS = {"parent": "parent", "own_note": "debt_issue", "debt_issuer": STAND_IN}  # basis -> entity_role


def review_key(agency: str, rating_class: str, rating: str, url: str | None) -> tuple:
    """How a reviewed record is matched: agency, class, symbol (short-term normalized) and URL."""
    symbol = rating_scale.normalize_short(agency, rating) if rating_class == "short_term" else (rating or "").strip()
    return agency, rating_class, symbol, (url or "").strip()


def reassess(raw: list[dict], fresh_after: str | None, drop_before: str | None, company_name: str | None = None,
             review: list[dict] | None = None, added: list[dict] | None = None,
             ) -> tuple[list[RatingItem], list[RatingItem], list[RatingSummary]]:
    """Apply today's record rules to records saved by an earlier run: (kept, dropped, summary).

    Range wording is converted, grades and provisional reasons are recomputed, and what
    `drop_before` rules out is set aside, so a saved report reads as a fresh run would,
    without spending credits.

    `review` holds what a person (or a checking pass) found by opening the source page:
    rows with ticker, agency, rating_class, rating, url, action, value, reason, checked.
    `drop` makes the record weak, `entity` says whose rating it really is (a subsidiary's,
    so not the company's), `class` corrects the rating class, `date` gives the date the
    page shows, `rating` gives the symbol the page shows (its `reason` quotes the page and
    becomes the record's evidence), `outlook` gives the outlook, `stand_in` names the
    subsidiary rated and says it is the company's debt issuer, so its rating may stand in.

    `added` holds ratings a review found that the run did not (see `added_item`).
    """
    checks: dict[tuple, list[dict]] = {}
    for e in review or []:
        checks.setdefault(review_key(e["agency"], e["rating_class"], e["rating"], e["url"]), []).append(e)
    kept, dropped = [], []
    for row in raw:
        item = RatingItem.model_validate(row)
        mine = checks.get(review_key(item.agency, item.rating_class, item.rating, item.url), [])
        when, unshown = check_date(parse_date(item.date), item.url, item.evidence)
        if unshown is None:  # an earlier run may already have set the agent's date aside
            unshown = next((m.group(1) for p in item.provisional
                            if (m := re.search(r"the agent gave (\d{4}-\d\d-\d\d)", p))), None)
        for e in mine:
            if e["action"] == "date":
                when, unshown = date.fromisoformat(e["value"]), None
            elif e["action"] == "class":
                item.rating_class = e["value"]
            elif e["action"] == "rating":
                item.rating, item.evidence = e["value"], f"[checked {e['checked']}] {e['reason']}"
            elif e["action"] == "entity":
                item.rated_entity, item.entity_role, item.is_parent = e["value"], "subsidiary", False
            elif e["action"] == "stand_in":
                item.rated_entity, item.entity_role, item.is_parent = e["value"], STAND_IN, False
            elif e["action"] == "outlook":
                item.outlook = e["value"]
        item.rating_class = source_class(item.url, item.rating_class)
        item.date = when.isoformat() if when else None
        if too_old(when, drop_before):
            dropped.append(item)
            continue
        converted_from = next((p.split("'")[1] for p in item.provisional if p.startswith("converted from")), None)
        if converted_from is None:
            item.rating, converted_from = convert_if_range(item.agency, item.rating, item.rating_class)
        if item.rating_class == "short_term":
            item.rating = rating_scale.normalize_short(item.agency, item.rating)
        item.score = rating_scale.score(item.agency, item.rating) if item.rating_class != "short_term" else None
        item.weak_reasons = weak_reasons(item.provenance.tier, item.agency, item.rating, item.url, item.evidence,
                                         item.rating_class, quoted=converted_from, rating_type=item.rating_type,
                                         rated_entity=item.rated_entity)
        item.weak_reasons += [f"checked {e['checked']}: {e['reason']}" for e in mine if e["action"] == "drop"]
        item.evidence_strength = "weak" if item.weak_reasons else "strong"
        item.provisional = provisional_reasons(when, converted_from, fresh_after, unshown)
        kept.append(item)
    for row in added or []:
        item = added_item(row, fresh_after)
        (dropped if too_old(parse_date(item.date), drop_before) else kept).append(item)
    return kept, dropped, summarize(kept, company_name)


def added_item(row: dict, fresh_after: str | None) -> RatingItem:
    """A record from data/ratings_review/<period>_added.csv.

    A person read the source, so the record is strong without the quote and URL checks an
    agent's record goes through. `action` "withdrawn" records that the agency no longer
    rates the company, which sets aside its ratings dated on or before that day.
    """
    when, short = parse_date(row["rating_date"]), row["rating_class"] == "short_term"
    rating = rating_scale.normalize_short(row["agency"], row["rating"]) if short else row["rating"]
    weak = [WITHDRAWN] if row["action"] == "withdrawn" else []
    return RatingItem(
        agency=row["agency"], rating=rating, rating_class=row["rating_class"], rated_entity=row["rated_entity"],
        entity_role=ADDED_BASIS[row["basis"]], is_parent=row["basis"] == "parent",
        outlook=row["outlook"] or None, action=row["action"] or None, date=when.isoformat() if when else None,
        score=None if short else rating_scale.score(row["agency"], rating),
        url=row["url"], evidence=row["evidence"], evidence_strength="weak" if weak else "strong", weak_reasons=weak,
        provisional=provisional_reasons(when, None, fresh_after),
        provenance=Provenance(tier=int(row["tier"]), tier_name=TIER_NAMES[int(row["tier"])], method="review",
                              source_url=row["url"], detail=f"checked {row['checked']}: {row['note']}"))


ISSUER_GRACE_DAYS = 365  # agencies review a rating at least once a year


def _latest(pool) -> list[RatingItem]:
    """Best first: non-provisional, then latest, then issuer over senior unsecured, then lower tier."""
    return sorted(pool, key=lambda r: (not r.provisional, r.date or "", -COVERING_CLASSES.index(r.rating_class)
                                       if r.rating_class in COVERING_CLASSES else 0, -r.provenance.tier),
                  reverse=True)


def _withdrawals(items: list[RatingItem]) -> dict[str, RatingItem]:
    """Per agency, the latest record saying it withdrew the parent's rating."""
    out: dict[str, RatingItem] = {}
    for r in sorted((r for r in items if r.is_parent and WITHDRAWN in r.weak_reasons),
                    key=lambda r: r.date or "", reverse=True):
        out.setdefault(r.agency, r)
    return out


def _current(r: RatingItem, withdrawals: dict[str, RatingItem]) -> bool:
    """Not superseded by a withdrawal: dated after it, or no dated withdrawal."""
    w = withdrawals.get(r.agency)
    return w is None or w.date is None or (r.date is not None and r.date > w.date)


BY_CLASS = ("issuer_long_term", "senior_unsecured", "senior_secured", "subordinated", "short_term")


def by_class(items: list[RatingItem], company_name: str | None = None) -> list[tuple[str, RatingItem]]:
    """Every agency's current strong rating of the company in each class, as (basis, record).

    Where `summarize` picks one long-term rating per agency for the pci cell, this keeps
    the issuer, senior unsecured, senior secured, subordinated and short-term ratings side
    by side, for a benchmark that weighs them into one continuous score. Per agency and
    class the record is chosen as in `summarize` (non-provisional first, then latest;
    nothing on or before a withdrawal). `basis` says whose rating it is: "parent", or,
    for issuer and senior unsecured with no rating of the company itself, "own_note" (its
    own senior unsecured notes) or "debt_issuer" (its debt-issuing subsidiary).
    Provisional records stay in; a blank or pre-fresh_after date shows which they are.
    """
    withdrawals = _withdrawals(items)
    live = [r for r in items if r.evidence_strength == "strong" and _current(r, withdrawals)]
    out: list[tuple[str, RatingItem]] = []
    for agency in sorted({r.agency for r in live}, key=AGENCIES.index):
        mine = [r for r in live if r.agency == agency]
        for cls in BY_CLASS:
            pools = [("parent", [r for r in mine if r.is_parent and r.rating_class == cls])]
            if cls == "senior_unsecured":
                pools.append(("own_note", [r for r in mine if own_note(r, company_name)]))
            if cls in COVERING_CLASSES:
                pools.append(("debt_issuer", [r for r in mine if r.rating_class == cls
                                              and debt_issuer(r, company_name)]))
            for basis, pool in pools:
                if pool:
                    out.append((basis, _latest(pool)[0]))
                    break
    return out


def _close_enough(issuer_date: str | None, other_date: str | None) -> bool:
    """Is the issuer record no more than ISSUER_GRACE_DAYS older than the other one?"""
    if issuer_date is None or other_date is None:
        return issuer_date is None and other_date is None
    return (date.fromisoformat(other_date) - date.fromisoformat(issuer_date)).days <= ISSUER_GRACE_DAYS


def summarize(items: list[RatingItem], company_name: str | None = None) -> list[RatingSummary]:
    """Per agency: the latest strong long-term and short-term ratings of the parent.

    A non-provisional record beats a provisional one whatever their dates (the agency's own
    symbol over a converted "mid-A", anything dated over an undated or old one).

    For long-term, the issuer rating is the one wanted; senior unsecured is a debt-class
    rating that agencies may notch below it (Fitch on bank holding companies: PNC IDR A+,
    senior unsecured A). So a later senior unsecured record gives way to an issuer record
    of the same standing dated at most `ISSUER_GRACE_DAYS` earlier: PNC's 10-Q of 30 Sep
    does not displace Fitch's IDR of 28 Sep. An older issuer record may be stale, and
    the later record then stands.

    When the agency withdrew the parent's rating, a record dated on or before the withdrawal
    (or undated) no longer says what the rating is; only a later action counts. With none,
    the agency's line has no rating and says when it was withdrawn.

    With no issuer or senior unsecured rating of the company from an agency, a rating of
    its own senior unsecured notes stands in (`own_note`), and failing that one of its
    debt-issuing subsidiary (`debt_issuer`), which `via_issuer` names. `notes` says so.
    """
    latest = _latest
    withdrawals = _withdrawals(items)

    def current(r: RatingItem) -> bool:
        return _current(r, withdrawals)

    long: dict[str, RatingItem] = {}
    short: dict[str, RatingItem] = {}
    for r in latest(r for r in items if counts(r) and current(r)):
        long.setdefault(r.agency, r)
    for agency, lt in list(long.items()):
        if lt.rating_class == "issuer_long_term":
            continue
        issuer = next(iter(latest(r for r in items if counts(r) and current(r) and r.agency == agency
                                  and r.rating_class == "issuer_long_term"
                                  and bool(r.provisional) == bool(lt.provisional))), None)
        if issuer is not None and _close_enough(issuer.date, lt.date):
            long[agency] = issuer
    for r in latest(r for r in items if counts_short(r) and current(r)):
        short.setdefault(r.agency, r)
    via: dict[str, str] = {}
    notes: dict[str, list[str]] = {}
    for r in latest(r for r in items if own_note(r, company_name) and current(r)):
        if r.agency not in long:
            long[r.agency] = r
            if r.score is not None and r.score < rating_scale.RATING_MAP["BBB-"]:
                notes[r.agency] = [SPECULATIVE_NOTE]
    for r in latest(r for r in items if debt_issuer(r, company_name) and current(r)):
        if r.agency not in long:
            long[r.agency], via[r.agency] = r, r.rated_entity
            notes[r.agency] = [f"rating of {r.rated_entity}, the company's debt issuer"]

    out = []
    for agency in sorted(set(long) | set(short) | set(withdrawals), key=AGENCIES.index):
        lt, st = long.get(agency), short.get(agency)
        w = withdrawals.get(agency) if lt is None else None
        base = lt or st or w
        out.append(RatingSummary(
            agency=agency,
            rating=lt.rating if lt else None, rating_class=lt.rating_class if lt else None,
            rated_entity=base.rated_entity, outlook=base.outlook if (lt or st) else None,
            date=lt.date if lt else None, score=lt.score if lt else None,
            url=lt.url if lt else None, tier=lt.provenance.tier if lt else None,
            short_term_rating=st.rating if st else None, short_term_date=st.date if st else None,
            short_term_url=st.url if st else None, short_term_tier=st.provenance.tier if st else None,
            provisional=list(lt.provisional) if lt else [],
            withdrawn=(w.date or "undated") if w else None, withdrawn_url=w.url if w else None,
            via_issuer=via.get(agency), notes=notes.get(agency, [])))
    return out


# ---------------------------------------------------------------------- documents and prompt

def _fts_documents(ctx: Context, window_end) -> list[str]:
    if ctx.cid is None:
        return []
    hits = ctx.sec.full_text_search(FTS_QUERY, ctx.cid.cik, ctx.period.start, window_end, FTS_FORMS)
    own = ctx.period.filing.accession if ctx.period.filing is not None else None

    def rank(h: dict) -> tuple:
        return (h["accession"] != own, not (h["form"] or "").startswith("8-K"), h["file_date"] or "")

    urls: list[str] = []
    for h in sorted(hits, key=rank):
        if h["url"] not in urls:
            urls.append(h["url"])
    return urls[:3]


MAX_TERM_SHEETS = 5


def _term_sheets(ctx: Context, window_end: date) -> list:
    """The company's newest pricing term sheets, filed at most a year before the period's end."""
    floor = ctx.period.end - timedelta(days=ISSUER_GRACE_DAYS)
    sheets = [f for f in ctx.filings if f.form == "FWP" and floor <= f.filing_date <= window_end]
    return sorted(sheets, key=lambda f: f.filing_date, reverse=True)[:MAX_TERM_SHEETS]


def _sheet_items(ctx: Context, filing, agencies: set[str], window_end: date) -> list[RatingItem]:
    """The `agencies`' ratings of the company's own senior notes in one term sheet, as records."""
    if not agencies:
        return []
    html = ctx.sec._get(filing.url, as_json=False, ttl=30 * 86400)
    text = BeautifulSoup(html or "", "html.parser").get_text(" ")
    if not (term_sheets.issued_by(text, ctx.company.name) and term_sheets.plain_senior(text)):
        return []
    out = []
    for r in term_sheets.read_ratings(text):
        if r.agency not in agencies:
            continue
        item = to_item(ctx, 2, {
            "agency": r.agency, "rating": r.rating, "rating_class": "senior_unsecured",
            "rating_type": "expected rating of new senior notes", "rated_entity": ctx.company.name,
            "entity_role": "debt_issue", "outlook": r.outlook, "action": "stated",
            "date": filing.filing_date.isoformat(), "source_url": filing.url, "evidence": r.evidence}, window_end)
        if item is not None:
            item.provenance = ctx.provenance(2, "term_sheet", filing.url, "pricing term sheet (FWP), read by code")
            out.append(item)
    return out


SCHEMA = {
    "type": "object",
    "properties": {
        "ratings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "agency": {"type": "string", "enum": AGENCIES},
                    "rating": {"type": "string", "description": "rating symbol only, e.g. AA+, Aa1, BBB-, A-1+, P-1"},
                    "rating_class": {"type": "string", "enum": RATING_CLASSES,
                                     "description": "issuer_long_term = long-term issuer / corporate credit / issuer "
                                                    "default rating; senior_unsecured = senior unsecured debt; "
                                                    "short_term = commercial paper / short-term issuer rating"},
                    "rating_type": {"type": "string", "description": "what is rated, in the source's own words"},
                    "rated_entity": {"type": "string", "description": "legal name of the rated entity as the source "
                                                                      "states it, e.g. 'Wells Fargo & Company' or "
                                                                      "'Wells Fargo Bank, N.A.'"},
                    "entity_role": {"type": "string", "enum": ENTITY_ROLES,
                                    "description": "parent = the listed company itself; subsidiary = an operating "
                                                   "or finance subsidiary; debt_issue = one specific bond or note"},
                    "outlook": {"type": "string", "description": "stable / positive / negative / developing / on watch; empty if not stated"},
                    "action": {"type": "string", "enum": ACTIONS},
                    "date": {"type": "string", "description": "YYYY-MM-DD of the rating action, or the date the page itself gives for the rating (an 'as of' line); empty if the page shows none. Never the day you read the page, and never a date from another part of the page"},
                    "source_url": {"type": "string", "description": "the specific page that shows the rating, not a site homepage"},
                    "evidence": {"type": "string", "description": "one sentence or table row copied verbatim from that page, containing the rating symbol; for a table row, also the column header naming the agency and any 'as of' date the page gives for the table"},
                },
                "required": ["agency", "rating", "rating_class", "rated_entity", "entity_role", "source_url", "evidence"],
            },
        }
    },
    "required": ["ratings"],
}


# A table row alone ("| Baa3 | BBB- |") does not say which column is which agency, and an
# IR page's ratings table often carries no date at all; check_date() treats a date the
# quote does not show as no date.
EVIDENCE_RULE = (
    "For every rating give the URL of the specific page that shows it (not a homepage) and copy one sentence "
    "or table row from that page verbatim as evidence; the evidence must contain the rating symbol. When the "
    "rating sits in a table, put the column header naming the agency and any 'as of' date the page gives for "
    "the table into the evidence too, joined with ' ... '. Give a date only if the page shows one for the "
    "rating; never use today's date or a date taken from another part of the page.")


def _prompt(ctx: Context, tier: int, agencies: list[str], window_end, urls: list[str] | None) -> str:
    scope = {
        2: "Use ONLY the SEC filing documents given in the URLs. Report ratings the company itself states there.",
        3: ("Use official sources only: press releases and issuer pages of the rating agencies themselves "
            "(fitchratings.com, moodys.com, spglobal.com/ratings, dbrs.morningstar.com, kbra.com, ambest.com) and "
            "the company's own investor-relations credit ratings or fixed-income page."),
        4: ("Use reputable news coverage of rating actions (e.g. Reuters, Bloomberg, Wall Street Journal, "
            "Financial Times) when official agency pages are not accessible. Cite the exact article."),
    }[tier]
    lines = [
        f"Find the credit ratings of {ctx.company_line()} from {', '.join(agencies)}.",
        f"Period of interest: {ctx.period_line()}.",
        f"Report (a) the ratings in effect at {ctx.period.end.isoformat()}, and (b) every rating action "
        f"(upgrade, downgrade, affirmation, outlook change, new rating, withdrawal) dated between "
        f"{ctx.period.start.isoformat()} and {window_end.isoformat()}.",
        "The long-term issuer (or senior unsecured) rating of the listed parent company matters most. Also report "
        "short-term ratings and ratings of major subsidiaries if the source states them, with rated_entity and "
        "entity_role filled in so they can be told apart.",
        EVIDENCE_RULE,
        scope,
        "Do not report a rating dated after the window. If an agency does not rate the company, leave it out.",
    ]
    if ctx.settings.need_short_term:
        lines.insert(4, "Short-term ratings of the parent (short-term issuer rating, commercial paper) are required: "
                        "report one for every agency that assigns one.")
    if urls:
        lines.append("Documents: " + ", ".join(urls))
    return "\n".join(lines)


def _retry_prompt(ctx: Context, missing: list[str], found: set[str], window_end) -> str:
    """A second, narrower look at official sources for the agencies the first run missed."""
    wants = []
    for agency in missing:
        sites = " or ".join(AGENCY_DOMAINS.get(agency, ())) or "its own website"
        need = "its short-term rating" if agency in found else (
            "its long-term issuer (or senior unsecured) rating" + (" and its short-term rating"
                                                                   if ctx.settings.need_short_term else ""))
        wants.append(f"- {agency}: on {sites}, find {need} for the company")
    return "\n".join([
        f"A search of official sources for the credit ratings of {ctx.company_line()} found "
        f"{', '.join(sorted(found)) or 'nothing'}, but not the following. Look again, one agency at a time, "
        "on that agency's own website: its issuer page for the company, or its latest rating action press "
        f"release dated on or before {window_end.isoformat()}.",
        *wants,
        f"Period of interest: {ctx.period_line()}.",
        "Report only ratings of the listed parent company, with rated_entity and entity_role filled in. "
        + EVIDENCE_RULE,
        "If the agency's site shows it does not rate the company, or you cannot find a rating there, leave that "
        "agency out. Do not report ratings of subsidiaries, securitization trusts or individual bond issues.",
    ])
