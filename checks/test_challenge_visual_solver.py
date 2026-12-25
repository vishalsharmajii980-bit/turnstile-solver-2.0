"""Offline regression tests for visual Turnstile challenge solving, cookie
filtering, intermediate redirects, and warm-browser parking lifecycle.
No live network or browser launch required.
"""
import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from app import service, solver, visual_turnstile as vt


def _make_turnstile_rgb_buffer(
    width: int = 400,
    height: int = 120,
    *,
    box_x: int = 100,
    box_y: int = 40,
    box_size: int = 24,
    orange_x: int = 250,
    orange_y: int = 52,
    green_dot: bool = False,
    dark_theme: bool = False,
):
    """Synthesize a raw RGB24 buffer containing a Cloudflare-like orange logo
    and optionally a hollow checkbox square [ ] or green spinner."""
    bpp = 3
    stride = width * bpp
    bg = (20, 22, 26) if dark_theme else (255, 255, 255)
    buf = bytearray(width * height * bpp)
    for y in range(height):
        row = y * stride
        for x in range(width):
            idx = row + x * bpp
            buf[idx] = bg[0]
            buf[idx + 1] = bg[1]
            buf[idx + 2] = bg[2]

    def put(x: int, y: int, rgb: tuple[int, int, int]):
        if 0 <= x < width and 0 <= y < height:
            idx = y * stride + x * bpp
            buf[idx], buf[idx + 1], buf[idx + 2] = rgb

    # Orange Cloudflare cloud logo block.
    for dy in range(-8, 9):
        for dx in range(-16, 17):
            if abs(dx) + abs(dy) <= 22:
                put(orange_x + dx, orange_y + dy, (245, 138, 42))

    if green_dot:
        for dy in range(-8, 9):
            for dx in range(-8, 9):
                if 40 <= dx * dx + dy * dy <= 64:
                    put(box_x + box_size // 2 + dx, box_y + box_size // 2 + dy, (35, 165, 80))
    else:
        border = (230, 230, 230) if dark_theme else (95, 95, 95)
        for dy in range(box_size):
            for dx in range(box_size):
                if dx < 2 or dx >= box_size - 2 or dy < 2 or dy >= box_size - 2:
                    put(box_x + dx, box_y + dy, border)
    return bytes(buf), width, height, bpp, stride


class VisualSolverOfflineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        await asyncio.sleep(0)

    def test_host_camoufox_os_respects_env_and_platform(self):
        with patch.dict(os.environ, {"CAMOUFOX_OS": "windows"}):
            self.assertEqual(vt.host_camoufox_os(), "windows")
        with patch.dict(os.environ, {"CAMOUFOX_OS": "invalid"}, clear=False):
            os.environ.pop("CAMOUFOX_OS", None)
            with patch.object(vt.sys, "platform", "linux"):
                self.assertEqual(vt.host_camoufox_os(), "linux")
            with patch.object(vt.sys, "platform", "darwin"):
                self.assertEqual(vt.host_camoufox_os(), "macos")

    def test_rgb_turnstile_detector_ready_verifying_and_dark(self):
        # Light-mode ready checkbox at (100..123, 40..63) -> center (111, 51).
        buf, w, h, bpp, stride = _make_turnstile_rgb_buffer(box_x=100, box_y=40, box_size=24)
        state, pos, detail = vt.find_turnstile_in_rgb_buffer(buf, w, h, bpp, stride, 0, 1, 2)
        self.assertEqual(state, "ready", detail)
        self.assertIsNotNone(pos)
        self.assertAlmostEqual(pos[0], 111, delta=2)
        self.assertAlmostEqual(pos[1], 51, delta=2)

        # Green spinner -> verifying, no click coords.
        vbuf, vw, vh, vbpp, vstride = _make_turnstile_rgb_buffer(green_dot=True)
        vstate, vpos, vdetail = vt.find_turnstile_in_rgb_buffer(vbuf, vw, vh, vbpp, vstride, 0, 1, 2)
        self.assertEqual(vstate, "verifying", vdetail)
        self.assertIsNone(vpos)

        # Dark-mode hollow square fallback.
        dbuf, dw, dh, dbpp, dstride = _make_turnstile_rgb_buffer(box_x=120, box_y=45, box_size=24, dark_theme=True)
        dstate, dpos, ddetail = vt.find_turnstile_in_rgb_buffer(
            dbuf, dw, dh, dbpp, dstride, 0, 1, 2, dark_mode_fallback=True
        )
        self.assertEqual(dstate, "ready", ddetail)
        self.assertIsNotNone(dpos)
        self.assertAlmostEqual(dpos[0], 131, delta=2)
        self.assertAlmostEqual(dpos[1], 56, delta=2)

    def test_intermediate_redirect_and_challenge_body_detection(self):
        self.assertTrue(solver._is_intermediate_redirect_url(
            "https://www.google.com/url?sa=t&url=https://odiadance.com/navratri-garba-night-guide/"
        ))
        self.assertFalse(solver._is_intermediate_redirect_url(
            "https://odiadance.com/navratri-garba-night-guide/"
        ))
        self.assertTrue(solver._is_intermediate_redirect_html(
            '<script>google.navigateTo("https://odiadance.com/navratri-garba-night-guide/");</script>',
            "https://www.google.com/url?url=https://odiadance.com/navratri-garba-night-guide/",
        ))
        self.assertFalse(solver._is_intermediate_redirect_html(
            "<html><title>Navratri Garba Night Guide</title><body>Full article content here</body></html>",
            "https://odiadance.com/navratri-garba-night-guide/",
        ))
        self.assertTrue(solver._is_challenge_page_body("Just a moment...", "<html></html>"))
        self.assertTrue(solver._is_challenge_page_body(
            "odiadance.com", "<div>Performing security verification /cdn-cgi/challenge-platform/</div>"
        ))
        self.assertFalse(solver._is_challenge_page_body(
            "Navratri Garba Night Guide: Outfits, Steps & Etiquette",
            "<html><body><h1>Navratri Garba Night Guide</h1></body></html>",
        ))

    async def test_extract_cookies_filters_hosts_prioritizes_cf_clearance_and_handles_browser(self):
        sample = [
            {"name": "NID", "value": "g1", "domain": ".google.com", "path": "/", "expires": -1},
            {"name": "IDE", "value": "d1", "domain": ".doubleclick.net", "path": "/", "expires": -1},
            {"name": "AppSession", "value": "a1", "domain": "alpha-links.in", "path": "/", "expires": -1},
            {"name": "arm_journey_v116", "value": "j1", "domain": "odiadance.com", "path": "/", "expires": -1},
            {"name": "cf_clearance", "value": "cf1", "domain": ".odiadance.com", "path": "/", "expires": 1999999999},
        ]
        ctx = type("FakeCtx", (), {"cookies": AsyncMock(return_value=sample)})()
        out = await solver._extract_cookies(
            ctx,
            "https://odiadance.com/navratri-garba-night-guide/",
            "https://alpha-links.in/iPUx",
            req_id="ut",
        )
        names = [c["name"] for c in out]
        self.assertEqual(names, ["cf_clearance", "AppSession", "arm_journey_v116"])
        self.assertNotIn("NID", names)
        self.assertNotIn("IDE", names)

        # Playwright Browser object (no .cookies attribute) must not crash.
        browser_only = type("FakeBrowser", (), {})()
        self.assertEqual(await solver._extract_cookies(browser_only, "https://odiadance.com/", "https://alpha-links.in/"), [])

    async def test_pool_park_health_and_rewarm_cancellation(self):
        closed = 0

        class FakeCtx:
            async def close(self):
                nonlocal closed
                closed += 1
            def on(self, *args):
                pass

        class FakeMgr:
            async def __aexit__(self, *args):
                nonlocal closed
                closed += 1

        pool = solver.BrowserSingleton(2)
        pool.browser = FakeCtx()
        pool._camoufox = FakeMgr()
        pool.generation = 1

        # Must NOT park while an active warm tab or keyed op is in flight.
        pool._active_tabs = 1
        self.assertFalse(await pool.park_for_challenge())
        self.assertEqual(closed, 0)
        pool._active_tabs = 0

        # Idle warm browser parks cleanly and keeps /health returning 200.
        self.assertTrue(await pool.park_for_challenge())
        self.assertEqual(closed, 1)
        self.assertFalse(pool._is_alive())
        self.assertTrue(pool._parked_for_challenge)
        self.assertFalse(pool.recovery_required)

        with patch.object(solver, "_pool", pool), \
             patch.object(service, "_challenge_proxy", return_value=(None, None)):
            resp = await service.handle_health(None)
            self.assertEqual(resp.status, 200)
            data = json.loads(resp.text)
            self.assertTrue(data["browser_ready"])

            pool.recovery_required = True
            resp_bad = await service.handle_health(None)
            self.assertEqual(resp_bad.status, 503)

        # Debounced rewarm task is cancelled cleanly by a subsequent park_for_challenge.
        pool.recovery_required = False
        pool.schedule_rewarm()
        self.assertIsNotNone(pool._rewarm_task)
        self.assertFalse(pool._rewarm_task.done())
        self.assertTrue(await pool.park_for_challenge())
        self.assertIsNone(pool._rewarm_task)

    def test_challenge_camoufox_kwargs_pinned_geometry(self):
        kw = solver._challenge_camoufox_kwargs(
            use_headed=True, disp=":100", width=1280, height=900, proxy=None
        )
        self.assertFalse(kw["headless"])
        self.assertFalse(kw["humanize"])
        self.assertEqual(kw["locale"], "en-US")
        self.assertEqual(kw["os"], vt.host_camoufox_os())
        self.assertEqual(kw["virtual_display"], ":100")
        self.assertTrue(kw["i_know_what_im_doing"])
        self.assertEqual(kw["config"]["window.outerWidth"], 1280)
        self.assertEqual(kw["config"]["window.outerHeight"], 900)
        self.assertEqual(kw["config"]["window.screenX"], 0)
        self.assertEqual(kw["config"]["window.screenY"], 0)

    async def test_http_solve_challenge_schema_auth_and_validation(self):
        fake_result = {
            "url": "https://odiadance.com/navratri-garba-night-guide/",
            "title": "Navratri Garba Night Guide: Outfits, Steps & Etiquette",
            "user_agent": "Mozilla/5.0 (X11; Linux x86_64; rv:159.0) Gecko/20100101 Firefox/159.0",
            "cookies": [{"name": "cf_clearance", "value": "ok", "domain": ".odiadance.com", "path": "/", "expires": -1}],
            "html": "<html><title>Navratri Garba Night Guide</title><body>ok</body></html>",
        }
        app = web.Application(middlewares=[service.auth_middleware])
        app.router.add_post("/solve-challenge", service.handle_solve)
        fake_dns = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with patch.object(service, "API_KEY", "secret-k"), \
             patch.object(service.socket, "getaddrinfo", return_value=fake_dns), \
             patch.object(service, "solve_challenge_async", AsyncMock(return_value=fake_result)):
            async with TestClient(TestServer(app)) as client:
                r_unauth = await client.post("/solve-challenge", json={"siteurl": "https://alpha-links.in/iPUx"})
                self.assertEqual(r_unauth.status, 401)

                r_bad = await client.post(
                    "/solve-challenge",
                    headers={"X-API-Key": "secret-k"},
                    json={"siteurl": ""},
                )
                self.assertEqual(r_bad.status, 400)

                r_priv = await client.post(
                    "/solve-challenge",
                    headers={"X-API-Key": "secret-k"},
                    json={"siteurl": "http://127.0.0.1:8080/"},
                )
                self.assertEqual(r_priv.status, 400)

                r_ok = await client.post(
                    "/solve-challenge",
                    headers={"X-API-Key": "secret-k"},
                    json={"siteurl": "https://alpha-links.in/iPUx", "timeout": 45},
                )
                self.assertEqual(r_ok.status, 200)
                self.assertTrue(r_ok.headers.get("X-Request-ID"))
                body = await r_ok.json()
                for key in ("url", "title", "user_agent", "cookies", "html", "elapsed"):
                    self.assertIn(key, body)
                self.assertEqual(body["url"], "https://odiadance.com/navratri-garba-night-guide/")
                self.assertEqual(body["cookies"][0]["name"], "cf_clearance")

    def test_detect_destination_block_rejects_arm_block_and_cf_blocks_but_allows_real_articles(self):
        # Exact production blocked page from odiadance.com / alpha-redirect-connector.
        arm_html = (
            '<!DOCTYPE html><html lang="en"><head><title>Access unavailable</title></head>'
            '<body><main class="arm-block-card"><p>Access to this website is currently unavailable.</p></main></body></html>'
        )
        info = solver._detect_destination_block("Access unavailable", arm_html, http_status=403,
                                                 final_url="https://odiadance.com/navratri-garba-night-guide/")
        self.assertIsNotNone(info)
        self.assertEqual(info["error_code"], "destination_blocked")
        self.assertEqual(info["response_status"], 403)
        self.assertTrue(info["hard_block"])
        self.assertIn("arm-block-card", info["reason"])

        # Soft-blocked 200 OK with Access unavailable title or arm-block-card must ALSO be rejected.
        soft_info = solver._detect_destination_block("Access unavailable", "<html><title>Access unavailable</title><body>no</body></html>",
                                                     http_status=200)
        self.assertIsNotNone(soft_info)
        self.assertEqual(soft_info["error_code"], "destination_blocked")

        soft_card = solver._detect_destination_block("Blocked", arm_html, http_status=200)
        self.assertIsNotNone(soft_card)
        self.assertEqual(soft_card["error_code"], "destination_blocked")

        # Cloudflare WAF / 1020 / Attention Required must be rejected.
        cf_info = solver._detect_destination_block(
            "Attention Required! | Cloudflare",
            "<html><title>Attention Required! | Cloudflare</title><div id='cf-error-details'>error 1020</div></html>",
            http_status=403,
        )
        self.assertIsNotNone(cf_info)
        self.assertEqual(cf_info["error_code"], "cloudflare_blocked")
        self.assertEqual(cf_info["response_status"], 403)

        # HTTP 404 / 429 / 503 must never count as cleared 200.
        self.assertEqual(solver._detect_destination_block("Not Found", "<html>" + "x" * 300 + "</html>", http_status=404)["error_code"], "destination_http_error")
        self.assertEqual(solver._detect_destination_block("Too Many Requests", "<html>" + "x" * 300 + "</html>", http_status=429)["error_code"], "destination_rate_limited")
        self.assertEqual(solver._detect_destination_block("Service Unavailable", "<html>" + "x" * 300 + "</html>", http_status=503)["error_code"], "destination_error")

        # Active CF challenge ('Just a moment...') must be flagged as challenge_not_cleared.
        chl_info = solver._detect_destination_block("Just a moment...", "<html>checking</html>", http_status=403, still_challenge=True)
        self.assertIsNotNone(chl_info)
        self.assertEqual(chl_info["error_code"], "challenge_not_cleared")

        # Real 200 OK article (even one discussing "403 Forbidden" / "Access Denied"!) MUST pass.
        article_html = (
            "<html><head><title>How to Fix 403 Forbidden and Access Denied Errors in WordPress</title></head>"
            "<body><article>" + ("<p>When your visitors see 403 forbidden or access denied, check file permissions.</p>" * 300)
            + "</article></body></html>"
        )
        self.assertIsNone(solver._detect_destination_block(
            "How to Fix 403 Forbidden and Access Denied Errors in WordPress",
            article_html,
            http_status=200,
            final_url="https://example.com/fix-403-errors/",
        ))
        # Small valid 200 OK page (like example.com) MUST pass.
        self.assertIsNone(solver._detect_destination_block(
            "Example Domain",
            "<html><head><title>Example Domain</title></head><body><h1>Example Domain</h1><p>Illustrative examples.</p></body></html>",
            http_status=200,
            final_url="https://example.com/",
        ))

    async def test_blocked_destination_returns_403_and_counts_error_not_challenge(self):
        app = web.Application(middlewares=[service.auth_middleware])
        app.router.add_post("/solve-challenge", service.handle_solve)
        app.router.add_get("/stats", service.handle_stats)
        fake_dns = [(2, 1, 6, "", ("93.184.216.34", 443))]
        blocked_err = solver.DestinationBlockedError(
            "destination blocked access (HTTP 403): 'Access unavailable' — arm-block-card at https://odiadance.com/navratri-garba-night-guide/",
            error_code="destination_blocked",
            http_status=403,
            response_status=403,
            url="https://odiadance.com/navratri-garba-night-guide/",
            title="Access unavailable",
            reason="arm-block-card: Access to this website is currently unavailable.",
            cf_cleared=True,
            hint="Cloudflare cleared, but destination blocked this IP.",
        )
        saved_stats = dict(service._stats)
        saved_events = list(service._events)
        service._stats.update({"in_flight": 0, "solved": 0, "errors": 0, "challenges": 0})
        service._events.clear()
        try:
            with patch.object(service, "API_KEY", ""), \
                 patch.object(service.socket, "getaddrinfo", return_value=fake_dns), \
                 patch.object(service, "solve_challenge_async", AsyncMock(side_effect=blocked_err)):
                async with TestClient(TestServer(app)) as client:
                    r = await client.post("/solve-challenge", json={"siteurl": "https://alpha-links.in/iPUx", "timeout": 45})
                    self.assertEqual(r.status, 403)
                    body = await r.json()
                    self.assertEqual(body["error_code"], "destination_blocked")
                    self.assertTrue(body["blocked"])
                    self.assertFalse(body["cleared"])
                    self.assertTrue(body["cf_cleared"])
                    self.assertEqual(body["upstream_status"], 403)
                    self.assertEqual(body["title"], "Access unavailable")
                    self.assertIn("hint", body)
                    self.assertNotIn("html", body)
                    self.assertNotIn("cookies", body)

                    st = await (await client.get("/stats")).json()
                    self.assertEqual(st["challenges"], 0)
                    self.assertEqual(st["errors"], 1)
                    self.assertEqual(st["success_rate"], 0.0)
                    self.assertEqual(st["events"][0]["status"], 403)
                    self.assertIn("destination_blocked", st["events"][0]["summary"])

            # Defense in depth: even if a solver returned blocked=True dict, service must NOT return 200 or count challenge.
            with patch.object(service, "API_KEY", ""), \
                 patch.object(service.socket, "getaddrinfo", return_value=fake_dns), \
                 patch.object(service, "solve_challenge_async", AsyncMock(return_value={
                     "blocked": True, "cleared": False, "error_code": "destination_blocked",
                     "upstream_status": 403, "title": "Access unavailable",
                     "url": "https://odiadance.com/navratri-garba-night-guide/",
                 })):
                async with TestClient(TestServer(app)) as client:
                    r2 = await client.post("/solve-challenge", json={"siteurl": "https://odiadance.com/navratri-garba-night-guide/"})
                    self.assertEqual(r2.status, 403)
                    st2 = await (await client.get("/stats")).json()
                    self.assertEqual(st2["challenges"], 0)
                    self.assertEqual(st2["errors"], 2)
        finally:
            service._stats.clear()
            service._stats.update(saved_stats)
            service._events.clear()
            service._events.extend(saved_events)

    async def test_park_for_challenge_forces_cleanup_on_hung_exit_without_quarantine(self):
        class HungCtx:
            async def close(self):
                await asyncio.Event().wait()
            def on(self, *args):
                pass

        class HungMgr:
            async def __aexit__(self, *args):
                await asyncio.Event().wait()

        killed_calls = []

        async def fast_close(cam, browser, tracked_pids, **kw):
            killed_calls.append((cam, browser, set(tracked_pids)))
            return False, [99999]

        pool = solver.BrowserSingleton(2)
        pool.browser = HungCtx()
        pool._camoufox = HungMgr()
        pool._tracked_pids = {99999}
        pool._profile_dir = "/tmp/fake_park_profile"
        pool.generation = 1

        with patch.object(solver, "close_camoufox_cleanly", fast_close):
            parked = await pool.park_for_challenge()
        self.assertTrue(parked)
        self.assertEqual(len(killed_calls), 1)
        self.assertIsNone(pool.browser)
        self.assertIsNone(pool._camoufox)
        self.assertFalse(pool._is_alive())
        self.assertTrue(pool._parked_for_challenge)
        self.assertFalse(pool.recovery_required)

    async def test_playwright_transport_guard_prevents_invalid_state_error(self):
        solver.install_playwright_transport_guard()
        from playwright._impl._transport import PipeTransport
        loop = asyncio.get_running_loop()
        t = PipeTransport(loop)
        t._stopped_future = loop.create_future()
        t._stopped_future.cancel()
        # Calling run() when _stopped_future is already cancelled must not raise InvalidStateError.
        t._stopped = True
        fake_proc = type("P", (), {"stdout": object(), "stdin": object(), "communicate": AsyncMock(return_value=(b"", b""))})()
        t._proc = fake_proc
        await t.run()


if __name__ == "__main__":
    unittest.main(verbosity=2)
