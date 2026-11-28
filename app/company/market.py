"""Market capitalisation and enterprise value at the period end.

Follows the pci-2026 convention (docs/data_contract.md, "Market-Based Fields"):

  market_cap        = shares outstanding at the period end x the close on that date
                      (the previous session's close when the period ends on a non-trading day)
  enterprise_value  = market_cap + total_debt - cash   (narrow debt: no leases)

The share count comes from the filing where it can (us-gaap:CommonStockSharesOutstanding
at the period end, else the cover-page dei:EntityCommonStockSharesOutstanding dated just
after it) and from Seeking Alpha's balance sheet otherwise. The price is Seeking Alpha's;
no filing carries one.

Two things can put the share count and the price on different footings, and both are
checked rather than assumed away:
  * the quoted line is not one share: an ADR stands for several ordinary shares (BP's six),
    or a dual-class issuer is quoted in the other class. Seeking Alpha's current market cap
    divided by (latest share count x today's close) should be 1; if it sits on a plausible
    ratio instead, the share count is rebased by it, and if on neither, nothing is reported.
  * a stock split after the period end: the price history is split-adjusted, the period-end
    share count is not. If the share count rose by a plausible split ratio between the period
    end and the latest filing, the period-end count is scaled by it.

Banks and insurers get no enterprise value: for them debt is the business, not financing.
"""

from __future__ import annotations

from datetime import timedelta

from app.company.models import MarketData
from app.company.seeking_alpha import SeekingAlpha

RATIOS = [1 / 20, 1 / 12, 1 / 10, 1 / 8, 1 / 6, 1 / 5, 1 / 4, 1 / 3, 1 / 2, 2 / 3, 3 / 2, 2, 3, 4, 5, 6, 8, 10, 12, 20]
SPLITS = [3 / 2, 2, 3, 4, 5, 7, 8, 10, 15, 20]
RATIO_TOLERANCE = 0.06


def _on_ratio(observed: float, candidates: list[float]) -> float | None:
    return next((c for c in candidates if abs(observed - c) / c <= RATIO_TOLERANCE), None)


def _is_financial(sic: str | None) -> bool:
    try:
        return 6000 <= int(sic or 0) <= 6499   # banks, credit, brokers, insurance
    except ValueError:
        return False


def compute(ctx, financials: dict, sa: SeekingAlpha | None) -> MarketData:
    p = ctx.period
    ticker = ctx.company.ticker
    notes: list[str] = []
    if sa is None or not sa.available:
        return MarketData(notes=["no Seeking Alpha key, so no price"])
    if not ticker:
        return MarketData(notes=["no ticker, so no price"])

    # ---- shares at the period end, and the latest count for the footing check
    shares = shares_date = shares_source = None
    latest = None
    if ctx.book is not None:
        bs = ctx.book.instants("us-gaap:CommonStockSharesOutstanding", unit="shares")
        cover = ctx.book.instants("dei:EntityCommonStockSharesOutstanding", unit="shares")
        if p.end in bs:
            shares, shares_date, shares_source = bs[p.end], p.end, "us-gaap:CommonStockSharesOutstanding"
        else:
            after = sorted(d for d in cover if p.end <= d <= p.end + timedelta(days=120))
            if after:
                shares, shares_date = cover[after[0]], after[0]
                shares_source = "dei:EntityCommonStockSharesOutstanding (filing cover page)"
        series = {**bs, **cover}
        if shares is not None and series:
            latest = series[max(series)]
    if shares is None:
        rows = sa.statement_rows(ticker, p.end, annual=False) or sa.statement_rows(ticker, p.end, annual=True)
        for name in ("total_common_shares_outstanding_ecs", "total_shares_outstanding_on_filing_date_2"):
            if name in rows:
                shares, shares_date, shares_source = rows[name][1], p.end, f"Seeking Alpha balance sheet ({name})"
                break
        latest = shares
    if shares is None:
        return MarketData(notes=["no share count for the period end in the filing or at Seeking Alpha"])

    # ---- price on the period end (or the previous session)
    closes = sa.closes(ticker, p.end - timedelta(days=10))
    price_date = next((p.end - timedelta(days=k) for k in range(8) if p.end - timedelta(days=k) in closes), None)
    if price_date is None:
        return MarketData(shares=shares, shares_date=str(shares_date), shares_source=shares_source,
                          notes=[f"no Seeking Alpha close on or within a week before {p.end}"])
    price = closes[price_date]

    # ---- footing: ADR / other share class
    factor = 1.0
    cap_now = sa.market_cap_now(ticker)
    today_close = closes[max(closes)] if closes else None
    if cap_now and today_close and latest:
        observed = cap_now / (latest * today_close)
        if abs(observed - 1) <= 0.1:
            pass
        elif (ratio := _on_ratio(observed, RATIOS)) is not None:
            factor = ratio
            notes.append(f"share count x{ratio:g} to match the quoted line (an ADR or another share class): "
                         f"Seeking Alpha's market cap is {observed:.2f}x latest shares x today's close")
        else:
            return MarketData(shares=shares, shares_date=str(shares_date), shares_source=shares_source,
                              price=price, price_date=str(price_date),
                              notes=[f"share count and price are on different footings ({observed:.2f}x) "
                                     "and the gap is not a plausible ratio; market cap left blank"])
    else:
        notes.append("could not check the share count against Seeking Alpha's current market cap")

    # ---- split after the period end (price history is split-adjusted)
    if latest and shares and latest / shares >= 1.4 and (split := _on_ratio(latest / shares, SPLITS)):
        factor *= split
        notes.append(f"share count x{split:g} for a split after the period end "
                     f"(latest count {latest / 1e6:,.0f}M vs {shares / 1e6:,.0f}M at {shares_date})")

    market_cap = shares * factor * price
    out = MarketData(price=price, price_date=str(price_date), shares=shares * factor, shares_date=str(shares_date),
                     shares_source=shares_source, market_cap=market_cap, notes=notes)

    # ---- enterprise value
    if _is_financial(ctx.company.sic):
        out.notes.append("bank or insurer (SIC 6000-6499): no enterprise value")
        return out
    debt, cash = financials.get("total_debt"), financials.get("cash")
    if debt is None or cash is None:
        out.notes.append("enterprise value needs total_debt and cash; " +
                         ", ".join(k for k, v in (("total_debt", debt), ("cash", cash)) if v is None) + " missing")
        return out
    out.enterprise_value = market_cap + debt - cash
    if p.is_annual:
        for key, base in (("ev_to_revenue", "revenue"), ("ev_to_ebitda", "ebitda")):
            if financials.get(base):
                setattr(out, key, out.enterprise_value / financials[base])
    else:
        out.notes.append("EV multiples only for full years (a quarter's flow would need annualizing)")
    return out
