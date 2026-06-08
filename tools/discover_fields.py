#!/usr/bin/env python3
"""Schema-discovery pass: run prompt-led (schema-less) Firecrawl /extract on a small, varied
sample of companies to learn what fields these hospitality sites actually expose. Saves each
result to .tmp/discovery/<slug>.json and prints how often each top-level field appears across
the sample, so we can design a final schema from evidence.

Usage:
    python tools/discover_fields.py                      # default varied 8-company sample
    python tools/discover_fields.py --only "Accor,Kasa"  # specific companies by name
    python tools/discover_fields.py --concurrency 4
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

from _common import ROOT, TMP, read_json, require_env, write_json
from scrape_single_site import glob_for, normalize_sources, poll_extract, slugify, submit_extract

INPUT = ROOT / "target-company-websites.json"
OUT_DIR = TMP / "discovery"

# Deliberately varied: mega consumer brand, large mgmt co, global group, boutique, tech-forward
# short-stay, resort/entertainment, budget chain, and an international (India) operator.
DEFAULT_SAMPLE = [
    "Wyndham Hotels & Resorts",
    "Crescent Hotels & Resorts",
    "Accor",
    "Firmdale Hotels PLC",
    "Kasa",
    "Great Wolf Resorts",
    "My Place Hotels of America",
    "ITC Hotels",
]


def discover_one(company: dict, api_key: str, max_wait: int) -> dict:
    name, url = company["name"], company["website"]
    result = {"name": name, "website": url, "ok": False}
    try:
        job_id = submit_extract([glob_for(url)], api_key, discover=True)
        body = poll_extract(job_id, api_key, max_wait=max_wait)
        result.update(ok=True, extracted=body.get("data", {}), sources=normalize_sources(body.get("sources")))
    except Exception as e:  # noqa: BLE001
        result["error"] = str(e)
    write_json(OUT_DIR / f"{slugify(name)}.json", result)
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description="Schema-discovery extract over a varied sample.")
    ap.add_argument("--only", default="", help="comma-separated company names (overrides default sample)")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--max-wait", type=int, default=300)
    args = ap.parse_args()

    api_key = require_env("FIRECRAWL_API_KEY")
    companies = read_json(INPUT)
    by_name = {c["name"]: c for c in companies}

    wanted = [n.strip() for n in args.only.split(",") if n.strip()] if args.only else DEFAULT_SAMPLE
    sample, missing = [], []
    for n in wanted:
        c = by_name.get(n)
        if c and c.get("website"):
            sample.append(c)
        else:
            missing.append(n)
    if missing:
        print(f"Skipping (not found or null site): {', '.join(missing)}", file=sys.stderr)
    if not sample:
        print("No valid companies in the sample.", file=sys.stderr)
        return 1

    print(f"Discovery on {len(sample)} companies (concurrency {args.concurrency})…")
    results = []
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        futures = {pool.submit(discover_one, c, api_key, args.max_wait): c for c in sample}
        for fut in as_completed(futures):
            rec = fut.result()
            results.append(rec)
            tag = "ok " if rec["ok"] else "ERR"
            print(f"  {tag} {rec['name']}" + ("" if rec["ok"] else f" — {rec.get('error','')[:80]}"))

    # Tally top-level fields across all successful results.
    field_counts: Counter = Counter()
    ok_results = [r for r in results if r["ok"] and isinstance(r.get("extracted"), dict)]
    for r in ok_results:
        for key in r["extracted"].keys():
            field_counts[key] += 1

    print(f"\n=== Field frequency across {len(ok_results)} successful samples ===")
    for field, count in field_counts.most_common():
        print(f"  {count}/{len(ok_results)}  {field}")
    print(f"\nPer-company JSON saved in {OUT_DIR.relative_to(ROOT)}/. "
          "Review these to design the final schema.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
