#!/usr/bin/env python3
"""Source identity check, not authentication or a security-integrity guarantee."""
import argparse
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
MANIFEST = ROOT / 'BUILD_INFO.json'
LABEL = 'solver-runtime-v2'


def current_sources():
    names = ['Dockerfile', 'entrypoint.sh', 'requirements.txt', 'browser_preflight.py', 'release_info.py']
    paths = [ROOT / name for name in names] + sorted((ROOT / 'app').glob('*.py'))
    return {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in paths}


def make_info(sources):
    identity = hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()[:16]
    return {'schema': 1, 'release': LABEL, 'build_id': identity, 'sources': sources}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--write', action='store_true')
    group.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    try:
        current = make_info(current_sources())
        if args.write:
            MANIFEST.write_text(json.dumps(current, indent=2) + '\n')
        else:
            expected = json.loads(MANIFEST.read_text())
            if expected != current:
                raise ValueError('packaged and running source differ; rebuild/redeploy the complete archive')
        print(f"[release] {current['release']} build={current['build_id']} source verified", flush=True)
        return 0
    except (OSError, ValueError) as exc:
        print(f'[release] FATAL: {exc}', file=sys.stderr, flush=True)
        return 78


if __name__ == '__main__':
    raise SystemExit(main())
