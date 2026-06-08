#!/usr/bin/env python3
"""Combine all per-site results in .tmp/raw/*.json into deliverables:
  - company-data.json : full structured records (contact + profile + metadata)
  - company-data.csv  : flattened one-row-per-company view for spreadsheets

Raw markdown stays in .tmp/raw/ and is referenced by path, not inlined into the CSV.

Usage:
    python tools/aggregate_results.py
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

from _common import ROOT, TMP, read_json, write_json

RAW_DIR = TMP / "raw"

CSV_COLUMNS = [
    "name", "website", "ok", "error",
    "emails", "phones", "headquarters_address", "headquarters_city", "headquarters_country",
    "description", "founded", "num_properties", "num_rooms", "parent_company",
    "brands", "regions_served", "leadership", "awards", "careers_url",
    "social_links", "source_file",
]


def join(value) -> str:
    """Flatten lists/dicts into a single CSV cell."""
    if value is None:
        return ""
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                parts.append(" - ".join(str(v) for v in item.values() if v))
            else:
                parts.append(str(item))
        return "; ".join(p for p in parts if p)
    return str(value)


def main() -> int:
    if not RAW_DIR.exists():
        print(f"No raw results at {RAW_DIR}. Run scrape_single_site.py first.", file=sys.stderr)
        return 1

    files = sorted(RAW_DIR.glob("*.json"))
    if not files:
        print(f"No *.json files in {RAW_DIR}.", file=sys.stderr)
        return 1

    records, rows = [], []
    ok_count = 0
    for f in files:
        rec = read_json(f)
        records.append(rec)
        if rec.get("ok"):
            ok_count += 1
        ext = rec.get("extracted") or {}
        rows.append({
            "name": rec.get("name", ""),
            "website": rec.get("website", ""),
            "ok": rec.get("ok", False),
            "error": rec.get("error", ""),
            "emails": join(ext.get("emails")),
            "phones": join(ext.get("phones")),
            "headquarters_address": ext.get("headquarters_address", ""),
            "headquarters_city": ext.get("headquarters_city", ""),
            "headquarters_country": ext.get("headquarters_country", ""),
            "description": ext.get("description", ""),
            "founded": ext.get("founded", ""),
            "num_properties": ext.get("num_properties", ""),
            "num_rooms": ext.get("num_rooms", ""),
            "parent_company": ext.get("parent_company", ""),
            "brands": join(ext.get("brands")),
            "regions_served": join(ext.get("regions_served")),
            "leadership": join(ext.get("leadership")),
            "awards": join(ext.get("awards")),
            "careers_url": ext.get("careers_url", ""),
            "social_links": join(ext.get("social_links")),
            # Full raw record (extracted data + source pages/content) lives in this file.
            "source_file": str(f.relative_to(ROOT)),
        })

    # Include companies whose input website was null — they were never scraped, but the deliverable
    # should still be a complete 1:1 with the target list. Flag them rather than silently dropping.
    scraped_names = {rec.get("name") for rec in records}
    null_count = 0
    try:
        targets = read_json(ROOT / "target-company-websites.json")
    except Exception:
        targets = []
    for c in targets:
        if c.get("name") in scraped_names:
            continue
        if not c.get("website"):
            null_count += 1
            records.append({"name": c["name"], "website": None, "ok": False,
                            "error": "no website in input (skipped)"})
            rows.append({col: "" for col in CSV_COLUMNS} | {
                "name": c["name"], "website": "", "ok": False,
                "error": "no website in input (skipped)", "source_file": "",
            })

    json_out = write_json(ROOT / "company-data.json", records)

    csv_out = ROOT / "company-data.csv"
    with open(csv_out, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    print(f"Aggregated {len(records)} records ({ok_count} ok, "
          f"{len(records) - ok_count - null_count} failed, {null_count} null-site)")
    print(f"  -> {json_out}")
    print(f"  -> {csv_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
