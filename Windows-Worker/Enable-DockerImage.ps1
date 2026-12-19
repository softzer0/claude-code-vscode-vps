#requires -Version 7.0
[CmdletBinding()]
param(
 [Parameter(Mandatory)][ValidatePattern('^[a-z0-9][a-z0-9_-]{0,62}$')][string]$Project,
 [Parameter(Mandatory)][ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_.-]*$')][string]$SshAlias,
 [Parameter(Mandatory)][string]$Image,
 [switch]$Network,
 [switch]$AllowSudo,
 [switch]$Disable
)
$ErrorActionPreference='Stop'
$file=Join-Path $PSScriptRoot 'projects.json'
$original=[IO.File]::ReadAllText($file)
$projects=$original | ConvertFrom-Json -AsHashtable
$hosts=Get-Content -LiteralPath (Join-Path $PSScriptRoot 'hosts.json') -Raw | ConvertFrom-Json
if($hosts.hosts -cnotcontains $SshAlias -or !$projects.Contains($Project) -or
   !$projects[$Project].dockerDiscovery -or !$projects[$Project].dockerDiscovery.Contains($SshAlias)){
 throw 'Register the project and SSH alias first.'
}
$grants=$projects[$Project].dockerDiscovery[$SshAlias]
if($Image -cnotmatch '\A[a-z0-9][a-z0-9._/-]{0,160}(?::[a-zA-Z0-9_.-]{1,80})?@sha256:[a-f0-9]{64}\z'){
 throw 'Supply a reviewed Linux image pinned by digest, such as repository:tag@sha256:...'
}
if($Disable){
 if($Network -or $AllowSudo){throw 'Disable cannot be combined with additional permissions.'}
 $null=$grants.Remove($Image)
}else{
 $grants[$Image]=@{network=[bool]$Network;sudo=[bool]$AllowSudo}
}
if($grants.Count -gt 28){throw 'Too many additional images for this project and host.'}
if([IO.File]::ReadAllText($file) -cne $original){throw 'Project registration changed. Retry.'}
$tmp=$file+'.'+[guid]::NewGuid().ToString('N')
[IO.File]::WriteAllText($tmp,($projects|ConvertTo-Json -Depth 14))
[IO.File]::Move($tmp,$file,$true)
Write-Output "Updated Docker image permissions for $Project on $SshAlias. The next job will use this policy."
