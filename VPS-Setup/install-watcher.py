"""Shared by the full Guard installation and the watcher-only SSH update."""
import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path


def install_watcher(watcher, source, put, *, updating=False):
    # Guard can run before the first Node installation. A live update cannot.
    local = watcher.with_name('node')
    node = str(local) if local.is_file() else shutil.which('node')
    if node:
        subprocess.run([node, '--input-type=module', '--check'], input=source.encode(),
                       check=True, timeout=20)
    elif updating or (watcher.is_file() and watcher.read_text() != source):
        raise SystemExit('Install Node before updating an existing watcher.')
    put(watcher, source, 0o700)
    if node:
        digest = hashlib.sha256(source.encode()).hexdigest()
        put(watcher.with_name(watcher.name + '.reload'), digest + '\n', 0o600)


def update_installed_watcher(source):
    """Refresh only an existing user-owned managed installation."""
    watcher = Path.home() / '.local/bin/watch-github.mjs'
    folder = watcher.parent
    if not os.getuid() or folder.resolve() != folder or not folder.is_dir():
        raise SystemExit('Use the existing non-root development login.')
    for path in (folder, watcher, watcher.with_name(watcher.name + '.reload')):
        if path.is_symlink() or (path.exists() and
                (path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o022 or
                 (path != folder and not path.is_file()))):
            raise SystemExit('Review the watcher installation permissions.')
    signature = '#!/usr/bin/env node\n// Claude development guard. One-shot GitHub watcher'
    if not watcher.is_file() or not watcher.read_text().startswith(signature) or not source.startswith(signature):
        raise SystemExit('Expected an existing managed GitHub watcher.')

    def replace(path, text, mode):
        if path.exists() and path.read_bytes() == text.encode():
            return
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
            tmp = Path(f.name)
            try:
                f.write(text.encode())
                f.flush()
                os.fchmod(f.fileno(), mode)
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)

    install_watcher(watcher, source, replace, updating=True)
    print('Managed watcher installed:', hashlib.sha256(source.encode()).hexdigest()[:12])
