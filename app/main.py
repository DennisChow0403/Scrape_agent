from html import escape

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from app.services.scraper import fetch_webpage
from app.services.parser import extract_text
from app.services.llm import summarize_text

app = FastAPI(title="PG Agent Demo", version="0.1.0")


def _render_homepage(url: str = "", action: str = "scrape", result: str = "") -> str:
    safe_url = escape(url, quote=True)
    safe_result = escape(result)
    page_title = "Scraped Text Preview" if action == "scrape" else "Summary"
    button_scrape_class = "active" if action == "scrape" else ""
    button_summarize_class = "active" if action == "summarize" else ""
    result_block = ""

    if result:
        result_block = f"""
        <section class="card">
          <div class="card-header">
            <h2>{page_title}</h2>
          </div>
          <pre>{safe_result}</pre>
        </section>
        """

    return f"""
    <!DOCTYPE html>
    <html lang="en">
      <head>
        <meta charset="UTF-8" />
        <meta name="viewport" content="width=device-width, initial-scale=1.0" />
        <title>PG Agent Demo</title>
        <style>
          :root {{
            --bg: #f3efe6;
            --panel: #fffdf8;
            --ink: #1d2a38;
            --muted: #5f6b76;
            --accent: #c9622a;
            --accent-2: #17494d;
            --border: #d8ccb9;
          }}

          * {{
            box-sizing: border-box;
          }}

          body {{
            margin: 0;
            font-family: Georgia, "Times New Roman", serif;
            color: var(--ink);
            background:
              radial-gradient(circle at top left, rgba(201, 98, 42, 0.18), transparent 30%),
              linear-gradient(135deg, #f7f1e7 0%, #e8efe9 100%);
            min-height: 100vh;
          }}

          main {{
            max-width: 900px;
            margin: 0 auto;
            padding: 48px 20px 64px;
          }}

          .hero {{
            margin-bottom: 24px;
          }}

          h1 {{
            margin: 0 0 10px;
            font-size: clamp(2.2rem, 5vw, 4rem);
            line-height: 0.95;
          }}

          .hero p {{
            margin: 0;
            max-width: 700px;
            color: var(--muted);
            font-size: 1.05rem;
          }}

          .card {{
            background: rgba(255, 253, 248, 0.92);
            border: 1px solid var(--border);
            border-radius: 20px;
            padding: 20px;
            box-shadow: 0 20px 50px rgba(29, 42, 56, 0.08);
            backdrop-filter: blur(8px);
          }}

          form {{
            display: grid;
            gap: 16px;
          }}

          label {{
            font-size: 0.9rem;
            letter-spacing: 0.08em;
            text-transform: uppercase;
            color: var(--muted);
          }}

          input[type="url"] {{
            width: 100%;
            padding: 14px 16px;
            border-radius: 14px;
            border: 1px solid var(--border);
            font-size: 1rem;
            color: var(--ink);
            background: #fff;
          }}

          .actions {{
            display: flex;
            gap: 12px;
            flex-wrap: wrap;
          }}

          button {{
            border: 0;
            border-radius: 999px;
            padding: 12px 18px;
            font-size: 0.95rem;
            cursor: pointer;
            color: #fff;
            background: var(--accent-2);
          }}

          button.active {{
            background: var(--accent);
          }}

          .hint {{
            color: var(--muted);
            font-size: 0.95rem;
          }}

          .card-header {{
            display: flex;
            align-items: baseline;
            justify-content: space-between;
            gap: 16px;
            margin-bottom: 12px;
          }}

          h2 {{
            margin: 0;
            font-size: 1.3rem;
          }}

          pre {{
            margin: 0;
            white-space: pre-wrap;
            word-break: break-word;
            line-height: 1.5;
            font-size: 0.98rem;
          }}

          .links {{
            margin-top: 18px;
            display: flex;
            gap: 16px;
            flex-wrap: wrap;
          }}

          .links a {{
            color: var(--accent-2);
          }}
        </style>
      </head>
      <body>
        <main>
          <section class="hero">
            <h1>Web Scraper<br/>Workbench</h1>
            <p>Paste a URL, then choose whether you want the first chunk of extracted page text or an LLM summary.</p>
          </section>

          <section class="card">
            <form method="get" action="/">
              <div>
                <label for="url">Target URL</label>
                <input
                  id="url"
                  name="url"
                  type="url"
                  placeholder="https://en.wikipedia.org/wiki/Apple_Inc."
                  value="{safe_url}"
                  required
                />
              </div>
              <div class="actions">
                <button class="{button_scrape_class}" type="submit" name="action" value="scrape">Scrape</button>
                <button class="{button_summarize_class}" type="submit" name="action" value="summarize">Summarize</button>
              </div>
              <div class="hint">JSON APIs remain available at <code>/scrape</code> and <code>/summarize</code>.</div>
            </form>
            <div class="links">
              <a href="/health">Health</a>
              <a href="/scrape?url=https://example.com">Sample scrape JSON</a>
              <a href="/summarize?url=https://example.com">Sample summarize JSON</a>
            </div>
          </section>

          {result_block}
        </main>
      </body>
    </html>
    """


@app.get("/", response_class=HTMLResponse)
def home(url: str = "", action: str = "scrape"):
    if not url:
        return _render_homepage()

    html = fetch_webpage(url)
    text = extract_text(html)

    if action == "summarize":
        result = summarize_text(text)
    else:
        result = text[:3000]
        action = "scrape"

    return _render_homepage(url=url, action=action, result=result)


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.get("/scrape")
def scrape(url: str):
    html = fetch_webpage(url)
    text = extract_text(html)
    return {
        "url": url,
        "text_preview": text[:1000]
    }


@app.get("/summarize")
def summarize(url: str):
    html = fetch_webpage(url)
    text = extract_text(html)
    summary = summarize_text(text)
    return {
        "url": url,
        "summary": summary
    }
