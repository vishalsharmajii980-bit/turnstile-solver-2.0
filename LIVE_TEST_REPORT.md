# Actual service integration recheck after the build-layout fix

Release: `solver-runtime-v2`; build: `05149ac1fc3b18b1`.

The actual entrypoint started Xvfb, verified source/browser manifests, and launched the HTTP service with a real headed browser, a temporary database/profile, and a fresh in-memory API key. The real `/solve` endpoint was exercised with **official public dummy keys only**. The dummy token was validated by Cloudflare's real Siteverify endpoint with its public pass/fail testing secrets. No protected production site or production secret was used.

| Check | HTTP | Seconds / validation | Result |
|---|---:|---|---|
| `entrypoint_startup_health` | 200 | — | PASS |
| `auth_missing_key` | 401 | — | PASS |
| `visible_test_key_success` | 200 | 2.39 | PASS |
| `invisible_test_key_success` | 200 | 2.1 | PASS |
| `always_fail_key_expected_timeout` | 504 | 5.43 | PASS |
| `success_after_expected_failure` | 200 | 2.27 | PASS |
| `siteverify_public_pass_secret` | 200 | success=true | PASS |
| `siteverify_public_fail_secret` | 200 | success=false | PASS |
| `health_after_all_requests` | 200 | — | PASS |

All 9 checks passed. The deliberately failing key's 504 is expected, not a newly discovered bug. The subsequent successful request and final health show the service remained usable in this test. The service and display were stopped afterward.

40 offline tests also passed: 17 preflight, 18 lifecycle/HTTP, and 5 image-layout regression tests. The latter reconstruct the Dockerfile COPY layout and run the actual source verifier, including reproducing the missing-Dockerfile failure. This is not a full Docker build.

Full Docker image build/hosted deployment remain unverified because Docker is unavailable in this sandbox. Production CAPTCHA/challenge correctness, `/solve-challenge` and final destinations are unverified. This test must not be presented as a successful production challenge bypass.

Evidence: `checks/live-test-key-results.json`, `checks/live-http-service.log`, `checks/live_test_keys.py`, and the three unittest result files. Official dummy-key documentation: https://developers.cloudflare.com/turnstile/troubleshooting/testing/
