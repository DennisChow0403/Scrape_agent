import os

from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

DEFAULT_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")


def _fallback_summary(text: str, max_chars: int = 500) -> str:
    cleaned = " ".join(text.split())
    if not cleaned:
        return "No text available to summarize."
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars].rsplit(" ", 1)[0] + "..."


def summarize_text(text: str) -> str:
    if not text or text.startswith("Error fetching page:"):
        return text or "No text available to summarize."

    api_key = os.getenv("OPENAPI_KEY")
    if not api_key:
        return _fallback_summary(text)

    client = OpenAI(api_key=api_key)
    response = client.responses.create(
        model=DEFAULT_MODEL,
        input=(
            "You are an assistant that summarizes web pages for an internal business demo.\n\n"
            "Please do three things:\n"
            "1. Give a 3-5 bullet summary\n"
            "2. Extract any useful facts or names\n"
            "3. Add one sentence on why this page might matter\n\n"
            f"Web page text:\n{text[:12000]}"
        ),
    )
    return response.output_text.strip() or _fallback_summary(text)
