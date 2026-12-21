#!/usr/bin/env bash
set -euo pipefail
[[ $(id -u) != 0 ]] || exit 1
cd "$HOME"
export PATH="$HOME/.local/bin:$PATH"
systemctl --user is-active --quiet claude-cpu.service
test -x "$HOME/.local/bin/claude-mcp-pool"
test -f "$HOME/.local/bin/claude-mcp-host.mjs"
test -x "$HOME/.local/bin/local-check"
test -x "$HOME/.local/bin/claude-usage"
claude-usage --cached >/dev/null
test -f "$HOME/.local/share/claude-checks/worker_pool.py"
local-check workers
test -x "$HOME/.local/bin/local-stage"
local-stage list >/dev/null
test -x "$HOME/.local/bin/local-format"
local-format --help >/dev/null
gh --version
if gh auth status --hostname github.com >/dev/null 2>&1; then echo 'GitHub login detected'; else echo 'Use GitHubLogin for private GitHub access'; fi
echo "Node $(node -v), npm $(npm -v), npx $(npx -v), pnpm $(pnpm -v)"
python3 - <<'PY'
import os,pathlib,json,subprocess,re,shutil
home=pathlib.Path.home()
policy=(home/'.claude/CLAUDE.md').read_text()
hooks=json.loads((home/'.claude/settings.json').read_text()).get('hooks',{})
guard=home/'.local/bin/claude-check-guard'
if ('<!-- claude-github-watchers -->' not in policy or not os.access(guard,os.X_OK)
    or 'def reserve_watch(' not in guard.read_text()
    or not any('Bash' in g.get('matcher','').split('|')
               and any(h.get('command')=='"$HOME/.local/bin/claude-check-guard"' for h in g.get('hooks',[]))
               for g in hooks.get('PreToolUse',[]))):
 raise SystemExit('Missing GitHub watcher guard. Run Guard.')
if ('<!-- claude-plan-usage -->' not in policy or
    not any(h.get('command')=='"$HOME/.local/bin/claude-usage" --cached'
            for g in hooks.get('SessionStart',[]) for h in g.get('hooks',[]))):
 raise SystemExit('Missing usage instructions or SessionStart hint. Run Guard.')
for key in ['local-check inbox','local-check ack JOBID','local-check docker NAME','local-check logs JOBID','local-format --organize-imports','rerun the failed check yourself']:
 if key not in policy:raise SystemExit('Missing global instructions. Run Guard, Relay and Formatter.')
if 'docker-config' not in (home/'.local/bin/local-check').read_text():
 raise SystemExit('Update the queue with the Relay step.')
config=json.loads((home/'.vscode-server/data/Machine/settings.json').read_text())
mode=config.get('js/ts.tsserver.useSyntaxServer',config.get('typescript.tsserver.useSyntaxServer','auto'))
heap=config.get('js/ts.tsserver.maxMemory',config.get('typescript.tsserver.maxTsServerMemory','editor default'))
print('Remote TypeScript mode',mode,'heap MiB',heap)
def version(p):
 return tuple(int(x) for x in re.search(r'claude-code-(\d+\.\d+\.\d+)',str(p)).group(1).split('.'))
bins=[p for p in (home/'.vscode-server/extensions').glob('anthropic.claude-code-*/resources/native-binary/claude') if os.access(p,os.X_OK) and re.search(r'claude-code-\d+\.\d+\.\d+',str(p))]
cli=str(max(bins,key=version)) if bins else shutil.which('claude')
if not cli: raise SystemExit("Missing Claude Code.")
status=subprocess.run([cli,'auth','status'],capture_output=True,timeout=20)
if status.returncode==0:
 auth=json.loads(status.stdout)
 print('Claude subscription login:',auth.get('loggedIn') is True and auth.get('authMethod')=='claude.ai')
else: print("No active Claude login detected. See SETUP.md.")
items=json.loads(subprocess.check_output([cli,'plugin','list','--json'],timeout=40))
byid={p['id']:p for p in items if p.get('scope')=='user'}
ids=['figma@claude-plugins-official','frontend-design@claude-plugins-official','seocc@seocc','unslop-anything@unslop-anything','humanizer@humanizer','modern-web-guidance@googlechrome']
for key in ids:
 entry=byid.get(key,{})
 p=pathlib.Path(entry.get('installPath','/missing'))
 if not (entry.get('enabled') and p.is_dir()) or entry.get('errors'):
  raise SystemExit('Missing, disabled or invalid: '+key)
 print(key,entry.get('version','unknown'),'enabled')
print('Paper Desktop installed:', 'paper-desktop@paper' in byid)
PY
