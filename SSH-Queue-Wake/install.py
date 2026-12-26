"""Enroll a registered SSH alias in the local VS Code queue watcher."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
ARCHIVE = 'ssh-queue-wake-0.1.0.vsix'


def enroll(alias, home, platform, base, config):
    if not re.fullmatch(r'/(?:[A-Za-z0-9_-][A-Za-z0-9_.-]*/)*[A-Za-z0-9_-][A-Za-z0-9_.-]*', home):
        raise SystemExit('Use an absolute remote home directory without dot segments.')
    if platform == 'win32':
        worker = ROOT.parent / 'Windows-Worker'
        if not (worker / 'local_slots.py').is_file() or not (worker / 'hosts.json').is_file():
            raise SystemExit('Run from the installed worker checkout after Windows setup.')
        if alias not in json.loads((worker / 'hosts.json').read_bytes())['hosts']:
            raise SystemExit('Register this alias on the Windows worker first.')
        if config['hosts'] and Path(config['worker']) != worker:
            raise SystemExit('Existing aliases belong to a different worker installation.')
        config.update(worker=str(worker), python=sys.executable)
    elif platform == 'linux':
        projects = base / 'projects.json'
        if not projects.is_file() or not any(alias in item.get('workerHosts', [])
                for item in json.loads(projects.read_bytes()).values()):
            raise SystemExit('Register this alias with Setup-Unix.sh under the worker account first.')
    else:
        raise SystemExit('SSH wake supports Windows and Linux worker desktops.')
    config['hosts'][alias] = home


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('alias', help='Existing OpenSSH alias registered on this worker')
    parser.add_argument('--home', default='/home/claudedev', help='Absolute home on the queue host')
    parser.add_argument('--remove', action='store_true', help='Stop watching this alias')
    args = parser.parse_args()
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,80}', args.alias) or args.alias == 'local':
        parser.error('Expected a registered SSH alias.')
    base = Path.home() / '.local/share/claude-worker'
    path = base / 'ssh-wake.json'
    if path.resolve() != path or path.is_symlink():
        raise SystemExit('Unexpected registration path.')
    cfg = json.loads(path.read_bytes()) if path.exists() else {'hosts': {}}
    if args.remove:
        cfg['hosts'].pop(args.alias, None)
    else:
        enroll(args.alias, args.home, sys.platform, base, cfg)
        archive = ROOT / ARCHIVE
        if (ROOT / 'SHA256SUMS.txt').read_text().split() != [hashlib.sha256(archive.read_bytes()).hexdigest(), ARCHIVE]:
            raise SystemExit('SSH Queue Wake package checksum mismatch.')
        code = shutil.which('code.cmd' if sys.platform == 'win32' else 'code')
        if not code:
            raise SystemExit('Install the VS Code command line on the worker desktop.')
        subprocess.run([code, '--install-extension', str(archive), '--force'], check=True, cwd=ROOT)
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=base, delete=False) as out:
        out.write(json.dumps(cfg, indent=2).encode())
    os.replace(out.name, path)
    print('Registration updated. The next trusted VS Code Remote SSH window will use it.')


if __name__ == '__main__':
    main()
