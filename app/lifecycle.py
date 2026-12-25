"""Generic bounded async operations; no site/challenge logic or automatic replay."""
from __future__ import annotations

import asyncio
import logging
import os
import signal
from typing import Awaitable, Optional, TypeVar

T = TypeVar('T')
log = logging.getLogger('lifecycle')
_pending: set[asyncio.Future] = set()
_PW_TRANSPORT_PATCHED = False


class BrowserOperationTimeout(TimeoutError):
    def __init__(self, stage: str):
        self.stage = stage
        super().__init__(f'Browser operation deadline exceeded: {stage}')


class BrowserUnavailable(RuntimeError):
    def __init__(self, stage: str, restart_required: bool = False):
        self.stage = stage
        self.restart_required = restart_required
        super().__init__('Browser unavailable; restart required' if restart_required
                         else 'Browser unavailable; request was not replayed')


class DestinationBlockedError(RuntimeError):
    """Raised when a destination page returned a block or error response
    (e.g. HTTP 403 'Access unavailable' / arm-block-card / Cloudflare 1020 / 5xx)
    instead of genuine accessible content."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "destination_blocked",
        http_status: Optional[int] = None,
        response_status: int = 403,
        url: str = "",
        title: str = "",
        reason: str = "",
        cf_cleared: bool = False,
        hint: str = "",
        retryable: bool = False,
    ):
        super().__init__(message)
        self.stage = "destination_response"
        self.error_code = error_code
        self.http_status = http_status
        self.response_status = response_status
        self.url = url
        self.title = title
        self.reason = reason
        self.cf_cleared = cf_cleared
        self.hint = hint
        self.retryable = retryable


def install_playwright_transport_guard() -> None:
    """Guard Playwright PipeTransport.run() and wait_until_stopped() against
    InvalidStateError when a bounded close/shutdown cancels teardown mid-flight."""
    global _PW_TRANSPORT_PATCHED
    if _PW_TRANSPORT_PATCHED:
        return
    _PW_TRANSPORT_PATCHED = True
    try:
        from playwright._impl._transport import PipeTransport
        orig_run = PipeTransport.run
        orig_wait = PipeTransport.wait_until_stopped

        async def _safe_run(self):
            try:
                await orig_run(self)
            except asyncio.CancelledError:
                raise
            except asyncio.InvalidStateError:
                # _stopped_future was already cancelled/resolved during bounded teardown.
                pass

        async def _safe_wait(self):
            try:
                # Shield _stopped_future so cancelling wait_until_stopped() does not
                # cancel the future that PipeTransport.run() resolves on exit.
                await asyncio.shield(orig_wait(self))
            except asyncio.CancelledError:
                raise

        PipeTransport.run = _safe_run
        PipeTransport.wait_until_stopped = _safe_wait
    except Exception:
        pass


def _list_proc_tree() -> dict[int, tuple[int, str]]:
    """Return {pid: (ppid, cmdline)} from Linux /proc. Empty dict if unavailable."""
    proc_root = "/proc"
    if not os.path.isdir(proc_root):
        return {}
    tree: dict[int, tuple[int, str]] = {}
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return {}
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            with open(f"{proc_root}/{pid}/stat", "rb") as f:
                stat_data = f.read().decode("utf-8", "replace")
            # Comm field may contain spaces/parens; split from the last ')'.
            rparen = stat_data.rfind(")")
            if rparen == -1:
                continue
            fields = stat_data[rparen + 2:].split()
            if len(fields) < 2:
                continue
            ppid = int(fields[1])
            with open(f"{proc_root}/{pid}/cmdline", "rb") as f:
                cmd_raw = f.read().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
            tree[pid] = (ppid, cmd_raw)
        except (OSError, ValueError):
            continue
    return tree


def _descendants_in_tree(tree: dict[int, tuple[int, str]], root_pid: int) -> set[int]:
    children: dict[int, list[int]] = {}
    for pid, (ppid, _) in tree.items():
        children.setdefault(ppid, []).append(pid)
    out: set[int] = set()
    stack = [root_pid]
    while stack:
        cur = stack.pop()
        if cur in out:
            continue
        out.add(cur)
        for ch in children.get(cur, ()):
            if ch not in out:
                stack.append(ch)
    return out


def _camoufox_pids_for_profile(profile_dir: str) -> set[int]:
    """Find live camoufox-bin PIDs bound to a specific profile directory."""
    if not profile_dir:
        return set()
    norm = os.path.normpath(profile_dir)
    tree = _list_proc_tree()
    matched: set[int] = set()
    for pid, (_, cmd) in tree.items():
        if "camoufox-bin" in cmd and norm in cmd:
            matched.add(pid)
    # Also include contentproc children whose -parentPid is in matched.
    for pid, (_, cmd) in tree.items():
        if "camoufox-bin" in cmd and "-parentPid " in cmd:
            try:
                after = cmd.split("-parentPid ", 1)[1].split()[0]
                if int(after) in matched:
                    matched.add(pid)
            except (ValueError, IndexError):
                pass
    return matched


def track_camoufox_pids(cam, profile_dir: str = "") -> set[int]:
    """Capture the Playwright driver PID + Camoufox process tree right after launch."""
    pids: set[int] = set()
    try:
        transport = getattr(getattr(cam, "_connection", None), "_transport", None)
        proc = getattr(transport, "_proc", None)
        driver_pid = getattr(proc, "pid", None)
        if isinstance(driver_pid, int) and driver_pid > 1:
            tree = _list_proc_tree()
            if driver_pid in tree:
                pids.update(_descendants_in_tree(tree, driver_pid))
            else:
                pids.add(driver_pid)
    except Exception:
        pass
    if profile_dir:
        pids.update(_camoufox_pids_for_profile(profile_dir))
    # Never include our own process or parent.
    pids.discard(os.getpid())
    pids.discard(os.getppid())
    return pids


def terminate_pids(pids: set[int], sigterm_wait: float = 0.4) -> list[int]:
    """Terminate lingering browser/driver PIDs (SIGTERM -> SIGKILL). Returns signalled PIDs."""
    me = {os.getpid(), os.getppid()}
    targets = [p for p in sorted(pids) if isinstance(p, int) and p > 1 and p not in me]
    if not targets:
        return []
    signalled: list[int] = []
    for pid in targets:
        try:
            os.kill(pid, signal.SIGTERM)
            signalled.append(pid)
        except OSError:
            pass
    if not signalled:
        return []
    # Wait briefly for graceful SIGTERM exit, then SIGKILL survivors.
    import time as _time
    deadline = _time.monotonic() + max(0.0, sigterm_wait)
    alive = list(signalled)
    while alive and _time.monotonic() < deadline:
        alive = [p for p in alive if _pid_alive(p)]
        if not alive:
            break
        _time.sleep(0.05)
    for pid in alive:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    return signalled


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def clean_profile_locks(profile_dir: str) -> None:
    """Remove stale Firefox/Camoufox profile lock files once its process is dead."""
    if not profile_dir:
        return
    for stale in ("lock", ".parentlock", "parent.lock"):
        p = os.path.join(profile_dir, stale)
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass


async def close_camoufox_cleanly(
    cam,
    browser,
    tracked_pids: Optional[set[int]] = None,
    *,
    profile_dir: str = "",
    stage: str = "browser_close",
    browser_timeout: float = 4.0,
    driver_timeout: float = 2.5,
) -> tuple[bool, list[int]]:
    """Two-phase bounded Camoufox teardown with tracked-PID fallback.

    Returns (graceful, force_killed_pids). Guarantees no lingering camoufox-bin
    or Playwright driver processes remain after return.
    """
    install_playwright_transport_guard()
    graceful = True
    pids = set(tracked_pids or ())

    # Avoid double-closing: on real AsyncCamoufox (which has a `.browser`
    # attribute), close the browser first under its own budget, clear
    # cam.browser so cam.__aexit__() only shuts down the Playwright driver.
    # On minimal mocks without `.browser`, just invoke cam.__aexit__() once.
    cam_has_browser_attr = (cam is not None and hasattr(cam, "browser"))

    if browser is not None and (cam is None or cam_has_browser_attr):
        try:
            await bounded(browser.close(), browser_timeout, f"{stage}_browser")
            if cam_has_browser_attr:
                try:
                    cam.browser = None
                except Exception:
                    pass
        except asyncio.CancelledError:
            terminate_pids(pids | _camoufox_pids_for_profile(profile_dir))
            if profile_dir:
                clean_profile_locks(profile_dir)
            raise
        except Exception as exc:
            graceful = False
            log.warning("%s graceful browser close failed: %s", stage, exc)
            # Don't make cam.__aexit__() re-hang on the same wedged browser handle;
            # stop the Playwright driver directly and force-kill tracked PIDs below.
            if cam_has_browser_attr:
                try:
                    cam.browser = None
                except Exception:
                    pass

    if cam is not None:
        exit_budget = driver_timeout if (cam_has_browser_attr and getattr(cam, "browser", None) is None) else max(browser_timeout + driver_timeout, 4.0)
        try:
            await bounded(cam.__aexit__(None, None, None), exit_budget, f"{stage}_driver")
        except asyncio.CancelledError:
            terminate_pids(pids | _camoufox_pids_for_profile(profile_dir))
            if profile_dir:
                clean_profile_locks(profile_dir)
            raise
        except Exception as exc:
            graceful = False
            log.warning("%s playwright driver exit failed: %s", stage, exc)
    elif browser is not None and not cam_has_browser_attr:
        pass

    # If graceful close timed out OR any tracked browser PID is still alive, kill it.
    stragglers = {p for p in pids if _pid_alive(p)}
    if profile_dir:
        stragglers |= _camoufox_pids_for_profile(profile_dir)
    killed: list[int] = []
    if stragglers:
        graceful = False
        killed = await asyncio.to_thread(terminate_pids, stragglers, 0.35)
    if profile_dir and not _camoufox_pids_for_profile(profile_dir):
        clean_profile_locks(profile_dir)
    return graceful, killed


def _finished(task: asyncio.Future) -> None:
    _pending.discard(task)
    if not task.cancelled():
        # Observe errors even if a caller already returned after cancellation.
        try:
            task.exception()
        except BaseException:
            pass


def track(awaitable: Awaitable[T]) -> asyncio.Future:
    task = asyncio.ensure_future(awaitable)
    _pending.add(task)
    task.add_done_callback(_finished)
    return task


async def bounded(awaitable: Awaitable[T], seconds: float, stage: str) -> T:
    """Bound caller latency without waiting forever for cancellation acknowledgement.

    A coroutine that ignores cancellation may remain active. Such resources must
    be quarantined by the owner, not recycled or represented as terminated.
    This helper does not forcibly terminate a browser or process.
    """
    task = track(awaitable)
    try:
        done, _ = await asyncio.wait({task}, timeout=max(0.0, seconds))
    except asyncio.CancelledError:
        task.cancel()
        raise
    if task not in done:
        task.cancel()
        raise BrowserOperationTimeout(stage)
    return task.result()


async def close_page(page, seconds: float = 2.0) -> bool:
    """Closing a page also removes its routes; avoid a separate hanging unroute."""
    try:
        await bounded(page.close(), seconds, 'page_close')
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning('page cleanup failed: %s', type(exc).__name__)
        return False
