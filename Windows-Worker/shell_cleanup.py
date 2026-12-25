"""Ownership and crash recovery for disposable Docker resources in local Claude slots."""
import json
import os
import re
import secrets
import shlex
import subprocess
import time

import check_storage


LABEL = 'dev.claude-checks.shell-'
KINDS = {'c': 'container', 'n': 'network', 'v': 'volume', 'i': 'image'}
LEASE = re.compile(r'([a-f0-9]{32})-([cnvi]{1,4})')
DIRECTIVE = re.compile(r'#\s*queue-docker:\s*(disposable|keep)\s*')
PREFIX = re.compile(
    r'[ \t]*(?:MSYS_NO_PATHCONV=1[ \t]+)?docker(?:\.exe)?[ \t]+'
    r'(?:--context[= ]desktop-linux[ \t]+)?'
    r'((?:container[ \t]+)?(?:create|run)|(?:volume|network)[ \t]+create|(?:image[ \t]+)?build)[ \t]+')
TEST = re.compile(
    r'^(?:(?:python3? -m )?(?:pytest|unittest)|node --test|(?:go|cargo|dotnet|bun) test|'
    r'(?:(?:npm|yarn|pnpm) (?:run )?(?:test|check|lint|typecheck))|'
    r'(?:(?:pnpm exec |npx )?(?:vitest run|jest))|(?:\./)?(?:vendor/bin/)?(?:phpunit|pest|phpstan))'
    r'(?:\s|$)')


def policy(command):
    for line in command.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            match = DIRECTIVE.fullmatch(line)
            if match:
                return match[1]
        else:
            break
    return 'auto'


def segments(text):
    """Split only static top-level commands, preserving all original quoting and spacing."""
    start = i = 0
    while i < len(text):
        c = text[i]
        if c in "'\"":
            end = text.find(c, i+1)
            if end < 0 or (c == '"' and re.search(r'[\x60$]|\\$', text[i+1:end])):
                raise ValueError('Unsupported quoting')
            i = end + 1
        elif c == '#' and not text[start:i].strip():
            i = text.find('\n', i)
            if i < 0:
                return
            start = i + 1
            i += 1
        elif text.startswith('2>&1', i):
            i += 4
        elif c in ';\n|&':
            if c == '&' and text[i:i+2] != '&&':
                raise ValueError('Background or redirected command')
            if text[start:i].strip():
                yield start, text[start:i]
            i += 2 if text[i:i+2] in ('&&', '||') else 1
            start = i
        elif c in '$\x60#()<{}' or text[i:i+2] in ("@'", '@"') or (c == '\\' and text[i+1:i+2] in ";&|'\n\""):
            raise ValueError('Dynamic shell command')
        else:
            i += 1
    if text[start:].strip():
        yield start, text[start:]


def foreground_test(tail):
    # The cache parser only accepts literal foreground container options. No -d,
    # restart policies or implicit removal of services launched in the background.
    try:
        check_storage.options(tail)
        return True
    except ValueError:
        _, _, _, _, workdir, payload = check_storage.options('--rm ' + tail)
        if workdir is False:
            return False
        args = shlex.split(payload)
        if len(args) == 3 and args[0] in ('sh','bash','/bin/sh','/bin/bash') and args[1] in ('-c','-ec','-lc'):
            if re.search(r'[;&|<>$\x60\n]', args[2]):
                return False
            payload = args[2]
        return TEST.match(payload) and not re.search(
            r'(^|\s)(?:--watch\S*|--ui|--inspect\S*|-i|-t|-it|-ti|--interactive|--tty)(\s|$)', tail)


def mark(command):
    """Attach separate per-kind labels. Image labels can propagate to containers."""
    mode = policy(command)
    if mode == 'keep' or not re.search(r'\bdocker(?:\.exe)?\s', command):
        return command, None
    explicit = mode == 'disposable'
    try:
        if (os.environ.get('DOCKER_HOST') or os.environ.get('DOCKER_CONTEXT') not in (None, '', 'desktop-linux')
                or re.search(r'\bDOCKER_(?:HOST|CONTEXT)\b', command) or LABEL in command):
            raise ValueError('Remote or already labelled command')
        parts = list(segments(command))
        nonce = secrets.token_hex(16)
        offsets, kinds = [], set()
        for start, part in parts:
            head = PREFIX.match(part)
            if not head:
                if explicit and re.search(r'\bdocker(?:\.exe)?\s', part) and not re.match(
                        r'\s*docker(?:\.exe)?\s+(?:exec|logs|inspect|cp|wait|stop|rm|ps)\b', part):
                    raise ValueError('Unsupported Docker operation')
                continue
            op = head[1].split()
            tail = part[head.end():]
            kind = {'volume':'v', 'network':'n'}.get(op[0], 'i' if op[-1] == 'build' else 'c')
            if not explicit:
                if op[-1] != 'run':
                    continue
                try:
                    eligible = foreground_test(tail)
                except ValueError:
                    continue
                if not eligible:
                    continue
            elif kind == 'i':
                # Never claim an arbitrary release tag, a registry output or a base image.
                tags = re.findall(r'(?:^|\s)(?:--tag|-t)(?:=|\s+)(\S+)', tail)
                if (len(tags) != 1 or not re.fullmatch(r'queue-tmp-[a-z0-9][a-z0-9_.-]*(:[a-z0-9_.-]+)?', tags[0])
                        or re.search(r'(?:^|\s)(?:--push|--output|-o|-t[^=\s])', tail)):
                    raise ValueError('Use one local -t queue-tmp-NAME for a disposable build')
            elif kind in ('n','v') and not re.fullmatch(r'[a-zA-Z0-9][\w.-]*',
                    tail.strip().removeprefix('--internal ') if kind == 'n' else tail.strip(), re.ASCII):
                raise ValueError('Use a literal local volume or network name')
            kinds.add(kind)
            offsets.append((start + head.end(), kind))
        if not offsets:
            raise ValueError('No disposable Docker creation found')
        for offset, kind in reversed(offsets):
            flag = '--label=' + LABEL + KINDS[kind] + '=' + nonce + ' '
            command = command[:offset] + flag + command[offset:]
        return command, nonce + '-' + ''.join(k for k in KINDS if k in kinds)
    except ValueError as exc:
        if explicit:
            raise ValueError('Disposable Docker jobs require literal local commands. ' + str(exc)) from exc
        return command, None


def register(state, lease, pid, opened):
    """The waiter must publish a receipt before releasing the shell to start Docker."""
    if not LEASE.fullmatch(lease) or type(pid) is not int or type(opened) is not int or not 0 < pid < 2**32 or opened <= 0:
        raise ValueError('Invalid Docker ownership token')
    folder = state / 'shell-cleanup'
    folder.mkdir(exist_ok=True)
    if folder.resolve() != folder or folder.is_symlink():
        raise ValueError('Unexpected cleanup directory')
    path = folder / (lease + '.json')
    with path.open('x', encoding='ascii') as stream:
        json.dump([pid, opened], stream)


def release(dc, token, kind):
    resource = KINDS[kind]
    key = LABEL + resource
    select = ['--filter', 'label=' + key + '=' + token, '--format', '{{.Name}}' if kind == 'v' else '{{.ID}}']
    if kind != 'v':
        select.append('--no-trunc')
    if kind == 'c':
        select.append('-a')
    ids = dc(resource, 'ls', *select, timeout=8).splitlines()
    removed = 0
    for ident in dict.fromkeys(ids):
        pattern = {'v':r'[a-zA-Z0-9][\w.-]*', 'i':r'sha256:[0-9a-f]{64}'}.get(kind, r'[0-9a-f]{64}')
        if not re.fullmatch(pattern, ident, re.ASCII):
            raise ValueError('Unexpected Docker resource ID')
        # Recheck exact identity and ownership at removal. Read no container env or commands.
        field = 'Name' if kind == 'v' else 'Id'
        label = '.Config.Labels' if kind in 'ci' else '.Labels'
        fmt = '{{.' + field + '}} {{index ' + label + ' "' + key + '"}}'
        if kind == 'i':
            fmt += ' {{json .RepoTags}}'
        if kind == 'v':
            fmt += ' {{.Driver}} {{if .Options}}custom{{else}}plain{{end}}'
        result = dc(resource, 'inspect', '--format', fmt, ident, timeout=8).split(' ', 2)
        if result[:2] != [ident, token]:
            continue
        if kind == 'v' and result[2:] != ['local plain']:
            continue
        if kind == 'i':
            tags = json.loads(result[2]) if len(result) == 3 else None
            if not isinstance(tags, list) or len(tags) != 1 or not re.fullmatch(
                    r'queue-tmp-[a-z0-9][a-z0-9_.-]*:[a-z0-9_.-]+', tags[0]):
                continue
        flags = {'c':['-f', '-v'], 'i':['--no-prune']}.get(kind, [])
        dc(resource, 'rm', *flags, ident, timeout=15)
        removed += 1
    return removed


def sweep(state, dc, finished, log):
    """Run outside dispatch. Retry after Docker outages, listener reloads or interrupted jobs."""
    folder = state / 'shell-cleanup'
    if not folder.is_dir() or folder.is_symlink() or folder.resolve() != folder:
        return
    for path in folder.glob('*.json'):
        match = LEASE.fullmatch(path.stem)
        if not match or path.is_symlink() or path.resolve() != path:
            continue
        try:
            if not path.is_file() or path.stat().st_size > 128:
                continue
            pid, opened = json.loads(path.read_bytes())
            if type(pid) is not int or not 0 < pid < 2**32 or type(opened) is not int or opened <= 0:
                continue
            if not finished(pid, opened):
                continue
            # A second pass covers late daemon events after a client was interrupted.
            pending = path.with_suffix('.drain')
            if pending.exists() and time.time() - pending.stat().st_mtime < 60:
                continue
            removed = 0
            errors = False
            for kind in KINDS:
                if kind in match[2]:
                    try:
                        removed += release(dc, match[1], kind)
                    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
                        errors = True
            if removed:
                log('disposed local Docker resources: ' + str(removed) + ' for ' + match[1][:8])
            if errors:
                # Throttle retries during engine outages. Keep the original receipt.
                if not pending.is_symlink() and pending.resolve() == pending:
                    pending.touch()
                log('local Docker cleanup deferred for ' + match[1][:8])
                continue
            if pending.exists():
                pending.unlink()
                path.unlink()
            else:
                pending.touch(exist_ok=False)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            log('local Docker cleanup deferred for ' + match[1][:8])
