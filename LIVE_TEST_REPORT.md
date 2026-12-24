# Live HTTP integration test — official dummy keys only

## Exactly what ran

The actual packaged `entrypoint.sh` launched Xvfb, source-manifest verification, browser preflight, and `python3 -m app` with the pinned dependencies. A real headed browser served the application's `/solve` route. This was **not a mocked solver callback**.

A temporary SQLite database/profile and a randomly generated in-memory test API key were used. No production database or credentials were accessed. The service and its child processes were stopped after the test.

- Release: `solver-runtime-v2`
- Build: `7ff4ae542bfa5af6`
- Overall: **9/9 checks passed** in the final run.

## Results

| Check | HTTP status | Seconds / validation result | Outcome |
|---|---:|---|---|
| `entrypoint_startup_health` | 200 | — | PASS |
| `auth_missing_key` | 401 | — | PASS |
| `visible_test_key_success` | 200 | 2.23 | PASS |
| `invisible_test_key_success` | 200 | 2.77 | PASS |
| `always_fail_key_expected_timeout` | 504 | 5.38 | PASS |
| `success_after_expected_failure` | 200 | 2.13 | PASS |
| `siteverify_public_pass_secret` | 200 | success=true | PASS |
| `siteverify_public_fail_secret` | 200 | success=false | PASS |
| `health_after_all_requests` | 200 | — | PASS |

### Important interpretation

The visible and invisible success keys generate the official fixed dummy token, not a token for a protected production site. The “always fail” key deliberately does not produce a successful token, so the application's 504 timeout is expected here. The service accepted the next successful test-key request and remained healthy afterward.

The resulting dummy token was sent to Cloudflare's real Siteverify endpoint using its public testing secrets. The public success secret returned `success: true`; the public failure secret returned `success: false` with `invalid-input-response`, as expected. No production Turnstile secret was used or bundled.

The test is deliberately limited to official integration fixtures. It does **not** demonstrate a successful production CAPTCHA/challenge solve, third-party shortener resolution, or IP-block evasion. In particular, `/solve-challenge` and any real protected destination remain untested.

No unexpected failure occurred in this run; therefore no new solver-code fix was invented. The runtime-v2 application/build ID is unchanged. This updated archive adds the repeatable test harness, live test results and documentation to the already fixed source.

## Evidence and reproduction

- `checks/live_test_keys.py`: complete actual-entrypoint/HTTP test harness.
- `checks/live-test-key-results.json`: final machine-readable results; no private API key or production token.
- `checks/live-http-service.log`: service logs. The expected fail-key timeout intentionally appears as an error/traceback; that does not mean this negative test failed.
- Existing 35 offline tests and headed recovery/fault-injection evidence are also retained.

With project/system dependencies and the matching browser already installed, set `XDG_CACHE_HOME`, `BROWSER_MANIFEST` and `TMPDIR` consistently with that installation, then run:

```sh
python3 checks/live_test_keys.py
```

The harness uses public Cloudflare dummy keys and real network calls to its widget and Siteverify endpoints. It must not be relabelled as a production challenge test.

Official reference: https://developers.cloudflare.com/turnstile/troubleshooting/testing/

## Still not verified

- Full Docker image build (Docker unavailable in this sandbox).
- Hosted/Railway deployment and production load.
- Production challenge correctness or final destinations.

The build's Linux x86_64 browser pin and API-key configuration requirements remain as described in `DEPLOY.md`.
