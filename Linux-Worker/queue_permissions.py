"""Opt-in Claude Bash permissions for the installed Unix queue tools."""
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile

ROLES = {'claude-worker': 'worker', 'claude-checks': 'relay'}
CHECK = frozenset("""
    status workers capacity queue priority register test check lint typecheck build
    js php incident layout run docker logs inbox ack follow notify cancel
""".split())
STAGE = {'list', 'status', 'start', 'stop', 'wait'}
SERVICE = 'claude-check-worker.service'


def trusted(path):
    try:
        st = path.stat()
        return (path.is_file() and path.resolve() == path and
                st.st_uid == os.getuid() and not st.st_mode & 0o022)
    except (OSError, RuntimeError):
        return False


def literal_words(text, home):
    # Parse one simple invocation only. Re-quote the argv we approve so neither
    # shell expansion nor a different PATH can redirect it to another program.
    if not isinstance(text, str) or len(text) > 8192:
        return []
    text = text.replace('$HOME/.local/', '~/.local/')
    if not re.fullmatch(r"""[a-zA-Z0-9_./~@+:,=% '"\t-]+""", text):
        return []
    try:
        return [str(home / word[2:]) if word.startswith('~/.local/') else word
                for word in shlex.split(text)]
    except ValueError:
        return []


def relay_command(home, argv):
    name = Path(argv[0]).name
    tool = home / '.local/bin' / name
    if name not in ('local-check', 'local-stage', 'local-format'):
        return
    if argv[0] not in (name, str(tool)) or not trusted(tool) or not os.access(tool, os.X_OK):
        return
    args = argv[1:]
    if name == 'local-format':
        if not args or args[-1].startswith('-') or any(
                flag not in ('--write', '--organize-imports', '--detect',
                             '--expect=biome', '--expect=prettier') for flag in args[:-1]):
            return
    else:
        # The preview client accepts --profile NAME before or after its verb.
        action = args
        if name == 'local-stage' and args[:1] == ['--profile']:
            if len(args) < 2:
                return
            action = args[2:]
        if action and action[0] not in (CHECK if name == 'local-check' else STAGE):
            return
    return [sys.executable, '-I', '-B', str(tool), *args]


def worker_command(home, argv):
    if argv[0] in ('systemctl', '/usr/bin/systemctl') and sys.platform == 'linux':
        if argv[1:2] != ['--user'] or not Path('/usr/bin/systemctl').is_file():
            return
        args = [v for v in argv[2:] if v != '--no-pager']
        if len(args) != 2 or args[1] not in (SERVICE, SERVICE.removesuffix('.service')):
            return
        if args[0] in ('start', 'stop', 'restart', 'status', 'is-active', 'is-enabled'):
            return ['/usr/bin/systemctl', '--user', '--no-pager', args[0], SERVICE]
        return
    if argv[0] not in ('python3', '/usr/bin/python3', sys.executable):
        return
    rest = argv[1:]
    while rest and rest[0] in ('-B', '-I', '-S', '-E', '-s'):
        rest = rest[1:]
    if not rest:
        return
    script, *args = rest
    root = home / '.local/share/claude-worker'
    if script == str(root / 'worker.py'):
        if args not in (['check'], ['serve']) and args[:1] != ['queue']:
            return
        flags = ['-I', '-B']
    elif script == str(root / 'runner.py'):
        if args and args[0] not in ('status', 'list', 'queue', 'priority', 'mode', 'submit'):
            return
        # runner imports its installed siblings from the script directory.
        flags = ['-E', '-s', '-B', '-S']
    else:
        return
    if trusted(Path(script)):
        return [sys.executable, *flags, script, *args]


def decision(event, home, role):
    if not isinstance(event, dict) or event.get('tool_name') != 'Bash':
        return
    if event.get('permission_mode', 'default') not in ('default', 'acceptEdits', 'auto'):
        return
    tool = event.get('tool_input')
    if not isinstance(tool, dict) or tool.get('dangerouslyDisableSandbox'):
        return
    argv = literal_words(tool.get('command'), home)
    if not argv or not argv[0]:
        return
    command = (relay_command if role == 'relay' else worker_command)(home, argv)
    if command:
        return {'hookSpecificOutput': {
            'hookEventName': 'PreToolUse', 'permissionDecision': 'allow',
            'permissionDecisionReason': 'Approved installed queue tool',
            'updatedInput': dict(tool, command=shlex.join(command))}}


def configure(home, script, enabled):
    cfg = home / '.claude/settings.json'
    if cfg.resolve() != cfg or (cfg.exists() and not trusted(cfg)):
        raise SystemExit('Review Claude settings ownership, links and permissions.')
    original = cfg.read_bytes() if cfg.exists() else None
    settings = json.loads(original) if original is not None else {}
    command = shlex.join([sys.executable, '-I', '-B', '-S', str(script), 'hook'])
    entry = {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': command, 'timeout': 5}]}
    groups = settings.setdefault('hooks', {}).setdefault('PreToolUse', [])
    if not isinstance(groups, list):
        raise SystemExit('Review PreToolUse settings.')
    kept = [group for group in groups if group != entry]
    if enabled:
        kept.append(entry)
    if kept == groups:
        return
    groups[:] = kept
    cfg.parent.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=cfg.parent, delete=False) as out:
        out.write((json.dumps(settings, indent=2, ensure_ascii=False) + '\n').encode())
    try:
        if (cfg.read_bytes() if cfg.exists() else None) != original:
            raise SystemExit('Claude settings changed. Retry.')
        os.replace(out.name, cfg)
    finally:
        Path(out.name).unlink(missing_ok=True)


def main():
    home, script = Path.home(), Path(__file__)
    role = ROLES.get(script.parent.name)
    if not role or script.parent.parent != home / '.local/share' or not trusted(script):
        raise SystemExit('Use the installed queue permissions helper.')
    if sys.argv[1:] == ['hook']:
        result = decision(json.load(sys.stdin), home, role)
        if result:
            print(json.dumps(result))
    elif sys.argv[1:] in (['enable'], ['disable']):
        configure(home, script, sys.argv[1] == 'enable')
    else:
        raise SystemExit('Expected enable or disable.')


if __name__ == '__main__':
    main()
