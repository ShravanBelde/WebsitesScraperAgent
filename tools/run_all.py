#!/usr/bin/env python3
"""Resumable batch runner: extract contact + profile data for every company in
target-company-websites.json, using a small concurrency pool of Firecrawl /extract jobs.

Resumable: skips null-website records and any company whose .tmp/raw/<slug>.json already
exists and is ok. Re-running only fills gaps and retries previous failures, so an interrupted
run (or a partial-credit run) is cheap to resume.

Usage:
    python tools/run_all.py                      # all companies, concurrency 4
    python tools/run_all.py --concurrency 6
    python tools/run_all.py --limit 10           # first 10 eligible (sampling)
    python tools/run_all.py --retry-failed       # also re-run records previously marked failed
"""
from __future__ import annotations

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

from _common import ROOT, TMP, read_json, require_env, write_json
from scrape_single_site import (
    OutOfCreditsError, normalize_sources, poll_extract, select_target_urls, slugify, submit_extract,
)

INPUT = ROOT / "target-company-websites.json"
RAW_DIR = TMP / "raw"


def already_done(slug: str, retry_failed: bool) -> bool:
    f = RAW_DIR / f"{slug}.json"
    if not f.exists():
        return False
    try:
        rec = read_json(f)
    except Exception:
        return False
    if rec.get("ok"):
        return True
    return not retry_failed  # failed record: done unless we're retrying failures


def scrape_one(company: dict, api_key: str, max_wait: int, max_pages: int) -> dict:
    name, url = company["name"], company["website"]
    result = {"name": name, "website": url, "ok": False}
    try:
        urls = select_target_urls(url, api_key, max_pages=max_pages)
        job_id = submit_extract(urls, api_key)
        body = poll_extract(job_id, api_key, max_wait=max_wait)
        result.update(ok=True, pages=urls, extracted=body.get("data", {}),
                      sources=normalize_sources(body.get("sources")))
    except OutOfCreditsError:
        # Don't persist a failure record — leave the company eligible for a clean resume
        # once credits are topped up. Signal the runner to stop.
        result["out_of_credits"] = True
        return result
    except Exception as e:  # noqa: BLE001
        result["error"] = str(e)
    write_json(RAW_DIR / f"{slugify(name)}.json", result)
    return result


def fetch_balance(api_key: str) -> tuple:
    """Return (remaining_credits, remaining_tokens) from Firecrawl. Free calls. -1 on error."""
    h = {"Authorization": f"Bearer {api_key}"}
    try:
        c = requests.get("https://api.firecrawl.dev/v2/team/credit-usage", headers=h, timeout=30).json()
        t = requests.get("https://api.firecrawl.dev/v2/team/token-usage", headers=h, timeout=30).json()
        return c["data"]["remainingCredits"], t["data"]["remainingTokens"]
    except Exception:  # noqa: BLE001
        return -1, -1


def main() -> int:
    ap = argparse.ArgumentParser(description="Batch-extract all company sites (budget-guarded).")
    ap.add_argument("--concurrency", type=int, default=2)
    ap.add_argument("--limit", type=int, default=0, help="cap eligible companies (0 = no cap)")
    ap.add_argument("--max-pages", type=int, default=3, help="max pages fed to /extract per site")
    ap.add_argument("--max-wait", type=int, default=600, help="seconds to wait per extract job")
    ap.add_argument("--reserve-credits", type=int, default=150, help="stop before credits drop below this")
    ap.add_argument("--reserve-tokens", type=int, default=2500, help="stop before tokens drop below this")
    ap.add_argument("--retry-failed", action="store_true", help="re-run records previously marked failed")
    args = ap.parse_args()

    api_key = require_env("FIRECRAWL_API_KEY")
    companies = read_json(INPUT)

    skipped_null = [c["name"] for c in companies if not c.get("website")]
    eligible = [c for c in companies if c.get("website") and not already_done(slugify(c["name"]), args.retry_failed)]
    if args.limit:
        eligible = eligible[: args.limit]

    credits, tokens = fetch_balance(api_key)
    print(f"Budget: {credits} credits, {tokens} tokens (reserve floors: "
          f"{args.reserve_credits} cr / {args.reserve_tokens} tok)")
    print(f"{len(companies)} companies | {len(skipped_null)} null (skipped) | "
          f"{len(eligible)} to process | concurrency {args.concurrency}, max-pages {args.max_pages}")
    if not eligible:
        print("Nothing to do — all eligible companies already have results.")
        return 0
    if credits != -1 and (credits <= args.reserve_credits or tokens <= args.reserve_tokens):
        print("⚠ Already at/below reserve floor — not starting. Top up credits first.")
        return 1

    ok = failed = 0
    stop_reason = None
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        futures = {pool.submit(scrape_one, c, api_key, args.max_wait, args.max_pages): c for c in eligible}
        for i, fut in enumerate(as_completed(futures), 1):
            rec = fut.result()
            if rec.get("out_of_credits"):
                stop_reason = "out of credits (402)"
                for f in futures:
                    f.cancel()
                continue
            if rec["ok"]:
                ok += 1
                tag = "ok "
            else:
                failed += 1
                tag = "ERR"
            print(f"  [{i}/{len(eligible)}] {tag} {rec['name']}"
                  + ("" if rec["ok"] else f" — {rec.get('error', '')[:80]}"))

            # Live budget guard: re-check balance and stop scheduling new work before exhaustion.
            if not stop_reason:
                credits, tokens = fetch_balance(api_key)
                if credits != -1 and (credits <= args.reserve_credits or tokens <= args.reserve_tokens):
                    stop_reason = f"reserve floor reached ({credits} cr / {tokens} tok)"
                    cancelled = sum(1 for f in futures if f.cancel())
                    print(f"  ⚠ {stop_reason} — cancelled {cancelled} pending; draining in-flight jobs")

    if stop_reason:
        print(f"\n⚠ Stopped early: {stop_reason}. Top up credits, then re-run "
              "`python tools/run_all.py --retry-failed` to resume (completed companies are skipped).")

    end_credits, end_tokens = fetch_balance(api_key)
    print(f"\nDone: {ok} ok, {failed} failed this run. Skipped {len(skipped_null)} null sites.")
    print(f"Balance now: {end_credits} credits, {end_tokens} tokens.")
    print("Next: python tools/aggregate_results.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
