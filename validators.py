"""LLM-driven extraction of model deprecation status from provider docs.

Some providers (Anthropic, OpenAI) publish their deprecation timelines as
public docs but don't expose them via API. This module fetches the doc
page and asks an LLM to extract a structured {model_id: status} mapping.

No hardcoded model names — only the doc URLs are configured. The LLM
re-reads the page on every check run, so the mapping always reflects
the latest published deprecations.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Optional

import requests

log = logging.getLogger(__name__)

# Only the doc URLs are configured. Model statuses come from the LLM.
# Each provider may have multiple URLs — we try them in order until one
# succeeds. Useful when a primary docs page is blocked by Cloudflare.
DEPRECATION_DOCS = {
    "claude": [
        "https://docs.anthropic.com/en/docs/about-claude/model-deprecations",
    ],
    "openai": [
        # OpenAI's platform docs are SPA / Cloudflare-protected, but a few
        # alternate sources work with browser-like headers.
        "https://platform.openai.com/docs/deprecations",
        "https://platform.openai.com/docs/models",
        "https://openai.com/api/pricing",
    ],
    "google": [
        "https://ai.google.dev/gemini-api/docs/deprecations",
        "https://ai.google.dev/gemini-api/docs/models",
    ],
    "perplexity": [
        "https://docs.perplexity.ai/docs/sonar/models",
        "https://docs.perplexity.ai/getting-started/models",
    ],
}

BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36"),
    "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/avif,image/webp,*/*;q=0.8"),
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
}

EXTRACTION_PROMPT = """You are reading a provider's model-deprecation docs page.

Extract every concrete API model id mentioned along with its current status.

Status values:
  - "active"     currently usable, no deprecation announced
  - "deprecated" deprecation announced but not yet retired
  - "retired"    past retirement date / no longer usable

Use the EXACT API id string (e.g. "claude-opus-4-1-20250805", "gpt-4-turbo-preview").
Skip marketing names ("Claude Opus 4.6"), recommended-replacement entries that
are themselves active, and any non-id text.

Return ONLY this JSON shape (no prose):
{{
  "models": [
    {{"id": "...", "status": "active|deprecated|retired"}}
  ]
}}

PAGE CONTENT:
---
{content}
---
"""


def _strip_html(html: str) -> str:
    """Cheap HTML→text — keeps content readable for the LLM."""
    import re
    text = re.sub(r"<script.*?</script>", "", html, flags=re.S | re.I)
    text = re.sub(r"<style.*?</style>", "", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _fetch_all_working(urls: list[str]) -> Optional[str]:
    """Concatenate stripped text from every URL that responds 200.

    Combining multiple sources matters when one page lists deprecations
    and another lists current models — together they tell the full story.
    """
    chunks: list[str] = []
    for url in urls:
        try:
            r = requests.get(url, timeout=20, headers=BROWSER_HEADERS)
            if r.status_code == 200 and r.text:
                txt = _strip_html(r.text)
                log.info("validators: fetched %s (%d chars)", url, len(txt))
                chunks.append(f"--- SOURCE: {url} ---\n{txt}")
            else:
                log.info("validators: %s returned HTTP %d", url, r.status_code)
        except Exception as e:
            log.info("validators: error fetching %s: %s", url, e)
    if not chunks:
        return None
    combined = "\n\n".join(chunks)
    return combined[:160000]  # cap context length sent to the LLM


def fetch_provider_deprecations(provider: str) -> dict[str, str]:
    """Return {api_id: 'active'|'deprecated'|'retired'} or {} on failure."""
    urls = DEPRECATION_DOCS.get(provider) or []
    if not urls:
        return {}
    if not os.getenv("OPENAI_API_KEY"):
        log.info("validators: OPENAI_API_KEY missing — skipping for %s", provider)
        return {}

    text = _fetch_all_working(urls if isinstance(urls, list) else [urls])
    if not text:
        log.warning("validators: all doc URLs failed for %s", provider)
        return {}

    try:
        from openai import OpenAI
        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
        resp = client.chat.completions.create(
            model=os.getenv("VALIDATOR_LLM", "gpt-4o-mini"),
            messages=[
                {"role": "system",
                 "content": "You extract structured data from documentation. Return valid JSON."},
                {"role": "user", "content": EXTRACTION_PROMPT.format(content=text)},
            ],
            response_format={"type": "json_object"},
        )
        data = json.loads(resp.choices[0].message.content or "{}")
        out = {}
        for m in data.get("models", []):
            mid = (m.get("id") or "").strip()
            status = (m.get("status") or "").strip().lower()
            if mid and status in ("active", "deprecated", "retired"):
                out[mid] = status
        log.info("validators: %s docs returned %d entries (%d non-active)",
                 provider, len(out), sum(1 for s in out.values() if s != "active"))
        return out
    except Exception as e:
        log.warning("validators: LLM extraction failed for %s: %s", provider, e)
        return {}
