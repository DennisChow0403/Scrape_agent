"""Credit ratings down the ladder, until every agency in `agencies` is covered.

SEC does not publish ratings as data, so there is no level 1. What SEC does have
is what the company says about its own ratings:

  2 sec_document    EDGAR full-text search (free) finds the company's filings in the
                    window that name a rating agency; the agent reads at most three of
                    them, locked to those URLs. No hits = no agent run, no credits.
  3 official_web    rating agency press releases (Fitch, Moody's, S&P, DBRS Morningstar,
                    KBRA, AM Best) and the company's own IR credit-ratings page.
  4 open_web        news coverage of rating actions.

A rating counts for the period if it was in effect at period end or the action
happened inside the window; anything dated after the window is dropped by code.
"""

from __future__ import annotations

from datetime import timedelta

from app.company.ladder import Context, parse_date
from app.company.models import RatingItem

SECTION = "ratings"
AGENCIES = ["S&P", "Moody's", "Fitch", "DBRS Morningstar", "KBRA", "AM Best", "Other"]
FTS_QUERY = '"Moody\'s" OR "Fitch Ratings" OR "S&P Global Ratings" OR "Standard & Poor\'s"'
FTS_FORMS = ["10-K", "10-Q", "8-K", "20-F", "40-F", "6-K"]


def collect(ctx: Context) -> list[RatingItem]:
    p = ctx.period
    # A 10-Q filed ~40 days after the quarter states the ratings as of then; allow for it.
    window_end = max(p.end + timedelta(days=75), p.filing.filing_date if p.filing is not None else p.end)
    targets = set(ctx.settings.agencies)
    items: list[RatingItem] = []
    seen: set[tuple] = set()

    def covered() -> set[str]:
        return {r.agency for r in items}

    ctx.record(SECTION, 1, "skipped", message="SEC publishes no ratings data; starting at level 2")

    for tier in (2, 3, 4):
        if targets <= covered() or not ctx.allows(tier):
            break
        missing = sorted(targets - covered())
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
        added, dropped = [], 0
        for row in (result.data or {}).get("ratings", []) if isinstance(result.data, dict) else []:
            agency, rating = row.get("agency"), (row.get("rating") or "").strip()
            if agency not in AGENCIES or not rating or rating.lower() in ("n/a", "none", "not rated"):
                continue
            when = parse_date(row.get("date"))
            if when is not None and when > window_end:
                dropped += 1
                continue
            key = (agency, (row.get("rating_type") or "").lower(), rating, row.get("date"))
            if key in seen:
                continue
            seen.add(key)
            added.append(agency)
            items.append(RatingItem(
                agency=agency, rating=rating, rating_type=row.get("rating_type"), outlook=row.get("outlook") or None,
                action=row.get("action"), date=when.isoformat() if when else None, url=row.get("source_url"),
                evidence=row.get("evidence"), provenance=ctx.provenance(tier, "agent", row.get("source_url"))))
        status = "failed" if not result.ok else ("ok" if targets <= covered() else ("partial" if added else "empty"))
        msg = "; ".join(filter(None, [result.error, f"dropped {dropped} dated after {window_end}" if dropped else None]))
        ctx.record(SECTION, tier, status, found=sorted(set(added)), message=msg or None, result=result)

    items.sort(key=lambda r: (r.agency, r.date or "", r.provenance.tier))
    return items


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


SCHEMA = {
    "type": "object",
    "properties": {
        "ratings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "agency": {"type": "string", "enum": AGENCIES},
                    "rating": {"type": "string", "description": "rating symbol, e.g. AA+, Aa1, BBB-, A-1+, P-1"},
                    "rating_type": {"type": "string", "description": "what is rated: long-term issuer/corporate credit, senior unsecured debt, short-term/commercial paper, ..."},
                    "outlook": {"type": "string", "description": "stable / positive / negative / developing / on watch; empty if not stated"},
                    "action": {"type": "string", "enum": ["affirmed", "upgraded", "downgraded", "assigned", "outlook_changed", "placed_on_watch", "withdrawn", "stated"]},
                    "date": {"type": "string", "description": "YYYY-MM-DD of the rating action, or of the document stating the rating"},
                    "source_url": {"type": "string"},
                    "evidence": {"type": "string", "description": "one short sentence quoted from the source"},
                },
                "required": ["agency", "rating", "source_url"],
            },
        }
    },
    "required": ["ratings"],
}


def _prompt(ctx: Context, tier: int, agencies: list[str], window_end, urls: list[str] | None) -> str:
    scope = {
        2: "Use ONLY the SEC filing documents given in the URLs. Report ratings the company itself states there.",
        3: ("Use official sources only: press releases and rating pages of the rating agencies themselves "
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
        "Prefer the long-term issuer / corporate credit rating; include senior unsecured and short-term ratings "
        "if stated. Ratings of the parent company only, not of subsidiaries or individual bond issues, unless "
        "that is all there is (then say so in rating_type).",
        scope,
        "Do not report a rating dated after the window. If an agency does not rate the company, leave it out.",
    ]
    if urls:
        lines.append("Documents: " + ", ".join(urls))
    return "\n".join(lines)
