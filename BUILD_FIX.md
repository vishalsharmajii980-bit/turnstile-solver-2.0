# Build failure correction — missing /app/Dockerfile

## Confirmed cause

The supplied `build_logs.1798136853598.log` reaches successful browser installation and preflight, then fails at:

```text
RUN python release_info.py --verify && chmod +x entrypoint.sh
[release] FATAL: [Errno 2] No such file or directory: '/app/Dockerfile'
exit code: 78
```

This was a packaging defect in the previous delivered Dockerfile. The release manifest deliberately includes `Dockerfile`, but the image did not copy it. Having it in the Docker build context does not make it available in the image filesystem. Earlier host-directory verification missed that distinction.

## Minimal fix applied

Before:

```dockerfile
COPY entrypoint.sh release_info.py BUILD_INFO.json ./
```

After:

```dockerfile
COPY Dockerfile entrypoint.sh release_info.py BUILD_INFO.json ./
```

`BUILD_INFO.json` is regenerated to reflect the changed Dockerfile. Source verification is **not disabled**, missing files are **not ignored**, and the browser/dependency pins and application behavior are unchanged.

Current expected identity:

```text
[release] solver-runtime-v2 build=05149ac1fc3b18b1 source verified
```

## Regression coverage

`checks/test_image_layout.py` reconstructs this project's simple COPY layout in an empty temporary filesystem, then executes the **real** `release_info.py --verify` there.

It checks:

1. Corrected image-copy layout passes verification.
2. Every source tracked in the manifest is present in that layout.
3. Removing the copied Dockerfile reproduces the reported missing-file failure and exit 78.
4. Tampered runtime code is still rejected.
5. Missing manifest is still rejected.

All five tests pass. The checker handles the project's current simple COPY syntax, not every feature of Docker/BuildKit. It does not execute apt, pip, downloads, or image export, and is not a full image-build test.

The 17 preflight and 18 runtime tests were also rerun: **40 offline tests passed in total**. The actual local entrypoint/service was rerun with official dummy-key fixtures and real Siteverify test validation: **9/9 integration checks passed** on build `05149ac1fc3b18b1`. See `LIVE_TEST_REPORT.md`.

Docker is unavailable here, so full image build, hosted deployment and production solving are still unverified. The supplied build log already establishes that the earlier browser-fetch/preflight steps completed on the user's builder; this correction addresses the subsequent explicit missing-file failure.

## Deploy this complete ZIP

1. Extract it and put its **contents at the deployment repository root**. Do not nest them one extra folder deep.
2. Replace the old files together, including the corrected `Dockerfile` and regenerated `BUILD_INFO.json`.
3. Perform a fresh image build/redeploy. Do not merely restart the old container.
4. Confirm the new release ID above in build/startup logs and `/health`.
5. Keep your API key in hosting secret/environment settings. Do not commit it or copy any real `.env` into the package.

`DEPLOY.md` contains full configuration details. No prior patch ZIP is required.
