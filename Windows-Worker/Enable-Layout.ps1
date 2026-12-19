#requires -Version 7.0
[CmdletBinding()]
param(
 [Parameter(Mandatory)][ValidatePattern('^[a-z0-9][a-z0-9_-]{0,62}$')][string]$Project,
 [Parameter(Mandatory)][ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_.-]*$')][string]$SshAlias,
 [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_:.-]{0,62}$')][string]$Script='layout',
 [ValidatePattern('^(?:@[a-zA-Z0-9][a-zA-Z0-9_.-]*/)?[a-zA-Z0-9][a-zA-Z0-9_.-]*$')][string]$Package,
 [ValidatePattern('^[A-Z][A-Z0-9_]{1,79}$')][string]$BrowserEnv,
 [ValidatePattern('^[A-Z][A-Z0-9_]{1,79}$')][string]$TmpEnv,
 [switch]$Disable
)
$ErrorActionPreference='Stop'
$file=Join-Path $PSScriptRoot 'projects.json'
$original=[IO.File]::ReadAllText($file)
$projects=$original | ConvertFrom-Json -AsHashtable
$hosts=Get-Content -LiteralPath (Join-Path $PSScriptRoot 'hosts.json') -Raw|ConvertFrom-Json
if($hosts.hosts -cnotcontains $SshAlias -or !$projects.Contains($Project)){throw 'Register the project and host first.'}
$slug=$projects[$Project].slug
if($slug -notmatch '^[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+$'){throw 'Invalid registration.'}
if($Disable){
 $mode='off'
 $null=$projects[$Project].Remove('layout')
}else{
 $mode='on'
 & docker.exe --context desktop-linux image inspect claude-dev-layout:node24 --format '{{.Id}}' | Out-Null
 if($LASTEXITCODE){throw 'Run Install-Layout.ps1 once first.'}
 $settings=@{script=$Script}
 if($Package){$settings.package=$Package}
 if($BrowserEnv){$settings.browserEnv=$BrowserEnv}
 if($TmpEnv){$settings.tmpEnv=$TmpEnv}
 $settings|ConvertTo-Json -Compress | python.exe -B -c "import sys,json;sys.path.insert(0,sys.argv[1]);import runner;sys.exit(runner.layout_settings({'layout':json.load(sys.stdin)}) is None)" $PSScriptRoot
 if($LASTEXITCODE){throw 'Invalid layout settings.'}
 $projects[$Project].layout=$settings
}
& ssh.exe -T -o StrictHostKeyChecking=yes -o BatchMode=yes -o ForwardAgent=no -o ClearAllForwardings=yes -o ConnectTimeout=12 $SshAlias '~/.local/bin/local-check layout-config' $Project $slug $mode
if($LASTEXITCODE){throw 'Check the SSH host, project and relay version.'}
if([IO.File]::ReadAllText($file) -cne $original){throw 'Registration changed. Run the command again.'}
$tmp=$file+'.'+[guid]::NewGuid().ToString('N')
[IO.File]::WriteAllText($tmp,($projects|ConvertTo-Json -Depth 10))
[IO.File]::Move($tmp,$file,$true)
Write-Output "Layout $mode for $Project on the Windows worker."
