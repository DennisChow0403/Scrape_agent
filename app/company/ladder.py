"""The fallback ladder shared by all three sections.

Every section walks the same four levels, top to bottom, and only carries what is
still missing down to the next one:

  1  sec_structured  SEC APIs read by code: XBRL facts, the filing index. Free, exact.
  2  sec_document    SEC filing documents read by the Firecrawl agent, locked to those URLs.
  3  official_web    Issuer IR site / newsroom, rating agencies, non-US regulators and exchanges.
  4  open_web        Reputable media and anything else the agent can cite.

`max_tier` cuts the ladder off (1 = free SEC data only). A shared credit budget
caps Firecrawl spending across all sections; a level that would need more than
what is left is skipped and logged rather than run.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import date, timedelta

from app.company.firecrawl_agent import AgentResult, FirecrawlAgent
from app.company.models import CompanyInfo, Provenance, TierAttempt
from app.company.periods import ResolvedPeriod
from app.company.sec import CompanyId, Filing, SecClient
from app.company.xbrl import FactBook

TIER_NAMES = {1: "sec_structured", 2: "sec_document", 3: "official_web", 4: "open_web"}
MIN_AGENT_CREDITS = 50


@dataclass
class Settings:
    indicators: list[str]
    sections: tuple[str, ...] = ("financials", "news", "ratings")
    max_tier: int = 4
    use_agent: bool = True
    max_credits: int = 1000          # whole report, worst case
    per_call_credits: int = 250      # maxCredits for one agent run
    news_target: int = 10            # press releases + media items per quarter (x4 for a year)
    news_extend_days: int = 0        # widen the news window past period end (earnings releases come later)
    agencies: tuple[str, ...] = ("S&P", "Moody's", "Fitch")
    need_short_term: bool = False    # an agency counts as covered only with a short-term rating too
    use_seeking_alpha: bool = True   # level 4 tries Seeking Alpha (free) before the agent; needs RAPIDAPI_KEY
    rating_fresh_after: str | None = None  # YYYY-MM-DD: an undated or older rating is kept but the search goes on
    rating_drop_before: str | None = None  # YYYY-MM-DD: drop undated or older ratings outright

    def to_dict(self) -> dict:
        return {k: (list(v) if isinstance(v, tuple) else v) for k, v in self.__dict__.items()}


class Budget:
    """Credits are reserved before a run and settled after, so parallel sections cannot overspend.

    The agent status endpoint does not always report creditsUsed (it returned 0 on runs that
    were billed), so a live run that reports nothing is charged its full reservation. `used`
    is therefore an upper bound on spending, which is what a cap needs; `reported` is the sum
    Firecrawl actually returned.
    """

    def __init__(self, max_credits: int, per_call: int):
        self.max_credits = max_credits
        self.per_call = per_call
        self.used = 0.0
        self.reported = 0.0
        self.reserved = 0
        self._lock = threading.Lock()

    def reserve(self) -> int | None:
        with self._lock:
            left = self.max_credits - self.used - self.reserved
            amount = int(min(self.per_call, left))
            if amount < MIN_AGENT_CREDITS:
                return None
            self.reserved += amount
            return amount

    def settle(self, reserved: int, result: AgentResult | None) -> None:
        with self._lock:
            self.reserved -= reserved
            if result is None or result.from_cache or result.job_id is None:
                return
            self.reported += result.credits_used
            self.used += result.credits_used if result.credits_used > 0 else reserved

    def charge(self, amount: float) -> None:
        with self._lock:
            self.used += amount


@dataclass
class Context:
    company: CompanyInfo
    cid: CompanyId | None
    period: ResolvedPeriod
    filings: list[Filing]
    book: FactBook | None
    sec: SecClient
    agent: FirecrawlAgent
    settings: Settings
    budget: Budget
    sa: object | None = None         # seeking_alpha.SeekingAlpha when enabled and keyed
    log: list[TierAttempt] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # ---------------------------------------------------------------- helpers

    def allows(self, tier: int) -> bool:
        return tier <= self.settings.max_tier

    def record(self, section: str, tier: int, status: str, *, found: list[str] | None = None,
               message: str | None = None, result: AgentResult | None = None) -> None:
        attempt = TierAttempt(section=section, tier=tier, tier_name=TIER_NAMES[tier], status=status,
                              found=found or [], message=message)
        if result is not None:
            attempt.credits_used = result.credits_used
            attempt.from_cache = result.from_cache
            attempt.job_id = result.job_id
        with self._lock:
            self.log.append(attempt)

    def provenance(self, tier: int, method: str, source_url: str | None = None, detail: str | None = None) -> Provenance:
        return Provenance(tier=tier, tier_name=TIER_NAMES[tier], method=method, source_url=source_url, detail=detail)

    def run_agent(self, section: str, tier: int, prompt: str, schema: dict, *,
                  urls: list[str] | None = None, strict_urls: bool = False) -> AgentResult | None:
        """Run one agent call, or log why it was skipped and return None."""
        if not self.settings.use_agent:
            self.record(section, tier, "skipped", message="agent disabled (--no-agent)")
            return None
        if not self.agent.available:
            self.record(section, tier, "skipped", message="FIRECRAWL_API_KEY not set")
            return None
        reserved = self.budget.reserve()
        if reserved is None:
            self.record(section, tier, "skipped", message=f"credit budget exhausted ({self.budget.used:.0f} used)")
            return None
        try:
            result = self.agent.run(prompt, schema, urls=urls, strict_urls=strict_urls, max_credits=reserved)
        except Exception as exc:  # network or HTTP error while polling: no result, credits unknown
            self.budget.settle(reserved, None)
            self.budget.charge(reserved)  # the job may have started; assume the worst
            self.record(section, tier, "failed", message=f"agent error: {exc}")
            return None
        self.budget.settle(reserved, result)
        return result

    # ---------------------------------------------------------------- prompt pieces

    def company_line(self) -> str:
        c = self.company
        bits = [c.name]
        if c.ticker:
            bits.append(f"ticker {c.ticker}")
        if c.cik:
            bits.append(f"SEC CIK {c.cik}")
        if c.exchanges:
            bits.append("listed on " + ", ".join(c.exchanges))
        return bits[0] + (f" ({'; '.join(bits[1:])})" if len(bits) > 1 else "")

    def period_line(self) -> str:
        p = self.period
        label = f"fiscal {p.fiscal_year} {p.fiscal_period}" if p.fiscal_year and p.fiscal_period else p.request.label
        kind = "fiscal year" if p.is_annual else "quarter"
        approx = " (approximate dates; use the company's own reporting period closest to this)" if not p.exact else ""
        return f"{label}, the {kind} from {p.start.isoformat()} to {p.end.isoformat()}{approx}"

    def window(self, extend_days: int = 0) -> tuple[date, date]:
        return self.period.start, self.period.end + timedelta(days=extend_days)


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None
