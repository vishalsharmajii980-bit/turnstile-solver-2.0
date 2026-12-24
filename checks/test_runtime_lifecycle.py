"""Offline lifecycle/HTTP tests: no live solve, widget injection or external navigation."""
import asyncio
import contextlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import lifecycle as life, solver, service
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer


async def short_bound(awaitable, seconds, stage):
    return await life.bounded(awaitable, min(seconds, 0.03), stage)


class FakePage:
    def __init__(self, stuck_close=False):
        self.closed = 0
        self.stuck_close = stuck_close
    async def close(self):
        self.closed += 1
        if self.stuck_close:
            await asyncio.Event().wait()
    async def goto(self, *args, **kwargs):
        return None


class FakeContext:
    def __init__(self, page=None, stuck_new=False):
        self.page = page or FakePage()
        self.stuck_new = stuck_new
        self.closed = 0
    async def new_page(self):
        if self.stuck_new:
            await asyncio.Event().wait()
        return self.page
    async def close(self):
        self.closed += 1
    def on(self, *args):
        pass


class FakeManager:
    def __init__(self, context, stuck_exit=False):
        self.context = context
        self.stuck_exit = stuck_exit
        self.exits = 0
    async def __aenter__(self):
        return self.context
    async def __aexit__(self, *args):
        self.exits += 1
        if self.stuck_exit:
            await asyncio.Event().wait()
        await self.context.close()


def ready_pool(page=None, stuck_new=False, stuck_exit=False):
    pool = solver.BrowserSingleton(1)
    pool.browser = FakeContext(page, stuck_new)
    pool._camoufox = FakeManager(pool.browser, stuck_exit)
    pool.generation = 1
    return pool


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        # Every simulated noncooperative operation is released by its own test.
        await asyncio.sleep(0)
        tasks = [t for t in life._pending if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.sleep(0)

    async def test_bounded_returns(self):
        self.assertEqual(await life.bounded(asyncio.sleep(0, result=42), 1, 'unit'), 42)

    async def test_original_exception_preserved(self):
        error = ValueError('original')
        async def fail():
            raise error
        with self.assertRaises(ValueError) as caught:
            await life.bounded(fail(), 1, 'unit')
        self.assertIs(caught.exception, error)

    async def test_deadline_does_not_wait_for_cancel_ack(self):
        release = asyncio.Event()
        started = asyncio.Event()
        async def resistant():
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
        t0 = time.monotonic()
        with self.assertRaises(life.BrowserOperationTimeout):
            await life.bounded(resistant(), 0.01, 'test_hang')
        self.assertLess(time.monotonic()-t0, 0.3)
        self.assertTrue(started.is_set())
        release.set()
        await asyncio.sleep(0.01)

    async def test_parent_cancel_propagates(self):
        cancelled = asyncio.Event()
        async def child():
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        parent = asyncio.create_task(life.bounded(child(), 1, 'test'))
        await asyncio.sleep(0.01)
        parent.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await parent
        await asyncio.wait_for(cancelled.wait(), 0.1)

    async def test_page_close_is_bounded(self):
        self.assertFalse(await life.close_page(FakePage(True), 0.01))

    async def test_normal_callback_closes_page(self):
        page = FakePage(); pool = ready_pool(page)
        fn = AsyncMock(return_value='local-result')
        with patch.object(solver, 'get_pool', AsyncMock(return_value=pool)):
            result = await solver._run_in_tab('unit', '', 'unit', fn)
        self.assertEqual(result, 'local-result')
        self.assertEqual(page.closed, 1)
        self.assertEqual(fn.await_count, 1)
        self.assertEqual(pool._camoufox.exits, 0)

    async def test_probe_failure_and_stuck_close_retire_without_replay(self):
        page = FakePage(True); pool = ready_pool(page); manager = pool._camoufox
        original = RuntimeError('challenge probe evaluate hung')
        fn = AsyncMock(side_effect=original)
        async def quick_close(p):
            return await life.close_page(p, 0.01)
        with patch.object(solver, 'get_pool', AsyncMock(return_value=pool)), \
             patch.object(solver, 'bounded', short_bound), \
             patch.object(solver, 'close_page', quick_close):
            with self.assertRaises(life.BrowserUnavailable) as caught:
                await solver._run_in_tab('unit', '', 'unit', fn)
        self.assertIs(caught.exception.__cause__, original)
        self.assertEqual(caught.exception.stage, 'page_probe')
        self.assertEqual(fn.await_count, 1)
        self.assertEqual(manager.exits, 1)
        self.assertIsNone(pool.browser)
        self.assertFalse(pool.recovery_required)

    async def test_new_page_hang_retires_browser(self):
        pool = ready_pool(stuck_new=True); manager=pool._camoufox
        fn = AsyncMock()
        with patch.object(solver, 'get_pool', AsyncMock(return_value=pool)), \
             patch.object(solver, 'bounded', short_bound):
            with self.assertRaises(life.BrowserUnavailable):
                await solver._run_in_tab('unit', '', 'unit', fn)
        self.assertEqual(fn.await_count, 0)
        self.assertEqual(manager.exits, 1)
        self.assertIsNone(pool.browser)

    async def test_failed_shutdown_quarantines(self):
        pool = ready_pool(stuck_exit=True)
        with patch.object(solver, 'bounded', short_bound):
            with self.assertRaises(life.BrowserUnavailable):
                await pool.shutdown(1)
        self.assertTrue(pool.recovery_required)
        self.assertFalse(pool._is_alive())
        with patch.object(solver, 'AsyncCamoufox') as constructor:
            with self.assertRaises(life.BrowserUnavailable):
                await pool.ensure()
        constructor.assert_not_called()

    async def test_old_generation_cannot_close_new_browser(self):
        pool = ready_pool(); manager = pool._camoufox
        pool.generation = 2
        await pool.shutdown(1)
        self.assertEqual(manager.exits, 0)
        pool.invalidate(1)
        self.assertTrue(pool._is_alive())

    async def test_successful_shutdown_can_be_followed_by_fresh_launch(self):
        pool = ready_pool()
        await pool.shutdown(1)
        fresh = FakeManager(FakeContext())
        with tempfile.TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {'TS_PROFILE_DIR': tmp, 'SOLVER_PROXY': ''}), \
             patch.object(solver, 'AsyncCamoufox', return_value=fresh):
            await pool.ensure()
        self.assertTrue(pool._is_alive())
        self.assertEqual(pool.generation, 2)
        await pool.shutdown(2)

    async def test_cancelled_key_waiter_releases_refcounts(self):
        pool=ready_pool()
        async with pool.keyed('same'):
            async def wait():
                async with pool.keyed('same'):
                    pass
            task=asyncio.create_task(wait())
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError): await task
            self.assertEqual(pool._key_refs['same'],1)
        self.assertEqual(pool._key_refs,{})
        self.assertEqual(pool._key_locks,{})

    async def test_error_classification(self):
        self.assertEqual(service._classify_error(life.BrowserUnavailable('page_probe'))[2],503)
        self.assertEqual(service._classify_error(life.BrowserOperationTimeout('request_deadline'))[2],504)
        self.assertEqual(service._classify_error(RuntimeError('challenge probe evaluate hung'))[2],503)

    async def test_health_checks_state_without_browser_io(self):
        pool=ready_pool()
        with patch.object(solver,'_pool',pool), patch.object(service,'_challenge_proxy',return_value=(None,None)):
            response=await service.handle_health(None)
            self.assertEqual(response.status,200)
            pool.recovery_required=True;pool.stopped=True
            response=await service.handle_health(None)
            self.assertEqual(response.status,503)
            self.assertTrue(json.loads(response.text)['restart_required'])

    async def test_concurrent_retirement_closes_only_once(self):
        pool=ready_pool();manager=pool._camoufox
        await asyncio.gather(pool.shutdown(1),pool.shutdown(1))
        self.assertEqual(manager.exits,1)

    async def test_cancelled_callback_releases_worker_and_key(self):
        pool=ready_pool();started=asyncio.Event()
        async def callback(page,unused):
            started.set()
            await asyncio.Event().wait()
        with patch.object(solver,'get_pool',AsyncMock(return_value=pool)):
            task=asyncio.create_task(solver._run_in_tab('cancel-test','','unit',callback))
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError): await task
        self.assertEqual(pool._key_refs,{})
        self.assertEqual(pool.sem._value,1)
        self.assertIsNone(pool.browser)

    async def test_cleanup_failure_preserves_noninfra_original_error(self):
        pool=ready_pool(FakePage(True),stuck_exit=True)
        original=ValueError('original operation failure')
        async def quick_close(page):
            return await life.close_page(page,0.01)
        with patch.object(solver,'get_pool',AsyncMock(return_value=pool)), \
             patch.object(solver,'bounded',short_bound), \
             patch.object(solver,'close_page',quick_close):
            with self.assertRaises(ValueError) as caught:
                await solver._run_in_tab('test','','unit',AsyncMock(side_effect=original))
        self.assertIs(caught.exception,original)
        self.assertTrue(pool.recovery_required)

    async def test_real_http_deadline_on_generic_callback(self):
        cancelled=asyncio.Event()
        async def callback(rid, timeout):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        def parse(payload):
            return 'https://example.com/', '', callback
        application=web.Application()
        application.router.add_post('/unit-operation',service.handle_solve)
        with patch.dict(service._ENDPOINTS, {'/unit-operation':('solved',parse)}), \
             patch.object(service,'_validate_siteurl',AsyncMock()), \
             patch.object(service,'bounded',short_bound):
            async with TestClient(TestServer(application)) as client:
                response=await client.post('/unit-operation',json={'siteurl':'https://example.com/','timeout':5})
                data=await response.json()
                self.assertEqual(response.status,504)
                self.assertEqual(data['error_stage'],'request_deadline')
                await asyncio.wait_for(cancelled.wait(),0.2)
        self.assertEqual(service._stats['in_flight'],0)


if __name__=='__main__':
    unittest.main(verbosity=2)
