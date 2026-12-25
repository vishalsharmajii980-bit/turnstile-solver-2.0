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

from .lifecycle import bounded, close_page, BrowserOperationTimeout, BrowserUnavailable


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
            if self._is_alive():
                return
            if self.recovery_required:
                raise BrowserUnavailable("browser_quarantined", restart_required=True)
            if self.browser is not None or self._camoufox is not None:
                log.warning("browser handle stale; closing before relaunch")
                await self._close_locked()
            profile = _get_profile_dir()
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
                    humanize=True,
                    persistent_context=True,
                    user_data_dir=profile,
                    os=["windows", "macos", "linux"],
                    locale="en-US",
                    exclude_addons=[DefaultAddons.UBO],
                )
                if proxy:
                    # geoip=True aligns the spoofed timezone/locale with the
                    # proxy's exit IP, so WARP's geo doesn't contradict the UA.
                    kwargs["proxy"] = {"server": proxy}
                    kwargs["geoip"] = True
                try:
                    self._camoufox = AsyncCamoufox(**kwargs)
                    self.browser = await bounded(self._camoufox.__aenter__(), 35, "browser_launch")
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
                if self.generation == gen:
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
        try:
            if self._camoufox is not None:
                await bounded(self._camoufox.__aexit__(None, None, None), 3, "browser_shutdown")
            elif self.browser is not None:
                await bounded(self.browser.close(), 3, "context_shutdown")
        except BaseException as exc:
            self.recovery_required = True
            log.error("browser quarantine: shutdown incomplete; process restart required")
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise BrowserUnavailable("browser_shutdown", restart_required=True) from exc
        self._camoufox = None
        self.browser = None
        self.recovery_required = False

    async def shutdown(self, generation: Optional[int] = None):
        # Launch and teardown use the SAME lock. Recheck generation inside it.
        async with self._start_lock:
            if generation is not None and generation != self.generation:
                return
            if self.browser is None and self._camoufox is None:
                return
            await self._close_locked()


_pool: Optional[BrowserSingleton] = None
_pool_lock: Optional[asyncio.Lock] = None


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
    if (document.title.toLowerCase().includes('just a moment')) return true;
    if (document.querySelector('div.challenge-form, #challenge-form, .ray-id')) return true;
    if (document.querySelector('iframe[src*="challenges.cloudflare.com/cdn-cgi"]')) return true;
    return false;
})()
"""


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


async def _solve_via_proxy(siteurl: str, req_id: str, timeout: int) -> Optional[dict]:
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
    proxy = _solver_proxy()
    if proxy:
        payload_base["proxy"] = {"url": proxy}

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

    user_agent = sol.get("userAgent") or sol.get("user_agent") or ""
    _step(req_id, f"{kind} cleared ({loop.time() - t0:.1f}s, cookies={len(cookies)})")
    return {
        "url": final_url,
        "title": title,
        "user_agent": user_agent,
        "cookies": cookies,
        "html": html_,
    }


async def solve_challenge_async(siteurl: str, req_id: str = "-",
                                 timeout: int = 45,
                                 proxy: Optional[str] = None) -> dict:
    """Open page, wait for CF challenge to clear, return cookies + final html.

    proxy (optional, new): per-request egress — a short-lived camoufox dials
    through this URL instead of the shared warm browser, so callers can clear
    challenges from a residential exit when this box's IP is hard-blocked.
    """
    proxy_url, proxy_kind = _challenge_proxy()
    if proxy_url:
        try:
            result = await _solve_via_proxy(siteurl, req_id, timeout)
            if result is not None:
                return result
        except Exception as e:
            log.warning("[%s] %s failed, falling back to camoufox: %s",
                        req_id, proxy_kind or "proxy", e)

    _step(req_id, f"opening tab -> {siteurl}")

    async def run(page, pool):
        loop = asyncio.get_event_loop()
        t0 = loop.time()
        deadline = t0 + timeout
        cleared = False
        attempts = 0
        clicks = 0
        last_click = 0.0
        reloads = 0
        last_reload = t0
        # FIX(challenge-never-clears): the old loop clicked at most3 times
        # (0s/6s/12s — the first usually lands BEFORE the widget mounts, and
        # the last N seconds had no click at all), never retried the
        # navigation, and could accept a blank about:blank page as "cleared".
        # New strategy: settle -> checkbox click (frame-precise, then coords)
        # every ~4s up to8 tries -> one reload mid-way -> blank-page guard.
        async def _eval(js, cap=7):
            # Preserve the real exception. A navigation/context failure is not
            # evidence of a hung browser, and must not be replaced with None.
            return await bounded(page.evaluate(js), cap, "page_probe")

        probe_fails = 0
        while loop.time() < deadline:
            try:
                is_challenge = await _eval(_IS_CHALLENGE_JS)
                probe_fails = 0
            except BrowserOperationTimeout as exc:
                # FIX(page_probe-crash): CF challenge redirect loops wedge the
                # main frame into a state where evaluate() never returns
                # (observed: page permanently "navigating", every probe times
                # out at the page_probe cap). The old code raised on the FIRST
                # stall and failed the whole request — that is navigation
                # churn, not a dead browser. Log the real exception (never
                # mask it), attempt a bounded fresh navigation to break the
                # loop, and keep polling until the request deadline.
                probe_fails += 1
                log.warning("[%s] page probe stalled (%d in a row): %s",
                            req_id, probe_fails, exc)
                if probe_fails in (4,):
                    try:
                        _step(req_id, "probe recovery: bounded fresh goto")
                        await asyncio.wait_for(
                            page.goto(siteurl, wait_until="domcontentloaded",
                                      timeout=12_000),
                            timeout=15)
                    except Exception as re_exc:
                        log.warning("[%s] probe recovery goto failed: %s",
                                    req_id, re_exc)
                if probe_fails == 2:
                    # The current tab's main document can wedge permanently
                    # (navigation never commits; goto inherits the wedge). A
                    # FRESH TAB in the same browser/context escapes it: same
                    # egress + cookies, clean frame. The wedged tab is left
                    # open — it dies with the ephemeral browser in finally.
                    try:
                        _step(req_id, "probe recovery: fresh tab")
                        fresh = await asyncio.wait_for(
                            page.context.new_page(), timeout=10)
                        page = fresh
                        await asyncio.wait_for(
                            page.goto(siteurl, wait_until="domcontentloaded",
                                      timeout=15_000),
                            timeout=18)
                        _step(req_id, "probe recovery: fresh tab loaded")
                    except Exception as re_exc:
                        log.warning("[%s] fresh-tab recovery failed: %s",
                                    req_id, re_exc)
                await asyncio.sleep(0.5)
                continue
            except Exception as exc:
                msg = str(exc).lower()
                if any(h in msg for h in (
                        "execution context was destroyed",
                        "execution context is not available",
                        "frame was detached",
                        "navigation was interrupted")):
                    # Context churn while CF reloads the challenge — transient.
                    probe_fails += 1
                    log.warning("[%s] probe navigation churn: %s", req_id, exc)
                    await asyncio.sleep(0.5)
                    continue
                raise
            if not isinstance(is_challenge, bool):
                raise RuntimeError("page probe returned a non-boolean result")
            if not is_challenge:
                # Blank-page guard: about:blank / empty title means the
                # navigation never landed, NOT that CF cleared.
                # FIX(false-clear): a dead proxy shows Firefox's own error
                # page ("Problem loading page", title + html > 150) which
                # must NOT count as a cleared challenge either.
                try:
                    _url = page.url
                    _title = await asyncio.wait_for(page.title(), timeout=5)
                    _html = await asyncio.wait_for(page.content(), timeout=7)
                except Exception:
                    _url, _title, _html = "", "", ""
                _body = f"{_title}\n{_html or ''[:4000]}"
                _err_page = _ERR_PAGE_RE.search(_body)
                if (_url and not _url.startswith("about:")
                        and (_title or "").strip()
                        and len(_html or "") > 150
                        and not _err_page):
                    cleared = True
                    break
                if _err_page:
                    _step(req_id, f"error page (not cleared): {_title!r} — proxy/nav issue")
                    # give navigation one fresh chance on next loop turn
                    attempts += 1
                    await asyncio.sleep(0.5)
                    continue
            attempts += 1
            if attempts == 1:
                _step(req_id, "CF challenge detected, waiting for clear...")

            now = loop.time()
            # let the widget mount before the first click (was: click at t=0)
            if clicks < 8 and (clicks == 0 or now - last_click > 4.0):
                if clicks == 0 and now - t0 < 1.2:
                    pass  # still settling
                else:
                    clicked = False
                    # 1) precise click: checkbox inside the CF iframe
                    try:
                        for fr in page.frames:
                            if "challenges.cloudflare.com" in (fr.url or ""):
                                cb = fr.locator("input[type=checkbox]").first
                                await asyncio.wait_for(
                                    cb.click(timeout=1200), timeout=4)
                                clicked = True
                                break
                    except Exception:
                        clicked = False
                    # 2) fallback: coordinates on the widget rect
                    if not clicked:
                        try:
                            rect = await _eval(_CF_WIDGET_RECT_JS)
                        except BrowserOperationTimeout:
                            rect = None  # widget probe hit mid-navigation churn
                        if rect:
                            cx = rect["x"] + 28 + random.uniform(-3, 3)
                            cy = rect["y"] + rect["h"] / 2 + random.uniform(-3, 3)
                            try:
                                await asyncio.wait_for(page.mouse.move(cx - 60, cy - 20), timeout=3)
                                await asyncio.sleep(0.05)
                                await asyncio.wait_for(page.mouse.move(cx, cy), timeout=3)
                                await asyncio.sleep(0.03)
                                await asyncio.wait_for(page.mouse.click(cx, cy), timeout=4)
                                clicked = True
                            except Exception as e:
                                _step(req_id, f"click error: {e}")
                    if clicked:
                        clicks += 1
                        last_click = now
                        _step(req_id, f"interactive click #{clicks} "
                                      f"({clicks}/8, {deadline - now:.0f}s left)")
                    else:
                        last_click = now  # nothing to click yet — back off
            # Stall-based reloads. FIX(never-reloads): the old rule required
            # clicks >= 3, but the managed challenge this service meets is
            # NON-interactive (no CF iframe, no checkbox — clicks stay 0), so
            # the reload never fired and the loop idled until the deadline.
            # First reload only after the observed clear window (~46s) had its
            # chance, then every ~35s, max 3 inside the budget.
            if (reloads < 3
                    and now - t0 > max(50.0, timeout * 0.55)
                    and now - last_reload > 35.0):
                reloads += 1
                last_reload = now
                _step(req_id, f"reload #{reloads} — challenge still up "
                              f"({deadline - now:.0f}s left)")
                try:
                    await asyncio.wait_for(
                        page.reload(wait_until="domcontentloaded", timeout=15_000),
                        timeout=20)
                except Exception as e:
                    _step(req_id, f"reload error: {e}")
            await asyncio.sleep(0.3)

        if not cleared:
            raise TimeoutError(f"challenge did not clear within {timeout}s")

        final_url = page.url
        title = await asyncio.wait_for(page.title(), timeout=7)
        user_agent = await _eval("navigator.userAgent") or ""
        html_ = await asyncio.wait_for(page.content(), timeout=10)
        target_host = urlparse(final_url or siteurl).hostname or ""
        try:
            raw_cookies = await pool.browser.cookies(final_url or siteurl)
            cookies = [
                {"name": c["name"], "value": c["value"], "domain": c["domain"],
                 "path": c["path"], "expires": c.get("expires", -1)}
                for c in raw_cookies
                if _match_host(target_host, c.get("domain", ""))
            ]
        except Exception as e:
            _step(req_id, f"cookie fetch failed: {e}")
            cookies = []

        _step(req_id, f"challenge cleared ({loop.time() - t0:.1f}s, attempts={attempts})")
        return {
            "url": final_url,
            "title": title,
            "user_agent": user_agent,
            "cookies": cookies,
            "html": html_,
        }

    if proxy:
        # FIX(reputation): short-lived camoufox through the caller's proxy.
        # The shared warm browser can only ever dial from THIS box's IP —
        # when Cloudflare hard-challenges that IP no amount of clicking
        # clears the page (observed: "challenge did not clear within Ns"
        # forever). A fresh browser with an ephemeral profile (never the
        # shared /tmp/ts_profile — that lock belongs to the warm instance)
        # solves from the supplied exit instead. Falls back to the shared
        # browser if the temp launch fails, so a bad proxy degrades instead
        # of erroring.
        _step(req_id, f"per-request proxy egress -> {proxy}")
        cam = None
        page = None
        try:
            cam = AsyncCamoufox(
                headless=_headless_mode(),
                humanize=True,
                os=["windows", "macos", "linux"],
                locale="en-US",
                exclude_addons=[DefaultAddons.UBO],
                proxy={"server": proxy},
                geoip=True,
            )
            browser = await bounded(cam.__aenter__(), 30, "browser_launch")
            page = await bounded(browser.new_page(), 15, "new_page")
            try:
                await page.goto(siteurl, wait_until="domcontentloaded",
                                timeout=30_000)
            except Exception as e:
                log.warning("[%s] proxy initial goto failed: %s", req_id, e)

            class _Shim:
                """duck-type of BrowserSingleton for run()'s cookie fetch"""
                pass
            shim = _Shim()
            # FIX(cookie-fetch): run() calls pool.browser.cookies(), but a
            # non-persistent playwright Browser has no .cookies() — only a
            # BrowserContext does. page.context is the context this page was
            # created in, so it works for ephemeral and persistent launches.
            shim.browser = page.context
            return await run(page, shim)
        except Exception as e:
            _step(req_id, f"proxy egress failed ({e}) — falling back to "
                          f"this box's IP")
        finally:
            if page is not None:
                try:
                    await bounded(page.close(), 2, "page_close")
                except Exception:
                    pass
            if cam is not None:
                try:
                    await bounded(
                        cam.__aexit__(None, None, None), 3, "browser_shutdown")
                except Exception:
                    pass

    # ALWAYS ephemeral for challenges: the shared warm browser wedges after
    # loading a challenge page (subsequent browser.new_page() hangs until a
    # service restart — observed as solve timeouts at exactly15s). A
    # short-lived camoufox isolates each challenge from the warm pool.
    cam = None
    page = None
    try:
        kwargs = dict(
            headless=_headless_mode(),
            humanize=True,
            os=["windows", "macos", "linux"],
            locale="en-US",
            exclude_addons=[DefaultAddons.UBO],
        )
        if proxy:
            kwargs["proxy"] = {"server": proxy}
            kwargs["geoip"] = True
        cam = AsyncCamoufox(**kwargs)
        browser = await bounded(cam.__aenter__(), 30, "browser_launch")
        page = await bounded(browser.new_page(), 15, "new_page")
        try:
            await page.goto(siteurl, wait_until="domcontentloaded", timeout=30_000)
        except Exception as e:
            # Visible at INFO: a stalled first navigation used to vanish into
            # DEBUG-only _step, hiding the real cause behind "solve timeout".
            log.warning("[%s] initial goto failed: %s", req_id, e)

        class _Shim:
            pass
        shim = _Shim()
        # FIX(cookie-fetch): see proxy branch — Browser has no .cookies();
        # the page's BrowserContext does.
        shim.browser = page.context
        return await run(page, shim)
    finally:
        if page is not None:
            try:
                await bounded(page.close(), 2, "page_close")
            except Exception:
                pass
        if cam is not None:
            try:
                await bounded(
                    cam.__aexit__(None, None, None), 3, "browser_shutdown")
            except Exception:
                pass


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
