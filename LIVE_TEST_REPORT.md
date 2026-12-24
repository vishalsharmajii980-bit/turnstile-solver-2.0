# Actual-service integration regression check

Build `be2e76a8d333439d`. Actual entrypoint, source/browser verification, Xvfb,
headed browser and HTTP service ran with a temporary profile/database and a
fresh in-memory API key. The actual `/solve` endpoint was exercised with official
public dummy keys; dummy tokens were validated using Cloudflare Siteverify's
public testing secrets. No protected production site or production secret was used.

| Check | HTTP | Seconds / validation | Result |
|---|---:|---|---|
| `entrypoint_startup_health` | 200 | — | PASS |
| `auth_missing_key` | 401 | — | PASS |
| `visible_test_key_success` | 200 | 2.6 | PASS |
| `invisible_test_key_success` | 200 | 2.17 | PASS |
| `always_fail_key_expected_timeout` | 504 | 5.51 | PASS |
| `success_after_expected_failure` | 200 | 2.22 | PASS |
| `siteverify_public_pass_secret` | 200 | success=true | PASS |
| `siteverify_public_fail_secret` | 200 | success=false | PASS |
| `health_after_all_requests` | 200 | — | PASS |

9/9 checks passed. The deliberately failing key's 504 is expected; the next success
and final health checks passed. This is not evidence that `/solve-challenge` or the
remote case in the user's latest log works. The remote page failure remains
unverified; this package corrects error propagation, as explained in
`PROBE_DIAGNOSTICS.md`. Full Docker build and hosted deployment were not run.

46 offline tests passed (17 preflight + 18 lifecycle + 5 layout + 6 probe diagnostics).
The service and its display were stopped after the test. Evidence is included in
`checks/live-test-key-results.json`, `checks/live-http-service.log` and the unittest
result files. Official fixture documentation:
https://developers.cloudflare.com/turnstile/troubleshooting/testing/
