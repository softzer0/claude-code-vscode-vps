"""Keep disposable test data off host bind mounts, without evaluating shell or project code."""
import hashlib
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys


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
    mounts, env, user = {}, set(), ''
    remove = False
    for word in tokens:
        if word in FLAGS:
            remove |= word == '--rm'
            continue
        if not word.startswith('-'):
            if not remove or not re.fullmatch(r'[\w./:@-]+', word, re.ASCII):
                raise ValueError('Not a literal disposable container')
            return mounts, env, user, word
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
        elif key in ('-v', '--volume', '--mount'):
            if key == '--mount':
                parts = dict(part.partition('=')[::2] for part in value.split(','))
                dst = parts.get('dst') or parts.get('target') or parts.get('destination')
                src = (parts.get('src') or parts.get('source')) if parts.get('type') == 'bind' else None
            else:
                match = re.fullmatch(r'(?:(.+):)?(/[^:]+)(?::[^:]+)?', value)
                if not match:
                    raise ValueError('Unsupported mount')
                src, dst = match.groups()
            if not dst or not dst.startswith('/') or '..' in dst.split('/') or dst.rstrip('/') in mounts:
                raise ValueError('Unclear destination')
            mounts[dst.rstrip('/')] = src
    raise ValueError('No image')


def docker_command(command, temp_keys=()):
    """Augment a single direct docker run, retaining its exact original arguments."""
    head = PREFIX.match(command)
    if not head or re.search(r'\bDOCKER_(?:HOST|CONTEXT)\b', command):
        return command
    tail = command[head.end():]
    try:
        mounts, env, user, image = options(tail)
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
            rel = php_cache(root)
            if not rel or user.split(':')[0] not in ('', '0', 'root'):
                continue
            target = dst + '/' + rel
            if any(m != dst and (target == m or target.startswith(m + '/') or m.startswith(target + '/'))
                   for m in mounts):
                continue
            scope = '\0'.join([os.path.normcase(str(root)), rel, image])
            volume = 'check-phpstan-' + hashlib.sha256(scope.encode()).hexdigest()[:24]
            additions.append('--mount=type=volume,src=' + volume + ',dst=' + target + ',volume-nocopy')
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
