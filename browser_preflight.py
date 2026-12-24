#!/usr/bin/env python3
"""Packaging checks only: no browser launch, app import, or solve requests."""
from __future__ import annotations

import argparse
from importlib import metadata
import json
import os
from pathlib import Path
import sys
from typing import Callable


class BrowserPreflightError(RuntimeError):
    """The installed browser or its build manifest is unusable."""


def resolve_installed_browser() -> Path:
    """Resolve an existing installation, explicitly disabling missing-browser fetch."""
    try:
        from camoufox.pkgman import camoufox_path, launch_path
    except ImportError as exc:
        raise BrowserPreflightError(
            "Camoufox Python package or one of its dependencies is missing. "
            "Install the project's pinned requirements during image build."
        ) from exc
    try:
        directory = camoufox_path(download_if_missing=False)
        return Path(launch_path(browser_path=directory))
    except Exception as exc:
        # The exception type is useful without dumping arbitrary dependency messages.
        raise BrowserPreflightError(
            f"Camoufox browser resolution failed ({type(exc).__name__}). "
            "The Python package alone is not the browser. Rebuild with "
            "`python -m camoufox fetch` using the same XDG_CACHE_HOME as runtime; "
            "then verify the installed executable. Also check for cache-hiding volumes."
        ) from exc


def installed_versions() -> dict[str, str]:
    result = {}
    for package in ("camoufox", "playwright", "fpgen"):
        try:
            result[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            result[package] = "not-installed"
    return result


def inspect_installation(
    resolver: Callable[[], Path] | None = None,
    versions: dict[str, str] | None = None,
) -> dict:
    executable = Path((resolver or resolve_installed_browser)()).resolve()
    if not executable.is_file():
        raise BrowserPreflightError(f"Browser executable is not a file: {executable}")
    if executable.stat().st_size == 0:
        raise BrowserPreflightError(f"Browser executable is empty: {executable}")
    if not os.access(executable, os.X_OK):
        raise BrowserPreflightError(f"Browser executable is not executable: {executable}")
    return {
        "schema": 1,
        "executable": str(executable),
        "executable_size": executable.stat().st_size,
        "packages": installed_versions() if versions is None else versions,
    }


def check_manifest(current: dict, manifest_path: Path) -> None:
    try:
        expected = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BrowserPreflightError(
            f"Build manifest missing/unreadable/invalid: {manifest_path}. Rebuild the image."
        ) from exc
    if not isinstance(expected, dict) or expected.get("schema") != 1:
        raise BrowserPreflightError("Unsupported browser build manifest. Rebuild the image.")
    for key in ("executable", "executable_size", "packages"):
        if expected.get(key) != current[key]:
            raise BrowserPreflightError(
                f"Browser build/runtime mismatch in '{key}'. "
                "Do not upgrade pip packages at startup or hide the image browser cache "
                "with a volume; rebuild dependencies and browser together."
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-build", help="Require the exact content-qualified browser directory")
    parser.add_argument("--write-manifest", type=Path, help="Build-time: save verified installation metadata")
    parser.add_argument("--manifest", type=Path, default=os.environ.get("BROWSER_MANIFEST") or None,
                        help="Runtime: require a matching build manifest")
    args = parser.parse_args(argv)
    try:
        current = inspect_installation()
        if args.expected_build:
            expected_directory = args.expected_build.rsplit("/", 1)[-1]
            if Path(current["executable"]).parent.name != expected_directory:
                raise BrowserPreflightError(
                    "Installed browser does not match the requested asset. "
                    "The fetch/set command may have returned success without installing it."
                )
        if args.write_manifest:
            args.write_manifest.parent.mkdir(parents=True, exist_ok=True)
            args.write_manifest.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
        elif args.manifest:
            check_manifest(current, Path(args.manifest))
        print("[preflight] browser installation OK: " + json.dumps(current), flush=True)
        return 0
    except (BrowserPreflightError, OSError) as exc:
        print(f"[preflight] FATAL: {exc}", file=sys.stderr, flush=True)
        return 78


if __name__ == "__main__":
    raise SystemExit(main())
