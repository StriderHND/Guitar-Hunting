"""Tests for extract_yahoo using small synthetic pages shaped like Yahoo's embedded results JSON."""
from __future__ import annotations

import json
import unittest

import extract_yahoo as ey

BODY_PATH = [
    {"id": 22436, "name": "楽器、器材"}, {"id": 22476, "name": "ギター"}, {"id": 22488, "name": "エレキギター"},
    {"id": 1, "name": "本体"}, {"id": 2, "name": "フェンダー"}, {"id": 3, "name": "JAPAN"}, {"id": 4, "name": "ストラトキャスター"},
]
PARTS_PATH = BODY_PATH[:3] + [{"id": 9, "name": "パーツ"}, {"id": 10, "name": "ブリッジ"}]


def item(auction_id="c1256982026", **over):
    base = {
        "auctionId": auction_id, "title": "Fender Japan ST57 フェンダー", "price": 54980, "buyNowPrice": 55000,
        "bidCount": 0, "endTime": "2026-12-23T23:30:34+09:00", "isFixedPrice": False, "isNoPrice": False,
        "itemCondition": "USED40", "categoryPath": BODY_PATH,
        "seller": {"displayName": "SHOULD-NEVER-APPEAR", "id": "x"}, "imageUrl": "https://img.example/x.jpg",
    }
    return {**base, **over}


def page(items, total=450):
    data = {"props": {"pageProps": {"initialState": {"search": {"items": {
        "listing": {"totalResultsAvailable": total, "items": items},
        "featuredListing": {"items": [item("ad0000001", title="SPONSORED")]},
    }}}}}}
    return f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></html>'


def run(items, mode="open", total=450):
    return ey.extract(ey.load_next_data(page(items, total)), mode)


class ExtractYahooTests(unittest.TestCase):
    def test_open_listing_maps_to_normalized_row(self):
        (row,), summary = run([item()])
        self.assertEqual(row, {
            "platform": "yahoo-auctions", "item_id": "c1256982026",
            "url": "https://auctions.yahoo.co.jp/jp/auction/c1256982026",
            "title": "Fender Japan ST57 フェンダー", "brand": "fender", "model_family": "stratocaster",
            "origin_tier": "mij", "price_jpy": 54980, "condition": "USED40", "format": "auction",
            "ends_at": "2026-12-23T23:30:34+09:00", "status": "active",
        })
        self.assertEqual((summary["total_available"], summary["emitted"]), (450, 1))

    def test_seller_images_and_ads_are_never_emitted(self):
        rows, _ = run([item()])
        blob = json.dumps(rows, ensure_ascii=False)
        self.assertNotIn("SHOULD-NEVER-APPEAR", blob)
        self.assertNotIn("img.example", blob)
        self.assertNotIn("SPONSORED", blob)

    def test_fixed_price_flag_sets_format(self):
        (row,), _ = run([item(isFixedPrice=True)])
        self.assertEqual(row["format"], "fixed")

    def test_closed_mode_marks_sold_and_skips_unsold(self):
        rows, summary = run([item("a1234567", bidCount=7, price=99000), item("b1234567", bidCount=0)], mode="closed")
        self.assertEqual([(r["item_id"], r["status"], r["price_jpy"]) for r in rows], [("a1234567", "sold", 99000)])
        self.assertEqual(summary["skipped"]["unsold"], 1)

    def test_parts_categories_are_skipped(self):
        rows, summary = run([item("p1234567", categoryPath=PARTS_PATH), item()])
        self.assertEqual(len(rows), 1)
        self.assertEqual(summary["skipped"]["parts"], 1)

    def test_unclassified_when_category_has_no_brand_or_model(self):
        generic = BODY_PATH[:4]  # ...> 本体 with nothing after it
        (row,), summary = run([item(categoryPath=generic)])
        self.assertEqual((row["brand"], row["model_family"], row["origin_tier"]), ("unknown", "unknown", "unknown"))
        self.assertEqual(summary["unclassified"], 1)

    def test_unmapped_names_pass_through_casefolded(self):
        path = BODY_PATH[:4] + [{"id": 5, "name": "SomeBrand"}, {"id": 6, "name": "Odd Model"}]
        (row,), _ = run([item(categoryPath=path)])
        self.assertEqual((row["brand"], row["model_family"], row["origin_tier"]), ("somebrand", "odd model", "unknown"))

    def test_bad_rows_are_skipped_and_counted(self):
        rows, summary = run([
            item("../etc/passwd"), item(auctionId=None), item("n1234567", price=None),
            item("z1234567", isNoPrice=True), item("d1234567"), item("d1234567"),
        ])
        self.assertEqual([r["item_id"] for r in rows], ["d1234567"])
        self.assertEqual(
            {k: v for k, v in summary["skipped"].items() if v},
            {"no_price": 2, "bad_item": 2, "duplicate": 1},
        )

    def test_page_without_results_raises(self):
        with self.assertRaises(ValueError):
            ey.load_next_data("<html><title>Just a moment...</title></html>")
        with self.assertRaises(ValueError):
            ey.extract({"props": {}}, "open")

    def test_title_contradicting_japan_category_distrusts_origin(self):
        rows, summary = run([
            item("k1234567", title="Fender Stratocaster Squier Series 韓国製"),
            item("m1234567", title="Fender Japan Stratocaster Made in USA neck"),
            item("j1234567", title="Fender Japan ST62-US Crafted in Japan"),   # "US" is a model code, not an origin
        ])
        self.assertEqual({r["item_id"]: r["origin_tier"] for r in rows},
                         {"k1234567": "unknown", "m1234567": "unknown", "j1234567": "mij"})
        self.assertEqual(summary["origin_distrusted"], 2)

    def test_other_category_is_not_a_brand(self):
        path = BODY_PATH[:4] + [{"id": 7, "name": "その他"}]
        (row,), summary = run([item(categoryPath=path)])
        self.assertEqual((row["brand"], row["model_family"]), ("unknown", "unknown"))
        self.assertEqual(summary["unclassified"], 1)

    # ---- hunt profiles --------------------------------------------------------------------

    def tyler(self, title, names=("楽器、器材", "ギター", "エレキギター", "本体", "その他")):
        """Classify one title with the real james-tyler profile; returns (verdict, brand, model, origin)."""
        profile = ey.load_profile("james-tyler")
        base = {"brand": "unknown", "model_family": "unknown", "origin_tier": "unknown"}
        verdict, out = ey.apply_profile(base, title, profile, list(names))
        return (verdict, *(out[k] for k in ("brand", "model_family", "origin_tier"))) if out else (verdict,)

    def test_james_tyler_profile_on_real_titles(self):
        cases = {
            "James Tyler Japan Studio Elite HD Trans Blue メイプル指板 2019年製 エレキギター": ("ok", "james tyler", "studio elite", "mij"),
            "James Tyler Studio Standard 初期日本製 MIJ 旧製造モデル": ("ok", "james tyler", "studio standard", "mij"),
            "【G】JAMES TYLER Studio Elite Series エレキギター ジェームスタイラー": ("ok", "james tyler", "studio elite", "unknown"),
            "【C】JAMES TYLER USA Classic SSS エレキギター #1039 ジェームスタイラー": ("ok", "james tyler", "classic", "us"),
            "James Tyler Classic": ("ok", "james tyler", "classic", "unknown"),
            "James Tyler Japan custom blue shmear #2": ("ok", "james tyler", "unknown", "mij"),
            "ジェームス・タイラー Studio Elite 日本製": ("ok", "james tyler", "studio elite", "mij"),
            "ジェイムズタイラー エレキギター": ("ok", "james tyler", "unknown", "unknown"),
        }
        for title, expected in cases.items():
            self.assertEqual(self.tyler(title), expected, title)

    def test_profile_excludes_variax_and_drops_unrelated_brands(self):
        self.assertEqual(self.tyler("Line6 James Tyler Variax JTV-69"), ("excluded",))
        self.assertEqual(self.tyler("Line 6 James Tyler ジェームス・タイラー Variax JTV-89F"), ("excluded",))
        self.assertEqual(self.tyler("Fernandes Burny ストラト"), ("outside",))

    def test_conflicting_origin_cues_become_unknown(self):
        self.assertEqual(self.tyler("James Tyler USA Classic (Japan import)")[3], "unknown")

    def test_origin_cues_next_to_japanese_text(self):
        # \b does not see a boundary between ASCII and CJK characters, so these once came out 'unknown'.
        self.assertEqual(self.tyler("JAMES TYLER StudioEliteHD 2009年USA製")[3], "us")
        self.assertEqual(self.tyler("James Tyler Classic ◆Made in U.S.A. 1997年製")[3], "us")
        self.assertEqual(self.tyler("James Tyler Studio Elite MIJ美品")[3], "mij")
        self.assertEqual(self.tyler("James Tyler Studio Elite 日本製")[3], "mij")
        self.assertEqual(self.tyler("James Tyler Studio Elite HD, thousand dollar case")[3], "unknown")  # "usa" inside "thousand"

    def test_profile_drops_records_accessories_and_other_brands_that_name_drop(self):
        name_drop = "James Tyler Studio Elite"
        self.assertEqual(self.tyler(name_drop, ("音楽", "レコード", "クラシック", "声楽")), ("outside",))
        self.assertEqual(self.tyler(name_drop, ("音楽", "CD", "ロック、ポップス（洋楽）")), ("outside",))
        self.assertEqual(self.tyler("james tyler USA 付属調整器具一式", ("楽器、器材", "ギター", "エレキギター", "その他")), ("outside",))
        profile = ey.load_profile("james-tyler")
        prs = {"brand": "prs", "model_family": "unknown", "origin_tier": "unknown"}
        self.assertEqual(ey.apply_profile(prs, "PRS Custom 22 検索 James Tyler", profile, ["本体", "PRS"]), ("outside", None))
        self.assertEqual(self.tyler(name_drop, ("楽器、器材", "ギター", "エレキギター", "本体"))[0], "ok")

    def test_profile_applies_through_extract_and_is_counted(self):
        profile = ey.load_profile("james-tyler")
        path = BODY_PATH[:4] + [{"id": 7, "name": "その他"}]
        rows, summary = ey.extract(
            ey.load_next_data(page([
                item("t1234567", title="James Tyler Japan Studio Elite", categoryPath=path),
                item("v1234567", title="Line 6 James Tyler Variax JTV-69", categoryPath=path),
                item("f1234567", title="Fernandes Burny ST", categoryPath=path),
            ])),
            "open", profile,
        )
        self.assertEqual([(r["item_id"], r["brand"], r["model_family"], r["origin_tier"]) for r in rows],
                         [("t1234567", "james tyler", "studio elite", "mij")])
        self.assertEqual((summary["skipped"]["excluded_by_profile"], summary["skipped"]["outside_profile"]), (1, 1))
        self.assertEqual(summary["unclassified"], 0)

    def test_item_page_facts_exclude_seller_and_images(self):
        detail = {
            "auctionId": "b1256857022", "title": "James Tyler Japan Studio Elite", "price": 330000, "initPrice": 330000,
            "bids": 0, "biddersNum": 0, "watchListNum": 23, "conditionName": "やや傷や汚れあり",
            "endTime": "2026-12-23T22:15:35+09:00", "isAutomaticExtension": True, "isWorldwideDelivery": False,
            "itemReturnable": {"allowed": False}, "chargeForShipping": "winner",
            "category": {"path": [{"name": "楽器、器材"}, {"name": "ギター"}, {"name": "本体"}]},
            "descriptionHtml": "状態は良好です<br>シリアル J20123 &amp; ケース<br><br><br><p>送料別</p>",
            "seller": {"displayName": "SHOULD-NEVER-APPEAR"}, "img": [{"image": "https://img.example/a.jpg"}],
        }
        data = {"props": {"pageProps": {"initialState": {"item": {"detail": {"item": detail}}}}}}
        page_html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script>'
        facts = ey.item_facts(ey.load_next_data(page_html))
        self.assertEqual((facts["item_id"], facts["bids"], facts["watchers"], facts["returnable"]), ("b1256857022", 0, 23, False))
        self.assertEqual(facts["category"], ["楽器、器材", "ギター", "本体"])
        self.assertEqual(facts["description_text"], "状態は良好です\nシリアル J20123 & ケース\n送料別")
        blob = json.dumps(facts, ensure_ascii=False)
        self.assertNotIn("SHOULD-NEVER-APPEAR", blob)
        self.assertNotIn("img.example", blob)
        with self.assertRaises(ValueError):
            ey.item_facts({"props": {}})

    def test_rows_flow_into_the_store(self):
        import deals
        rows, _ = run([item(), item("q1234567", isFixedPrice=True, price=80000)])
        conn = deals.connect(":memory:")
        result = deals.ingest(conn, rows, deals.load_rules(), scope="fender japan stratocaster")
        self.assertEqual(result["counts"]["new"], 2)
        self.assertEqual(result["counts"]["rejected"], 0)


if __name__ == "__main__":
    unittest.main()
