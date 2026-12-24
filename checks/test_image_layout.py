"""Recreate this project's simple COPY layout and run its real verifier there.

This is NOT a Docker build. It detects missing source-manifest files in the
assembled /app tree without downloading browsers or needing a Docker daemon.
"""
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]


def assemble_copy_tree(source, destination, omit_dockerfile=False):
    for line in (source/'Dockerfile').read_text().splitlines():
        # Parse only single-line COPY instructions, not multiline RUN/ENV text.
        if not line.lstrip().upper().startswith('COPY '):
            continue
        words=shlex.split(line)
        if any(word.startswith('--') for word in words[1:]):
            raise ValueError('COPY flags require updating this layout test')
        target=words[-1]
        if target not in ('.','./','./app','./web'):
            raise ValueError('Unrecognised COPY target: '+target)
        for name in words[1:-1]:
            if omit_dockerfile and name=='Dockerfile':
                continue
            origin=source/name
            if origin.is_dir():
                shutil.copytree(origin,destination/target,dirs_exist_ok=True,
                                ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
            else:
                folder=destination/target
                folder.mkdir(parents=True,exist_ok=True)
                shutil.copy2(origin,folder/origin.name)


def verify(tree):
    return subprocess.run([sys.executable,'release_info.py','--verify'],
                          cwd=tree,capture_output=True,text=True,timeout=10)


class ImageLayoutTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.image=Path(self.temp.name)
        assemble_copy_tree(ROOT,self.image)

    def test_current_image_copy_layout_verifies(self):
        result=verify(self.image)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)

    def test_every_manifest_source_is_copied(self):
        manifest=json.loads((self.image/'BUILD_INFO.json').read_text())
        for relative in manifest['sources']:
            with self.subTest(path=relative):
                self.assertTrue((self.image/relative).is_file())

    def test_original_missing_dockerfile_failure_is_reproduced(self):
        (self.image/'Dockerfile').unlink()
        result=verify(self.image)
        self.assertEqual(result.returncode,78)
        self.assertIn('Dockerfile',result.stderr)
        self.assertIn('No such file',result.stderr)

    def test_modified_runtime_source_still_fails(self):
        file=self.image/'app/service.py'
        file.write_text(file.read_text()+'\n# modified fixture\n')
        result=verify(self.image)
        self.assertEqual(result.returncode,78)
        self.assertIn('source differ',result.stderr)

    def test_missing_manifest_still_fails(self):
        (self.image/'BUILD_INFO.json').unlink()
        self.assertEqual(verify(self.image).returncode,78)


if __name__=='__main__':
    unittest.main(verbosity=2)
