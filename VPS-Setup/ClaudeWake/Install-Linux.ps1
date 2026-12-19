[CmdletBinding()]
param([Parameter(Mandatory)][ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_.-]*$')][string]$SshAlias,[switch]$FilesOnly)
$ErrorActionPreference='Stop'
$payload=@{}
foreach ($name in 'wake.sh','wake.py'){
  $text=[IO.File]::ReadAllText((Join-Path $PSScriptRoot $name)).Replace("`r","")
  $payload[$name]=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($text))
}
$installer=@'
import base64,os,pathlib,json,subprocess,sys
if os.getuid()==0:raise SystemExit('Use your non-root Claude login')
os.umask(0o077)
folder=pathlib.Path.home()/'.claude/shared/wake'
if folder.resolve()!=folder:raise SystemExit('Unexpected symlink')
units=pathlib.Path.home()/'.config/systemd/user'
if any(p.exists() or p.is_symlink() for p in (units/'claude-wake.timer',units/'claude-wake.service',folder/'next')):
 print('Existing ClaudeWake configuration retained, including any disabled schedule.')
 sys.exit(0)
files={n:base64.b64decode(data,validate=True) for n,data in json.loads('PAYLOAD').items()}
compile(files['wake.py'],'wake.py','exec')
subprocess.run(['/bin/bash','-n'],input=files['wake.sh'],check=True)
for name,data in files.items():
 p=folder/name
 if p.is_symlink() or (p.exists() and p.read_bytes()!=data):raise SystemExit('Different existing helper. No files replaced.')
folder.mkdir(mode=0o700,parents=True,exist_ok=True)
for name,data in files.items():
 if not (folder/name).exists():
  with (folder/name).open('xb') as f:f.write(data)
 os.chmod(folder/name,0o700)
if FILES_ONLY:
 print('ClaudeWake files installed without a schedule.')
else:
 subprocess.run([str(folder/'wake.sh'),'install'],check=True)
'@
$installer.Replace('PAYLOAD',($payload|ConvertTo-Json -Compress)).Replace('FILES_ONLY',$FilesOnly.IsPresent.ToString()) | ssh -T -o StrictHostKeyChecking=yes -o BatchMode=yes -o ForwardAgent=no -o ClearAllForwardings=yes -o ConnectTimeout=12 $SshAlias "tr -d '\r' | python3 -I -"
if($LASTEXITCODE){throw 'ClaudeWake installation failed.'}
