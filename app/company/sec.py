"""Thin client for the free SEC EDGAR APIs.

* https://www.sec.gov/files/company_tickers.json   ticker / name -> CIK
* https://data.sec.gov/submissions/CIK##########.json   filing list, fiscal year end
* https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json   every XBRL fact a company filed
* https://efts.sec.gov/LATEST/search-index   EDGAR full-text search (2001 onwards)

SEC asks automated clients to send a User-Agent naming who is calling and to stay
under 10 requests per second. Set SEC_USER_AGENT (e.g. "Jane Doe jane@school.edu")
in .env; the default below works but is anonymous. Responses are cached on disk.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import requests
from bs4 import BeautifulSoup

DEFAULT_USER_AGENT = "Scrape_agent/0.2 research client"
SEC_WWW = "https://www.sec.gov"
SEC_DATA = "https://data.sec.gov"
SEC_FTS = "https://efts.sec.gov/LATEST/search-index"

PERIODIC_FORMS = {"10-Q", "10-K", "10-KT", "20-F", "40-F"}
ANNUAL_FORMS = {"10-K", "10-KT", "20-F", "40-F"}
CURRENT_REPORT_FORMS = {"8-K", "8-K/A", "6-K", "6-K/A"}

_NAME_NOISE = re.compile(r"\b(incorporated|inc|corporation|corp|company|co|ltd|limited|plc|holdings?|group|the|sa|ag|nv|se)\b")


def norm_name(name: str) -> str:
    name = re.sub(r"[^a-z0-9 ]", " ", name.lower())
    return " ".join(_NAME_NOISE.sub(" ", name).split())


_TICKER_RE = re.compile(r"^[A-Z]{1,5}([.-][A-Z]{1,2})?$")


def looks_like_ticker(query: str) -> bool:
    """Written like a ticker: one upper-case word of up to five letters (BRK.B allowed)."""
    return bool(_TICKER_RE.match(query.strip()))


def _to_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


@dataclass(frozen=True)
class Filing:
    cik: int
    form: str
    accession: str
    filing_date: date
    report_date: date | None
    primary_document: str
    items: str = ""
    description: str = ""

    @property
    def folder_url(self) -> str:
        return f"{SEC_WWW}/Archives/edgar/data/{self.cik}/{self.accession.replace('-', '')}"

    @property
    def url(self) -> str:
        return f"{self.folder_url}/{self.primary_document}" if self.primary_document else f"{self.folder_url}/"

    @property
    def index_url(self) -> str:
        return f"{self.folder_url}/{self.accession}-index.htm"

    def to_dict(self) -> dict:
        return {
            "form": self.form,
            "accession": self.accession,
            "filing_date": self.filing_date.isoformat(),
            "report_date": self.report_date.isoformat() if self.report_date else None,
            "url": self.url,
            "items": self.items or None,
        }


@dataclass(frozen=True)
class CompanyId:
    cik: int
    ticker: str | None
    name: str

    @property
    def cik10(self) -> str:
        return f"{self.cik:010d}"


class SecClient:
    def __init__(self, user_agent: str | None = None, cache_dir: str | Path | None = None,
                 ttl_hours: float = 12, offline: bool = False, min_interval: float = 0.12):
        self.user_agent = user_agent or os.getenv("SEC_USER_AGENT") or DEFAULT_USER_AGENT
        self.cache_dir = Path(cache_dir or os.getenv("SCRAPE_CACHE_DIR", ".cache")) / "sec"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.ttl = ttl_hours * 3600
        self.offline = offline
        self.min_interval = min_interval
        self._lock = threading.Lock()
        self._last_request = 0.0
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": self.user_agent, "Accept-Encoding": "gzip, deflate"})
        self._memo: dict[str, Any] = {}

    # ------------------------------------------------------------------ plumbing

    def _get(self, url: str, *, ttl: float | None = None, as_json: bool = True) -> Any | None:
        key = hashlib.sha256(url.encode()).hexdigest()[:32] + (".json" if as_json else ".txt")
        if key in self._memo:
            return self._memo[key]
        path = self.cache_dir / key
        max_age = self.ttl if ttl is None else ttl
        if path.exists() and (self.offline or time.time() - path.stat().st_mtime < max_age):
            text = path.read_text()
            result = json.loads(text) if as_json else text
            self._memo[key] = result
            return result
        if self.offline:
            return None

        for attempt in range(4):
            with self._lock:
                wait = self.min_interval - (time.time() - self._last_request)
                if wait > 0:
                    time.sleep(wait)
                self._last_request = time.time()
            try:
                resp = self._session.get(url, timeout=30)
            except requests.RequestException:
                time.sleep(2 ** attempt)
                continue
            if resp.status_code == 404:
                return None
            if resp.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 ** attempt)
                continue
            resp.raise_for_status()
            path.write_text(resp.text)
            result = resp.json() if as_json else resp.text
            self._memo[key] = result
            return result
        raise RuntimeError(f"SEC request kept failing: {url}")

    # ------------------------------------------------------------------ lookup

    def company_tickers(self) -> list[dict]:
        data = self._get(f"{SEC_WWW}/files/company_tickers.json", ttl=7 * 86400) or {}
        return list(data.values())

    def lookup(self, query: str) -> CompanyId | None:
        """Accepts a ticker (AAPL, BRK.B), a CIK (320193 or 0000320193) or a company name.

        A CIK always resolves, even for a company that has since delisted. A ticker must
        match exactly: SEC's list holds current tickers only, so a delisted one (SEM, FAT)
        is simply absent, and guessing from it is how SEM once resolved to Sempra and FAT to
        Fatpipe -- a real company's real data, just the wrong company's. So a query written
        like a ticker never falls back to names, and a name only matches whole leading words.
        A one-word name must match exactly: "Siemens AG" is "siemens" once the suffix is
        stripped, and the only SEC title starting with it is Siemens Energy, a different company.
        """
        q = query.strip()
        if q.isdigit():
            cik = int(q)
            for row in self.company_tickers():
                if row["cik_str"] == cik:
                    return CompanyId(cik, row["ticker"], row["title"])
            subs = self.submissions(cik)
            return CompanyId(cik, None, subs["name"]) if subs else None

        rows = self.company_tickers()
        ticker = q.upper().replace(".", "-")
        for row in rows:
            if row["ticker"].upper() == ticker:
                return CompanyId(row["cik_str"], row["ticker"], row["title"])
        if looks_like_ticker(q):
            return None

        target = norm_name(q)
        if not target:
            return None
        exact = [r for r in rows if norm_name(r["title"]) == target]
        leading = [r for r in rows if norm_name(r["title"]).startswith(target + " ")] if " " in target else []
        pool = exact or leading
        if not pool:
            return None
        best = min(pool, key=lambda r: len(r["title"]))
        return CompanyId(best["cik_str"], best["ticker"], best["title"])

    # ------------------------------------------------------------------ filings

    def submissions(self, cik: int) -> dict | None:
        return self._get(f"{SEC_DATA}/submissions/CIK{cik:010d}.json")

    def filings(self, cik: int, since: date | None = None) -> list[Filing]:
        """All filings, newest first. Older pages are fetched only if `since` needs them."""
        subs = self.submissions(cik)
        if not subs:
            return []
        blocks = [subs["filings"]["recent"]]
        out = self._parse_block(cik, blocks[0])
        oldest = min((f.filing_date for f in out), default=None)
        if since and oldest and since < oldest:
            for page in subs["filings"].get("files", []):
                if _to_date(page.get("filingTo")) and _to_date(page["filingTo"]) < since:
                    continue
                block = self._get(f"{SEC_DATA}/submissions/{page['name']}")
                if block:
                    out.extend(self._parse_block(cik, block))
        out.sort(key=lambda f: f.filing_date, reverse=True)
        return out

    @staticmethod
    def _parse_block(cik: int, block: dict) -> list[Filing]:
        n = len(block.get("accessionNumber", []))
        get = lambda k, i: (block.get(k) or [""] * n)[i] or ""  # noqa: E731
        out = []
        for i in range(n):
            filed = _to_date(get("filingDate", i))
            if not filed:
                continue
            out.append(Filing(
                cik=cik, form=get("form", i), accession=get("accessionNumber", i), filing_date=filed,
                report_date=_to_date(get("reportDate", i)), primary_document=get("primaryDocument", i),
                items=get("items", i), description=get("primaryDocDescription", i)))
        return out

    def filing_documents(self, filing: Filing) -> list[dict]:
        """Documents inside a filing (exhibits included), read from its -index.htm page."""
        html = self._get(filing.index_url, as_json=False, ttl=30 * 86400)
        if not html:
            return []
        soup = BeautifulSoup(html, "html.parser")
        docs = []
        for row in soup.select("table.tableFile tr"):
            cells = row.find_all("td")
            if len(cells) < 4:
                continue
            link = cells[2].find("a")
            if not link or not link.get("href"):
                continue
            href = link["href"]
            if href.startswith("/ix?doc="):
                href = href[len("/ix?doc="):]
            docs.append({
                "description": cells[1].get_text(strip=True),
                "name": link.get_text(strip=True),
                "type": cells[3].get_text(strip=True),
                "url": SEC_WWW + href if href.startswith("/") else href,
            })
        return docs

    # ------------------------------------------------------------------ XBRL + search

    def company_facts(self, cik: int) -> dict | None:
        return self._get(f"{SEC_DATA}/api/xbrl/companyfacts/CIK{cik:010d}.json")

    def full_text_search(self, query: str, cik: int, start: date, end: date,
                         forms: list[str] | None = None) -> list[dict]:
        params = {"q": query, "ciks": f"{cik:010d}", "startdt": start.isoformat(), "enddt": end.isoformat()}
        if forms:
            params["forms"] = ",".join(forms)
        data = self._get(f"{SEC_FTS}?{urlencode(params)}", ttl=86400) or {}
        hits = []
        for hit in data.get("hits", {}).get("hits", []):
            src = hit.get("_source", {})
            accession, _, filename = hit.get("_id", "").partition(":")
            hits.append({
                "accession": accession,
                "form": src.get("form") or src.get("file_type"),
                "file_date": src.get("file_date"),
                "period_ending": src.get("period_ending"),
                "url": f"{SEC_WWW}/Archives/edgar/data/{cik}/{accession.replace('-', '')}/{filename}",
            })
        return hits
