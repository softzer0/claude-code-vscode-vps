#!/usr/bin/python3 -I
"""One bounded formatter job per user. Only the waiting caller can apply an edit."""
import argparse
from contextlib import contextmanager
import difflib
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time

HOME = Path.home().resolve()
STORE = HOME / '.local/share/claude-format'
MIB = 1024 ** 2
LIMIT = MIB // 2
WAIT = 60
BIOME_SUFFIXES = set('.ts .tsx .mts .cts .js .jsx .mjs .cjs .json .jsonc .css .graphql .gql .html'.split())
SUFFIXES = BIOME_SUFFIXES | set('.md .mdx .yml .yaml .scss .less .vue .astro .json5 .hbs'.split())


def stop(message):
    raise SystemExit(message)


def inspect_file(path, limit):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
            or info.st_size > limit or path.resolve(strict=True) != path):
        stop('Expected a small, owned regular file without links.')
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size, info.st_mode


def source(name):
    raw = Path(name)
    if '..' in raw.parts or not name or name.endswith('/') or any(ord(c)<32 for c in name):
        stop('Use one literal file path without parent traversal.')
    path = raw.absolute()
    if not path.is_relative_to(HOME) or path.suffix not in SUFFIXES:
        stop('Use a supported source file in a Git checkout under your home.')
    if any(part in ('.git', '.ssh', '.claude', '.local', '.config', '.vscode', 'node_modules')
           or part.startswith('.env') for part in path.relative_to(HOME).parts):
        stop('Protected file or directory.')
    before = inspect_file(path, LIMIT)
    for root in path.parents:
        if root == HOME:
            break
        marker = root / '.git'
        if not marker.is_symlink() and (marker.is_file() or marker.is_dir()):
            return root, path, before
    stop('Run inside a Git checkout or worktree.')


FORMATTERS = {'biome': '@biomejs/biome', 'prettier': 'prettier'}
PRETTIER_CONFIGS = ('.prettierrc', '.prettierrc.json', '.prettierrc.yaml', '.prettierrc.yml')
OTHER_CONFIGS = tuple('.prettierrc.' + ext for ext in
                      ('js','ts','cjs','cts','mjs','mts','toml','json5')) + tuple(
    'prettier.config.' + ext for ext in ('js','ts','cjs','cts','mjs','mts'))


def read_meta(p, limit=512*1024):
    if p.is_symlink():
        stop('Linked project metadata is unsupported.')
    if not p.exists():
        return ''
    inspect_file(p, limit)
    return p.read_text(encoding='utf-8-sig')


def upward(folder, root):
    while True:
        yield folder
        if folder == root:
            return
        if root not in folder.parents:
            stop('Path outside checkout.')
        folder = folder.parent


def pinned(name, sources):
    pins = set()
    for item in sources:
        if not isinstance(item, str):
            stop('Missing or invalid formatter pin.')
        match = re.fullmatch(r'(\d+\.\d+\.\d+)(?:\(.*\))?', item)
        if not match:
            stop('No exact '+name+' version. Check the project lockfile.')
        pins.add(match[1])
    if len(pins) != 1:
        stop('Missing or conflicting '+name+' pins. Check the project lockfile.')
    return pins.pop()


def pnpm_pin(lock, scope, name):
    # Match only the declaring workspace's importer, never an indirect dependency.
    if re.search(r'(?m)^importers:\s*$', lock):
        header = r"(?m)^  ['\"]?" + re.escape(scope) + r"['\"]?:[ \t]*$"
        section = re.search(header, lock)
        if not section:
            return None
        lock = re.split(r'(?m)^(?:  )?\S',lock[section.end():],maxsplit=1)[0]
    elif scope != '.':
        return None
    pattern = (r"""(?m)^ +['"]?""" + re.escape(name) + r"""['"]?:[ \t]*\n"""
               r""" +specifier:[^\n]*\n +version:\s*['"]?([^'"\s]+)""")
    versions = re.findall(pattern, lock)
    return pinned(name, versions) if versions else None


def version(root, name='@biomejs/biome', scope=None, spec=None):
    scope = scope or root
    for folder in upward(scope, root):
        rel = scope.relative_to(folder).as_posix()
        versions = []
        pn = read_meta(folder/'pnpm-lock.yaml', 8*MIB)
        if pn:
            candidate = pnpm_pin(pn, rel, name)
            if candidate:
                versions.append(candidate)
        npm = read_meta(folder/'package-lock.json', 8*MIB)
        if npm:
            packages = json.loads(npm).get('packages', {})
            for d in upward(scope,folder):
                key = (d/'node_modules'/name).relative_to(folder).as_posix()
                if key in packages:
                    versions.append(packages[key].get('version'))
                    break
        if versions:
            return pinned(name,versions)
        if pn or npm:
            break
    return pinned(name,[spec])


def choose(root, path):
    # Resolve from the file, even when the command was invoked in a parent repo.
    engine = config = None
    declared = {}
    for folder in upward(path.parent, root):
        pkg = json.loads(read_meta(folder/'package.json') or '{}')
        if not isinstance(pkg,dict):
            stop('Invalid package manifest.')
        for dep in ('dependencies','devDependencies'):
            for name, spec in pkg.get(dep,{}).items():
                if name in (*FORMATTERS.values(),'prettier-plugin-astro'):
                    declared.setdefault(name, (folder,spec))
        configs = [folder/n for n in PRETTIER_CONFIGS+OTHER_CONFIGS
                   if (folder/n).exists() or (folder/n).is_symlink()]
        if 'prettier' in pkg:
            configs.append(folder/'package.json')
        if config is None and configs:
            if len(configs) != 1:
                stop('Conflicting Prettier settings. No edit applied.')
            config = configs[0]
        if engine:
            continue
        signals = set()
        if configs:
            signals.add('prettier')
        if any((folder/f).exists() or (folder/f).is_symlink() for f in ('biome.json','biome.jsonc')):
            signals.add('biome')
        script = pkg.get('scripts',{}).get('format','')
        if script:
            # Interpret tool names as hints only. Do not run package scripts.
            names=set(re.findall(r'(?<![\w-])(biome|prettier)(?=\s|$)',script))
            if len(names)>1:
                stop('The format script combines formatters. No edit applied.')
            if names:
                signals=names
            elif not signals:
                stop('Unrecognized format script. No edit applied.')
        if not signals:
            signals={key for key,name in FORMATTERS.items() if name in declared}
        if len(signals)>1:
            stop('Ambiguous formatter. Set a single formatter in the package format script.')
        if signals:
            engine=signals.pop()
    if not engine:
        stop('No Biome or Prettier configuration, format script or direct dependency found.')
    name = FORMATTERS[engine]
    scope,spec = declared.get(name,(root,None))
    pin = version(root,name,scope,spec)
    if engine=='biome':
        if path.suffix not in BIOME_SUFFIXES:
            stop('File type unavailable in the Biome helper.')
        return engine,pin,None,None
    if config:
        if config.name in OTHER_CONFIGS:
            stop('Executable, shared, JSON5 or TOML Prettier config is unsupported. No edit applied.')
        read_meta(config)
    plugin=None
    if 'prettier-plugin-astro' in declared:
        folder,spec=declared['prettier-plugin-astro']
        plugin=version(root,'prettier-plugin-astro',folder,spec)
    return engine,pin,config,plugin


def idle_ticks():
    cpus = os.sched_getaffinity(0)
    return sum(int(row.split()[4]) for row in Path('/proc/stat').read_text().splitlines()
               if row.startswith('cpu') and row.split()[0][3:].isdigit()
               and int(row.split()[0][3:]) in cpus)


def constraints(available, headroom, idle, memory_pressure, cpu_pressure, space):
    # Only for this single 128 MiB unit. Keep at least 640 MiB host margin at admission.
    return [reason for ok, reason in (
        (available >= 768, f'host RAM {available} < 768 MiB'),
        (headroom >= 192, f'account RAM {headroom} < 192 MiB'),
        (idle >= .30, f'idle CPU {idle:.2f} < 0.30 cores'),
        (memory_pressure < 1, f'memory pressure {memory_pressure:.2f} >= 1'),
        (cpu_pressure < 20, f'CPU pressure {cpu_pressure:.2f} >= 20'),
        (space >= 128, f'disk {space} < 128 MiB'),
    ) if not ok]


def blockers(root):
    group = Path('/sys/fs/cgroup/user.slice') / f'user-{os.getuid()}.slice'
    def value(name):
        return (group / name).read_text().strip()
    def usage():
        return int(value('cpu.stat').split('usage_usec ')[1].split()[0])
    def psi(resource):
        return max(float(p.read_text().split('avg10=')[1].split()[0]) for p in
                   (Path('/proc/pressure') / resource, group / (resource + '.pressure')))
    ticks, used, start = idle_ticks(), usage(), time.monotonic()
    time.sleep(.25)
    duration = time.monotonic() - start
    idle = (idle_ticks() - ticks) / os.sysconf('SC_CLK_TCK') / duration
    quota, period = value('cpu.max').split()
    if quota != 'max':
        idle = min(idle, int(quota)/int(period) - (usage()-used)/1e6/duration)
    host = int(Path('/proc/meminfo').read_text().split('MemAvailable:')[1].split()[0]) // 1024
    current = int(value('memory.current'))
    free = min([host] + [(int(cap)-current)//MIB for cap in (value('memory.high'),value('memory.max'))
                         if cap != 'max'])
    disk = os.statvfs(root)
    return constraints(host, free, idle, psi('memory'), psi('cpu'), disk.f_bavail * disk.f_frsize // MIB)


@contextmanager
def slot(root):
    # The kernel drops the lock if a terminal disconnects. No delayed writes or saved source.
    with (STORE / 'queue.lock').open('a') as lock:
        deadline = time.monotonic() + WAIT
        acquired = False
        announced = False
        reasons = ['another formatter holds the slot']
        while time.monotonic() < deadline:
            if not acquired:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except BlockingIOError:
                    pass
            if acquired:
                reasons = blockers(root)
            if not reasons:
                yield
                return
            if not announced:
                print('Waiting up to 60s for formatting. ' + ', '.join(reasons), file=sys.stderr)
                announced = True
            time.sleep(2 if acquired else .5)
        stop('Formatter queue timed out. ' + ', '.join(reasons) +
             '. No edit applied. Use local-check lint for a clean commit or retry later.')


def format_bytes(root, path, data, choice=None, organize=False):
    engine,pin,config,plugin = choice or choose(root,path)
    if organize and (engine!='biome' or not pin.startswith('2.')):
        stop('--organize-imports requires a project using Biome 2. No edit applied.')
    if engine=='biome':
        exe = STORE / ('biome-' + pin)
        if not exe.is_file() or exe.is_symlink() or not os.access(exe,os.X_OK):
            stop('Biome '+pin+' is not provisioned. Verify the pin and run the Formatter step.')
        # --write here transforms stdin to stdout. The source is never passed as a file operand.
        action = (['check','--write','--linter-enabled=false','--only=assist/source/organizeImports']
                  if organize else ['format'])
        args=[str(exe),*action,'--stdin-file-path='+str(path.relative_to(root))]
    else:
        node=HOME/'.local/bin/node'
        bridge=STORE/('prettier-'+pin)/'format.cjs'
        if not node.is_file() or not bridge.is_file() or bridge.resolve()!=bridge:
            stop('Prettier '+pin+' or Node is not provisioned. Verify the pin and run Tools and Formatter.')
        args=[str(node),'--max-old-space-size=80',str(bridge),str(root),str(path),str(config or ''),plugin or '']
    cmd = ['/usr/bin/systemd-run', '--user', '--quiet', '--wait', '--pipe', '--collect',
           '--expand-environment=no', '--working-directory='+str(root), '--setenv=RAYON_NUM_THREADS=1',
           '--setenv=BIOME_THREADS=1', '--setenv=NODE_OPTIONS=', '--setenv=NODE_PATH=',
           '--setenv=UV_THREADPOOL_SIZE=1', '--setenv=TOKIO_WORKER_THREADS=1',
           '-p', 'CPUQuota=25%', '-p', 'MemoryMax=128M',
           '-p', 'MemorySwapMax=0', '-p', 'TasksMax=24', '-p', 'RuntimeMaxSec=10s',
           '-p', 'NoNewPrivileges=yes', '-p', 'Nice=10', '--', *args]
    result = subprocess.run(cmd, input=data, capture_output=True, timeout=15)
    if result.returncode:
        sys.stderr.buffer.write(result.stderr[:2048])
        stop('Formatter did not finish. No edit applied.')
    output = result.stdout
    if (data.strip() and not output.strip()) or b'\0' in output or len(output)>LIMIT:
        stop('Unexpected formatter output. No edit applied.')
    output.decode('utf8')
    return output


def apply(path, before, original, output, write):
    def unchanged():
        if inspect_file(path, LIMIT) != before or path.read_bytes() != original:
            stop('File changed during formatting. No edit applied. Review it before retrying.')
    unchanged()
    if original == output:
        print('No formatting changes.')
        return
    if not write:
        diff = difflib.unified_diff(original.decode().splitlines(True), output.decode().splitlines(True),
                                    fromfile=path.name, tofile=path.name+' (formatted)')
        sys.stdout.writelines(diff)
        raise SystemExit(1)
    if not os.access(path, os.W_OK):
        stop('Source file is read-only.')
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.format-', delete=False) as tmp:
        pending = Path(tmp.name)
        try:
            tmp.write(output)
            tmp.flush()
            os.fchmod(tmp.fileno(), before[-1] & 0o777)
            tmp.close()
            unchanged()
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)
    print('Formatted one file:', path.name)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument('--write', action='store_true')
    parser.add_argument('--organize-imports', action='store_true',
                        help='Include Biome 2 import organization in the single-file preview or edit')
    parser.add_argument('--detect', action='store_true', help='Show the project formatter and pin without running it')
    parser.add_argument('--expect', choices=tuple(FORMATTERS), help=argparse.SUPPRESS)
    parser.add_argument('file')
    args = parser.parse_args()
    root, path, before = source(args.file)
    if args.detect:
        if args.write or args.organize_imports:
            parser.error('--detect cannot be combined with formatting options')
        print(*choose(root,path)[:2])
        return
    with slot(root):
        if inspect_file(path, LIMIT) != before:
            stop('File changed while queued. No edit applied.')
        original = path.read_bytes()
        if b'\0' in original:
            stop('Expected UTF-8 text.')
        original.decode('utf8')
        choice = choose(root,path)
        if args.expect and args.expect != choice[0]:
            stop('The requested formatter differs from the project selection. Run local-format --detect FILE.')
        print('Using',*choice[:2],file=sys.stderr)
        output = format_bytes(root, path, original, choice, args.organize_imports)
        if choose(root,path) != choice:
            stop('Formatter selection changed. No edit applied.')
        apply(path, before, original, output, args.write)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, TypeError, AttributeError, IndexError, KeyError, subprocess.TimeoutExpired) as error:
        stop('Unable to verify capacity, project files or formatter output. No edit applied ('+type(error).__name__+').')
