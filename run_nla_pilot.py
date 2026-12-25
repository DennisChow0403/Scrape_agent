"""Net Lease Advisor pilot: credit ratings, news and store counts for the five pilot tenants.

Run from this folder on your Mac:
    .venv/bin/python run_nla_pilot.py            # all five tenants
    .venv/bin/python run_nla_pilot.py Wawa       # one tenant (name as in TENANTS below)

Writes one JSON report per tenant and a summary table to output/nla_pilot/.
Agent results are cached in .cache, so a rerun only pays for what is new.
"""

from __future__ import annotations

import csv
import json
import re
import sys
from datetime import date
from pathlib import Path

from bs4 import BeautifulSoup

from app.company.firecrawl_agent import FirecrawlAgent
from app.company.ladder import Settings
from app.company.report import build_report
from app.company.sec import SecClient

NEWS_PERIOD = "CY2026Q4"      # the current quarter: latest news and ratings
FINANCIALS_PERIOD = "CY2026Q3"  # the latest quarter that public tenants have filed

# query: what the pipeline searches for; sec: True only for US SEC registrants
TENANTS = [
    {"tenant": "O'Reilly Auto Parts", "query": "ORLY", "sec": True},
    {"tenant": "Target", "query": "TGT", "sec": True},
    # US unit of Tokyo-listed Seven & i Holdings; not an SEC registrant
    {"tenant": "7-Eleven", "query": "7-Eleven, Inc.", "sec": False},
    {"tenant": "Wawa", "query": "Wawa, Inc.", "sec": False},
    # Caliber's debt is issued under the name Wand NewCo 3, Inc.
    {"tenant": "Caliber Collision", "query": "Caliber Collision (Wand NewCo 3, Inc.)", "sec": False},
]

OUT = Path("output/nla_pilot")

# Checked by hand against the source pages; these cells replace what the agent returned
CORRECTIONS = {
    # The 10-Q gives Target's ratings (A / A2 as of 2026-10-31) but no outlooks. Issuer pages, read by hand
    # on 2026-12-26: S&P A, stable, both dated 2014-03-28 (last review 2026-03-18); Moody's A2, stable, both
    # dated 2023-03-29.
    "Target": {"S&P outlook": "stable", "Moody's outlook": "stable"},
    # Seven & i's page gives 7-Eleven's ratings (A- / Baa2 as of 2026-09-30) but no outlooks. Issuer pages,
    # read by hand on 2026-12-26: S&P A-, stable, both dated 2025-07-29 (last review 2026-09-24); Moody's
    # Baa2, negative, both dated 2025-05-12.
    "7-Eleven": {"S&P outlook": "stable", "Moody's outlook": "negative"},
    # The agent cited Moody's release of 2022-10-20 for "B2, stable", but that page says B3, negative.
    # Moody's issuer page (it refuses automated access; read by hand on 2026-12-25) lists the corporate
    # family rating as upgraded to B2, outlook stable, both on 2026-06-23.
    # S&P needs no correction: its issuer page, read by hand on 2026-12-26, still says B, stable, both dated
    # 2023-09-27 (last review 2026-10-13); the 2024-01-08 in the table is the release that affirmed them.
    "Caliber Collision": {
        "Moody's rating": "B2", "Moody's outlook": "stable", "Moody's date": "2026-06-23",
        "Moody's url": "https://www.moodys.com/credit-ratings/Wand-NewCo-3-Inc-credit-rating-830743342"},
}

# Store counts as the 10-Q words them; the captured numbers are added up. SEC's structured data
# has none for these two (O'Reilly's NumberOfStores stops at 2018, Target never tagged it).
STORES_RE = {
    "O'Reilly Auto Parts": r"we operated ([\d,]+) stores in \d+ U\.S\. states and Puerto Rico, "
                           r"([\d,]+) stores in Mexico,? and ([\d,]+) stores in Canada",
    "Target": r"Ending store count ([\d,]+)",
}


def stores_from_filing(tenant: str, sec: SecClient, filing: dict | None) -> dict:
    """Store count stated in the period's 10-Q/10-K, with the sentence it came from; {} if not found."""
    if tenant not in STORES_RE or not filing:
        return {}
    html = sec._get(filing["url"], as_json=False)
    text = " ".join(BeautifulSoup(html or "", "html.parser").get_text(" ").split())
    m = re.search(STORES_RE[tenant], text)
    if not m:
        return {}
    return {"stores": sum(int(g.replace(",", "")) for g in m.groups()), "stores date": filing["report_date"],
            "stores evidence": m.group(0), "stores url": filing["url"]}


def run(t: dict) -> dict:
    sec, agent = SecClient(), FirecrawlAgent()
    current = build_report(
        t["query"], NEWS_PERIOD, sec=sec, agent=agent, use_sec=t["sec"],
        settings=Settings(indicators=["revenue"], sections=("news", "ratings"), news_target=8,
                          news_extend_days=0, max_credits=1200))
    row = {"tenant": t["tenant"], "query": t["query"], "sec_registrant": t["sec"], "checked": date.today().isoformat()}
    for s in current.ratings_summary:
        row[f"{s.agency} rating"] = s.rating or ""
        row[f"{s.agency} outlook"] = s.outlook or ""
        row[f"{s.agency} date"] = s.date or ""
        row[f"{s.agency} entity"] = s.rated_entity or ""
        row[f"{s.agency} url"] = s.url or ""
    row.update(CORRECTIONS.get(t["tenant"], {}))
    row["news items"] = len(current.news)
    reports = {"current": current.model_dump()}

    if t["sec"]:
        fin = build_report(
            t["query"], FINANCIALS_PERIOD, sec=sec, agent=agent, use_sec=True,
            settings=Settings(indicators=["revenue", "net_income", "us-gaap:NumberOfStores"],
                              sections=("financials",), max_tier=1, use_agent=False))
        reports["financials"] = fin.model_dump()
        for i in fin.financials:
            if i.key.endswith("NumberOfStores"):
                row["stores"] = i.value
            elif i.key == "revenue":
                row["revenue (USD)"] = i.value
        if row.get("stores") is None:
            row.update(stores_from_filing(t["tenant"], sec, fin.period.get("report_filing")))

    name = t["tenant"].replace(" ", "_").replace("'", "")
    (OUT / f"{name}.json").write_text(json.dumps(reports, indent=2, ensure_ascii=False, default=str))
    return row


def main(argv: list[str]) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    wanted = [t for t in TENANTS if not argv or t["tenant"] in argv]
    rows = []
    for t in wanted:
        print(f"\n=== {t['tenant']} ===", flush=True)
        try:
            rows.append(run(t))
        except Exception as exc:  # keep going with the other tenants
            print(f"  failed: {exc}", flush=True)
            rows.append({"tenant": t["tenant"], "error": str(exc)})
        print(json.dumps(rows[-1], indent=2, default=str), flush=True)
    # A run for one tenant replaces only that tenant's row
    path = OUT / "summary.csv"
    if path.exists():
        with open(path, newline="") as f:
            done = {r["tenant"] for r in rows}
            rows += [{k: v for k, v in r.items() if v} for r in csv.DictReader(f) if r["tenant"] not in done]
    order = [t["tenant"] for t in TENANTS]
    rows.sort(key=lambda r: order.index(r["tenant"]) if r["tenant"] in order else len(order))
    keys = list(dict.fromkeys(k for r in rows for k in r))
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    print(f"\nSummary written to {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
