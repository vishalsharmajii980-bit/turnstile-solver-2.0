# Challenge loop fix — page_probe crash, dead reloads, cookie fetch

Input evidence: `logs.1798137887550.log` (deployed `solver-runtime-v2
build=be2e76a8d333439d`) plus a full local reproduction of the same
request against the same URL.

## What the log + reproduction proved

Request: `POST /solve-challenge {"siteurl":"https://odiadance.com/aialpha.php?zzop=iPUx"}`.

1. **Deployed failure** — `app/solver.py:625 _eval` →
   `BrowserOperationTimeout: page_probe` at the first probe of `run()`,
   total 46.5s, returned as `504 solve timeout`. The preflight, Xvfb and
   warm browser were all healthy; `/solve` (turnstile) succeeded on the
   same instance seconds earlier.
2. **Local reproduction (same source, same URL)** — the challenge page
   loads fine (~0.4–3s), is detected (`CF challenge detected`), and is
   **non-interactive**: zero `challenges.cloudflare.com` iframes, zero
   buttons/checkboxes, static "Performing security verification" body.
3. **The wedge** — after ~60–160s on a hard-challenged IP the main frame
   stops committing navigations; `page.evaluate`, `page.title` and
   `page.goto` then all block until their individual deadlines. The old
   code raised on the **first** probe timeout, so one stall killed the
   whole request. This is navigation churn, not a dead browser (the edge
   still answers in <100ms — verified with a direct HTTP GET returning
   the 403 challenge instantly).
4. **The reload never fired** — the only reload needed `clicks >= 3`.
   This challenge has no widget, so `clicks` stays 0 and the loop idled
   to the deadline with no retry of any kind.
5. **Cookie fetch was broken on the success path** — the ephemeral branch
   passed the playwright `Browser` object as `shim.browser`, but
   `run()` calls `pool.browser.cookies(...)`, which exists only on
   `BrowserContext`. A genuine clear would have returned `cookies: []`.

## Changes (all in `app/solver.py`)

- **Probe stall tolerance (fixes the logged crash).** A `page_probe`
  timeout inside the polling loop is now logged at WARNING with the real
  exception (never masked — consistent with the probe-error correction in
  `PROBE_DIAGNOSTICS.md`), then treated as navigation churn: keep
  polling until the request deadline. Known transient context errors
  (`execution context was destroyed`, `frame was detached`, …) are
  handled the same way. All other exceptions still propagate unchanged;
  the non-boolean probe result check is unchanged.
- **Staged recovery while stalled.** Streak 2: open a **fresh tab** in
  the same context (the wedged tab's document never commits; a new tab
  shares egress + cookies but has a clean frame). Streak 4: bounded
  fresh `goto` on the current tab (12s, caught). The wedged tab is left
  open and dies with the ephemeral browser in `finally`.
- **Stall-based reloads (fixes the dead reload rule).** First reload
  only after `max(50s, timeout*0.55)` — i.e. after the observed clear
  window (~46s) has had its chance — then every 35s, max 3 per request.
  No dependency on clicks.
- **Widget-rect probe guarded.** `_eval(_CF_WIDGET_RECT_JS)` timeouts
  become `rect = None` for that tick instead of failing the request.
- **Cookie fetch fixed.** Both ephemeral branches now set
  `shim.browser = page.context` (the `BrowserContext` the page lives in),
  which provides `.cookies()` for both ephemeral and persistent launches.
- **Initial goto failure is visible at INFO** (`log.warning`) instead of
  DEBUG-only `_step`, so a stalled first navigation no longer hides
  behind a bare `solve timeout`.

`BUILD_INFO.json` regenerated for these sources.

## Tests actually run (this source)

- `checks/test_probe_errors.py` — 6/6 OK.
- `checks/test_runtime_lifecycle.py` — 18/18 OK.
- `checks/test_image_layout.py` — 5/5 OK (after manifest regeneration;
  it fails with exit 78 by design when sources and manifest differ).
- `checks/test_browser_preflight.py` — 17/17 OK.
- `release_info.py --verify` — `[release] solver-runtime-v2
  build=3e921e614f13f024 source verified`.
- `ast.parse` + import of `app.solver` — OK.
- **Live reproduction before/after** against the real URL on the same
  box:
  * before: challenge detected → silent loop → `challenge did not clear
    within 60s` (and on the deployed build: `page_probe` crash at the
    first stall);
  * after: challenge detected → stall logged as WARNING instead of a
    crash → recovery stages (fresh goto / fresh tab) engage with their
    own logs → clean, classified outcome instead of an internal
    `BrowserOperationTimeout` traceback.

## Limits — read before deploying

- **This fix makes the challenge loop survive a wedged page and retry
  properly. It does not make Cloudflare clear a challenge from an IP
  Cloudflare has decided to hard-challenge.** On the test box the target
  URL's challenge currently does not clear within any request budget
  (edge answers instantly with the 403 challenge page; the browser-side
  check simply never passes). Clearing depends on egress reputation;
  the service returns a normal classified timeout when that happens.
- Observed genuine-clear evidence on this box: `cf_clearance` cookies
  for `.odiadance.com` in browser profiles from earlier the same day —
  clears are possible from this network, they are intermittent.
- No fingerprint, proxy, or challenge-strategy redesign was added; the
  interaction strategy (settle → widget clicks → stall reloads) and the
  existing success criteria are preserved.

## Deployment

1. Commit/push `app/solver.py` + `BUILD_INFO.json` (+ this file) to the
   repository your deployment builds from.
2. Fresh image build/redeploy (not a restart of the old image).
3. Confirm the startup banner shows the new build id:
   `[release] solver-runtime-v2 build=3e921e614f13f024 source verified`.
4. `/health` must report `build.build_id = 3e921e614f13f024`.
5. Set a strong `API_KEY` in the platform environment (the current log
   still warns it is unset) and send it as `X-API-Key` from clients.
