---
name: guitar-deals
description: Find, track, and score used-guitar deals in Japan. Fetches marketplace/shop listings through the project's polite bot, dedupes them by (platform, item_id), flags new / price-dropped / ended items, keeps rolling median price baselines per brand + model family + origin (US / MIJ / import), and surfaces listings priced well under market for a morning summary. Use this whenever the user mentions guitar deals, Japanese guitar shops or marketplaces (Digimart, Mercari, Yahoo Auctions, Rakuten, Ishibashi, etc.), price drops, finding bargains, MIJ vs US guitars, updating the deal database, or the daily/morning guitar report, even if they don't say "skill" or "deals".
---

# Guitar deals (Japan)

Turns raw marketplace listings into a short list of genuinely underpriced guitars. The work is split so each part can be trusted:

- **The bot** (`scrapers/polite_fetch.py`) fetches pages. It enforces who we may talk to and how politely. You never fetch listing pages any other way.
- **You** read pages, extract listings, and do the judgment calls (is this really MIJ? is this a trap?).
- **The store** (`scripts/deals.py`, next to this file) does the deterministic parts: dedupe, diffs, baselines, scoring. Don't re-derive these numbers by hand, since the point is that they're reproducible.

All paths below are relative to the repo root.

## Workflow

### 1. Check the source is approved

Fetch only from hosts listed in `scrapers/approved_hosts.txt`. That file is the record that a human read the site's terms and robots.txt. If the host isn't there, stop and tell the user what's missing. Don't add hosts yourself: approval means the user has read the terms.

### 2. Fetch through the bot

```bash
python3 scrapers/polite_fetch.py "<url>"
```

The page body goes to stdout and the HTTP status to stderr. The bot paces itself (about 5 s per host), caches pages for 6 h, and obeys robots.txt, so repeat fetches are cheap and polite.

Exit codes matter. **2** means the bot refused (host not approved, or robots.txt disallows the URL). **3** means the site blocked us (403/429/503 or a bot challenge) and the host is now on cooldown. On either, stop fetching that site and report it. Never retry, change the user agent, use another fetch tool for the same site, or try to get past a challenge. A site that says no has said no, and the bot's cooldown exists so one bad run doesn't turn into hammering.

### 3. Extract listings

Write one JSON object per line (JSONL) to `data/` (it is gitignored):

```json
{"platform":"digimart","item_id":"123456","url":"https://…","title":"Fender Japan ST57 …","brand":"Fender","model_family":"Stratocaster","origin_tier":"mij","price_jpy":128000,"condition":"B"}
```

Required: `platform`, `item_id` (the site's own ID, never a list position), `price_jpy` (integer yen, tax-included if the site shows both), `brand`, `model_family`. Optional: `url`, `title`, `condition`, `status` (`active` default, or `sold` with the sale price in `price_jpy` when a site shows closed sales).

- `origin_tier` is `us`, `mij`, `import`, or `unknown`. **Use `unknown` when the listing doesn't say.** Origin changes the price by a lot, and a wrong guess pollutes the baseline for that whole bucket. Evidence that counts: "Made in USA/Japan" wording, MIJ model lines, serial-number formats, factory names.
- Keep `title` verbatim, in Japanese if that's what the site shows. The store's junk filter matches Japanese and English keywords (ジャンク, ボディのみ, ネックのみ, レプリカ, "for parts", …) against it and `condition`, so translating the title away would defeat it.
- `model_family` should be coarse and consistent across runs (Stratocaster, Les Paul, Telecaster), not a variant like "ST57-85LS", or comparables fragment into buckets too small to price anything.

### 4. Ingest

```bash
python3 .claude/skills/guitar-deals/scripts/deals.py ingest data/<file>.jsonl --scope "<search query or category>"
```

Add `--complete` only if this run covered **every** result page for that scope. It tells the store that active listings in the scope which didn't appear have ended. A partial scrape with `--complete` would mark live listings as gone, which is why the store refuses it without a scope and on an empty run. If you're unsure, leave it off. Ended detection can wait for a full pass.

The summary lists `new`, `price_dropped`, `price_raised`, `relisted`, `sold`, `ended`, plus any `rejected` rows with reasons. Fix rejected rows if they're a pattern (for example, an extraction mistake), not one-offs.

### 5. Find candidates

```bash
python3 .claude/skills/guitar-deals/scripts/deals.py candidates --top 20
```

A candidate is an active, non-junk listing that passes the allowlist and is priced at or below `threshold` × the rolling median for its `(brand, model_family, origin_tier)`. Buckets with fewer than `min_samples` comparables produce no alerts, because a median of two listings isn't a market. `insufficient_baseline` in the output counts what was skipped for that reason. Early runs will show mostly that; the baseline fills in as the database grows. `baselines` prints the underlying median/IQR if you need to explain a number.

Tunables live in `.claude/skills/guitar-deals/config/rules.json`: `threshold` (0.75), `min_samples` (5), `rolling_days` (90), `top_n`, `allowlist` (empty means everything; entries are `{"brand": …, "model_family": …}` with either key optional), and `exclude_keywords`.

### 6. Verify the shortlist and write the summary

This is the only step that needs judgment, so spend it on the top 10–20 candidates only. For each, fetch the detail page through the bot and check:

- Does the origin tier hold up (US vs MIJ vs import)? Correct it in a re-ingest if the listing text contradicts what you extracted.
- Any red flags the keyword filter can't see: heavy modifications, refin, non-original parts, "as is" wording, shipping or export limits, suspiciously thin descriptions.
- Is the discount real, or is the comparable set mixing different tiers or conditions?

Then write the summary as a markdown table (model, origin, price in JPY, median and % under, condition, link, one-line verdict) with a short note on what was dropped and why. Show USD only if the user has given you a rate. Don't invent one.

Once the user has the summary, run `candidates --mark-alerted` so tomorrow's report only repeats an item if its price falls further.

## Guardrails

- Data comes from one honest, rate-limited bot and the sites' own pages. If there's no approved source for what the user wants, say so and let them decide: don't route around it.
- Prices are asking prices unless a listing is explicitly `sold`. Don't call a result "market value"; call it the rolling median asking price.
- Keep personal data out of the database. Seller names and contact details aren't needed.
- Store listing facts only: title, price, item ID, URL, condition. Don't copy shop photos or product descriptions into the database or the summary. They belong to the shops, and marketplace terms (Digimart's 第8条, for one) prohibit reproducing and redistributing them. The summary links to the listing instead.
