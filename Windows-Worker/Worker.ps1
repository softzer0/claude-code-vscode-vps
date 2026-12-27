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
  [switch]$OnDemand,
  [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_.-]*$')]
  [string]$SshAlias,
  [ValidatePattern('^(?:100|[1-9]?[0-9])$')][string]$Priority='50',
  [ValidatePattern('^(?:[0-9a-f]{16}|[0-9a-f]{32})$')][string]$JobId,
  [string]$Target
)
$ErrorActionPreference='Stop'
if($PSBoundParameters.ContainsKey('Target') -and ($Action -ne 'Submit' -or !$Target)){throw 'Use -Target with Submit and a repository-relative file.'}
if($OnDemand -and ($Action -ne 'Start' -or !$ListenerOnly)){throw 'On-demand recovery requires Start -ListenerOnly.'}
$scriptPath=Join-Path $PSScriptRoot 'runner.py'
$python=(Get-Command python.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
if($Action -in 'Start','Reload'){
  $dir=Join-Path $PSScriptRoot 'state'
  if(!(Test-Path -LiteralPath $dir -PathType Container)){
    if(Test-Path -LiteralPath "$PSScriptRoot\storage.local.json"){throw 'Worker storage unavailable. Check the configured volume.'}
    New-Item -ItemType Directory -Path $dir | Out-Null
  }
  $launch=[guid]::NewGuid().ToString('N')
  $log=Join-Path $dir "startup-$launch.txt"
  $statusPath=Join-Path $dir 'status.json'
  $arguments='-B "{0}" serve {1}' -f $scriptPath,$launch
  if($OnDemand){$arguments+=' --on-demand'}
  if($Action -eq 'Reload'){
    $prior=Get-Content -LiteralPath $statusPath -Raw | ConvertFrom-Json
    if(!$prior.canReload -or $prior.active.Count -or $prior.draining.Count -or $prior.launchId -cnotmatch '^[0-9a-f]{32}$'){
      throw 'Reload requires a compatible listener with no managed container jobs. Native checks can keep running.'
    }
    $arguments+=' '+$prior.launchId
    $ListenerOnly=$true
  }
  # Launch locally through Windows Management Instrumentation in the caller's
  # account. Keep the listener out of the editor, terminal and Explorer trees.
  # WMI has a job of its own, so explicitly request a separate process.
  $breakawayFromJob=0x01000000
  $noWindow=0x08000000
  $newProcessGroup=0x00000200
  $startup=New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{
    ShowWindow=[uint16]0
    CreateFlags=[uint32]($breakawayFromJob -bor $noWindow -bor $newProcessGroup)
  }
  $created=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
    CommandLine=('"'+$python+'" '+$arguments)
    CurrentDirectory=$PSScriptRoot
    ProcessStartupInformation=$startup
  }
  if($created.ReturnValue -ne 0 -or !$created.ProcessId){
    throw "Windows could not start the detached listener (Win32_Process.Create code $($created.ReturnValue)). Check local WMI permissions."
  }
  # A successful Create only means Windows accepted the launch. Require the
  # new listener's own heartbeat, including during a cooperative reload.
  $snapshot=$null
  $deadline=[DateTime]::UtcNow.AddSeconds(30)
  do {
    Start-Sleep -Milliseconds 250
    if((Test-Path -LiteralPath $log) -and (Get-Item -LiteralPath $log).Length){break}
    try {$snapshot=Get-Content -LiteralPath $statusPath -Raw -ErrorAction Stop | ConvertFrom-Json}
    catch [System.IO.IOException] {continue}
    catch [System.Management.Automation.ItemNotFoundException] {continue}
    if($snapshot.launchId -ceq $launch){break}
  } while([DateTime]::UtcNow -lt $deadline)
  if($snapshot.launchId -cne $launch -or $snapshot.pid -ne $created.ProcessId){
    throw "No matching startup confirmation for worker $($created.ProcessId). Check $log and run Worker.ps1 Status."
  }
  Write-Output "Started detached worker $($snapshot.pid)"
  if($OnDemand){return}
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
  if($Target){$flags+=@('--target',$Target)}
  if($FailFast){$flags+='--fail-fast'}
  & $python -B $scriptPath submit $Project $Suite @flags --priority $Priority --size $Size.ToLowerInvariant()
}else{
  & $python -B $scriptPath $Action.ToLowerInvariant()
}
if($LASTEXITCODE){throw "Worker $Action failed."}
if($Action -eq 'Status' -and (Test-Path -LiteralPath "$PSScriptRoot\state\project-previews\status.json")){
  Get-Content -LiteralPath "$PSScriptRoot\state\project-previews\status.json" -Raw
}
