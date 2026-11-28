"""Read values for one reporting period out of SEC company facts, and pin the period itself.

Two rules carry most of the weight:

1. A period is pinned to ONE filing (its accession number). A 10-K also carries
   last year's comparatives tagged with this year's `fy`, so filtering on `fy`
   alone picks up the wrong year. Values are read from that filing first, which
   also means they are as originally reported, not as later restated.
2. Cash-flow statements in a 10-Q are year-to-date only. A single quarter is
   derived as YTD(this quarter) - YTD(previous quarter) with the same start date,
   and Q4 as FY - nine-month YTD. Per-share figures are never derived this way.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from app.company.indicators import CAVEATS, IndicatorSpec
from app.company.periods import (QUARTER_DAYS, YEAR_DAYS, PeriodRequest, ResolvedPeriod, add_months,
                                 days_between, fiscal_quarter_end_estimate, previous_quarter_end)
from app.company.sec import ANNUAL_FORMS, PERIODIC_FORMS, Filing

_START_PROBES = ("us-gaap:Revenues", "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
                 "us-gaap:NetIncomeLoss", "us-gaap:ProfitLoss", "us-gaap:OperatingIncomeLoss",
                 "us-gaap:EarningsPerShareBasic", "ifrs-full:Revenue", "ifrs-full:ProfitLoss")


@dataclass
class ValueHit:
    value: float
    unit: str
    concept: str
    start: date | None
    end: date
    accession: str | None
    method: str          # "xbrl" | "xbrl_derived" | "xbrl_sum"
    detail: str = ""
    caveat: str = ""     # the concept is a fallback that does not mean exactly what the indicator says


def _d(s: str | None) -> date | None:
    return date.fromisoformat(s) if s else None


def _duration(f: dict) -> int | None:
    if "start" not in f:
        return None
    return days_between(_d(f["start"]), _d(f["end"]))


def _in(days: int | None, bounds: tuple[int, int]) -> bool:
    return days is not None and bounds[0] <= days <= bounds[1]


class FactBook:
    def __init__(self, companyfacts: dict):
        self.facts = companyfacts.get("facts", {})
        self.accn_period = self._build_accn_map()

    def _build_accn_map(self) -> dict[str, tuple[int, str]]:
        """accession -> (fiscal year, fiscal period) as the filer labelled that filing."""
        out: dict[str, tuple[int, str]] = {}
        for taxonomy in ("dei", "us-gaap", "ifrs-full"):
            for concept in self.facts.get(taxonomy, {}).values():
                for rows in concept.get("units", {}).values():
                    for f in rows:
                        a = f.get("accn")
                        if a and a not in out and f.get("fy") and f.get("fp"):
                            out[a] = (int(f["fy"]), f["fp"])
        return out

    def units(self, concept: str) -> dict[str, list[dict]]:
        taxonomy, _, name = concept.partition(":")
        return self.facts.get(taxonomy, {}).get(name, {}).get("units", {})

    @staticmethod
    def _pick_unit(units: dict[str, list[dict]], unit_kind: str) -> tuple[str, list[dict]] | None:
        if not units:
            return None
        names = list(units)
        if unit_kind == "per_share":
            ranked = [n for n in names if n.endswith("/shares")]
            ranked.sort(key=lambda n: n != "USD/shares")
        elif unit_kind == "shares":
            ranked = [n for n in names if n == "shares"]
        elif unit_kind == "currency":
            ranked = [n for n in names if len(n) == 3 and n.isupper()]
            ranked.sort(key=lambda n: n != "USD")
        else:
            ranked = sorted(names, key=lambda n: n != "USD")
        return (ranked[0], units[ranked[0]]) if ranked else None

    def duration_start(self, accession: str, end: date, bounds: tuple[int, int]) -> date | None:
        for concept in _START_PROBES:
            for rows in self.units(concept).values():
                for f in rows:
                    if f.get("accn") == accession and _d(f["end"]) == end and _in(_duration(f), bounds):
                        return _d(f["start"])
        return None

    def instants(self, concept: str, unit: str = "USD") -> dict[date, float]:
        """Every balance a company reported for a concept, by date (the first filing's value wins)."""
        out: dict[date, float] = {}
        for f in self.units(concept).get(unit, []):
            if "start" not in f:
                out.setdefault(_d(f["end"]), float(f["val"]))
        return out

    # ------------------------------------------------------------------ values

    def value(self, spec: IndicatorSpec, period: ResolvedPeriod) -> ValueHit | None:
        for concept in spec.concepts:
            hit = self._concept_value(concept, spec, period)
            if hit:
                if concept in spec.negate:
                    hit.value = -hit.value
                hit.caveat = CAVEATS.get(concept, "")
                hit.detail = "; ".join(filter(None, [hit.detail, hit.caveat]))
                return hit
        if spec.sum_concepts:
            parts: list[ValueHit] = []
            skipped: list[str] = []
            for c in spec.sum_concepts:
                h = self._concept_value(c, spec, period)
                if h is None:
                    continue
                # Two pieces with exactly the same non-zero value are one line tagged twice
                # (Darden 2026: ShortTermBorrowings and LongTermDebtCurrent, both 693.6M).
                twin = next((p for p in parts if h.value != 0 and p.value == h.value), None)
                if twin:
                    skipped.append(f"{h.concept} skipped: same value as {twin.concept}, likely the same line tagged twice")
                    continue
                parts.append(h)
            if len(parts) >= max(spec.sum_min, 1) and len({p.unit for p in parts}) == 1:
                return ValueHit(
                    value=sum(p.value for p in parts), unit=parts[0].unit,
                    concept=" + ".join(p.concept for p in parts), start=parts[0].start, end=parts[0].end,
                    accession=parts[0].accession, method="xbrl_sum",
                    detail="; ".join(["sum of " + ", ".join(f"{p.concept}={p.value:,.0f}" for p in parts), *skipped]),
                    caveat="; ".join(skipped))
        if spec.difference:
            minuend, subtrahends = spec.difference
            a = self._concept_value(minuend, spec, period)
            b = next((h for c in subtrahends if (h := self._concept_value(c, spec, period))), None)
            if a and b and a.unit == b.unit:
                return ValueHit(
                    value=a.value - b.value, unit=a.unit, concept=f"{a.concept} - {b.concept}", start=a.start,
                    end=a.end, accession=a.accession, method="xbrl_derived",
                    detail="; ".join(filter(None, [f"{a.concept}={a.value:,.0f} minus {b.concept}={b.value:,.0f}",
                                                   CAVEATS.get(minuend)])),
                    caveat=CAVEATS.get(minuend, ""))
        return None

    def _concept_value(self, concept: str, spec: IndicatorSpec, period: ResolvedPeriod) -> ValueHit | None:
        picked = self._pick_unit(self.units(concept), spec.unit)
        if not picked:
            return None
        unit, rows = picked
        target = period.filing.accession if period.filing is not None else None
        end = period.end
        kind = spec.kind
        if kind == "auto":
            kind = "duration" if any("start" in f for f in rows) else "instant"

        def best(cands: list[dict]) -> dict | None:
            if not cands:
                return None
            own = [f for f in cands if f.get("accn") == target]
            return own[0] if own else min(cands, key=lambda f: f.get("filed", "9999"))

        def hit(f: dict, method: str = "xbrl", detail: str = "") -> ValueHit:
            note = detail or ("" if f.get("accn") == target else f"read from filing {f.get('accn')} (not the period's own report)")
            return ValueHit(float(f["val"]), unit, concept, _d(f.get("start")), _d(f["end"]), f.get("accn"), method, note)

        if kind == "instant":
            f = best([f for f in rows if "start" not in f and _d(f["end"]) == end])
            return hit(f) if f else None

        bounds = YEAR_DAYS if period.is_annual else QUARTER_DAYS
        f = best([f for f in rows if _d(f["end"]) == end and _in(_duration(f), bounds)])
        if f:
            return hit(f)
        if period.is_annual or not spec.additive:
            return None

        # Single quarter from year-to-date figures.
        if period.fiscal_period == "Q4":
            ytd = best([f for f in rows if _d(f["end"]) == end and _in(_duration(f), YEAR_DAYS)])
        else:
            ytd = best([f for f in rows if _d(f["end"]) == end and (_duration(f) or 0) > QUARTER_DAYS[1]])
        if not ytd:
            return None
        prior_end = period.start - timedelta(days=1)
        prior_accn = period.prior_ytd_filing.accession if period.prior_ytd_filing is not None else None
        priors = [f for f in rows if f.get("start") == ytd["start"] and abs((_d(f["end"]) - prior_end).days) <= 3]
        if not priors:
            return None
        prior = next((f for f in priors if f.get("accn") == prior_accn), priors[0])
        detail = (f"YTD {ytd['start']}..{ytd['end']} ({float(ytd['val']):,.0f}) minus "
                  f"YTD {prior['start']}..{prior['end']} ({float(prior['val']):,.0f})")
        return ValueHit(float(ytd["val"]) - float(prior["val"]), unit, concept, period.start, end,
                        ytd.get("accn"), "xbrl_derived", detail)


# ---------------------------------------------------------------------- period resolution

def resolve_period(req: PeriodRequest, filings: list[Filing], book: FactBook | None,
                   fiscal_year_end: str | None) -> ResolvedPeriod:
    periodic = [f for f in filings if f.form in PERIODIC_FORMS and f.report_date]
    tags = book.accn_period if book else {}

    def tag(f: Filing) -> tuple[int | None, str | None]:
        return tags.get(f.accession, (None, None))

    match: Filing | None = None
    fy: int | None = None
    fp: str | None = None
    notes: list[str] = []

    if req.basis == "fiscal":
        want_fp = "FY" if req.quarter in (None, 4) else f"Q{req.quarter}"
        for f in periodic:  # newest first; originals only (amendments are not in PERIODIC_FORMS)
            if tag(f) == (req.year, want_fp) and ((want_fp == "FY") == (f.form in ANNUAL_FORMS)):
                match, fy, fp = f, req.year, ("Q4" if req.quarter == 4 else want_fp)
                break
        if match is None and fiscal_year_end:
            estimate = fiscal_quarter_end_estimate(fiscal_year_end, req.year, req.quarter)
            for f in periodic:
                annual_ok = (f.form in ANNUAL_FORMS) == (req.quarter in (None, 4))
                if annual_ok and abs((f.report_date - estimate).days) <= 20:
                    match, fy, fp = f, req.year, (f"Q{req.quarter}" if req.quarter else "FY")
                    notes.append("matched by fiscal year end date; the filing's XBRL did not label the period")
                    break
    else:
        cal_start, cal_end = req.calendar_bounds()
        if req.is_annual:
            cands = [f for f in periodic if f.form in ANNUAL_FORMS and cal_start <= f.report_date <= cal_end]
        else:
            cands = [f for f in periodic if abs((f.report_date - cal_end).days) <= 46]
        if cands:
            match = min(cands, key=lambda f: abs((f.report_date - cal_end).days))
            fy, fp = tag(match)
            if fp == "FY" and not req.is_annual:
                fp = "Q4"
            if fy is None and fiscal_year_end:
                fy = match.report_date.year if match.report_date.strftime("%m%d") <= fiscal_year_end else match.report_date.year + 1
                fp = "FY" if req.is_annual else None

    if match is None:
        return estimated_period(req, fiscal_year_end, periodic)

    end = match.report_date
    annual = fp == "FY"
    start = None
    if book:
        start = book.duration_start(match.accession, end, YEAR_DAYS if annual else QUARTER_DAYS)
    if start is None:
        if annual:
            start = add_months(end, -12) + timedelta(days=1)
        else:
            start = previous_quarter_end(end) + timedelta(days=1)
            if fp == "Q4":
                q3 = _find_tagged(periodic, tags, fy, "Q3")
                if q3 is not None and q3.report_date:
                    start = q3.report_date + timedelta(days=1)

    prior = None
    if fp in ("Q2", "Q3", "Q4") and fy is not None:
        prior = _find_tagged(periodic, tags, fy, {"Q2": "Q1", "Q3": "Q2", "Q4": "Q3"}[fp])

    return ResolvedPeriod(request=req, start=start, end=end, fiscal_year=fy, fiscal_period=fp,
                          filing=match, prior_ytd_filing=prior, exact=True, notes=notes)


def _find_tagged(periodic: list[Filing], tags: dict, fy: int, fp: str) -> Filing | None:
    return next((f for f in periodic if tags.get(f.accession) == (fy, fp) and f.form not in ANNUAL_FORMS), None)


def estimated_period(req: PeriodRequest, fiscal_year_end: str | None, periodic: list[Filing]) -> ResolvedPeriod:
    if req.basis == "fiscal" and fiscal_year_end:
        end = fiscal_quarter_end_estimate(fiscal_year_end, req.year, req.quarter)
        start = (add_months(end, -12) if req.is_annual else previous_quarter_end(end)) + timedelta(days=1)
        reason = (f"no SEC periodic report found for {req.label}; dates estimated from fiscal year end "
                  f"{fiscal_year_end[:2]}-{fiscal_year_end[2:]}")
        if periodic and not req.is_annual and all(f.form in ANNUAL_FORMS for f in periodic[:6]):
            reason += " (company files annual reports only, e.g. a 20-F/40-F filer)"
        fy, fp = req.year, ("FY" if req.is_annual else f"Q{req.quarter}")
    else:
        start, end = req.calendar_bounds()
        reason = "fiscal calendar unknown (no SEC data); using calendar dates" if req.basis == "fiscal" else \
            "no SEC periodic report matched; using calendar dates"
        fy, fp = None, None
    notes = [reason]
    first = min((f.report_date for f in periodic if f.report_date), default=None)
    if first and first > end:
        notes.append(f"this registrant's first periodic report covers {first.isoformat()}; earlier periods may "
                     "have been filed under a predecessor's CIK (e.g. after a holding-company reorganization), "
                     "so pass that CIK instead of the ticker")
    return ResolvedPeriod(request=req, start=start, end=end, fiscal_year=fy, fiscal_period=fp,
                          exact=False, notes=notes)
