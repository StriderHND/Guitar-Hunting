#!/usr/bin/env python3
"""Polite, self-identifying page fetcher for the Guitar Hunting project.

Rules the bot follows (they are the point of this module, not options):

* It identifies itself truthfully with a stable User-Agent and a contact URL. It never
  pretends to be a browser or another crawler.
* It only talks to hosts listed in ``approved_hosts.txt``. A host goes in that file after
  a human has read the site's terms of use and robots.txt.
* It obeys robots.txt (including Crawl-delay). If robots.txt itself is forbidden or
  unavailable, it fails closed and treats the whole site as off limits.
* It rate-limits per host and caches pages on disk so it never fetches the same page twice
  in a short window.
* A 403 / 429 / 503 or a bot-challenge page means "this site does not want us here".
  The host goes on cooldown and the fetch fails. The bot does NOT retry, change its
  identity, or try to solve challenges.

Pages that only render with JavaScript can be loaded in headless Chromium instead
(``--browser``, see browser_transport.py). Every rule above still applies, the User-Agent is still
the honest bot one, and there is no stealth and no challenge solving.

Standard library only. Usage:

    python3 scrapers/polite_fetch.py https://example.com/some/page
    python3 scrapers/polite_fetch.py --browser https://example.com/some/page
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

BOT_NAME = "GuitarHuntingBot"
BOT_VERSION = "0.1"
# Put a real, monitored contact here (URL or email) so site owners can reach you.
CONTACT = os.environ.get("GH_BOT_CONTACT", "https://github.com/StriderHND/Guitar-Hunting")
USER_AGENT = f"{BOT_NAME}/{BOT_VERSION} (+{CONTACT}; personal price monitor; honors robots.txt)"

HERE = Path(__file__).resolve().parent
APPROVED_HOSTS_FILE = HERE / "approved_hosts.txt"
DEFAULT_STATE_DIR = HERE.parent / ".cache" / "fetch"

MIN_DELAY_SECONDS = 5.0
CACHE_TTL_SECONDS = 6 * 3600
ROBOTS_TTL_SECONDS = 24 * 3600
COOLDOWN_SECONDS = 6 * 3600
MAX_REDIRECTS = 3
MAX_BYTES = 5 * 1024 * 1024


class FetchRefused(Exception):
    """The bot chose not to fetch (policy), as opposed to a network failure."""


class NotApproved(FetchRefused):
    pass


class DisallowedByRobots(FetchRefused):
    pass


class Blocked(FetchRefused):
    """The site refused us (403/429/503 or a bot challenge). Do not retry or work around."""


@dataclass
class FetchResult:
    url: str
    status: int
    body: bytes
    from_cache: bool

    def text(self, encoding: str = "utf-8") -> str:
        return self.body.decode(encoding, errors="replace")


class RobotsRules:
    """robots.txt rules per RFC 9309, which the stdlib parser does not implement.

    Supports ``*`` and ``$`` in patterns, picks the longest matching rule, and lets Allow win
    ties. If a group names our bot it is used instead of the ``*`` groups; same-name groups
    are merged. Python's urllib.robotparser ignores wildcards and uses first-match order, which
    would let the bot fetch URLs that sites like Yahoo Auctions disallow.
    """

    def __init__(self, rules=(), crawl_delay: float | None = None, deny_all: bool = False) -> None:
        self._rules = [(allow, pattern, self._compile(pattern)) for allow, pattern in rules]
        self.crawl_delay = crawl_delay
        self._deny_all = deny_all

    @staticmethod
    def _compile(pattern: str) -> re.Pattern:
        anchored = pattern.endswith("$")
        body = pattern[:-1] if anchored else pattern
        regex = ".*".join(re.escape(part) for part in body.split("*"))
        return re.compile(regex + (r"\Z" if anchored else ""))

    @classmethod
    def allow_everything(cls) -> "RobotsRules":
        return cls()

    @classmethod
    def deny_everything(cls) -> "RobotsRules":
        return cls(deny_all=True)

    @classmethod
    def parse(cls, text: str, agent: str = BOT_NAME) -> "RobotsRules":
        groups: list[dict] = []
        current: dict | None = None
        last_was_agent = False
        for raw in text.splitlines():
            key, sep, value = raw.split("#", 1)[0].partition(":")
            if not sep:
                continue
            key, value = key.strip().lower(), value.strip()
            if key == "user-agent":
                if current is None or not last_was_agent:
                    current = {"agents": [], "rules": [], "delay": None}
                    groups.append(current)
                current["agents"].append(value.split("/")[0].strip().lower())
                last_was_agent = True
                continue
            last_was_agent = False
            if current is None:
                continue
            if key in ("allow", "disallow") and value:  # an empty Disallow restricts nothing
                current["rules"].append((key == "allow", value))
            elif key == "crawl-delay":
                try:
                    current["delay"] = float(value)
                except ValueError:
                    pass
        me = agent.lower()
        chosen = [g for g in groups if me in g["agents"]] or [g for g in groups if "*" in g["agents"]]
        delays = [g["delay"] for g in chosen if g["delay"] is not None]
        return cls([r for g in chosen for r in g["rules"]], max(delays) if delays else None)

    def can_fetch(self, url: str) -> bool:
        if self._deny_all:
            return False
        parts = urllib.parse.urlsplit(url)
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        matches = [(allow, pattern) for allow, pattern, regex in self._rules if regex.match(target)]
        if not matches:
            return True
        allow, pattern = max(matches, key=lambda m: (len(m[1]), m[0]))  # longest wins; Allow wins ties
        # Deliberately stricter than RFC 9309: sites use a path-only "Allow: /x" as an exception to
        # "Disallow: /x/" and "Disallow: /x/*?*param=" to forbid parameters. By pure length the
        # Allow can outweigh the parameter rule (Yahoo: 26 vs 25 chars), which is not what the site
        # means. So a matching query-specific Disallow beats a path-only Allow. This only ever
        # refuses more, never less.
        if allow and "?" not in pattern and any(not a and "?" in p for a, p in matches):
            return False
        return allow


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Surface redirects to the caller so every hop is re-checked against our rules."""

    def redirect_request(self, *args, **kwargs):  # noqa: D401
        return None


def load_approved_hosts(path: Path = APPROVED_HOSTS_FILE) -> set[str]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return set()
    hosts = (line.split("#", 1)[0].strip().lower() for line in lines)
    return {h for h in hosts if h}


def _safe(host: str) -> str:
    return host.replace(":", "_").replace("/", "_")


def _looks_blocked(status: int, headers: dict[str, str], body: bytes) -> bool:
    if status in (403, 429, 503):
        return True
    if headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    head = body[:4096].lower()
    return b"just a moment" in head or b"cf-chl" in head or b"attention required" in head


def _block_detail(status: int, headers: dict[str, str], body: bytes) -> str:
    """One line on what kind of 'no' this was, so a human can tell a WAF rule from a challenge page."""
    bits = [f"HTTP {status}"]
    if headers.get("cf-mitigated"):
        bits.append(f"cf-mitigated={headers['cf-mitigated']}")
    if "cloudflare" in headers.get("server", "").lower():
        bits.append("served by Cloudflare")
    title = re.search(rb"<title[^>]*>(.*?)</title>", body[:8192], re.I | re.S)
    if title:
        bits.append("page title: " + title.group(1).decode("utf-8", "replace").strip()[:80])
    return ", ".join(bits)


class PoliteFetcher:
    def __init__(
        self,
        approved_hosts: set[str],
        state_dir: Path = DEFAULT_STATE_DIR,
        min_delay: float = MIN_DELAY_SECONDS,
        cache_ttl: float = CACHE_TTL_SECONDS,
        cooldown: float = COOLDOWN_SECONDS,
        timeout: float = 20.0,
        user_agent: str = USER_AGENT,
        transport=None,
        backend: str = "http",
    ) -> None:
        """`transport(url, headers) -> (status, headers, body)` is swappable so tests can run
        without sockets. The default speaks real HTTP via urllib. A transport that is a headless
        browser (browser_transport.BrowserTransport) is handed `_browser_may_load` so that every
        request the page makes is held to the same approved-host + robots.txt rules.

        `backend` names the transport in the cooldown record: a block recorded for the plain HTTP
        client does not stop the browser from making its own single, honest attempt, and vice versa.
        """
        self._transport = transport or self._urllib_transport
        self.backend = backend
        if hasattr(self._transport, "set_policy"):
            self._transport.set_policy(self._browser_may_load)
        self.approved_hosts = {h.lower() for h in approved_hosts}
        self.state_dir = Path(state_dir)
        self.min_delay = min_delay
        self.cache_ttl = cache_ttl
        self.cooldown = cooldown
        self.timeout = timeout
        self.user_agent = user_agent
        self._opener = urllib.request.build_opener(_NoRedirect)
        self._robots: dict[str, RobotsRules] = {}
        self._crawl_delay: dict[str, float] = {}
        self.state_dir.mkdir(parents=True, exist_ok=True)

    # ---- public API -------------------------------------------------------------------

    def fetch(self, url: str, use_cache: bool = True) -> FetchResult:
        for _ in range(MAX_REDIRECTS + 1):
            parts = urllib.parse.urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise FetchRefused(f"unsupported URL: {url}")
            host = parts.netloc.lower()

            self._check_approved(host)
            self._check_cooldown(host)
            self._check_robots(parts.scheme, host, url)

            if use_cache:
                cached = self._cache_get(url)
                if cached is not None:
                    return FetchResult(url, 200, cached, True)

            status, headers, body = self._get(url, host)
            if status in (301, 302, 303, 307, 308) and headers.get("location"):
                url = urllib.parse.urljoin(url, headers["location"])
                continue
            self._raise_if_blocked(host, status, headers, body)
            if status == 200:
                self._cache_put(url, body)
            return FetchResult(url, status, body, False)
        raise FetchRefused("too many redirects")

    # ---- policy checks ----------------------------------------------------------------

    def _check_approved(self, host: str) -> None:
        if host not in self.approved_hosts:
            raise NotApproved(
                f"{host} is not in approved_hosts.txt. Read its terms of use and robots.txt "
                "first, then add it."
            )

    def _blocked_file(self, host: str) -> Path:
        prefix = "" if self.backend == "http" else f"{_safe(self.backend)}_"
        return self.state_dir / f"blocked_{prefix}{_safe(host)}.json"

    def _browser_may_load(self, url: str, resource_type: str) -> bool:
        """Policy for a headless browser: may it make this request (navigation, redirect hop, script,
        XHR...)? Only approved hosts, and only what that host's robots.txt allows. robots.txt itself is
        always loadable. The host's rules are known by then because `fetch` loads them before the page."""
        parts = urllib.parse.urlsplit(url)
        host = parts.netloc.lower()
        if parts.scheme not in ("http", "https") or host not in self.approved_hosts:
            return False
        if parts.path == "/robots.txt":
            return True
        rules = self._robots.get(host)
        return rules is not None and rules.can_fetch(url)

    def _check_cooldown(self, host: str) -> None:
        try:
            info = json.loads(self._blocked_file(host).read_text())
        except (OSError, ValueError):
            return
        remaining = info["at"] + self.cooldown - time.time()
        if remaining > 0:
            raise Blocked(
                f"{host} refused us earlier (HTTP {info['status']}); cooling down for "
                f"{int(remaining // 60)} more minutes. Not retrying."
            )

    def _mark_blocked(self, host: str, status: int, detail: str = "") -> None:
        record = {"at": time.time(), "status": status, "backend": self.backend, "detail": detail}
        self._blocked_file(host).write_text(json.dumps(record))

    def _raise_if_blocked(self, host: str, status: int, headers: dict[str, str], body: bytes) -> None:
        if _looks_blocked(status, headers, body):
            detail = _block_detail(status, headers, body)
            self._mark_blocked(host, status, detail)
            raise Blocked(
                f"{host} blocked the request ({detail}). The bot stops here and will not retry or "
                "work around it."
            )

    def _check_robots(self, scheme: str, host: str, url: str) -> None:
        rules = self._robots.get(host)
        if rules is None:
            rules = self._load_robots(scheme, host)
            self._robots[host] = rules
            if rules.crawl_delay:
                self._crawl_delay[host] = rules.crawl_delay
        if not rules.can_fetch(url):
            raise DisallowedByRobots(f"robots.txt on {host} disallows {url} for {BOT_NAME}")

    def _load_robots(self, scheme: str, host: str) -> RobotsRules:
        cache = self.state_dir / f"robots_{_safe(host)}.txt"
        try:
            if time.time() - cache.stat().st_mtime < ROBOTS_TTL_SECONDS:
                return RobotsRules.parse(cache.read_text(encoding="utf-8"))
        except OSError:
            pass

        status, headers, body = self._get(f"{scheme}://{host}/robots.txt", host)
        if status == 200 and not _looks_blocked(status, headers, body):
            text = body.decode("utf-8", errors="replace")
            cache.write_text(text, encoding="utf-8")
            return RobotsRules.parse(text)
        if status in (404, 410):
            return RobotsRules.allow_everything()
        if _looks_blocked(status, headers, body):
            self._mark_blocked(host, status)
            raise Blocked(f"{host} blocked our robots.txt request (HTTP {status}); stopping.")
        return RobotsRules.deny_everything()  # robots.txt unavailable: fail closed

    # ---- HTTP, throttling, cache ------------------------------------------------------

    def _get(self, url: str, host: str) -> tuple[int, dict[str, str], bytes]:
        self._throttle(host)
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml;q=0.9,text/plain;q=0.8,*/*;q=0.5",
            "Accept-Language": "ja,en;q=0.8",
        }
        status, hdrs, body = self._transport(url, headers)
        return status, {k.lower(): v for k, v in hdrs.items()}, body

    def _urllib_transport(self, url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        req = urllib.request.Request(url, headers=headers)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                return resp.status, dict(resp.headers), resp.read(MAX_BYTES)
        except urllib.error.HTTPError as err:
            return err.code, dict(err.headers), err.read(MAX_BYTES)

    def _throttle(self, host: str) -> None:
        stamp = self.state_dir / f"last_{_safe(host)}.txt"
        delay = max(self.min_delay, self._crawl_delay.get(host, 0.0))
        try:
            last = float(stamp.read_text())
        except (OSError, ValueError):
            last = 0.0
        wait = last + delay - time.time()
        if wait > 0:
            time.sleep(wait)
        stamp.write_text(str(time.time()))

    def _cache_path(self, url: str) -> Path:
        return self.state_dir / "pages" / (hashlib.sha256(url.encode()).hexdigest() + ".bin")

    def _cache_get(self, url: str) -> bytes | None:
        path = self._cache_path(url)
        try:
            if time.time() - path.stat().st_mtime < self.cache_ttl:
                return path.read_bytes()
        except OSError:
            pass
        return None

    def _cache_put(self, url: str, body: bytes) -> None:
        path = self._cache_path(url)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch one page politely (see module docstring).")
    parser.add_argument("url")
    parser.add_argument("--no-cache", action="store_true", help="ignore the on-disk page cache")
    parser.add_argument(
        "--browser", action="store_true",
        help="load the page in headless Chromium (for JavaScript-rendered pages). Same rules, same "
             "honest User-Agent; no stealth and no challenge solving. See browser_transport.py.",
    )
    args = parser.parse_args(argv)

    if args.browser:
        from browser_transport import BrowserTransport  # imported lazily: the plain bot never needs it

        fetcher = PoliteFetcher(load_approved_hosts(), transport=BrowserTransport(), backend="browser")
    else:
        fetcher = PoliteFetcher(load_approved_hosts())
    try:
        result = fetcher.fetch(args.url, use_cache=not args.no_cache)
    except Blocked as err:
        print(f"BLOCKED: {err}", file=sys.stderr)
        return 3
    except FetchRefused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        return 2
    except OSError as err:
        print(f"NETWORK ERROR: {err}", file=sys.stderr)
        return 4

    print(f"HTTP {result.status}{' (cache)' if result.from_cache else ''}  {result.url}", file=sys.stderr)
    sys.stdout.buffer.write(result.body)
    return 0 if result.status == 200 else 1


if __name__ == "__main__":
    raise SystemExit(main())
