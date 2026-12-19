[CmdletBinding(SupportsShouldProcess,ConfirmImpact='High')]
param(
  [Parameter(Mandatory)][ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_.-]*$')][string]$AdminAlias,
  [Parameter(Mandatory)][string]$PublicKey
)
$ErrorActionPreference='Stop'
$UserName='claudedev'
if($AdminAlias -eq 'deploy' -or !$PublicKey.EndsWith('.pub')){throw 'Supply an admin alias and a .pub file.'}
$line=[IO.File]::ReadAllText((Resolve-Path -LiteralPath $PublicKey).Path).Trim()
if($line -cnotmatch '^ssh-ed25519 ([A-Za-z0-9+/]{68})(?: [^\r\n]*)?$'){throw 'Expected one OpenSSH Ed25519 public key.'}
$blob=$Matches[1]
& ssh-keygen.exe -lf $PublicKey
if($LASTEXITCODE){throw 'Invalid key.'}
if(!$PSCmdlet.ShouldProcess($AdminAlias,"Create new Linux user $UserName with the displayed public key")){return}
$src=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'create-user.sh')).Replace("`r","")
$sizing=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'resource-budget.py')).Replace("`r","")
$src=$src.Replace('# INSERT_RESOURCE_BUDGET',$sizing)
$remote='if test "$(id -u)" = 0; then exec bash -s -- '+$UserName+' '+$blob+'; else exec sudo -n /bin/bash -s -- '+$UserName+' '+$blob+'; fi'
$src | ssh.exe -T -o StrictHostKeyChecking=yes -o BatchMode=yes -o ForwardAgent=no -o ClearAllForwardings=yes -o ConnectTimeout=12 $AdminAlias ("tr -d '\r' | ( " + $remote + " )")
if($LASTEXITCODE){throw 'Provisioning stopped. Check the admin login, sudo rights and account state before retrying.'}
