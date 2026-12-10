"""Build one company/period report: identify the company, pin the period, run the sections."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from dotenv import load_dotenv

from app.company import financials, market, news, ratings
from app.company.firecrawl_agent import FirecrawlAgent
from app.company.indicators import DEFAULT_INDICATORS, resolve_indicator
from app.company.ladder import Budget, Context, Settings
from app.company.models import CompanyInfo, CompanyReport, MarketData
from app.company.periods import parse_period
from app.company.sec import SecClient, looks_like_ticker
from app.company.seeking_alpha import SeekingAlpha, crosscheck
from app.company.xbrl import FactBook, estimated_period, resolve_period

load_dotenv()


def build_report(company: str, period: str, *, basis: str | None = None, settings: Settings | None = None,
                 sec: SecClient | None = None, agent: FirecrawlAgent | None = None,
                 sa: SeekingAlpha | None = None, use_sec: bool = True) -> CompanyReport:
    """`use_sec=False` skips the SEC lookup, for a company the caller knows is not a registrant
    (a name lookup could otherwise land on a different company with a similar name)."""
    settings = settings or Settings(indicators=list(DEFAULT_INDICATORS))
    for key in settings.indicators:
        resolve_indicator(key)  # fail fast on a typo, before any network call
    sec = sec or SecClient()
    agent = agent or FirecrawlAgent()
    if settings.use_seeking_alpha:
        sa = sa or SeekingAlpha()
        sa = sa if sa.available else None
    else:
        sa = None
    request = parse_period(period, basis)

    cid = sec.lookup(company) if use_sec else None
    filings, book, subs = [], None, None
    if cid is not None:
        subs = sec.submissions(cid.cik) or {}
        start_hint = request.calendar_bounds()[0].replace(year=request.year - 1)
        filings = sec.filings(cid.cik, since=start_hint)
        facts = sec.company_facts(cid.cik)
        book = FactBook(facts) if facts else None
        info = CompanyInfo(query=company, name=subs.get("name") or cid.name, ticker=cid.ticker, cik=cid.cik,
                           sec_registrant=True, sic=subs.get("sic"), sic_description=subs.get("sicDescription"),
                           fiscal_year_end=subs.get("fiscalYearEnd"), exchanges=subs.get("exchanges") or [])
        resolved = resolve_period(request, filings, book, info.fiscal_year_end)
    else:
        info = CompanyInfo(query=company, name=company)
        resolved = estimated_period(request, None, [])
        if not use_sec:
            resolved.notes.append(f"'{company}' marked as not an SEC registrant by the caller; SEC levels are skipped")
        elif looks_like_ticker(company):
            resolved.notes.append(
                f"'{company}' is not a current SEC ticker (delisted, renamed, or not a US filer); SEC levels are "
                "skipped. For a company that has left the exchange, pass its CIK; otherwise pass the full name")
        else:
            resolved.notes.append(f"'{company}' not found among SEC registrants; SEC levels are skipped")

    ctx = Context(company=info, cid=cid, period=resolved, filings=filings, book=book, sec=sec, agent=agent,
                  settings=settings, budget=Budget(settings.max_credits, settings.per_call_credits), sa=sa)

    jobs = {"financials": financials.collect, "news": news.collect, "ratings": ratings.collect}
    wanted = [s for s in settings.sections if s in jobs]
    may_spend = settings.use_agent and settings.max_tier >= 2 and agent.available
    balance_before = agent.remaining_credits() if may_spend else None
    with ThreadPoolExecutor(max_workers=len(wanted) or 1) as pool:
        futures = {name: pool.submit(jobs[name], ctx) for name in wanted}
        results = {name: f.result() for name, f in futures.items()}
    live_runs = any(a.job_id and not a.from_cache for a in ctx.log)
    balance_after = agent.remaining_credits() if may_spend and live_runs else balance_before

    fin, derived = results.get("financials", ([], []))
    rating_items, rating_summary = results.get("ratings", ([], []))
    ctx.log.sort(key=lambda a: (["financials", "news", "ratings"].index(a.section), a.tier))

    # Market data and the cross-check add information without replacing any value, so they
    # run whenever Seeking Alpha is keyed, whatever --max-tier says about level 4 fills.
    market_data = None
    if sa is not None and "financials" in wanted:
        values = {i.key: i.value for i in fin + derived if i.value is not None}
        try:
            market_data = market.compute(ctx, values, sa)
        except Exception as exc:  # network or throttling: the report stands without it
            market_data = MarketData(notes=[f"Seeking Alpha market data failed: {exc}"])

    report = CompanyReport(
        company=info, period=resolved.to_dict(), financials=fin, derived=derived,
        news=results.get("news", []), ratings=rating_items, ratings_summary=rating_summary,
        market=market_data, ladder=ctx.log,
        credits_used=ctx.budget.reported, credits_upper_bound=ctx.budget.used,
        credits_balance_before=balance_before, credits_balance_after=balance_after,
        settings=settings.to_dict(), generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    if sa is not None and "financials" in wanted and info.ticker:
        try:
            report.crosscheck = crosscheck(report.model_dump(), sa)
        except Exception as exc:  # no SA column for the period, network, throttling
            report.crosscheck = {"error": str(exc)}
    return report
