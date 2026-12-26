"""Temporary registrations and systemd fixtures. No live system service commands."""
import argparse
import contextlib
import io
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent


class Installation(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.enroll = runpy.run_path(str(HERE / 'install.py'))['enroll']

    def test_alias_must_be_registered_on_this_machine(self):
        home = '/home/developer'
        cfg = {'hosts': {}}
        (self.root / 'projects.json').write_text(json.dumps({'app': {'workerHosts': ['dev']}}))
        self.enroll('dev', home, 'linux', self.root, cfg)
        self.assertEqual(cfg, {'hosts': {'dev': home}})
        with self.assertRaises(SystemExit):
            self.enroll('other', home, 'linux', self.root, cfg)
        with self.assertRaises(SystemExit):
            self.enroll('dev', '/home/../someone', 'linux', self.root, cfg)
        worker = self.root / 'Windows-Worker'
        worker.mkdir()
        (worker / 'local_slots.py').touch()
        (worker / 'hosts.json').write_text(json.dumps({'hosts': ['dev']}))
        with patch.dict(self.enroll.__globals__, ROOT=self.root / 'SSH-Queue-Wake'):
            cfg = {'hosts': {}}
            self.enroll('dev', home, 'win32', self.root, cfg)
            self.assertEqual(Path(cfg['worker']), worker)
            self.assertEqual(cfg['python'], sys.executable)
            with self.assertRaises(SystemExit):
                self.enroll('other', home, 'win32', self.root, cfg)

    def test_upgrade_only_the_original_service(self):
        enable = runpy.run_path(str(HERE.parent / 'Linux-Worker/install.py'))['enable_linux']
        unit = self.root / '.config/systemd/user/claude-check-worker.service'
        parser = argparse.ArgumentParser()
        with patch.object(Path, 'home', return_value=self.root), \
                patch.object(sys, 'executable', '/usr/bin/python3'), patch.object(subprocess, 'run') as run:
            enable(parser)
            generated = unit.read_bytes()
            self.assertIn(b'Restart=always\nRestartSec=30', generated)
            unit.write_bytes(generated.replace(b'Restart=always', b'Restart=on-failure'))
            enable(parser)
            self.assertEqual(unit.read_bytes(), generated)
            self.assertEqual(run.call_count, 4)
            custom = generated + b'\n# operator override\n'
            unit.write_bytes(custom)
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                enable(parser)
            self.assertEqual(unit.read_bytes(), custom)
            self.assertEqual(run.call_count, 4)


if __name__ == '__main__':
    unittest.main()
