"""Financial indicators down the ladder.

  1 sec_structured  XBRL company facts, pinned to the period's own 10-Q/10-K/20-F.
  2 sec_document    the agent reads that filing (or, for 20-F/40-F filers asking for a
                    quarter, the 6-K exhibits filed after the period), locked to those URLs.
  3 official_web    the agent may use the issuer's IR site and non-US regulators/exchanges.
  4 open_web        the agent may use any source it can cite.

Agent output is checked by code before it is accepted: the period end must match,
a flow must cover a quarter (or a year) and not a year-to-date span, and numbers
are rescaled from the "in millions" heading the agent copies.
"""

from __future__ import annotations

import re
from datetime import timedelta

from app.company.indicators import DERIVED, INCLUDES_CURRENT, IndicatorSpec, resolve_indicator
from app.company.ladder import Context, parse_date
from app.company.models import Indicator
from app.company.periods import QUARTER_DAYS, YEAR_DAYS, days_between

SECTION = "financials"
SCALE = {"units": 1, "thousands": 1e3, "millions": 1e6, "billions": 1e9}
NON_LTD_SHORT_TERM = ("us-gaap:ShortTermBorrowings", "us-gaap:CommercialPaper", "us-gaap:OtherShortTermBorrowings")
EXHIBIT_HINTS = ("financialstatement", "results", "interim", "quarter", "earnings", "pressrelease", "report", "mda")


def collect(ctx: Context) -> tuple[list[Indicator], list[Indicator]]:
    specs = [resolve_indicator(k) for k in ctx.settings.indicators]
    found: dict[str, Indicator] = {}

    # ---- 1: XBRL facts
    if ctx.book is None:
        ctx.record(SECTION, 1, "skipped", message="no SEC XBRL facts for this company")
    else:
        for spec in specs:
            hit = ctx.book.value(spec, ctx.period)
            if hit is None:
                continue
            url = ctx.period.filing.url if ctx.period.filing is not None and hit.accession == ctx.period.filing.accession else None
            found[spec.key] = Indicator(
                key=spec.key, label=spec.label, value=hit.value, unit=hit.unit,
                period_start=hit.start.isoformat() if hit.start else None, period_end=hit.end.isoformat(),
                provenance=ctx.provenance(1, hit.method, url, f"{hit.concept}; {hit.detail}".rstrip("; ")),
                warnings=[hit.caveat] if hit.caveat else [])
        missing = [s.key for s in specs if s.key not in found]
        ctx.record(SECTION, 1, "ok" if not missing else ("partial" if found else "empty"),
                   found=[k for k in found], message=f"missing: {', '.join(missing)}" if missing else None)

    # ---- 2..4: agent
    for tier in (2, 3, 4):
        missing_specs = [s for s in specs if s.key not in found]
        if not missing_specs or not ctx.allows(tier):
            break
        if tier == 4 and ctx.sa is not None:
            # Non-official sources: Seeking Alpha first (free), the agent only for what it lacks.
            found.update(_fill_from_seeking_alpha(ctx, missing_specs))
            missing_specs = [s for s in specs if s.key not in found]
            if not missing_specs:
                break
        if tier == 2:
            urls = _period_documents(ctx)
            if not urls:
                ctx.record(SECTION, 2, "skipped", message="no SEC document found for this period")
                continue
            prompt = _prompt(ctx, missing_specs, tier, urls)
            result = ctx.run_agent(SECTION, 2, prompt, _schema(missing_specs), urls=urls, strict_urls=True)
        else:
            result = ctx.run_agent(SECTION, tier, _prompt(ctx, missing_specs, tier, None), _schema(missing_specs))
        if result is None:
            continue
        accepted, rejected = _accept(ctx, tier, missing_specs, result.data)
        found.update(accepted)
        status = "ok" if accepted and len(accepted) == len(missing_specs) else ("partial" if accepted else "empty")
        if not result.ok:
            status = "failed"
        msg = "; ".join(filter(None, [result.error, f"rejected: {'; '.join(rejected)}" if rejected else None]))
        ctx.record(SECTION, tier, status, found=list(accepted), message=msg or None, result=result)

    ltd_includes_current = _settle_long_term_debt(ctx, found)
    indicators = []
    for spec in specs:
        indicators.append(found.get(spec.key) or Indicator(key=spec.key, label=spec.label, note="not found at any tier tried"))
    return indicators, _derive(ctx, found, ltd_includes_current)


# ---------------------------------------------------------------------- Seeking Alpha

def _fill_from_seeking_alpha(ctx: Context, specs: list[IndicatorSpec]) -> dict[str, Indicator]:
    """Level 4, free part: the vendor's standardized statements, for indicators no official source gave."""
    from app.company.seeking_alpha import indicator_values

    ticker = ctx.company.ticker
    if not ticker:
        ctx.record(SECTION, 4, "skipped", message="Seeking Alpha: no ticker")
        return {}
    column = ctx.period.end.strftime("%b %Y")
    try:
        rows = ctx.sa.statement_rows(ticker, ctx.period.end, ctx.period.is_annual)
    except Exception as exc:  # network, throttling, or a non-JSON reply
        ctx.record(SECTION, 4, "failed", message=f"Seeking Alpha: {exc}")
        return {}
    if not rows:
        ctx.record(SECTION, 4, "empty", message=f"Seeking Alpha has no {'annual' if ctx.period.is_annual else 'quarterly'} "
                                                f"column for {column} (it opens only the last five years and five quarters)")
        return {}
    values = indicator_values(rows)
    out: dict[str, Indicator] = {}
    for spec in specs:
        if spec.key not in values:
            continue
        value, row, note = values[spec.key]
        out[spec.key] = Indicator(
            key=spec.key, label=spec.label, value=value, unit="USD/shares" if spec.unit == "per_share" else "USD",
            period_start=ctx.period.start.isoformat(), period_end=ctx.period.end.isoformat(),
            provenance=ctx.provenance(4, "seeking_alpha", f"https://seekingalpha.com/symbol/{ticker}/financials",
                                      f"row {row}, column {column}"),
            warnings=["vendor value (Seeking Alpha, standardized, in USD)"] + ([note] if note else []))
    missing = [s.key for s in specs if s.key not in out]
    ctx.record(SECTION, 4, "ok" if not missing else ("partial" if out else "empty"), found=list(out),
               message="Seeking Alpha (free)" + (f"; still missing: {', '.join(missing)}" if missing else ""))
    return out


# ---------------------------------------------------------------------- long-term debt

MATURITIES = tuple(f"us-gaap:LongTermDebtMaturitiesRepaymentsOfPrincipal{s}" for s in (
    "InNextTwelveMonths", "InYearTwo", "InYearThree", "InYearFour", "InYearFive", "AfterYearFive"))


def classify_long_term_debt(book, period_end) -> tuple[bool | None, str]:
    """Does us-gaap:LongTermDebt include current maturities for this filer?

    The concept is defined to include them, but some filers (Tesla, Darden) tag only the
    non-current part with it. The 10-K maturity schedule settles it: LongTermDebt is
    close either to the schedule total or to the total minus what falls due within a year.
    Tagging practice is stable for a filer, so a quarter without a schedule uses the latest
    10-K one. Returns (True / False / None for "cannot tell", explanation).
    """
    ltd = book.instants("us-gaap:LongTermDebt")
    schedule = [book.instants(c) for c in MATURITIES]
    dates = sorted(d for d in ltd if d in schedule[0])
    if not dates:
        return None, "no debt maturity schedule in XBRL to check it against"
    # Only a date with a material amount due within a year can tell the two readings apart
    # (Darden had nothing due in May 2025). Of those, take the one nearest the period, before
    # or after: practice can change over a decade (Darden tagged the total in 2012).
    def due_share(d) -> float:
        total_d = sum(s[d] for s in schedule if d in s)
        return schedule[0][d] / total_d if total_d > 0 else 0.0
    telling = [d for d in dates if due_share(d) >= 0.02] or dates
    on = min(telling, key=lambda d: (abs((d - period_end).days), d > period_end))
    total = sum(s[on] for s in schedule if on in s)
    next12 = schedule[0][on]
    if total <= 0:
        return None, f"maturity schedule at {on} is empty"
    dev_total = abs(ltd[on] - total) / total
    dev_noncurrent = abs(ltd[on] - (total - next12)) / total
    facts = (f"at {on}, LongTermDebt {ltd[on] / 1e6:,.0f}M against maturities of {total / 1e6:,.0f}M, "
             f"{next12 / 1e6:,.0f}M of them due within a year")
    # Carrying amounts differ from principal by discounts and fees, so allow 5%, but only call it
    # when the two readings are clearly apart (an incomplete schedule fits neither).
    if min(dev_total, dev_noncurrent) > 0.05 or abs(dev_total - dev_noncurrent) < 0.02:
        return None, f"{facts}: fits neither reading clearly"
    if dev_total < dev_noncurrent:
        return True, f"{facts}: it is the total, current maturities included"
    return False, f"{facts}: it is the non-current part"


def _settle_long_term_debt(ctx: Context, found: dict[str, Indicator]) -> bool:
    """Decide whether long_term_debt already holds current maturities, and say so on the indicator."""
    ltd = found.get("long_term_debt")
    if ltd is None or ltd.provenance is None or ltd.provenance.tier != 1:
        return False  # not found, or read by the agent, which was asked for the non-current part
    concept = (ltd.provenance.detail or "").split(";")[0].strip()
    if concept not in INCLUDES_CURRENT:
        return False
    if concept != "us-gaap:LongTermDebt" or ctx.book is None:
        return True  # the concept name itself says "including current maturities"
    includes, why = classify_long_term_debt(ctx.book, ctx.period.end)
    ltd.warnings = [w for w in ltd.warnings if "current maturities" not in w]
    ltd.provenance.detail = f"{concept}; {why}"
    if includes is False:
        return False
    ltd.warnings.append(f"includes current maturities ({why})" if includes else
                        f"may include current maturities; {why}")
    return True


# ---------------------------------------------------------------------- documents

def _period_documents(ctx: Context) -> list[str]:
    p = ctx.period
    if p.filing is not None:
        return [p.filing.url]
    if ctx.cid is None:
        return []
    # Annual-only filers (20-F/40-F) publish quarterly numbers as 6-K exhibits after the period.
    # Exhibit names say little ("EX-99.1", d135504dex991.htm), so full-text search finds the
    # 6-K whose exhibits actually carry financial statements; the one with the most hits wins.
    window = (p.end + timedelta(days=1), p.end + timedelta(days=120))
    hits = ctx.sec.full_text_search('revenue OR revenues OR "net income" OR "total assets"',
                                    ctx.cid.cik, *window, ["6-K", "6-K/A"])
    groups: dict[str, list[dict]] = {}
    for h in hits:
        if "certif" not in _squash(h["url"].rsplit("/", 1)[-1]):
            groups.setdefault(h["accession"], []).append(h)
    if groups:
        def group_rank(acc: str) -> tuple:
            docs = groups[acc]
            return (-(len(docs) + sum(_doc_score(d["url"]) for d in docs)), docs[0]["file_date"] or "")
        urls: list[str] = []
        for acc in sorted(groups, key=group_rank):
            urls += [d["url"] for d in sorted(groups[acc], key=lambda d: -_doc_score(d["url"]))]
            if len(urls) >= 2:
                break
        return urls[:4]

    # No full-text hits (older filings, or the index lags): fall back to exhibit names.
    six_ks = sorted((f for f in ctx.filings if f.form in ("6-K", "6-K/A") and window[0] <= f.filing_date <= window[1]),
                    key=lambda f: f.filing_date)
    scored = [(_doc_score(d["name"] + d["description"]), d["url"]) for f in six_ks[:8] for d in ctx.sec.filing_documents(f)
              if d["type"].upper().startswith(("EX-99", "6-K")) and d["url"].lower().endswith((".htm", ".html", ".pdf"))]
    return [url for score, url in sorted(scored, key=lambda t: -t[0]) if score > 0][:4]


def _squash(text: str) -> str:
    return "".join(ch for ch in text.lower() if ch.isalpha())


def _doc_score(text: str) -> int:
    squashed = _squash(text)
    return -5 if "certif" in squashed else sum(h in squashed for h in EXHIBIT_HINTS)


# ---------------------------------------------------------------------- agent prompt + schema

def _schema(specs: list[IndicatorSpec]) -> dict:
    return {
        "type": "object",
        "properties": {
            "values": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "indicator": {"type": "string", "enum": [s.key for s in specs]},
                        "value_as_shown": {"type": "number", "description": "the number exactly as printed; negative if shown in parentheses"},
                        "scale": {"type": "string", "enum": list(SCALE), "description": "from the table heading, e.g. '(in millions)'; 'units' for per-share amounts"},
                        "currency": {"type": "string", "description": "ISO code, e.g. USD"},
                        "line_item": {"type": "string", "description": "the row label as printed"},
                        "column_header": {"type": "string", "description": "the column heading as printed"},
                        "period_start": {"type": "string", "description": "YYYY-MM-DD; empty for balance-sheet items"},
                        "period_end": {"type": "string", "description": "YYYY-MM-DD"},
                        "source_url": {"type": "string", "description": "URL of the document the number was read from"},
                    },
                    "required": ["indicator", "value_as_shown", "scale", "period_end", "source_url"],
                },
            }
        },
        "required": ["values"],
    }


_SOURCES = {
    2: "Use ONLY the SEC filing document(s) given in the URLs. Do not visit any other site.",
    3: ("Use ONLY official sources published by the company itself (investor relations site, earnings press "
        "release, quarterly or annual report, shareholder letter) or by a securities regulator or stock exchange "
        "(SEC EDGAR, SEDAR+, Companies House, LSE RNS, Euronext, HKEXnews, EDINET, ASX, and similar). Do not use "
        "news media, data aggregators or wikis."),
    4: ("Prefer official sources (company IR site, regulatory filings). If none has the figure, a reputable "
        "financial publication or data provider is acceptable, as long as the exact page is cited."),
}


def _prompt(ctx: Context, specs: list[IndicatorSpec], tier: int, urls: list[str] | None) -> str:
    p = ctx.period
    span = "fiscal year" if p.is_annual else "three months (one quarter)"
    lines = [
        "Extract reported financial statement figures.",
        f"Company: {ctx.company_line()}.",
        f"Period: {ctx.period_line()}.",
        "",
        "Indicators to find:",
    ]
    for s in specs:
        kind = "balance at period end" if s.kind == "instant" else f"amount for the {span}"
        lines.append(f"- {s.key}: {s.label} ({kind}){'; ' + s.hint if s.hint else ''}")
    lines += [
        "",
        "Rules:",
        f"- Income statement and cash flow items: use the column for exactly the {span} ending {p.end.isoformat()}. "
        "If a statement shows only a year-to-date column (common for cash flow statements), report that column "
        "with its real period_start and period_end. Never add, subtract or annualize anything yourself.",
        f"- Balance sheet items: use the column as of {p.end.isoformat()}.",
        "- Copy the number exactly as printed and give the scale stated in the table heading.",
        "- Copy the row label and column heading. If an indicator is not reported, leave it out; never estimate.",
        f"- {_SOURCES[tier]}",
    ]
    if urls:
        lines.append("Documents: " + ", ".join(urls))
    return "\n".join(lines)


def _accept(ctx: Context, tier: int, specs: list[IndicatorSpec], data) -> tuple[dict[str, Indicator], list[str]]:
    by_key = {s.key: s for s in specs}
    accepted: dict[str, Indicator] = {}
    rejected: list[str] = []
    tolerance = 7 if ctx.period.exact else 25
    for row in (data or {}).get("values", []) if isinstance(data, dict) else []:
        spec = by_key.get(row.get("indicator"))
        if spec is None or spec.key in accepted or row.get("value_as_shown") is None:
            continue
        end = parse_date(row.get("period_end"))
        if end is None or abs((end - ctx.period.end).days) > tolerance:
            rejected.append(f"{spec.key} (period end {row.get('period_end')})")
            continue
        start = parse_date(row.get("period_start"))
        if spec.kind != "instant":
            bounds = YEAR_DAYS if ctx.period.is_annual else QUARTER_DAYS
            if start is None or not (bounds[0] <= days_between(start, end) <= bounds[1]):
                rejected.append(f"{spec.key} (covers {row.get('period_start')}..{row.get('period_end')}, not one "
                                f"{'year' if ctx.period.is_annual else 'quarter'})")
                continue
        scale = 1 if spec.unit == "per_share" else SCALE.get(row.get("scale"), 1)
        currency = (row.get("currency") or "").upper() or None
        unit = f"{currency}/shares" if spec.unit == "per_share" and currency else currency
        detail = " | ".join(filter(None, [row.get("line_item"), row.get("column_header"),
                                          f"{row.get('value_as_shown')} {row.get('scale')}"]))
        label = row.get("line_item") or ""
        warnings = [f"row '{label}' {msg}" for pattern, msg in spec.label_warnings if re.search(pattern, label, re.I)]
        accepted[spec.key] = Indicator(
            key=spec.key, label=spec.label, value=float(row["value_as_shown"]) * scale, unit=unit,
            period_start=start.isoformat() if start else None, period_end=end.isoformat(),
            provenance=ctx.provenance(tier, "agent", row.get("source_url"), detail),
            note="read by the Firecrawl agent; check against the source", warnings=warnings)
    return accepted, rejected


# ---------------------------------------------------------------------- derived

def _derive(ctx: Context, found: dict[str, Indicator], ltd_includes_current: bool) -> list[Indicator]:
    values = {k: v.value for k, v in found.items() if v.value is not None}
    debt_note = None
    if ltd_includes_current:
        # long_term_debt already holds current maturities; only borrowings that are not
        # long-term debt (short-term loans, commercial paper) may still be added.
        values.pop("current_debt", None)
        extra = [h for c in NON_LTD_SHORT_TERM if ctx.book and (h := ctx.book.value(
            IndicatorSpec(c, c, "instant", "currency", (c,)), ctx.period))]
        if extra:
            values["current_debt"] = sum(h.value for h in extra)
            debt_note = ("long_term_debt already includes current maturities, so only short-term borrowings ("
                         + " + ".join(h.concept for h in extra) + ") were added to it")
        else:
            debt_note = ("long_term_debt already includes current maturities and no separate short-term "
                         "borrowings are reported, so total debt equals long_term_debt")
    units = {v.unit for v in found.values() if v.value is not None and v.unit and "/" not in v.unit}
    currency = units.pop() if len(units) == 1 else None
    out = []
    for d in DERIVED:
        if d.annual_only and not ctx.period.is_annual:
            continue
        if not all(k in values for k in d.inputs):
            continue
        try:
            value = d.fn(values)
        except (KeyError, ZeroDivisionError):
            value = None
        if value is None:
            continue
        tiers = sorted({found[k].provenance.tier for k in d.inputs if found[k].provenance})
        uses_debt = "long_term_debt" in d.inputs
        inherited = [f"{k}: {w}" for k in d.inputs for w in found[k].warnings]
        out.append(Indicator(
            key=d.key, label=d.label, value=value, unit=currency if d.unit == "currency" else "ratio",
            period_start=ctx.period.start.isoformat(), period_end=ctx.period.end.isoformat(),
            provenance=ctx.provenance(max(tiers) if tiers else 1, "derived", None, d.formula),
            note=debt_note if uses_debt else None, warnings=inherited))
    return out
