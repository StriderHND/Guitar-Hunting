"""Tests for polite_fetch. They use an in-memory fake transport, so no sockets or real sites."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import polite_fetch as pf

HOST = "shop.example"
ROBOTS_OK = (200, {}, b"User-agent: *\nDisallow: /private/\n")


class FakeTransport:
    """Maps URL -> (status, headers, body) and records every request that gets 'sent'."""

    def __init__(self, routes):
        self.routes = routes
        self.requests: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url, headers):
        self.requests.append((url, headers))
        return self.routes.get(url, (404, {}, b"not found"))

    @property
    def urls(self):
        return [url for url, _ in self.requests]


def u(path, host=HOST):
    return f"https://{host}{path}"


class PoliteFetchTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def fetcher(self, routes, hosts=(HOST,), **kw):
        transport = FakeTransport(routes)
        fetcher = pf.PoliteFetcher(set(hosts), state_dir=self.state, min_delay=0, transport=transport, **kw)
        return fetcher, transport

    def test_sends_honest_user_agent(self):
        fetcher, transport = self.fetcher({u("/robots.txt"): ROBOTS_OK, u("/ok"): (200, {}, b"hello")})
        self.assertEqual(fetcher.fetch(u("/ok")).body, b"hello")
        agents = {headers["User-Agent"] for _, headers in transport.requests}
        self.assertEqual(agents, {pf.USER_AGENT})
        self.assertTrue(pf.USER_AGENT.startswith("GuitarHuntingBot/"))
        self.assertNotIn("Mozilla", pf.USER_AGENT)

    def test_unapproved_host_is_refused_without_any_request(self):
        fetcher, transport = self.fetcher({u("/ok"): (200, {}, b"hello")}, hosts=())
        with self.assertRaises(pf.NotApproved):
            fetcher.fetch(u("/ok"))
        self.assertEqual(transport.requests, [])

    def test_host_match_is_exact_not_suffix(self):
        fetcher, transport = self.fetcher({}, hosts=("example",))
        with self.assertRaises(pf.NotApproved):
            fetcher.fetch(u("/ok"))
        self.assertEqual(transport.requests, [])

    def test_robots_disallow_is_honored(self):
        fetcher, transport = self.fetcher({u("/robots.txt"): ROBOTS_OK, u("/private/x"): (200, {}, b"secret")})
        with self.assertRaises(pf.DisallowedByRobots):
            fetcher.fetch(u("/private/x"))
        self.assertNotIn(u("/private/x"), transport.urls)

    def test_missing_robots_allows(self):
        fetcher, _ = self.fetcher({u("/robots.txt"): (404, {}, b""), u("/ok"): (200, {}, b"hi")})
        self.assertEqual(fetcher.fetch(u("/ok")).status, 200)

    def test_forbidden_robots_is_blocked_and_nothing_else_is_requested(self):
        fetcher, transport = self.fetcher({u("/robots.txt"): (403, {}, b"denied"), u("/ok"): (200, {}, b"hi")})
        with self.assertRaises(pf.Blocked):
            fetcher.fetch(u("/ok"))
        self.assertNotIn(u("/ok"), transport.urls)

    def test_unavailable_robots_fails_closed(self):
        fetcher, transport = self.fetcher({u("/robots.txt"): (500, {}, b"oops"), u("/ok"): (200, {}, b"hi")})
        with self.assertRaises(pf.DisallowedByRobots):
            fetcher.fetch(u("/ok"))
        self.assertNotIn(u("/ok"), transport.urls)

    def test_403_blocks_then_cools_down_without_retrying(self):
        fetcher, transport = self.fetcher({u("/robots.txt"): ROBOTS_OK, u("/page"): (403, {}, b"nope")})
        with self.assertRaises(pf.Blocked):
            fetcher.fetch(u("/page"))
        sent = len(transport.requests)
        with self.assertRaises(pf.Blocked):
            fetcher.fetch(u("/page"))
        self.assertEqual(len(transport.requests), sent, "cooldown must prevent any further request")

    def test_block_records_what_kind_of_no_it_was(self):
        page = b"<html><head><title>Just a moment...</title></head></html>"
        headers = {"Server": "cloudflare", "cf-mitigated": "challenge"}
        fetcher, _ = self.fetcher({u("/robots.txt"): ROBOTS_OK, u("/a"): (403, headers, page)})
        with self.assertRaises(pf.Blocked) as caught:
            fetcher.fetch(u("/a"))
        for expected in ("HTTP 403", "cf-mitigated=challenge", "served by Cloudflare", "Just a moment"):
            self.assertIn(expected, str(caught.exception))
        record = json.loads((self.state / f"blocked_{HOST}.json").read_text())
        self.assertEqual((record["status"], record["backend"]), (403, "http"))
        self.assertIn("Just a moment", record["detail"])

    def test_cooldown_survives_a_new_fetcher_instance(self):
        routes = {u("/robots.txt"): ROBOTS_OK, u("/page"): (429, {}, b"slow down")}
        first, _ = self.fetcher(routes)
        with self.assertRaises(pf.Blocked):
            first.fetch(u("/page"))
        second, transport = self.fetcher(routes)
        with self.assertRaises(pf.Blocked):
            second.fetch(u("/page"))
        self.assertEqual(transport.requests, [])

    def test_challenge_page_with_200_is_treated_as_blocked(self):
        body = b"<html><title>Just a moment...</title></html>"
        fetcher, _ = self.fetcher({u("/robots.txt"): ROBOTS_OK, u("/page"): (200, {}, body)})
        with self.assertRaises(pf.Blocked):
            fetcher.fetch(u("/page"))

    def test_cloudflare_mitigated_header_is_treated_as_blocked(self):
        routes = {u("/robots.txt"): ROBOTS_OK, u("/page"): (200, {"cf-mitigated": "challenge"}, b"x")}
        fetcher, _ = self.fetcher(routes)
        with self.assertRaises(pf.Blocked):
            fetcher.fetch(u("/page"))

    def test_redirect_to_unapproved_host_is_refused(self):
        routes = {
            u("/robots.txt"): ROBOTS_OK,
            u("/go"): (302, {"Location": "https://other.example/landing"}, b""),
            "https://other.example/landing": (200, {}, b"x"),
        }
        fetcher, transport = self.fetcher(routes)
        with self.assertRaises(pf.NotApproved):
            fetcher.fetch(u("/go"))
        self.assertNotIn("https://other.example/landing", transport.urls)

    def test_redirect_within_approved_host_is_followed_and_rechecked(self):
        routes = {
            u("/robots.txt"): ROBOTS_OK,
            u("/old"): (301, {"Location": "/private/new"}, b""),
            u("/private/new"): (200, {}, b"secret"),
        }
        fetcher, transport = self.fetcher(routes)
        with self.assertRaises(pf.DisallowedByRobots):
            fetcher.fetch(u("/old"))
        self.assertNotIn(u("/private/new"), transport.urls)

    def test_cache_prevents_second_request(self):
        fetcher, transport = self.fetcher({u("/robots.txt"): ROBOTS_OK, u("/ok"): (200, {}, b"hello")})
        first = fetcher.fetch(u("/ok"))
        second = fetcher.fetch(u("/ok"))
        self.assertFalse(first.from_cache)
        self.assertTrue(second.from_cache)
        self.assertEqual(transport.urls.count(u("/ok")), 1)

    def test_crawl_delay_is_respected(self):
        robots = (200, {}, b"User-agent: *\nCrawl-delay: 30\n")
        fetcher, _ = self.fetcher({u("/robots.txt"): robots, u("/ok"): (200, {}, b"hi")})
        with mock.patch.object(pf.time, "sleep") as sleep:
            fetcher.fetch(u("/ok"))
        self.assertEqual(fetcher._crawl_delay[HOST], 30.0)
        sleep.assert_called_once()
        self.assertTrue(29 <= sleep.call_args.args[0] <= 30, sleep.call_args)

    def test_approved_hosts_file_parsing(self):
        path = self.state / "approved.txt"
        self.assertEqual(pf.load_approved_hosts(path), set(), "a missing file approves nothing")
        path.write_text("# only comments\n\n   \n", encoding="utf-8")
        self.assertEqual(pf.load_approved_hosts(path), set(), "comments and blanks approve nothing")
        path.write_text("# note\nShop.Example  # trailing comment\nother.example:8080\n", encoding="utf-8")
        self.assertEqual(pf.load_approved_hosts(path), {"shop.example", "other.example:8080"})


class RobotsRulesTests(unittest.TestCase):
    def allowed(self, robots: str, path: str) -> bool:
        return pf.RobotsRules.parse(robots).can_fetch(f"https://x.test{path}")

    def test_wildcard_in_pattern_is_honored(self):
        robots = "User-agent: *\nDisallow: /search/*?*mode=\n"
        self.assertFalse(self.allowed(robots, "/search/search?p=strat&mode=2"))
        self.assertTrue(self.allowed(robots, "/search/search?p=strat"))

    def test_dollar_anchors_end_of_url(self):
        robots = "User-agent: *\nDisallow: /*.pdf$\n"
        self.assertFalse(self.allowed(robots, "/a/b.pdf"))
        self.assertTrue(self.allowed(robots, "/a/b.pdf.html"))

    def test_longest_match_wins_so_allow_exception_works(self):
        robots = "User-agent: *\nDisallow: /closedsearch/\nAllow: /closedsearch/closedsearch\n"
        self.assertTrue(self.allowed(robots, "/closedsearch/closedsearch?p=1"))
        self.assertFalse(self.allowed(robots, "/closedsearch/other"))

    def test_allow_wins_a_tie(self):
        self.assertTrue(self.allowed("User-agent: *\nDisallow: /x\nAllow: /x\n", "/x"))

    def test_plain_prefix_and_empty_disallow(self):
        self.assertFalse(self.allowed("User-agent: *\nDisallow: /members/\n", "/members/me"))
        self.assertTrue(self.allowed("User-agent: *\nDisallow:\n", "/anything"))
        self.assertFalse(self.allowed("User-agent: *\nDisallow: /\n", "/anything"))

    def test_our_named_group_overrides_star_group(self):
        robots = "User-agent: *\nDisallow: /\n\nUser-agent: GuitarHuntingBot\nDisallow: /private/\n"
        self.assertTrue(self.allowed(robots, "/ok"))
        self.assertFalse(self.allowed(robots, "/private/x"))

    def test_other_bots_groups_do_not_apply_to_us(self):
        robots = "User-agent: ClaudeBot\nDisallow: /\n\nUser-agent: *\nDisallow: /members/\n"
        self.assertTrue(self.allowed(robots, "/ok"))
        self.assertFalse(self.allowed(robots, "/members/x"))

    def test_split_star_groups_are_merged(self):
        robots = "User-agent: *\nDisallow: /a/\n\nUser-agent: Foo\nDisallow: /\n\nUser-agent: *\nDisallow: /b/\n"
        self.assertFalse(self.allowed(robots, "/a/1"))
        self.assertFalse(self.allowed(robots, "/b/1"))
        self.assertTrue(self.allowed(robots, "/c/1"))

    def test_comments_and_crawl_delay(self):
        rules = pf.RobotsRules.parse("User-agent: *  # everyone\nCrawl-delay: 12\nDisallow: /x # no\n")
        self.assertEqual(rules.crawl_delay, 12.0)
        self.assertFalse(rules.can_fetch("https://x.test/x"))

    def test_yahoo_shaped_robots(self):
        robots = (
            "User-agent: *\n"
            "Disallow: /members/\nDisallow: /search/advanced\n"
            "Disallow: /search/*?*mode=\nDisallow: /closedsearch/*?*istatus=\n"
            "Allow: /closedsearch/closedsearch\n"
        )
        self.assertTrue(self.allowed(robots, "/jp/auction/o1257325096"))
        self.assertTrue(self.allowed(robots, "/search/search?p=fender&va=fender"))
        self.assertFalse(self.allowed(robots, "/search/search?p=fender&mode=2"))
        self.assertFalse(self.allowed(robots, "/search/advanced?auccat=0"))
        self.assertFalse(self.allowed(robots, "/members/anything"))

    def test_deny_and_allow_everything(self):
        self.assertFalse(pf.RobotsRules.deny_everything().can_fetch("https://x.test/"))
        self.assertTrue(pf.RobotsRules.allow_everything().can_fetch("https://x.test/"))

    def test_query_disallow_beats_path_only_allow_even_when_allow_is_longer(self):
        # Yahoo: "Allow: /closedsearch/closedsearch" (26 chars) outweighs "Disallow: /closedsearch/*?*istatus="
        # (25 chars) by pure length, but the site clearly means to forbid the parameter.
        robots = (
            "User-agent: *\nDisallow: /closedsearch/\n"
            "Disallow: /closedsearch/*?*istatus=\nDisallow: /closedsearch/*?*n=\n"
            "Allow: /closedsearch/closedsearch\n"
        )
        self.assertTrue(self.allowed(robots, "/closedsearch/closedsearch?p=strat"))
        self.assertTrue(self.allowed(robots, "/closedsearch/closedsearch?p=strat&b=51"))
        self.assertFalse(self.allowed(robots, "/closedsearch/closedsearch?p=strat&istatus=2"))
        self.assertFalse(self.allowed(robots, "/closedsearch/closedsearch?p=strat&n=100"))
        self.assertFalse(self.allowed(robots, "/closedsearch/other"))

    def test_longer_allow_with_query_still_beats_shorter_disallow(self):
        robots = "User-agent: *\nDisallow: /a/*?*x=\nAllow: /a/page?x=1\n"
        self.assertTrue(self.allowed(robots, "/a/page?x=1"))


if __name__ == "__main__":
    unittest.main()
