#!/usr/bin/env python3
"""Headless-browser transport for PoliteFetcher (for pages that need JavaScript to render).

This is a *transport*: ``PoliteFetcher(transport=BrowserTransport())``. Every rule in
polite_fetch.py still applies (approved hosts, robots.txt, per-host pacing, stop-on-block). The
browser only changes how one page is loaded. What it deliberately does NOT do:

* No stealth. It sends the bot's honest User-Agent (``GuitarHuntingBot/...``), leaves
  ``navigator.webdriver`` alone, and passes no fingerprint-masking flags.
* No challenge solving. If the first document answers 403/429/503 or serves a bot challenge,
  the page is returned immediately as-is so the fetcher records a block and stops. The page's
  JavaScript is not given time to "pass" the check.
* No wandering. Every request the page makes (redirects, scripts, XHR) is intercepted and
  checked against the fetcher's policy: approved host AND allowed by that host's robots.txt.
  Anything else is refused. Images, fonts and media are never downloaded.
* No state. Each fetch starts a fresh browser with an empty temporary profile and tears it down.

It drives Chromium over the DevTools protocol on a pipe (``--remote-debugging-pipe``), using only
the standard library: no Playwright/Selenium install and no listening sockets.
"""
from __future__ import annotations

import fcntl
import glob
import json
import os
import select
import shutil
import subprocess
import tempfile
import time
import urllib.parse

from polite_fetch import FetchRefused

_PLAYWRIGHT_CACHE = "~/Library/Caches/ms-playwright"
# Preference order: the lightweight headless shell (what Playwright itself uses for headless runs; it
# also starts inside restrictive command sandboxes), then full Chromium, then Google Chrome.
BROWSER_GLOBS = (
    os.path.expanduser(f"{_PLAYWRIGHT_CACHE}/chromium_headless_shell-*/chrome-mac*/headless_shell"),
    os.path.expanduser(f"{_PLAYWRIGHT_CACHE}/chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium"),
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)

# Never fetched at all: a price monitor has no use for them and they are most of a page's weight.
SKIPPED_RESOURCE_TYPES = frozenset(
    {"Image", "Media", "Font", "Ping", "CSPViolationReport", "Prefetch", "Manifest", "TextTrack"}
)
MAX_SUBREQUESTS = 80
BLOCK_STATUSES = (403, 429, 503)
MAX_BYTES = 5 * 1024 * 1024

# Quiet Chromium's own background traffic (updates, sync, safe browsing, ...). Nothing here
# hides what the browser is.
CHROMIUM_FLAGS = (
    "--remote-debugging-pipe",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-sync",
    "--disable-default-apps",
    "--disable-client-side-phishing-detection",
    "--disable-gpu",
    "--mute-audio",
    "--use-mock-keychain",
    "--password-store=basic",
)

_EXTRACT_JS = """(() => {
  const ct = document.contentType || "";
  const isHtml = /html|xml/.test(ct);
  const body = isHtml
    ? "<!DOCTYPE html>\\n" + document.documentElement.outerHTML
    : (document.body ? document.body.textContent : "");
  return JSON.stringify({href: location.href, contentType: ct, body: body});
})()"""


class BrowserError(OSError):
    """The browser could not load the page (launch failure, timeout, network error)."""


class BrowserRefused(BrowserError, FetchRefused):
    """The page's own navigation was refused by policy (e.g. a redirect to an unapproved host)."""


def find_chromium(environ=os.environ) -> str | None:
    """$GH_CHROMIUM, else the best browser in BROWSER_GLOBS (newest build first)."""
    override = environ.get("GH_CHROMIUM")
    if override:
        return override if os.access(override, os.X_OK) else None
    for pattern in BROWSER_GLOBS:
        for candidate in sorted(glob.glob(pattern), reverse=True):
            if os.access(candidate, os.X_OK):
                return candidate
    return None


def proxy_from_env(environ=os.environ) -> str | None:
    """Chromium on macOS ignores the *_proxy variables, so hand the proxy over explicitly."""
    for key in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY"):
        if environ.get(key):
            return environ[key]
    return None


class _Pipe:
    """Minimal DevTools-protocol client over Chromium's pipe (NUL-terminated JSON messages)."""

    def __init__(self, read_fd: int, write_fd: int) -> None:
        self.read_fd, self.write_fd = read_fd, write_fd
        self._buf = b""
        self._next_id = 0
        self.on_event = lambda message: None
        self.async_errors: list[str] = []

    def send(self, method: str, params: dict | None = None, session: str | None = None) -> int:
        self._next_id += 1
        message = {"id": self._next_id, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        data = json.dumps(message).encode() + b"\0"
        while data:
            data = data[os.write(self.write_fd, data):]
        return self._next_id

    def read(self, timeout: float) -> dict | None:
        """One message, or None if nothing arrived within `timeout` seconds."""
        end = time.monotonic() + timeout
        while b"\0" not in self._buf:
            remaining = end - time.monotonic()
            if remaining <= 0:
                return None
            ready, _, _ = select.select([self.read_fd], [], [], remaining)
            if not ready:
                return None
            chunk = os.read(self.read_fd, 1 << 16)
            if not chunk:
                raise BrowserError("the browser closed the DevTools pipe unexpectedly")
            self._buf += chunk
        raw, _, self._buf = self._buf.partition(b"\0")
        return json.loads(raw)

    def dispatch(self, message: dict) -> None:
        if "id" not in message:
            self.on_event(message)
        elif "error" in message:
            self.async_errors.append(str(message["error"].get("message")))

    def pump(self, timeout: float) -> None:
        message = self.read(timeout)
        if message is not None:
            self.dispatch(message)

    def call(self, method: str, params: dict | None = None, session: str | None = None,
             deadline: float = 0.0) -> dict:
        """Send a command and wait for its reply, handling events (which may need answers) meanwhile."""
        wanted = self.send(method, params, session)
        while True:
            message = self.read(max(0.0, deadline - time.monotonic()))
            if message is None:
                raise BrowserError(f"timed out waiting for {method}")
            if message.get("id") == wanted:
                if "error" in message:
                    raise BrowserError(f"{method} failed: {message['error'].get('message')}")
                return message.get("result", {})
            self.dispatch(message)


class _PageState:
    def __init__(self, user_agent: str, allow, started: float) -> None:
        self.user_agent = user_agent
        self.allow = allow
        self.session: str | None = None
        self.frame: str | None = None
        self.main: dict | None = None  # first main-frame document response
        self.blocked_at: float | None = None
        self.dom_ready = False
        self.loaded = False
        self.loaded_at = started
        self.inflight: set[str] = set()
        self.last_activity = started
        self.requests_seen = 0
        self.denied: list[str] = []
        self.main_failure: str | None = None
        self.main_request_id: str | None = None


def _challenge_or_block(status: int, headers: dict[str, str]) -> bool:
    return status in BLOCK_STATUSES or headers.get("cf-mitigated", "").lower() == "challenge"


class BrowserTransport:
    """``transport(url, headers) -> (status, headers, body)`` backed by headless Chromium."""

    def __init__(self, binary: str | None = None, proxy: str | None = None, timeout: float = 45.0,
                 settle: float = 2.0, max_settle: float = 10.0, blocked_grace: float = 1.5) -> None:
        self.binary = binary
        self.proxy = proxy if proxy is not None else proxy_from_env()
        self.timeout = timeout
        self.settle = settle  # seconds of network quiet after `load` before the DOM is read
        self.max_settle = max_settle  # ...but never wait longer than this after `load`
        self.blocked_grace = blocked_grace  # max extra seconds spent on a page that already said no
        # Fail closed until the fetcher installs its policy: refuse every http(s) request.
        self.allow = lambda url, resource_type: False

    def set_policy(self, allow) -> None:
        """`allow(url, resource_type) -> bool` decides every request the browser wants to make."""
        self.allow = allow

    # ---- the transport call -----------------------------------------------------------

    def __call__(self, url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        binary = self.binary or find_chromium()
        if not binary:
            raise BrowserError(
                "no Chromium found. Set GH_CHROMIUM to a Chromium/Chrome binary "
                "(Playwright's Chromium and Google Chrome are detected automatically)."
            )
        profile = tempfile.mkdtemp(prefix="guitar-hunting-chromium-")
        proc, pipe = None, None
        try:
            proc, pipe = self._launch(binary, profile)
            return self._load(pipe, url, headers)
        except BrowserError as err:
            if proc is not None and "closed the DevTools pipe" in str(err):
                try:
                    code = proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    code = None
                raise BrowserError(
                    f"{err} (exit code {code}; set GH_BROWSER_LOG=<file> to keep the browser's stderr)"
                ) from err
            raise
        finally:
            self._shutdown(proc, pipe, profile)

    # ---- browser lifecycle ------------------------------------------------------------

    def _launch(self, binary: str, profile: str) -> tuple[subprocess.Popen, _Pipe]:
        cmd_r, cmd_w = os.pipe()    # we write commands -> browser reads (its fd 3)
        resp_r, resp_w = os.pipe()  # browser writes (its fd 4) -> we read
        # Park the browser-side ends above fd 9 so moving them onto 3 and 4 in the child can't clash.
        child_in = fcntl.fcntl(cmd_r, fcntl.F_DUPFD_CLOEXEC, 10)
        child_out = fcntl.fcntl(resp_w, fcntl.F_DUPFD_CLOEXEC, 10)

        def adopt_pipe_fds() -> None:
            os.dup2(child_in, 3)
            os.dup2(child_out, 4)

        headless = "--headless" if os.path.basename(binary) == "headless_shell" else "--headless=new"
        args = [binary, headless, *CHROMIUM_FLAGS, f"--user-data-dir={profile}"]
        if self.proxy:
            args.append(f"--proxy-server={self.proxy}")
        log_path = os.environ.get("GH_BROWSER_LOG")  # opt-in: keep the browser's own stderr for debugging
        browser_log = open(log_path, "ab") if log_path else subprocess.DEVNULL
        try:
            proc = subprocess.Popen(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=browser_log,
                close_fds=False,  # Python's fds are close-on-exec; only the dup2'd 3 and 4 survive exec
                preexec_fn=adopt_pipe_fds,
            )
        except OSError as err:
            for fd in (cmd_w, resp_r):
                os.close(fd)
            raise BrowserError(f"could not start {binary}: {err}") from err
        finally:
            for fd in (cmd_r, resp_w, child_in, child_out):
                os.close(fd)
            if browser_log is not subprocess.DEVNULL:
                browser_log.close()
        os.set_blocking(resp_r, True)
        return proc, _Pipe(resp_r, cmd_w)

    @staticmethod
    def _shutdown(proc: subprocess.Popen | None, pipe: _Pipe | None, profile: str) -> None:
        if pipe is not None:
            try:
                pipe.send("Browser.close")
            except OSError:
                pass
            for fd in (pipe.write_fd, pipe.read_fd):
                try:
                    os.close(fd)
                except OSError:
                    pass
        if proc is not None:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        shutil.rmtree(profile, ignore_errors=True)

    # ---- one page load ----------------------------------------------------------------

    def _load(self, pipe: _Pipe, url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        started = time.monotonic()
        deadline = started + self.timeout
        user_agent = headers.get("User-Agent", "")
        state = _PageState(user_agent, self.allow, started)
        pipe.on_event = lambda message: self._on_event(pipe, state, message)

        target = pipe.call("Target.createTarget", {"url": "about:blank"}, deadline=deadline)
        attached = pipe.call("Target.attachToTarget", {"targetId": target["targetId"], "flatten": True},
                             deadline=deadline)
        sid = state.session = attached["sessionId"]

        def call(method: str, params: dict | None = None) -> dict:
            return pipe.call(method, params, session=sid, deadline=deadline)

        call("Network.enable")
        call("Page.enable")
        if user_agent or headers.get("Accept-Language"):
            override = {"userAgent": user_agent, "acceptLanguage": headers.get("Accept-Language", "")}
            call("Network.setUserAgentOverride", override)
        state.frame = call("Page.getFrameTree")["frameTree"]["frame"]["id"]
        call("Fetch.enable", {"patterns": [{"urlPattern": "*"}]})
        navigation = call("Page.navigate", {"url": url})
        if navigation.get("errorText"):
            self._raise_navigation_error(state, navigation["errorText"])

        self._wait_until_settled(pipe, state, deadline)
        if state.main is None:
            if state.denied:
                self._raise_navigation_error(state, state.main_failure or "no response")
            raise BrowserError(state.main_failure or "the page produced no response")

        page = json.loads(call("Runtime.evaluate", {"expression": _EXTRACT_JS, "returnByValue": True})
                          ["result"]["value"])
        reply_headers = dict(state.main["headers"])
        reply_headers["x-final-url"] = page["href"]
        if page.get("contentType"):
            reply_headers.setdefault("content-type", page["contentType"])
        return state.main["status"], reply_headers, page["body"].encode("utf-8")[:MAX_BYTES]

    @staticmethod
    def _raise_navigation_error(state: _PageState, error: str) -> None:
        if state.denied:
            raise BrowserRefused(
                f"the browser's navigation was refused by policy ({error}); denied: "
                + ", ".join(state.denied[:5])
            )
        raise BrowserError(f"navigation failed: {error}")

    def _wait_until_settled(self, pipe: _Pipe, state: _PageState, deadline: float) -> None:
        while True:
            now = time.monotonic()
            if state.blocked_at is not None and (state.dom_ready or now - state.blocked_at >= self.blocked_grace):
                return  # the site said no: read what is there and stop, do not let its scripts run on
            if state.loaded and (
                (not state.inflight and now - state.last_activity >= self.settle)
                or now - state.loaded_at >= self.max_settle  # a long-poll must not hold the page hostage
            ):
                return
            if state.main_failure and state.main is None:
                return
            if now >= deadline:
                if state.main is not None and state.dom_ready:
                    return  # slow tail (analytics etc.): the document itself is in
                raise BrowserError("timed out loading the page")
            pipe.pump(min(0.25, deadline - now))

    # ---- request policy and bookkeeping -----------------------------------------------

    def _on_event(self, pipe: _Pipe, state: _PageState, message: dict) -> None:
        if message.get("sessionId") != state.session:
            return
        method, params = message.get("method"), message.get("params", {})
        now = time.monotonic()

        if method == "Fetch.requestPaused":
            self._decide(pipe, state, params)
        elif method == "Network.requestWillBeSent":
            state.inflight.add(params["requestId"])
            state.last_activity = now
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            state.inflight.discard(params["requestId"])
            state.last_activity = now
            if method == "Network.loadingFailed" and params["requestId"] == state.main_request_id:
                state.main_failure = params.get("errorText", "load failed")
        elif method == "Network.responseReceived":
            response = params["response"]
            if params.get("type") == "Document" and params.get("frameId") == state.frame and state.main is None:
                headers = {k.lower(): v for k, v in response.get("headers", {}).items()}
                state.main = {"status": int(response["status"]), "headers": headers, "url": response["url"]}
                if _challenge_or_block(state.main["status"], headers):
                    state.blocked_at = now
        elif method == "Page.domContentEventFired":
            state.dom_ready = True
        elif method == "Page.loadEventFired":
            state.loaded = True
            state.loaded_at = state.last_activity = now

    @staticmethod
    def _decide(pipe: _Pipe, state: _PageState, params: dict) -> None:
        request_id = params["requestId"]
        url = params["request"]["url"]
        resource_type = params.get("resourceType", "Other")
        scheme = urllib.parse.urlsplit(url).scheme
        is_main = resource_type == "Document" and params.get("frameId") == state.frame
        if is_main and state.main is None:
            state.main_request_id = params.get("networkId") or request_id

        if scheme not in ("http", "https"):
            allowed = scheme in ("about", "data", "blob")
        elif resource_type in SKIPPED_RESOURCE_TYPES:
            allowed = False
        elif state.requests_seen >= MAX_SUBREQUESTS and not is_main:
            allowed = False
        else:
            allowed = bool(state.allow(url, resource_type))
            if not allowed:
                state.denied.append(url)
        if scheme in ("http", "https"):
            state.requests_seen += 1

        if allowed:
            pipe.send("Fetch.continueRequest", {"requestId": request_id}, session=state.session)
        else:
            if is_main:
                state.main_failure = "request refused by policy"
            pipe.send("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"},
                      session=state.session)


def main(argv: list[str] | None = None) -> int:
    """`python3 scrapers/browser_transport.py` prints which Chromium would be used."""
    binary = find_chromium()
    print(binary or "no Chromium found (set GH_CHROMIUM)")
    return 0 if binary else 1


if __name__ == "__main__":
    raise SystemExit(main())
