"""Output shapes. Every value carries the tier and source it came from."""

from __future__ import annotations

from pydantic import BaseModel, Field


class Provenance(BaseModel):
    tier: int = Field(description="1 = SEC structured data ... 4 = open web")
    tier_name: str
    method: str = Field(description="xbrl | xbrl_derived | xbrl_sum | sec_index | agent | derived")
    source_url: str | None = None
    detail: str | None = None


class Indicator(BaseModel):
    key: str
    label: str
    value: float | None = None
    unit: str | None = None
    period_start: str | None = None
    period_end: str | None = None
    provenance: Provenance | None = None
    note: str | None = None


class NewsItem(BaseModel):
    title: str
    date: str | None = None
    url: str | None = None
    source: str | None = None
    summary: str | None = None
    category: str | None = None
    provenance: Provenance


class RatingItem(BaseModel):
    agency: str
    rating: str
    rating_type: str | None = None
    outlook: str | None = None
    action: str | None = None
    date: str | None = None
    url: str | None = None
    evidence: str | None = None
    provenance: Provenance


class TierAttempt(BaseModel):
    section: str
    tier: int
    tier_name: str
    status: str = Field(description="ok | partial | empty | skipped | failed")
    found: list[str] = Field(default_factory=list)
    message: str | None = None
    credits_used: float = 0.0
    from_cache: bool = False
    job_id: str | None = None


class CompanyInfo(BaseModel):
    query: str
    name: str
    ticker: str | None = None
    cik: int | None = None
    sec_registrant: bool = False
    sic: str | None = None
    sic_description: str | None = None
    fiscal_year_end: str | None = None
    exchanges: list[str] = Field(default_factory=list)


class CompanyReport(BaseModel):
    company: CompanyInfo
    period: dict
    financials: list[Indicator] = Field(default_factory=list)
    derived: list[Indicator] = Field(default_factory=list)
    news: list[NewsItem] = Field(default_factory=list)
    ratings: list[RatingItem] = Field(default_factory=list)
    ladder: list[TierAttempt] = Field(default_factory=list)
    credits_used: float = Field(0.0, description="sum of creditsUsed reported by Firecrawl (can under-report)")
    credits_upper_bound: float = Field(0.0, description="worst-case spend the budget charged")
    credits_balance_before: float | None = None
    credits_balance_after: float | None = Field(None, description="account-wide; other use in the meantime shows up too")
    settings: dict = Field(default_factory=dict)
    generated_at: str
