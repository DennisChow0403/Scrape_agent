import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def fetch_webpage(url: str) -> str:
    try:
        response = requests.get(
            url,
            headers=HEADERS,
            timeout=10,
            verify=False,
        )
        response.raise_for_status()
        return response.text
    except Exception as e:
        return f"Error fetching page: {str(e)}"