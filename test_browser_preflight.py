"""Offline packaging tests. Fixtures are not real browsers; no solve endpoints called."""
from __future__ import annotations
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'browser_preflight.py'
spec = importlib.util.spec_from_file_location('browser_preflight', SCRIPT)
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.binary = self.root / 'browser-fixture'
        self.binary.write_text('#!/bin/sh\nexit 0\n')
        self.binary.chmod(0o755)
        self.versions = {'camoufox': 'test', 'playwright': 'test', 'fpgen': 'test'}
        self.manifest = self.root / 'manifest.json'

    def inspect(self):
        return preflight.inspect_installation(lambda: self.binary, self.versions)

    def test_valid_file(self):
        self.assertEqual(self.inspect()['executable'], str(self.binary.resolve()))

    def test_missing_binary(self):
        self.binary.unlink()
        with self.assertRaises(preflight.BrowserPreflightError): self.inspect()

    def test_directory_is_not_binary(self):
        self.binary.unlink(); self.binary.mkdir()
        with self.assertRaises(preflight.BrowserPreflightError): self.inspect()

    def test_empty_binary(self):
        self.binary.write_bytes(b'')
        with self.assertRaises(preflight.BrowserPreflightError): self.inspect()

    def test_non_executable_binary(self):
        self.binary.chmod(0o644)
        with self.assertRaises(preflight.BrowserPreflightError): self.inspect()

    def test_good_manifest(self):
        current = self.inspect()
        self.manifest.write_text(json.dumps(current))
        preflight.check_manifest(current, self.manifest)

    def test_missing_manifest(self):
        with self.assertRaises(preflight.BrowserPreflightError):
            preflight.check_manifest(self.inspect(), self.manifest)

    def test_invalid_json(self):
        self.manifest.write_text('{broken')
        with self.assertRaises(preflight.BrowserPreflightError):
            preflight.check_manifest(self.inspect(), self.manifest)

    def test_non_object_manifest(self):
        self.manifest.write_text('[]')
        with self.assertRaises(preflight.BrowserPreflightError):
            preflight.check_manifest(self.inspect(), self.manifest)

    def test_package_drift(self):
        current = self.inspect()
        expected = dict(current, packages={'camoufox': 'different'})
        self.manifest.write_text(json.dumps(expected))
        with self.assertRaisesRegex(preflight.BrowserPreflightError, 'packages'):
            preflight.check_manifest(current, self.manifest)

    def test_binary_size_drift(self):
        expected = self.inspect()
        self.manifest.write_text(json.dumps(expected))
        self.binary.write_text('#!/bin/sh\necho changed\n')
        with self.assertRaisesRegex(preflight.BrowserPreflightError, 'executable_size'):
            preflight.check_manifest(self.inspect(), self.manifest)

    def test_runtime_path_drift(self):
        current = self.inspect()
        self.manifest.write_text(json.dumps(dict(current, executable='/other/path')))
        with self.assertRaisesRegex(preflight.BrowserPreflightError, 'executable'):
            preflight.check_manifest(current, self.manifest)

    def test_resolver_disables_download(self):
        calls = []
        package = types.ModuleType('camoufox'); package.__path__ = []
        pkgman = types.ModuleType('camoufox.pkgman')
        def directory(*, download_if_missing):
            calls.append(download_if_missing)
            return self.root
        pkgman.camoufox_path = directory
        pkgman.launch_path = lambda *, browser_path: str(self.binary)
        with patch.dict(sys.modules, {'camoufox': package, 'camoufox.pkgman': pkgman}):
            self.assertEqual(preflight.resolve_installed_browser(), self.binary)
        self.assertEqual(calls, [False])

    def test_cli_failure_code(self):
        with patch.object(preflight, 'inspect_installation', side_effect=preflight.BrowserPreflightError('missing')):
            self.assertEqual(preflight.main([]), 78)

    def test_wrong_expected_build(self):
        current = self.inspect()
        with patch.object(preflight, 'inspect_installation', return_value=current):
            self.assertEqual(preflight.main(['--expected-build', 'official/stable/not-the-installed-build']), 78)

    def test_matching_expected_build(self):
        current = self.inspect()
        specifier = 'official/stable/' + self.binary.parent.name
        with patch.object(preflight, 'inspect_installation', return_value=current):
            self.assertEqual(preflight.main(['--expected-build', specifier]), 0)

    def test_manifest_round_trip_via_cli(self):
        current = self.inspect()
        with patch.object(preflight, 'inspect_installation', return_value=current):
            self.assertEqual(preflight.main(['--write-manifest', str(self.manifest)]), 0)
            self.assertEqual(preflight.main(['--manifest', str(self.manifest)]), 0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
