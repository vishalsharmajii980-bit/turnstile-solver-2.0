"""Headed local-HTML browser recovery + HTTP health/auth smoke test.
No CAPTCHA/shortener requests or solve endpoints are used. Requires Xvfb,
project dependencies, and the matching installed browser/cache environment.
"""
import asyncio
import logging
import os
from pathlib import Path
import secrets
import sys
import tempfile
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import lifecycle, solver, service
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer


async def run():
    logging.basicConfig(level=logging.INFO)
    with tempfile.TemporaryDirectory(prefix='browser-recovery-') as temp:
        os.environ['TS_PROFILE_DIR'] = str(Path(temp)/'profile')
        os.environ['SOLVER_PROXY'] = ''
        os.environ['CHALLENGE_PROXY_URL'] = ''
        os.environ['HEADLESS'] = 'false'
        key = secrets.token_urlsafe(24)
        application = web.Application(middlewares=[service.auth_middleware])
        application.router.add_get('/health', service.handle_health)
        application.router.add_get('/stats', service.handle_stats)
        application.on_startup.append(service.on_startup)
        application.on_cleanup.append(service.on_cleanup)
        # Disable the unrelated outbound WARP-state probe; this test is local-only.
        with patch.object(service, '_refresh_warp_state', AsyncMock()), \
             patch.object(service, 'API_KEY', key), \
             patch.object(service, 'MAX_WORKERS', 1), \
             patch.object(service.db, '_DB_PATH', str(Path(temp)/'test.db')):
            async with TestClient(TestServer(application)) as client:
                response = await client.get('/health')
                assert response.status == 200
                assert (await response.json())['browser_ready'] is True
                assert (await client.get('/stats')).status == 401
                assert (await client.get('/stats', headers={'X-API-Key':key})).status == 200
                print('PASS: real headed startup; HTTP health=200; API key gate=401/200.', flush=True)

                async def local_page(page, pool):
                    await page.route('**/*', lambda route: route.abort())
                    await page.set_content('<title>Local lifecycle smoke</title><h1>Local only</h1>')
                    assert await page.title() == 'Local lifecycle smoke'
                    return pool.generation

                first = await solver._run_in_tab('local-html', '', 'local-smoke', local_page)
                calls = 0
                async def fault(page, pool):
                    nonlocal calls
                    calls += 1
                    await page.set_content('<title>Injected local failure</title>')
                    async def stuck_close():
                        await asyncio.Event().wait()
                    page.close = stuck_close
                    raise RuntimeError('unit probe evaluate hung')
                try:
                    await solver._run_in_tab('local-fault', '', 'local-fault', fault)
                    raise AssertionError('expected BrowserUnavailable')
                except lifecycle.BrowserUnavailable as exc:
                    assert exc.stage == 'page_probe'
                assert calls == 1
                assert solver._pool.browser is None
                assert solver._pool.recovery_required is False
                assert (await client.get('/health')).status == 503
                print('PASS: injected callback + page-close hang retired the real browser; no callback replay.', flush=True)

                second = await solver._run_in_tab('local-html-2', '', 'local-recovery', local_page)
                assert second > first
                assert (await client.get('/health')).status == 200
                print(f'PASS: fresh browser generation {first}->{second}; local DOM works; HTTP health recovered=200.', flush=True)
                print('No external navigation or solve requests were performed.', flush=True)


if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(run(), 150))
