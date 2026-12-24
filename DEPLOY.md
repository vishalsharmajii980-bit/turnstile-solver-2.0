> **Scope of this update:** This fixes masked page-evaluation errors.
> It does not verify or claim that the remote challenge in the latest log now succeeds.
> See `PROBE_DIAGNOSTICS.md` before deploying. Current build: `be2e76a8d333439d`.

> **Use this corrected complete package.** The previous Docker build failed because
> `Dockerfile` was hashed but not copied into `/app`. That COPY step and its source
> manifest are now corrected. See `BUILD_FIX.md`. No manual patch merge is needed.

# Complete solver source — deployment instructions

This ZIP contains the complete workspace solver project with browser-install/startup packaging and runtime lifecycle v2 fixes applied. See `RUNTIME_FIX.md` first. **No patch merging is required.** It is not a prebuilt Docker image.

## Railway / Dockerfile deployment

1. Extract the ZIP. Upload/commit the **contents of this folder** to your deployment repository root. `Dockerfile`, `railway.toml`, `requirements.txt`, `browser_preflight.py`, `entrypoint.sh`, `app/`, and `web/` must be at that root.
2. Configure a fresh strong `API_KEY` in the hosting platform's secret/environment settings. Do not put real secrets in Git. Legitimate clients must send the configured key using the app's existing authentication mechanism.
3. On a small instance, start with `MAX_WORKERS=2`. Keep `HEADLESS=false`; the entrypoint manages Xvfb. Leave platform-provided `PORT` intact; the application reads it.
4. For a standalone deployment, leave `SOLVER_PROXY` and `CHALLENGE_PROXY_URL` unset unless you independently operate and intentionally configure those services. **Do not blindly copy the legacy Compose example values `http://warp:8080` / `http://byparr:8191` into Railway.** These hostnames will not exist in a standalone container.
5. Use the Dockerfile builder. Perform a fresh image build/deploy, not just a restart. Clear the build cache if the platform reuses an old browser-fetch layer.
6. The supplied `railway.toml` configures the Dockerfile build and public `/health` healthcheck. It does not configure secrets, storage, billing, architecture, or domain networking.
7. Confirm startup shows `[release] solver-runtime-v2 build=be2e76a8d333439d source verified`; `/health` must return the same release/build ID. If not, the new source is not loaded. Keep `/opt/browser-cache` in the image. Do not overlay it with an empty/old volume, change `XDG_CACHE_HOME`, or upgrade Python packages at runtime. Keep `BROWSER_MANIFEST` consistent with the image build.
8. If you need stats/bans to survive a redeployment, configure persistent storage at `/data` for the existing default `DB_PATH=/data/solver.db`. No real data is bundled.

The browser asset pin was verified on **Linux x86_64**. Another architecture requires a separately tested `CAMOUFOX_BROWSER` Docker build argument; see `INSTALL_FIX.md`. The default image runs as root as before; custom runtime UIDs need suitable cache/temp/profile permissions.

Expected browser-installation log (in addition to the release banner):

```text
[preflight] browser installation OK: ...
```

This confirms installation consistency only. In headed mode also check display readiness and actual application readiness. The old pre-start “listening” message alone is not proof of a healthy service.

## Local Docker option (single container)

From the extracted root:

```sh
docker build --no-cache -t solver-startup-fixed .
# Set API_KEY securely in your shell first; -e API_KEY forwards it without
# embedding its literal value in this example or the Docker image.
docker run --rm -p 127.0.0.1:9988:9988 -e API_KEY -e MAX_WORKERS=2 solver-startup-fixed
```

Then check the public `/health` endpoint from a second terminal:

```sh
curl --fail http://127.0.0.1:9988/health
```

The original multi-container `docker-compose.yml` and `.env.example` are included unchanged for source completeness. They are a separate legacy deployment with external WARP/Byparr images and were **not tested or changed** as part of this packaging repair. The single-container Dockerfile instructions above do not require that stack.

## Included changes and tests

- Exact matching browser asset pin; shared build/runtime cache path.
- Disk-backed temporary-download location (verify your deployment backs it with sufficient disk space).
- Post-fetch executable verification and build manifest.
- Runtime preflight before Xvfb/application startup.
- Runtime lifecycle, health/error handling and source identity checks are updated. Challenge strategy/token/proxy logic is unchanged. Pre-existing workspace ephemeral-browser code is retained. The complete application has not been security-audited.

Recorded checks:

- Requirements dependency-resolution dry run passed.
- 17 preflight tests + 18 runtime tests passed (35 total).
- Clean-cache browser installation and build/runtime manifest checks passed.
- Actual headed browser startup, local HTML, auth/health, injected page-close failure, retirement and new-generation recovery passed.
- All packaged Python files parsed successfully; entrypoint shell syntax passed.

Run the standalone offline preflight tests:

```sh
python3 checks/test_browser_preflight.py
# Requires installed project dependencies:
python3 checks/test_runtime_lifecycle.py
```

The optional `checks/smoke_browser.py` requires installed project dependencies, the matching browser installation, and suitable system libraries/cache environment. It opens local HTML only; it is not an app or CAPTCHA test.

**Not verified:** full Docker image build, production-site solve readiness/load, Railway deployment, solve correctness, final destinations, or bundled external Compose services. A local headed startup/recovery test of the real startup/cleanup callbacks and health/auth routes passed, as detailed in `RUNTIME_FIX.md`. Docker is unavailable in the testing sandbox. The source package is prepared for a fresh deployment, not a guarantee of production readiness.

No credentials, real `.env`, browser downloads, private database records, `.git`, or runtime caches are included. Read `INSTALL_FIX.md` and `checks/verification-summary.txt` for detailed evidence and limitations.

## Quarantine handling

If `/health` says `restart_required: true`, restart the service process/container. Do not simply increase request timeouts. This safe failure state prevents reuse of a browser whose shutdown could not be confirmed. Hosting health checks do not always restart unhealthy running services automatically. Keep `MAX_WORKERS=2` initially; verify any existing environment override is not still 8/12.

The included `BUILD_INFO.json` must match the source. Do not copy individual old app files over this archive or mount a different `/app` directory. Read `RUNTIME_FIX.md` before intentionally changing source or regenerating the manifest.

## Actual-entrypoint HTTP follow-up

`LIVE_TEST_REPORT.md` records a subsequent actual-entrypoint test of `/solve` with official visible/invisible dummy keys, the expected fail-key timeout, a successful next request, and live Cloudflare Siteverify pass/fail fixtures. All 9 checks passed. This did not change the runtime-v2 application code or build ID; it does not verify `/solve-challenge`, protected production sites, or hosted deployment.
