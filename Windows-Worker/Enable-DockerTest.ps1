#requires -Version 7.0
[CmdletBinding()]
param(
 [Parameter(Mandatory)][ValidatePattern('^[a-z0-9][a-z0-9_-]{0,62}$')][string]$Project,
 [Parameter(Mandatory)][ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_.-]*$')][string]$SshAlias,
 [Parameter(Mandatory)][ValidatePattern('^[a-z][a-z0-9_-]{0,30}$')][string]$Name,
 [hashtable]$Profile,
 [switch]$Disable
)
$ErrorActionPreference='Stop'
$file=Join-Path $PSScriptRoot 'projects.json'
$original=[IO.File]::ReadAllText($file)
$projects=$original | ConvertFrom-Json -AsHashtable
$hosts=Get-Content -LiteralPath (Join-Path $PSScriptRoot 'hosts.json') -Raw | ConvertFrom-Json
if($hosts.hosts -cnotcontains $SshAlias -or !$projects.Contains($Project)){throw 'Register the project and host first.'}
$slug=$projects[$Project].slug
if($slug -notmatch '^[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+$'){throw 'Invalid registration.'}
if(!$projects[$Project].Contains('dockerTests')){$projects[$Project].dockerTests=@{}}
$map=$projects[$Project].dockerTests
if($map.Contains($Name) -and $map[$Name].host -cne $SshAlias){throw 'Choose a different suite name for this host.'}
if($Disable){
 $mode='off'
 $null=$map.Remove($Name)
}else{
 $mode='on'
 if(!$Profile){throw 'Provide a local profile.'}
 $Profile.host=$SshAlias
 $Profile|ConvertTo-Json -Depth 8 -Compress|python.exe -B -c "import sys,json;sys.path.insert(0,sys.argv[1]);import docker_jobs;docker_jobs.validate(json.load(sys.stdin))" $PSScriptRoot
 if($LASTEXITCODE){throw 'Invalid Docker test profile.'}
 $map[$Name]=$Profile
}
function Save-WorkerProfiles {
 if([IO.File]::ReadAllText($file) -cne $original){throw 'Registration changed. Inspect the current profile.'}
 $tmp=$file+'.'+[guid]::NewGuid().ToString('N')
 [IO.File]::WriteAllText($tmp,($projects|ConvertTo-Json -Depth 12))
 [IO.File]::Move($tmp,$file,$true)
}
if($Disable){Save-WorkerProfiles}
& ssh.exe -T -o StrictHostKeyChecking=yes -o BatchMode=yes -o ForwardAgent=no -o ClearAllForwardings=yes -o ConnectTimeout=12 $SshAlias '~/.local/bin/local-check docker-config' $Project $slug $Name $mode
if($LASTEXITCODE){throw 'Remote registration failed. Verify the relay and host.'}
if(!$Disable){Save-WorkerProfiles}
Write-Output "Docker suite $Name $mode for $Project on the Windows worker."
