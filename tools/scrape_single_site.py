#!/usr/bin/env python3
"""Extract contact + profile data for one company from its WHOLE site in a single logical call,
using Firecrawl's /extract endpoint with a wildcard glob (site.com/*).

Firecrawl crawls the site itself, reads the relevant pages (about, contact, team, …), and returns
one merged structured object matching our schema — no manual page selection or merging needed.
We pass showSources=true so we also keep the source pages/content (raw text) it relied on.

/extract is asynchronous: POST returns a job id, then we poll until it completes.

Usage:
    python tools/scrape_single_site.py --url https://example.com --name "Example Co"
    python tools/scrape_single_site.py --url https://example.com --name "Example Co" --no-save

Exit 0 on success, 1 on failure. Failures are still emitted as a JSON blob so a workflow can
record them and continue.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from urllib.parse import urlparse

import requests

from _common import TMP, require_env, write_json

EXTRACT_URL = "https://api.firecrawl.dev/v2/extract"
MAP_URL = "https://api.firecrawl.dev/v2/map"

# Page categories worth feeding to /extract, highest value first. We take at most ONE page per
# category, capped at MAX_PAGES total — a whole-site glob (site.com/*) costs ~119 credits because
# Firecrawl crawls every page; bounding to a few explicit URLs cuts that ~20x.
PAGE_CATEGORIES = [
    ("contact", {"contact", "contact-us"}),
    ("about", {"about", "about-us", "who-we-are", "our-story", "company"}),
    ("team", {"team", "leadership", "our-team", "management", "people", "executives"}),
    ("brands", {"brands", "our-brands", "portfolio", "properties"}),
]

EXTRACT_PROMPT = (
    "Extract this hospitality company's contact information and company profile from across their "
    "website (check the about, contact, team/leadership, brands, and careers pages). Capture every "
    "email, phone number, the headquarters address, all named leaders/executives, the brands they "
    "operate, the regions/countries they serve, year founded, number of properties and rooms, parent "
    "company, awards, the careers page URL, and social media links. Only use facts present on the "
    "site; leave a field empty if it is not stated. Do not invent any values."
)

EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "emails": {"type": "array", "items": {"type": "string"}},
        "phones": {"type": "array", "items": {"type": "string"}},
        "headquarters_address": {"type": "string"},
        "headquarters_city": {"type": "string"},
        "headquarters_country": {"type": "string"},
        "description": {"type": "string"},
        "founded": {"type": "string"},
        "num_properties": {"type": "string"},
        "num_rooms": {"type": "string"},
        "parent_company": {"type": "string"},
        "brands": {"type": "array", "items": {"type": "string"}},
        "regions_served": {"type": "array", "items": {"type": "string"}},
        "leadership": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "title": {"type": "string"}},
            },
        },
        "awards": {"type": "array", "items": {"type": "string"}},
        "careers_url": {"type": "string"},
        "social_links": {"type": "array", "items": {"type": "string"}},
    },
}


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s or "site"


def glob_for(url: str) -> str:
    """Turn a site URL into a whole-site glob, e.g. https://x.com/about -> https://x.com/*.
    Used only by the (one-off) discovery pass; the bulk path uses bounded explicit URLs."""
    p = urlparse(url)
    scheme = p.scheme or "https"
    return f"{scheme}://{p.netloc}/*"


def _headers(api_key: str) -> dict:
    return {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}


def _best_in_category(keywords: set, urls: list) -> str | None:
    """Pick the best landing page for a category: a URL whose path has a segment in `keywords`,
    preferring the keyword as the LAST segment and the shallowest path (so '/contact' beats
    '/about/our-team/jane-doe')."""
    best, best_score = None, None
    for u in urls:
        segments = [s for s in urlparse(u).path.lower().split("/") if s]
        if not segments:
            continue
        hit = next((i for i, s in enumerate(segments) if s in keywords), None)
        if hit is None:
            continue
        score = (0 if hit == len(segments) - 1 else 1, len(segments))
        if best_score is None or score < best_score:
            best, best_score = u, score
    return best


def select_target_urls(home_url: str, api_key: str, *, max_pages: int = 3) -> list:
    """Map the site and return the homepage + best contact/about/team/brands page (one per
    category), capped at max_pages. Falls back to [home_url] if the map fails. This bounds the
    /extract crawl to a handful of explicit pages instead of the whole site."""
    selected = [home_url]
    seen = {home_url.rstrip("/")}
    try:
        resp = requests.post(MAP_URL, json={"url": home_url, "includeSubdomains": False},
                             headers=_headers(api_key), timeout=60)
        resp.raise_for_status()
        body = resp.json()
    except (requests.RequestException, ValueError) as e:
        print(f"  map failed ({e}); using homepage only", file=sys.stderr)
        return selected

    links = body.get("links") or body.get("data", {}).get("links") or []
    urls = [l["url"] if isinstance(l, dict) else l for l in links]
    for _, keywords in PAGE_CATEGORIES:
        if len(selected) >= max_pages:
            break
        pick = _best_in_category(keywords, urls)
        if pick and pick.rstrip("/") not in seen:
            selected.append(pick)
            seen.add(pick.rstrip("/"))
    return selected


DISCOVERY_PROMPT = (
    "Extract every useful piece of information about this hospitality company that is present on "
    "their website. Include (but do not limit yourself to) contact details, leadership/executives, "
    "company description and history, year founded, number of properties/rooms, brands, regions or "
    "locations served, parent company or ownership, careers/jobs info, awards, and social media "
    "links. Return well-structured JSON with descriptive keys. Only include facts actually present "
    "on the site; do not invent anything."
)


class OutOfCreditsError(RuntimeError):
    """Firecrawl returned 402 — the account is out of credits. Not retryable here."""


def _retry_after(resp, attempt: int) -> float:
    """Honor a Retry-After header if present, else exponential backoff."""
    header = resp.headers.get("Retry-After")
    if header:
        try:
            return float(header)
        except ValueError:
            pass
    return min(60, 5 * (2 ** attempt))


def submit_extract(urls: list, api_key: str, *, discover: bool = False, retries: int = 5) -> str:
    """Submit an /extract job over the given explicit URLs, retrying 429/5xx with backoff (honoring
    Retry-After). Pass a bounded list of pages (from select_target_urls) to control cost — a
    whole-site glob is ~20x more expensive. With discover=True, run schema-less (prompt only).
    Raises OutOfCreditsError on 402 so callers can stop instead of hammering a depleted account."""
    payload = {
        "urls": urls,
        "prompt": DISCOVERY_PROMPT if discover else EXTRACT_PROMPT,
        "showSources": True,
        # Keep footer/header on the pages Firecrawl reads — contact/social info lives there.
        "scrapeOptions": {"onlyMainContent": False},
    }
    if not discover:
        payload["schema"] = EXTRACT_SCHEMA

    last_err = None
    for attempt in range(retries + 1):
        try:
            resp = requests.post(EXTRACT_URL, json=payload, headers=_headers(api_key), timeout=60)
            if resp.status_code == 402:
                raise OutOfCreditsError("Firecrawl 402 Payment Required — account is out of credits.")
            if resp.status_code == 429 or resp.status_code >= 500:
                wait = _retry_after(resp, attempt)
                last_err = f"{resp.status_code} (retry in {wait:.0f}s)"
                if attempt < retries:
                    print(f"  submit {last_err}…", file=sys.stderr)
                    time.sleep(wait)
                    continue
                resp.raise_for_status()
            resp.raise_for_status()
            body = resp.json()
            job_id = body.get("id")
            if not body.get("success", False) or not job_id:
                raise RuntimeError(f"extract submit failed: {body}")
            return job_id
        except (requests.RequestException, ValueError) as e:
            last_err = str(e)
            if attempt < retries:
                time.sleep(_retry_after(getattr(e, "response", None) or requests.Response(), attempt))
    raise RuntimeError(f"extract submit failed after {retries + 1} attempts: {last_err}")


def poll_extract(job_id: str, api_key: str, *, max_wait: int = 300, interval: int = 5) -> dict:
    """Poll GET /extract/{id} until completed/failed or max_wait seconds elapse."""
    url = f"{EXTRACT_URL}/{job_id}"
    waited = 0
    while waited <= max_wait:
        resp = requests.get(url, headers=_headers(api_key), timeout=60)
        if resp.status_code == 429:
            time.sleep(interval)
            waited += interval
            continue
        resp.raise_for_status()
        body = resp.json()
        status = body.get("status")
        if status == "completed":
            return body
        if status in ("failed", "cancelled"):
            raise RuntimeError(f"extract job {status}: {body}")
        time.sleep(interval)
        waited += interval
    raise RuntimeError(f"extract job timed out after {max_wait}s (id={job_id})")


def normalize_sources(sources) -> dict:
    """showSources returns a per-field map of source URLs (and sometimes content). Keep it as-is
    if it's a dict; otherwise wrap so the saved record has a consistent shape."""
    if isinstance(sources, dict):
        return sources
    if isinstance(sources, list):
        return {"_all": sources}
    return {}


def main() -> int:
    ap = argparse.ArgumentParser(description="Extract one company's whole site with Firecrawl /extract.")
    ap.add_argument("--url", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--max-pages", type=int, default=3, help="max pages to feed /extract (incl. homepage)")
    ap.add_argument("--max-wait", type=int, default=600, help="seconds to wait for the async job")
    ap.add_argument("--no-save", action="store_true", help="print to stdout, don't write file")
    args = ap.parse_args()

    result = {"name": args.name, "website": args.url, "ok": False}
    try:
        api_key = require_env("FIRECRAWL_API_KEY")
        urls = select_target_urls(args.url, api_key, max_pages=args.max_pages)
        job_id = submit_extract(urls, api_key)
        body = poll_extract(job_id, api_key, max_wait=args.max_wait)
        result.update(
            ok=True,
            pages=urls,
            extracted=body.get("data", {}),
            sources=normalize_sources(body.get("sources")),
        )
    except Exception as e:  # noqa: BLE001 - report failure as data, don't crash the run
        result["error"] = str(e)

    if args.no_save:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        out = TMP / "raw" / f"{slugify(args.name)}.json"
        write_json(out, result)
        status = "ok" if result["ok"] else f"FAILED: {result.get('error')}"
        print(f"{args.name}: {status} -> {out}")

    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
