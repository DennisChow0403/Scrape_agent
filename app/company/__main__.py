"""Command line: python -m app.company AAPL FY2026Q3

Examples
  python -m app.company AAPL FY2026Q3                      # everything, all four levels
  python -m app.company AAPL FY2026Q3 --max-tier 1         # free SEC data only, no Firecrawl
  python -m app.company "Wells Fargo" CY2025Q3 --sections ratings,news --max-credits 800
  python -m app.company TSLA FY2025 --indicators revenue,net_income,us-gaap:InventoryNet
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from app.company.firecrawl_agent import FirecrawlAgent
from app.company.indicators import DEFAULT_INDICATORS
from app.company.ladder import TIER_NAMES, Settings
from app.company.models import CompanyReport
from app.company.report import build_report
from app.company.sec import SecClient


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.company", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("company", help="ticker, CIK or company name")
    ap.add_argument("period", help="2025Q3 / FY2025Q3 / FY2025 (fiscal) or CY2025Q3 / CY2025 (calendar)")
    ap.add_argument("--basis", choices=["fiscal", "calendar"], help="override the basis implied by the period string")
    ap.add_argument("--sections", default="financials,news,ratings")
    ap.add_argument("--indicators", default=",".join(DEFAULT_INDICATORS),
                    help="comma list of catalog keys and/or raw XBRL concepts like us-gaap:InventoryNet")
    ap.add_argument("--max-tier", type=int, default=4, choices=[1, 2, 3, 4],
                    help="1 SEC data only | 2 + SEC documents via agent | 3 + official web | 4 + open web")
    ap.add_argument("--no-agent", action="store_true", help="never call Firecrawl (same as --max-tier 1 for financials)")
    ap.add_argument("--max-credits", type=int, default=1000, help="worst-case Firecrawl credit cap for the whole report")
    ap.add_argument("--per-call-credits", type=int, default=250, help="maxCredits for one agent run")
    ap.add_argument("--effort", choices=["low", "medium", "high"], help="agent reasoning effort")
    ap.add_argument("--news-target", type=int, default=10,
                    help="press releases + media items per quarter (a year gets 4x); half is kept for media")
    ap.add_argument("--news-extend-days", type=int, default=0,
                    help="widen the news window past period end, e.g. 45 to catch the earnings release")
    ap.add_argument("--agencies", default="S&P,Moody's,Fitch")
    ap.add_argument("--need-short-term", action="store_true",
                    help="an agency counts as found only with a short-term rating too (more agent runs)")
    ap.add_argument("--no-sa", action="store_true",
                    help="do not use Seeking Alpha (level 4 fills, market data, cross-check)")
    ap.add_argument("--refresh", action="store_true", help="ignore cached agent results")
    ap.add_argument("--out", default="output", help="directory for the JSON report")
    args = ap.parse_args(argv)

    settings = Settings(
        indicators=[s.strip() for s in args.indicators.split(",") if s.strip()],
        sections=tuple(s.strip() for s in args.sections.split(",") if s.strip()),
        max_tier=args.max_tier, use_agent=not args.no_agent, max_credits=args.max_credits,
        per_call_credits=args.per_call_credits, news_target=args.news_target,
        news_extend_days=args.news_extend_days,
        agencies=tuple(a.strip() for a in args.agencies.split(",") if a.strip()),
        need_short_term=args.need_short_term, use_seeking_alpha=not args.no_sa)
    report = build_report(args.company, args.period, basis=args.basis, settings=settings, sec=SecClient(),
                          agent=FirecrawlAgent(refresh=args.refresh, effort=args.effort))

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    name = (report.company.ticker or report.company.name).replace(" ", "_").replace("/", "-")
    path = out_dir / f"{name}_{report.period['requested']}.json"
    path.write_text(json.dumps(report.model_dump(), indent=2, ensure_ascii=False))
    print_report(report)
    print(f"\nJSON written to {path}")
    return 0


def _fmt(value: float | None, unit: str | None) -> str:
    if value is None:
        return "-"
    if unit == "ratio":
        return f"{value:.3f}"
    if unit and unit.endswith("/shares"):
        return f"{value:,.2f} {unit}"
    if abs(value) >= 1e6:
        return f"{value / 1e6:,.1f}M {unit or ''}".rstrip()
    return f"{value:,.2f} {unit or ''}".rstrip()


def print_report(r: CompanyReport) -> None:
    c, p = r.company, r.period
    print(f"{c.name}  ticker={c.ticker or '-'}  cik={c.cik or '-'}  FYE={c.fiscal_year_end or '-'}")
    fiscal = f"fiscal {p['fiscal_year']} {p['fiscal_period']}" if p.get("fiscal_year") else p["requested"]
    print(f"Period {p['requested']} -> {fiscal}: {p['start']} .. {p['end']}"
          + ("" if p["exact"] else "  (estimated)"))
    if p.get("report_filing"):
        print(f"  report: {p['report_filing']['form']} {p['report_filing']['url']}")
    for note in p.get("notes", []):
        print(f"  note: {note}")

    if r.financials:
        print("\nFinancials  (! = see warnings below)")
        warned = []
        for i in r.financials + r.derived:
            src = f"T{i.provenance.tier} {i.provenance.method}" if i.provenance else ""
            mark = "!" if i.warnings else " "
            print(f" {mark}{i.key:27s} {_fmt(i.value, i.unit):>24s}  {src}")
            warned += [f"{i.key}: {w}" for w in i.warnings]
        for w in warned:
            print(f"  ! {w}")
    if r.market is not None:
        m = r.market
        print("\nMarket (period end)")
        if m.market_cap is not None:
            print(f"  price {m.price:,.2f} on {m.price_date} x shares {m.shares / 1e6:,.1f}M ({m.shares_source}, "
                  f"{m.shares_date}) = market cap {m.market_cap / 1e6:,.1f}M")
        if m.enterprise_value is not None:
            multiples = "  ".join(f"{k} {getattr(m, k):.2f}" for k in ("ev_to_revenue", "ev_to_ebitda")
                                  if getattr(m, k) is not None)
            print(f"  enterprise value {m.enterprise_value / 1e6:,.1f}M  {multiples}")
        for note in m.notes:
            print(f"  note: {note}")
    if r.crosscheck:
        if "error" in r.crosscheck:
            print(f"\nSeeking Alpha cross-check: {r.crosscheck['error']}")
        else:
            counts: dict[str, int] = {}
            for line in r.crosscheck["lines"]:
                counts[line["status"]] = counts.get(line["status"], 0) + 1
            print(f"\nSeeking Alpha cross-check ({r.crosscheck['column']}): "
                  + ", ".join(f"{v} {k}" for k, v in counts.items()))
            for line in r.crosscheck["lines"]:
                if line["status"] == "differs":
                    print(f"  ! {line['key']}: ours {_fmt(line['ours'], 'USD')}, SA {_fmt(line['seeking_alpha'], 'USD')}"
                          f"{'  (' + line['note'] + ')' if line['note'] else ''}")
    if r.news:
        print(f"\nNews ({len(r.news)})")
        for n in r.news:
            print(f"  {n.date}  T{n.provenance.tier}  {n.title[:90]}")
    if "ratings" in r.settings.get("sections", []):
        print("\nRatings summary (parent, strong evidence)")
        for s in r.ratings_summary:
            score = f"{s.score:g}" if s.score is not None else "-"
            long = f"{s.rating or '-':6s} score={score:5s} {s.rating_class or '':17s} {s.date or '':10s}"
            short = f"short-term {s.short_term_rating or '-':5s} {s.short_term_date or '':10s}"
            gone = f"  withdrawn {s.withdrawn}" if s.withdrawn else ""
            print(f"  {s.agency:8s} {long}  {short}  {s.outlook or ''}{gone}")
        if not r.ratings_summary:
            print("  none")
        print(f"All rating records ({len(r.ratings)})")
        for x in r.ratings:
            flag = "" if x.evidence_strength == "strong" else f"  WEAK: {'; '.join(x.weak_reasons)}"
            print(f"  {x.agency:8s} {x.rating:6s} {x.rating_class:17s} {x.entity_role:10s} {x.date or '':10s} "
                  f"T{x.provenance.tier}  {(x.rated_entity or '')[:30]}{flag}")

    print("\nLadder")
    for a in r.ladder:
        extra = f" credits={a.credits_used:.0f}" if a.credits_used else (" (cached)" if a.from_cache else "")
        found = f" [{', '.join(a.found)}]" if a.found else ""
        print(f"  {a.section:10s} T{a.tier} {TIER_NAMES[a.tier]:14s} {a.status:8s}{extra}{found}"
              + (f"  - {a.message}" if a.message else ""))
    print(f"\nFirecrawl credits: reported {r.credits_used:.0f}, budget charged (upper bound) {r.credits_upper_bound:.0f}")
    if r.credits_balance_before is not None and r.credits_balance_after is not None:
        print(f"Account balance {r.credits_balance_before:.0f} -> {r.credits_balance_after:.0f} "
              f"({r.credits_balance_before - r.credits_balance_after:.0f} charged, account-wide; billing can lag)")


if __name__ == "__main__":
    sys.exit(main())
