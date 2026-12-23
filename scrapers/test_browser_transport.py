"""Tests for browser_transport. A fake "Chromium" (a script speaking the DevTools pipe protocol on fds
3/4) stands in for the real browser, so these run offline and fast while still exercising the real
process launch, pipe plumbing, event handling and request policy."""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import textwrap
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

import browser_transport as bt
import polite_fetch as pf

FAKE_CHROMIUM = textwrap.dedent(
    '''\
    #!{python}
    import json, os, sys

    log = open(os.environ["FAKE_LOG"], "a", buffering=1)
    log.write(json.dumps({{"argv": sys.argv[1:]}}) + "\\n")
    buf = b""
    state = {{"url": None}}

    def read_msg():
        global buf
        while b"\\0" not in buf:
            chunk = os.read(3, 65536)
            if not chunk:
                sys.exit(0)
            buf += chunk
        raw, _, buf = buf.partition(b"\\0")
        msg = json.loads(raw)
        log.write(json.dumps({{"method": msg["method"], "params": msg.get("params", {{}})}}) + "\\n")
        return msg

    def send(obj):
        os.write(4, json.dumps(obj).encode() + b"\\0")

    def event(method, params):
        send({{"method": method, "params": params, "sessionId": "S1"}})

    def paused(rid, url, rtype):
        event("Fetch.requestPaused", {{"requestId": rid, "networkId": rid, "frameId": "F1",
                                       "resourceType": rtype, "request": {{"url": url}}}})
        while True:
            msg = read_msg()
            if msg["method"] in ("Fetch.continueRequest", "Fetch.failRequest") and msg["params"]["requestId"] == rid:
                ok = msg["method"] == "Fetch.continueRequest"
                log.write(json.dumps({{"decision": "continue" if ok else "fail", "url": url, "type": rtype}}) + "\\n")
                return ok

    def finish_request(rid, ok):
        if ok:
            event("Network.requestWillBeSent", {{"requestId": rid}})
            event("Network.loadingFinished", {{"requestId": rid}})
        else:
            event("Network.loadingFailed", {{"requestId": rid, "errorText": "net::ERR_BLOCKED_BY_CLIENT"}})

    def response(rid, url, status, headers):
        event("Network.responseReceived", {{"requestId": rid, "type": "Document", "frameId": "F1",
                                           "response": {{"url": url, "status": status, "headers": headers}}}})

    def navigate(mid, url):
        state["url"] = url
        path = urllib.parse.urlsplit(url).path
        if not paused("R0", url, "Document"):
            send({{"id": mid, "result": {{"errorText": "net::ERR_BLOCKED_BY_CLIENT"}}}})
            return
        event("Network.requestWillBeSent", {{"requestId": "R0"}})
        if path == "/offhost":
            ok = paused("R0b", "https://evil.example/landing", "Document")
            send({{"id": mid, "result": {{"errorText": "net::ERR_BLOCKED_BY_CLIENT"}}}})
            return
        send({{"id": mid, "result": {{"frameId": "F1"}}}})
        if path == "/blocked":
            response("R0", url, 403, {{"cf-mitigated": "challenge", "Content-Type": "text/html"}})
            event("Page.domContentEventFired", {{}})
            return  # a real challenge page would go on running scripts; the transport must not wait
        response("R0", url, 200, {{"Content-Type": "text/html; charset=utf-8", "X-Test": "yes"}})
        event("Network.loadingFinished", {{"requestId": "R0"}})
        if path == "/many":
            subs = [("https://shop.example/s%d.js" % i, "Script") for i in range(100)]
        else:
            subs = [("https://shop.example/app.js", "Script"), ("https://shop.example/pic.jpg", "Image"),
                    ("https://evil.example/track.js", "Script"), ("https://shop.example/private/x.js", "Script")]
        for i, (sub_url, rtype) in enumerate(subs):
            finish_request("S%d" % i, paused("S%d" % i, sub_url, rtype))
        event("Page.domContentEventFired", {{}})
        event("Page.loadEventFired", {{}})

    import urllib.parse
    while True:
        msg = read_msg()
        mid, method, params = msg["id"], msg["method"], msg.get("params", {{}})
        if method == "Target.createTarget":
            send({{"id": mid, "result": {{"targetId": "T1"}}}})
        elif method == "Target.attachToTarget":
            send({{"id": mid, "result": {{"sessionId": "S1"}}}})
        elif method == "Page.getFrameTree":
            send({{"id": mid, "result": {{"frameTree": {{"frame": {{"id": "F1"}}}}}}}})
        elif method == "Page.navigate":
            navigate(mid, params["url"])
        elif method == "Runtime.evaluate":
            page = {{"href": state["url"], "contentType": "text/html", "body": "<html><body>rendered \\u30ae\\u30bf\\u30fc</body></html>"}}
            send({{"id": mid, "result": {{"result": {{"value": json.dumps(page)}}}}}})
        elif method == "Browser.close":
            send({{"id": mid, "result": {{}}}})
            sys.exit(0)
        else:
            send({{"id": mid, "result": {{}}}})
    '''
)

UA = "GuitarHuntingBot/0.1 (+https://example.test; personal price monitor; honors robots.txt)"
HEADERS = {"User-Agent": UA, "Accept-Language": "ja,en;q=0.8"}


def shop_policy(url: str, resource_type: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    return parts.netloc == "shop.example" and not parts.path.startswith("/private/")


class BrowserTransportTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.log_path = self.dir / "fake.log"
        self.binary = self.dir / "fake-chromium"
        self.binary.write_text(FAKE_CHROMIUM.format(python=sys.executable), encoding="utf-8")
        self.binary.chmod(self.binary.stat().st_mode | stat.S_IXUSR)
        patcher = mock.patch.dict(os.environ, {"FAKE_LOG": str(self.log_path)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def transport(self, policy=shop_policy, **kwargs) -> bt.BrowserTransport:
        kwargs.setdefault("timeout", 15.0)
        t = bt.BrowserTransport(binary=str(self.binary), proxy=kwargs.pop("proxy", None),
                                settle=0.05, max_settle=1.0, blocked_grace=0.2, **kwargs)
        if policy is not None:
            t.set_policy(policy)
        return t

    def log(self) -> list[dict]:
        return [json.loads(line) for line in self.log_path.read_text().splitlines()]

    def decisions(self) -> dict[str, str]:
        return {e["url"]: e["decision"] for e in self.log() if "decision" in e}

    def commands(self, method: str) -> list[dict]:
        return [e["params"] for e in self.log() if e.get("method") == method]

    # ---- a normal page ----------------------------------------------------------------

    def test_loads_page_and_returns_rendered_dom(self):
        status, headers, body = self.transport()("https://shop.example/page", HEADERS)
        self.assertEqual(status, 200)
        self.assertEqual(headers["x-test"], "yes")
        self.assertEqual(headers["x-final-url"], "https://shop.example/page")
        self.assertIn("rendered ギター", body.decode("utf-8"))

    def test_sends_the_honest_bot_user_agent_and_language(self):
        self.transport()("https://shop.example/page", HEADERS)
        (override,) = self.commands("Network.setUserAgentOverride")
        self.assertEqual(override["userAgent"], UA)
        self.assertEqual(override["acceptLanguage"], "ja,en;q=0.8")

    def test_every_request_is_held_to_the_policy(self):
        self.transport()("https://shop.example/page", HEADERS)
        self.assertEqual(
            self.decisions(),
            {
                "https://shop.example/page": "continue",
                "https://shop.example/app.js": "continue",
                "https://shop.example/pic.jpg": "fail",         # images are never downloaded
                "https://evil.example/track.js": "fail",        # unapproved host
                "https://shop.example/private/x.js": "fail",    # robots.txt says no
            },
        )

    def test_without_a_policy_everything_is_refused(self):
        with self.assertRaises(bt.BrowserRefused):
            self.transport(policy=None)("https://shop.example/page", HEADERS)

    def test_subrequests_are_capped(self):
        self.transport()("https://shop.example/many", HEADERS)
        continued = [u for u, d in self.decisions().items() if d == "continue" and u.endswith(".js")]
        self.assertEqual(len(continued), bt.MAX_SUBREQUESTS - 1)  # the page itself counts as one

    # ---- sites saying no --------------------------------------------------------------

    def test_challenge_is_returned_immediately_not_waited_out(self):
        started = time.monotonic()
        status, headers, _ = self.transport()("https://shop.example/blocked", HEADERS)
        self.assertEqual(status, 403)
        self.assertEqual(headers["cf-mitigated"], "challenge")
        self.assertLess(time.monotonic() - started, 5)  # no `load` event ever comes; we do not wait for it

    def test_redirect_to_an_unapproved_host_is_refused_not_followed(self):
        with self.assertRaises(bt.BrowserRefused) as caught:
            self.transport()("https://shop.example/offhost", HEADERS)
        self.assertIn("evil.example", str(caught.exception))
        self.assertIsInstance(caught.exception, pf.FetchRefused)

    # ---- the browser itself -----------------------------------------------------------

    def test_browser_is_closed_and_profile_removed(self):
        self.transport()("https://shop.example/page", HEADERS)
        self.assertEqual(len(self.commands("Browser.close")), 1)
        (argv,) = [e["argv"] for e in self.log() if "argv" in e]
        profile = next(a.split("=", 1)[1] for a in argv if a.startswith("--user-data-dir="))
        self.assertFalse(os.path.exists(profile))

    def test_launch_flags_are_honest_and_safe(self):
        self.transport(proxy="http://proxy.test:3555")("https://shop.example/page", HEADERS)
        (argv,) = [e["argv"] for e in self.log() if "argv" in e]
        self.assertIn("--remote-debugging-pipe", argv)
        self.assertIn("--proxy-server=http://proxy.test:3555", argv)
        for flag in argv:
            for forbidden in ("no-sandbox", "ignore-certificate-errors", "disable-blink-features",
                              "user-agent", "disable-web-security"):
                self.assertNotIn(forbidden, flag)

    def test_missing_browser_is_a_clear_error(self):
        t = bt.BrowserTransport(binary=None)
        with mock.patch.object(bt, "find_chromium", return_value=None):
            with self.assertRaises(bt.BrowserError) as caught:
                t("https://shop.example/page", HEADERS)
        self.assertIn("GH_CHROMIUM", str(caught.exception))

    def test_unlaunchable_binary_is_a_browser_error(self):
        t = bt.BrowserTransport(binary=str(self.dir / "does-not-exist"))
        with self.assertRaises(bt.BrowserError):
            t("https://shop.example/page", HEADERS)


class DiscoveryTests(unittest.TestCase):
    def test_env_override_wins_and_must_be_executable(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "chrome"
            exe.write_text("#!/bin/sh\n")
            self.assertIsNone(bt.find_chromium({"GH_CHROMIUM": str(exe)}))  # not executable
            exe.chmod(0o755)
            self.assertEqual(bt.find_chromium({"GH_CHROMIUM": str(exe)}), str(exe))

    def test_proxy_comes_from_the_environment(self):
        self.assertEqual(bt.proxy_from_env({"https_proxy": "http://localhost:3555"}), "http://localhost:3555")
        self.assertIsNone(bt.proxy_from_env({}))


class FakeBrowser:
    """Records the policy a PoliteFetcher installs and serves canned responses."""

    def __init__(self, routes):
        self.routes, self.urls, self.allow = routes, [], None

    def set_policy(self, allow):
        self.allow = allow

    def __call__(self, url, headers):
        self.urls.append(url)
        return self.routes.get(url, (404, {}, b""))


class FetcherPolicyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = Path(self._tmp.name)

    def fetcher(self, routes, backend="browser", **kw):
        browser = FakeBrowser(routes)
        f = pf.PoliteFetcher({"shop.example"}, state_dir=self.state, min_delay=0, transport=browser,
                             backend=backend, **kw)
        return f, browser

    ROBOTS = (200, {}, b"User-agent: *\nDisallow: /private/\n")

    def test_fetcher_installs_its_policy_on_a_browser_transport(self):
        _, browser = self.fetcher({})
        self.assertTrue(callable(browser.allow))

    def test_policy_allows_only_approved_robots_allowed_http_requests(self):
        f, browser = self.fetcher(
            {"https://shop.example/robots.txt": self.ROBOTS, "https://shop.example/a": (200, {}, b"<html>")}
        )
        # Before robots.txt is known, only robots.txt itself may be loaded.
        self.assertTrue(browser.allow("https://shop.example/robots.txt", "Document"))
        self.assertFalse(browser.allow("https://shop.example/a", "Document"))
        f.fetch("https://shop.example/a")
        self.assertTrue(browser.allow("https://shop.example/a", "Document"))
        self.assertTrue(browser.allow("https://shop.example/static/app.js", "Script"))
        self.assertFalse(browser.allow("https://shop.example/private/x", "XHR"))     # robots.txt
        self.assertFalse(browser.allow("https://cdn.example/app.js", "Script"))      # not approved
        self.assertFalse(browser.allow("https://shop.example.evil.test/", "Document"))
        self.assertFalse(browser.allow("data:text/html,hi", "Document"))             # not http(s)
        self.assertFalse(browser.allow("http://shop.example:8080/a", "Document"))    # exact host match

    def test_browser_and_http_blocks_are_recorded_separately(self):
        routes = {"https://shop.example/robots.txt": self.ROBOTS, "https://shop.example/a": (403, {}, b"no")}
        http_fetcher, _ = self.fetcher(routes, backend="http")
        with self.assertRaises(pf.Blocked):
            http_fetcher.fetch("https://shop.example/a")
        self.assertTrue((self.state / "blocked_shop.example.json").exists())

        # The browser gets its own single attempt...
        browser_fetcher, browser = self.fetcher(
            {"https://shop.example/robots.txt": self.ROBOTS, "https://shop.example/a": (200, {}, b"<html>ok")}
        )
        self.assertEqual(browser_fetcher.fetch("https://shop.example/a").status, 200)

        # ...and if the browser is blocked too, that is remembered under its own name and respected.
        blocked_fetcher, _ = self.fetcher(
            {"https://shop.example/robots.txt": self.ROBOTS, "https://shop.example/b": (403, {}, b"no")}
        )
        with self.assertRaises(pf.Blocked):
            blocked_fetcher.fetch("https://shop.example/b", use_cache=False)
        self.assertTrue((self.state / "blocked_browser_shop.example.json").exists())
        again, browser = self.fetcher({"https://shop.example/c": (200, {}, b"x")})
        with self.assertRaises(pf.Blocked):
            again.fetch("https://shop.example/c")
        self.assertEqual(browser.urls, [])  # cooled down: nothing was requested

    def test_plain_transport_has_no_policy_hook(self):
        f = pf.PoliteFetcher({"shop.example"}, state_dir=self.state, transport=lambda u, h: (404, {}, b""))
        self.assertEqual(f.backend, "http")


if __name__ == "__main__":
    unittest.main()
