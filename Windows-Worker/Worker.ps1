[CmdletBinding()]
param(
  [ValidateSet('Start','Status','Stop','Submit','List','Register')]
  [string]$Action='Status',
  [string]$Project,
  [string]$Suite='test',
  [switch]$FailFast,
  [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_.-]*$')]
  [string]$SshAlias
)
$ErrorActionPreference='Stop'
$scriptPath=Join-Path $PSScriptRoot 'runner.py'
$python=(Get-Command python.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
if($Action -eq 'Start'){
  $dir=Join-Path $PSScriptRoot 'state'
  New-Item -ItemType Directory -Path $dir -Force | Out-Null
  $proc=Start-Process -FilePath $python -WindowStyle Hidden -WorkingDirectory $PSScriptRoot -ArgumentList @('-B','runner.py','serve') -RedirectStandardError "$dir\startup-$([guid]::NewGuid()).txt" -PassThru
  Start-Sleep -Seconds 2
  if($proc.HasExited){throw "Worker exited. Check startup logs in $dir for details."}
  Write-Output "Started worker $($proc.Id)"
  $stage=Join-Path $PSScriptRoot 'project-previews'
  if((Test-Path -LiteralPath "$stage\stage_worker.py" -PathType Leaf) -and (Test-Path -LiteralPath "$stage\recipes.py" -PathType Leaf)){
    $stageProc=Start-Process -FilePath $python -WindowStyle Hidden -WorkingDirectory $stage -ArgumentList @('-B','stage_worker.py') -RedirectStandardError "$dir\stage-startup-$([guid]::NewGuid()).txt" -PassThru
    Write-Output "Requested project preview controller $($stageProc.Id)"
  }
  $Action='Status'
}
if($Action -eq 'Register'){
  if(!$SshAlias -or $SshAlias -eq 'local'){throw 'Use -SshAlias with a trusted SSH config entry.'}
  & ssh.exe -T -o BatchMode=yes -o StrictHostKeyChecking=yes -o ClearAllForwardings=yes -o ForwardAgent=no -o ConnectTimeout=10 $SshAlias 'test "$(id -un)" = claudedev && test "$(id -Gn)" = claudedev && test ! -w /var/run/docker.sock && test -x ~/.local/bin/local-check'
  if($LASTEXITCODE){throw 'Check SSH access and install the relay first.'}
  $file=Join-Path $PSScriptRoot 'hosts.json'
  $config=Get-Content -Raw -LiteralPath $file | ConvertFrom-Json
  if($config.hosts -notcontains $SshAlias){
    $config.hosts=@($config.hosts)+@($SshAlias)
    [IO.File]::WriteAllText($file,($config|ConvertTo-Json))
  }
  Write-Output "Registered $SshAlias"
  return
}
if($Action -eq 'Submit'){
  if(!$Project){throw 'Use -Project with a name from List.'}
  $flags=@()
  if($FailFast){$flags+='--fail-fast'}
  & $python -B $scriptPath submit $Project $Suite @flags
}else{
  & $python -B $scriptPath $Action.ToLowerInvariant()
}
if($LASTEXITCODE){throw "Worker $Action failed."}
if($Action -eq 'Status' -and (Test-Path -LiteralPath "$PSScriptRoot\state\project-previews\status.json")){
  Get-Content -LiteralPath "$PSScriptRoot\state\project-previews\status.json" -Raw
}
