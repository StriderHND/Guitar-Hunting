# Yahoo! Auctions Japan (`auctions.yahoo.co.jp`)

Verified against real pages on 2026-12-23. Anything marked *unverified* hasn't been seen yet.

**Before a large run:** check the note under `auctions.yahoo.co.jp` in `scrapers/approved_hosts.txt`. If it still says the LINEヤフー共通利用規約 and the ガイドライン細則 are unread, tell the user.

## URLs

The bot enforces robots.txt, so these lists are for planning, not permission.

| Purpose | URL | Notes |
|---|---|---|
| Live listings | `https://auctions.yahoo.co.jp/search/search?p=<keywords>` | Redirects to `/search/search/<keywords>/0`. The bot follows it and re-checks every hop. 50 results per page, Yahoo's relevance order. |
| Page N | add `&b=<offset>` | offset = 1 + 50 × (N−1): `b=51`, `b=101`, … Verified: page 2 had 50 different items, same total. |
| Sold history | `https://auctions.yahoo.co.jp/closedsearch/closedsearch?p=<keywords>` | Newest first, same `b=` paging. |
| One listing | `https://auctions.yahoo.co.jp/jp/auction/<auctionId>` | Verified 2026-12-23: same embedded-JSON layout. Read it with `extract_yahoo.py <page> --mode item`. |

**Not allowed** (robots.txt): sort and filter parameters `s1`, `o1`, `max_sprice`, `n`, `mode`, `type`, `istatus`, `abatch`, `loc_cd`, `new`, `offer`, `shipping`, `pstagefree`, and on closed search also `thumb`, `select`, `aucminprice`, `aucmaxprice`, `jpypayment`. Also `/members/`, `/search/advanced`, and `/topic/music/guitarlabo/`. So you can't ask Yahoo to sort by price or cap it. Everything price-based happens in the store. If the bot refuses a URL, don't hunt for a variant that slips through.

## Recipe for one keyword

Work in `data/` (gitignored). `KW` is the search text, e.g. `fender+japan+stratocaster`.

```bash
# 1. sold history first: it builds the baseline that auctions are judged against
python3 scrapers/polite_fetch.py "https://auctions.yahoo.co.jp/closedsearch/closedsearch?p=KW" > data/y_closed_1.html
python3 .claude/skills/guitar-deals/scripts/extract_yahoo.py data/y_closed_1.html --mode closed > data/y_closed.jsonl
python3 .claude/skills/guitar-deals/scripts/deals.py ingest data/y_closed.jsonl --scope "closed:KW"

# 2. live listings, every page
python3 scrapers/polite_fetch.py "https://auctions.yahoo.co.jp/search/search?p=KW" > data/y_open_1.html
python3 .claude/skills/guitar-deals/scripts/extract_yahoo.py data/y_open_1.html --mode open > data/y_open.jsonl
#   ...then &b=51, &b=101, … until you have ceil(total_available / 50) pages (>> to append)
python3 .claude/skills/guitar-deals/scripts/deals.py ingest data/y_open.jsonl --scope "open:KW"

# 3. what's worth a look
python3 .claude/skills/guitar-deals/scripts/deals.py candidates --top 20
```

- The extractor prints a JSON summary to stderr: `total_available`, `emitted`, what it skipped (and why), and how many rows are `unclassified`. Read it each time. Exit code 2 means the page had no result data (a challenge page or a layout change): stop and report.
- `--complete` (marks unseen listings as ended) is safe only if you fetched **every** page and the pages' `page_items` add up to `total_available`. Results come in relevance order and can shift between fetches, so a mismatch means leave it off. A missed item would be wrongly marked ended.
- Each fetch costs a 5 s pause, and the bot caches pages for 6 h. Walking a 450-result keyword takes about 10 pages, around a minute. Prefer a few specific keywords (`fender japan stratocaster`, `fender japan telecaster`) over one huge one.
- Closed history is newest first, so one or two pages refresh the baseline. Re-running only needs the newest page.

## What the extractor reads

It parses the JSON that Yahoo embeds in each results page (nothing is run from the page) and copies only listing facts.

| Yahoo field | Row field | Notes |
|---|---|---|
| `auctionId` | `item_id` | validated before use in the URL |
| `title` | `title` | verbatim, in Japanese |
| `price` | `price_jpy` | **current bid** on open auctions; **final price** on closed results |
| `isFixedPrice` | `format` | `fixed`, else `auction` |
| `endTime` | `ends_at` | ISO with `+09:00` |
| `itemCondition` | `condition` | raw code (`NEW`, `USED10` … `USED80`); *unverified*: they appear to run best to worst |
| `categoryPath` | `brand`, `model_family`, `origin_tier` | see below |

Never read or stored: seller details, images, ads (`featuredListing`).

## Prices, and why auctions are different

- On an open auction `price` is a bid, and bids climb. It is never compared with asking prices. The store compares an auction with the **sold median** (final prices of ended auctions), and only in its **last 24 hours** (`auction_window_hours` in `rules.json`), because a low bid with days left says nothing about where it will close.
- Closed results contain only auctions that received a bid, so `price` there is a real sale price.
- `buyNowPrice` is not used. Prices are as displayed; no tax adjustment.

## Categories, origin, and what to double-check

Category paths look like `… > 本体 > フェンダー > JAPAN > ストラトキャスター`:
- `パーツ` anywhere in the path means parts, so the row is skipped. `本体` is the complete instrument.
- Brand and model come from the nodes after `本体`. Known Japanese names map to Latin (`フェンダー` to `fender`); unknown ones pass through unchanged, which is fine for baselines but means allowlists need the Japanese name.
- `JAPAN` gives `origin_tier: mij`. It is the only origin node confirmed so far; others are left `unknown` until seen.
- **Sellers choose categories and sometimes get them wrong**: a Korean-made Squier was found filed under Fender > JAPAN. The extractor sets origin to `unknown` when the title contradicts (韓国, Mexico, Squier, Made in USA, …). The verification step must still read the listing. Treat `mij` here as a hint.
- Rows with unknown brand or model are stored and diffed, but never scored.

## Hunt profiles (brands without a category, look-alikes)

Some brands have no category of their own. James Tyler is filed under "その他" (Other), so the category gives no brand and every row would be `unclassified` and never scored. Searches also return look-alikes (Line 6 "James Tyler Variax" modeling guitars, LP records and CDs by the lutenist James Tyler, accessories, and other brands whose titles name-drop the hunted one).

Pass `--profile <name>` to the extractor to classify by title from `config/hunts/<name>.json`:

```bash
python3 .claude/skills/guitar-deals/scripts/extract_yahoo.py data/page.html --mode open --profile james-tyler
```

A profile has `brand_rules` (first match wins; `"skip": true` drops a look-alike), `model_rules`, `origin_rules`, and `require_category` (e.g. `["本体"]`, complete instruments only). Rows are dropped as "outside" if they aren't in the required category, match no brand rule, or are filed under a different real brand. If a title carries conflicting origin cues (USA and Japan) the origin becomes `unknown`. The stderr summary counts `excluded_by_profile` and `outside_profile`; skim it, since a sudden jump means a rule is too greedy. To hunt another brand, copy `james-tyler.json`, and test new patterns on real titles first (`test_extract_yahoo.py` shows how).

Search both the Latin and katakana spellings (`james tyler`, `ジェームス タイラー`): titles often use only one. Overlapping results are harmless, since ingest upserts by item ID.

**Rare brands and the window.** For James Tyler, 31 sold auctions reached back 177 days but only 10 fell inside the default 90-day window, leaving nearly every bucket under `min_samples`. Widening `rolling_days` to 365 made two buckets scorable (Japan Studio Elite, n=12; USA Classic, n=5). Widen it deliberately and say so in the summary, because older sales reflect older prices.

## Verifying candidates (step 6)

```bash
python3 scrapers/polite_fetch.py "https://auctions.yahoo.co.jp/jp/auction/<id>" > data/item_<id>.html
python3 .claude/skills/guitar-deals/scripts/extract_yahoo.py data/item_<id>.html --mode item
```

`--mode item` prints the facts that matter (never seller or image data) plus the description text for you to read. Read the description for origin and serial-number cues, modifications, replaced parts, refinishes, and flaws. Don't paste it into the summary; paraphrase the findings. Then check:

- **Bids.** `bids: 0` means the displayed price is only the seller's starting price. It says nothing about what the market will pay, and watchers on a no-bid auction usually mean it will be bid up. Say so.
- **Tax.** The item page's `price_shown` appears to be pre-tax for shop listings (¥324,000 where search results and the page text showed ¥356,400, exactly 1.1×). Search and closed rows carry the tax-inclusive figure, so compare those with each other, not with `price_shown`. Private sellers show the same number in both places.
- **Who can buy.** `ships_worldwide: false` is common: a buyer abroad needs a Japanese forwarding service. `returnable: false` plus "no claim, no return" text is typical for private sellers. Shops usually allow returns for undisclosed defects within about a week. `auto_extends: true` means late bids push the end time out, so the posted end isn't final.
- **Seller rules.** Some private sellers delete bids from accounts with no ratings (one did here). Worth mentioning if the user is a new account.
- **Serial numbers.** In this data, Japan-made James Tyler serials start with `J` (e.g. `J8064`, `J20XXX`, where the digits after J can encode the year). Treat it as a cue to confirm origin, not as proof.

Auctions can be won by anyone, so say how many hours are left and that the bid will likely rise. The summary should present these as "ending cheap", not "available at this price".
