# Page-probe error masking correction — not a verified protected-site solve fix

## What the latest log proves

`logs.1798137347079.log` shows the expected deployed source build, a passing browser preflight, ready Xvfb, and a ready warm browser with concurrency 2. The earlier build/install failures are not the failure shown in this log.

The request then fails inside the ephemeral page operation at the generic `challenge probe evaluate hung` exception. The preceding helper catches **every Exception**, returns `None`, and replaces the original cause with that single message. Therefore this log does not distinguish a true evaluation timeout from a navigation/context error, JavaScript error, or another browser exception.

## Precisely what changed

- Removed the catch-all exception suppression in the nested page-evaluation wrapper.
- Actual evaluation exceptions and their traceback now reach the existing HTTP error handler instead of being converted to `None`.
- Actual probe deadline expiry retains `error_stage: page_probe` and timeout classification.
- A recognised destroyed-navigation-context exception is classified separately as `navigation_interrupted` (503), not a browser hang.
- An unexpected non-boolean main probe result is explicitly rejected as an invalid result; it is not described as proof of a hung browser.
- Regenerated the source manifest for build `be2e76a8d333439d`.

No additional retries, proxy behavior, challenge interactions, browser-fingerprint changes or time-budget increases were added. Existing cleanup bounds and installation/build fixes remain in place.

## Limits — read before deploying

**This fixes a real diagnostic/error-masking defect. It does not establish or fix the underlying reason the remote page probe failed.** The old log discarded that evidence. Deployment may still return an error, but the next server traceback should preserve the actual failure and distinguish the cases above.

A failed page operation must not be marked successful merely to remove an error log. No successful production challenge or protected final destination has been verified. This archive is a diagnostic/error-propagation update, not a claim that the protected site's challenge now passes.

The `API_KEY unset` warning in the latest log is separate and remains an operator configuration issue: set a strong private API key in hosting settings and configure legitimate clients accordingly. No key is bundled.

## Tests on this source

- 6 exact-wrapper regression tests: valid results unchanged, navigation error identity preserved, JavaScript error identity preserved, real deadline stage preserved, cancellation propagation, and generic hang replacement removed. The actual nested helper is extracted using Python AST; no challenge logic or external navigation is executed by those tests.
- 18 runtime lifecycle/HTTP tests passed.
- 17 preflight tests passed.
- 5 image-layout/manifest tests passed.
- Total offline tests: **46 passed**.
- Actual entrypoint + headed browser + `/solve` using official public dummy keys + Cloudflare Siteverify public testing fixtures: **9/9 passed** on this source. These fixtures are not production CAPTCHA solutions.

See `checks/probe-error-test-results.txt` and `checks/live-test-key-results.json`. Docker image build and hosted deployment were not run here; Docker is unavailable. The remote `/solve-challenge` case in the supplied log was not reproduced or bypassed.

## Deployment and next evidence

Use the complete archive contents as the repository root and perform a fresh build. Confirm:

```text
[release] solver-runtime-v2 build=be2e76a8d333439d source verified
```

If the page request still fails, retain the **first underlying exception and complete traceback**, not only the final HTTP status. That is the evidence the prior wrapper erased. Do not raise timeout limits or claim site-solving success based solely on this diagnostic update.
