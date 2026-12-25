"""Keep disposable test data off host bind mounts, without evaluating shell or project code."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import time
from contextlib import contextmanager


PREFIX = re.compile(
    r'^(?:[ \t]*#[^\n]*\n)*[ \t]*(?:MSYS_NO_PATHCONV=1[ \t]+)?'
    r'docker(?:\.exe)?[ \t]+(?:--context[= ]desktop-linux[ \t]+)?run[ \t]+')
FLAGS = {'--rm', '--init', '-i', '-t', '-it', '-ti', '--interactive', '--tty'}
VALUES = {'-v', '--volume', '--mount', '--workdir', '-w', '-e', '--env', '-u', '--user',
          '--name', '--cpus', '-m', '--memory', '--memory-swap', '--network', '--entrypoint',
          '--cap-drop', '--security-opt', '--pids-limit', '--platform', '--pull', '--label',
          '--shm-size', '--add-host', '--network-alias', '-p', '--publish'}


def php_cache(root):
    """Parse only a plain, relative PHPStan cache directory. Never load NEON includes."""
    if root.resolve() != root or not root.is_dir():
        return
    for filename in ('phpstan.neon', 'phpstan.neon.dist', 'phpstan.dist.neon'):
        config = root / filename
        if not config.exists():
            continue
        if config.resolve() != config or not config.is_file() or config.stat().st_size > 131072:
            return
        text = config.read_text(encoding='utf-8-sig')
        values = re.findall(r'(?m)^[ \t]+tmpDir:[ \t]*([^#\r\n]+)', text)
        if len(values) != 1:
            return
        rel = values[0].strip().strip('\'"')
        if not re.fullmatch(r'(?:[a-zA-Z0-9_-]+/){0,5}\.?phpstan(?:-cache)?', rel):
            return
        if not any(k in rel.lower().split('/') for k in ('cache', 'tmp', 'temp')) and not rel.endswith('-cache'):
            return
        target = root / rel
        if target.resolve() != target or (target.exists() and not target.is_dir()):
            return
        return rel


def options(tail):
    # Only parse the literal option prefix. Never reinterpret the payload after the image.
    tokens = iter(shlex.shlex(tail.replace('\\', '/'), posix=True))
    tokens.whitespace_split = True
    tokens.commenters = ''
    mounts, env, user, workdir = {}, set(), '', None
    remove = False
    for word in tokens:
        if word in FLAGS:
            remove |= word == '--rm'
            continue
        if not word.startswith('-'):
            if not remove or not re.fullmatch(r'[\w./:@-]+', word, re.ASCII):
                raise ValueError('Not a literal disposable container')
            return mounts, env, user, word, workdir, tokens.instream.read().strip()
        key, sep, value = word.partition('=')
        if key not in VALUES:
            raise ValueError('Unknown option')
        if not sep:
            value = next(tokens, '')
        if not value or re.search(r'[$\x60;&|<>\n]', value):
            raise ValueError('Dynamic option')
        if key in ('-e', '--env'):
            env.add(value.split('=', 1)[0])
        elif key in ('-u', '--user'):
            user = value
        elif key in ('-w', '--workdir') and workdir is not False:
            workdir = value.rstrip('/')
        elif key == '--entrypoint':
            workdir = False
        elif key in ('-v', '--volume', '--mount'):
            if key == '--mount':
                parts = dict(part.partition('=')[::2] for part in value.split(','))
                dst = parts.get('dst') or parts.get('target') or parts.get('destination')
                src = (parts.get('src') or parts.get('source')) if parts.get('type') == 'bind' else None
                if 'readonly' in parts or 'ro' in parts:
                    src = None
            else:
                match = re.fullmatch(r'(?:(.+):)?(/[^:]+)(?::[^:]+)?', value)
                if not match:
                    raise ValueError('Unsupported mount')
                src, dst = match.groups()
                if 'ro' in value.rsplit(':', 1)[-1].split(','):
                    src = None
            if (not dst or not dst.startswith('/') or set(dst.split('/')) & {'..', '.'}
                    or '//' in dst or dst.rstrip('/') in mounts):
                raise ValueError('Unclear destination')
            mounts[dst.rstrip('/')] = src
    raise ValueError('No image')


CACHE_LABEL = 'dev.claude.framework-cache'
CACHE_AGE = 14 * 86400
JS = ('package.json', 'package-lock.json', 'pnpm-lock.yaml', 'yarn.lock', 'bun.lock')
PY = ('pyproject.toml', 'requirements.txt', 'requirements-dev.txt', 'uv.lock', 'poetry.lock',
      'Pipfile.lock', 'setup.cfg')
# Only narrow disposable directories. Never mount an entire dependency or output tree.
TOOLS = {
    'next': ('.next/cache', JS, None, 'distDir'),
    'vite': ('node_modules/.vite', JS, None, 'cacheDir'),
    'turbo': ('.turbo/cache', JS, 'TURBO_CACHE_DIR', 'cacheDir'),
    'pytest': ('.pytest_cache', PY + ('pytest.ini', '.pytest.ini', 'tox.ini'), 'PYTEST_ADDOPTS', 'cache_dir'),
    'ruff': ('.ruff_cache', PY + ('.ruff.toml', 'ruff.toml'), 'RUFF_CACHE_DIR', 'cache-dir'),
    'mypy': ('.mypy_cache', PY + ('mypy.ini', '.mypy.ini'), 'MYPY_CACHE_DIR', 'cache_dir'),
}


def project_file(root, name, limit=262144):
    path = root / name
    if path.is_symlink() or path.resolve() != path:
        raise ValueError('Redirected project file')
    if not path.exists():
        return b''
    if not path.is_file() or path.stat().st_size > limit:
        raise ValueError('Unsupported project file')
    return path.read_bytes()


def invocation(payload, root):
    """Resolve one literal invocation or one package script without running it."""
    for depth in range(3):
        if not payload or re.search(r'[$\x60;&|<>\n]', payload):
            return None
        args = shlex.split(payload)
        if not args:
            return None
        if depth == 0 and len(args) == 3 and args[0] in ('sh', 'bash', '/bin/sh', '/bin/bash') and args[1] in ('-c', '-ec'):
            payload = args[2]
            continue
        if args[0] in ('npm', 'pnpm', 'yarn', 'bun') and len(args) >= 3 and args[1] == 'run':
            manifest = json.loads(project_file(root, 'package.json'))
            scripts = manifest.get('scripts') if isinstance(manifest, dict) else None
            script = scripts.get(args[2]) if isinstance(scripts, dict) else None
            if not isinstance(script, str):
                return None
            payload = script + ' ' + shlex.join(args[3:])
            continue
        if args[:2] in (['python', '-m'], ['python3', '-m'], ['pnpm', 'exec'], ['uv', 'run']):
            args = args[2:]
        elif args[0] in ('npx', 'pnpm', 'yarn', 'bunx'):
            args = args[1:]
        if not args or any(a.startswith(('--cache', '--no-cache', '--config', '--root', '--cwd',
                '--dir', '--outDir', '--option', '--override-ini', '--distDir', '-o', '-c')) for a in args[1:]):
            return None
        return args[0].removeprefix('./').removeprefix('node_modules/.bin/')


def framework(root, payload, env):
    tool = invocation(payload, root)
    if tool not in TOOLS:
        return
    rel, files, override, key = TOOLS[tool]
    if override in env:
        return
    if tool in ('next', 'vite'):
        files += tuple(tool + '.config.' + ext for ext in ('ts', 'js', 'mjs', 'mts', 'cjs', 'cts'))
    elif tool == 'turbo':
        files += ('turbo.json', 'turbo.jsonc')
    if tool in ('next', 'vite', 'turbo') and not (root / 'package.json').is_file():
        return
    for name in files:
        if name.endswith(('.ini', '.toml', '.cfg', '.jsonc')) or '.config.' in name or name == 'turbo.json':
            if key.encode() in project_file(root, name):
                return
    return tool, rel, files


@contextmanager
def registry_lock(folder):
    """Serialize receipt updates with the final stale check and non-forced removal."""
    path = folder / 'registry.lock'
    if folder.resolve() != folder or path.is_symlink() or path.resolve() != path:
        raise ValueError('Redirected cache registry')
    with path.open('a+b') as f:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def receipt(path):
    if path.is_symlink() or path.resolve() != path or not path.is_file() or path.stat().st_size != 32:
        raise ValueError('Invalid cache receipt')
    token = path.read_text(encoding='ascii')
    if not re.fullmatch('[0-9a-f]{32}', token):
        raise ValueError('Invalid cache token')
    return 'check-' + path.name.split('-', 1)[0] + '-' + token[:24], token


def cache_mount(state, root, image, target, tool, rel, files):
    scope = hashlib.sha256('\0'.join([os.path.normcase(str(root)), tool, rel, image]).encode())
    for name in files:
        content = project_file(root, name, 8 * 1024 * 1024)
        if content:
            scope.update(name.encode() + hashlib.sha256(content).digest())
    folder = state / 'framework-caches'
    folder.mkdir(exist_ok=True)
    path = folder / (tool + '-' + scope.hexdigest() + '.use')
    with registry_lock(folder):
        if not path.exists():
            with path.open('x', encoding='ascii') as f:
                f.write(secrets.token_hex(16))
        name, token = receipt(path)
        path.touch()
    return ('--mount=type=volume,src=' + name + ',dst=' + target +
            ',volume-nocopy,volume-label=' + CACHE_LABEL + '=' + token)


def prune_caches(state, dc):
    """Only collect expired, locally registered, matching Docker volumes. Never force."""
    folder = state / 'framework-caches'
    if not folder.is_dir() or folder.resolve() != folder:
        return 0
    cutoff = time.time() - CACHE_AGE
    stale = []
    for path in folder.glob('*.use'):
        if not re.fullmatch(r'[a-z]+-[0-9a-f]{64}\.use', path.name) or path.name.split('-')[0] not in (*TOOLS, 'phpstan'):
            continue
        try:
            stamp = path.lstat().st_mtime
            if stamp < cutoff:
                stale.append((stamp, path, receipt(path)))
        except (OSError, ValueError):
            continue
    if not stale:
        return 0
    names = set(dc('volume', 'ls', '--format', '{{.Name}}', timeout=6).splitlines())
    removed = 0
    # Bound Docker calls per sweep without letting a few mismatched labels
    # permanently starve later candidates.
    if len(stale) > 8:
        stale = secrets.SystemRandom().sample(stale, 8)
    for stamp, path, (name, token) in stale:
        try:
            in_use = False
            if name in names:
                info = json.loads(dc('volume', 'inspect', '--format', '{{json .}}', name, timeout=6))
                if (not isinstance(info, dict) or info.get('Name') != name or info.get('Driver') != 'local'
                        or info.get('Options') or not isinstance(info.get('Labels'), dict)
                        or info['Labels'].get(CACHE_LABEL) != token):
                    continue
                in_use = dc('ps', '-aq', '--filter', 'volume=' + name, timeout=6)
            with registry_lock(folder):
                if receipt(path) != (name, token) or path.stat().st_mtime != stamp:
                    continue
                if in_use:
                    path.touch()
                    continue
                if name in names:
                    if dc('volume', 'rm', name, timeout=6) != name:
                        continue
                    removed += 1
                path.unlink()
        except (ValueError, OSError, subprocess.SubprocessError):
            continue
    return removed


def docker_command(command, temp_keys=(), *, state=None):
    """Augment a single direct docker run, retaining its exact original arguments."""
    head = PREFIX.match(command)
    if not head or re.search(r'\bDOCKER_(?:HOST|CONTEXT)\b', command):
        return command
    tail = command[head.end():]
    try:
        mounts, env, user, image, workdir, payload = options(tail)
        if not mounts or '' in mounts:
            return command
        additions = []
        for dst, src in mounts.items():
            if not src or not re.fullmatch(r'(?:[A-Za-z]:/|/(?!/))[^:\n]+', src):
                continue
            if not re.fullmatch(r'(/[\w.-]+)+', dst, re.ASCII) or '/.' in dst:
                continue
            if os.name == 'nt':
                src = re.sub(r'^/([A-Za-z])/', r'\1:/', src)
                if not re.match(r'^[A-Za-z]:/', src):
                    continue
            root = Path(src)
            if not root.is_absolute() or root.parent == root or '..' in root.parts:
                continue
            if (state is None or user.split(':')[0] not in ('', '0', 'root')
                    or root.resolve() != root or not root.is_dir()
                    or os.environ.get('DOCKER_HOST') or os.environ.get('DOCKER_CONTEXT') not in (None, '', 'desktop-linux')):
                continue
            spec = framework(root, payload, env) if workdir == dst else None
            if not spec:
                rel = php_cache(root)
                if not rel:
                    continue
                spec = 'phpstan', rel, ('composer.json', 'composer.lock')
            tool, rel, files = spec
            path = root / rel
            if path.resolve() != path or path.is_symlink() or (path.exists() and not path.is_dir()):
                continue
            if any(p.is_symlink() or (p.exists() and not p.is_dir()) for p in path.parents if root in p.parents):
                continue
            target = dst + '/' + rel
            if any(m != dst and (target == m or target.startswith(m + '/') or m.startswith(target + '/'))
                   for m in mounts):
                continue
            additions.append(cache_mount(state, root, image, target, tool, rel, files))
        # Keep explicit -e values and custom /tmp mounts intact.
        if not any(m == '/tmp' or m.startswith('/tmp/') for m in mounts):
            if re.search(r'(?<![\w-])(?:node|nodejs|npm|npx|pnpm|vitest|jest|yarn|bun)(?=[:\s/]|$)', tail):
                keys = ['TMPDIR', 'TEMP', 'TMP'] + [k for k in temp_keys if re.fullmatch('[A-Z][A-Z0-9_]*_TEST_TMP', k)]
                additions.extend('--env=' + k + '=/tmp' for k in keys if k not in env)
        if additions:
            return command[:head.end()] + ' '.join(shlex.quote(x) for x in additions) + ' ' + tail
    except (ValueError, OSError, RuntimeError):
        pass
    return command


def node_scratch(source, args):
    """Run one self-contained bundle in a disposable Linux container, with no host mounts."""
    path = Path(source)
    if path.suffix not in ('.js', '.cjs', '.mjs') or not path.is_file() or path.stat().st_size > 67108864:
        raise SystemExit('Expected one JavaScript bundle up to 64 MiB.')
    cli = ['docker.exe', '--context', 'desktop-linux'] if os.name == 'nt' else ['docker']
    name = 'check' + path.suffix
    with path.open('rb') as stream:
        return subprocess.run(cli + ['run', '--rm', '-i', '--init', '--pull=never', '--network=none',
            '--user=1000:1000', '--cap-drop=ALL', '--security-opt=no-new-privileges', '--cpus=1',
            '--memory=2g', '--memory-swap=2g', '--pids-limit=128', '-w', '/tmp', '-e', 'HOME=/tmp',
            '-e', 'TMPDIR=/tmp', '-e', 'TMP=/tmp', '-e', 'TEMP=/tmp', 'node:24-bookworm',
            'sh', '-ec', 'cat > "$0" && exec node "$0" "$@"', name, *args], stdin=stream).returncode


if __name__ == '__main__':
    if len(sys.argv) < 3 or sys.argv[1] != 'node':
        raise SystemExit('Usage: check_storage.py node FILE [ARG ...]')
    sys.exit(node_scratch(sys.argv[2], sys.argv[3:]))
