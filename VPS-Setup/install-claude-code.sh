#!/usr/bin/env bash
# Install only in this provisioned user's stable VS Code Server.
set -euo pipefail
umask 077
[[ $(id -un) == claudedev && -x "$HOME/.local/bin/claude-limited" ]] || exit 1
python3 -I -B - <<'PY'
import base64,hashlib,json,os,subprocess,tempfile
from pathlib import Path
home=Path.home()
root=home/'.local/share/claude-editor'
units=home/'.config/systemd/user'
settings=home/'.vscode-server/data/Machine/settings.json'
def put(p,data,mode=0o600):
    if p.resolve()!=p or p.is_symlink():raise SystemExit('Unexpected editor setup link')
    p.parent.mkdir(mode=0o700,exist_ok=True,parents=True)
    if p.is_file() and p.read_bytes()==data:return
    with tempfile.NamedTemporaryFile(dir=p.parent,delete=False) as f:
        f.write(data)
        os.fchmod(f.fileno(),mode)
    os.replace(f.name,p)
helper=base64.b64decode('INSERT_SIGNIN_VSIX',validate=True)
if hashlib.sha256(helper).hexdigest()!='INSERT_SIGNIN_HASH':
    raise SystemExit('Incorrect SSH Browser Sign-In checksum')
for p in (root,units,settings):
    if p.resolve()!=p or p.is_symlink():raise SystemExit('Unexpected editor path')
for ext in ('service','timer'):
    p=units/('claude-editor-install.'+ext)
    if p.exists() and '# Claude development editor setup' not in p.read_text():
        raise SystemExit('Review existing editor installation units first.')
vscode=json.loads(settings.read_text()) if settings.is_file() else {}
vscode.setdefault('workbench.browser.enableRemoteProxy',True)
vscode.setdefault('workbench.browser.dataStorage','workspace')
put(settings,(json.dumps(vscode,indent=2,ensure_ascii=False)+'\n').encode())
put(root/'signin.vsix',helper)
program=b'''# Claude development editor setup
from pathlib import Path
import subprocess,os,sys,re
home=Path.home()
root=home/'.local/share/claude-editor'
server=home/'.vscode-server'
extensions=server/'extensions'
timer='claude-editor-install.timer'

def stop():
    subprocess.run(['systemctl','--user','disable','--now',timer],check=True)

def run():
    candidates=[p for pat in ('cli/servers/Stable-*/server/bin/code-server','bin/*/bin/code-server')
                for p in server.glob(pat) if p.is_file() and p.resolve()==p and os.access(p,os.X_OK)]
    if not candidates:return
    if extensions.resolve()!=extensions:raise SystemExit('Unexpected VS Code extensions path')
    cli=max(candidates,key=lambda p:p.stat().st_mtime)
    def code(*args):
        return subprocess.check_output([cli,'--extensions-dir',extensions,*args],
            stdin=subprocess.DEVNULL,text=True,timeout=150,cwd=home)
    def inventory():
        return set(code('--list-extensions','--show-versions').lower().splitlines())
    counter=root/'attempts'
    attempt=int(counter.read_text())+1 if counter.exists() else 1
    if attempt>3:
        stop()
        raise SystemExit('Extension setup paused after three attempts. Retry the ClaudeCode step.')
    counter.write_text(str(attempt))
    def has_claude(items):
        return any(s.startswith('anthropic.claude-code@') for s in items)
    def has_helper(items):
        for item in items:
            match=re.fullmatch(r'local-tools[.]ssh-browser-signin@([0-9]+)[.]([0-9]+)[.]([0-9]+)',item)
            if match and tuple(map(int,match.groups())) >= (0,2,0):return True
        return False
    items=inventory()
    if not has_claude(items):code('--install-extension','anthropic.claude-code')
    if not has_helper(items):code('--install-extension',root/'signin.vsix')
    items=inventory()
    if not has_claude(items) or not has_helper(items):
        raise SystemExit('Check Marketplace access and VS Code extension policies.')
    stop()
    print('Claude Code and SSH Browser Sign-In verified on this host.')
run()
'''
compile(program,'install.py','exec')
put(root/'install.py',program)
put(root/'attempts',b'0')
put(units/'claude-editor-install.service',b'''# Claude development editor setup
[Unit]
Description=Install Claude Code and SSH Browser Sign-In for this Remote SSH account
ConditionPathExistsGlob=|%h/.vscode-server/cli/servers/Stable-*/server/bin/code-server
ConditionPathExistsGlob=|%h/.vscode-server/bin/*/bin/code-server
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I -B %h/.local/share/claude-editor/install.py
TimeoutStartSec=11min
CPUQuota=50%
MemoryMax=512M
TasksMax=96
Nice=10
UMask=0077
''')
put(units/'claude-editor-install.timer',b'''# Claude development editor setup
[Unit]
Description=Wait for the first VS Code Remote SSH connection
[Timer]
OnCalendar=minutely
AccuracySec=5s
[Install]
WantedBy=timers.target
''')
PY
systemctl --user daemon-reload
systemctl --user enable --now claude-editor-install.timer
if compgen -G "$HOME/.vscode-server/cli/servers/Stable-*/server/bin/code-server" >/dev/null ||
   compgen -G "$HOME/.vscode-server/bin/*/bin/code-server" >/dev/null; then
    systemctl --user start claude-editor-install.service
else
    echo 'Claude Code and SSH Browser Sign-In will install after the first Remote SSH connection.'
fi
