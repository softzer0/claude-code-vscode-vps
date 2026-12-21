#!/usr/bin/python3 -IS
"""Claude development guard. Private Linux bridges for opt-in Node MCP factories."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time

HOST = Path(__file__).with_name('claude-mcp-host.mjs')
# These values belong to Claude, never to the pooled process or its child tools.
SESSION_KEYS = {
    'CLAUDE_CODE_MESSAGING_SOCKET', 'CLAUDE_CODE_MESSAGING_TOKEN', 'CLAUDE_CODE_SESSION_ID',
    'CLAUDE_CODE_CHILD_NOTES_DIR', 'CLAUDE_CODE_LAUNCHED_BY_SESSION_IDS',
    'VSCODE_L10N_BUNDLE_LOCATION', 'INVOCATION_ID', 'SYSTEMD_EXEC_PID', 'NOTIFY_SOCKET',
}


def private_dir(root):
    for folder in (root, root / 'claude-mcp'):
        if folder != root:
            folder.mkdir(mode=0o700, exist_ok=True)
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Unsafe runtime directory')
    return folder


def identity(folder, command, env):
    info = os.stat('.')
    key = [command, env, os.getcwd(), info.st_dev, info.st_ino, os.getgroups(),
           hashlib.sha256(HOST.read_bytes()).hexdigest()]
    digest = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
    return folder / digest[:40]


def scope():
    group = Path(Path('/proc/self/cgroup').read_text().strip().removeprefix('0::'))
    name = group.parent.name
    if (group.parent.parent.name != f'user@{os.getuid()}.service' or
            not re.fullmatch(r'[a-z][a-z0-9]*dev\.slice', name)):
        raise ValueError('Outside guarded Claude scope')
    return ['/usr/bin/systemd-run', '--user', '--scope', '--quiet', '--collect',
            '--expand-environment=no', '--slice=' + name, '--']


def dial(address):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(1)
        sock.connect(str(address))
        sock.settimeout(None)
        return sock
    except BaseException:
        sock.close()
        raise


START_TIMEOUT = 8
MIB = 1024 * 1024


class Deferred(OSError):
    """Skip an optional server without stalling the interactive client."""


def check_room(starting, group=None, meminfo=Path('/proc/meminfo')):
    # Scope() has verified the enclosing user slice. Its soft cap can stall
    # every conversation long before the host runs out of memory.
    if group is None:
        relative = Path(Path('/proc/self/cgroup').read_text().strip().removeprefix('0::'))
        group = Path('/sys/fs/cgroup') / relative.parent.relative_to('/')
    used = int((group / 'memory.current').read_text())
    bounds = [(group / name).read_text().strip() for name in ('memory.high', 'memory.max')]
    free = min([int(n) for n in bounds if n.isdigit()] or [1 << 62]) - used
    available = next((int(row.split()[1]) // 1024 for row in meminfo.read_text().splitlines()
                      if row.startswith('MemAvailable:')), 0)
    psi = (group / 'memory.pressure').read_text().splitlines()[0]
    stalls = float(dict(pair.split('=') for pair in psi.split()[1:])['avg10'])
    # Allow for the Node import and the Claude process still initializing.
    if free < (320 if starting else 96) * MIB or available < (512 if starting else 384) or stalls >= 5:
        raise Deferred('Insufficient memory headroom')


def launch(command, address, env, deadline):
    # No client can attach before the first dial because the per-key lock is
    # held. Reap only the process we just started if it never becomes ready.
    check_room(True)
    if time.monotonic() >= deadline:
        raise TimeoutError
    proc = subprocess.Popen(command, env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    attached = False
    try:
        check_at = 0
        while proc.poll() is None and time.monotonic() < deadline:
            if time.monotonic() >= check_at:
                check_room(False)
                check_at = time.monotonic() + 0.2
            try:
                client = dial(address)
            except (FileNotFoundError, ConnectionRefusedError):
                time.sleep(0.05)
                continue
            attached = True
            return client
        raise OSError('MCP host unavailable')
    finally:
        if not attached and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=1)


def connect(args):
    # Only the operator-specified module is eligible. Never infer compatibility.
    node = Path(shutil.which('node') or '').resolve(strict=True)
    entry = Path(args.command[1]).resolve(strict=True)
    if not node.is_file() or not entry.is_file():
        raise ValueError('Missing Node or entry')
    folder = private_dir(Path('/run/user') / str(os.getuid()))
    env = {k: v for k, v in os.environ.items() if k not in SESSION_KEYS}
    prefix = scope()
    options = [str(entry), args.sha256, args.version, args.factory, args.footer]
    key = identity(folder, [prefix, str(node), options, args.command, entry.stat().st_mtime_ns], env)
    address = key.with_suffix('.sock')
    # Existing clients can always reuse a running host. Serialize new imports
    # across profiles so two different servers cannot spend the same headroom.
    with key.with_suffix('.lock').open('a') as lock:
        deadline = time.monotonic() + START_TIMEOUT
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError
                time.sleep(0.05)
        try:
            return dial(address)
        except FileNotFoundError:
            pass
        except ConnectionRefusedError:
            if not stat.S_ISSOCK(address.lstat().st_mode):
                raise
            address.unlink()
        # A separate scope survives the first client's exit, inside the same cap.
        with (folder / '.launch').open('a') as admission:
            while True:
                try:
                    fcntl.flock(admission, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError
                    time.sleep(0.05)
            command = prefix + [str(node), '--optimize-for-size', str(HOST), str(address), *options]
            return launch(command, address, env, deadline)


def bridge(sock):
    def upload():
        try:
            while data := os.read(0, 65536):
                sock.sendall(data)
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            sock.close()

    threading.Thread(target=upload, daemon=True).start()
    try:
        while data := sock.recv(65536):
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
    except (BrokenPipeError, ConnectionResetError):
        pass


def configure(home, profiles, restore=False):
    """Match only a reviewed plugin cache entry and its exact original command."""
    import tempfile

    cache = home / '.claude/plugins/cache'
    bridge = str(home / '.local/bin/claude-mcp-pool')
    for profile in profiles:
        parts = profile['plugin'].split('/')
        if len(parts) != 3 or not all(re.fullmatch(r'[\w@][\w.@+-]*', p) for p in parts):
            raise ValueError('Expected marketplace/plugin/version')
        directory = cache.joinpath(*parts)
        path = directory / '.mcp.json'
        if not path.exists():
            print('Pinned MCP plugin absent. Skipping.')
            continue
        module = profile['module']
        entry = directory / module
        if (not module or not entry.is_relative_to(directory) or '..' in entry.parts
                or Path(module).is_absolute() or entry.resolve() != entry or path.resolve() != path
                or path.stat().st_uid != os.getuid()):
            raise ValueError('Unsafe plugin path')
        original = path.read_bytes()
        config = json.loads(original)
        server = config['mcpServers'][profile['server']]
        plain = {'command': 'node', 'args': ['${CLAUDE_PLUGIN_ROOT}/' + module, *profile.get('args', [])]}
        pooled = {'command': bridge, 'args': [
            '--sha256', profile['sha256'], '--version', profile['version'],
            '--factory', profile['factory'], '--footer', profile.get('footer', ''),
            '--', 'node', *plain['args']]}
        if server not in (plain, pooled):
            raise ValueError('MCP launch configuration has independent changes')
        if not restore and checksum(entry) != profile['sha256']:
            raise ValueError('MCP module changed. Review before enabling pooling.')
        desired = plain if restore else pooled
        if server == desired:
            print('MCP configuration already current.')
            continue
        config['mcpServers'][profile['server']] = desired
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
            tmp.write((json.dumps(config, indent=2) + '\n').encode())
        try:
            if path.read_bytes() != original:
                raise ValueError('Concurrent MCP configuration update')
            os.replace(tmp.name, path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
        print('Restored private MCP startup.' if restore else 'Enabled pinned MCP pooling.')


def checksum(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as entry:
        while chunk := entry.read(131072):
            digest.update(chunk)
    return digest.hexdigest()


def main():
    if sys.argv[1:] in (['--configure'], ['--restore']):
        configure(Path.home(), json.load(sys.stdin), sys.argv[1] == '--restore')
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sha256', required=True)
    parser.add_argument('--version', required=True)
    parser.add_argument('--factory', required=True)
    parser.add_argument('--footer', default='')
    parser.add_argument('command', nargs='+')
    args = parser.parse_args()
    if len(args.command) < 2 or args.command[0] != 'node':
        parser.error('Expected -- node ENTRY [ARGS...]')
    if checksum(args.command[1]) != args.sha256:
        parser.error('MCP module changed. Review the new build or restore the original configuration.')
    def cancelled(signum, frame):
        raise SystemExit(128 + signum)

    # Let launch() clean up on cancellation. Never start a second private
    # runtime after a slow, failed or refused shared launch.
    signal.signal(signal.SIGTERM, cancelled)
    signal.signal(signal.SIGHUP, cancelled)
    try:
        sock = connect(args)
    except Deferred:
        raise SystemExit('MCP deferred for memory pressure. Reconnect when memory is available.') from None
    except (ValueError, OSError, IndexError, subprocess.TimeoutExpired):
        raise SystemExit('MCP host unavailable. Check the managed configuration before reconnecting.') from None
    with sock:
        bridge(sock)


if __name__ == '__main__':
    main()
