#!/usr/bin/env bash
# Scope only new Claude Code GUI processes on this Linux SSH host.
set -euo pipefail
umask 077
[[ $(id -un) == claudedev && $(id -Gn) == claudedev && ! -w /var/run/docker.sock && -z "${CLAUDE_CONFIG_DIR:-}" ]] || { echo "Requires the dedicated claudedev account with default Claude configuration and no Docker group."; exit 1; }
systemctl --user is-active default.target >/dev/null
systemd-run --user --quiet --scope --collect --expand-environment=no -p MemoryMax=64M -p CPUQuota=20% /usr/bin/true
python3 - <<'PY'
from pathlib import Path
import os,shutil,json,tempfile,datetime
home=Path.home()
unit_name=f'user-{os.getuid()}.slice'
outer=Path('/sys/fs/cgroup/user.slice')/unit_name
if not Path('/proc/self/cgroup').read_text().startswith('0::/user.slice/'+unit_name+'/'):
 raise SystemExit('The SSH session is not under the dedicated user slice.')
dropin=Path('/etc/systemd/system')/(unit_name+'.d')/'90-claude-dev.conf'
if dropin.stat().st_uid!=0 or dropin.stat().st_mode & 0o022:raise SystemExit('Account budget must be administrator-owned.')
budget=dict(row.split('=',1) for row in dropin.read_text().splitlines() if '=' in row)
def value(key):return (outer/key).read_text().strip()
quota,period=map(int,value('cpu.max').split())
account_cpu=int(budget['CPUQuota'].removesuffix('%'))
account_mem=int(budget['MemoryMax'].removesuffix('M'))
assertions=[
 abs(100*quota/period-account_cpu)<0.1,
 int(value('memory.max'))==account_mem*1048576,
 int(value('memory.high'))==int(budget['MemoryHigh'].removesuffix('M'))*1048576,
 int(value('memory.swap.max'))==0,
 int(value('pids.max'))==int(budget['TasksMax']),
]
if not all(assertions):raise SystemExit('The kernel limits differ from the provisioned account budget. Stop and review systemd.')
print(f'Active Remote SSH account budget: {account_mem} MiB, {account_cpu}% CPU, {value("pids.max")} tasks.')
claude_mem=min(4096,account_mem*3//5)
claude_high=claude_mem-max(128,(claude_mem+8)//9)
claude_cpu=max(1,account_cpu*65//100)
claude_tasks=min(512,int(budget['TasksMax'])//2)
cfg=home/'.claude/settings.json'
machine=home/'.vscode-server/data/Machine/settings.json'
wrapper=home/'.local/bin/claude-limited'
guard=home/'.local/bin/claude-check-guard'
watcher=home/'.local/bin/watch-github.mjs'
usage=home/'.local/bin/claude-usage'
policy=home/'.claude/CLAUDE.md'
unit=home/'.config/systemd/user/claudedev.slice'
def read(p):
 if p.is_symlink() or p.parent.resolve()!=p.parent:raise SystemExit('Review unexpected symlink before setup: '+str(p))
 return p.read_text() if p.exists() else ''
def put(p,text,mode=0o600):
 if read(p)==text:return
 p.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
 if p.exists():
  backup=p.with_name(p.name+'.bak-'+datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%d-%H%M%S-%f'))
  with backup.open('xb') as f:f.write(p.read_bytes())
 with tempfile.NamedTemporaryFile(dir=p.parent,delete=False) as tmp:
  tmp.write(text.encode());os.fchmod(tmp.fileno(),mode)
 os.replace(tmp.name,p)
settings=json.loads(read(cfg) or '{}')
vscode=json.loads(read(machine) or '{}')
if vscode.get('claudeCode.claudeProcessWrapper') not in [None,'',str(wrapper)]:raise SystemExit('Existing Claude wrapper. Review before continuing.')
for p in [guard,unit,wrapper,usage,watcher]:
 if p.exists() and 'Claude development guard' not in read(p):raise SystemExit('Existing custom file: '+str(p))
put(unit,f'''[Unit]
Description=Claude development guard for Claude Code
[Slice]
CPUQuota={claude_cpu}%
CPUWeight=10
MemoryHigh={claude_high}M
MemoryMax={claude_mem}M
MemorySwapMax=0
TasksMax={claude_tasks}
''')
put(wrapper,'''#!/bin/sh
# Claude development guard. Never launch unconstrained on failure.
set -eu
export PATH="$HOME/.local/bin:$PATH"
export GOMAXPROCS=1 TURBO_CONCURRENCY=1 VITEST_MAX_WORKERS=1
exec /usr/bin/systemd-run --user --quiet --scope --collect --expand-environment=no --slice=claudedev.slice -- "$@"
''',0o700)
import base64
cpu=home/'.local/bin/claude-cpu'
pool=home/'.local/bin/claude-mcp-pool'
host=home/'.local/bin/claude-mcp-host.mjs'
service=unit.with_name('claude-cpu.service')
for p in [cpu,pool,host,service]:
 if p.exists() and 'Claude development guard' not in read(p):raise SystemExit('Existing custom file: '+str(p))
cpu_src=base64.b64decode('INSERT_CPU_BASE64',validate=True).decode()
pool_src=base64.b64decode('INSERT_POOL_BASE64',validate=True).decode()
host_src=base64.b64decode('INSERT_HOST_BASE64',validate=True).decode()
cpu_mod={'__name__':'provision'}
exec(compile(cpu_src,'claude-cpu','exec'),cpu_mod)
compile(pool_src,'claude-mcp-pool','exec')
put(cpu,cpu_src,0o700)
put(host,host_src)
put(pool,pool_src,0o700)
put(service,cpu_mod['unit'](unit.name,claude_cpu,account_cpu))
guard_src=base64.b64decode('INSERT_GUARD_BASE64',validate=True).decode()
compile(guard_src,'guard','exec')
put(guard,guard_src,0o700)
watcher_src=base64.b64decode('INSERT_WATCHER_BASE64',validate=True).decode()
INSERT_WATCHER_INSTALLER
install_watcher(watcher,watcher_src,put)
usage_src=base64.b64decode('INSERT_USAGE_BASE64',validate=True).decode()
compile(usage_src,'claude-usage','exec')
put(usage,usage_src,0o700)
hooks=settings.setdefault('hooks',{})
# The permission check can see either the requested command or the guard's
# rewritten input. Keep both rules bound to a fixed script and actor filter.
def allow_watchers(settings,guard,filters=None):
 import re
 if not re.fullmatch(r'/[\w./-]+',str(guard)):
  raise SystemExit('Unexpected guard path for watcher permission rules.')
 permissions=settings.setdefault('permissions',{})
 if not isinstance(permissions,dict) or not isinstance(permissions.get('allow',[]),list):
  raise SystemExit('Review permissions.allow in Claude settings before setup.')
 auto=settings.setdefault('autoMode',{})
 if not isinstance(auto,dict) or not isinstance(auto.get('allow',[]),list) or not all(isinstance(v,str) for v in auto.get('allow',[])):
  raise SystemExit('Review autoMode.allow in Claude settings before setup.')
 if filters is None:
  filters=('*/* --except *','*/* --wake-on *')
  scope='--repo OWNER/REPO followed by --except LOGIN or --wake-on LOGIN for the assigned repository'
 else:
  scope=' or '.join('--repo '+target for target in filters)
 commands=('node ~/.local/bin/watch-github.mjs',f'python3 -I -B -S {guard} --wait-watch')
 # Auto Mode reads prose separately from Bash rules. Preserve explicit custom lists.
 exceptions=auto.setdefault('allow',['$defaults'])
 note=('GitHub issue and PR monitoring: allow starting or rearming one background watcher '
       f'per session and repository using only {commands[0]} or its resource guard launcher '
       f'{commands[1]}, with {scope}. This includes its temporary signed GitHub webhook '
       'to 127.0.0.1 and read-only catch-up. No extra shell commands, other destinations, '
       'credential changes or changes to safeguards.')
 if note not in exceptions:exceptions.append(note)
 allowed=permissions.setdefault('allow',[])
 for command in commands:
  for target in filters:
   rule=f'Bash({command} --repo {target})'
   if rule not in allowed:allowed.append(rule)
allow_watchers(settings,guard)
pre=hooks.setdefault('PreToolUse',[])
command='"$HOME/.local/bin/claude-check-guard"'
owned=[h for g in pre for h in g.get('hooks',[]) if h.get('command')==command]
if not owned:
 pre.append({'matcher':'Bash|Grep|Glob','hooks':[{'type':'command','command':command,'timeout':15}]})
for group in pre:
 if group.get('matcher')=='Bash' and len(group.get('hooks',[]))==1 and group['hooks'][0].get('command')==command:
  group['matcher']='Bash|Grep|Glob'
for hook in owned:
 if hook.get('timeout') in (None,5):hook['timeout']=15
startup=hooks.setdefault('SessionStart',[])
hint='"$HOME/.local/bin/claude-usage" --cached'
if not any(h.get('command')==hint for group in startup for h in group.get('hooks',[])):
 startup.append({'hooks':[{'type':'command','command':hint,'timeout':5}]})
if not any('.local/bin' in h.get('command','') and 'CLAUDE_ENV_FILE' in h.get('command','') for g in startup for h in g.get('hooks',[])):
 startup.append({'hooks':[{'type':'command','command':"""if [ -n "$CLAUDE_ENV_FILE" ]; then printf '%s\\n' 'export PATH="$HOME/.local/bin:$PATH"' >> "$CLAUDE_ENV_FILE"; fi"""}]})
instructions=read(policy)
managed=base64.b64decode('INSERT_POLICY_BASE64',validate=True).decode()+"""

<!-- claude-development-workflow -->
## Working autonomously

Follow the user's assignment, your role and each repository's branch, review and release rules. Continue the approved work through implementation, checks, fixes, reviews and the next authorized task. Handle routine technical choices, safe hardening, your own watchers and your own temporary files without asking. On resuming, check outstanding jobs, reviews and missed events first.

For authorized work, review the diff and commit your own intended changes on the assigned worktree branch without asking again. Keep unrelated edits and secrets out. A normal local commit is enough for local-check. Never push solely to queue a check. Follow the existing project permissions and gates for pushes, reviews and merges. Respect explicit read-only tasks and pre-commit requirements.

Use a sound reversible default when available, record the decision and report it. Ask briefly with a recommendation only for material unresolved product or security decisions, scope or release changes, weakening safeguards, new spending, irreversible account actions, acting publicly as the user, other people's processes or machine settings, or required user-only consent. Keep working on independent tasks while awaiting a decision. Never bypass approval or safety controls.
<!-- /claude-development-workflow -->
"""
for label in ('claude-local-tests','claude-development-workflow','claude-plan-usage','claude-bounded-search','claude-github-watchers'):
 start,end='<!-- '+label+' -->','<!-- /'+label+' -->'
 section=managed[managed.index(start):managed.index(end)+len(end)]
 if start in instructions or end in instructions:
  if instructions.count(start)!=1 or instructions.count(end)!=1 or instructions.index(start)>instructions.index(end):
   raise SystemExit('Review conflicting managed instructions in CLAUDE.md.')
  instructions=instructions[:instructions.index(start)]+section+instructions[instructions.index(end)+len(end):]
 else:
  instructions=instructions.rstrip()+'\n\n'+section+'\n'
put(policy,instructions)
put(cfg,json.dumps(settings,indent=2,ensure_ascii=False)+'\n')
# Small development accounts cannot fit both a large semantic TS project and Claude.
# Set both the unified and legacy keys. Preserve explicit operator settings.
if account_mem < 4096:
 for modern,legacy,default in [
  ('js/ts.tsserver.useSyntaxServer','typescript.tsserver.useSyntaxServer','always'),
  ('js/ts.tsserver.maxMemory','typescript.tsserver.maxTsServerMemory',512)]:
  if modern not in vscode and legacy not in vscode:
   vscode[modern]=vscode[legacy]=default
vscode['claudeCode.claudeProcessWrapper']=str(wrapper)
put(machine,json.dumps(vscode,indent=2,ensure_ascii=False)+'\n')
PY
systemctl --user daemon-reload
systemctl --user enable claude-cpu.service
systemctl --user restart claude-cpu.service
systemctl --user is-active --quiet claude-cpu.service
"$HOME/.local/bin/claude-limited" /bin/sh -ec '
group=$(cut -d: -f3 /proc/self/cgroup)
case "$group" in */claudedev.slice/*) ;; *) exit 1 ;; esac
cd "/sys/fs/cgroup/${group%/*}"
for f in cpu.max memory.high memory.max pids.max; do echo "$f $(cat "$f")"; done
cfg="$HOME/.config/systemd/user/claudedev.slice"
num(){ sed -n "s/^$1=\\([0-9]*\\).*/\\1/p" "$cfg"; }
test "$(cat memory.max)" = "$(( $(num MemoryMax)*1048576 ))"
test "$(cat memory.high)" = "$(( $(num MemoryHigh)*1048576 ))"
read quota period < cpu.max
base=$(num CPUQuota)
account=$(sed -n "s/^CPUQuota=\\([0-9]*\\).*/\\1/p" "/etc/systemd/system/user-$(id -u).slice.d/90-claude-dev.conf")
test "$((quota*100))" -ge "$((base*3/4*period))"
test "$((quota*100))" -le "$((account*9/10*period))"
test "$(cat pids.max)" = "$(num TasksMax)"'
echo "Guard verified. Save work and reload the SSH window before starting a new Claude session."
