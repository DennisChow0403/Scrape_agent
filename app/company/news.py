"""News for the period down the ladder.

  1 sec_structured  8-K / 6-K current reports filed in the window, titled from their
                    item codes (Item 2.02 = results, 5.02 = officer change, ...). Free.
  3 official_web    the agent lists the company's own press releases in the window.
  4 open_web        the agent lists coverage by established news outlets in the window.

The SEC filings are always listed but do not count toward `news_target`: a full
year has a dozen or more 8-Ks (Tesla FY2025: 14), which would otherwise fill the
quota and stop the ladder before any actual news is fetched. The target counts
press releases and media items only. It is per quarter (a year gets four times
as much), and media keep at least half of it.

Level 2 is not used here: an 8-K's own text adds little over its item codes.
Items dated outside the window are dropped by code, whatever the agent returns.
"""

from __future__ import annotations

import math
import re
from datetime import timedelta

from app.company.ladder import Context, parse_date
from app.company.models import NewsItem
from app.company.periods import add_months
from app.company.sec import CURRENT_REPORT_FORMS, norm_name

# First words too common to identify a company on their own ("American", "First", "Bank").
_GENERIC_FIRST = {"american", "first", "general", "united", "national", "international", "global", "bank",
                  "new", "the", "southern", "northern", "western", "eastern", "royal", "standard", "capital"}

SECTION = "news"

ITEMS_8K = {
    "1.01": ("Entry into a material definitive agreement", "agreement"),
    "1.02": ("Termination of a material definitive agreement", "agreement"),
    "1.03": ("Bankruptcy or receivership", "legal"),
    "1.04": ("Mine safety: shutdown or pattern of violations", "operations"),
    "1.05": ("Material cybersecurity incident", "operations"),
    "2.01": ("Completion of acquisition or disposition of assets", "m&a"),
    "2.02": ("Results of operations and financial condition", "earnings"),
    "2.03": ("Creation of a direct financial obligation", "financing"),
    "2.04": ("Triggering event accelerating a financial obligation", "financing"),
    "2.05": ("Costs of exit or disposal activities", "restructuring"),
    "2.06": ("Material impairment", "earnings"),
    "3.01": ("Notice of delisting or listing rule failure", "legal"),
    "3.02": ("Unregistered sale of equity securities", "financing"),
    "3.03": ("Material modification to rights of security holders", "governance"),
    "4.01": ("Change in certifying accountant", "governance"),
    "4.02": ("Non-reliance on previously issued financial statements", "earnings"),
    "5.01": ("Change in control", "m&a"),
    "5.02": ("Departure or appointment of directors or officers", "management"),
    "5.03": ("Amendment to articles or bylaws; change in fiscal year", "governance"),
    "5.04": ("Temporary suspension of trading under employee benefit plans", "governance"),
    "5.05": ("Amendment to or waiver of the code of ethics", "governance"),
    "5.06": ("Change in shell company status", "governance"),
    "5.07": ("Shareholder vote results", "governance"),
    "5.08": ("Shareholder director nominations", "governance"),
    "7.01": ("Regulation FD disclosure", "other"),
    "8.01": ("Other events", "other"),
    "9.01": ("Financial statements and exhibits", "other"),
}
CATEGORIES = ["earnings", "guidance", "m&a", "financing", "credit_rating", "management", "legal",
              "governance", "restructuring", "agreement", "product", "operations", "other"]


def collect(ctx: Context) -> list[NewsItem]:
    start, end = ctx.window(ctx.settings.news_extend_days)
    # news_target is per quarter, so a year asks for four times as much.
    target = ctx.settings.news_target * (4 if ctx.period.is_annual else 1)
    # Media keep at least half of it: a company's own newsroom is mostly earnings and
    # delivery releases (Tesla FY2025: 8 of 8), and would otherwise use up the target.
    media_reserve = target // 2 if ctx.allows(4) else 0
    items: list[NewsItem] = []
    seen: set[str] = set()

    # ---- 1: SEC current reports
    if ctx.cid is None:
        ctx.record(SECTION, 1, "skipped", message="not an SEC registrant")
    else:
        for f in sorted(ctx.filings, key=lambda f: f.filing_date):
            if f.form not in CURRENT_REPORT_FORMS or not (start <= f.filing_date <= end):
                continue
            codes = [c.strip() for c in f.items.split(",") if c.strip()]
            named = [c for c in codes if c != "9.01"] or codes
            title = "; ".join(f"Item {c} {ITEMS_8K.get(c, ('', ''))[0]}".strip() for c in named) or (f.description or f.form)
            category = next((ITEMS_8K[c][1] for c in named if c in ITEMS_8K), "other")
            items.append(NewsItem(
                title=f"{f.form}: {title}", date=f.filing_date.isoformat(), url=f.url, source="SEC EDGAR",
                category=category, provenance=ctx.provenance(1, "sec_index", f.index_url, f.accession)))
            seen.add(f.url)
        ctx.record(SECTION, 1, "ok" if items else "empty", found=[f"{len(items)} filings"])

    # ---- 3, 4: agent. Only these count toward the target.
    fetched = 0
    for tier in (3, 4):
        if fetched >= target or not ctx.allows(tier):
            break
        want = (target - media_reserve) if tier == 3 else (target - fetched)
        if tier == 4 and ctx.sa is not None:
            # Non-official sources: Seeking Alpha first (free), the agent only for what is still short.
            fetched += _from_seeking_alpha(ctx, start, end, want, items, seen)
            if fetched >= target:
                break
            want = target - fetched
        result = ctx.run_agent(SECTION, tier, _prompt(ctx, tier, start, end, want), SCHEMA)
        if result is None:
            continue
        added, dropped = 0, 0
        for row in (result.data or {}).get("items", []) if isinstance(result.data, dict) else []:
            if added >= want:
                break
            url = (row.get("url") or "").strip()
            when = parse_date(row.get("date"))
            if not url or not row.get("title") or url in seen:
                continue
            if when is None or not (start <= when <= end):
                dropped += 1
                continue
            seen.add(url)
            added += 1
            fetched += 1
            category = row.get("category") if row.get("category") in CATEGORIES else "other"
            items.append(NewsItem(
                title=row["title"].strip(), date=when.isoformat(), url=url, source=row.get("source_name"),
                summary=row.get("summary"), category=category,
                provenance=ctx.provenance(tier, "agent", url, row.get("source_type"))))
        status = "failed" if not result.ok else ("ok" if added else "empty")
        msg = "; ".join(filter(None, [result.error, f"dropped {dropped} outside {start}..{end} or undated" if dropped else None]))
        ctx.record(SECTION, tier, status, found=[f"{added} items"], message=msg or None, result=result)

    items.sort(key=lambda n: (n.date or "", n.provenance.tier))
    return items


def _name_pattern(ctx: Context) -> re.Pattern | None:
    """Titles must name the company: its short name, its first distinctive word, or its ticker."""
    name = norm_name(re.sub(r"\s*/[A-Z]{2}/?\s*$", "", ctx.company.name))
    words = [re.escape(name)] if name else []
    first = name.split()[0] if name else ""
    if len(first) >= 4 and first not in _GENERIC_FIRST:
        words.append(re.escape(first))
    alternatives = [rf"\b{w}\b" for w in words]
    if ctx.company.ticker:
        alternatives.append(rf"(?-i:\b{re.escape(ctx.company.ticker.upper())}\b)")
    return re.compile("|".join(alternatives), re.I) if alternatives else None


def _from_seeking_alpha(ctx: Context, start, end, want: int, items: list[NewsItem], seen: set[str]) -> int:
    """Level 4, free part: Seeking Alpha's news feed, filtered to items that name the company.

    The feed is large and noisy (600+ items for Tesla in 2025, many only touching it), so
    titles must name the company, and within each quarter of the window the most-commented
    items are kept, which spreads them over the period instead of the last few weeks.
    """
    pattern = _name_pattern(ctx)
    if not ctx.company.ticker or pattern is None:
        ctx.record(SECTION, 4, "skipped", message="Seeking Alpha: no ticker")
        return 0
    windows, cursor = [], start
    while cursor <= end:
        stop = min(add_months(cursor, 3) - timedelta(days=1), end)
        windows.append((cursor, stop))
        cursor = stop + timedelta(days=1)
    per_window = math.ceil(want / len(windows))
    added, raw, relevant = 0, 0, 0
    titles = {n.title.lower() for n in items}
    try:
        for a, b in windows:
            pool = ctx.sa.news(ctx.company.ticker, a, b, max_pages=4 if len(windows) > 1 else 8)
            raw += len(pool)
            hits = [n for n in pool if pattern.search(n["title"]) and n["url"] not in seen
                    and n["title"].lower() not in titles and parse_date(n["date"]) and a <= parse_date(n["date"]) <= b]
            relevant += len(hits)
            for n in sorted(hits, key=lambda n: -n["comments"])[:min(per_window, want - added)]:
                seen.add(n["url"])
                titles.add(n["title"].lower())
                added += 1
                items.append(NewsItem(
                    title=n["title"], date=n["date"], url=n["url"], source="Seeking Alpha", summary=n["summary"],
                    provenance=ctx.provenance(4, "seeking_alpha", n["url"],
                                              f"{n['comments']} comments" + ("; paywalled" if n["paywalled"] else ""))))
    except Exception as exc:  # network, throttling, or a non-JSON reply
        ctx.record(SECTION, 4, "failed", found=[f"{added} items"], message=f"Seeking Alpha: {exc}")
        return added
    ctx.record(SECTION, 4, "ok" if added else "empty", found=[f"{added} items"],
               message=f"Seeking Alpha (free): {relevant} of {raw} items name the company; "
                       f"kept the most commented per quarter")
    return added


SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "date": {"type": "string", "description": "publication date, YYYY-MM-DD"},
                    "source_name": {"type": "string", "description": "publisher, e.g. 'Company press release', 'Reuters'"},
                    "url": {"type": "string"},
                    "summary": {"type": "string", "description": "one or two sentences on what happened"},
                    "category": {"type": "string", "enum": CATEGORIES},
                    "source_type": {"type": "string", "enum": ["company", "regulator", "rating_agency", "news_media", "other"]},
                },
                "required": ["title", "date", "url", "source_name"],
            },
        }
    },
    "required": ["items"],
}


def _prompt(ctx: Context, tier: int, start, end, want: int) -> str:
    if tier == 3:
        scope = ("Only official announcements: press releases and news posted by the company itself on its "
                 "investor relations site or newsroom, or on a press-release wire issued by the company. "
                 "No third-party news coverage.")
    else:
        scope = ("Coverage by established news organisations (e.g. Reuters, AP, Bloomberg, Wall Street Journal, "
                 "Financial Times, CNBC, and major trade publications for the company's industry). "
                 "Skip press-release reposts, stock-tip sites, and pages with no clear publication date.")
    return "\n".join([
        f"Find the most important news about {ctx.company_line()} published between {start.isoformat()} and "
        f"{end.isoformat()} (inclusive).",
        f"Context: this window covers {ctx.period_line()}.",
        scope,
        f"Return up to {want} items, most material first (earnings, guidance, M&A, financing, credit ratings, "
        "management changes, litigation, major operational events). Every item must have its real publication "
        "date inside the window and the URL of the page it came from.",
    ])
