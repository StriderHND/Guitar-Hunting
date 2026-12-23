#!/usr/bin/env python3
"""Turn a Yahoo! Auctions Japan results page into normalized listings (JSONL).

Input is HTML fetched by scrapers/polite_fetch.py. Yahoo embeds its results as JSON in
<script id="__NEXT_DATA__">, so nothing is scraped from markup: the JSON is parsed (never
executed) and a fixed set of fields is copied out. Seller details, images and ads are never
read, only listing facts.

    python3 scrapers/polite_fetch.py "<search url>" > data/page.html
    python3 .claude/skills/guitar-deals/scripts/extract_yahoo.py data/page.html --mode open > data/rows.jsonl

Modes:
  open    /search/search results: live auctions and fixed-price items (status 'active').
          `price` is a current bid for auctions, so rows carry format=auction.
  closed  /closedsearch/closedsearch results: ended auctions. Only auctions that received bids
          appear, and `price` is the final price, so rows carry status=sold.
  item    one /jp/auction/<id> page: prints a JSON object of facts (bids, condition, end time,
          shipping/return terms, description text) for the verification step. No rows.

A one-line JSON summary (counts, and totalResultsAvailable for deciding whether a scope was
fully covered) goes to stderr. Exit code 2 means the page had no result data, which usually
means a challenge/error page or a layout change; stop and look, don't guess.

Some brands have no category of their own, and searches can return look-alikes. Pass
--profile <name> (config/hunts/<name>.json) to classify by title and drop what isn't wanted.

Standard library only.
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
from pathlib import Path

PLATFORM = "yahoo-auctions"
ITEM_URL = "https://auctions.yahoo.co.jp/jp/auction/{}"
ID_PATTERN = re.compile(r"^[A-Za-z0-9]{5,24}$")  # ids end up in URLs, so never trust the page

# Category names are Japanese. Names not listed fall through unchanged (casefolded), which is
# still consistent run to run; the maps only make allowlists readable.
BRANDS = {
    "フェンダー": "fender", "ギブソン": "gibson", "エピフォン": "epiphone", "スクワイヤー": "squier",
    "アイバニーズ": "ibanez", "ヤマハ": "yamaha", "フェルナンデス": "fernandes", "トーカイ": "tokai",
    "グレコ": "greco", "マーティン": "martin", "グレッチ": "gretsch",
}
MODELS = {
    "ストラトキャスター": "stratocaster", "テレキャスター": "telecaster", "レスポール": "les paul",
    "ジャズマスター": "jazzmaster", "ジャガー": "jaguar", "ムスタング": "mustang",
    "ジャズベース": "jazz bass", "プレシジョンベース": "precision bass",
}
# Only "JAPAN" has been confirmed in real category paths. Add others once actually seen.
ORIGIN_NODES = {"JAPAN": "mij"}
# Categories are chosen by sellers and are sometimes wrong (a Korean-made Squier filed under
# Fender > JAPAN was seen in real results). If the title contradicts a "JAPAN" category, the
# origin is not trusted and becomes 'unknown' for the verification step to resolve.
NOT_MIJ_HINTS = (
    "韓国", "korea", "スクワイヤ", "squier", "メキシコ", "mexico", "中国", "china",
    "インドネシア", "indonesia", "made in usa", "米国製", "アメリカ製", "usa製",
)
PARTS_MARKER = "パーツ"  # category node for guitar parts; these are not instruments
BODY_MARKER = "本体"     # category node for complete instruments
OTHER_MARKER = "その他"  # "Other": a catch-all category, never a real brand or model
HUNTS_DIR = Path(__file__).resolve().parent.parent / "config" / "hunts"


def load_next_data(html: str) -> dict:
    match = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not match:
        raise ValueError("no __NEXT_DATA__ block: not a Yahoo results page (challenge page or layout change?)")
    return json.loads(match.group(1))


def _listing(data: dict) -> dict:
    try:
        return data["props"]["pageProps"]["initialState"]["search"]["items"]["listing"]
    except (KeyError, TypeError):
        raise ValueError("results not found where expected (layout change?)") from None


def classify_path(path: list) -> dict | None:
    """Brand / model / origin from a category path, or None for parts (not instruments)."""
    names = [n.get("name", "") for n in path if isinstance(n, dict)]
    if any(PARTS_MARKER in n for n in names):
        return None
    tail = names[names.index(BODY_MARKER) + 1 :] if BODY_MARKER in names else []
    origin = next((ORIGIN_NODES[n] for n in tail if n in ORIGIN_NODES), "unknown")
    nodes = [n for n in tail if n not in ORIGIN_NODES and n != OTHER_MARKER]
    brand = nodes[0] if nodes else "unknown"
    model = nodes[-1] if len(nodes) >= 2 else "unknown"
    return {
        "brand": BRANDS.get(brand, brand).casefold(),
        "model_family": MODELS.get(model, model).casefold(),
        "origin_tier": origin,
    }


# ---- hunt profiles ------------------------------------------------------------------------
# Some brands have no category of their own (James Tyler sits under "Other"), and a search can
# return look-alike products (Line 6 "James Tyler Variax"). A profile classifies by title:
# ordered brand rules (first match wins; `skip` drops the row), model rules, and origin rules.
# If the origin rules disagree (title says both USA and Japan) the origin becomes 'unknown'.


def load_profile(ref: str) -> dict:
    """Load a profile from a path, or by name from config/hunts/<name>.json, compiling its regexes."""
    path = Path(ref)
    if not path.exists():
        path = HUNTS_DIR / f"{ref}.json"
    profile = json.loads(path.read_text(encoding="utf-8"))
    for section in ("brand_rules", "model_rules", "origin_rules"):
        for rule in profile.setdefault(section, []):
            rule["_rx"] = [re.compile(p, re.I) for p in rule["match"]]
    if not profile["brand_rules"]:
        raise ValueError(f"profile {path} has no brand_rules")
    return profile


def _first_rule(rules: list[dict], text: str) -> dict | None:
    return next((r for r in rules if any(rx.search(text) for rx in r["_rx"])), None)


def apply_profile(classified: dict, title: str, profile: dict, category_names: list[str] = ()) -> tuple[str, dict | None]:
    """('ok', classification), ('excluded', None) for skip rules, or ('outside', None) for no match.

    A row is 'outside' when it isn't in a required category (e.g. records and accessories that
    merely mention the brand), when no brand rule matches the title, or when the seller filed it
    under a different, real brand (a PRS whose title name-drops the hunted brand).
    """
    required = profile.get("require_category")
    if required and not any(r in name for name in category_names for r in required):
        return "outside", None
    brand_rule = _first_rule(profile["brand_rules"], title)
    if brand_rule is None:
        return ("outside", None) if profile.get("require_match", True) else ("ok", classified)
    if brand_rule.get("skip"):
        return "excluded", None
    if classified["brand"] not in ("unknown", brand_rule["brand"].casefold()):
        return "outside", None
    result = dict(classified)
    model_rule = _first_rule(profile["model_rules"], title)
    result["brand"] = brand_rule["brand"].casefold()
    result["model_family"] = (model_rule or brand_rule).get("model_family", "unknown").casefold()
    tiers = {r["tier"] for r in profile["origin_rules"] if any(rx.search(title) for rx in r["_rx"])}
    if len(tiers) == 1:
        result["origin_tier"] = tiers.pop()
    elif len(tiers) > 1:
        result["origin_tier"] = "unknown"
    return "ok", result


def extract(data: dict, mode: str, profile: dict | None = None) -> tuple[list[dict], dict]:
    listing = _listing(data)
    summary = {
        "total_available": listing.get("totalResultsAvailable"), "page_items": 0, "emitted": 0,
        "skipped": {"parts": 0, "unsold": 0, "no_price": 0, "bad_item": 0, "duplicate": 0,
                    "excluded_by_profile": 0, "outside_profile": 0},
        "unclassified": 0, "origin_distrusted": 0,
    }
    rows, seen = [], set()
    for item in listing.get("items", []):
        summary["page_items"] += 1
        item_id = item.get("auctionId")
        if not isinstance(item_id, str) or not ID_PATTERN.match(item_id):
            summary["skipped"]["bad_item"] += 1
            continue
        if item_id in seen:
            summary["skipped"]["duplicate"] += 1
            continue
        seen.add(item_id)
        price = item.get("price")
        if isinstance(price, bool) or not isinstance(price, (int, float)) or price <= 0 or item.get("isNoPrice"):
            summary["skipped"]["no_price"] += 1
            continue
        if mode == "closed" and not item.get("bidCount"):
            summary["skipped"]["unsold"] += 1  # ended without a bid: there is no sale price
            continue
        classified = classify_path(item.get("categoryPath") or [])
        if classified is None:
            summary["skipped"]["parts"] += 1
            continue
        title = str(item.get("title", ""))
        if classified["origin_tier"] == "mij" and any(hint in title.casefold() for hint in NOT_MIJ_HINTS):
            classified["origin_tier"] = "unknown"
            summary["origin_distrusted"] += 1
        if profile is not None:
            names = [n.get("name", "") for n in item.get("categoryPath") or [] if isinstance(n, dict)]
            verdict, classified = apply_profile(classified, title, profile, names)
            if verdict != "ok":
                summary["skipped"]["excluded_by_profile" if verdict == "excluded" else "outside_profile"] += 1
                continue
        if "unknown" in (classified["brand"], classified["model_family"]):
            summary["unclassified"] += 1
        rows.append({
            "platform": PLATFORM,
            "item_id": item_id,
            "url": ITEM_URL.format(item_id),
            "title": title,
            **classified,
            "price_jpy": int(price),
            "condition": str(item.get("itemCondition", "")),
            "format": "fixed" if item.get("isFixedPrice") else "auction",
            "ends_at": item.get("endTime"),
            "status": "sold" if mode == "closed" else "active",
        })
    summary["emitted"] = len(rows)
    return rows, summary


def item_facts(data: dict) -> dict:
    """Facts from one /jp/auction/<id> page, for the verification step. Never includes seller or image data.

    `price_shown` is what the item page data holds. It appears to be pre-tax for shop listings
    (¥324,000 where search results and the page text showed ¥356,400 including 10% tax), so don't
    compare it with the tax-inclusive prices the search/closed extractors emit.
    """
    try:
        item = data["props"]["pageProps"]["initialState"]["item"]["detail"]["item"]
    except (KeyError, TypeError):
        raise ValueError("item details not found where expected (layout change?)") from None
    path = (item.get("category") or {}).get("path") or []
    text = re.sub(r"<br\s*/?>|</p>|</div>", "\n", item.get("descriptionHtml") or "", flags=re.I)
    text = re.sub(r"\n\s*\n+", "\n", html.unescape(re.sub(r"<[^>]+>", "", text))).strip()
    return {
        "item_id": item.get("auctionId"),
        "title": item.get("title"),
        "price_shown": item.get("price"),
        "start_price": item.get("initPrice"),
        "bids": item.get("bids"),
        "bidders": item.get("biddersNum"),
        "watchers": item.get("watchListNum"),
        "condition": item.get("conditionName"),
        "ends_at": item.get("endTime"),
        "auto_extends": item.get("isAutomaticExtension"),
        "ships_worldwide": item.get("isWorldwideDelivery"),
        "returnable": (item.get("itemReturnable") or {}).get("allowed"),
        "shipping_paid_by": item.get("chargeForShipping"),
        "category": [n.get("name") for n in path if isinstance(n, dict)],
        "description_text": text[:6000],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("page", help="HTML file saved from polite_fetch.py")
    parser.add_argument("--mode", choices=("open", "closed", "item"), required=True)
    parser.add_argument("--profile", help="hunt profile: a path, or a name from config/hunts/ (e.g. james-tyler)")
    args = parser.parse_args(argv)
    try:
        html_text = Path(args.page).read_bytes().decode("utf-8", errors="replace")
        if args.mode == "item":
            print(json.dumps(item_facts(load_next_data(html_text)), ensure_ascii=False, indent=2))
            return 0
        profile = load_profile(args.profile) if args.profile else None
        rows, summary = extract(load_next_data(html_text), args.mode, profile)
    except (ValueError, OSError, KeyError) as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 2
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))
    print(json.dumps(summary, ensure_ascii=False), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
