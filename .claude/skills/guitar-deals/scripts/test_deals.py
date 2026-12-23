"""Tests for deals.py. Pure local logic with an in-memory SQLite DB; no network."""
from __future__ import annotations

import unittest

import deals

RULES = deals.load_rules()
T0 = 1_700_000_000.0
DAY = deals.DAY


def listing(item_id, price, *, brand="Fender", model="Stratocaster", tier="mij", title=None, **extra):
    return {
        "platform": "digimart", "item_id": str(item_id), "price_jpy": price, "brand": brand,
        "model_family": model, "origin_tier": tier, "title": title or f"{brand} {model} #{item_id}",
        "url": f"https://example.test/{item_id}", **extra,
    }


def flagged(summary, flag):
    return sorted(c["item_id"] for c in summary["changes"][flag])


class DealsTests(unittest.TestCase):
    def setUp(self):
        self.conn = deals.connect(":memory:")

    def ingest(self, rows, *, now=T0, **kw):
        return deals.ingest(self.conn, rows, RULES, now=now, **kw)

    def seed_comps(self, prices, **kw):
        self.ingest([listing(i, p, **kw) for i, p in enumerate(prices, start=100)])

    # ---- diff -----------------------------------------------------------------------------

    def test_new_then_unchanged_then_price_drop_and_raise(self):
        self.assertEqual(flagged(self.ingest([listing(1, 100000), listing(2, 90000)]), "new"), ["1", "2"])
        again = self.ingest([listing(1, 100000), listing(2, 90000)], now=T0 + DAY)
        self.assertEqual(flagged(again, "unchanged"), ["1", "2"])
        moved = self.ingest([listing(1, 80000), listing(2, 95000)], now=T0 + 2 * DAY)
        self.assertEqual(flagged(moved, "price_dropped"), ["1"])
        self.assertEqual(flagged(moved, "price_raised"), ["2"])
        history = self.conn.execute("SELECT price_jpy FROM price_history WHERE item_id='1' ORDER BY seen_at").fetchall()
        self.assertEqual([p for (p,) in history], [100000, 80000])

    def test_listings_are_keyed_by_platform_and_item_id(self):
        other = listing(1, 50000)
        other["platform"] = "mercari"
        self.ingest([listing(1, 100000), other])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0], 2)

    def test_bad_rows_are_rejected_not_fatal(self):
        bad_price = listing(2, -5)
        bad_tier = listing(3, 1000, tier="usa")
        missing = {"platform": "digimart", "item_id": "4", "price_jpy": 1000}
        result = self.ingest([listing(1, 100000), bad_price, bad_tier, missing])
        self.assertEqual(result["counts"]["new"], 1)
        self.assertEqual(result["counts"]["rejected"], 3)

    def test_ended_requires_complete_scope_and_only_ends_that_scope(self):
        self.ingest([listing(1, 100000), listing(2, 90000)], scope="stratocaster")
        self.ingest([listing(3, 70000)], scope="telecaster")
        partial = self.ingest([listing(1, 100000)], scope="stratocaster", now=T0 + DAY)
        self.assertEqual(partial["changes"]["ended"], [], "a partial run must never end anything")
        complete = self.ingest([listing(1, 100000)], scope="stratocaster", complete=True, now=T0 + 2 * DAY)
        self.assertEqual(flagged(complete, "ended"), ["2"])
        status = dict(self.conn.execute("SELECT item_id, status FROM listings"))
        self.assertEqual(status, {"1": "active", "2": "ended", "3": "active"})

    def test_complete_without_scope_or_with_empty_run_is_refused(self):
        with self.assertRaises(ValueError):
            self.ingest([listing(1, 100000)], complete=True)
        with self.assertRaises(ValueError):
            self.ingest([], scope="stratocaster", complete=True)

    def test_relisted_item_becomes_active_again(self):
        self.ingest([listing(1, 100000)], scope="s")
        self.ingest([listing(9, 1000)], scope="s", complete=True, now=T0 + DAY)
        back = self.ingest([listing(1, 100000)], scope="s", now=T0 + 2 * DAY)
        self.assertEqual(flagged(back, "relisted"), ["1"])

    def test_sold_listing_records_sold_price(self):
        self.ingest([listing(1, 100000)])
        sold = self.ingest([listing(1, 92000, status="sold")], now=T0 + DAY)
        self.assertEqual(flagged(sold, "sold"), ["1"])
        row = self.conn.execute("SELECT status, sold_price_jpy FROM listings WHERE item_id='1'").fetchone()
        self.assertEqual(row, ("sold", 92000))

    # ---- buckets and baselines ------------------------------------------------------------

    def test_junk_goes_to_separate_bucket_and_does_not_skew_normal_comps(self):
        self.seed_comps([100000, 100000, 100000])
        self.ingest([
            listing(1, 5000, title="Fender Stratocaster ジャンク"),
            listing(2, 8000, title="Strat BODY ONLY"),
            listing(3, 12000, title="Stratocaster neck only"),
            listing(4, 30000, title="Fender Stratocaster replica"),
        ])
        by_bucket = {b["bucket"]: b for b in deals.baselines(self.conn, RULES, now=T0)}
        self.assertEqual(by_bucket["normal"]["asking"]["median"], 100000)
        self.assertEqual(by_bucket["normal"]["asking"]["n"], 3)
        self.assertEqual(by_bucket["junk"]["asking"]["n"], 4)

    def test_median_and_iqr(self):
        self.seed_comps([100, 200, 300, 400, 500])
        (base,) = deals.baselines(self.conn, RULES, now=T0)
        self.assertEqual(base["asking"], {"n": 5, "median": 300, "q1": 200, "q3": 400, "iqr": 200})

    def test_origin_tiers_are_baselined_separately(self):
        self.seed_comps([100000] * 5, tier="mij")
        self.ingest([listing(200 + i, 300000, tier="us") for i in range(5)])
        medians = {b["origin_tier"]: b["asking"]["median"] for b in deals.baselines(self.conn, RULES, now=T0)}
        self.assertEqual(medians, {"mij": 100000, "us": 300000})

    def test_rolling_window_drops_stale_listings(self):
        self.seed_comps([100000] * 5)
        self.assertEqual(len(deals.baselines(self.conn, RULES, now=T0 + 10 * DAY)), 1)
        self.assertEqual(deals.baselines(self.conn, RULES, now=T0 + 120 * DAY), [])

    def test_sold_prices_tracked_separately_from_asking(self):
        self.seed_comps([100000] * 3)
        self.ingest([listing(1, 80000, status="sold"), listing(2, 90000, status="sold")], now=T0 + DAY)
        (base,) = deals.baselines(self.conn, RULES, now=T0 + DAY)
        self.assertEqual(base["asking"]["median"], 100000)
        self.assertEqual(base["sold"], {"n": 2, "median": 85000, "q1": 82500, "q3": 87500, "iqr": 5000})

    # ---- candidates -----------------------------------------------------------------------

    def test_threshold_is_inclusive_at_75_percent(self):
        self.seed_comps([100000] * 5)
        self.ingest([listing(1, 75000), listing(2, 75001)], now=T0 + DAY)
        got = deals.candidates(self.conn, RULES, now=T0 + DAY)
        self.assertEqual([c["item_id"] for c in got["candidates"]], ["1"])

    def test_no_alerts_until_enough_samples(self):
        self.seed_comps([100000] * 3)
        self.ingest([listing(1, 10000)], now=T0 + DAY)  # 4 comps total, below min_samples=5
        got = deals.candidates(self.conn, RULES, now=T0 + DAY)
        self.assertEqual(got["candidates"], [])
        self.assertEqual(got["insufficient_baseline"], 4)

    def test_junk_and_ended_never_become_candidates(self):
        self.seed_comps([100000] * 5)
        self.ingest([listing(1, 1000, title="Fender Stratocaster ジャンク"), listing(2, 1000)], scope="s")
        self.ingest([listing(3, 100000)], scope="s", complete=True, now=T0 + DAY)  # ends 1 and 2
        self.assertEqual(deals.candidates(self.conn, RULES, now=T0 + DAY)["candidates"], [])

    def test_allowlist_filters_brand_and_model(self):
        self.seed_comps([100000] * 5)
        self.seed_comps([100000] * 5, brand="Gibson", model="Les Paul")
        self.ingest([listing(1, 50000), listing(2, 50000, brand="Gibson", model="Les Paul")], now=T0 + DAY)
        rules = {**RULES, "allowlist": [{"brand": "Gibson"}]}
        got = deals.candidates(self.conn, rules, now=T0 + DAY)
        self.assertEqual({c["brand"] for c in got["candidates"]}, {"gibson"})

    def test_us_listing_is_not_compared_against_mij_prices(self):
        self.seed_comps([100000] * 5, tier="mij")
        self.ingest([listing(1, 120000, tier="us")], now=T0 + DAY)  # cheap vs MIJ-median? no tier peers
        got = deals.candidates(self.conn, RULES, now=T0 + DAY)
        self.assertEqual(got["candidates"], [])

    def test_candidates_sorted_by_best_discount_and_limited(self):
        self.seed_comps([100000] * 5)
        self.ingest([listing(1, 70000), listing(2, 50000), listing(3, 60000)], now=T0 + DAY)
        got = deals.candidates(self.conn, RULES, top=2, now=T0 + DAY)
        self.assertEqual([c["item_id"] for c in got["candidates"]], ["2", "3"])

    def test_mark_alerted_prevents_repeats_until_price_drops_further(self):
        self.seed_comps([100000] * 5)
        self.ingest([listing(1, 70000)], now=T0 + DAY)
        first = deals.candidates(self.conn, RULES, mark_alerted=True, now=T0 + DAY)
        self.assertEqual(len(first["candidates"]), 1)
        self.assertEqual(deals.candidates(self.conn, RULES, now=T0 + 2 * DAY)["candidates"], [])
        self.ingest([listing(1, 60000)], now=T0 + 2 * DAY)
        again = deals.candidates(self.conn, RULES, now=T0 + 2 * DAY)
        self.assertEqual([c["price_jpy"] for c in again["candidates"]], [60000])


if __name__ == "__main__":
    unittest.main()
