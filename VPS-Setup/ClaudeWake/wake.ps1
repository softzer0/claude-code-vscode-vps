[CmdletBinding()]
param(
  [ValidateSet('install','scan','check','list','disable','fire')][string]$Action='scan',
  [ValidatePattern('^([01]\d|2[0-3]):[0-5]\d$')][string]$At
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
if(!$At){throw 'Supply a time in HH:MM format.'}
if(Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue){throw 'A ClaudeWake task already exists. Review the existing task first.'}
& $python -I -B $file check
if($LASTEXITCODE){throw 'Claude Code CLI unavailable.'}
$when=[datetime]::Today.Add([timespan]::Parse($At))
if($when -le (Get-Date)){$when=$when.AddDays(1)}
$folder=Join-Path $HOME '.claude\shared\wake'
New-Item -ItemType Directory -Force -Path $folder | Out-Null
$target=Join-Path $folder 'wake.py'
if($file -ne $target){Copy-Item -LiteralPath $file -Destination $target}
$task=New-ScheduledTaskAction -Execute (Join-Path (Split-Path $python) 'pythonw.exe') -Argument ('-I -B "' + $target + '" fire')
$trigger=New-ScheduledTaskTrigger -Once -At $when -RepetitionInterval (New-TimeSpan -Hours 5) -RepetitionDuration (New-TimeSpan -Days 3650)
$settings=New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -Priority 4 -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
Register-ScheduledTask -TaskName $name -Action $task -Trigger $trigger -Settings $settings | Out-Null
Get-ScheduledTaskInfo -TaskName $name
