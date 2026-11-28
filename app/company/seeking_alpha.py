"""Seeking Alpha through RapidAPI (unofficial), and a cross-check against a company report.

Seeking Alpha is a data vendor, not an official source: its statements are
standardized (operating income excludes restructuring, total debt includes
leases), so they are used here to check our numbers and to fill in what the
report does not collect, never to overwrite SEC values.

What the API gives, as tried on TSLA (2026-11-28):
  /symbols/get-financials   income / balance / cash flow; the last five years and the
                            last five quarters only (older columns are "archive-lock")
  /symbols/get-metrics      market cap, EV, shares, multiples: today's values only
  /news/v2/list-by-symbol   40 items per page, exact dates, article text; noisy
  /press-releases/v2/list   wire stories, not the company's own releases; noisy
  /transcripts/v2/list      earnings call transcripts and presentations
  /symbols/get-ratings      returns an HTML page (broken); SA investment ratings anyway,
                            not credit ratings
The plan allows 10,000 requests a month; 302 or 429 means slow down.

    python -m app.company.seeking_alpha output/TSLA_FY2025.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

load_dotenv()

BASE = "https://seeking-alpha.p.rapidapi.com"
STATEMENTS = ("income-statement", "balance-sheet", "cash-flow-statement")

# report indicator -> SA row names, first present wins. sign=-1 where SA shows an outflow as negative.
ROW_MAP: dict[str, tuple[tuple[str, ...], int, str]] = {
    "revenue": (("revenues", "total_revenue"), 1, ""),
    "gross_profit": (("gross_profit",), 1, ""),
    "operating_income": (("operating_income",), 1, "SA standardizes: unusual items such as restructuring are excluded"),
    "net_income": (("net_income",), 1, ""),
    "eps_diluted": (("diluted_eps",), 1, ""),
    "interest_expense": (("interest_expense_total",), -1, ""),
    "depreciation_amortization": (("depreciation_amortization1", "depreciation_amort_total_2"), 1, ""),
    "operating_cash_flow": (("nocf",), 1, ""),
    "capex": (("capital_expenditures",), -1, ""),
    "cash": (("cash_and_equivalents",), 1, ""),
    "current_assets": (("total_current_assets",), 1, ""),
    "total_assets": (("total_assets",), 1, ""),
    "current_liabilities": (("total_current_liabilities",), 1, ""),
    "total_liabilities": (("total_liabilities",), 1, ""),
    "total_equity": (("total_common_equity",), 1, "common equity; SA's total_equity adds minority interest"),
    "long_term_debt": (("debt_long",), 1, "non-current long-term debt, excluding leases"),
}
LEASE_ROWS = ("capital_leases", "current_portion_cap_lease_oblg")
# Items the report does not collect, shown for reference.
EXTRAS = {
    "total_debt": "total_debt", "net_debt": "net_debt", "ebitda": "ebitda", "ebit": "ebit_op_in",
    "capital_leases": "capital_leases", "current_lease_obligations": "current_portion_cap_lease_oblg",
    "short_term_investments": "short_term_investments", "restructuring_charges": "restructuring_charges",
    "levered_free_cash_flow": "fcf", "diluted_shares": "weighted_average_diluted_shares_outstanding",
    "shares_outstanding": "total_common_shares_outstanding_ecs", "employees": "number_of_employees",
}


class SeekingAlpha:
    def __init__(self, api_key: str | None = None, cache_dir: str | Path | None = None, ttl_hours: float = 24):
        self.api_key = api_key or os.getenv("RAPIDAPI_KEY")
        self.host = os.getenv("RAPIDAPI_HOST", "seeking-alpha.p.rapidapi.com")
        self.cache_dir = Path(cache_dir or os.getenv("SCRAPE_CACHE_DIR", ".cache")) / "seeking_alpha"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.ttl = ttl_hours * 3600

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def get(self, path: str, params: dict[str, Any]) -> Any:
        key = hashlib.sha256(json.dumps([path, params], sort_keys=True).encode()).hexdigest()[:32]
        cached = self.cache_dir / f"{key}.json"
        if cached.exists() and time.time() - cached.stat().st_mtime < self.ttl:
            return json.loads(cached.read_text())
        headers = {"x-rapidapi-key": self.api_key, "x-rapidapi-host": self.host}
        for attempt in range(4):
            resp = requests.get(BASE + path, headers=headers, params=params, timeout=30, allow_redirects=False)
            if resp.status_code in (302, 429, 500, 502, 503):  # RapidAPI's way of saying "slow down"
                time.sleep(2 * 2 ** attempt)
                continue
            resp.raise_for_status()
            if not resp.headers.get("content-type", "").startswith("application/json"):
                raise ValueError(f"{path} returned {resp.headers.get('content-type')}, not JSON")
            cached.write_text(resp.text)
            return resp.json()
        raise RuntimeError(f"{path} kept being throttled")

    # ---------------------------------------------------------------- data

    def statement_rows(self, symbol: str, period_end: date, annual: bool) -> dict[str, tuple[str, float]]:
        """{row name: (label, value)} for the column matching period_end, across all three statements."""
        out: dict[str, tuple[str, float]] = {}
        for statement in STATEMENTS:
            payload = self.get("/symbols/get-financials", {
                "symbol": symbol, "period_type": "annual" if annual else "quarterly",
                "statement_type": statement, "target_currency": "USD"})
            for section in payload if isinstance(payload, list) else []:
                for row in section.get("rows", []):
                    cell = _column(row.get("cells", []), period_end)
                    if cell is not None and isinstance(cell.get("raw_value"), (int, float)):
                        out.setdefault(row["name"], (row.get("term", row["name"]), float(cell["raw_value"])))
        return out

    def news(self, symbol: str, start: date, end: date, max_pages: int = 15) -> list[dict]:
        """News in [start, end], newest first, paging until the window is covered or max_pages."""
        since = int(datetime(start.year, start.month, start.day, tzinfo=timezone.utc).timestamp())
        until = int(datetime(end.year, end.month, end.day, 23, 59, 59, tzinfo=timezone.utc).timestamp())
        items: list[dict] = []
        for page in range(1, max_pages + 1):
            payload = self.get("/news/v2/list-by-symbol", {"id": symbol.lower(), "size": 40, "number": page,
                                                           "since": since, "until": until})
            data = payload.get("data", [])
            for x in data:
                a = x.get("attributes", {})
                items.append({"date": (a.get("publishOn") or "")[:10], "title": a.get("title") or "",
                              "url": "https://seekingalpha.com" + (x.get("links", {}) or {}).get("self", ""),
                              "comments": int(a.get("commentCount") or 0), "summary": _first_text(a.get("content")),
                              "paywalled": bool(a.get("isPaywalled") or a.get("isLockedPro"))})
            if len(data) < 40:
                break
        return items

    def closes(self, symbol: str, since: date) -> dict[date, float]:
        """Daily closes from `since` (or a little before) to today."""
        age = (date.today() - since).days
        period = next(p for limit, p in ((330, "1Y"), (1050, "3Y"), (1780, "5Y"), (3600, "10Y"), (10 ** 6, "MAX"))
                      if age < limit)
        payload = self.get("/symbols/get-chart", {"symbol": symbol, "period": period})
        points = (payload or {}).get("attributes", payload) or {}
        out: dict[date, float] = {}
        for key, point in points.items() if isinstance(points, dict) else []:
            if isinstance(point, dict) and isinstance(point.get("close"), (int, float)):
                try:
                    out[date.fromisoformat(key[:10])] = float(point["close"])
                except ValueError:
                    continue
        return out

    def market_cap_now(self, symbol: str) -> float | None:
        payload = self.get("/symbols/get-metrics", {"symbols": symbol, "fields": "marketcap_display"})
        for item in (payload or {}).get("data", []):
            value = item.get("attributes", {}).get("value")
            if isinstance(value, (int, float)):
                return float(value)
        return None


def _first_text(html: str | None, limit: int = 280) -> str | None:
    """The opening of an article body, as plain text."""
    if not html:
        return None
    from bs4 import BeautifulSoup
    text = " ".join(BeautifulSoup(html, "html.parser").get_text(" ").split())
    if len(text) <= limit:
        return text or None
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut + "..."


def indicator_values(rows: dict[str, tuple[str, float]]) -> dict[str, tuple[float, str, str]]:
    """Our indicator key -> (value, SA row, note), from one column of SA statements."""
    out: dict[str, tuple[float, str, str]] = {}
    for key, (names, sign, note) in ROW_MAP.items():
        hit = next((n for n in names if n in rows), None)
        if hit:
            out[key] = (sign * rows[hit][1], hit, note)
    if "total_debt" in rows and "debt_long" in rows:
        current = rows["total_debt"][1] - rows["debt_long"][1] - sum(rows[n][1] for n in LEASE_ROWS if n in rows)
        out["current_debt"] = (current, "total_debt - debt_long - leases",
                               "SA total debt minus long-term debt and leases")
    return out


def _column(cells: list[dict], period_end: date) -> dict | None:
    """SA labels columns 'Dec 2025'. A 52/53-week period ending in the first days of a month
    (e.g. 2025-01-03) is labelled with the month before."""
    names = [period_end.strftime("%b %Y")]
    if period_end.day <= 7:
        names.append((period_end.replace(day=1) - timedelta(days=1)).strftime("%b %Y"))
    for name in names:
        for cell in cells:
            if cell.get("name") == name:
                return cell
    return None


# ---------------------------------------------------------------------- cross-check

def crosscheck(report: dict, sa: SeekingAlpha, tolerance: float = 0.005) -> dict:
    ticker = report["company"].get("ticker")
    if not ticker:
        raise ValueError("report has no ticker; Seeking Alpha needs one")
    period = report["period"]
    end = date.fromisoformat(period["end"])
    annual = period.get("fiscal_period") == "FY"
    rows = sa.statement_rows(ticker, end, annual)
    if not rows:
        raise ValueError(f"Seeking Alpha has no {'annual' if annual else 'quarterly'} column for {end:%b %Y} "
                         "(the API only opens the last five years and last five quarters, or it is not filed yet)")
    # SA has no separate commercial paper row but counts it in total_debt, so its debt other than
    # long-term debt and leases is total_debt minus those.
    sa_debt_ex_leases = rows["total_debt"][1] - sum(rows[n][1] for n in LEASE_ROWS if n in rows) \
        if "total_debt" in rows else None
    sa_current_debt = sa_debt_ex_leases - rows["debt_long"][1] \
        if sa_debt_ex_leases is not None and "debt_long" in rows else None

    def line(key: str, ours: float | None, theirs: float | None, sa_row: str | None, note: str) -> dict:
        if ours is None and theirs is None:
            status = "both missing"
        elif ours is None:
            status = "SA only"
        elif theirs is None:
            status = "ours only"
        else:
            base = max(abs(ours), abs(theirs), 1e-9)
            status = "match" if abs(ours - theirs) / base <= tolerance else "differs"
        return {"key": key, "ours": ours, "seeking_alpha": theirs, "sa_row": sa_row, "status": status,
                "note": note if status == "differs" else ""}

    lines = []
    for ind in report["financials"]:
        if (ind.get("provenance") or {}).get("method") == "seeking_alpha":
            lines.append({"key": ind["key"], "ours": ind.get("value"), "seeking_alpha": ind.get("value"),
                          "sa_row": None, "status": "taken from SA", "note": ""})
            continue
        if ind["key"] == "current_debt":
            lines.append(line("current_debt", ind.get("value"), sa_current_debt,
                              "total_debt - debt_long - leases", "SA: total debt minus long-term debt and leases"))
            continue
        names, sign, note = ROW_MAP.get(ind["key"], ((), 1, ""))
        hit = next(((n, rows[n]) for n in names if n in rows), None)
        lines.append(line(ind["key"], ind.get("value"), sign * hit[1][1] if hit else None,
                          hit[0] if hit else None, note))
    ours_total = next((d.get("value") for d in report.get("derived", []) if d["key"] == "total_debt"), None)
    if ours_total is not None or sa_debt_ex_leases is not None:
        ltd_ok = any(x["key"] == "long_term_debt" and x["status"] == "match" for x in lines)
        lines.append(line("total_debt (derived)", ours_total, sa_debt_ex_leases, "total_debt - leases",
                          "long-term debt matches, so the gap is in current debt" if ltd_ok else
                          "check whether long_term_debt already includes current maturities"))
    extras = {k: rows[n][1] for k, n in EXTRAS.items() if n in rows}
    return {"ticker": ticker, "period_end": end.isoformat(), "column": end.strftime("%b %Y"),
            "annual": annual, "lines": lines, "extras": extras}


def _fmt(v: float | None) -> str:
    if v is None:
        return "-"
    return f"{v / 1e6:,.1f}M" if abs(v) >= 1e6 else f"{v:,.2f}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.company.seeking_alpha",
                                 description="Compare a company report's financials with Seeking Alpha's.")
    ap.add_argument("report", help="a report JSON written by python -m app.company")
    ap.add_argument("--news", action="store_true", help="also list Seeking Alpha news for the period")
    args = ap.parse_args(argv)
    report = json.loads(Path(args.report).read_text())
    sa = SeekingAlpha()
    if not sa.available:
        print("RAPIDAPI_KEY is not set (see .env.example)")
        return 1
    try:
        result = crosscheck(report, sa)
    except ValueError as exc:
        print(f"Cannot cross-check: {exc}")
        return 1
    print(f"{report['company']['name']}  {result['column']} ({'annual' if result['annual'] else 'quarterly'})")
    counts: dict[str, int] = {}
    for line in result["lines"]:
        counts[line["status"]] = counts.get(line["status"], 0) + 1
        mark = {"match": " ", "differs": "!", "SA only": "+", "ours only": "-"}.get(line["status"], "?")
        print(f" {mark} {line['key']:26s} ours {_fmt(line['ours']):>14s}   SA {_fmt(line['seeking_alpha']):>14s}"
              f"   {line['status']}{'  (' + line['note'] + ')' if line['note'] else ''}")
    print("  " + ", ".join(f"{v} {k}" for k, v in counts.items()))
    print("\nSeeking Alpha only (not in the report):")
    for k, v in result["extras"].items():
        print(f"   {k:26s} {_fmt(v):>14s}")
    if args.news:
        p = report["period"]
        items = sa.news(result["ticker"], date.fromisoformat(p["start"]), date.fromisoformat(p["end"]))
        print(f"\nSeeking Alpha news {p['start']}..{p['end']}: {len(items)} items")
        for n in items[:15]:
            print(f"   {n['date']}  {n['title'][:100]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
