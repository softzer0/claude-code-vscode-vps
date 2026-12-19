"""Per-user reset watcher for the worker's own local Claude sessions."""
from contextlib import ExitStack
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys

LABEL = 'dev.claude.wake'


def install(src, mac):
    home = Path.home()
    folder = home/'.claude/shared/wake'
    helper = folder/'wake.py'
    anchor = folder/'next'
    units = home/'.config/systemd/user'
    timer, service = units/'claude-wake.timer', units/'claude-wake.service'
    agent = home/'Library/LaunchAgents'/(LABEL+'.plist')
    if any(p.exists() or p.is_symlink() for p in (anchor, timer, service, agent)):
        print('Existing ClaudeWake configuration retained, including any disabled schedule.')
        return
    for directory in (folder, agent.parent if mac else units):
        if directory.resolve() != directory:
            raise SystemExit('Unexpected link in ClaudeWake path.')
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    body = (src/'VPS-Setup/ClaudeWake/wake.py').read_bytes()
    compile(body, 'wake.py', 'exec')
    if helper.is_symlink() or (helper.exists() and helper.read_bytes() != body):
        raise SystemExit('Different existing ClaudeWake helper. No files replaced.')
    # Exclusive writes also protect a simultaneous VPS or worker setup. Only
    # roll back the files created here if a scheduler cannot load the job.
    with ExitStack() as rollback:
        def create(path, data):
            with path.open('xb') as f:
                rollback.callback(path.unlink, missing_ok=True)
                f.write(data)

        if not helper.exists():
            create(helper, body)
        if mac:
            create(agent, plistlib.dumps(dict(
                Label=LABEL, ProgramArguments=[sys.executable, '-I', '-B', str(helper), 'auto', '--local'],
                EnvironmentVariables={'PATH':'/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin'},
                StartInterval=60, ProcessType='Background', Umask=0o077)))
            subprocess.run(['launchctl','bootstrap',f'gui/{os.getuid()}',str(agent)],check=True)
        else:
            if not re.fullmatch(r'/[a-zA-Z0-9_./+-]+', sys.executable):
                raise SystemExit('Use a simple absolute Python path for systemd.')
            create(service, f"""[Unit]
Description=ClaudeWake for local interactive sessions
[Service]
Type=oneshot
ExecStart={sys.executable} -I -B %h/.claude/shared/wake/wake.py auto --local
TimeoutStartSec=30min
CPUQuota=30%
MemoryMax=640M
TasksMax=64
Nice=10
UMask=0077
""".encode())
            create(timer, b"""[Unit]
Description=Check the local ClaudeWake schedule
[Timer]
OnCalendar=*-*-* *:*:00 UTC
AccuracySec=1s
Persistent=false
[Install]
WantedBy=timers.target
""")
            subprocess.run(['systemctl','--user','daemon-reload'],check=True)
            subprocess.run(['systemctl','--user','enable','--now',timer.name],check=True)
        rollback.pop_all()
    print('Local ClaudeWake reset watcher enabled. A continuation may use credits.')
