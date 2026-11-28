"""Parse a period string and pin it to real dates.

Two bases:

* fiscal (default): "2025Q3", "FY2025Q3", "FY2025", "2025" mean the period the
  company itself labels that way in its SEC filings (dei:DocumentFiscalYearFocus /
  DocumentFiscalPeriodFocus). Apple's FY2026 Q3 is the quarter ended 2026-06-27.
* calendar: "CY2025Q3", "CY2025". A calendar quarter maps to the fiscal quarter
  whose end date lies within 46 days of the calendar quarter end; a calendar year
  maps to the fiscal year that ends inside it.

The resolved period always carries its actual start and end dates, so the basis
never has to be guessed downstream.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

QUARTER_DAYS = (80, 100)   # 13-week and 14-week quarters both fall in here
YEAR_DAYS = (350, 380)     # 52- and 53-week years

_PATTERNS = [
    re.compile(r"^(?P<basis>CY|FY)?\s*(?P<year>\d{4})\s*[-_ ]?\s*Q(?P<q>[1-4])$", re.I),
    re.compile(r"^Q(?P<q>[1-4])\s*[-_ ]?\s*(?P<basis>CY|FY)?\s*(?P<year>\d{4})$", re.I),
    re.compile(r"^(?P<basis>CY|FY)?\s*(?P<year>\d{4})$", re.I),
]


@dataclass(frozen=True)
class PeriodRequest:
    year: int
    quarter: int | None  # None = full year
    basis: str           # "fiscal" | "calendar"

    @property
    def is_annual(self) -> bool:
        return self.quarter is None

    @property
    def label(self) -> str:
        prefix = "FY" if self.basis == "fiscal" else "CY"
        return f"{prefix}{self.year}" + (f"Q{self.quarter}" if self.quarter else "")

    def calendar_bounds(self) -> tuple[date, date]:
        if self.quarter is None:
            return date(self.year, 1, 1), date(self.year, 12, 31)
        first_month = 3 * (self.quarter - 1) + 1
        last_month = first_month + 2
        return date(self.year, first_month, 1), date(self.year, last_month, calendar.monthrange(self.year, last_month)[1])


def parse_period(text: str, basis: str | None = None) -> PeriodRequest:
    cleaned = text.strip()
    for pattern in _PATTERNS:
        m = pattern.match(cleaned)
        if m:
            prefix = (m.group("basis") or "").upper()
            resolved_basis = basis or ("calendar" if prefix == "CY" else "fiscal")
            if resolved_basis not in ("fiscal", "calendar"):
                raise ValueError(f"basis must be 'fiscal' or 'calendar', got {basis!r}")
            q = m.groupdict().get("q")
            return PeriodRequest(year=int(m.group("year")), quarter=int(q) if q else None, basis=resolved_basis)
    raise ValueError(f"Cannot parse period {text!r}. Use e.g. 2025Q3, FY2025, CY2025Q3, FY2024.")


def add_months(d: date, months: int) -> date:
    month_index = d.month - 1 + months
    year = d.year + month_index // 12
    month = month_index % 12 + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def days_between(start: date, end: date) -> int:
    return (end - start).days + 1


@dataclass
class ResolvedPeriod:
    request: PeriodRequest
    start: date
    end: date
    fiscal_year: int | None = None
    fiscal_period: str | None = None      # Q1..Q4 or FY
    filing: object | None = None          # sec.Filing that reports this period, if any
    prior_ytd_filing: object | None = None  # filing whose YTD is subtracted to get a single quarter
    exact: bool = True                    # False when the dates are estimated, not read from a filing
    notes: list[str] = field(default_factory=list)

    @property
    def is_annual(self) -> bool:
        return self.fiscal_period == "FY" if self.fiscal_period else self.request.is_annual

    def describe(self) -> str:
        fiscal = f"fiscal {self.fiscal_year} {self.fiscal_period}" if self.fiscal_year else self.request.label
        approx = "" if self.exact else " (estimated dates)"
        return f"{fiscal}: {self.start.isoformat()} to {self.end.isoformat()}{approx}"

    def to_dict(self) -> dict:
        filing = self.filing
        return {
            "requested": self.request.label,
            "basis": self.request.basis,
            "fiscal_year": self.fiscal_year,
            "fiscal_period": self.fiscal_period,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "exact": self.exact,
            "report_filing": filing.to_dict() if filing is not None else None,
            "notes": self.notes,
        }


def fiscal_quarter_end_estimate(fiscal_year_end_mmdd: str, fiscal_year: int, quarter: int | None) -> date:
    """End date implied by a fiscal year end like '0925' (SEC submissions field).

    Convention: a fiscal year is named after the calendar year in which it ends,
    which is how dei:DocumentFiscalYearFocus is used by nearly all filers.
    """
    month, day = int(fiscal_year_end_mmdd[:2]), int(fiscal_year_end_mmdd[2:])
    day = min(day, calendar.monthrange(fiscal_year, month)[1])
    fy_end = date(fiscal_year, month, day)
    if quarter is None or quarter == 4:
        return fy_end
    return add_months(fy_end, -3 * (4 - quarter))


def window_contains(center: date, candidate: date, tolerance_days: int) -> bool:
    return abs((candidate - center).days) <= tolerance_days


def previous_quarter_end(end: date) -> date:
    return add_months(end + timedelta(days=1), -3) - timedelta(days=1)
