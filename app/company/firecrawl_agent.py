"""Firecrawl v2 /agent over plain REST.

The agent searches, opens pages and returns JSON shaped by the schema you pass.
A run is started with POST /v2/agent and polled with GET /v2/agent/{id}; there is
no blocking variant. Each run is billed in credits (usually a few hundred), so
every call here carries a maxCredits cap, and completed results are cached on
disk keyed by the exact request, which makes re-running a report free.

Docs: https://docs.firecrawl.dev/features/agent
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

API = "https://api.firecrawl.dev/v2"
MAX_PROMPT = 10_000


@dataclass
class AgentResult:
    status: str                  # completed | failed | timeout | error
    data: Any = None             # structured output (schema-shaped) when completed, or best-effort partial
    credits_used: float = 0.0
    job_id: str | None = None
    error: str | None = None
    partial: bool = False
    from_cache: bool = False
    request: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.data is not None


class FirecrawlAgent:
    def __init__(self, api_key: str | None = None, cache_dir: str | Path | None = None,
                 poll_interval: float = 5.0, timeout: float = 600.0, refresh: bool = False,
                 effort: str | None = None):
        self.api_key = api_key or os.getenv("FIRECRAWL_API_KEY")
        self.cache_dir = Path(cache_dir or os.getenv("SCRAPE_CACHE_DIR", ".cache")) / "firecrawl_agent"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.poll_interval = poll_interval
        self.timeout = timeout
        self.refresh = refresh
        self.effort = effort

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    def run(self, prompt: str, schema: dict, *, urls: list[str] | None = None, strict_urls: bool = False,
            max_credits: int | None = None) -> AgentResult:
        payload: dict[str, Any] = {"prompt": prompt[:MAX_PROMPT], "schema": schema}
        if urls:
            payload["urls"] = urls
            payload["strictConstrainToURLs"] = strict_urls
        if self.effort:
            payload["effort"] = self.effort
        # maxCredits is a spending cap, not part of the question: leave it out of the cache key.
        key = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:32]
        cache_path = self.cache_dir / f"{key}.json"
        if max_credits:
            payload["maxCredits"] = int(max_credits)

        if cache_path.exists() and not self.refresh:
            cached = json.loads(cache_path.read_text())
            return AgentResult(status="completed", data=cached["data"], credits_used=0.0,
                               job_id=cached.get("job_id"), from_cache=True, request=payload)
        if not self.available:
            return AgentResult(status="error", error="FIRECRAWL_API_KEY not set", request=payload)

        try:
            start = self._post(payload)
        except requests.RequestException as exc:
            return AgentResult(status="error", error=f"start failed: {exc}", request=payload)
        job_id = start.get("id")
        if not job_id:
            return AgentResult(status="error", error=f"no job id in response: {start}", request=payload)

        deadline = time.time() + self.timeout
        status: dict = {}
        while time.time() < deadline:
            time.sleep(self.poll_interval)
            try:
                resp = requests.get(f"{API}/agent/{job_id}", headers=self._headers(), timeout=30)
            except requests.RequestException:
                continue
            if resp.status_code == 429:
                time.sleep(self.poll_interval)
                continue
            resp.raise_for_status()
            status = resp.json()
            if status.get("status") in ("completed", "failed"):
                break
        else:
            return AgentResult(status="timeout", job_id=job_id, error=f"still running after {self.timeout:.0f}s",
                               credits_used=float(status.get("creditsUsed") or 0), request=payload)

        credits = float(status.get("creditsUsed") or 0)
        if status.get("status") == "completed":
            data = status.get("data")
            cache_path.write_text(json.dumps({"job_id": job_id, "data": data, "creditsUsed": credits}, indent=1))
            return AgentResult(status="completed", data=data, credits_used=credits, job_id=job_id, request=payload)

        partial = status.get("partial") if status.get("partialSchemaValid") else None
        reason = status.get("stopReason") or status.get("error") or "failed"
        return AgentResult(status="failed", data=partial, partial=partial is not None, credits_used=credits,
                           job_id=job_id, error=reason, request=payload)

    def remaining_credits(self) -> float | None:
        """Account balance from GET /v2/team/credit-usage, or None if it cannot be read."""
        if not self.available:
            return None
        try:
            resp = requests.get(f"{API}/team/credit-usage", headers=self._headers(), timeout=20)
            resp.raise_for_status()
            return float(resp.json()["data"]["remainingCredits"])
        except (requests.RequestException, KeyError, TypeError, ValueError):
            return None

    def _post(self, payload: dict) -> dict:
        for attempt in range(4):
            resp = requests.post(f"{API}/agent", headers=self._headers(), json=payload, timeout=60)
            if resp.status_code == 429:
                time.sleep(5 * (attempt + 1))
                continue
            if resp.status_code >= 400:
                raise requests.HTTPError(f"{resp.status_code}: {resp.text[:300]}", response=resp)
            return resp.json()
        raise requests.HTTPError("rate limited (429) four times")
