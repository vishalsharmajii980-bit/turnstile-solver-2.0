# Runtime lifecycle fix v2

## Log diagnosis

Input: `logs.1798135778691.log`.

The earlier installation repair is working in this log: browser preflight passes, Xvfb is ready, and Camoufox logs ready generation 1. The subsequent problem is a runtime failure chain:

1. A page probe becomes unresponsive (`challenge probe evaluate hung`).
2. The page-close cleanup is still waiting when the request-level deadline cancels it.
3. A later request times out while opening a new page on the shared context.

This supports an unhealthy/wedged-context diagnosis. It does not prove why the page became unresponsive (page behavior, browser/driver bug, CPU/RAM pressure, etc.). A larger timeout is not a demonstrated solution.

### Source-version mismatch

The supplied traceback reports a warm `_run_in_tab(...)` call at `app/solver.py:770`. The prior complete workspace archive has an ephemeral-browser branch at that location instead. The deployed source therefore does not match that prior archive. An old image, different source root, or overwritten file are possible causes, not established facts.

This archive includes a deterministic source manifest (`BUILD_INFO.json`). The Docker build and entrypoint verify it, and startup logs print:

```text
[release] solver-runtime-v2 build=be2e76a8d333439d source verified
```

`/health` also returns a `build` object with this release and build ID. A source manifest identifies consistency only; it does not authenticate a release or prove its security. A fully old image will not run the new verifier, so absence of the new banner/ID matters.

## Changes

- Added `app/lifecycle.py` with bounded async operations based on `asyncio.wait`, rather than waiting indefinitely for a cancellation acknowledgement.
- Timed-out tasks are cancelled and retained until completion with their exceptions observed. A cancellation-resistant coroutine is **not claimed to have been forcibly killed**.
- Warm-context page creation and initial navigation are bounded.
- Page close is bounded; the redundant pre-close `unroute_all()` wait is removed. Closing the page normally removes its routes.
- Browser launch/teardown use the same lock; generation checks are repeated inside the lock. An older request cannot retire a newer browser generation.
- Detected browser infrastructure failure retires the unhealthy context. A successfully closed context can be relaunched for a subsequent independent request.
- Generic callbacks are **not automatically replayed** after failure, avoiding repeated side effects.
- If context/driver shutdown fails, the pool is quarantined. It will not launch another browser over an unclosed profile. Health becomes 503 with `restart_required: true`; an operator/supervisor must restart the process. No silent unlimited restart loop or unsafe profile-lock deletion is used as recovery in that condition.
- Request deadlines return without waiting indefinitely for cancellation cleanup. Responses distinguish a request deadline (504) from a detected browser-unavailable failure (503), retaining root exceptions in logs.
- The existing ephemeral-browser branch also uses bounded launch/new-page/cleanup helpers. No new challenge interaction strategy, proxy route, token logic, or success criterion was added.
- Container default concurrency reduced from 8 to 2. Existing hosting environment overrides still take precedence. The legacy external Compose stack is unchanged and has its own concurrency setting.

## Health semantics

`/health` uses in-memory browser state only; it does not navigate or execute JavaScript. A healthy HTTP event loop no longer hides a known retired/quarantined warm browser.

- Ready warm browser: 200, `browser_ready: true`.
- Retired context awaiting a subsequent independent operation: 503, `restart_required: false`. That operation may create a fresh generation if retirement succeeded.
- Incomplete shutdown/quarantine: 503, `restart_required: true`. Restart the process; do not keep retrying requests.

A responsive but not-yet-detected stuck browser can still temporarily appear healthy. This endpoint is not a continuous browser probe, nor a guarantee that a site accepts requests. Railway health checks and Docker health states do not universally auto-restart unhealthy running containers; configure an appropriate supervisor or restart manually when required.

Deadlines are async caller-latency bounds, not process-level preemption. An event-loop-blocking native call/CPU loop cannot be interrupted by these helpers. An irrecoverable child process may require a process/container restart. Pool retirement can fail other in-flight requests using the same context; those operations are not replayed.

## Tests actually run

### 35 offline tests

- 17 browser-packaging/preflight tests.
- 18 runtime tests covering callback cancellation, cooperative and cancellation-resistant operations, blocked page cleanup, new-page timeouts, root-error preservation, generation safety, concurrent shutdown, key/semaphore release, quarantine, health status, error mapping, and a real local HTTP deadline response.

Expected failure paths deliberately log warnings/errors during tests; the final unittest result is the pass/fail indicator.

### Actual headed recovery test

With the project's installed dependencies, matching browser, Xvfb, actual application startup/cleanup callbacks, and an isolated temporary SQLite/profile:

1. Warm headed browser started.
2. HTTP `/health` returned 200; `/stats` returned 401 without a temporary test key and 200 with it.
3. A local HTML operation succeeded.
4. A local callback failure and a stuck `page.close()` were deliberately injected; the real browser generation was retired without callback replay.
5. Health returned 503 while the browser was retired.
6. A subsequent local operation launched a new generation (1 -> 2), rendered local HTML, and health returned 200 again.
7. The test closed its browser/display resources.

The test app registers health/stats routes and the real startup/cleanup callbacks, not the production solve routes. Its unrelated outbound WARP-state probe is mocked. **No external navigation, CAPTCHA attempt, shortener request, or solve endpoint was used.**

### Not verified

No full Docker image build (Docker is unavailable here), hosted deployment, production traffic/load, remote page/challenge correctness, or final-destination resolution has been verified. These changes address lifecycle hangs/recovery, not the reason a third-party challenge did not complete.

## Deployment

Use this full archive, not the previous archive or the old running container. Follow `DEPLOY.md`, rebuild the image, and confirm the new release banner and `/health` build ID. Set a strong API key; the warning in the supplied log remains real unless you configure one.

After intentional changes to app code/build scripts, regenerate `BUILD_INFO.json` with `python3 release_info.py --write` **before building**, then review/commit the updated sources and manifest together. Never regenerate the manifest automatically at runtime to hide a mismatch.

## Follow-up: official dummy-key live HTTP integration

A later test launched the actual entrypoint and full HTTP service, not just the health/stats test app. Its `/solve` route passed visible and invisible public test-key requests, an expected fail-key timeout, and a successful post-timeout request. Public testing secrets produced the expected pass/fail responses from Cloudflare's real Siteverify API. Final result: 9/9 checks passed. See `LIVE_TEST_REPORT.md` for scope; no protected production challenge or `/solve-challenge` request was tested. Application code/build ID remained unchanged.
