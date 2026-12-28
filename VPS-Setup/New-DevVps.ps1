#requires -Version 7.0
[CmdletBinding(SupportsShouldProcess,ConfirmImpact='High')]
param(
  [Parameter(Mandatory)][ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_.-]*$')][string]$AdminAlias,
  [Parameter(Mandatory)][ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_.-]*$')][string]$SshAlias,
  [switch]$SkipClaudeWake,
  [switch]$AllowWorkerCommands,
  [switch]$SkipClaudeCode
)
$ErrorActionPreference='Stop'
function Get-DevSshTarget([string]$Name){
  $lines=& ssh -G $Name
  if($LASTEXITCODE){throw 'Cannot read SSH config.'}
  $result=@{}
  foreach($line in $lines){
    if($line -match '^(hostname|port|user|identityfile) (.+)$'){
      $result[$Matches[1]]+=@($Matches[2])
    }
  }
  return $result
}
$admin=Get-DevSshTarget $AdminAlias
$dev=Get-DevSshTarget $SshAlias
if($dev.user[0] -cne 'claudedev' -or $admin.user[0] -in 'claudedev','deploy' -or $admin.hostname[0] -ne $dev.hostname[0] -or $admin.port[0] -ne $dev.port[0]){
  throw 'Use an administrator and a separate claudedev alias on the same host and port.'
}
$key=Join-Path $HOME ".ssh\$SshAlias-ed25519"
if($dev.identityfile.Count -ne 1 -or $dev.identityfile[0].Replace('\','/').Replace('~/',$HOME.Replace('\','/')+'/') -ne $key.Replace('\','/')){
  throw "Set IdentityFile ~/.ssh/$SshAlias-ed25519 on the development alias only."
}
if((Test-Path -LiteralPath $key) -or (Test-Path -LiteralPath "$key.pub")){throw 'This installer requires a fresh alias and key. Use Setup-Vps.ps1 for an already created developer.'}
$plan="Create claudedev, create a new key for $SshAlias and install the base tools and queue"
if(!$SkipClaudeCode){$plan+=', install Claude Code on first Remote SSH connection'}
if(!$SkipClaudeWake){$plan+=', enable ClaudeWake after recorded usage resets'}
if($AllowWorkerCommands){$plan+=', allow Claude to run the installed queue commands'}
if(!$PSCmdlet.ShouldProcess($AdminAlias,$plan)){return}
& ssh-keygen -t ed25519 -f $key -C $SshAlias
if($LASTEXITCODE){throw 'Key generation failed.'}
& "$PSScriptRoot\New-DevUser.ps1" -AdminAlias $AdminAlias -PublicKey "$key.pub" -Confirm:$false
if(($IsWindows -and (Get-Service ssh-agent -ErrorAction SilentlyContinue).Status -eq 'Running') -or (!$IsWindows -and $env:SSH_AUTH_SOCK)){
  & ssh-add $key
  if($LASTEXITCODE){throw 'Load the key in your SSH agent and continue with Base.'}
}
& "$PSScriptRoot\Setup-Vps.ps1" -SshAlias $SshAlias -Step Base -SkipClaudeWake:$SkipClaudeWake -SkipClaudeCode:$SkipClaudeCode -AllowWorkerCommands:$AllowWorkerCommands
if($IsWindows){
  & "$PSScriptRoot\..\Windows-Worker\Worker.ps1" Register -SshAlias $SshAlias
}else{
  Write-Output "Register a worker from the repository root with sh Setup-Unix.sh --register $SshAlias PROJECT OWNER/REPO"
}
Write-Output "Ready for Remote SSH on $SshAlias as claudedev. Sign in individually for each service."
