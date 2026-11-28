"""Which financial indicators exist, where each lives in XBRL, and the ratios built from them.

A spec lists XBRL concepts in priority order; the first one the company actually
reported for the period wins. `sum_concepts` is a second route for items that
some filers tag as one total and others as pieces (current debt). Any raw
concept name such as "us-gaap:InventoryNet" can also be requested directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class IndicatorSpec:
    key: str
    label: str
    kind: str                  # "duration" (flow over the period) | "instant" (balance at period end) | "auto"
    unit: str                  # "currency" | "per_share" | "shares" | "any"
    concepts: tuple[str, ...]
    sum_concepts: tuple[str, ...] = ()
    sum_min: int = 1           # how many of sum_concepts must be present for the sum to count
    difference: tuple[str, tuple[str, ...]] | None = None  # (minuend, subtrahend candidates): accounting identity
    negate: tuple[str, ...] = ()  # concepts reported with the opposite sign (net income/expense lines)
    additive: bool = True      # can a single quarter be derived as YTD minus prior YTD?
    hint: str = ""             # extra wording for the agent when it has to find the number in a document
    # (regex on the printed row label, warning): checked on agent-read values, whose label
    # can show the line is broader or narrower than the indicator.
    label_warnings: tuple[tuple[str, str], ...] = ()


def _g(*names: str) -> tuple[str, ...]:
    return tuple(n if ":" in n else f"us-gaap:{n}" for n in names)


CATALOG: dict[str, IndicatorSpec] = {s.key: s for s in [
    IndicatorSpec("revenue", "Total revenue", "duration", "currency",
                  _g("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                     "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet",
                     "RevenuesNetOfInterestExpense", "ifrs-full:Revenue"),
                  hint="total revenues / net sales; for banks total net revenue"),
    IndicatorSpec("gross_profit", "Gross profit", "duration", "currency", _g("GrossProfit", "ifrs-full:GrossProfit")),
    IndicatorSpec("operating_income", "Operating income", "duration", "currency",
                  _g("OperatingIncomeLoss", "ifrs-full:ProfitLossFromOperatingActivities")),
    IndicatorSpec("net_income", "Net income attributable to parent", "duration", "currency",
                  _g("NetIncomeLoss", "ifrs-full:ProfitLossAttributableToOwnersOfParent", "ProfitLoss", "ifrs-full:ProfitLoss")),
    IndicatorSpec("eps_diluted", "Diluted EPS", "duration", "per_share",
                  _g("EarningsPerShareDiluted", "ifrs-full:DilutedEarningsLossPerShare"), additive=False),
    IndicatorSpec("interest_expense", "Interest expense", "duration", "currency",
                  _g("InterestExpense", "InterestExpenseNonoperating", "InterestExpenseDebt",
                     "InterestAndDebtExpense", "ifrs-full:FinanceCosts", "ifrs-full:InterestExpense",
                     "InterestIncomeExpenseNonoperatingNet"),
                  negate=_g("InterestIncomeExpenseNonoperatingNet"),
                  hint="gross interest expense; say so in the label if only a net figure is shown",
                  label_warnings=((r"\bnet\b|interest income|interest and other", "net of interest income"),)),
    IndicatorSpec("depreciation_amortization", "Depreciation and amortization", "duration", "currency",
                  _g("DepreciationDepletionAndAmortization", "DepreciationAndAmortization",
                     "DepreciationAmortizationAndAccretionNet",
                     "ifrs-full:DepreciationAndAmortisationExpense",
                     "ifrs-full:AdjustmentsForDepreciationAndAmortisationExpense"),
                  sum_concepts=_g("Depreciation", "AmortizationOfIntangibleAssets"), sum_min=2,
                  label_warnings=((r"impairment", "includes impairment, so EBITDA built from it is overstated "
                                                  "by the impairment amount"),)),
    IndicatorSpec("operating_cash_flow", "Cash from operations", "duration", "currency",
                  _g("NetCashProvidedByUsedInOperatingActivities",
                     "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
                     "ifrs-full:CashFlowsFromUsedInOperatingActivities")),
    IndicatorSpec("capex", "Capital expenditures", "duration", "currency",
                  _g("PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets",
                     "ifrs-full:PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities"),
                  hint="purchases of property, plant and equipment, as a positive number"),
    IndicatorSpec("cash", "Cash and cash equivalents", "instant", "currency",
                  _g("CashAndCashEquivalentsAtCarryingValue", "Cash",
                     "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
                     "ifrs-full:CashAndCashEquivalents")),
    IndicatorSpec("current_assets", "Total current assets", "instant", "currency",
                  _g("AssetsCurrent", "ifrs-full:CurrentAssets")),
    IndicatorSpec("total_assets", "Total assets", "instant", "currency", _g("Assets", "ifrs-full:Assets")),
    IndicatorSpec("current_liabilities", "Total current liabilities", "instant", "currency",
                  _g("LiabilitiesCurrent", "ifrs-full:CurrentLiabilities")),
    IndicatorSpec("total_liabilities", "Total liabilities", "instant", "currency",
                  _g("Liabilities", "ifrs-full:Liabilities"),
                  difference=("us-gaap:LiabilitiesAndStockholdersEquity",
                              _g("StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
                                 "StockholdersEquity"))),
    IndicatorSpec("total_equity", "Total stockholders' equity", "instant", "currency",
                  _g("StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
                     "ifrs-full:EquityAttributableToOwnersOfParent", "ifrs-full:Equity")),
    IndicatorSpec("long_term_debt", "Long-term debt, non-current", "instant", "currency",
                  _g("LongTermDebtNoncurrent", "LongTermDebtAndCapitalLeaseObligations",
                     "LongTermDebtAndFinanceLeaseObligationsNoncurrent", "SeniorLongTermNotes",
                     "ifrs-full:NoncurrentPortionOfNoncurrentBorrowings", "ifrs-full:LongtermBorrowings",
                     "LongTermDebt", "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"),
                  hint="non-current portion only"),
    IndicatorSpec("current_debt", "Debt due within one year", "instant", "currency",
                  _g("DebtCurrent", "LongTermDebtAndCapitalLeaseObligationsCurrent",
                     "ifrs-full:CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings"),
                  sum_concepts=_g("ShortTermBorrowings", "CommercialPaper", "LongTermDebtCurrent",
                                  "OtherShortTermBorrowings"),
                  hint="short-term borrowings, commercial paper and current portion of long-term debt combined"),
]}

DEFAULT_INDICATORS = list(CATALOG)

# Fallback concepts that do not mean exactly what the indicator says. The note goes into provenance.detail.
CAVEATS = {
    "us-gaap:InterestIncomeExpenseNonoperatingNet": "net of interest income; sign flipped so expense is positive",
    "us-gaap:LongTermDebt": "total long-term debt; may include current maturities",
    "us-gaap:LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities": "includes current maturities",
    "us-gaap:LiabilitiesAndStockholdersEquity": "includes any temporary (mezzanine) equity",
}
# long_term_debt concepts that already contain current maturities: total_debt must not add current_debt again.
INCLUDES_CURRENT = {"us-gaap:LongTermDebt", "us-gaap:LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"}


def resolve_indicator(name: str) -> IndicatorSpec:
    key = name.strip()
    if key in CATALOG:
        return CATALOG[key]
    if ":" in key:  # raw XBRL concept, e.g. us-gaap:InventoryNet
        return IndicatorSpec(key, key.split(":", 1)[1], "auto", "any", (key,))
    raise KeyError(f"Unknown indicator {name!r}. Known: {', '.join(CATALOG)}; or pass a concept like us-gaap:InventoryNet")


# ---------------------------------------------------------------------- derived

@dataclass(frozen=True)
class DerivedSpec:
    key: str
    label: str
    formula: str
    inputs: tuple[str, ...]
    fn: Callable[[dict[str, float]], float | None]
    unit: str = "ratio"        # "ratio" or "currency"
    annual_only: bool = False  # stock-over-flow ratios are meaningless on one quarter's flow


def _div(a: float | None, b: float | None) -> float | None:
    if a is None or b in (None, 0):
        return None
    return a / b


def _total_debt(v: dict[str, float]) -> float | None:
    if "long_term_debt" not in v:
        return None
    return v["long_term_debt"] + v.get("current_debt", 0.0)


DERIVED: list[DerivedSpec] = [
    DerivedSpec("ebitda", "EBITDA", "operating_income + depreciation_amortization",
                ("operating_income", "depreciation_amortization"),
                lambda v: v["operating_income"] + v["depreciation_amortization"], unit="currency"),
    DerivedSpec("free_cash_flow", "Free cash flow", "operating_cash_flow - capex",
                ("operating_cash_flow", "capex"), lambda v: v["operating_cash_flow"] - abs(v["capex"]), unit="currency"),
    DerivedSpec("total_debt", "Total debt", "long_term_debt + current_debt (current_debt taken as 0 if not reported)",
                ("long_term_debt",), _total_debt, unit="currency"),
    DerivedSpec("net_debt", "Net debt", "total_debt - cash", ("long_term_debt", "cash"),
                lambda v: (_total_debt(v) or 0.0) - v["cash"], unit="currency"),
    DerivedSpec("gross_margin", "Gross margin", "gross_profit / revenue", ("gross_profit", "revenue"),
                lambda v: _div(v["gross_profit"], v["revenue"])),
    DerivedSpec("operating_margin", "Operating margin", "operating_income / revenue", ("operating_income", "revenue"),
                lambda v: _div(v["operating_income"], v["revenue"])),
    DerivedSpec("net_margin", "Net margin", "net_income / revenue", ("net_income", "revenue"),
                lambda v: _div(v["net_income"], v["revenue"])),
    DerivedSpec("current_ratio", "Current ratio", "current_assets / current_liabilities",
                ("current_assets", "current_liabilities"), lambda v: _div(v["current_assets"], v["current_liabilities"])),
    DerivedSpec("debt_to_equity", "Debt to equity", "total_debt / total_equity", ("long_term_debt", "total_equity"),
                lambda v: _div(_total_debt(v), v["total_equity"])),
    DerivedSpec("interest_coverage", "Interest coverage", "operating_income / interest_expense",
                ("operating_income", "interest_expense"), lambda v: _div(v["operating_income"], abs(v["interest_expense"]))),
    DerivedSpec("debt_to_ebitda", "Debt to EBITDA", "total_debt / ebitda",
                ("long_term_debt", "operating_income", "depreciation_amortization"),
                lambda v: _div(_total_debt(v), v["operating_income"] + v["depreciation_amortization"]), annual_only=True),
]
