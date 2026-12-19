#requires -Version 7.0
[CmdletBinding()]
param(
 [Parameter(Mandatory)][ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_.-]*$')][string]$SshAlias,
 [Parameter(Mandatory)][ValidatePattern('^[a-z0-9][a-z0-9_-]{0,62}$')][string]$Name,
 [Parameter(Mandatory)][ValidatePattern('^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$')][string]$Repository,
 [ValidateSet('auto','npm','pnpm','runtime')][string]$Profile='auto',
 [ValidateSet(1024,2048,3072,5120)][int]$JobMiB=3072,
 [string]$LocalPath
)
$ErrorActionPreference='Stop'
$Name=$Name.ToLowerInvariant()
$Profile=$Profile.ToLowerInvariant()
$file=Join-Path $PSScriptRoot 'Windows-Worker\projects.json'
$trusted=Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'Windows-Worker\hosts.json') | ConvertFrom-Json
if($trusted.hosts -notcontains $SshAlias){throw 'Register the trusted SSH alias with the Windows worker first.'}
$projects=Get-Content -LiteralPath $file -Raw | ConvertFrom-Json -AsHashtable
if($projects.Contains($Name) -and ($projects[$Name].slug -ne $Repository -or $projects[$Name].profile -ne $Profile -or $projects[$Name].jobMiB -ne $JobMiB)){throw 'Existing mapping differs. Use a unique name.'}
if(!$projects.Contains($Name)){$projects[$Name]=@{slug=$Repository;profile=$Profile;jobMiB=$JobMiB}}
if(!$projects[$Name].Contains('dockerDiscovery')){$projects[$Name].dockerDiscovery=@{}}
if(!$projects[$Name].dockerDiscovery.Contains($SshAlias)){$projects[$Name].dockerDiscovery[$SshAlias]=@{}}
if($LocalPath){
  $p=(Resolve-Path -LiteralPath $LocalPath).Path
  $origin=& git.exe -C $p remote get-url origin
  if($LASTEXITCODE -or ($origin -replace '\.git$','') -notin "https://github.com/$Repository","git@github.com:$Repository"){throw 'Local repository does not match the supplied GitHub repository.'}
  $projects[$Name].path=$p
}
& ssh.exe -T -o StrictHostKeyChecking=yes -o BatchMode=yes -o ForwardAgent=no -o ClearAllForwardings=yes -o ConnectTimeout=12 $SshAlias '~/.local/bin/local-check register' $Name $Repository $Profile $JobMiB
if($LASTEXITCODE){throw 'Check the SSH development alias and installed relay.'}
$tmp=$file+'.'+[guid]::NewGuid().ToString('N')
[IO.File]::WriteAllText($tmp,($projects|ConvertTo-Json -Depth 8))
[IO.File]::Move($tmp,$file,$true)
Write-Output "Registered $Name. Run local-check test inside the corresponding clean SSH checkout."
Write-Output 'Docker discovery is active. Run local-check docker in the remote checkout to see the current revision.'
if($projects[$Name].path){
 & python.exe -B (Join-Path $PSScriptRoot 'Windows-Worker\docker_scan.py') $projects[$Name].path
 if($LASTEXITCODE){Write-Warning 'Local inventory unavailable. Discovery will run from the committed remote checkout.'}
}
