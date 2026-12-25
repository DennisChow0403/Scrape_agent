# Scrape_agent
This Agent tool use Firecrawl API and LLM to analyze structured financial report

## How it works

1. `app/services/scraper.py` fetches the page. If `FIRECRAWL_API_KEY` is set, it calls Firecrawl's scrape endpoint and gets clean markdown (Firecrawl also parses PDFs, which covers most filed financial reports). If the key is not set, it falls back to `requests` + BeautifulSoup.
2. `app/services/llm.py` sends the text to OpenAI for a summary. Without an OpenAI key it returns the first 500 characters instead.
3. `app/main.py` exposes this through a FastAPI app. Every response includes `source` (`firecrawl` or `requests`) so you can see which scraper was actually used.

## Setup

```bash
uv venv .venv
uv pip install -r requirements.txt
cp .env.example .env   # then fill in the keys
```

## Run

```bash
.venv/bin/uvicorn app.main:app --reload
```

Then open http://127.0.0.1:8000.

| Endpoint | Returns |
| --- | --- |
| `GET /` | Web UI (Scrape / Summarize) |
| `GET /scrape?url=...` | `url`, `source`, first 1000 characters of page text |
| `GET /summarize?url=...` | `url`, `source`, LLM summary |
| `GET /company?company=...&period=...` | company report as JSON (see below) |
| `GET /health` | `{"status": "ok"}` |

## Company report: financials, news and credit ratings for one period

`app/company/` collects three things for a company and a quarter or fiscal year:
financial indicators, news, and credit ratings. Each section walks the same
source ladder from the most to the least authoritative source and only carries
what is still missing to the next level.

| Level | Name | Financials | News | Ratings |
| --- | --- | --- | --- | --- |
| 1 | `sec_structured` | XBRL company facts (data.sec.gov), read by code | 8-K / 6-K filings in the window, titled from item codes | not available (SEC publishes no ratings data) |
| 2 | `sec_document` | Firecrawl agent reads the period's 10-Q/10-K/20-F, or the 6-K exhibits of a 20-F/40-F filer, restricted to those URLs | not used | EDGAR full-text search finds filings naming a rating agency; the agent reads up to three of them. After level 3, code reads the company's pricing term sheets (FWP, free) for agencies still missing |
| 3 | `official_web` | agent, limited to the issuer's IR site and regulators/exchanges | agent, company press releases only | agent, rating agency releases and the company's credit ratings page; one targeted retry for agencies still missing |
| 4 | `open_web` | Seeking Alpha statements first (free), then the agent for what they lack | Seeking Alpha news first (free), then the agent, established news outlets | agent, news coverage of rating actions; only if levels 2 and 3 found no agency at all |

Level 1 is free and exact. Levels 2 to 4 call the Firecrawl `/v2/agent`
endpoint, which costs credits; at level 4, Seeking Alpha (a vendor, through
RapidAPI) is tried first because it costs none. `--no-sa` turns it off.

### Usage

```bash
.venv/bin/python -m app.company AAPL FY2026Q3                 # all sections, all levels
.venv/bin/python -m app.company AAPL FY2026Q3 --max-tier 1    # SEC data only, no Firecrawl
.venv/bin/python -m app.company GOOS FY2027Q1 --sections financials --max-tier 2
.venv/bin/python -m app.company WFC CY2025Q3 --sections ratings --max-credits 600
.venv/bin/python -m app.company TSLA FY2025 --indicators revenue,net_income,us-gaap:InventoryNet
```

The report is printed and written to `output/<TICKER>_<period>.json`. Run
`python -m app.company -h` for all options.

**Periods.** `2025Q3`, `FY2025Q3` and `FY2025` are fiscal periods as the company
labels them in its filings (Apple's FY2026 Q3 ended 2026-06-27). `CY2025Q3` is a
calendar quarter, matched to the fiscal quarter that ends within 46 days of
2025-09-30; `CY2025` is the fiscal year ending in 2025. The report always states
the actual start and end dates used.

**Indicators.** The default list is in `app/company/indicators.py` (revenue,
operating income, net income, diluted EPS, interest expense, D&A, operating cash
flow, capex, cash, current and total assets and liabilities, equity, long-term
and current debt). Any XBRL concept can be added by name. Ratios such as EBITDA,
free cash flow, net debt, margins, current ratio, debt to equity and interest
coverage are computed from whatever was found; debt to EBITDA only for full years.

**Warnings.** An indicator's `warnings` list says when the value may not mean
exactly what the indicator says: an XBRL fallback concept (long-term debt that
includes current maturities, a net interest line), or an agent-read row whose
label shows a broader line (Tesla's "Depreciation, amortization and impairment").
Derived ratios inherit the warnings of their inputs, and the CLI marks them with `!`.

**News.** The SEC 8-K/6-K filings in the window are always listed but do not
count toward `--news-target`; the target counts press releases and media items
only. Otherwise a full year's dozen-plus 8-Ks would fill it before any news is
fetched. The target is per quarter (default 10; a year asks for 40), and media
keep at least half of it, because a company's newsroom is mostly earnings and
delivery releases and would otherwise use it all up. `--news-extend-days 45`
widens the window to catch the earnings release.

**Credit ratings.** `ratings` lists every record found; `ratings_summary` keeps
one line per agency for the period. A record looks like this (Wells Fargo,
from its own 10-Q):

```json
{
  "agency": "Moody's", "rating": "A1", "score": 82.0,
  "rating_class": "senior_unsecured", "rating_type": "Senior debt",
  "rated_entity": "Wells Fargo & Company", "entity_role": "parent", "is_parent": true,
  "outlook": null, "action": "stated", "date": "2025-09-30",
  "url": "https://www.sec.gov/Archives/edgar/data/72971/000007297125000253/wfc-20250930.htm",
  "evidence": "| Moody's | A1 | | P-1 | | Aa2 | | P-1 |",
  "evidence_strength": "strong", "weak_reasons": []
}
```

- `rating_class` is one of `issuer_long_term`, `senior_unsecured`,
  `senior_secured`, `subordinated`, `short_term`, `other`. When the agent leaves
  a row as `other`, code reclassifies it from `rating_type` ("Senior debt" becomes
  `senior_unsecured`).
- `rated_entity` and `entity_role` (`parent`, `subsidiary`, `debt_issue`,
  `unknown`) separate the listed company from, say, its bank subsidiary or one
  bond issue. `is_parent` is true for role `parent`, or for `unknown` when the
  name matches the company's SEC name.
- `score` uses the PCI scale (AAA = 100, AA+ = 95.5, AA = 91, ...), copied
  from pci-2026 `pipeline/common/ratings.py` into `app/company/rating_scale.py`.
  Only long-term S&P, Fitch and Moody's ratings get a score; Moody's maps to the
  S&P equivalent. If the pci-2026 scale changes, change the copy.
- `evidence_strength` is graded by code. A record is `weak` when the URL is a
  site homepage, the quote does not contain the rating symbol, a level-2 record
  is not from sec.gov, an agency's rating comes from another agency's site, or
  the long-term label is not on the agency's global scale. That last one covers
  national-scale ratings (Fitch `AAA(col)`, S&P `mxAAA`, Moody's `Aaa.mx`, or a
  rating the source calls "national scale"), lowercase stand-alone assessments
  (S&P / Fitch `bbb-`) and labels such as Moody's `B1-PD`. A national-scale
  short-term rating (`F1+(col)`) is weak too, and so is a short-term label that
  is not on the agency's short-term scale (Moody's `SGL-1` liquidity rating,
  `WR` for withdrawn, or a long-term symbol put in the short-term field).
- A record is also weak when its quote says the agency withdrew the rating:
  all the company's ratings, the issuer rating / IDR / corporate family rating,
  or "the rating" in a sentence that names no debt issue. Fitch often affirms and
  withdraws in one release ("affirmed Siemens AG's IDR at 'A+' ... Fitch has
  subsequently withdrawn the rating"); S&P withdrew all its Holcim ratings in
  February 2026. A withdrawal of issue ratings on redeemed notes, or of the
  short-term rating alone, does not count. Records of that agency dated on or
  before the withdrawal (or undated) are then set aside, and only a later action
  can fill the cell.
  The quote often holds only the affirmation, so the URL counts too: Fitch's slug
  carries the release title, and "fitch-affirms-walt-disney-at-a-withdraws-ratings"
  or "fitch-affirms-withdraws-accenture-ratings" marks a withdrawal. The words after
  "withdraws" must be empty (ratings, all) or name the rated entity; another
  company's name or a debt issue (notes, short-term, CP) does not count.
- Two more kinds of source are weak, found by opening every source page in December 2026:
  - a rolling news list as the URL (`ratings.moodys.com/ratings-news` with no
    article id): the entry scrolls off and the page no longer shows it;
  - a credit agreement's pricing grid ("Pricing Level | Public Debt Rating ...
    III | BBB / Baa2"): the levels set a loan margin and are not the company's
    rating;
- One source fixes the class: the CDS tables in Moody's Weekly Market Outlook
  print each issuer's "Senior Ratings", so a record from them is senior unsecured
  even when the agent called it the issuer rating.
- **Reviewed corrections.** `data/ratings_review/<period>.csv` holds what was found
  by opening the source pages: one row per record (ticker, agency, rating_class,
  rating, url) with an `action`, a `value`, a `reason` and the date `checked`.
  Every run applies it (`--offline` included), matching records on agency, class,
  symbol and URL:
  - `drop` makes the record weak (the page does not show the rating, or a Moody's
    sign-in page whose title names another entity);
  - `entity` says whose rating it is when the page gives it to a subsidiary
    (Dow Chemical, not Dow Inc.), so it is no longer the company's own;
  - `class` corrects the rating class;
  - `date` gives the date the page shows (a 10-Q's filing date rather than its
    quarter end, or a date the record left blank);
  - `rating` gives the symbol the page shows, and its `reason` quotes the page
    and becomes the record's evidence;
  - `outlook` gives the outlook the page shows;
  - `stand_in` names the subsidiary rated and says it is the company's debt issuer,
    so its rating stands in for the company's even when the quote alone does not
    show that (Booz Allen Hamilton Inc. for Booz Allen Hamilton Holding Corp).

  `data/ratings_review/<period>_added.csv` holds ratings a review found that the run
  did not: a newer action, an agency the run missed, or a withdrawal (`action`
  `withdrawn`, which sets aside the agency's ratings up to that day). A person read
  the source, so these records are strong without the quote and URL checks. They
  compete with the run's records by date as usual; `basis` is `parent`, `own_note`
  or `debt_issuer`.

  The 2026q3 corrections file comes from a check of all 968 rows of the ratings_all files on
  2026-12-19, and from Moody's pages behind a sign-in that were opened by hand on
  2026-12-20 (29 more were accepted on their press-release titles, which name the
  company, rating and class). The hand-checked rows, with each page's text, are
  kept in `output/pci_ratings_draft/<period>/verify/manual_review_<period>.csv`.
  That file stays out of git, since the pages are Moody's content. The rows checked
  on 2026-12-22 and 2026-12-23, here and in `2026q3_added.csv`, come from two rechecks
  of older ratings made in pci-2026 (its commits 820cbe3 to 1be5a85); pci's
  `recheck_status` and `recheck_note` columns stay there. pci keeps five rows here
  left out: Fossil, Genesco and Solvay (no longer rated), Axos (withdrawn) and
  Carlisle (upgraded to a level not stated).
  A record whose only flaw is the missing symbol may borrow the quote of a
  sibling record from the same agency, if that sibling rates the parent and its
  quote names the rating kind (S&P's "Issuer Credit Rating AA+/Stable/A-1+" is
  often attached to the short-term row only). `provenance.detail` says so.
- An agency counts as covered, and stops the ladder, only with a strong
  long-term (issuer or senior unsecured) rating of the parent. Weak records and
  subsidiaries stay in `ratings` but do not count. With `--need-short-term`, an
  agency also needs a strong short-term rating of the parent to count.
- Two kinds of long-term record stand in for the parent's rating when an agency
  has none of the parent itself, and count as covering:
  - a rating of a senior unsecured note or bond the company itself issued.
    AutoZone's bond prospectus reads "Ratings (Moody's / S&P / Fitch): Baa1 /
    BBB / BBB"; that Baa1 is AutoZone's senior unsecured rating. It never
    displaces an issuer rating, since an agency may notch a note below the
    issuer (Fitch: Corebridge IDR A-, notes BBB+). Below investment grade the gap
    is common (Moody's: Group 1 Automotive's notes Ba2), and `flags` says so. A
    rating of a credit facility or loan does not count: loans are often secured
    and rated above the notes;
  - a rating of the company's debt-issuing subsidiary: an operating company
    named for the group (Enterprise Products Operating LLC, which issues all of
    Enterprise Products Partners' debt), the issuer of notes the quote calls the
    company's own ("Moody's assigns Baa2 rating to HCA's proposed notes", issued
    by HCA Inc.), or one whose debt the quote says the company guarantees.
    `flags` names the subsidiary. A name alone ("... Finance", "... Capital") is
    not enough: Rolls-Royce & Partners Finance is an engine-leasing joint
    venture, and captive finance arms are rated on their own. Banks, insurers and
    utilities never stand in for their holding company, and short-term ratings of
    subsidiaries never stand in.
- Moody's bank tables (its US banking outlooks) list each group under the
  holding company's name, but only the "Hold Co Sr Rating" column rates the
  holding company; the others rate the bank. A holding company's record read off
  another column is weak: Commerce Bancshares' A3 and First Merchants' Baa1 are
  their banks' issuer ratings, and both holding-company cells read "-". A bank
  with no holding company (Bank OZK) is left alone. Likewise a holding company's
  record whose quote names a bank as the issuer is weak: Moody's "Issuer: Bank
  of New York Mellon (The)" is the bank (Aa2); the holding company is "Bank of
  New York Mellon Corporation", whose senior debt BNY's own page lists at Aa3.
- One agent run can miss an agency that does rate the company: for Tesla, one
  level-3 run found S&P and Moody's, the next found only S&P. So when level 3
  finds some agencies but not others, it runs once more, naming only the missing
  agencies and pointing at their own sites.
- Level 4 (open web) runs only when levels 2 and 3 found no agency at all. An
  agency still missing after the targeted retry most likely does not rate the
  company, and the open web then finds only ratings of other entities: for Tesla
  it returned 32 Fitch ratings of lease ABS tranches and cost 65 credits.
- `ratings_summary` has one line per agency: the latest strong long-term rating
  of the parent (`rating`, `score`) and the latest strong short-term one
  (`short_term_rating`). The issuer rating is the one wanted: senior unsecured
  rates a class of debt, which agencies may notch below the issuer (Fitch on
  bank holding companies, S&P on utility holding companies, high-yield issuers
  with much secured debt). So a later senior unsecured record gives way to an
  issuer record dated at most a year earlier: PNC's 10-Q of 30 Sep (senior
  unsecured A) does not displace Fitch's IDR of 28 Sep (A+). Either
  side is empty when it was not found. Short-term symbols are stored in the
  agency's own form whatever the source printed: `A-1` (not `A1`), `P-1` (not
  `P1` or `Prime-1`), `F1` (not `F-1`).

**Provenance.** Every value, news item and rating carries `provenance.tier`,
`tier_name`, `method` and `source_url`. The `ladder` list in the report shows
what each level found, skipped or rejected and how many credits it used.

### How the numbers are kept honest

- A period is pinned to one filing by accession number. A 10-K also carries last
  year's comparatives tagged with this year's fiscal year, so filtering on the
  `fy` field alone picks up the wrong year. Values are as originally reported.
- 10-Q cash flow statements are year-to-date. A single quarter is derived as
  YTD minus the previous quarter's YTD with the same start date, and Q4 as the
  full year minus nine months. The subtraction is recorded in `provenance.detail`.
  Per-share figures are never derived this way.
- Agent output is checked by code before it is accepted. The period end must
  match the requested period, a flow must cover one quarter (or one year) rather
  than a year-to-date span, and values are rescaled from the "in millions"
  heading the agent copies. Rejected values are listed in the ladder log.
- XBRL `LongTermDebt` is defined to include current maturities, but some filers
  (Tesla, Darden) use it for the non-current part only, while others (Apple)
  follow the definition. The 10-K debt maturity schedule settles it: if
  `LongTermDebt` is close to the schedule total, it includes current
  maturities; if close to the total minus what falls due within a year, it is
  the non-current part and current debt is added to it. The check uses the
  schedule nearest the period that has a material amount due within a year
  (a quarter uses the nearest 10-K), and records the figures in
  `provenance.detail`. When neither reading fits, the value keeps a warning and
  current maturities are not added.
- When pieces of current debt are summed, a piece with exactly the same value as
  one already counted is skipped as the same line tagged twice (Darden FY2026:
  `ShortTermBorrowings` and `LongTermDebtCurrent`, both 693.6M).
- News items dated outside the window and ratings dated after it are dropped.

### Cost control

- `--per-call-credits` (default 250) is sent as `maxCredits` on every agent run
  and enforced by Firecrawl. `--max-credits` (default 1000) caps the whole
  report: a level that would exceed what is left is skipped and logged.
- The agent status endpoint does not reliably report `creditsUsed` (it returned
  0 on runs that were billed), so a live run that reports nothing is charged its
  full `maxCredits` against the budget. The budget is therefore a worst-case
  bound; with the defaults at most four live agent runs happen per report. The
  report also reads the account balance before and after and prints the
  difference (account-wide, so other use at the same time shows up too).
- The agent comes with a few free runs per day; after those, a run that read one
  filing cost about 20 credits in testing.
- Completed agent results are cached in `.cache/firecrawl_agent/`, keyed by the
  exact request, so re-running the same report costs nothing. `--refresh`
  ignores the cache. SEC responses are cached for 12 hours.
- `--max-tier 1` or `--no-agent` never calls Firecrawl.

### Batch ratings for a pci-2026 round

`app/company/batch.py` runs the ratings section for every company in a pci-2026
round and writes draft rating CSVs in pci's format, for whoever keys ratings in
to review. It never writes into the pci repository.

```bash
.venv/bin/python -m app.company.batch --pci-root ../pci-2026 --period 2026q3
.venv/bin/python -m app.company.batch --pci-root ../pci-2026 --period 2026q3 --industries qsr,bank --max-credits-total 3000
```

- **Cheapest first.** `--max-tier 2` reads only each company's own SEC filings,
  and runs the agent only where EDGAR full-text search (free) finds a filing that
  names a rating agency: 98 of the 285 companies for 2026q3. Running again with
  `--max-tier 3` redoes only the reports that stopped at level 2 with an agency
  still missing; their level-2 runs come back from the agent cache.
- **Roster.** The round's financials CSV when it exists, as pci's
  `new_ratings_csv.py` does; otherwise `api_fetch/<industry>/sec_xbrl_config.json`
  minus companies marked `dropped` or listed in `dropped_<period>.csv`. Each
  company is pinned by CIK, so a delisted or re-tickered one still resolves.
  A company with no CIK in pci's config is not an SEC registrant (Airbus, Siemens,
  Tesco and others): it is never looked up on SEC by name, because a name lookup
  can land on a different company (Siemens AG on Siemens Energy), and goes straight
  to the agencies' sites. Point `--pci-root` at an up-to-date checkout.
- **Output** goes under `output/pci_ratings_draft/<period>/`:
  - `<industry>_<period>.csv` has pci's columns: agency labels, `as_of` (the
    pull date), and `source` with each rating's date and URL. `as_of` is also set
    when nothing was found, but only once the agencies' own sites were searched:
    SEC filings alone cannot show that a company is unrated. The three S&P/LSEG
    risk columns stay blank; they come from Refinitiv.
  - `<industry>_<period>_evidence.csv` has one row per company and agency: rating
    date, class, rated entity, URL, quote, short-term rating, `flags`, other
    records, dropped records, and a status (`found`, `not found`,
    `rating withdrawn (<date>)`, `only undated or pre-<year> ratings found (dropped)`,
    `not searched yet (SEC filings only ...)`, `not run (no agent budget)`,
    `inconclusive (...)`).
  - `<industry>_<period>_ratings_all.csv` keeps every current strong rating side
    by side, one row per company, agency and class: issuer, senior unsecured,
    senior secured, subordinated, short-term. Each row has the symbol, `score`
    (long-term S&P / Moody's / Fitch), outlook, action, date, `basis` (`parent`,
    or for issuer and senior unsecured with no rating of the company itself,
    `own_note` or `debt_issuer`), tier, URL and quote. A blank date (the page
    shows none) or one before `--fresh-after` marks a rating kept only to fill a
    gap.
    `in_pci_cell` marks the rating the pci file shows. It is meant for a
    benchmark that weighs the classes (and dates and outlooks)
    into one continuous score rather than taking one label per agency. Per
    agency and class the record is chosen as for the pci cell: non-provisional
    first, then latest, nothing on or before a withdrawal.
- **Provisional ratings.** Two kinds of record fill a cell only when nothing
  better turns up, and are named in `flags` and in the `source` text:
  - a rating that is undated or dated before `--fresh-after` (default
    `2020-01-01`; Snap-on's S&P A- is from 2009). A date counts only if the
    source shows it: agency sites and SEC documents date what they say, but on
    a company IR page, in news or on an aggregator the quote or the URL must show
    the date (day, or month and year). Otherwise the record is undated, and
    `flags` keeps the date the agent gave. IR ratings tables often carry no date:
    Associated Banc-Corp's page has none, and the agent filled in the day it ran;
    bp's table has none, and the agent took 30 Sep 2026 from the bond list below
    it. The agent is asked to copy the table's agency header and any "as of" line
    into the quote, so a page that does date its table keeps that date;
  - a company's range wording converted to the notch it names. Low / mid / high
    are the three notches of a letter grade: Caterpillar's "mid-A" at S&P is A,
    its "high-A" is A+ at Fitch and A1 at Moody's. Caterpillar's own filings
    confirm the reading (2025 bond prospectus: A2 positive / A / A+; April 2026:
    "Moody's upgraded our debt rating to high-A"). "Single-A" names no notch and is
    not converted.

  Neither stops the ladder: it goes on to the agency's own site for its symbol or
  a newer action, and a non-provisional record always wins.
- **Dropping old ratings** is left to benchmark time: `--offline --drop-before
  2020-01-01` rebuilds the drafts without undated or older ratings.
- **`--offline`** rebuilds the CSVs from saved reports under the current rules,
  with no agent runs and no credits. Each row keeps its run's own pull date.
- **Resumable.** Each company's report is saved under `reports/<industry>/`. A
  rerun skips companies already done (`--refresh` redoes them), except reports
  whose run did not finish (no budget, agent failure or credit limit) and reports
  made under other settings (a shallower `--max-tier`, another `--fresh-after` or
  `--drop-before`) whose agencies are not all settled by a non-provisional rating. A company that sits in
  two industries hits the agent cache the second time.
  `--max-credits-total` stops starting new companies once the account balance
  has dropped that much.
- **Checked against pci's own validator.** The QSR 2026Q2 draft passes it with no
  label, scale or roster problems. A dry run on 2026q3 builds a 285-company
  roster with the five companies dropped for 2026Q3 left out.

### Seeking Alpha (unofficial API)

`app/company/seeking_alpha.py` reads Seeking Alpha through RapidAPI
(`RAPIDAPI_KEY` in `.env`, 10,000 requests a month). It is a vendor source, so
it never overwrites a value from an official source. When the key is set, the
report uses it in four places:

- **Level 4 financials.** Indicators no official level found are taken from its
  standardized statements (in USD), with the warning "vendor value". The agent
  runs at level 4 only for what Seeking Alpha lacks. Tesla FY2026 Q2's D&A,
  which Tesla tags with a custom concept, comes from here.
- **Level 4 news.** Its feed is large and noisy, so only titles naming the
  company (short name, first distinctive word, or ticker) are kept, and within
  each quarter of the window the most-commented items. For Tesla FY2025, 384 of
  607 items named Tesla and 33 were kept; the agent's level-4 run, 85 credits
  last time, was not needed.
- **`market`.** Market cap and enterprise value at the period end, on the
  pci-2026 convention: shares outstanding x the close on the period end (the
  previous session if it is not a trading day), and EV = market cap +
  total_debt - cash. The share count comes from the filing when it can
  (`us-gaap:CommonStockSharesOutstanding` at the period end, else the cover-page
  `dei:EntityCommonStockSharesOutstanding`), otherwise from Seeking Alpha; the
  price is Seeking Alpha's. The share count is checked against Seeking Alpha's
  current market cap and rebased when they sit on an ADR or share-class ratio,
  and scaled for a stock split after the period end. Banks and insurers (SIC
  6000-6499) get no EV. EV/revenue and EV/EBITDA are given for full years only.
- **`crosscheck`.** Each financial indicator compared with Seeking Alpha for the
  same period, plus total debt excluding leases.

Market data and the cross-check run whenever the key is set, even with
`--max-tier 1`, since they add information without replacing any value. The
cross-check can also be run on a saved report:

```bash
.venv/bin/python -m app.company.seeking_alpha output/TSLA_FY2025.json           # financials
.venv/bin/python -m app.company.seeking_alpha output/TSLA_FY2025.json --news    # plus SA news
```

What it showed on TSLA FY2025 and AAPL FY2026 Q3:

- 16 of 17 indicators match for Tesla and all available ones for Apple. Operating
  income differs for Tesla (4,355 vs 4,745) because Seeking Alpha excludes the
  390M restructuring charge.
- It caught a debt error here: Tesla's `total_debt` was 6,584 against 8,153 at
  Seeking Alpha (excluding leases), because XBRL `LongTermDebt` was assumed to
  include current maturities. It is now settled from the maturity schedule (see
  below), and Tesla's FY2025 and FY2026 Q2 totals match Seeking Alpha exactly.
- Seeking Alpha adds what the report does not collect: total and net debt with
  leases, EBITDA on its own definition, short-term investments, share counts,
  employees, and market cap and EV (today's values only).
- Its statements cover only the last five years and the last five quarters; older
  columns are locked. Its news list is large (600+ items for Tesla in 2025, with
  exact dates and text) but noisy, and it caught events the agent missed (NHTSA
  probe and California sales-license threat in December 2025). It has no credit
  ratings, and its ratings endpoint returns an HTML page.
- Picking news by comment count favors debated opinion pieces ("SA Asks: ...")
  alongside the material events.
- Its statements are in USD. A foreign filer's report can mix the official
  values in the reporting currency with Seeking Alpha fills in USD; each value's
  `unit` says which, and derived ratios then lose their currency.

### Known limits

- Companies with no SEC registration (e.g. Tesco) skip levels 1 and 2, and their
  period dates are calendar estimates; the agent is told to use the company's own
  closest reporting period.
- For 20-F/40-F filers, quarterly periods are estimated from the fiscal year end,
  and numbers come from 6-K exhibits read by the agent.
- A ticker resolves only against SEC's list of current tickers. One that changed
  (BK is now BNY, FI is FISV) or left the exchange (SEM, FAT) returns nothing
  rather than a guess; an earlier version fell back to name prefixes and turned
  SEM into Sempra, FAT into Fatpipe, BK into BKV and TA into Target. A query
  written like a ticker never falls back to names, and a name must match whole
  leading words. Pass the CIK for a company that has delisted or been renamed;
  it always resolves.
- After a holding-company reorganization the ticker points at the new registrant
  (Exxon Mobil in 2026), whose filings start at the reorganization. The report
  says so; pass the predecessor's CIK for earlier periods.
- Some fallback concepts do not mean exactly what the indicator says: interest
  expense from a net interest line, long-term debt that includes current
  maturities, total liabilities as total liabilities and equity minus equity.
  Each such value says so in `provenance.detail`, and `total_debt` does not add
  current maturities twice.
- `current_debt` takes the first total-debt concept a company reports, or sums
  short-term borrowings, commercial paper and current maturities. Check it
  against the balance sheet for unusual capital structures.
- Blanks stay blank. Gross profit is not computed for companies that do not
  report it (banks, utilities, Walmart), and Q4 per-share figures are not derived.
- Rating agency sites are partly paywalled, so level 3 may find only some
  agencies. A missing agency is not evidence that the company is unrated.
- An agency's issuer page shows today's rating and the date of the last action
  (Apple's Moody's Aaa: 2021-12-21). For an older period, a rating changed since
  then would be reported as current; check `date` against the period.
