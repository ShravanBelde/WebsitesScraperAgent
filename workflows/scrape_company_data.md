# Workflow: Scrape Company Contact + Profile Data

## Objective
For each company in `target-company-websites.json`, scrape its website and produce:
1. **Contact info** — emails, phones, HQ address, leadership, social links
2. **Company profile** — description, # of properties, brands, locations served, founded
3. **Raw page text** — clean markdown of the scraped page (kept in `.tmp/raw/`)

Final deliverables are local files: `company-data.json` and `company-data.csv` in the project root.

## Required Inputs
- `target-company-websites.json` — list of `{name, website}` records (some `website` are `null`).
- `FIRECRAWL_API_KEY` in `.env` — get one at https://firecrawl.dev. **Firecrawl is paid / credit-based.**

## Tools
- `tools/scrape_single_site.py --url <url> --name <name> [--max-pages 3]` — **bounded extract**:
  maps the site, selects the homepage + best contact/about/team page (one per category, capped at
  `--max-pages`), and submits those **explicit URLs** to Firecrawl `/extract` (NOT a whole-site
  glob — see cost note). Returns one merged structured record matching our schema. Async; polls
  until complete. `showSources` records which page each fact came from. Exit 0 = ok, 1 = failed.
- `tools/run_all.py` — **budget-guarded** batch runner. Checks credit/token balance before start and
  after every job; stops before the `--reserve-credits` / `--reserve-tokens` floor. Resumable
  (skips completed; `--retry-failed` re-runs failures). Default `--concurrency 2`, `--max-pages 3`.
- `tools/discover_fields.py` — one-off schema-discovery pass (schema-less extract over a varied
  sample) used to design the schema. Not part of the regular run.
- `tools/aggregate_results.py` — merges all `.tmp/raw/*.json` into `company-data.json` +
  `company-data.csv` (includes null-website companies as flagged rows for a complete 1:1 list).

## Procedure
1. **Preflight**
   - Confirm `FIRECRAWL_API_KEY` is set in `.env`.
   - Load `target-company-websites.json`. Skip records where `website` is `null` (log them as skipped).
2. **Test on ONE company first** (cost control — Firecrawl burns credits per extract).
   - Run the scraper on a single site, inspect `.tmp/raw/<slug>.json`: is `extracted` populated sensibly?
   - If the schema/prompt needs tuning, edit `tools/scrape_single_site.py` and re-test. **Get user sign-off before running all 171.**
3. **Full run** — use `tools/run_all.py` (resumable batch runner).
   - It skips null-website records and any company whose `.tmp/raw/<slug>.json` already exists and is `ok`,
     so a re-run only fills gaps / retries failures. Runs a small concurrency pool of async extract jobs.
4. **Aggregate**
   - Run `tools/aggregate_results.py` to produce the deliverables.
5. **Report**
   - Summarize: # ok, # failed, # skipped (null site). List failures with their error so they can be retried.

## Edge Cases & Learnings
- **`website` is null** — skip; don't call the API. 7 of 178 records have no site: Six Senses,
  Marriott International, IHG Hotels & Resorts, SANDESTIN INVESTMENTS, Pebble Beach Resorts,
  Aadarsh Hospitality Group, SH Hotels & Resorts. **171 valid sites** remain.
- **Contact info isn't on the homepage** — phone, email, and HQ address live on `/contact`; the
  full leadership list lives on `/about` or `/team`. The map-then-scrape strategy exists for this.
  Homepage-only scraping returned almost no contact data (verified on Sage Hospitality).
- **`onlyMainContent: False` is required** — with it `True`, Firecrawl strips the footer, losing
  social links, phone, and address. We keep header/footer on purpose.
- **Page selection is per-category** — take at most one page per category (contact/about/brands/
  team) and prefer shallow paths where the keyword is the last segment, so individual team-member
  bio pages (`/about/our-team/jane-doe`) don't crowd out the `/contact` page.
- **Deep-link URLs as input** — a few entries point at a sub-page (e.g. `/about-us`). Map still
  works from there; the homepage we scrape is whatever URL was given.
- **JS-heavy / bot-protected sites** — Firecrawl renders JS server-side, so these generally work.
- **Rate limits (429) — concurrency matters a lot.** A run at `--concurrency 6` got 127/170
  jobs 429'd: Firecrawl's plan rate limit is low. Fixes applied: `submit_extract` now retries
  429/5xx with backoff honoring the `Retry-After` header, and the runner defaults to
  `--concurrency 2`. Raise concurrency only if your plan allows more concurrent jobs.
- **Out of credits (402)** — when the Firecrawl account is depleted, `/extract` returns 402.
  The tool raises `OutOfCreditsError` and `run_all.py` **stops immediately** rather than churning
  through the rest as failures. It does NOT write a failure record for these, so once you top up
  credits a plain `python tools/run_all.py` resumes them cleanly. **Top up before re-running.**
- **Extraction is mildly non-deterministic** — re-running the same site can yield slightly different
  values (e.g. num_properties 120 vs 126). Expected with LLM extraction; not a bug.
- **`social_links` / `awards` sometimes empty** even when present in a footer — `/extract` doesn't
  always surface them. Acceptable; could be improved with a targeted prompt nudge later.
- **Legitimately empty fields** — `brands` / `num_properties` / `founded` are often just not stated
  on a site; the prompt is instructed to leave them empty rather than guess. Empty ≠ failure.
- _(Add new learnings here as you discover them.)_

## Cost Note — READ THIS (hard-won)
**Never use a whole-site glob (`site.com/*`) with `/extract`.** It makes Firecrawl crawl the entire
site; cost scales with pages read. Measured: **119 credits + 1,785 tokens for ONE site** that way —
it exhausted the account after ~33 sites in the first full run (9 × 402 Payment Required).

The fix that made the run fit the budget: **bound `/extract` to a few explicit pages** (map → pick
homepage + contact + about/team, `--max-pages 3`). Measured **~45 credits / ~675 tokens per site**
(less for small sites; the 137-site completion averaged ~29 cr). 

Two billing meters, checked via `GET /v2/team/credit-usage` and `/v2/team/token-usage` (both free):
**credits** (per page crawled) and **extract tokens** (LLM extraction; the *tighter* constraint at
~675/site). `run_all.py`'s budget guard polls both after every job and stops before the reserve floor,
so a blind breach can't recur. The full 178-company dataset (171 scraped) cost well under the
~5,000-credit / 75,000-token allotment. Always confirm with the user before re-running paid calls.
