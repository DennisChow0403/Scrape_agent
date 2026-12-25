"""Output shapes. Every value carries the tier and source it came from."""

from __future__ import annotations

from pydantic import BaseModel, Field


class Provenance(BaseModel):
    tier: int = Field(description="1 = SEC structured data ... 4 = open web")
    tier_name: str
    method: str = Field(description="xbrl | xbrl_derived | xbrl_sum | sec_index | agent | term_sheet | review | derived")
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
    warnings: list[str] = Field(default_factory=list, description="the value may not mean exactly what the "
                                                                 "indicator says (e.g. D&A including impairment)")


class NewsItem(BaseModel):
    title: str
    date: str | None = None
    url: str | None = None
    source: str | None = None
    summary: str | None = None
    category: str | None = None
    provenance: Provenance


class RatingItem(BaseModel):
    agency: str = Field(description="the rating agency")
    rating: str = Field(description="rating symbol as printed, e.g. A1, BBB+, P-1")
    rating_class: str = Field("other", description="issuer_long_term | senior_unsecured | senior_secured | "
                                                   "subordinated | short_term | other")
    rating_type: str | None = Field(None, description="what is rated, in the source's own words")
    rated_entity: str | None = Field(None, description="legal name of the rated entity as stated")
    entity_role: str = Field("unknown", description="parent | subsidiary | debt_issue | unknown; "
                                                    "debt_issuer when a review names a stand-in")
    is_parent: bool = Field(False, description="parent company rating (role, or name match when role is unknown)")
    outlook: str | None = None
    action: str | None = None
    date: str | None = None
    score: float | None = Field(None, description="PCI scale (AAA=100, AA+=95.5); long-term S&P/Moody's/Fitch only")
    url: str | None = None
    evidence: str | None = None
    evidence_strength: str = Field("strong", description="strong | weak; weak records never count as coverage")
    weak_reasons: list[str] = Field(default_factory=list)
    provisional: list[str] = Field(default_factory=list,
                                   description="why the record fills a cell only when nothing better turns up: "
                                               "undated, older than the freshness floor, or converted from the "
                                               "company's range wording ('mid-A'). It never stops the ladder.")
    provenance: Provenance


class RatingSummary(BaseModel):
    """One line per agency: the parent's latest strong long-term and short-term ratings for the period."""
    agency: str
    rating: str | None = Field(None, description="long-term rating (issuer, else senior unsecured)")
    rating_class: str | None = None
    rated_entity: str | None = None
    outlook: str | None = None
    date: str | None = None
    score: float | None = None
    url: str | None = None
    tier: int | None = None
    short_term_rating: str | None = None
    short_term_date: str | None = None
    short_term_url: str | None = None
    short_term_tier: int | None = None
    provisional: list[str] = Field(default_factory=list, description="the long-term record's provisional reasons")
    withdrawn: str | None = Field(None, description="when no current rating is left: the date (or 'undated') "
                                                    "the agency withdrew the parent's rating")
    withdrawn_url: str | None = None
    via_issuer: str | None = Field(None, description="the debt-issuing subsidiary whose rating stands in "
                                                     "when none of the company itself is found")
    notes: list[str] = Field(default_factory=list, description="what to know about a stand-in line: a debt issuer's "
                                                                "rating, or a sub-investment-grade note rating")


class MarketData(BaseModel):
    """Market cap and EV at the period end: filing share count (where possible) x Seeking Alpha close."""
    price: float | None = None
    price_date: str | None = Field(None, description="the period end, or the previous trading day")
    shares: float | None = Field(None, description="after any ADR / share-class / split adjustment in notes")
    shares_date: str | None = None
    shares_source: str | None = None
    market_cap: float | None = None
    enterprise_value: float | None = Field(None, description="market_cap + total_debt - cash")
    ev_to_revenue: float | None = None
    ev_to_ebitda: float | None = None
    notes: list[str] = Field(default_factory=list)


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
    ratings_summary: list[RatingSummary] = Field(default_factory=list)
    market: MarketData | None = None
    crosscheck: dict | None = Field(None, description="financials compared with Seeking Alpha for the same period")
    ladder: list[TierAttempt] = Field(default_factory=list)
    credits_used: float = Field(0.0, description="sum of creditsUsed reported by Firecrawl (can under-report)")
    credits_upper_bound: float = Field(0.0, description="worst-case spend the budget charged")
    credits_balance_before: float | None = None
    credits_balance_after: float | None = Field(None, description="account-wide; other use in the meantime shows up too")
    settings: dict = Field(default_factory=dict)
    generated_at: str
