import os

import requests
import urllib3
from dotenv import load_dotenv
from firecrawl import Firecrawl

from app.services.parser import extract_text

load_dotenv()

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

ERROR_PREFIX = "Error fetching page:"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def _fetch_with_firecrawl(url: str, api_key: str) -> str:
    client = Firecrawl(api_key=api_key)
    doc = client.scrape(url, formats=["markdown"], only_main_content=True)
    return doc.markdown or ""


def _fetch_with_requests(url: str) -> str:
    response = requests.get(
        url,
        headers=HEADERS,
        timeout=10,
        verify=False,
    )
    response.raise_for_status()
    return extract_text(response.text)


def fetch_page_text(url: str) -> tuple[str, str]:
    """Return (text, source) for a URL.

    Uses Firecrawl (markdown output, PDFs supported) when FIRECRAWL_API_KEY is set,
    otherwise plain requests + BeautifulSoup. On failure the text starts with
    ERROR_PREFIX so downstream code can detect it.
    """
    api_key = os.getenv("FIRECRAWL_API_KEY")
    source = "firecrawl" if api_key else "requests"
    try:
        if api_key:
            text = _fetch_with_firecrawl(url, api_key)
        else:
            text = _fetch_with_requests(url)
    except Exception as e:
        return f"{ERROR_PREFIX} {e}", source
    return text, source
