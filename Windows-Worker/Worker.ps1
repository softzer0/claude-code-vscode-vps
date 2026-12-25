[CmdletBinding()]
param(
  [ValidateSet('Start','Reload','Status','Stop','Submit','List','Register','Queue','Priority','Mode')]
  [string]$Action='Status',
  [string]$Project,
  [ValidateSet('throughput','balanced','conservative')][string]$SchedulingMode,
  [string]$Suite='test',
  [ValidateSet('small','normal','large')][string]$Size='normal',
  [switch]$FailFast,
  [switch]$ListenerOnly,
  [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_.-]*$')]
  [string]$SshAlias,
  [ValidatePattern('^(?:100|[1-9]?[0-9])$')][string]$Priority='50',
  [ValidatePattern('^(?:[0-9a-f]{16}|[0-9a-f]{32})$')][string]$JobId
)
$ErrorActionPreference='Stop'
$scriptPath=Join-Path $PSScriptRoot 'runner.py'
$python=(Get-Command python.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
if($Action -in 'Start','Reload'){
  $dir=Join-Path $PSScriptRoot 'state'
  if(!(Test-Path -LiteralPath $dir -PathType Container)){
    if(Test-Path -LiteralPath "$PSScriptRoot\storage.local.json"){throw 'Worker storage unavailable. Check the configured volume.'}
    New-Item -ItemType Directory -Path $dir | Out-Null
  }
  # Use Explorer's desktop dispatch. Shell.Application.ShellExecute on its
  # own can still launch a child of the terminal or application being updated.
  $shell=New-Object -ComObject Shell.Application
  $hwnd=0
  $desktop=$shell.Windows().FindWindowSW(0,0,8,[ref]$hwnd,1).Document.Application
  if(!$desktop){throw 'Start the worker from a signed-in Windows desktop with Explorer running.'}
  $launch=[guid]::NewGuid().ToString('N')
  $log=Join-Path $dir "startup-$launch.txt"
  $statusPath=Join-Path $dir 'status.json'
  $arguments='-B "{0}" serve {1}' -f $scriptPath,$launch
  if($Action -eq 'Reload'){
    $prior=Get-Content -LiteralPath $statusPath -Raw | ConvertFrom-Json
    if(!$prior.canReload -or $prior.active.Count -or $prior.draining.Count -or $prior.launchId -cnotmatch '^[0-9a-f]{32}$'){
      throw 'Reload requires a compatible listener with no managed container jobs. Native checks can keep running.'
    }
    $arguments+=' '+$prior.launchId
    $ListenerOnly=$true
  }
  $desktop.ShellExecute($python,$arguments,$PSScriptRoot,'open',0)
  # ShellExecute has no process handle. Accept only this launch's first
  # heartbeat, never a leftover status file or a different running worker.
  $deadline=[DateTime]::UtcNow.AddSeconds(30)
  do {
    Start-Sleep -Milliseconds 250
    if((Test-Path -LiteralPath $log) -and (Get-Item -LiteralPath $log).Length){break}
    try {$snapshot=Get-Content -LiteralPath $statusPath -Raw -ErrorAction Stop | ConvertFrom-Json}
    catch [System.IO.IOException] {continue}
    catch [System.Management.Automation.ItemNotFoundException] {continue}
    if($snapshot.launchId -eq $launch){break}
  } while([DateTime]::UtcNow -lt $deadline)
  if($snapshot.launchId -ne $launch){throw "No worker startup confirmation. Check $log and run Worker.ps1 Status."}
  Write-Output "Started worker $($snapshot.pid) through Windows Explorer"
  $stage=Join-Path $PSScriptRoot 'project-previews'
  if(!$ListenerOnly -and (Test-Path -LiteralPath "$stage\stage_worker.py" -PathType Leaf) -and (Test-Path -LiteralPath "$stage\recipes.py" -PathType Leaf)){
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
if($Action -eq 'Mode'){
  $flags=@()
  if($SchedulingMode){$flags+=$SchedulingMode.ToLowerInvariant()}
  & $python -B $scriptPath mode @flags
}elseif($Action -in 'Queue','Priority'){
  $flags=@()
  if($Action -eq 'Priority'){
    if(!$JobId -or !$PSBoundParameters.ContainsKey('Priority')){throw 'Use Priority -JobId ID -Priority 0..100'}
    $flags+=@($JobId,[string]$Priority)
  }
  if($SshAlias){$flags+=@('--host',$SshAlias)}
  & $python -B $scriptPath $Action.ToLowerInvariant() @flags
}elseif($Action -eq 'Submit'){
  if(!$Project){throw 'Use -Project with a name from List.'}
  $flags=@()
  if($FailFast){$flags+='--fail-fast'}
  & $python -B $scriptPath submit $Project $Suite @flags --priority $Priority --size $Size.ToLowerInvariant()
}else{
  & $python -B $scriptPath $Action.ToLowerInvariant()
}
if($LASTEXITCODE){throw "Worker $Action failed."}
if($Action -eq 'Status' -and (Test-Path -LiteralPath "$PSScriptRoot\state\project-previews\status.json")){
  Get-Content -LiteralPath "$PSScriptRoot\state\project-previews\status.json" -Raw
}
