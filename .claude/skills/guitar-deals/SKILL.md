---
name: guitar-deals
description: Find, track, and score used-guitar deals in Japan. Fetches marketplace/shop listings through the project's polite bot (Yahoo! Auctions Japan is supported end to end), dedupes them by (platform, item_id), flags new / price-dropped / ended items, keeps rolling median price baselines per brand + model family + origin (US / MIJ / import) from asking prices and from sold auction results, and surfaces listings priced well under market, including auctions about to close cheap, for a morning summary. Use this whenever the user mentions guitar deals, Japanese guitar shops or marketplaces (Yahoo Auctions, ヤフオク, Digimart, Mercari, Rakuten, Ishibashi, etc.), price drops, finding bargains, MIJ vs US guitars, updating the deal database, or the daily/morning guitar report, even if they don't say "skill" or "deals".
---

# Guitar deals (Japan)

Turns raw marketplace listings into a short list of genuinely underpriced guitars. The work is split so each part can be trusted:

- **The bot** (`scrapers/polite_fetch.py`) fetches pages. It enforces who we may talk to and how politely. You never fetch listing pages any other way.
- **Extractors** (`scripts/extract_*.py`) turn a fetched page into normalized listings, deterministically. Use one when a site has one. Hand-transcribing 50 listings per page invites typos in prices.
- **The store** (`scripts/deals.py`) does dedupe, diffs, baselines, and scoring. Don't re-derive these numbers by hand, since the point is that they're reproducible.
- **You** handle judgment: is this really MIJ, is it a trap, what does the summary say.

All paths are relative to the repo root. Scripts live in `.claude/skills/guitar-deals/scripts/`.

## Sources

| Site | Status | Notes |
|---|---|---|
| Yahoo! Auctions Japan | Works end to end | Read `references/yahoo-auctions.md` first: URL shapes, the exact commands, and auction pricing rules. |
| Digimart | Blocked | HTTP 403 / bot challenge to both the plain bot and `--browser` (2026-12-23). Cloudflare bot management is on. Don't work around it; ask the user. |
| Anything else | Not set up | Needs the host reviewed and added to `scrapers/approved_hosts.txt` by the user. |

If the user asks for a site that has no note, you can still work from the generic steps below, but check robots.txt behavior through the bot first and say what you find.

## Workflow

### 1. Check the source is approved

Fetch only from hosts listed in `scrapers/approved_hosts.txt`. That file is the record that a human read the site's terms and robots.txt. If the host isn't there, stop and tell the user what's missing. Don't add hosts yourself: approval means the user has read the terms. Read the note under the host too, because it records what has and hasn't been reviewed.

### 2. Fetch through the bot

```bash
python3 scrapers/polite_fetch.py "<url>" > data/<name>.html
```

The page body goes to stdout and the HTTP status to stderr. The bot paces itself (about 5 s per host), caches pages for 6 h, and obeys robots.txt, so repeat fetches are cheap and polite.

For a site that only renders with JavaScript, add `--browser` (headless Chromium, `scrapers/browser_transport.py`). It is the same bot: same honest User-Agent, same approved-host and robots.txt checks on every request the page makes, same pacing, same cooldown (recorded separately from the plain client's). It does not make a blocked site fetchable and is not meant to.

Exit codes matter. **2** means the bot refused (host not approved, or robots.txt disallows the URL). **3** means the site blocked us (403/429/503 or a bot challenge) and the host is now on cooldown. On either, stop fetching that site and report it. Never retry, change the user agent, use another fetch tool for the same site, or try to get past a challenge. A site that says no has said no, and the bot's cooldown exists so one bad run doesn't turn into hammering.

### 3. Extract listings

Where a site has an extractor, run it (`extract_yahoo.py <page.html> --mode open|closed`). It prints JSONL rows and a summary. For brands that need title-based classification or have look-alike products (James Tyler, for one), add `--profile <name>` from `config/hunts/`; see the Yahoo note. Otherwise write one JSON object per line to `data/` yourself:

```json
{"platform":"digimart","item_id":"123456","url":"https://…","title":"Fender Japan ST57 …","brand":"Fender","model_family":"Stratocaster","origin_tier":"mij","price_jpy":128000,"condition":"B"}
```

Required: `platform`, `item_id` (the site's own ID, never a list position), `price_jpy` (integer yen), `brand`, `model_family`. Optional:
- `url`, `title`, `condition`
- `status`: `active` (default) or `sold`. For sold, `price_jpy` is the sale price.
- `format`: `fixed` (default, an asking price) or `auction`. An auction's price is a bid, or the final price if sold. Mixing the two would drag medians down, so mark auctions honestly.
- `ends_at`: auction end time, ISO-8601 **with a UTC offset** (e.g. `2026-12-23T20:12:13+09:00`).

Guidance when you build rows yourself:
- `origin_tier` is `us`, `mij`, `import`, or `unknown`. **Use `unknown` when the listing doesn't say.** Origin changes the price by a lot, and a wrong guess pollutes the baseline for that whole bucket. Evidence that counts: "Made in USA/Japan" wording, MIJ model lines, serial-number formats, factory names. A seller's category choice is a hint, not proof.
- Keep `title` verbatim, in Japanese if that's what the site shows. The store's junk filter matches Japanese and English keywords (ジャンク, ボディのみ, ネックのみ, レプリカ, "for parts", …) against it and `condition`.
- `model_family` should be coarse and consistent across runs (Stratocaster, Les Paul, Telecaster), not a variant like "ST57-85LS", or comparables fragment into buckets too small to price anything.

### 4. Ingest

```bash
python3 .claude/skills/guitar-deals/scripts/deals.py ingest data/<file>.jsonl --scope "<search query>"
```

Add `--complete` only if this run covered **every** result for that scope. It tells the store that active listings in the scope which didn't appear have ended. A partial scrape with `--complete` would mark live listings as gone, which is why the store refuses it without a scope and on an empty run. If you're unsure, leave it off.

Ingest sold history before live listings, so auctions have a baseline to be judged against. The summary lists `new`, `price_dropped`, `price_raised`, `relisted`, `sold`, `ended`, plus any `rejected` rows with reasons. Fix rejected rows if they're a pattern, not one-offs.

### 5. Find candidates

```bash
python3 .claude/skills/guitar-deals/scripts/deals.py candidates --top 20
```

A candidate is an active, non-junk listing that passes the allowlist and is priced at or below `threshold` × the rolling median for its `(brand, model_family, origin_tier)`:
- **Fixed-price listings** are compared with the asking median.
- **Auctions** are compared with the **sold** median, and only in their last `auction_window_hours` (24). A bid with days left says nothing about the final price. `auctions_not_ending_soon` counts the ones deferred; run again later in the day for the ones that come into range.
- Buckets with fewer than `min_samples` comparables produce no alerts, because a median of two listings isn't a market. `insufficient_baseline` counts what was skipped for that reason, and early runs will show mostly that. For rare brands the 90-day window can leave every bucket short even when the history is long (James Tyler: 31 sales over 177 days, 10 in the last 90). Widening `rolling_days`, or lowering `min_samples`, is a legitimate choice, but make it deliberately and say so in the summary.
- Listings with unknown brand or model are never scored (`unclassified`).

`baselines` prints the underlying median/IQR if you need to explain a number. Tunables live in `.claude/skills/guitar-deals/config/rules.json`: `threshold` (0.75), `min_samples` (5), `rolling_days` (90), `auction_window_hours` (24), `top_n`, `allowlist` (empty means everything; entries are `{"brand": …, "model_family": …}` with either key optional), and `exclude_keywords`.

### 6. Verify the shortlist and write the summary

This is the step that needs judgment, so spend it on the top 10–20 candidates only. For each, fetch the detail page through the bot and check:

- Does the origin tier hold up (US vs MIJ vs import)? Correct it in a re-ingest if the listing text contradicts what was extracted.
- Red flags the keyword filter can't see: heavy modifications, refin, non-original parts, "as is" wording, shipping or export limits, suspiciously thin descriptions.
- Is the discount real, or is the comparable set mixing different tiers or conditions?

Then write the summary as a markdown table (model, origin, price in JPY, median and % under, whether that median is asking or sold, condition, link, hours left for auctions, one-line verdict) with a short note on what was dropped and why. For auctions say plainly that the current bid will probably rise: they are "ending cheap right now", not "available at this price". Show USD only if the user has given you a rate. Don't invent one.

Once the user has the summary, run `candidates --mark-alerted` so tomorrow's report only repeats an item if its price falls further.

## Guardrails

- Data comes from one honest, rate-limited bot and the sites' own pages. If there's no approved source for what the user wants, say so and let them decide: don't route around it.
- Prices are asking prices unless a listing is `sold`, and an auction's open price is a bid. Don't call a result "market value"; call it the rolling median asking or sold price.
- Keep personal data out of the database. Seller names, ratings, and contact details aren't needed, and the Yahoo extractor never reads them.
- Store listing facts only: title, price, item ID, URL, condition. Don't copy shop photos or product descriptions into the database or the summary. They belong to the shops, and marketplace terms (Digimart's 第8条, for one) prohibit reproducing and redistributing them. The summary links to the listing instead.
