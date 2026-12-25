"""Batch ratings for a pci-2026 round: draft rating CSVs in pci's format, for review.

    python -m app.company.batch --pci-root ../pci-2026 --period 2026q3
    python -m app.company.batch --pci-root ../pci-2026 --period 2026q3 --industries qsr,bank --max-credits-total 3000

Cheapest first: `--max-tier 2` reads only the company's own SEC filings, and only for
companies whose filings name a rating agency (EDGAR full-text search is free). Running
again with `--max-tier 3` redoes just the reports that stopped at level 2 with an
agency still missing; their level-2 runs come back from the agent cache. A company only
reads as unrated (as_of set, cells empty) once the agencies' own sites were searched.

For each industry it reads the roster the way pci's `new_ratings_csv.py` does: the
round's financials CSV when it exists (so the rosters cannot drift), otherwise
`api_fetch/<industry>/sec_xbrl_config.json` minus companies marked `dropped` or
listed in `data_<round>/dropped_<period>.csv`. Each company is pinned by its CIK
(a delisted or re-tickered company still resolves); one with no CIK is looked up
by name.

Output, under `--out/<period>/`:
  <industry>_<period>.csv           pci's ratings columns: agency labels, as_of (the pull
                                    date), source. The three S&P/LSEG risk columns stay
                                    blank; they come from Refinitiv.
  <industry>_<period>_evidence.csv  one row per company and agency: rating date, class,
                                    rated entity, URL, quote, evidence grade, short-term
                                    rating, and why a cell is empty.
  <industry>_<period>_ratings_all.csv
                                    one row per company, agency and rating class (issuer,
                                    senior unsecured, senior secured, subordinated, short-term):
                                    every current strong rating side by side, with score,
                                    outlook, date, basis (parent / own_note / debt_issuer) and
                                    for weighting into a continuous score. A blank or pre-2020
                                    date marks a rating that only fills a gap.
                                    `in_pci_cell` marks the one the pci file shows.
  reports/<industry>/<ticker>.json  each company's full report; a rerun skips companies
                                    already done (--refresh redoes them).

These are drafts. In pci-2026 the ratings files belong to whoever keys ratings in;
nothing here writes into the pci repository.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from datetime import date
from pathlib import Path

from app.company import ratings
from app.company.firecrawl_agent import FirecrawlAgent
from app.company.ladder import Settings
from app.company.models import RatingItem
from app.company.report import build_report
from app.company.sec import SecClient

PCI_FIELDS = ["ticker", "company_name", "sp_rating", "moodys_rating", "fitch_rating",
              "sp_combined_credit_risk", "sp_structural_credit_risk", "sp_smart_ratios_credit_risk",
              "as_of", "source"]
AGENCY_COLUMNS = {"S&P": "sp_rating", "Moody's": "moodys_rating", "Fitch": "fitch_rating"}
EVIDENCE_FIELDS = ["ticker", "company_name", "agency", "rating", "rating_class", "rated_entity", "outlook",
                   "rating_date", "tier", "url", "evidence", "short_term_rating", "status", "flags",
                   "other_records", "dropped_records"]
ALL_FIELDS = ["ticker", "company_name", "agency", "rating_class", "rating", "score", "outlook", "action",
              "rating_date", "basis", "rated_entity", "in_pci_cell", "tier", "url", "evidence"]
FRESH_AFTER = "2020-01-01"


# ---------------------------------------------------------------------- pci layout

def pci_period(text: str) -> str:
    token = text.strip().lower()
    if not re.fullmatch(r"\d{4}q[1-4]|fy\d{4}", token):
        raise SystemExit(f"--period must look like 2026q3 or fy2025, got {text!r}")
    return token


def report_period(token: str) -> str:
    """pci's 2026q3 is the filing nearest the calendar quarter end; FY is the company's fiscal year."""
    return f"CY{token[:4]}Q{token[-1]}" if "q" in token else token.upper()


def round_dir(root: Path, token: str) -> Path:
    if "q" in token:
        return root / f"data_q{token[-1]}_{token[:4]}"
    return root / f"data_{token}"


def industries(root: Path) -> list[str]:
    return sorted(p.stem for p in (root / "pipeline" / "industries_schema").glob("*.json"))


def roster(root: Path, industry: str, token: str) -> tuple[list[dict], str]:
    """[{ticker, company_name, cik}], and where the list came from."""
    config = root / "api_fetch" / industry / "sec_xbrl_config.json"
    companies = json.loads(config.read_text()).get("companies", []) if config.exists() else []
    by_ticker = {c["ticker"].upper(): c for c in companies if c.get("ticker")}

    financials = round_dir(root, token) / "financials" / f"{industry}_{token}.csv"
    if financials.exists():
        rows = list(csv.DictReader(financials.open()))
        out = [{"ticker": r["ticker"].strip(), "company_name": r["company_name"].strip(),
                "cik": (by_ticker.get(r["ticker"].strip().upper(), {}).get("cik") or "").strip()} for r in rows]
        return out, f"financials ({financials.relative_to(root)})"

    dropped = set()
    drop_file = round_dir(root, token) / f"dropped_{token}.csv"
    if drop_file.exists():
        for r in csv.DictReader(drop_file.open()):
            if r.get("industry", "").strip().lower() == industry.lower():
                dropped.add(r["ticker"].strip().upper())
    out = [{"ticker": c["ticker"].strip(), "company_name": c.get("company_name", "").strip(),
            "cik": (c.get("cik") or "").strip()}
           for c in companies if c.get("ticker") and not c.get("dropped") and c["ticker"].upper() not in dropped]
    return out, f"config ({config.relative_to(root)}) minus {len(dropped)} dropped"


# ---------------------------------------------------------------------- rows from a report

def searched_official(report: dict) -> bool:
    """Did the ratings ladder get past SEC filings, to the agencies' own sites (level 3)?"""
    return any(a["section"] == "ratings" and a["tier"] >= 3 and a["status"] != "skipped" for a in report["ladder"])


def needs_rerun(report: dict, max_tier: int, fresh_after: str | None = FRESH_AFTER,
                drop_before: str | None = None) -> bool:
    """A saved report is redone when its run did not finish, or when an agency is missing or
    only provisional (an old, undated or converted rating) and the run was made under other
    settings: a shallower --max-tier, another --fresh-after or --drop-before. Agent runs already
    made come back from the agent cache, so a redo only pays for what is new."""
    if run_state(report) is not None:
        return True
    meta = report.get("batch") or {}
    settled = {s["agency"] for s in report["ratings_summary"]
               if (s.get("rating") and not s.get("provisional")) or s.get("withdrawn")}
    if set(AGENCY_COLUMNS) <= settled:
        return False
    return (meta.get("max_tier", 4) < max_tier or meta.get("fresh_after") != fresh_after
            or meta.get("drop_before") != drop_before)


REVIEW_DIR = Path(__file__).resolve().parents[2] / "data" / "ratings_review"
REVIEW_FIELDS = ["ticker", "agency", "rating_class", "rating", "url", "action", "value", "reason", "checked"]


def load_review(token: str) -> dict[str, list[dict]]:
    """data/ratings_review/<period>.csv by ticker: corrections found by opening the source pages."""
    path = REVIEW_DIR / f"{token}.csv"
    out: dict[str, list[dict]] = {}
    if path.exists():
        with path.open(newline="") as fh:
            for r in csv.DictReader(fh):
                if r["action"] not in ratings.REVIEW_ACTIONS:
                    raise ValueError(f"{path.name}: unknown action {r['action']!r}")
                out.setdefault(r["ticker"].strip().upper(), []).append(r)
    return out


ADDED_FIELDS = ["ticker", "agency", "rating_class", "rating", "outlook", "action", "rating_date", "basis",
                "rated_entity", "tier", "url", "evidence", "note", "checked"]


def load_added(token: str) -> dict[str, list[dict]]:
    """data/ratings_review/<period>_added.csv by ticker: ratings a review found that the run did not."""
    path = REVIEW_DIR / f"{token}_added.csv"
    out: dict[str, list[dict]] = {}
    if path.exists():
        with path.open(newline="") as fh:
            for r in csv.DictReader(fh):
                for field, allowed in (("agency", ratings.AGENCIES), ("rating_class", ratings.RATING_CLASSES),
                                       ("action", ratings.ACTIONS), ("basis", ratings.ADDED_BASIS)):
                    if r[field] not in allowed:
                        raise ValueError(f"{path.name}: {r['ticker']}: unknown {field} {r[field]!r}")
                if r["rating_date"]:
                    date.fromisoformat(r["rating_date"])  # a typo must not read as undated
                out.setdefault(r["ticker"].strip().upper(), []).append(r)
    return out


def reassess_saved(report: dict, fresh_after: str | None, drop_before: str | None,
                   review: list[dict] | None = None, added: list[dict] | None = None) -> None:
    """Re-read a saved report's records under today's rules (range wording, provisional
    flags, drop floor, reviewed corrections and additions); what the floor removes is
    listed in report["batch"]["dropped"]."""
    kept, dropped, summary = ratings.reassess(report["ratings"], fresh_after, drop_before,
                                              (report.get("company") or {}).get("name"), review, added)
    report["ratings"] = [r.model_dump() for r in kept]
    report["ratings_summary"] = [s.model_dump() for s in summary]
    report.setdefault("batch", {})["dropped"] = [f"{r.agency} {r.rating} ({r.date or 'undated'}, {r.url or 'no URL'})"
                                                 for r in dropped]


def run_state(report: dict) -> str | None:
    """Why an agency is missing from a report, when the reason is the run rather than the company.

    Checked whenever an agency is missing, not only when nothing was found: a run that found
    S&P and then failed (or ran out of credits) before the agencies' sites were searched for
    the others has not shown that Moody's and Fitch do not rate the company."""
    found = {s["agency"] for s in report["ratings_summary"] if s.get("rating") or s.get("withdrawn")}
    if set(AGENCY_COLUMNS) <= found:
        return None
    attempts = [a for a in report["ladder"] if a["section"] == "ratings"]
    messages = " ".join(a.get("message") or "" for a in attempts)
    if "credit budget exhausted" in messages or "agent disabled" in messages or "FIRECRAWL_API_KEY" in messages:
        return "not run (no agent budget)"
    if "credit_limit_reached" in messages:
        return "inconclusive (agent hit its credit limit)"
    if any(a["status"] == "failed" for a in attempts):
        return "inconclusive (agent run failed)"
    return None


def rows_for(company: dict, report: dict | None, pulled: str,
             drop_before: str | None = None) -> tuple[dict, list[dict]]:
    pci = {f: "" for f in PCI_FIELDS}
    pci.update(ticker=company["ticker"], company_name=company["company_name"])
    evidence: list[dict] = []
    if report is None:
        for agency in AGENCY_COLUMNS:
            evidence.append({"ticker": company["ticker"], "company_name": company["company_name"],
                             "agency": agency, "status": "not run"})
        return pci, evidence

    pulled = (report.get("batch") or {}).get("pulled") or pulled  # the run's own date, also on a rebuild
    summary = {s["agency"]: s for s in report["ratings_summary"]}
    state = run_state(report)
    official = searched_official(report)
    dropped = (report.get("batch") or {}).get("dropped") or []
    sources = []
    for agency, column in AGENCY_COLUMNS.items():
        s = summary.get(agency) or {}
        others = [f"{r['rating']} ({r['rating_class']}, {r['entity_role']}"
                  f"{', weak: ' + '; '.join(r['weak_reasons']) if r['evidence_strength'] == 'weak' else ''})"
                  for r in report["ratings"] if r["agency"] == agency and r.get("url") != s.get("url")]
        flags = "; ".join(list(s.get("provisional") or []) + list(s.get("notes") or []))
        if s.get("rating"):
            pci[column] = s["rating"]
            sources.append(f"{agency} {s['rating']} {s.get('date') or 'undated'} {s.get('url') or ''}".strip()
                           + (f" [{flags}]" if flags else ""))
            status = "found"
        elif s.get("withdrawn"):
            # Not a gap: the agency's own release says it no longer rates the company.
            status = f"rating withdrawn ({s['withdrawn']})"
            sources.append(f"{agency} rating withdrawn {s['withdrawn']} {s.get('withdrawn_url') or ''}".strip())
        else:
            status = state or ("not found" if official else "not searched yet (SEC filings only; agency sites not run)")
            if status == "not found" and any(d.startswith(agency + " ") for d in dropped):
                status = f"only undated or pre-{(drop_before or '')[:4]} ratings found (dropped)"
        quote = next((r.get("evidence") for r in report["ratings"]
                      if r["agency"] == agency and r.get("url") == s.get("url") and r["rating"] == s.get("rating")), "")
        evidence.append({
            "ticker": company["ticker"], "company_name": company["company_name"], "agency": agency,
            "rating": s.get("rating") or "", "rating_class": s.get("rating_class") or "",
            "rated_entity": s.get("rated_entity") or "", "outlook": s.get("outlook") or "",
            "rating_date": s.get("date") or "", "tier": s.get("tier") or "", "url": s.get("url") or "",
            "evidence": quote or "", "short_term_rating": s.get("short_term_rating") or "",
            "status": status, "flags": flags, "other_records": "; ".join(others),
            "dropped_records": "; ".join(d for d in dropped if d.startswith(agency + " "))})
    if sources:
        pci["as_of"] = pulled
        pci["source"] = ("Scrape_agent draft, pulled " + pulled + " from agency releases / SEC filings; "
                         "for review before keying in. " + " | ".join(sources))
    elif state is None and official:
        # Searched and found nothing: still a dated pull, so the empty cells are a result, not a gap.
        # Only after the agencies' own sites were searched: SEC filings alone cannot show a company unrated.
        pci["as_of"] = pulled
        pci["source"] = (f"Scrape_agent draft, pulled {pulled}: no rating of the parent found from "
                         f"{', '.join(AGENCY_COLUMNS)} in SEC filings or on the agencies' sites"
                         + (f" dated {drop_before} or later" if drop_before else "") + "; for review")
    return pci, evidence


def class_rows(company: dict, report: dict | None) -> list[dict]:
    """The company's current strong ratings, one row per agency and rating class."""
    if report is None:
        return []
    items = [RatingItem.model_validate(r) for r in report["ratings"]]
    summary = {s["agency"]: s for s in report["ratings_summary"]}
    rows = []
    for basis, r in ratings.by_class(items, (report.get("company") or {}).get("name")):
        s = summary.get(r.agency) or {}
        if r.rating_class == "short_term":
            shown = s.get("short_term_rating") == r.rating and s.get("short_term_url") == r.url
        else:
            shown = (s.get("rating"), s.get("rating_class"), s.get("url"), s.get("date")) == \
                (r.rating, r.rating_class, r.url, r.date)
        rows.append({
            "ticker": company["ticker"], "company_name": company["company_name"], "agency": r.agency,
            "rating_class": r.rating_class, "rating": r.rating, "score": "" if r.score is None else r.score,
            "outlook": r.outlook or "", "action": r.action or "", "rating_date": r.date or "", "basis": basis,
            "rated_entity": r.rated_entity or "",
            "in_pci_cell": "yes" if shown and r.agency in AGENCY_COLUMNS else "",
            "tier": r.provenance.tier, "url": r.url or "", "evidence": r.evidence or ""})
    return rows


# ---------------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.company.batch", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pci-root", required=True, help="path to the pci-2026 checkout")
    ap.add_argument("--period", required=True, help="pci period: 2026q3, fy2025")
    ap.add_argument("--industries", help="comma list of industry slugs (default: every schema)")
    ap.add_argument("--tickers", help="comma list to restrict the run")
    ap.add_argument("--out", default="output/pci_ratings_draft")
    ap.add_argument("--max-tier", type=int, default=4, choices=[2, 3, 4])
    ap.add_argument("--per-call-credits", type=int, default=250)
    ap.add_argument("--per-company-credits", type=int, default=400)
    ap.add_argument("--max-credits-total", type=int, default=1000,
                    help="stop starting new companies once the account balance has dropped this much")
    ap.add_argument("--refresh", action="store_true", help="redo companies that already have a report")
    ap.add_argument("--fresh-after", default=FRESH_AFTER,
                    help="a rating undated or dated before this (YYYY-MM-DD) is kept and flagged, but the search "
                         "goes on for a newer one ('' treats every date alike)")
    ap.add_argument("--drop-before", default="",
                    help="drop ratings undated or dated before this (YYYY-MM-DD), e.g. when building the "
                         "benchmark with --offline; default keeps everything")
    ap.add_argument("--offline", action="store_true",
                    help="rebuild the CSVs from saved reports under the current rules; no agent runs, no credits")
    args = ap.parse_args(argv)
    fresh_after, drop_before = args.fresh_after or None, args.drop_before or None

    root = Path(args.pci_root).expanduser().resolve()
    token = pci_period(args.period)
    review, added = load_review(token), load_added(token)
    for what, rows in (("corrections", review), ("additions", added)):
        if rows:
            print(f"reviewed {what}: {sum(map(len, rows.values()))} for {len(rows)} companies", flush=True)
    wanted = [s.strip() for s in args.industries.split(",")] if args.industries else industries(root)
    only = {t.strip().upper() for t in args.tickers.split(",")} if args.tickers else None
    out = Path(args.out) / token
    pulled = date.today().isoformat()
    sec, agent = SecClient(), FirecrawlAgent()
    start = None if args.offline else agent.remaining_credits()
    stopped = False
    print(f"period {token} -> {report_period(token)}; balance {start if start is not None else 'unknown'}; "
          f"cap {args.max_credits_total}", flush=True)

    for industry in wanted:
        companies, origin = roster(root, industry, token)
        if only:
            companies = [c for c in companies if c["ticker"].upper() in only]
        if not companies:
            continue
        print(f"\n== {industry}: {len(companies)} companies from {origin}", flush=True)
        report_dir = out / "reports" / industry
        report_dir.mkdir(parents=True, exist_ok=True)
        pci_rows, evidence_rows, all_rows = [], [], []
        for company in companies:
            path = report_dir / f"{company['ticker']}.json"
            saved = json.loads(path.read_text()) if path.exists() and not args.refresh else None
            checked = review.get(company["ticker"].upper()), added.get(company["ticker"].upper())
            if saved is not None:
                reassess_saved(saved, fresh_after, drop_before, *checked)
            report = saved
            if saved is None or (not args.offline and needs_rerun(saved, args.max_tier, fresh_after, drop_before)):
                report = None
            if report is None and not stopped and not args.offline:
                now = agent.remaining_credits()
                spent = (start - now) if start is not None and now is not None else 0
                if spent >= args.max_credits_total:
                    stopped = True
                    print(f"   cap reached ({spent:.0f} spent): remaining companies are left for a rerun", flush=True)
                else:
                    query = str(int(company["cik"])) if company["cik"] else company["company_name"]
                    settings = Settings(indicators=["revenue"], sections=("ratings",), max_tier=args.max_tier,
                                        per_call_credits=args.per_call_credits,
                                        max_credits=int(min(args.per_company_credits, args.max_credits_total - spent)),
                                        use_seeking_alpha=False, rating_fresh_after=fresh_after,
                                        rating_drop_before=drop_before)
                    t0 = time.time()
                    try:
                        # No CIK in pci's config means not an SEC registrant: never look the name up there.
                        report = build_report(query, report_period(token), settings=settings, sec=sec,
                                              agent=agent, use_sec=bool(company["cik"])).model_dump()
                        report["batch"] = {"max_tier": args.max_tier, "pulled": pulled,
                                           "fresh_after": fresh_after, "drop_before": drop_before}
                        path.write_text(json.dumps(report, indent=1, ensure_ascii=False))
                        reassess_saved(report, fresh_after, drop_before, *checked)
                    except Exception as exc:  # one company's failure must not stop the batch
                        print(f"   {company['ticker']:6s} ERROR {exc}", flush=True)
                    if report is not None:
                        got = {s["agency"]: s["rating"] for s in report["ratings_summary"] if s.get("rating")}
                        nothing = "nothing found" if searched_official(report) else "nothing in SEC filings"
                        print(f"   {company['ticker']:6s} {got or run_state(report) or nothing} "
                              f"({time.time() - t0:.0f}s)", flush=True)
            if report is None:
                report = saved  # not redone (cap, offline or error): keep what the earlier run found
            pci, ev = rows_for(company, report, pulled, drop_before)
            pci_rows.append(pci)
            evidence_rows.extend(ev)
            all_rows.extend(class_rows(company, report))

        with (out / f"{industry}_{token}.csv").open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=PCI_FIELDS, lineterminator="\n")
            w.writeheader()
            w.writerows(pci_rows)
        with (out / f"{industry}_{token}_evidence.csv").open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=EVIDENCE_FIELDS, lineterminator="\n")
            w.writeheader()
            w.writerows(evidence_rows)
        with (out / f"{industry}_{token}_ratings_all.csv").open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=ALL_FIELDS, lineterminator="\n")
            w.writeheader()
            w.writerows(all_rows)
        filled = sum(1 for r in pci_rows for c in AGENCY_COLUMNS.values() if r[c])
        print(f"   wrote {industry}_{token}.csv: {filled} of {3 * len(pci_rows)} agency cells filled", flush=True)

    end = None if args.offline else agent.remaining_credits()
    if start is not None and end is not None:
        print(f"\nbalance {start:.0f} -> {end:.0f} ({start - end:.0f} spent)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
