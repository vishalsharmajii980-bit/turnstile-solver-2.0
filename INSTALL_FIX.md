> Historical v1 packaging report. Runtime lifecycle changes and newer test scope are documented in RUNTIME_FIX.md.

# Solver browser-install/startup packaging fix

## Kya fix hua

Attached log `logs.1798133967200.log` mein Xvfb ready hai, lekin app startup par `CamoufoxNotInstalled` aata hai. Requested directory `159.0-beta.48-712e6b1c` hai. Repeated launch attempts missing file install nahi kar sakte.

This package changes **packaging/startup validation only**. It does not alter challenge-solving logic, add evasion, or change the application's API authentication policy.

### Findings reproduced locally

1. A plain `python -m camoufox fetch` selected `159.0-beta.48`. Its downloaded browser directory contained `camoucat-bin`, while the pinned Python wrapper resolves `camoufox-bin`. Preflight still failed after a successful download. This reproduces the logged missing-executable condition without requiring a cache-volume explanation.
2. Separately, fetching into this sandbox's ~1 GB `/tmp` tmpfs failed with `No space left on device` for an approximately 1.3 GB archive, **but the fetch CLI returned exit code 0**. Thus a Docker `RUN ... && camoufox fetch` can pass despite a failed browser installation. The supplied production log does not establish that production had the same disk-space issue.
3. Explicitly fetching and then activating the matching Linux x86_64 asset `official/stable/159.0-beta.43-9315ff33` produced the executable expected by `camoufox==0.5.6`. No binary renaming or compatibility symlinks were used.

## Files to replace/add

From this package, copy these **three files into your existing solver repository root**:

- Replace `Dockerfile`.
- Replace `entrypoint.sh`.
- Add `browser_preflight.py`.

Keep your existing `app/`, `web/`, and `requirements.txt`. This is not a complete replacement repository.

Alternatively, from an unchanged matching checkout:

```sh
git apply --check /path/to/startup-packaging.patch
git apply /path/to/startup-packaging.patch
```

Choose copying OR applying the patch, not both. If the patch check fails, do not force it: compare against your current Dockerfile/entrypoint first. Workspace copies have already been changed; do not apply twice there. Pre-existing modifications to `app/solver.py` were deliberately excluded from this package.

## What the changes do

- Keep browser cache at the same explicit path during build and runtime: `XDG_CACHE_HOME=/opt/browser-cache`.
- Use `TMPDIR=/opt/browser-tmp`, avoiding this sandbox's small `/tmp` tmpfs. The selected location must actually be disk-backed on your deployment.
- Pin the browser asset as well as the Python packages; avoid implicit latest-release binary renaming.
- Fetch the exact asset, activate it, verify its directory/file/executable bit, and write a build manifest. A false-success fetch cannot silently pass this check.
- Before Xvfb/app startup, validate the browser and compare its resolved path, binary size, and relevant Python package versions against the build manifest.
- No automatic downloads, package upgrades, or browser launches are performed by runtime preflight.

The manifest is an installation-consistency check, not a cryptographic integrity/security audit, complete shared-library check, or proof of browser/API readiness. External orchestrator restart policies may still restart a failing container; preflight does not disable those policies.

## Deployment checklist

1. Replace/add the three files and commit/push to the repository your deployment actually builds.
2. Perform a **fresh image build/redeploy**, not just a restart of the old image. Select the Dockerfile builder if your platform offers multiple builders. No credentials or access to the deployment platform were used here.
3. Do not mount a blank/old volume over `/opt/browser-cache` or `/app`. Do not override `XDG_CACHE_HOME`, `BROWSER_MANIFEST`, or `TMPDIR` inconsistently. If you intentionally change them, rebuild and validate again.
4. The image defaults to root, as the previous Dockerfile did. If your runtime uses another UID, set appropriate read/execute permissions for the browser and write permissions for its temporary/profile directories; do not make all paths world-writable.
5. Configure a strong new `API_KEY` in your platform's environment-variable settings and update legitimate clients to send it using the existing documented API-key mechanism. **Do not use a real secret as a Docker build argument or commit it.** This package does not choose or install a secret for you.
6. In build logs, require `[preflight] browser installation OK`. At runtime, require preflight success, display readiness (if headed), and successful app startup. Do not treat a pre-start `listening` log message alone as readiness.

The asset pin here was tested on **Linux x86_64**. For ARM64, select/test the appropriate content-qualified asset and override the Docker build argument `CAMOUFOX_BROWSER`; the default hash identifies the tested x86_64 asset. Do not remove the expected-build check to force another artifact through.

A compatibility pin is not a promise of current security support. Review upstream browser/security releases and validate the matching wrapper/browser pair before updating. Do not silently switch to another downloaded fork or latest release.

## Tests actually performed

- Reproduced missing browser with the real pinned Python package.
- Reproduced `No space left on device` plus misleading fetch exit 0.
- Reproduced beta.48 binary-name mismatch after a successful disk-backed download.
- Ran the final explicit asset fetch/activation sequence from a clean browser cache.
- Build preflight and subsequent runtime-manifest check passed.
- Installed the system GTK libraries needed in this sandbox (the project Dockerfile already lists them).
- Actual binary `--version`: `Camoufox Camoufox 159.0-beta.43`.
- Actual browser launched through Playwright, rendered local HTML, passed title/DOM assertions, and closed. External page requests were blocked in that test.
- 17 offline preflight tests passed; shell syntax and Python compilation passed.
- Patch applicability checked against the repository baseline.

**Not tested:** a full Docker image build (Docker is unavailable in this sandbox), the full headed app/API on the deployment platform, or any CAPTCHA/shortener solve. These results demonstrate the isolated browser packaging repair, not a production or end-to-end solving guarantee.

Optional tests included:

```sh
python3 test_browser_preflight.py
# Requires installed project browser dependencies and the correct cache environment:
python3 smoke_browser.py
```

See `test-results.txt`, `browser-smoke-test.txt`, and `verification-summary.txt` for the recorded checks. No credentials, database configuration, or application caches are bundled.
