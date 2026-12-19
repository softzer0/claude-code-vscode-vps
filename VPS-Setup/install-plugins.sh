#!/usr/bin/env bash
# Register these public sources for the current Claude user. Never run a chat.
set -euo pipefail
umask 077
[[ $(id -u) != 0 ]] || { echo "Run as a normal development user."; exit 1; }
export PATH="$HOME/.local/bin:$PATH" GIT_TERMINAL_PROMPT=0
command -v git >/dev/null
command -v node >/dev/null
command -v npm >/dev/null
cd "$HOME"
python3 -u - <<'PY'
import json, os, pathlib, re, shutil, subprocess, sys, time
home=pathlib.Path.home()
root=home/'.claude'
if os.getenv("CLAUDE_CONFIG_DIR") and pathlib.Path(os.environ["CLAUDE_CONFIG_DIR"]).resolve()!=root:
 sys.exit("This installer supports the default Claude configuration directory only.")
def version(p):
 return tuple(int(x) for x in re.search(r'claude-code-(\d+\.\d+\.\d+)',str(p)).group(1).split('.'))
bins=[p for p in (home/'.vscode-server/extensions').glob('anthropic.claude-code-*/resources/native-binary/claude') if os.access(p,os.X_OK) and re.search(r'claude-code-\d+\.\d+\.\d+',str(p))]
cl=str(max(bins,key=version)) if bins else shutil.which('claude')
if not cl: sys.exit("Install Claude Code on this SSH host first.")
sources=[
 ('claude-plugins-official','anthropics/claude-plugins-official',['figma','frontend-design']),
 ('seocc','seoccnet/seocc-claude-plugin',['seocc']),
 ('unslop-anything','erkamyaman/unslop-anything',['unslop-anything']),
 ('humanizer','blader/humanizer',['humanizer']),
 ('googlechrome','GoogleChrome/modern-web-guidance',['modern-web-guidance'])]
def read(p):
 return json.loads(p.read_text()) if p.is_file() else {}
def run(*args):
 proc=subprocess.run([cl,'plugin',*args,'--json'],stdin=subprocess.DEVNULL,capture_output=True,text=True,timeout=180)
 if proc.returncode:
  # Suppress untrusted terminal escape sequences and credentials.
  txt=re.sub(r'https?://\S+|[\w.-]{32,}', '[redacted]',(proc.stdout+' '+proc.stderr))
  txt=re.sub(r'[^ -~]',' ',txt)
  raise RuntimeError(txt[:420])
 return proc.stdout
def installed():
 return {p['id']:p for p in json.loads(run('list')) if p.get('scope')=='user'}
current=read(root/'settings.json')
if current:
 backup=root/('settings.before-plugins.'+time.strftime('%Y%m%d-%H%M%S')+'.json')
 with backup.open('xb') as f:f.write((root/'settings.json').read_bytes())
 print('Settings backup:',backup.name)
failed=[]
for market,repo,names in sources:
 try:
  known=read(root/'plugins/known_marketplaces.json')
  for conf in (known,current.get('extraKnownMarketplaces',{})):
   if market in conf:
    src=conf[market].get('source',{})
    if src.get('source')!='github' or str(src.get('repo','')).lower()!=repo.lower():
     raise RuntimeError('Different existing source. Review it before continuing.')
  if market not in known:
   print('Adding',repo)
   run('marketplace','add',repo,'--scope','user')
  known=read(root/'plugins/known_marketplaces.json')
  if market not in known: raise RuntimeError('Expected marketplace was not registered')
  for name in names:
   key=name+'@'+market
   entry=installed().get(key)
   if not entry:
    print('Installing',key)
    run('install',key,'--scope','user')
   entry=installed().get(key)
   if not entry: raise RuntimeError('No user installation record')
   if not entry.get('enabled',False):
    run('enable',key,'--scope','user')
   print('Installed',key,entry.get('version','unknown'))
 except (RuntimeError,subprocess.TimeoutExpired) as err:
  print('Failed',market,str(err)[:440])
  failed.append(market)
items=installed()
for market,repo,names in sources:
 for name in names:
  key=name+'@'+market
  info=items.get(key,{})
  folder=pathlib.Path(info.get('installPath','/missing'))
  if not (info.get('enabled') and folder.is_dir()) or info.get('errors'):
   print('Check installation:',key)
   failed.append(key)
   continue
after=read(root/'settings.json')
for k,v in current.items():
 if k not in ('extraKnownMarketplaces','enabledPlugins') and after.get(k)!=v:sys.exit("Unexpected preference change: "+k)
if failed:sys.exit('Some plugins need review. Rerun after resolving the reported sources.')
print('All six user plugins installed and enabled.')
PY
