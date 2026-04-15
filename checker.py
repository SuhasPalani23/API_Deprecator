"""Catalog checks: live-listing match (primary) + endpoint probes (secondary).

Strategy
--------
Anthropic, Google, OpenAI all expose a model listing endpoint. We fetch it
once per provider then **fuzzy-match** each catalog name (token-set,
date-suffix-tolerant, alias-tolerant) against the live ids. A match means
the model is real even if the catalog name is a shortened alias like
'claude-4.5-sonnet' vs the canonical 'claude-sonnet-4-5-20250929' or
'gemini-1.5-pro' vs 'gemini-1.5-pro-002'.

For OpenAI specifically we still probe the appropriate endpoint when the
listing fuzzy-match fails, because OpenAI keeps some legacy/image/audio
ids in the listing that admins may want verified.

Perplexity has no listing — we always probe.

Verdicts only:
  - active      live id found OR probe confirmed
  - deprecated  no fuzzy match AND probe says not_found / 404 / "deprecated"
  - unreachable auth/network/key issues
"""

from __future__ import annotations

import logging
import os
import re
from typing import Iterable

import requests

from db import log_run, models_for_provider, update_model_status
from validators import fetch_provider_deprecations

log = logging.getLogger(__name__)

TIMEOUT = 25


# ============================================================
# token-set matching with version-suffix tolerance
# ============================================================

VERSION_TOKENS = {"latest", "stable"}  # word tokens that are version markers


def _tokens(s: str) -> set[str]:
    """Lowercase alphanumeric tokens. Long pure-digit runs (>=4 chars)
    are version/date suffixes — drop them."""
    out = set()
    for t in re.split(r"[^a-z0-9]+", s.lower()):
        if not t:
            continue
        if t.isdigit() and len(t) >= 4:  # 0125, 002, 20241022, etc.
            continue
        out.add(t)
    return out


def fuzzy_find(catalog_name: str, live_ids: Iterable[str]) -> str:
    """Return the live id that matches the catalog name, or '' if none.

    Match rule: catalog tokens must be a subset of live tokens, and any
    extra tokens in the live id must be either pure-digit version markers
    or words like 'latest'/'stable'. This catches:
      claude-4.5-sonnet      <- claude-sonnet-4-5-20250929
      gemini-1.5-pro         <- gemini-1.5-pro-002
      gpt-3.5-turbo          <- gpt-3.5-turbo-0125
    But NOT:
      gpt-5                  X gpt-5-mini   (mini isn't a version token)
    """
    cat = _tokens(catalog_name)
    if not cat:
        return ""
    for live in live_ids:
        lt = _tokens(live)
        if not cat.issubset(lt):
            continue
        extras = lt - cat
        if all(t.isdigit() or t in VERSION_TOKENS for t in extras):
            return live
    return ""


# ============================================================
# error classification (used when we have to probe)
# ============================================================

def classify_probe(err_msg: str, status_code: int = 0) -> tuple[str, str]:
    m = (err_msg or "").lower()
    if "deprecat" in m:
        return "deprecated", err_msg[:200]
    if any(p in m for p in ("not a chat model", "only supported in", "did you mean to use",
                             "use v1/", "is not supported in")):
        return "active", "exists on different endpoint"
    if "must be verified" in m or "verify organization" in m:
        return "unreachable", "org verification required"
    busy = ("rate limit", "too many requests", "capacity", "overload",
            "try again", "busy", "quota", "insufficient_quota")
    if any(p in m for p in busy):
        return "active", "rate/capacity"
    if status_code in (429, 503, 529):
        return "active", f"HTTP {status_code} (busy)"
    not_found = ("model_not_found", "not_found_error", "does not exist",
                 "no such model", "invalid model", "unknown model", "model not found")
    if any(p in m for p in not_found):
        return "deprecated", err_msg[:200]
    if status_code == 404:
        return "deprecated", f"HTTP 404"
    if status_code == 401:
        return "unreachable", "HTTP 401 auth"
    if status_code == 403:
        if any(p in m for p in ("access", "permission", "forbidden", "not allowed")):
            return "unreachable", "HTTP 403 access denied"
        return "active", "HTTP 403 (capacity/restriction)"
    if 500 <= status_code < 600:
        return "active", f"HTTP {status_code} server error"
    return "unreachable", err_msg[:200] or f"HTTP {status_code}"


def _err_code(exc: Exception) -> int:
    for attr in ("status_code", "http_status", "code"):
        v = getattr(exc, attr, None)
        if isinstance(v, int):
            return v
    resp = getattr(exc, "response", None)
    if resp is not None and isinstance(getattr(resp, "status_code", None), int):
        return resp.status_code
    m = re.search(r"(?:error code|status|http)\D*(\d{3})", str(exc), re.IGNORECASE)
    return int(m.group(1)) if m else 0


# ============================================================
# live listings — fetched once per check run
# ============================================================

def fetch_openai_listing() -> set[str]:
    key = os.getenv("OPENAI_API_KEY", "")
    if not key:
        raise RuntimeError("OPENAI_API_KEY missing")
    r = requests.get("https://api.openai.com/v1/models",
                     headers={"Authorization": f"Bearer {key}"}, timeout=TIMEOUT)
    r.raise_for_status()
    return {m.get("id", "") for m in r.json().get("data", [])}


def fetch_anthropic_listing() -> set[str]:
    key = os.getenv("ANTHROPIC_API_KEY", "")
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY missing")
    ids: set[str] = set()
    url = "https://api.anthropic.com/v1/models?limit=1000"
    while url:
        r = requests.get(url, headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                         timeout=TIMEOUT)
        r.raise_for_status()
        data = r.json()
        for m in data.get("data", []):
            ids.add(m.get("id", ""))
        url = (f"https://api.anthropic.com/v1/models?limit=1000&after_id={data['last_id']}"
               if data.get("has_more") and data.get("last_id") else None)
    return ids


def fetch_gemini_listing() -> tuple[set[str], set[str]]:
    """Returns (live_ids, deprecated_ids).

    Google's listing includes a `description` field per model. Models that
    are scheduled for shutdown have descriptions that start with or contain
    'Deprecated' (e.g. 'Deprecated: Use gemini-2.5-flash instead.'). We
    capture those into a separate set so the caller can flag matches even
    when the id is still listed.
    """
    key = os.getenv("GEMINI_API_KEY", "")
    if not key:
        raise RuntimeError("GEMINI_API_KEY missing")
    ids: set[str] = set()
    deprecated: set[str] = set()
    page_token = ""
    while True:
        url = f"https://generativelanguage.googleapis.com/v1beta/models?key={key}&pageSize=1000"
        if page_token:
            url += f"&pageToken={page_token}"
        r = requests.get(url, timeout=TIMEOUT)
        r.raise_for_status()
        data = r.json()
        for m in data.get("models", []):
            nm = m.get("name", "")
            mid = nm[7:] if nm.startswith("models/") else nm
            ids.add(mid)
            desc = (m.get("description") or "").lower()
            if "deprecat" in desc or "shut down" in desc or "shutdown" in desc:
                deprecated.add(mid)
        page_token = data.get("nextPageToken", "")
        if not page_token:
            break
    return ids, deprecated


# ============================================================
# OpenAI probe (used as secondary verification when listing miss)
# ============================================================

def _openai_id(name: str) -> str:
    if name == name.lower() and " " not in name and "\u00b7" not in name:
        return name
    s = name.lower().replace("\u00b7", "-")
    s = re.sub(r"\s+", "-", s.strip())
    return re.sub(r"-+", "-", s)


def _openai_client():
    from openai import OpenAI
    return OpenAI(api_key=os.getenv("OPENAI_API_KEY"))


def probe_openai(name: str, category: str) -> tuple[str, str]:
    api_id = _openai_id(name)
    try:
        c = _openai_client()
        if category == "embedding":
            c.embeddings.create(model=api_id, input="test")
        elif category == "image":
            c.images.generate(model=api_id, prompt="test", n=1, size="1024x1024")
        elif category == "moderation":
            c.moderations.create(model=api_id, input="test")
        elif category == "audio":
            c.audio.speech.create(model=api_id, input="a", voice="alloy", response_format="mp3")
        else:
            c.chat.completions.create(
                model=api_id,
                messages=[{"role": "user", "content": "ping"}],
                max_completion_tokens=1,
            )
        return "active", f"{category} probe 200"
    except Exception as e:
        return classify_probe(str(e), _err_code(e))


# ============================================================
# Perplexity probe
# ============================================================

def probe_perplexity(name: str) -> tuple[str, str]:
    try:
        from openai import OpenAI
        client = OpenAI(api_key=os.getenv("PERPLEXITY_API_KEY"),
                        base_url="https://api.perplexity.ai")
        client.chat.completions.create(
            model=name, messages=[{"role": "user", "content": "ping"}], max_tokens=1,
        )
        return "active", "chat 200"
    except Exception as e:
        return classify_probe(str(e), _err_code(e))


# ============================================================
# per-provider orchestrators
# ============================================================

def _check_openai(cataloged: list[dict], result: dict) -> None:
    if not os.getenv("OPENAI_API_KEY"):
        for m in cataloged:
            update_model_status(m["id"], "unreachable", "OPENAI_API_KEY missing")
            result["unreachable"].append(m["name"])
        return
    try:
        live = fetch_openai_listing()
    except Exception as e:
        live = None
        log.warning("OpenAI listing failed: %s", e)

    docs_status = fetch_provider_deprecations("openai")  # {api_id: status}
    docs_ids = list(docs_status.keys())
    log.info("OpenAI listing: %d, docs entries: %d",
             len(live) if live else 0, len(docs_status))

    for m in cataloged:
        name, category = m["name"], m.get("category", "model")
        api_id = _openai_id(name)

        # 1. doc-page deprecation override (highest priority).
        doc_match = fuzzy_find(api_id, docs_ids) if docs_ids else ""
        doc_state = docs_status.get(doc_match, "")
        if doc_state in ("deprecated", "retired"):
            update_model_status(m["id"], "deprecated",
                                f"docs: {doc_match} ({doc_state})")
            result["deprecated"].append(name)
            log.info("openai/%s [%s] -> deprecated (docs: %s = %s)",
                     name, category, doc_match, doc_state)
            continue
        if doc_state == "active":
            update_model_status(m["id"], "active",
                                f"docs: {doc_match} (active)")
            result["active"].append(name)
            log.info("openai/%s [%s] -> active (docs: %s)",
                     name, category, doc_match)
            continue

        # 2. listing fuzzy match
        if live is not None:
            matched = fuzzy_find(api_id, live)
            if matched:
                update_model_status(m["id"], "active", f"listing: {matched}")
                result["active"].append(name)
                log.info("openai/%s [%s] -> active (listing: %s)", name, category, matched)
                continue

        # 3. probe to disambiguate (alias may not be in listing)
        status, note = probe_openai(name, category)
        update_model_status(m["id"], status, note)
        result[status].append(name)
        log.info("openai/%s [%s] -> %s (%s)", name, category, status, note)


def _check_anthropic(cataloged: list[dict], result: dict) -> None:
    if not os.getenv("ANTHROPIC_API_KEY"):
        for m in cataloged:
            update_model_status(m["id"], "unreachable", "ANTHROPIC_API_KEY missing")
            result["unreachable"].append(m["name"])
        return
    try:
        live = fetch_anthropic_listing()
    except Exception as e:
        for m in cataloged:
            update_model_status(m["id"], "unreachable", f"listing failed: {e}")
            result["unreachable"].append(m["name"])
        return

    docs_status = fetch_provider_deprecations("claude")  # {api_id: status}
    log.info("Anthropic listing: %d, docs entries: %d", len(live), len(docs_status))
    docs_ids = list(docs_status.keys())

    for m in cataloged:
        name = m["name"]
        doc_match = fuzzy_find(name, docs_ids) if docs_ids else ""
        doc_state = docs_status.get(doc_match, "")

        if doc_state in ("deprecated", "retired"):
            update_model_status(m["id"], "deprecated",
                                f"docs: {doc_match} ({doc_state})")
            result["deprecated"].append(name)
            log.info("claude/%s -> deprecated (docs: %s = %s)", name, doc_match, doc_state)
            continue
        if doc_state == "active":
            update_model_status(m["id"], "active", f"docs: {doc_match} (active)")
            result["active"].append(name)
            log.info("claude/%s -> active (docs: %s)", name, doc_match)
            continue
        matched = fuzzy_find(name, live)
        if matched:
            update_model_status(m["id"], "active", f"listing: {matched}")
            result["active"].append(name)
            log.info("claude/%s -> active (listing: %s)", name, matched)
        else:
            update_model_status(m["id"], "deprecated", "not in live listing")
            result["deprecated"].append(name)
            log.info("claude/%s -> deprecated (not in listing)", name)


def _check_gemini(cataloged: list[dict], result: dict) -> None:
    if not os.getenv("GEMINI_API_KEY"):
        for m in cataloged:
            update_model_status(m["id"], "unreachable", "GEMINI_API_KEY missing")
            result["unreachable"].append(m["name"])
        return
    try:
        live, deprecated_ids = fetch_gemini_listing()
    except Exception as e:
        for m in cataloged:
            update_model_status(m["id"], "unreachable", f"listing failed: {e}")
            result["unreachable"].append(m["name"])
        return

    docs_status = fetch_provider_deprecations("google")
    docs_ids = list(docs_status.keys())
    log.info("Gemini listing: %d, description-deprecated: %d, docs entries: %d",
             len(live), len(deprecated_ids), len(docs_status))

    for m in cataloged:
        name = m["name"]
        doc_match = fuzzy_find(name, docs_ids) if docs_ids else ""
        doc_state = docs_status.get(doc_match, "")

        # 1. docs says deprecated/retired -> deprecated (highest priority)
        if doc_state in ("deprecated", "retired"):
            update_model_status(m["id"], "deprecated",
                                f"docs: {doc_match} ({doc_state})")
            result["deprecated"].append(name)
            log.info("google/%s -> deprecated (docs: %s = %s)", name, doc_match, doc_state)
            continue

        # 2. docs says active -> active (overrides listing absence; some
        #    Lyria/Veo/preview models live on endpoints not in /v1beta/models)
        if doc_state == "active":
            update_model_status(m["id"], "active", f"docs: {doc_match} (active)")
            result["active"].append(name)
            log.info("google/%s -> active (docs: %s)", name, doc_match)
            continue

        # 3. fall back to listing
        matched = fuzzy_find(name, live)
        if not matched:
            update_model_status(m["id"], "deprecated", "not in live listing")
            result["deprecated"].append(name)
            log.info("google/%s -> deprecated (not in listing)", name)
            continue
        if matched in deprecated_ids:
            update_model_status(m["id"], "deprecated",
                                f"listing: {matched} (description marks deprecated)")
            result["deprecated"].append(name)
            log.info("google/%s -> deprecated (description: %s)", name, matched)
        else:
            update_model_status(m["id"], "active", f"listing: {matched}")
            result["active"].append(name)
            log.info("google/%s -> active (listing: %s)", name, matched)


def _check_perplexity(cataloged: list[dict], result: dict) -> None:
    if not os.getenv("PERPLEXITY_API_KEY"):
        for m in cataloged:
            update_model_status(m["id"], "unreachable", "PERPLEXITY_API_KEY missing")
            result["unreachable"].append(m["name"])
        return

    docs_status = fetch_provider_deprecations("perplexity")
    docs_ids = list(docs_status.keys())
    log.info("Perplexity docs entries: %d", len(docs_status))

    for m in cataloged:
        name = m["name"]
        # 1. doc-page override
        doc_match = fuzzy_find(name, docs_ids) if docs_ids else ""
        doc_state = docs_status.get(doc_match, "")
        if doc_state in ("deprecated", "retired"):
            update_model_status(m["id"], "deprecated",
                                f"docs: {doc_match} ({doc_state})")
            result["deprecated"].append(name)
            log.info("perplexity/%s -> deprecated (docs: %s = %s)", name, doc_match, doc_state)
            continue
        # 2. live probe
        status, note = probe_perplexity(name)
        update_model_status(m["id"], status, note)
        result[status].append(name)
        log.info("perplexity/%s -> %s (%s)", name, status, note)


# ============================================================
# dispatcher
# ============================================================

PROVIDERS = {
    "openai": _check_openai,
    "claude": _check_anthropic,
    "google": _check_gemini,
    "perplexity": _check_perplexity,
}


def check_provider(provider: str) -> dict:
    cataloged = models_for_provider(provider)
    result = {"provider": provider, "active": [], "deprecated": [], "unreachable": []}
    handler = PROVIDERS.get(provider)
    if handler is None:
        log_run(provider, "no handler")
        return result
    handler(cataloged, result)
    summary = (f"active={len(result['active'])} "
               f"deprecated={len(result['deprecated'])} "
               f"unreachable={len(result['unreachable'])}")
    log_run(provider, summary)
    return result


def check_all() -> list[dict]:
    return [check_provider(p) for p in PROVIDERS]
