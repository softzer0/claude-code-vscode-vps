[CmdletBinding()]
param(
  [ValidateSet('install','scan','check','list','disable','fire')][string]$Action='scan',
  [ValidatePattern('^([01][0-9]|2[0-3]):[0-5][0-9]\z')][string]$At
)
$ErrorActionPreference='Stop'
$name='ClaudeWake'
if($Action -eq 'list'){
  Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue | Get-ScheduledTaskInfo
  return
}
if($Action -eq 'disable'){Disable-ScheduledTask -TaskName $name;return}
$python=(Get-Command python.exe -CommandType Application|Select-Object -First 1).Source
$file=Join-Path $PSScriptRoot 'wake.py'
if($Action -ne 'install'){
  & $python -I -B $file $Action
  if($LASTEXITCODE){throw 'ClaudeWake failed.'}
  return
}
if(Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue){
  Write-Output 'Existing ClaudeWake task retained, including any disabled schedule.'
  return
}
$pythonw=Join-Path (Split-Path $python) 'pythonw.exe'
if(!(Test-Path -LiteralPath $pythonw -PathType Leaf)){throw 'ClaudeWake requires pythonw.exe. Install Python or use -SkipClaudeWake.'}
$now=Get-Date
if($At){
  $when=$now.Date.Add([timespan]::ParseExact($At,'hh\:mm',[cultureinfo]::InvariantCulture))
  if($when -le $now){$when=$when.AddDays(1)}
  $interval=New-TimeSpan -Hours 5
  $mode='fire'
}else{
  $when=$now.AddMinutes(1)
  $interval=New-TimeSpan -Minutes 1
  $mode='auto'
}
$folder=Join-Path $HOME '.claude\shared\wake'
New-Item -ItemType Directory -Force -Path $folder | Out-Null
$target=Join-Path $folder 'wake.py'
if(Test-Path -LiteralPath $target){
  if((Get-FileHash -LiteralPath $file).Hash -ne (Get-FileHash -LiteralPath $target).Hash){throw 'Different existing ClaudeWake helper. No files replaced.'}
}else{[IO.File]::Copy($file,$target,$false)}
$task=New-ScheduledTaskAction -Execute $pythonw -Argument ('-I -B "' + $target + '" ' + $mode)
$trigger=New-ScheduledTaskTrigger -Once -At $when -RepetitionInterval $interval -RepetitionDuration (New-TimeSpan -Days 3650)
$settings=New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -Priority 4 -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
Register-ScheduledTask -TaskName $name -Action $task -Trigger $trigger -Settings $settings | Out-Null
Get-ScheduledTaskInfo -TaskName $name
