#!/usr/bin/env bash
set -euo pipefail
umask 077
[[ $(id -un) == claudedev && -x "$HOME/.local/bin/claude-limited" ]] || exit 1
python3 -I - <<'PY'
from pathlib import Path
import base64,os,tempfile,json
home=Path.home()
root=home/'.local/share/claude-checks'
def put(p,src,mode):
 if p.resolve()!=p or p.is_symlink():raise SystemExit('Unexpected link.')
 p.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
 if p.exists() and p.read_bytes()==src:return
 with tempfile.NamedTemporaryFile(dir=p.parent,delete=False) as f:
  f.write(src)
  os.fchmod(f.fileno(),mode)
 os.replace(f.name,p)
files={n:base64.b64decode(data,validate=True) for n,data in json.loads('INSERT_FILES').items()}
if set(files)!={'queue.py','runner.py','scheduler.py','vps-worker.py','check-notices.py','local-stage','failure_report.py','docker_scan.py','worker_pool.py','peer.py','auto_runtime.py','queue_permissions.py'}:raise SystemExit('Unexpected payload')
for n,src in files.items():compile(src,n,'exec')
command=home/'.local/bin/local-check'
stage=home/'.local/bin/local-stage'
if stage.exists() and 'Small outbound control queue' not in stage.read_text():raise SystemExit('Unrelated local-stage found.')
if command.exists() and 'Small per-user SSH queue' not in command.read_text():raise SystemExit('Existing local-check is not this queue.')
if not (root/'projects.json').exists():put(root/'projects.json',b'{}',0o600)
for n,src in files.items():
 if n=='local-stage':put(stage,src,0o700)
 elif n=='check-notices.py':put(root/'notices.py',src,0o700)
 elif n!='queue.py':put(root/n,src,0o600)
put(command,files['queue.py'],0o700)
cfg=home/'.claude/settings.json'
if cfg.resolve()!=cfg:raise SystemExit('Unexpected settings link.')
settings=json.loads(cfg.read_text())
hooks=settings.setdefault('hooks',{})
for event,matcher in [('PostToolUse','Bash'),('SessionStart',''),('Stop','')]:
 command='"$HOME/.local/share/claude-checks/notices.py" '+event
 groups=hooks.setdefault(event,[])
 existing=[h for g in groups for h in g.get('hooks',[]) if h.get('command')==command]
 if existing:
  for hook in existing:hook.update(asyncRewake=True,timeout=87000)
 else:
  entry={'hooks':[{'type':'command','command':command,'asyncRewake':True,'timeout':87000}]}
  if matcher:entry['matcher']=matcher
  groups.append(entry)
for event in ('SessionStart','UserPromptSubmit'):
 command='"$HOME/.local/share/claude-checks/notices.py" review'
 groups=hooks.setdefault(event,[])
 if not any(h.get('command')==command for group in groups for h in group.get('hooks',[])):
  groups.append({'hooks':[{'type':'command','command':command,'timeout':10}]})
put(cfg,(json.dumps(settings,indent=2,ensure_ascii=False)+'\n').encode(),0o600)
policy=home/'.claude/CLAUDE.md'
if policy.resolve()!=policy or policy.is_symlink():raise SystemExit('Unexpected policy link.')
text=policy.read_text() if policy.exists() else ''
managed=base64.b64decode('INSERT_POLICY_BASE64',validate=True).decode()
start,end='<!-- claude-local-tests -->','<!-- /claude-local-tests -->'
section=managed[managed.index(start):managed.index(end)+len(end)]
if start in text or end in text:
 if text.count(start)!=1 or text.count(end)!=1 or text.index(start)>text.index(end):
  raise SystemExit('Review conflicting check instructions in CLAUDE.md.')
 text=text[:text.index(start)]+section+text[text.index(end)+len(end):]
else:
 text=text.rstrip()+'\n\n'+section+'\n'
put(policy,text.encode(),0o600)
PY
if [[ 'INSERT_ALLOW_QUEUE' == yes ]]; then
  python3 -I -B -S "$HOME/.local/share/claude-checks/queue_permissions.py" enable
fi
"$HOME/.local/bin/local-check" capacity
