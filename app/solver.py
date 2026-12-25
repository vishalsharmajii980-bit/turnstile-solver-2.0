"""
Cloudflare Turnstile + JS-Challenge ("Just a moment...") solver.

Design notes:
  - Backend: Camoufox (stealth Firefox build with realistic OS
    fingerprints) running headed under a virtual X server (Xvfb).
    Real Cloudflare deployments fingerprint --headless=new builds
    (HeadlessChrome UA + missing GPU/audio signals) and refuse to
    mount the Turnstile iframe; running headed under Xvfb keeps the
    UA clean and lets the widget render.
  - HTML template + click strategy borrowed from Boterdrop-Solver:
    minimal host page that loads the CF api.js, plus a CSS shrink
    hack on the .cf-turnstile div so click coordinates land on the
    invisible-mode hit area predictably. Persistent click loop until
    cf-turnstile-response is filled.
  - Single warm browser, persistent profile. Solves are serialised
    per-sitekey (CF escalates difficulty when the same sitekey is hit by
    concurrent tabs of one profile); different keys run in parallel up to
    MAX_WORKERS via a semaphore.
  - solve_challenge_async optionally delegates to a Byparr /
    FlareSolverr proxy via CHALLENGE_PROXY_URL; the in-process browser
    is the fallback.
"""

import asyncio
import contextlib
import html
import json
import logging
import os
import random
import re
import time
from typing import Awaitable, Callable, Optional
from urllib.parse import urlparse

import aiohttp
from camoufox import DefaultAddons
from camoufox.async_api import AsyncCamoufox

from .lifecycle import (
    BrowserOperationTimeout,
    BrowserUnavailable,
    DestinationBlockedError,
    bounded,
    close_camoufox_cleanly,
    close_page,
    install_playwright_transport_guard,
    terminate_pids,
    track_camoufox_pids,
)
from .visual_turnstile import (
    DEFAULT_HEIGHT,
    DEFAULT_WIDTH,
    DisplayContext,
    EphemeralDisplay,
    _SHARED_X11_LOCK,
    click_x11,
    detect_turnstile_checkbox,
    host_camoufox_os,
    position_browser_window,
)


log = logging.getLogger("solver")


def _step(req_id: str, msg: str):
    """Per-request progress trace. Only emitted at DEBUG so INFO stays to one
    line per request even under heavy concurrency."""
    if log.isEnabledFor(logging.DEBUG):
        log.debug("[%s] %s", req_id, msg)


# ---------- Profile + headless mode ----------

def _get_profile_dir() -> str:
    if os.environ.get("TS_PROFILE_DIR"):
        return os.environ["TS_PROFILE_DIR"]
    return "/tmp/ts_profile"


def _solver_proxy() -> Optional[str]:
    """Outbound proxy for the in-process browser (e.g. WARP HTTP proxy).
    Empty -> direct connection."""
    return (os.environ.get("SOLVER_PROXY") or "").strip() or None


def _headless_mode():
    """Default to headed under the entrypoint-managed Xvfb. Headless
    Camoufox/Firefox can still be requested via HEADLESS=true but real
    CF widgets refuse to mount on it."""
    mode = os.environ.get("HEADLESS", "false").lower()
    if mode in ("true", "1", "yes"):
        return True
    if mode in ("virtual",):
        return "virtual"
    return False


# ---------- Singleton browser ----------

class BrowserSingleton:
    def __init__(self, max_concurrent: int):
        self._camoufox: Optional[AsyncCamoufox] = None
        self.browser = None  # playwright BrowserContext when launched with user_data_dir
        self.sem = asyncio.Semaphore(max_concurrent)
        # Per-key locks: CF escalates difficulty when the SAME sitekey is hit
        # by concurrent tabs of one profile, so we serialise per key — but let
        # different keys/sites run in parallel up to the semaphore. Locks are
        # refcounted and dropped when idle so unique keys can't grow the dict.
        self._key_locks: dict[str, asyncio.Lock] = {}
        self._key_refs: dict[str, int] = {}
        self.max_concurrent = max_concurrent
        self._start_lock = asyncio.Lock()
        self.stopped = False
        self.recovery_required = False
        # Idle warm-browser parking during ephemeral /solve-challenge runs:
        # two simultaneous headed Camoufox browsers starve 2-vCPU / 2-GB containers.
        self._active_tabs = 0
        self._parked_for_challenge = False
        self._closing = False
        self._rewarm_task: Optional[asyncio.Task] = None
        self._tracked_pids: set[int] = set()
        self._profile_dir: str = ""
        # Bumped on every launch. A solve that saw the browser die passes the
        # generation it was using to shutdown(); if another solve already
        # relaunched, the request is ignored instead of killing the new browser.
        self.generation = 0

    @contextlib.asynccontextmanager
    async def keyed(self, key: str):
        """Serialise same-key solves; different keys run concurrently."""
        lock = self._key_locks.setdefault(key, asyncio.Lock())
        self._key_refs[key] = self._key_refs.get(key, 0) + 1
        try:
            async with lock:
                yield
        finally:
            self._key_refs[key] -= 1
            if self._key_refs[key] == 0:
                del self._key_refs[key]
                del self._key_locks[key]

    def _is_alive(self) -> bool:
        # Persistent contexts have no .browser handle, so liveness comes from
        # the context "close" event wired up in ensure().
        return self.browser is not None and not self.stopped

    async def ensure(self):
        async with self._start_lock:
            install_playwright_transport_guard()
            self._parked_for_challenge = False
            self._closing = False
            if self._is_alive():
                return
            if self.recovery_required:
                raise BrowserUnavailable("browser_quarantined", restart_required=True)
            if self.browser is not None or self._camoufox is not None:
                log.warning("browser handle stale; closing before relaunch")
                await self._close_locked()
            profile = _get_profile_dir()
            self._profile_dir = profile
            os.makedirs(profile, exist_ok=True)
            # Stale Firefox lock files after a crash-restart block relaunch.
            for stale in ("lock", ".parentlock", "parent.lock"):
                try:
                    p = os.path.join(profile, stale)
                    if os.path.exists(p):
                        os.remove(p)
                except Exception:
                    pass
            proxy = _solver_proxy()
            display = os.environ.get("DISPLAY", "")
            log.info(
                "launching camoufox profile=%s headless=%s proxy=%s DISPLAY=%s",
                profile, _headless_mode(), proxy or "-", display or "<unset>",
            )
            # exclude_addons=[DefaultAddons.UBO] — uBlock Origin sometimes
            # blocks the CF api.js script, which kills widget mount.
            last_err: Exception | None = None
            for attempt in range(1, 4):
                mode = _headless_mode()
                kwargs = dict(
                    headless=mode,
                    humanize=False,
                    persistent_context=True,
                    user_data_dir=profile,
                    os=host_camoufox_os(),
                    locale="en-US",
                    exclude_addons=[DefaultAddons.UBO],
                )
                if mode is False and display:
                    try:
                        from browserforge.fingerprints import Screen
                        kwargs["screen"] = Screen(
                            min_width=1024, max_width=DEFAULT_WIDTH,
                            min_height=700, max_height=DEFAULT_HEIGHT,
                        )
                        kwargs["window"] = (DEFAULT_WIDTH, DEFAULT_HEIGHT)
                        kwargs["config"] = {
                            "screen.width": DEFAULT_WIDTH,
                            "screen.height": DEFAULT_HEIGHT,
                            "window.outerWidth": DEFAULT_WIDTH,
                            "window.outerHeight": DEFAULT_HEIGHT,
                            "window.screenX": 0,
                            "window.screenY": 0,
                        }
                        kwargs["i_know_what_im_doing"] = True
                    except Exception:
                        pass
                if proxy:
                    # geoip=True aligns the spoofed timezone/locale with the
                    # proxy's exit IP, so WARP's geo doesn't contradict the UA.
                    kwargs["proxy"] = {"server": proxy}
                    kwargs["geoip"] = True
                try:
                    self._camoufox = AsyncCamoufox(**kwargs)
                    self.browser = await bounded(self._camoufox.__aenter__(), 35, "browser_launch")
                    self._tracked_pids = track_camoufox_pids(self._camoufox, profile)
                    last_err = None
                    break
                except Exception as e:
                    last_err = e
                    msg = str(e).lower()
                    log.warning(
                        "camoufox launch attempt %d/3 failed: %s",
                        attempt, e,
                    )
                    try:
                        if self._camoufox is not None:
                            await bounded(self._camoufox.__aexit__(None, None, None), 3, "launch_cleanup")
                    except BaseException:
                        self.recovery_required = True
                        self.stopped = True
                        raise BrowserUnavailable("launch_cleanup", restart_required=True) from e
                    self._camoufox = None
                    self.browser = None
                    self._tracked_pids = set()
                    # Display missing → force headless fallback for next try
                    if "cannot open display" in msg or "display" in msg:
                        log.warning(
                            "DISPLAY broken (%s); next attempt HEADLESS=true",
                            display or "?",
                        )
                        os.environ["HEADLESS"] = "true"
                        os.environ.pop("DISPLAY", None)
                    await asyncio.sleep(0.8 * attempt)
            if last_err is not None or self.browser is None:
                raise RuntimeError(
                    f"camoufox failed to launch after retries: {last_err}"
                ) from last_err
            self.stopped = False
            self.generation += 1
            gen = self.generation

            def _on_close(_ctx):
                if self.generation == gen and not self._closing and not self._parked_for_challenge:
                    log.warning("browser context closed (gen %d)", gen)
                    self.stopped = True

            self.browser.on("close", _on_close)
            log.info("camoufox ready (gen %d)", gen)

    async def new_page(self, url: str = ""):
        await self.ensure()
        # FIX(hang): browser.new_page() on a stale handle can block forever;
        # cap it so the dead-browser retry in _run_in_tab actually fires.
        page = await bounded(self.browser.new_page(), 15, "new_page")
        if url:
            try:
                await bounded(page.goto(url, wait_until="domcontentloaded", timeout=30_000), 32, "initial_navigation")
            except BrowserOperationTimeout:
                raise
            except Exception as e:
                log.warning("initial goto failed: %s", e)
        return page

    def invalidate(self, generation: int) -> None:
        if generation == self.generation:
            self.stopped = True

    async def _close_locked(self):
        """Caller owns start lock; never relaunch over an unclosed profile."""
        self.stopped = True
        if self._closing:
            graceful, killed = await close_camoufox_cleanly(
                self._camoufox,
                self.browser,
                self._tracked_pids,
                profile_dir=self._profile_dir,
                stage="browser_shutdown",
                browser_timeout=3.5,
                driver_timeout=2.0,
            )
            if not graceful and killed:
                log.debug("browser shutdown force-killed lingering pids=%s", killed)
            self._camoufox = None
            self.browser = None
            self._tracked_pids = set()
            self.recovery_required = False
            return
        try:
            if self._camoufox is not None:
                await bounded(self._camoufox.__aexit__(None, None, None), 3, "browser_shutdown")
            elif self.browser is not None:
                await bounded(self.browser.close(), 3, "context_shutdown")
        except BaseException as exc:
            if self._tracked_pids:
                await asyncio.to_thread(terminate_pids, self._tracked_pids, 0.3)
            self._camoufox = None
            self.browser = None
            self._tracked_pids = set()
            self.recovery_required = True
            log.error("browser quarantine: shutdown incomplete; process restart required")
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise BrowserUnavailable("browser_shutdown", restart_required=True) from exc
        self._camoufox = None
        self.browser = None
        self._tracked_pids = set()
        self.recovery_required = False

    async def park_for_challenge(self) -> bool:
        """Temporarily close an idle warm browser (or cancel an in-progress
        background rewarm) so an isolated headed /solve-challenge browser gets
        100% CPU and RAM on small containers. Returns True iff caller should
        schedule a background rewarm afterwards."""
        install_playwright_transport_guard()
        # Cancel any pending/recently-started background rewarm first so two
        # back-to-back /solve-challenge requests never overlap a warm launch.
        rewarm = self._rewarm_task
        if rewarm is not None and not rewarm.done():
            rewarm.cancel()
            try:
                await asyncio.wait_for(rewarm, 3)
            except BaseException:
                pass
            self._rewarm_task = None

        async with self._start_lock:
            if self._closing or self.recovery_required:
                return False
            if self._active_tabs > 0 or self._key_refs:
                return False
            was_parked = self._parked_for_challenge
            if self.browser is None and self._camoufox is None:
                if was_parked:
                    return True
                return False
            # Advance generation before closing so the context "close" callback
            # does not mark this intentional park as an unexpected crash.
            self.generation += 1
            t0 = time.monotonic()
            graceful, killed = await close_camoufox_cleanly(
                self._camoufox,
                self.browser,
                self._tracked_pids,
                profile_dir=self._profile_dir,
                stage="browser_park",
                browser_timeout=4.5,
                driver_timeout=2.5,
            )
            elapsed = time.monotonic() - t0
            if graceful and not killed:
                log.info("parked idle warm browser cleanly in %.2fs while running isolated challenge browser", elapsed)
            else:
                log.warning(
                    "parked warm browser with forced cleanup in %.2fs (killed_pids=%s); browser resources released",
                    elapsed, killed,
                )
            self._camoufox = None
            self.browser = None
            self._tracked_pids = set()
            self.stopped = False
            self._parked_for_challenge = True
            return True

    def schedule_rewarm(self) -> None:
        """Restore the warm browser in the background after a parked challenge solve."""
        if self._closing or self.recovery_required or self._is_alive():
            if not self._is_alive():
                self._parked_for_challenge = False
            return
        self._parked_for_challenge = True
        if self._rewarm_task is not None and not self._rewarm_task.done():
            return

        async def _do_rewarm():
            try:
                # Brief debounce so back-to-back /solve-challenge requests cancel
                # the timer instantly without spinning up an extra Camoufox.
                await asyncio.sleep(1.5)
                if self._closing or self._is_alive():
                    return
                await self.ensure()
                log.info("warm browser restored (gen %d)", self.generation)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("background browser rewarm failed: %s", exc)
                self._parked_for_challenge = False

        try:
            loop = asyncio.get_running_loop()
            self._rewarm_task = loop.create_task(_do_rewarm())
        except RuntimeError:
            self._parked_for_challenge = False

    async def shutdown(self, generation: Optional[int] = None):
        if generation is None and self._rewarm_task is not None and not self._rewarm_task.done():
            self._rewarm_task.cancel()
            try:
                await asyncio.wait_for(self._rewarm_task, 2)
            except BaseException:
                pass
            self._rewarm_task = None
        # Launch and teardown use the SAME lock. Recheck generation inside it.
        async with self._start_lock:
            if generation is not None and generation != self.generation:
                return
            self._parked_for_challenge = False
            if self.browser is None and self._camoufox is None:
                return
            await self._close_locked()


_pool: Optional[BrowserSingleton] = None
_pool_lock: Optional[asyncio.Lock] = None
_CHALLENGE_BROWSER_SEM: Optional[asyncio.Semaphore] = None


def _get_challenge_sem() -> asyncio.Semaphore:
    global _CHALLENGE_BROWSER_SEM
    if _CHALLENGE_BROWSER_SEM is None:
        try:
            limit = max(1, int(os.environ.get("MAX_CONCURRENT_CHALLENGES", "1")))
        except ValueError:
            limit = 1
        _CHALLENGE_BROWSER_SEM = asyncio.Semaphore(limit)
    return _CHALLENGE_BROWSER_SEM


async def get_pool(size: Optional[int] = None) -> BrowserSingleton:
    global _pool, _pool_lock
    if _pool_lock is None:
        _pool_lock = asyncio.Lock()
    async with _pool_lock:
        if _pool is None:
            n = size if size is not None else int(os.environ.get("MAX_WORKERS", 8))
            _pool = BrowserSingleton(n)
            await _pool.ensure()
        return _pool


_DEAD_BROWSER_HINTS = (
    "connection closed",
    "browser has been closed",
    "target page, context or browser has been closed",
    "browser context has been closed",
)


def _is_dead_browser_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(h in msg for h in _DEAD_BROWSER_HINTS)


async def _run_in_tab(key: str, url: str, req_id: str,
                      fn: Callable[[object, BrowserSingleton], Awaitable]):
    """Generic resource lifecycle. Do not replay callbacks after side effects."""
    pool = await get_pool()
    async with pool.keyed(key):
        async with pool.sem:
            page = None
            gen = pool.generation
            unhealthy = False
            try:
                await pool.ensure()
                gen = pool.generation
                pool._active_tabs += 1
                page = await pool.new_page(url)
                return await fn(page, pool)
            except asyncio.CancelledError:
                unhealthy = True
                pool.invalidate(gen)
                raise
            except Exception as exc:
                unhealthy = (isinstance(exc, (BrowserOperationTimeout, BrowserUnavailable))
                             or _is_dead_browser_error(exc)
                             or "probe evaluate hung" in str(exc).lower())
                if unhealthy:
                    pool.invalidate(gen)
                    raise BrowserUnavailable(
                        getattr(exc, "stage", "page_probe" if "probe evaluate hung" in str(exc).lower()
                                else "browser_operation"),
                        restart_required=pool.recovery_required,
                    ) from exc
                raise
            finally:
                if pool._active_tabs > 0:
                    pool._active_tabs -= 1
                # Cleanup does not replace the original failure with another timeout.
                if page is not None:
                    try:
                        if not await close_page(page):
                            unhealthy = True
                    except asyncio.CancelledError:
                        pool.invalidate(gen)
                        raise
                if unhealthy:
                    pool.invalidate(gen)
                    try:
                        await bounded(pool.shutdown(gen), 4, "pool_retirement")
                    except asyncio.CancelledError:
                        pool.invalidate(gen)
                        raise
                    except Exception as exc:
                        log.error("[%s] pool retirement failed: %s", req_id, type(exc).__name__)
                        # A newer generation must never be quarantined by an old task.
                        if gen == pool.generation:
                            pool.recovery_required = True
                            pool.invalidate(gen)


# ---------- Turnstile injection ----------
# Minimal host page modelled after Boterdrop. The api.js loads with an
# explicit onload callback and an <p> element keeps the body non-empty
# so layout settles before the widget renders.
_HOST_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>.</title>
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js?onload=onloadTurnstileCallback" async defer></script>
</head>
<body>
__WIDGET__
<p id="ip-display"></p>
</body>
</html>"""


# Firefox network-error pages (dead proxy / DNS fail) look like real
# content (non-empty title + html) — they must never count as "cleared".
_ERR_PAGE_RE = re.compile(
    r"problem loading page|problemloadingpage|server not found|"
    r"connection was reset|connection timed out|server is not responding|"
    r"errorPageContent|errorFooter|network-error|tab-not-found|"
    r"we.re having trouble finding|site can.t be reached|"
    # CF hard-block pages (1020/1016) are NOT a cleared challenge either
    r"attention required|you have been blocked|sorry, you have been blocked|"
    r"cf-error-details|dns points to prohibited",
    re.I,
)

_IS_CHALLENGE_JS = """
(() => {
    const t = (document.title || '').toLowerCase();
    if (t.includes('just a moment') || t.includes('attention required')
            || t.includes('performing security verification')) return true;
    if (document.querySelector('div.challenge-form, #challenge-form, .ray-id, #challenge-error-text')) return true;
    if (document.querySelector('iframe[src*="challenges.cloudflare.com/cdn-cgi"]')) return true;
    if (document.querySelector('script[src*="/cdn-cgi/challenge-platform/"]')) return true;
    return false;
})()
"""

_INTERMEDIATE_REDIRECT_RE = re.compile(
    r"""http-equiv\s*=\s*["']?refresh["']?[^>]*url\s*=|google\.navigateTo\s*\(""",
    re.I,
)


def _is_intermediate_redirect_url(url: str) -> bool:
    if not url:
        return False
    try:
        u = urlparse(url)
    except Exception:
        return False
    host = (u.hostname or "").lower()
    if host in ("www.google.com", "google.com") and u.path.rstrip("/") == "/url":
        return True
    return False


def _is_intermediate_redirect_html(html_str: str, url: str) -> bool:
    if _is_intermediate_redirect_url(url):
        return True
    if not html_str or len(html_str) > 4096:
        return False
    return bool(_INTERMEDIATE_REDIRECT_RE.search(html_str))


def _is_navigation_context_error(exc: BaseException) -> bool:
    low = str(exc).lower()
    return ("execution context was destroyed" in low
            or "cannot find context with specified id" in low)


def _is_challenge_page_body(title: str, html_str: str) -> bool:
    tlow = (title or "").lower()
    if "just a moment" in tlow or "performing security verification" in tlow:
        return True
    hlow = (html_str or "")[:10000].lower()
    return ("performing security verification" in hlow
            and "/cdn-cgi/challenge-platform/" in hlow)


# Destination block / error page detectors.
# Distinguishes genuine cleared content from origin blocks (e.g. WordPress
# alpha-redirect-connector 'Access unavailable' / .arm-block-card), Cloudflare
# WAF/1020 blocks, HTTP 4xx/5xx responses, and Firefox network error pages —
# while avoiding false negatives on normal 200 OK articles discussing HTTP errors.
_BLOCK_TITLE_RE = re.compile(
    r"^\s*(?:"
    r"access\s+unavailable|"
    r"access\s+(?:denied|forbidden|restricted|blocked)|"
    r"403\s+forbidden|403\s+error|401\s+unauthorized|429\s+too\s+many|"
    r"attention\s+required|"
    r"sorry,?\s+you\s+have\s+been\s+blocked|you\s+have\s+been\s+blocked|"
    r"error\s*10(?:06|09|15|16|20)|error\s*52[1-6]|"
    r"request\s+(?:blocked|rejected|denied)|blocked\s+by\b|"
    r"just\s+a\s+moment\b|"
    r"problem\s+loading\s+page|problemloadingpage|server\s+not\s+found|"
    r"connection\s+was\s+reset|connection\s+timed\s*out|"
    r"server\s+is\s+not\s+responding|unable\s+to\s+connect|"
    r"secure\s+connection\s+failed|"
    r"not\s+available\s+in\s+your\s+(?:country|region)|"
    r"dns\s+points\s+to\s+prohibited\s+ip|"
    r"502\s+bad\s+gateway|503\s+service\s+unavailable|504\s+gateway\s+timeout"
    r")\b",
    re.I,
)

_BLOCK_BODY_MARKER_RE = re.compile(
    r"arm-block-card|"
    r"access\s+to\s+this\s+website\s+is\s+currently\s+unavailable|"
    r"cf-error-details|cf-error-code|"
    r"problemloadingpage|errorPageContent|errorFooter|network-error|tab-not-found|"
    r"dns\s+points\s+to\s+prohibited\s+ip|"
    r"you\s+have\s+been\s+blocked\s+from\s+accessing",
    re.I,
)

_SHORT_BLOCK_BODY_RE = re.compile(
    r"sorry,?\s+you\s+have\s+been\s+blocked|"
    r"you\s+have\s+been\s+blocked|"
    r"your\s+access\s+to\s+this\s+(?:site|page|website)\s+has\s+been\s+(?:restricted|blocked|denied)|"
    r"automated\s+(?:access|requests?)\s+(?:is|are)\s+not\s+allowed|"
    r"unusual\s+traffic\s+from\s+your\s+computer\s+network|"
    r"checking\s+if\s+the\s+site\s+connection\s+is\s+secure|"
    r"access\s+to\s+this\s+website\s+is\s+currently\s+unavailable|"
    r"website\s+is\s+currently\s+unavailable",
    re.I,
)


def _short_text(s: str, limit: int = 120) -> str:
    clean = re.sub(r"\s+", " ", (s or "")).strip()
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


def _has_cf_clearance(cookies: Optional[list[dict]]) -> bool:
    return any(isinstance(c, dict) and c.get("name") == "cf_clearance" and c.get("value")
               for c in (cookies or []))


def _detect_destination_block(
    title: str,
    html_str: str,
    http_status: Optional[int] = None,
    final_url: str = "",
    *,
    still_challenge: bool = False,
) -> Optional[dict]:
    """Return structured block info if the destination page is blocked or errored,
    or None if the page represents genuine accessible content.

    Returns dict keys: error_code, response_status, reason, hard_block, kind.
    """
    t = (title or "").strip()
    tlow = t.lower()
    h = html_str or ""
    hlow = h.lower()
    st = int(http_status) if isinstance(http_status, int) and http_status > 0 else 0

    # Active Cloudflare challenge pages ('Just a moment...' / 'Performing security verification').
    if still_challenge or _is_challenge_page_body(t, h):
        # Don't hard-fail active Turnstile challenges while still within solve budget,
        # unless explicitly inspected after timeout/still-challenge state.
        if still_challenge:
            return {
                "error_code": "challenge_not_cleared",
                "response_status": 403,
                "reason": f"Cloudflare challenge page remained active ({t or 'Just a moment...'})",
                "hard_block": False,
                "kind": "cf_challenge",
            }
        # If called during normal check and _is_challenge_page_body matched, caller handles challenge loop.
        return {
            "error_code": "challenge_not_cleared",
            "response_status": 403,
            "reason": f"destination remained on Cloudflare challenge page ({t or 'Just a moment...'})",
            "hard_block": False,
            "kind": "cf_challenge",
        }

    # 1) Unambiguous DOM / CSS block markers (never appear on normal articles).
    if "arm-block-card" in hlow or "access to this website is currently unavailable" in hlow:
        return {
            "error_code": "destination_blocked",
            "response_status": 403,
            "reason": "arm-block-card: Access to this website is currently unavailable.",
            "hard_block": True,
            "kind": "origin_block",
        }
    if ("cf-error-details" in hlow or "cf-error-code" in hlow
            or "dns points to prohibited ip" in hlow):
        return {
            "error_code": "cloudflare_blocked",
            "response_status": 403,
            "reason": _short_text(t or "Cloudflare WAF / access block page"),
            "hard_block": True,
            "kind": "cf_block",
        }
    if any(m in hlow for m in ("problemloadingpage", "errorpagecontent", "errorfooter", "network-error", "tab-not-found")):
        return {
            "error_code": "destination_error",
            "response_status": 502,
            "reason": _short_text(t or "Browser network error page"),
            "hard_block": False,
            "kind": "network_error",
        }

    # 2) High-confidence block/error title match.
    if t and _BLOCK_TITLE_RE.search(t):
        if "just a moment" in tlow:
            return {
                "error_code": "challenge_not_cleared",
                "response_status": 403,
                "reason": f"destination remained on Cloudflare challenge page ({t})",
                "hard_block": False,
                "kind": "cf_challenge",
            }
        if any(k in tlow for k in (
            "attention required", "you have been blocked", "sorry, you have been blocked",
            "error 1020", "error 1015", "error 1016", "error 1006", "error 1009",
            "dns points to prohibited",
        )):
            return {
                "error_code": "cloudflare_blocked",
                "response_status": 403,
                "reason": f"Cloudflare block page: {t}",
                "hard_block": True,
                "kind": "cf_block",
            }
        if "access unavailable" in tlow or "access to this website is currently unavailable" in hlow:
            return {
                "error_code": "destination_blocked",
                "response_status": 403,
                "reason": f"destination returned '{t}' (access unavailable)",
                "hard_block": True,
                "kind": "origin_block",
            }
        if any(k in tlow for k in (
            "access denied", "access forbidden", "access restricted", "access blocked",
            "403 forbidden", "403 error", "401 unauthorized", "request blocked",
            "request rejected", "request denied", "blocked by",
            "not available in your country", "not available in your region",
        )):
            return {
                "error_code": "destination_blocked",
                "response_status": 403,
                "reason": f"destination block page: '{t}'",
                "hard_block": True,
                "kind": "origin_block",
            }
        if "429" in tlow or "too many" in tlow:
            return {
                "error_code": "destination_rate_limited",
                "response_status": 502,
                "reason": f"destination rate-limited: '{t}'",
                "hard_block": True,
                "kind": "rate_limit",
            }
        if any(k in tlow for k in (
            "502 bad gateway", "503 service unavailable", "504 gateway timeout",
            "error 521", "error 522", "error 523", "error 524", "error 525", "error 526",
            "connection timed out", "connection was reset", "server not found",
            "server is not responding", "unable to connect", "secure connection failed",
            "problem loading page",
        )):
            return {
                "error_code": "destination_error",
                "response_status": 502,
                "reason": f"destination error page: '{t}'",
                "hard_block": False,
                "kind": "origin_error",
            }
        return {
            "error_code": "destination_blocked",
            "response_status": 403,
            "reason": f"destination block/error title: '{t}'",
            "hard_block": True,
            "kind": "origin_block",
        }

    # 3) Short-page body block signatures (avoids false negatives on full articles).
    if len(h) < 12000:
        m = _SHORT_BLOCK_BODY_RE.search(h)
        if m:
            phrase = m.group(0)
            if "checking if the site connection is secure" in phrase.lower():
                return {
                    "error_code": "challenge_not_cleared",
                    "response_status": 403,
                    "reason": "Cloudflare security verification did not clear",
                    "hard_block": False,
                    "kind": "cf_challenge",
                }
            return {
                "error_code": "destination_blocked",
                "response_status": 403,
                "reason": f"destination block message: '{phrase}'",
                "hard_block": True,
                "kind": "origin_block",
            }

    # 4) Actual HTTP response status of the destination document.
    if st >= 400:
        if st in (401, 403, 451):
            return {
                "error_code": "destination_blocked",
                "response_status": 403,
                "reason": f"destination returned HTTP {st}" + (f" '{t}'" if t else ""),
                "hard_block": True,
                "kind": "origin_block",
            }
        if st == 429:
            return {
                "error_code": "destination_rate_limited",
                "response_status": 502,
                "reason": f"destination returned HTTP 429 Too Many Requests" + (f" '{t}'" if t else ""),
                "hard_block": True,
                "kind": "rate_limit",
            }
        if st >= 500:
            return {
                "error_code": "destination_error",
                "response_status": 502,
                "reason": f"destination returned HTTP {st}" + (f" '{t}'" if t else ""),
                "hard_block": False,
                "kind": "origin_error",
            }
        return {
            "error_code": "destination_http_error",
            "response_status": 502,
            "reason": f"destination returned HTTP {st}" + (f" '{t}'" if t else ""),
            "hard_block": True,
            "kind": "http_error",
        }

    return None


def _build_block_hint(
    block_info: dict,
    final_url: str,
    title: str,
    http_status: Optional[int],
    cf_cleared: bool,
) -> str:
    host = ""
    try:
        host = urlparse(final_url).hostname or ""
    except Exception:
        pass
    kind = block_info.get("kind") or ""
    reason = block_info.get("reason") or ""
    if kind == "cf_block":
        return (
            f"Cloudflare blocked access to {host or final_url} ({reason}). "
            "Configure a residential egress proxy via per-request 'proxy' or SOLVER_PROXY env var."
        )
    if kind == "origin_block":
        if cf_cleared:
            return (
                f"Cloudflare challenge cleared (cf_clearance issued), but the destination server "
                f"({host or final_url}) blocked this IP with HTTP {http_status or 403} "
                f"{repr(title) if title else '(blocked page)'}. "
                "The origin server is likely blocking datacenter/VPS IPs. "
                "Configure a residential egress proxy via per-request 'proxy' or SOLVER_PROXY env var, "
                "or allow this server's IP on the destination site."
            )
        return (
            f"Destination server ({host or final_url}) blocked access with HTTP {http_status or 403} "
            f"{repr(title) if title else '(blocked page)'}. "
            "The origin server may be blocking datacenter/VPS IPs or this request. "
            "Configure a residential egress proxy via per-request 'proxy' or SOLVER_PROXY env var, "
            "or allow this server's IP on the destination site."
        )
    if kind == "cf_challenge":
        return (
            "Cloudflare challenge page did not clear within the solve window. "
            "Retry with a higher timeout or configure a residential egress proxy via 'proxy' / SOLVER_PROXY."
        )
    return (
        f"Destination ({host or final_url}) returned an error response ({reason}). "
        "Verify the target URL is reachable or configure an egress proxy via 'proxy' / SOLVER_PROXY."
    )


async def _extract_cookies(context, final_url: str, orig_url: str, req_id: str = "-") -> list[dict]:
    """Return first-party cookies matching final_url or orig_url, cf_clearance first."""
    if context is None or not hasattr(context, "cookies"):
        log.warning("[%s] cookie context missing or lacks .cookies(): %r", req_id, type(context).__name__)
        return []
    hosts = set()
    urls_arg = []
    for u in (final_url, orig_url):
        if not u:
            continue
        urls_arg.append(u)
        try:
            h = urlparse(u).hostname
            if h:
                hosts.add(h)
        except Exception:
            pass
    raw_cookies = None
    try:
        raw_cookies = await bounded(context.cookies(), 6, "page_cookies")
    except Exception as exc:
        log.debug("[%s] context.cookies() failed (%s); retrying with urls=%s", req_id, exc, urls_arg)
        if urls_arg:
            try:
                raw_cookies = await bounded(context.cookies(urls_arg), 5, "page_cookies_urls")
            except Exception as exc2:
                log.warning("[%s] cookie extraction failed: %s / %s", req_id, exc, exc2)
                return []
        else:
            return []
    log.debug(
        "[%s] raw cookies=%d domains=%s target_hosts=%s",
        req_id,
        len(raw_cookies or []),
        [(c.get("name"), c.get("domain")) for c in (raw_cookies or [])[:15]],
        sorted(hosts),
    )
    cookies = []
    seen = set()
    for c in raw_cookies or []:
        dom = c.get("domain", "")
        if hosts and not any(_match_host(h, dom) for h in hosts):
            continue
        key = (c.get("name"), dom, c.get("path", "/"))
        if key in seen:
            continue
        seen.add(key)
        cookies.append({
            "name": c["name"],
            "value": c["value"],
            "domain": dom,
            "path": c.get("path", "/"),
            "expires": c.get("expires", -1),
        })
    # Put cf_clearance first when present for caller convenience.
    cookies.sort(key=lambda c: 0 if c.get("name") == "cf_clearance" else 1)
    return cookies


def _challenge_camoufox_kwargs(
    *,
    use_headed: bool,
    disp: Optional[str],
    width: int,
    height: int,
    proxy: Optional[str] = None,
) -> dict:
    kwargs: dict = dict(
        headless=not use_headed,
        humanize=False,
        os=host_camoufox_os(),
        locale="en-US",
        exclude_addons=[DefaultAddons.UBO],
    )
    if disp:
        kwargs["virtual_display"] = disp
    if use_headed and disp:
        try:
            from browserforge.fingerprints import Screen
            kwargs["screen"] = Screen(
                min_width=1024, max_width=width,
                min_height=700, max_height=height,
            )
            kwargs["window"] = (width, height)
            kwargs["config"] = {
                "screen.width": width,
                "screen.height": height,
                "window.outerWidth": width,
                "window.outerHeight": height,
                "window.screenX": 0,
                "window.screenY": 0,
            }
            kwargs["i_know_what_im_doing"] = True
        except Exception:
            pass
    if proxy:
        kwargs["proxy"] = {"server": proxy}
        kwargs["geoip"] = True
    return kwargs


def _attr(v: str) -> str:
    return html.escape(str(v), quote=True)


async def _turnstile_on_page(page, sitekey: str, siteurl: str, req_id: str,
                              timeout: int, action: Optional[str] = None,
                              cdata: Optional[str] = None) -> str:
    """Solve Turnstile via route-intercepted host HTML (Boterdrop pattern)."""
    loop = asyncio.get_event_loop()
    t0 = loop.time()

    target = siteurl if siteurl.endswith("/") else siteurl + "/"

    # Attribute-escaped: the host page is served under the target's origin
    # inside the shared persistent profile, so raw interpolation would let a
    # caller run script with that origin's cookies.
    widget_div = (
        f'<div class="cf-turnstile" style="background:white;" data-sitekey="{_attr(sitekey)}"'
        + (f' data-action="{_attr(action)}"' if action else "")
        + (f' data-cdata="{_attr(cdata)}"' if cdata else "")
        + "></div>"
    )
    body = _HOST_HTML.replace("__WIDGET__", widget_div)

    await page.route(target, lambda route: route.fulfill(
        body=body, status=200, content_type="text/html; charset=utf-8"))
    await page.goto(target)
    _step(req_id, f"route intercepted {target}")

    # CSS hack from Boterdrop — narrowing the cf-turnstile div makes
    # the click coords land on the checkbox hit area in invisible mode.
    try:
        await page.eval_on_selector(
            "//div[@class='cf-turnstile']", "el => el.style.width = '70px'"
        )
    except Exception:
        pass

    deadline = t0 + timeout
    poll = 0.3
    while loop.time() < deadline:
        try:
            value = await page.input_value("[name=cf-turnstile-response]", timeout=400)
        except Exception:
            value = None
        if value:
            _step(req_id, f"token obtained ({loop.time() - t0:.1f}s)")
            return value
        # Click the parent div to coax invisible widgets into firing.
        try:
            await page.locator("//div[@class='cf-turnstile']").click(timeout=400)
        except Exception:
            pass
        await asyncio.sleep(poll)

    raise TimeoutError(f"turnstile timeout after {timeout}s")


async def solve_async(sitekey: str, siteurl: str, req_id: str = "-",
                      timeout: int = 45, action: Optional[str] = None,
                      cdata: Optional[str] = None) -> str:
    _step(req_id, f"opening tab for {siteurl}")

    async def run(page, _pool):
        return await _turnstile_on_page(page, sitekey, siteurl, req_id, timeout, action, cdata)

    return await _run_in_tab(sitekey, "", req_id, run)


# ---------- JS Challenge ("Just a moment...") ----------

_CF_WIDGET_RECT_JS = """
(() => {
    for (const f of document.querySelectorAll('iframe')) {
        const src = f.src || f.getAttribute('src') || '';
        if (!src.includes('challenges.cloudflare.com')) continue;
        const r = f.getBoundingClientRect();
        if (r.width > 50 && r.height > 20) return {x:r.x, y:r.y, w:r.width, h:r.height};
    }
    const el = document.querySelector('#hQLfM7, .main-wrapper .ch-title-zone + div');
    if (el) {
        const r = el.getBoundingClientRect();
        if (r.width > 50 && r.height > 20) return {x:r.x, y:r.y, w:r.width, h:r.height};
    }
    return null;
})()
"""


def _match_host(target_host: str, cdomain: str) -> bool:
    d = (cdomain or "").lstrip(".").lower()
    h = (target_host or "").lower()
    return bool(h) and bool(d) and (h == d or h.endswith("." + d))


def _challenge_proxy() -> tuple[Optional[str], str]:
    """Return (base_url, kind) for the configured challenge proxy."""
    url = os.environ.get("CHALLENGE_PROXY_URL") or os.environ.get("FLARESOLVERR_URL") or ""
    url = url.rstrip("/")
    if not url:
        return None, ""
    kind = (os.environ.get("CHALLENGE_PROXY_KIND")
            or ("flaresolverr" if os.environ.get("FLARESOLVERR_URL") else "byparr")).lower()
    return url, kind


async def _solve_via_proxy(siteurl: str, req_id: str, timeout: int,
                          proxy: Optional[str] = None) -> Optional[dict]:
    url, kind = _challenge_proxy()
    if not url:
        return None
    _step(req_id, f"delegating to {kind} -> {url}")

    candidates = [siteurl]
    try:
        u = urlparse(siteurl)
        if u.path and not u.path.endswith("/") and "." not in u.path.rsplit("/", 1)[-1] and not u.query:
            fixed = siteurl.rstrip() + "/"
            if fixed != siteurl:
                candidates.append(fixed)
    except Exception:
        pass

    if kind == "byparr":
        payload_base = {"cmd": "request.get", "max_timeout": max(5, timeout)}
    else:
        payload_base = {"cmd": "request.get", "maxTimeout": max(5000, timeout * 1000)}

    # Route the challenge fetch through the same egress proxy as the browser.
    eff_proxy = (proxy or "").strip() or _solver_proxy()
    if eff_proxy:
        payload_base["proxy"] = {"url": eff_proxy}

    loop = asyncio.get_event_loop()
    t0 = loop.time()
    data = None
    last_err = None
    for i, try_url in enumerate(candidates):
        if i:
            _step(req_id, f"retrying with trailing slash -> {try_url}")
        payload = {**payload_base, "url": try_url}
        try:
            conn_timeout = aiohttp.ClientTimeout(total=timeout + 15)
            async with aiohttp.ClientSession(timeout=conn_timeout) as s:
                async with s.post(f"{url}/v1", json=payload) as resp:
                    body_text = await resp.text()
                    if resp.status == 200:
                        try:
                            parsed = json.loads(body_text)
                        except ValueError:
                            parsed = None
                        if not isinstance(parsed, dict):
                            last_err = f"{kind}: non-JSON response: {body_text[:200]}"
                            continue
                        if (parsed.get("status") or "").lower() == "ok":
                            data = parsed
                            break
                        last_err = f"{kind}: {parsed.get('message') or parsed}"
                        continue
                    last_err = f"{kind} HTTP {resp.status}: {body_text[:200]}"
        except asyncio.TimeoutError:
            last_err = f"{kind} did not respond within {timeout + 15}s"
        except aiohttp.ClientError as e:
            last_err = f"{kind} connection error: {e}"

    if data is None:
        raise RuntimeError(last_err or f"{kind}: unknown failure")

    sol = data.get("solution") or {}
    final_url = sol.get("url") or siteurl
    target_host = urlparse(final_url).hostname or ""
    raw_cookies = sol.get("cookies") or []
    cookies = []
    for c in raw_cookies:
        if not _match_host(target_host, c.get("domain", "")):
            continue
        cookies.append({
            "name": c.get("name"),
            "value": c.get("value"),
            "domain": c.get("domain"),
            "path": c.get("path", "/"),
            "expires": c.get("expiry") if c.get("expiry") is not None else c.get("expires", -1),
        })

    html_ = sol.get("response") or ""
    title = ""
    low = html_.lower()
    a = low.find("<title")
    if a != -1:
        b = low.find(">", a)
        c_ = low.find("</title>", b)
        if b != -1 and c_ != -1:
            title = html_[b + 1:c_].strip()

    raw_status = sol.get("status")
    upstream_status = int(raw_status) if isinstance(raw_status, int) and raw_status > 0 else None
    cf_cleared = _has_cf_clearance(cookies)
    block_info = _detect_destination_block(title, html_, http_status=upstream_status, final_url=final_url)
    if block_info is not None:
        hint = _build_block_hint(block_info, final_url, title, upstream_status, cf_cleared)
        raise DestinationBlockedError(
            f"destination blocked access ({block_info['reason']}) at {final_url}",
            error_code=block_info["error_code"],
            http_status=upstream_status,
            response_status=block_info["response_status"],
            url=final_url,
            title=title,
            reason=block_info["reason"],
            cf_cleared=cf_cleared,
            hint=hint,
        )

    user_agent = sol.get("userAgent") or sol.get("user_agent") or ""
    _step(req_id, f"{kind} cleared ({loop.time() - t0:.1f}s, cookies={len(cookies)}, status={upstream_status})")
    return {
        "cleared": True,
        "blocked": False,
        "upstream_status": upstream_status or 200,
        "cf_cleared": cf_cleared,
        "url": final_url,
        "title": title,
        "user_agent": user_agent,
        "cookies": cookies,
        "html": html_,
    }


async def solve_challenge_async(siteurl: str, req_id: str = "-",
                                 timeout: int = 45,
                                 proxy: Optional[str] = None) -> dict:
    """Open page, clear Cloudflare challenge (including interactive Turnstile),
    follow client-side intermediate redirects, verify the final destination is
    genuinely accessible (not blocked / 4xx / 5xx), and return cookies + final html.

    proxy (optional, new): per-request egress — a short-lived camoufox dials
    through this URL instead of the shared warm browser, so callers can clear
    challenges from a residential exit when this box's IP is hard-blocked.
    """
    install_playwright_transport_guard()
    proxy_url, proxy_kind = _challenge_proxy()
    if proxy_url:
        try:
            result = await _solve_via_proxy(siteurl, req_id, timeout, proxy=proxy)
            if result is not None:
                return result
        except DestinationBlockedError:
            raise
        except Exception as e:
            log.warning("[%s] %s failed, falling back to camoufox: %s",
                        req_id, proxy_kind or "proxy", e)

    eff_proxy = (proxy or "").strip() or _solver_proxy()
    log.info("[%s] challenge start url=%s proxy=%s", req_id, siteurl, "configured" if eff_proxy else "direct")
    _step(req_id, f"opening tab -> {siteurl}")
    use_headed = (_headless_mode() is not True)

    async def run(page, browser_ctx, disp_ctx: DisplayContext):
        loop = asyncio.get_event_loop()
        t0 = loop.time()
        run_budget = (float(timeout) + 8.0) if timeout >= 40 else max(4.0, float(timeout) - 0.5)
        deadline = t0 + run_budget
        cleared = False
        attempts = 0
        visual_clicks = 0
        dom_clicks = 0
        last_click = 0.0
        last_dom_probe = 0.0
        last_debug_log = 0.0
        last_is_challenge = True
        intermediate_since: Optional[float] = None
        reloaded = False
        probe_timeouts = 0
        win_rect: Optional[tuple[int, int, int, int]] = (
            (0, 0, disp_ctx.width, disp_ctx.height) if disp_ctx.display else None
        )
        reposition_checks = 0
        cf_challenged_seen = False
        cf_clear_logged = False
        challenged_hosts: set[str] = set()
        main_doc_responses: list[tuple[int, str, bool]] = []
        last_landed_sig: Optional[tuple[int, str, str]] = None

        def _on_response(resp):
            nonlocal cf_challenged_seen
            try:
                req_obj = resp.request
                if getattr(req_obj, "resource_type", "") != "document":
                    return
                if getattr(resp, "frame", None) != getattr(page, "main_frame", None):
                    return
                st = int(resp.status)
                rurl = resp.url or ""
                hdrs = getattr(resp, "headers", None) or {}
                cf_hdr = str(hdrs.get("cf-mitigated") or "").lower()
                is_cf = (cf_hdr == "challenge")
                main_doc_responses.append((st, rurl, is_cf))
                if is_cf:
                    cf_challenged_seen = True
                    try:
                        h = urlparse(rurl).hostname
                        if h:
                            challenged_hosts.add(h)
                    except Exception:
                        pass
            except Exception:
                pass

        try:
            page.on("response", _on_response)
        except Exception:
            pass

        async def _eval(js, cap=7):
            # Preserve the real exception. A navigation/context failure is not
            # evidence of a hung browser, and must not be replaced with None.
            return await bounded(page.evaluate(js), cap, "page_probe")

        async def _current_http_status(cur_url: str) -> int:
            # 1) Firefox PerformanceNavigationTiming.responseStatus matches the CURRENT document
            #    (unaffected by earlier 403 CF challenge hops on the same tab).
            try:
                nav_st = await _eval(
                    "() => { const n = performance.getEntriesByType('navigation')[0];"
                    " return (n && typeof n.responseStatus === 'number' && n.responseStatus > 0)"
                    " ? n.responseStatus : 0; }",
                    cap=2.5,
                )
                if isinstance(nav_st, int) and nav_st > 0:
                    return nav_st
            except Exception:
                pass
            # 2) Fallback to latest recorded main-frame document response matching cur_url.
            cur_base = (cur_url or "").split("#")[0]
            for st, rurl, _ in reversed(main_doc_responses):
                if not cur_base or (rurl or "").split("#")[0] == cur_base:
                    return st
            if main_doc_responses:
                return main_doc_responses[-1][0]
            return 0

        async def _with_x11_lock(coro):
            if disp_ctx.uses_shared_display:
                async with _SHARED_X11_LOCK:
                    return await coro
            return await coro

        async def _probe_visual(allow_dark: bool):
            nonlocal win_rect, reposition_checks
            if not disp_ctx.display:
                return "none", None, "no-display"
            if reposition_checks < 6 and reposition_checks <= attempts + 1:
                reposition_checks += 1
                rect = await asyncio.to_thread(
                    position_browser_window,
                    disp_ctx.display,
                    disp_ctx.width,
                    disp_ctx.height,
                )
                if rect is not None:
                    win_rect = rect
            return await asyncio.to_thread(
                detect_turnstile_checkbox,
                disp_ctx.display,
                win_rect,
                dark_mode_fallback=allow_dark,
            )

        async def _dom_fallback_click() -> bool:
            # 1) precise click: checkbox inside the CF iframe
            try:
                for fr in list(page.frames):
                    if "challenges.cloudflare.com" in (fr.url or ""):
                        cb = fr.locator("input[type=checkbox]").first
                        await bounded(cb.click(timeout=1000), 2.5, "iframe_click")
                        return True
            except Exception:
                pass
            # 2) fallback: coordinates on the widget rect (only if visible in DOM)
            try:
                rect = await _eval(_CF_WIDGET_RECT_JS, cap=2.5)
            except Exception:
                rect = None
            if isinstance(rect, dict):
                cx = rect["x"] + 28 + random.uniform(-3, 3)
                cy = rect["y"] + rect["h"] / 2 + random.uniform(-3, 3)
                try:
                    await bounded(page.mouse.move(cx - 60, cy - 20), 1.5, "mouse_move")
                    await asyncio.sleep(0.05)
                    await bounded(page.mouse.move(cx, cy), 1.5, "mouse_move")
                    await asyncio.sleep(0.03)
                    await bounded(page.mouse.click(cx, cy), 2.5, "mouse_click")
                    return True
                except Exception as e:
                    _step(req_id, f"dom click error: {e}")
            return False

        async def _raise_blocked(block_info: dict, b_url: str, b_title: str, b_status: int):
            cookie_ctx = getattr(page, "context", None) or browser_ctx
            ck_list = await _extract_cookies(cookie_ctx, b_url or siteurl, siteurl, req_id=req_id)
            cf_ok = _has_cf_clearance(ck_list)
            eff_status = b_status if (b_status and b_status >= 400) else block_info["response_status"]
            hint = _build_block_hint(block_info, b_url or siteurl, b_title, eff_status, cf_ok)
            msg = (
                f"destination blocked access (HTTP {eff_status}): "
                f"{repr(b_title) if b_title else block_info['reason']} — {block_info['reason']} "
                f"at {b_url or siteurl}"
            )
            log.warning(
                "[%s] destination blocked http_status=%s code=%s title=%r cf_cleared=%s url=%s reason=%s",
                req_id, eff_status, block_info["error_code"], b_title, cf_ok, (b_url or siteurl)[:140], block_info["reason"],
            )
            raise DestinationBlockedError(
                msg,
                error_code=block_info["error_code"],
                http_status=eff_status,
                response_status=block_info["response_status"],
                url=b_url or siteurl,
                title=b_title,
                reason=block_info["reason"],
                cf_cleared=cf_ok,
                hint=hint,
            )

        while loop.time() < deadline:
            now = loop.time()

            # Fast path: if browser is on an intermediate redirect (e.g. google.com/url),
            # wait for its JS/meta redirect to land on the true destination before probing.
            try:
                cur_url = page.url or ""
            except Exception as exc:
                if _is_dead_browser_error(exc):
                    raise
                cur_url = ""

            if _is_intermediate_redirect_url(cur_url):
                if intermediate_since is None:
                    intermediate_since = now
                    log.info("[%s] intermediate redirect detected: %s", req_id, cur_url[:120])
                if (now - intermediate_since) < 12.0 and (deadline - now) > 0.6:
                    await asyncio.sleep(0.4)
                    continue

            # Step 1: fast visual Turnstile detection & native X11 click (no Juggler IPC).
            vstate = "none"
            if disp_ctx.display and (now - t0) >= 0.8:
                try:
                    vstate, vpos, vdetail = await _with_x11_lock(
                        _probe_visual(allow_dark=last_is_challenge and (now - t0) >= 4.0)
                    )
                except Exception as exc:
                    vstate, vpos, vdetail = "none", None, f"visual-err:{exc}"
                    _step(req_id, f"visual probe error: {exc}")

                if (now - last_debug_log) >= 4.0:
                    last_debug_log = now
                    log.debug(
                        "[%s] t=%.1fs visual=%s (%s) win=%s url=%s clicks=%d/%d",
                        req_id, now - t0, vstate, vdetail, win_rect, (cur_url or "")[:90], visual_clicks, dom_clicks,
                    )

                if vstate == "ready" and vpos and visual_clicks < 6 and (
                    visual_clicks == 0 or (now - last_click) >= 4.5
                ):
                    cx, cy = vpos
                    _step(
                        req_id,
                        f"visual turnstile click #{visual_clicks + 1} at ({cx},{cy}) "
                        f"({deadline - now:.0f}s left, {vdetail})",
                    )
                    try:
                        await _with_x11_lock(click_x11(disp_ctx.display, cx, cy))
                        visual_clicks += 1
                        last_click = loop.time()
                        last_dom_probe = 0.0
                        await asyncio.sleep(0.55)
                        continue
                    except Exception as exc:
                        _step(req_id, f"visual click failed ({exc}); falling back to dom click")

                if vstate == "verifying":
                    # Cloudflare Turnstile is actively verifying (green spinner/check) — do not click.
                    await asyncio.sleep(0.45)
                    # Only check DOM occasionally while verifying to avoid Juggler stalls.
                    if cur_url.startswith("http") and (now - last_dom_probe) < 2.5:
                        continue

            # Step 2: DOM challenge probe (run immediately when no visual widget or on headless/periodic check).
            need_dom_probe = (
                (not disp_ctx.display)
                or vstate == "none"
                or (now - last_dom_probe) >= 2.0
            )
            if not need_dom_probe:
                await asyncio.sleep(0.4)
                continue

            last_dom_probe = loop.time()
            try:
                is_challenge = await _eval(_IS_CHALLENGE_JS, cap=3.5)
                probe_timeouts = 0
            except Exception as exc:
                if _is_dead_browser_error(exc):
                    raise
                if _is_navigation_context_error(exc):
                    _step(req_id, "navigation context changed during probe; waiting...")
                    intermediate_since = intermediate_since or loop.time()
                    await asyncio.sleep(0.35)
                    continue
                if isinstance(exc, BrowserOperationTimeout):
                    probe_timeouts += 1
                    if disp_ctx.display and disp_ctx.owns_xvfb and probe_timeouts < 8:
                        _step(req_id, "transient page_probe timeout; continuing visual wait")
                        await asyncio.sleep(0.45)
                        continue
                    if probe_timeouts < 3:
                        _step(req_id, "transient page_probe timeout; retrying")
                        await asyncio.sleep(0.45)
                        continue
                raise

            if not isinstance(is_challenge, bool):
                raise RuntimeError("page probe returned a non-boolean result")

            last_is_challenge = is_challenge
            if is_challenge:
                cf_challenged_seen = True
                if cur_url:
                    try:
                        h = urlparse(cur_url).hostname
                        if h:
                            challenged_hosts.add(h)
                    except Exception:
                        pass
            if not is_challenge:
                try:
                    _url = page.url or ""
                    _title = (await bounded(page.title(), 3.5, "page_title") or "").strip()
                    _html = await bounded(page.content(), 4.5, "page_content") or ""
                except Exception as exc:
                    if _is_dead_browser_error(exc):
                        raise
                    if _is_navigation_context_error(exc):
                        _step(req_id, "navigation context changed during clear check; waiting...")
                        intermediate_since = intermediate_since or loop.time()
                        await asyncio.sleep(0.35)
                        continue
                    _url, _title, _html = "", "", ""

                _still_chl = _is_challenge_page_body(_title, _html)
                _inter_redir = _is_intermediate_redirect_html(_html, _url)

                if _inter_redir:
                    if intermediate_since is None:
                        intermediate_since = loop.time()
                        log.info("[%s] intermediate redirect body detected on %s", req_id, _url[:120])
                    if (loop.time() - intermediate_since) < 12.0 and (deadline - loop.time()) > 0.6:
                        await asyncio.sleep(0.4)
                        continue
                else:
                    intermediate_since = None

                if _still_chl:
                    cf_challenged_seen = True
                    last_is_challenge = True
                    if _url:
                        try:
                            h = urlparse(_url).hostname
                            if h:
                                challenged_hosts.add(h)
                        except Exception:
                            pass
                else:
                    # Document is not an active CF challenge or intermediate redirect.
                    # Read its real HTTP response status & check for block / error pages!
                    _http_status = await _current_http_status(_url)
                    _err_page = _ERR_PAGE_RE.search(f"{_title}\n{(_html or '')[:4000]}")
                    _block_info = _detect_destination_block(
                        _title, _html, http_status=_http_status, final_url=_url, still_challenge=False
                    )
                    landed_sig = (_http_status, _url, _title)
                    if landed_sig != last_landed_sig and _url and not _url.startswith("about:"):
                        last_landed_sig = landed_sig
                        log.info("[%s] landed on HTTP %s %s title=%r", req_id, _http_status or "?", _url[:140], _title)

                    if _block_info is not None or _err_page:
                        if _block_info is None:
                            _block_info = {
                                "error_code": "destination_blocked",
                                "response_status": 403,
                                "reason": _short_text(_title or "error page"),
                                "hard_block": True,
                                "kind": "origin_block",
                            }
                        # Only transient 5xx / network errors get one reload retry;
                        # hard blocks (403 Access unavailable / arm-block-card / CF 1020 / 429 / 404) fail fast!
                        can_reload = (
                            not _block_info.get("hard_block")
                            and not reloaded
                            and (deadline - loop.time()) > 8.0
                        )
                        if can_reload:
                            reloaded = True
                            log.info(
                                "[%s] transient destination error (%s); retrying once via reload",
                                req_id, _block_info["reason"],
                            )
                            try:
                                await bounded(
                                    page.reload(wait_until="commit", timeout=10_000),
                                    min(12.0, max(4.0, deadline - loop.time())),
                                    "page_reload",
                                )
                                if disp_ctx.display:
                                    await asyncio.to_thread(
                                        position_browser_window, disp_ctx.display, disp_ctx.width, disp_ctx.height
                                    )
                            except Exception as e:
                                _step(req_id, f"error-page reload failed: {e}")
                            attempts += 1
                            await asyncio.sleep(0.5)
                            continue
                        await _raise_blocked(_block_info, _url, _title, _http_status)

                    if (_url and not _url.startswith("about:")
                            and _title
                            and len(_html) > 150
                            and not _inter_redir
                            and (_http_status == 0 or (200 <= _http_status < 400))):
                        cleared = True
                        break

            attempts += 1
            if attempts == 1:
                log.info("[%s] CF challenge detected; clearing...", req_id)

            now = loop.time()
            # Fallback DOM/iframe click when visual X11 didn't find a widget (e.g. headless or custom DOM widget).
            allow_dom_click = (
                dom_clicks < 8
                and (now - t0) >= 1.2
                and (dom_clicks == 0 or (now - last_click) >= 4.0)
                and (not disp_ctx.display or (vstate == "none" and (now - t0) >= 4.0))
            )
            if allow_dom_click:
                if await _dom_fallback_click():
                    dom_clicks += 1
                    last_click = loop.time()
                    _step(
                        req_id,
                        f"dom interactive click #{dom_clicks} ({deadline - now:.0f}s left)",
                    )
                else:
                    last_click = now

            # One mid-way reload if still stuck on a challenge with no visible widget.
            if (not reloaded
                    and (visual_clicks + dom_clicks) >= 3
                    and now - t0 > max(12.0, timeout * 0.45)):
                reloaded = True
                _step(req_id, "reload retry — challenge still up")
                try:
                    await bounded(
                        page.reload(wait_until="commit", timeout=10_000),
                        min(12.0, max(4.0, deadline - loop.time())),
                        "page_reload",
                    )
                    if disp_ctx.display:
                        await asyncio.to_thread(
                            position_browser_window, disp_ctx.display, disp_ctx.width, disp_ctx.height
                        )
                except Exception as e:
                    _step(req_id, f"reload error: {e}")

            await asyncio.sleep(0.4 if vstate == "ready" else 0.5)

        if not cleared:
            raise TimeoutError(f"challenge did not clear within {timeout}s")

        # Wait briefly (bounded by deadline) for the cleared destination document to finish loading
        # so we return complete HTML and final HTTP status rather than a partially parsed DOM.
        settle_deadline = min(deadline, loop.time() + 4.0)
        prev_len = -1
        stable_hits = 0
        while loop.time() < settle_deadline:
            try:
                ready_info = await bounded(
                    page.evaluate("() => ({rs: document.readyState, len: document.documentElement ? document.documentElement.outerHTML.length : 0, t: document.title || ''})"),
                    2.0,
                    "page_ready_state",
                )
                if isinstance(ready_info, dict):
                    cur_len = int(ready_info.get("len") or 0)
                    rs = ready_info.get("rs")
                    if rs == "complete" and cur_len > 150:
                        break
                    if cur_len > 150 and cur_len == prev_len and (ready_info.get("t") or "").strip():
                        stable_hits += 1
                        if stable_hits >= 2:
                            break
                    else:
                        stable_hits = 0
                    prev_len = cur_len
            except Exception as exc:
                if _is_dead_browser_error(exc):
                    raise
                if _is_navigation_context_error(exc):
                    _step(req_id, "navigation during settle; continuing...")
            await asyncio.sleep(0.35)

        # Extract final result with bounded retries if a trailing redirect finishes mid-extraction.
        final_url = ""
        title = ""
        user_agent = ""
        html_ = ""
        for extract_try in range(3):
            try:
                final_url = page.url or ""
                title = (await bounded(page.title(), 5, "page_title") or "").strip()
                user_agent = (await _eval("navigator.userAgent", cap=4) or "").strip()
                html_ = await bounded(page.content(), 8, "page_content") or ""
                break
            except Exception as exc:
                if _is_dead_browser_error(exc):
                    raise
                if _is_navigation_context_error(exc) and extract_try < 2 and loop.time() < deadline:
                    await asyncio.sleep(0.5)
                    continue
                raise

        final_status = await _current_http_status(final_url)
        cookie_ctx = getattr(page, "context", None) or browser_ctx
        cookies = await _extract_cookies(cookie_ctx, final_url or siteurl, siteurl, req_id=req_id)
        cf_cleared = _has_cf_clearance(cookies)
        if cf_challenged_seen and cf_cleared and not cf_clear_logged:
            cf_clear_logged = True
            log.info("[%s] Cloudflare clearance obtained (cf_clearance issued, %.1fs)", req_id, loop.time() - t0)

        # Final destination verification (second line of defense after settle / trailing redirect).
        if _is_intermediate_redirect_html(html_, final_url):
            raise DestinationBlockedError(
                f"page remained on intermediate redirect ({final_url})",
                error_code="destination_http_error",
                http_status=final_status or None,
                response_status=502,
                url=final_url,
                title=title,
                reason="intermediate redirect did not complete",
                cf_cleared=cf_cleared,
                hint="Destination redirect did not finish before extraction.",
            )
        if _is_challenge_page_body(title, html_) or final_url.startswith("about:") or not title or len(html_) <= 150:
            block_info = _detect_destination_block(
                title, html_, http_status=final_status, final_url=final_url, still_challenge=_is_challenge_page_body(title, html_)
            ) or {
                "error_code": "destination_blocked",
                "response_status": 502,
                "reason": f"destination returned empty or incomplete page (title={title!r}, len={len(html_)})",
                "hard_block": True,
                "kind": "http_error",
            }
            await _raise_blocked(block_info, final_url, title, final_status)

        final_block = _detect_destination_block(
            title, html_, http_status=final_status, final_url=final_url, still_challenge=False
        )
        if final_block is not None:
            await _raise_blocked(final_block, final_url, title, final_status)

        log.info(
            "[%s] challenge cleared and destination verified HTTP %s (%.1fs, url=%s, title=%r, cf_cleared=%s, cookies=%d)",
            req_id, final_status or 200, loop.time() - t0, final_url[:120], title, cf_cleared, len(cookies),
        )
        return {
            "cleared": True,
            "blocked": False,
            "upstream_status": final_status or 200,
            "cf_cleared": cf_cleared,
            "url": final_url,
            "title": title,
            "user_agent": user_agent,
            "cookies": cookies,
            "html": html_,
        }

    # ALWAYS ephemeral for challenges: isolates cookies/profile state from the
    # warm pool and isolates each solve on its own Xvfb display. Serialise
    # headed challenge browsers and park any idle warm browser on small
    # containers so two Camoufox instances never starve CPU/RAM concurrently.
    eff_timeout = max(6.0, float(timeout) - 0.5)
    parked_pool: Optional[BrowserSingleton] = None
    cam = None
    browser = None
    page = None
    challenge_pids: set[int] = set()
    async with _get_challenge_sem():
        if _pool is not None and not _pool.recovery_required and not getattr(_pool, "_closing", False):
            try:
                if await _pool.park_for_challenge():
                    parked_pool = _pool
            except Exception as exc:
                log.debug("[%s] park_for_challenge skipped: %s", req_id, exc)
        try:
            async with EphemeralDisplay(headless=not use_headed, width=DEFAULT_WIDTH, height=DEFAULT_HEIGHT) as disp_ctx:
                if disp_ctx.display:
                    _step(req_id, f"ephemeral X11 display {disp_ctx.display} ({disp_ctx.width}x{disp_ctx.height}, isolated={disp_ctx.owns_xvfb})")
                cam_kwargs = _challenge_camoufox_kwargs(
                    use_headed=use_headed and bool(disp_ctx.display),
                    disp=disp_ctx.display,
                    width=disp_ctx.width,
                    height=disp_ctx.height,
                    proxy=eff_proxy,
                )
                cam = AsyncCamoufox(**cam_kwargs)
                browser = await bounded(cam.__aenter__(), min(25, max(12, eff_timeout * 0.45)), "browser_launch")
                challenge_pids = track_camoufox_pids(cam)
                page = await bounded(browser.new_page(no_viewport=True), 12, "new_page")
                if disp_ctx.display:
                    rect = await asyncio.to_thread(position_browser_window, disp_ctx.display, disp_ctx.width, disp_ctx.height)
                    if rect is None:
                        await asyncio.sleep(0.25)
                        await asyncio.to_thread(position_browser_window, disp_ctx.display, disp_ctx.width, disp_ctx.height)
                nav_cap = min(16.0, max(8.0, eff_timeout * 0.40))
                try:
                    await bounded(
                        page.goto(siteurl, wait_until="commit", timeout=int(nav_cap * 1000)),
                        nav_cap + 3.0,
                        "initial_navigation",
                    )
                except Exception as e:
                    # If navigation already committed headers and is rendering a CF page, continue.
                    try:
                        committed_url = page.url or ""
                    except Exception:
                        committed_url = ""
                    if not committed_url.startswith(("http://", "https://")):
                        _step(req_id, f"initial goto failed: {e}")
                        raise
                    _step(req_id, f"initial goto returned early ({e}); continuing on {committed_url[:120]}")
                if disp_ctx.display:
                    await asyncio.to_thread(position_browser_window, disp_ctx.display, disp_ctx.width, disp_ctx.height)
                return await run(page, browser, disp_ctx)
        finally:
            if page is not None:
                try:
                    await bounded(page.close(), 2, "page_close")
                except Exception:
                    pass
            if cam is not None or browser is not None:
                graceful, killed = await close_camoufox_cleanly(
                    cam,
                    browser,
                    challenge_pids,
                    stage="challenge_browser",
                    browser_timeout=3.5,
                    driver_timeout=2.0,
                )
                if not graceful and killed:
                    log.debug("[%s] challenge browser cleanup force-killed pids=%s", req_id, killed)
            if parked_pool is not None:
                parked_pool.schedule_rewarm()


# ---------- reCAPTCHA v3 (Boterdrop pattern) ----------

_RECAPTCHA_READY_JS = """
() => typeof grecaptcha !== 'undefined' && typeof grecaptcha.execute === 'function'
"""

_RECAPTCHA_INJECT_JS = """
(key) => new Promise((res, rej) => {
    const s = document.createElement('script');
    s.src = 'https://www.google.com/recaptcha/api.js?render=' + key;
    s.onload = () => {
        const i = setInterval(() => {
            if (typeof grecaptcha !== 'undefined' && typeof grecaptcha.execute === 'function') {
                clearInterval(i); res(true);
            }
        }, 100);
        setTimeout(() => { clearInterval(i); rej(new Error('recaptcha inject timeout')); }, 10000);
    };
    s.onerror = () => rej(new Error('recaptcha script load failed'));
    document.head.appendChild(s);
})
"""

_RECAPTCHA_EXEC_JS = """
([key, act]) => new Promise((res, rej) => {
    grecaptcha.ready(() => {
        grecaptcha.execute(key, { action: act }).then(res)
            .catch(e => rej(new Error(e.message || 'recaptcha execute failed')));
    });
})
"""


async def solve_recaptcha_v3_async(sitekey: str, siteurl: str, req_id: str = "-",
                                    timeout: int = 45, action: str = "verify") -> str:
    """Load the target page, ensure grecaptcha is present (inject api.js if
    not), then run grecaptcha.execute to mint a v3 token. Score-based, so a
    clean Camoufox fingerprint + WARP egress is what makes it pass."""
    _step(req_id, f"recaptcha v3 -> {siteurl} (action={action})")

    async def run(page, _pool):
        if not await page.evaluate(_RECAPTCHA_READY_JS):
            _step(req_id, "grecaptcha absent, injecting api.js")
            await page.evaluate(_RECAPTCHA_INJECT_JS, sitekey)
        # grecaptcha.ready never firing would otherwise hang this evaluate
        # forever and pin a worker slot.
        token = await asyncio.wait_for(
            page.evaluate(_RECAPTCHA_EXEC_JS, [sitekey, action]), timeout)
        if not token:
            raise RuntimeError("recaptcha returned empty token")
        _step(req_id, "recaptcha token obtained")
        return token

    return await _run_in_tab(sitekey, siteurl, req_id, run)


# ---------- AWS WAF token (Boterdrop pattern) ----------

async def solve_aws_token_async(siteurl: str, req_id: str = "-",
                                 timeout: int = 45) -> dict:
    """Navigate to the target and poll for the `aws-waf-token` cookie that
    the AWS WAF challenge JS sets once it clears. Returns the cookie + UA."""
    _step(req_id, f"aws-waf -> {siteurl}")

    async def run(page, pool):
        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout
        token = None
        while loop.time() < deadline:
            # Scoped to the page URL: the profile is shared, so an unscoped
            # cookies() call would return a stale token from another site.
            cookies = await pool.browser.cookies(page.url or siteurl)
            token = next((c for c in cookies
                          if c.get("name") == "aws-waf-token"), None)
            if token:
                break
            await asyncio.sleep(1)
        if not token:
            raise TimeoutError(f"aws-waf-token not set within {timeout}s")
        user_agent = await page.evaluate("navigator.userAgent")
        _step(req_id, "aws-waf-token obtained")
        return {
            "token": token.get("value"),
            "cookie": f"aws-waf-token={token.get('value')}",
            "user_agent": user_agent,
            "url": page.url,
        }

    return await _run_in_tab(siteurl, siteurl, req_id, run)


def solve(sitekey: str, siteurl: str, timeout: int = 45) -> str:
    """Legacy sync wrapper."""
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return asyncio.run(solve_async(sitekey, siteurl, timeout=timeout))


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", stream=sys.stdout)
    if len(sys.argv) < 3:
        print("Usage: python solver.py <sitekey> <siteurl>")
        sys.exit(1)
    t0 = time.time()
    tok = solve(sys.argv[1], sys.argv[2])
    print(f"{tok}\nelapsed: {time.time()-t0:.2f}s")
