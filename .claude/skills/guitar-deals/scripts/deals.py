#!/usr/bin/env python3
"""Deal store for the guitar-deals skill: dedupe/diff, baselines, and deal scoring.

This script never touches the network. Pages are fetched by scrapers/polite_fetch.py and read
by Claude, who emits normalized listings (one JSON object per line, see SKILL.md). This script
does the deterministic parts so the numbers are reproducible:

  ingest      upsert listings keyed by (platform, item_id); flag new / price_dropped /
              price_raised / relisted / sold / ended
  baselines   rolling median + IQR of asking prices per (brand, model_family, origin_tier),
              with junk/body-only/neck-only listings in their own bucket so they never skew
              comps; sold prices are tracked separately where a site exposes them
  candidates  listings priced at or below threshold * rolling median, after the allowlist,
              hard exclusions and minimum-sample checks

Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics
import sys
import time
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = SKILL_DIR.parents[2]  # <repo>/.claude/skills/guitar-deals
DEFAULT_RULES = SKILL_DIR / "config" / "rules.json"
DEFAULT_DB = Path(os.environ.get("GH_DB", REPO_ROOT / "data" / "deals.sqlite"))

DAY = 86400
TIERS = {"us", "mij", "import", "unknown"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
  platform TEXT NOT NULL,
  item_id TEXT NOT NULL,
  scope TEXT NOT NULL DEFAULT '',
  url TEXT, title TEXT, condition TEXT,
  brand TEXT NOT NULL, model_family TEXT NOT NULL, origin_tier TEXT NOT NULL,
  bucket TEXT NOT NULL,                 -- 'normal' | 'junk'
  status TEXT NOT NULL,                 -- 'active' | 'ended' | 'sold'
  price_jpy INTEGER, first_price_jpy INTEGER, sold_price_jpy INTEGER,
  first_seen REAL, last_seen REAL, status_changed REAL,
  alerted_price_jpy INTEGER,
  PRIMARY KEY (platform, item_id)
);
CREATE TABLE IF NOT EXISTS price_history (
  platform TEXT NOT NULL, item_id TEXT NOT NULL, seen_at REAL NOT NULL, price_jpy INTEGER NOT NULL
);
"""


def connect(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    return conn


def load_rules(path: Path = DEFAULT_RULES) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


# ---- normalization ------------------------------------------------------------------------


def classify(text: str, rules: dict) -> str:
    """'junk' if the listing text contains a hard-exclusion keyword, else 'normal'."""
    haystack = text.casefold()
    return "junk" if any(k.casefold() in haystack for k in rules["exclude_keywords"]) else "normal"


def normalize(raw: dict, rules: dict) -> dict:
    """Validate one raw listing. Raises ValueError with a human-readable reason."""
    if not isinstance(raw, dict):
        raise ValueError("listing must be a JSON object")
    for field in ("platform", "item_id", "price_jpy", "brand", "model_family"):
        if raw.get(field) in (None, ""):
            raise ValueError(f"missing required field '{field}'")
    price = raw["price_jpy"]
    if isinstance(price, bool) or not isinstance(price, (int, float)) or price <= 0:
        raise ValueError("price_jpy must be a positive number")
    tier = str(raw.get("origin_tier", "unknown")).strip().casefold()
    if tier not in TIERS:
        raise ValueError(f"origin_tier must be one of {sorted(TIERS)}, got '{tier}'")
    status = str(raw.get("status", "active")).strip().casefold()
    if status not in ("active", "sold"):
        raise ValueError("status must be 'active' or 'sold'")
    title = str(raw.get("title", "")).strip()
    condition = str(raw.get("condition", "")).strip()
    return {
        "platform": str(raw["platform"]).strip().casefold(),
        "item_id": str(raw["item_id"]).strip(),
        "url": str(raw.get("url", "")).strip(),
        "title": title,
        "condition": condition,
        "brand": str(raw["brand"]).strip().casefold(),
        "model_family": str(raw["model_family"]).strip().casefold(),
        "origin_tier": tier,
        "status": status,
        "price": int(price),
        "bucket": classify(f"{title} {condition}", rules),
    }


# ---- ingest / diff ------------------------------------------------------------------------


def ingest(conn, rows, rules, *, scope: str = "", complete: bool = False, now: float | None = None) -> dict:
    """Upsert `rows` and return what changed.

    `complete=True` asserts this run covered EVERY result for `scope`; only then are active
    listings in that scope that did not show up marked 'ended'. A partial scrape must never
    pass it, or unseen listings would be wrongly reported as gone.
    """
    now = time.time() if now is None else now
    if complete and not scope:
        raise ValueError("complete runs need a scope (e.g. the search query) so only that slice can end")
    flags = {k: [] for k in ("new", "price_dropped", "price_raised", "relisted", "sold", "ended", "unchanged")}
    rejected: list[dict] = []
    seen: dict[str, set[str]] = {}

    for index, raw in enumerate(rows):
        try:
            row = normalize(raw, rules)
        except (ValueError, TypeError) as err:
            rejected.append({"row": index, "reason": str(err)})
            continue
        key = (row["platform"], row["item_id"])
        seen.setdefault(row["platform"], set()).add(row["item_id"])
        params = {**row, "scope": scope, "now": now}
        sold = row["status"] == "sold"
        params["sold_price"] = row["price"] if sold else None

        current = conn.execute(
            "SELECT price_jpy, status FROM listings WHERE platform=? AND item_id=?", key
        ).fetchone()

        if current is None:
            conn.execute(
                """INSERT INTO listings (platform,item_id,scope,url,title,condition,brand,model_family,
                       origin_tier,bucket,status,price_jpy,first_price_jpy,sold_price_jpy,
                       first_seen,last_seen,status_changed)
                   VALUES (:platform,:item_id,:scope,:url,:title,:condition,:brand,:model_family,
                       :origin_tier,:bucket,:status,:price,:price,:sold_price,:now,:now,:now)""",
                params,
            )
            conn.execute("INSERT INTO price_history VALUES (?,?,?,?)", (*key, now, row["price"]))
            flag = "sold" if sold else "new"
        else:
            old_price, old_status = current
            if sold:
                flag = "sold" if old_status != "sold" else "unchanged"
            elif old_status != "active":
                flag = "relisted"
            elif row["price"] < old_price:
                flag = "price_dropped"
            elif row["price"] > old_price:
                flag = "price_raised"
            else:
                flag = "unchanged"
            conn.execute(
                """UPDATE listings SET scope=:scope, url=:url, title=:title, condition=:condition,
                       brand=:brand, model_family=:model_family, origin_tier=:origin_tier,
                       bucket=:bucket, price_jpy=:price,
                       sold_price_jpy=COALESCE(:sold_price, sold_price_jpy),
                       status_changed=CASE WHEN status != :status THEN :now ELSE status_changed END,
                       status=:status, last_seen=:now
                   WHERE platform=:platform AND item_id=:item_id""",
                params,
            )
            if row["price"] != old_price:
                conn.execute("INSERT INTO price_history VALUES (?,?,?,?)", (*key, now, row["price"]))
        flags[flag].append({"platform": row["platform"], "item_id": row["item_id"], "title": row["title"], "price_jpy": row["price"]})

    if complete:
        if not seen:
            raise ValueError("refusing to end listings based on an empty run (likely a failed scrape)")
        for platform, ids in seen.items():
            for item_id, title, price in conn.execute(
                "SELECT item_id, title, price_jpy FROM listings WHERE platform=? AND scope=? AND status='active'",
                (platform, scope),
            ).fetchall():
                if item_id not in ids:
                    conn.execute(
                        "UPDATE listings SET status='ended', status_changed=? WHERE platform=? AND item_id=?",
                        (now, platform, item_id),
                    )
                    flags["ended"].append({"platform": platform, "item_id": item_id, "title": title, "price_jpy": price})

    conn.commit()
    return {"counts": {k: len(v) for k, v in flags.items()} | {"rejected": len(rejected)}, "changes": flags, "rejected": rejected}


# ---- baselines ----------------------------------------------------------------------------


def _stats(values: list[float]) -> dict:
    ordered = sorted(values)
    if len(ordered) >= 2:
        q1, _, q3 = statistics.quantiles(ordered, n=4, method="inclusive")
    else:
        q1 = q3 = ordered[0]
    return {"n": len(ordered), "median": statistics.median(ordered), "q1": q1, "q3": q3, "iqr": q3 - q1}


def baselines(conn, rules, now: float | None = None) -> list[dict]:
    """Asking-price stats per (brand, model_family, origin_tier, bucket) over the rolling window,
    plus sold-price stats where sold listings exist. Each listing counts once, at its latest price."""
    now = time.time() if now is None else now
    cutoff = now - rules["rolling_days"] * DAY
    groups: dict[tuple, dict[str, list[float]]] = {}
    for brand, model, tier, bucket, status, price, sold_price, changed in conn.execute(
        "SELECT brand, model_family, origin_tier, bucket, status, price_jpy, sold_price_jpy, status_changed "
        "FROM listings WHERE last_seen >= ?",
        (cutoff,),
    ):
        entry = groups.setdefault((brand, model, tier, bucket), {"asking": [], "sold": []})
        if status == "sold" and sold_price and changed >= cutoff:
            entry["sold"].append(sold_price)
        elif status in ("active", "ended") and price:
            entry["asking"].append(price)
    out = []
    for (brand, model, tier, bucket), data in sorted(groups.items()):
        if not data["asking"] and not data["sold"]:
            continue
        item = {"brand": brand, "model_family": model, "origin_tier": tier, "bucket": bucket}
        item["asking"] = _stats(data["asking"]) if data["asking"] else None
        item["sold"] = _stats(data["sold"]) if data["sold"] else None
        out.append(item)
    return out


# ---- scoring ------------------------------------------------------------------------------


def _allowed(brand: str, model: str, allowlist: list[dict]) -> bool:
    """Empty allowlist = everything allowed. Entries may omit brand or model_family (wildcard)."""
    if not allowlist:
        return True
    return any(
        entry.get("brand", brand).casefold() == brand and entry.get("model_family", model).casefold() == model
        for entry in allowlist
    )


def candidates(conn, rules, *, top: int | None = None, mark_alerted: bool = False, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    stats = {
        (b["brand"], b["model_family"], b["origin_tier"]): b["asking"]
        for b in baselines(conn, rules, now)
        if b["bucket"] == "normal" and b["asking"]
    }
    found, insufficient, considered = [], 0, 0
    for row in conn.execute(
        """SELECT platform, item_id, url, title, brand, model_family, origin_tier, price_jpy,
                  first_price_jpy, first_seen, alerted_price_jpy
           FROM listings WHERE status='active' AND bucket='normal'"""
    ):
        platform, item_id, url, title, brand, model, tier, price, first_price, first_seen, alerted = row
        if not _allowed(brand, model, rules.get("allowlist", [])):
            continue
        considered += 1
        base = stats.get((brand, model, tier))
        if base is None or base["n"] < rules["min_samples"]:
            insufficient += 1
            continue
        ratio = price / base["median"]
        if ratio <= rules["threshold"] and (alerted is None or price < alerted):
            found.append(
                {
                    "platform": platform, "item_id": item_id, "url": url, "title": title,
                    "brand": brand, "model_family": model, "origin_tier": tier,
                    "price_jpy": price, "first_price_jpy": first_price,
                    "median_jpy": round(base["median"]), "ratio": round(ratio, 3),
                    "discount_pct": round((1 - ratio) * 100, 1), "n_comps": base["n"],
                    "first_seen": first_seen,
                }
            )
    found.sort(key=lambda c: c["ratio"])
    found = found[: top or rules.get("top_n", 20)]
    if mark_alerted:
        for c in found:
            conn.execute(
                "UPDATE listings SET alerted_price_jpy=? WHERE platform=? AND item_id=?",
                (c["price_jpy"], c["platform"], c["item_id"]),
            )
        conn.commit()
    return {"candidates": found, "considered": considered, "insufficient_baseline": insufficient, "threshold": rules["threshold"]}


# ---- CLI ----------------------------------------------------------------------------------


def _read_rows(source: str) -> list:
    text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument("--rules", default=str(DEFAULT_RULES))
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ingest = sub.add_parser("ingest", help="upsert normalized listings (JSONL file or '-' for stdin)")
    p_ingest.add_argument("source")
    p_ingest.add_argument("--scope", default="", help="the search/category this run covered, e.g. the query")
    p_ingest.add_argument("--complete", action="store_true", help="this run covered EVERY result for --scope")

    sub.add_parser("baselines", help="print rolling median/IQR per (brand, model_family, origin_tier)")

    p_cand = sub.add_parser("candidates", help="print listings at or below threshold * rolling median")
    p_cand.add_argument("--top", type=int)
    p_cand.add_argument("--mark-alerted", action="store_true", help="remember these so they are not repeated")

    args = parser.parse_args(argv)
    rules = load_rules(Path(args.rules))
    conn = connect(args.db)
    try:
        if args.cmd == "ingest":
            result = ingest(conn, _read_rows(args.source), rules, scope=args.scope, complete=args.complete)
        elif args.cmd == "baselines":
            result = baselines(conn, rules)
        else:
            result = candidates(conn, rules, top=args.top, mark_alerted=args.mark_alerted)
    except (ValueError, json.JSONDecodeError) as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
