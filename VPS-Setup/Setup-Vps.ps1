# Run from PowerShell 7 after setting up and verifying your SSH alias.
[CmdletBinding()]
param(
  [Parameter(Mandatory)]
  [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_.-]*$')]
  [string]$SshAlias,
  [Parameter(Mandatory)]
  [ValidateSet('Guard','Watcher','Formatter','Tools','GitHub','GitHubLogin','Relay','ClaudeCode','ClaudeWake','AntigravityWake','Plugins','Verify','Base','All')]
  [string]$Step,
  [switch]$SkipClaudeWake,
  [switch]$AllowWorkerCommands,
  [switch]$SkipClaudeCode
)
$ErrorActionPreference = 'Stop'
if ($AllowWorkerCommands -and $Step -notin 'Relay','Base','All') {
  throw '-AllowWorkerCommands requires the Relay, Base or All step.'
}
$steps = [ordered]@{ Guard='protect-vps.sh'; Tools='toolchain.sh'; Formatter='install-formatter.sh'; GitHub='github.sh'; Relay='install-relay.sh'; ClaudeCode='install-claude-code.sh'; ClaudeWake='ClaudeWake/Install-Linux.ps1'; Plugins='install-plugins.sh'; Verify='verify.sh' }
$selected = switch ($Step) {
  'All' { $steps.Keys }
  'Base' { 'Guard','Tools','Formatter','GitHub','Relay','ClaudeCode','ClaudeWake' }
  default { $Step }
}
$options=@('-o','StrictHostKeyChecking=yes','-o','ForwardAgent=no','-o','ClearAllForwardings=yes','-o','BatchMode=yes','-o','ConnectTimeout=12',$SshAlias)
if ($Step -eq 'Watcher' -or $selected -contains 'Guard') {
  $installer=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'install-watcher.py')).Replace([string][char]13,'')
  $watcher=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'watch-github.mjs')).Replace([string][char]13,'')
  $watcherData=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($watcher))
}
# Existing managed watchers only. This step cannot provision a login or change the guard.
if ($Step -eq 'Watcher') {
  $apply="import base64`n$installer`nupdate_installed_watcher(base64.b64decode('$watcherData',validate=True).decode())"
  $apply | ssh -T @options 'python3 -I -B -'
  if ($LASTEXITCODE) { throw 'Watcher update failed.' }
  return
}
$check='test "$(id -un)" = claudedev && test "$(id -Gn)" = claudedev && ! test -w /var/run/docker.sock && ! sudo -n true >/dev/null 2>&1'
& ssh -T @options $check
if($LASTEXITCODE){throw 'Use the dedicated claudedev login created by New-DevVps.ps1. Check SSH access, account groups, sudo and Docker permissions.'}
if($Step -eq 'AntigravityWake'){
  $helper=Join-Path $PSScriptRoot '..\AntigravityWake\wake.py'
  $copy=[Convert]::ToBase64String([IO.File]::ReadAllBytes($helper))
  $launch=@"
import base64,sys,subprocess,tempfile
from pathlib import Path
with tempfile.TemporaryDirectory() as folder:
    path=Path(folder)/'wake.py'
    path.write_bytes(base64.b64decode('$copy',validate=True))
    subprocess.run([sys.executable,'-I','-B','-S',str(path),'install'],check=True)
"@
  $launch | ssh -T @options 'python3 -I -B -S -'
  if($LASTEXITCODE){throw 'Install Antigravity on the extension host first.'}
  return
}
if($Step -eq 'GitHubLogin'){
  $login='set -e; umask 077; export PATH="$HOME/.local/bin:$PATH"; if ! gh auth status --hostname github.com >/dev/null 2>&1; then gh auth login --hostname github.com --git-protocol https --web; fi; conf="${GH_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/gh}/hosts.yml"; if test -f "$conf"; then chmod 600 "$conf"; fi; gh auth setup-git --hostname github.com; gh api user --jq .login'
  & ssh -tt @options $login
  if($LASTEXITCODE){throw 'GitHub sign-in failed.'}
  return
}
foreach ($name in $selected) {
  $path = Join-Path $PSScriptRoot $steps[$name]
  if ($name -eq 'ClaudeWake') {
    if (!$SkipClaudeWake) { & $path -SshAlias $SshAlias }
    continue
  }
  if ($name -eq 'ClaudeCode' -and $SkipClaudeCode) { continue }
  $scriptText = [System.IO.File]::ReadAllText($path).Replace("`r","")
  if ($name -eq 'ClaudeCode') {
    $helper=Join-Path $PSScriptRoot '..\SSH-Browser-Sign-In'
    $manifest=[IO.File]::ReadAllText((Join-Path $helper 'SHA256SUMS.txt')).Trim()
    if ($manifest -notmatch '^([0-9A-Fa-f]{64})\s+(ssh-browser-signin-\d+\.\d+\.\d+\.vsix)$'){ throw 'Invalid sign-in helper checksum file' }
    $hash=$Matches[1].ToLowerInvariant()
    $vsix=[IO.File]::ReadAllBytes((Join-Path $helper $Matches[2]))
    $scriptText=$scriptText.Replace('INSERT_SIGNIN_VSIX',[Convert]::ToBase64String($vsix)).Replace('INSERT_SIGNIN_HASH',$hash)
  }
  if ($name -in 'Guard','Formatter','Relay') {
    $policy=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'templates\CLAUDE.md')).Replace([string][char]13,'')
    $scriptText=$scriptText.Replace('INSERT_POLICY_BASE64',[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($policy)))
  }
  if ($name -eq 'Guard') {
    foreach($item in @{'CPU'='claude-cpu.py';'POOL'='claude-mcp-pool.py';'HOST'='claude-mcp-host.mjs'}.GetEnumerator()) {
      $body=[IO.File]::ReadAllText((Join-Path $PSScriptRoot $item.Value)).Replace([string][char]13,'')
      $scriptText=$scriptText.Replace("INSERT_$($item.Key)_BASE64",[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($body)))
    }
    $scriptText=$scriptText.Replace('INSERT_WATCHER_INSTALLER',$installer).Replace('INSERT_WATCHER_BASE64',$watcherData)
    $hook=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'guard.py')).Replace("`r","")
    $rules=[IO.File]::ReadAllText((Join-Path $PSScriptRoot '..\Windows-Worker\workloads.py')).Replace([string][char]13,'')
    if (!$hook.Contains('# INSERT_WORKLOADS')) {throw 'Guard template is missing its workload rules marker.'}
    $hook=$hook.Replace('# INSERT_WORKLOADS',$rules)
    $scriptText=$scriptText.Replace('INSERT_GUARD_BASE64',[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($hook)))
    $usage=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'claude-usage.py')).Replace([string][char]13,'')
    $scriptText=$scriptText.Replace('INSERT_USAGE_BASE64',[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($usage)))
  }
  if ($name -eq 'Formatter') {
    $source=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'local-format.py')).Replace("`r","")
    $pins=Get-Content -LiteralPath (Join-Path $PSScriptRoot 'biome-pins.json') -Raw | ConvertFrom-Json -AsHashtable
    $prettier=Get-Content -LiteralPath (Join-Path $PSScriptRoot 'prettier-pins.json') -Raw | ConvertFrom-Json -AsHashtable
    $bridge=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'prettier-run.cjs')).Replace("`r","")
    $bundle=@{source=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($source)); pins=$pins; prettier=$prettier; bridge=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($bridge))}
    $scriptText=$scriptText.Replace('INSERT_FORMATTER',($bundle | ConvertTo-Json -Depth 8 -Compress))
  }
  if ($name -eq 'Relay') {
    $worker=Join-Path $PSScriptRoot '..\Windows-Worker\runner.py'
    $bundle=@{}
    foreach ($item in 'queue.py','scheduler.py','runner.py','vps-worker.py','check-notices.py','worker_pool.py') {
      $source=if($item -eq 'runner.py'){$worker}else{Join-Path $PSScriptRoot $item}
      $body=[IO.File]::ReadAllText($source).Replace("`r","")
      $bundle[$item]=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($body))
    }
    $reports=Join-Path $PSScriptRoot '..\Windows-Worker\failure_report.py'
    $bundle['peer.py']=[Convert]::ToBase64String([IO.File]::ReadAllBytes((Join-Path $PSScriptRoot '..\Windows-Worker\peer.py')))
    $bundle['auto_runtime.py']=[Convert]::ToBase64String([IO.File]::ReadAllBytes((Join-Path $PSScriptRoot '..\Windows-Worker\auto_runtime.py')))
    $bundle['failure_report.py']=[Convert]::ToBase64String([IO.File]::ReadAllBytes($reports))
    $scanner=Join-Path $PSScriptRoot '..\Windows-Worker\docker_scan.py'
    $bundle['docker_scan.py']=[Convert]::ToBase64String([IO.File]::ReadAllBytes($scanner))
    $permissions=Join-Path $PSScriptRoot '..\Linux-Worker\queue_permissions.py'
    $bundle['queue_permissions.py']=[Convert]::ToBase64String([IO.File]::ReadAllBytes($permissions))
    $scriptText=$scriptText.Replace('INSERT_ALLOW_QUEUE',$(if ($AllowWorkerCommands) {'yes'} else {'no'}))
    $stageClient=Join-Path $PSScriptRoot '..\Windows-Worker\project-previews\local-stage'
    $bundle['local-stage']=[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes([IO.File]::ReadAllText($stageClient).Replace([string][char]13,'')))
    $scriptText=$scriptText.Replace('INSERT_FILES',($bundle|ConvertTo-Json -Compress))
  }
  Write-Host "Running $name on $SshAlias"
  $command="tr -d '\r' | bash -s"
  if ($name -in 'Tools','GitHub','Plugins','Verify') {
    $command='test -f "$HOME/.config/systemd/user/claudedev.slice" && tr -d ''\r'' | "$HOME/.local/bin/claude-limited" /bin/bash -s'
  }
  $scriptText | ssh -T @options $command
  if ($LASTEXITCODE -ne 0) { throw "$name failed. Resolve the reported issue and rerun that step." }
  $profiles = Join-Path $PSScriptRoot 'mcp-profiles.local.json'
  if ($name -in 'Guard','Plugins' -and (Test-Path -LiteralPath $profiles -PathType Leaf)) {
    [IO.File]::ReadAllText($profiles) | ssh -T @options '"$HOME/.local/bin/claude-mcp-pool" --configure'
    if ($LASTEXITCODE) { throw 'Review the pinned MCP plugin profiles before continuing.' }
  }
}
