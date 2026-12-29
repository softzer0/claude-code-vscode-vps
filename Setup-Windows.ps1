[CmdletBinding()]
param([switch]$Start,[switch]$CheckOnly,[switch]$SkipClaudeWake,[switch]$SkipLocalQueue,[switch]$AllowWorkerCommands,
      [ValidateSet('auto','off')][string]$DockerMemoryReclaim,
      [ValidateSet('off','keep')][string]$ScoutBackgroundIndexing='off',
      [string]$StorageRoot,[switch]$DeveloperCaches,[string[]]$TestTempVariable=@(),[switch]$AntigravityWake)
$ErrorActionPreference='Stop'
if($env:OS -ne 'Windows_NT'){throw 'Use Windows for this script.'}
if($AllowWorkerCommands -and (!$Start -or $SkipLocalQueue -or !(Test-Path -LiteralPath "$HOME\.claude" -PathType Container))){
  throw '-AllowWorkerCommands requires -Start and an existing local Claude installation with queue integration enabled.'
}
$missing=@()
foreach($program in 'ssh.exe','ssh-keygen.exe','ssh-add.exe','git.exe','pwsh.exe','python.exe','docker.exe'){
  if(!(Get-Command $program -ErrorAction SilentlyContinue)){$missing+=$program}
}
if($missing.Count){throw ("Install the missing tools and reopen PowerShell. Missing "+($missing -join ', ')+". See Windows-Worker/README.md.")}
$python=(Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
& $python -B -c "import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)"
if($LASTEXITCODE){throw 'Install Python 3.11 or later on PATH.'}
if((Get-Service ssh-agent -ErrorAction SilentlyContinue).Status -ne 'Running'){Write-Warning 'Start the Windows OpenSSH agent before creating a passphrase-protected development login.'}
$endpoint=& docker.exe context inspect desktop-linux --format '{{.Endpoints.docker.Host}}'
if($LASTEXITCODE -or $endpoint -notmatch '^npipe://'){throw 'Start local Docker Desktop with Linux containers and the desktop-linux context.'}
$engine=& docker.exe --context desktop-linux info --format '{{.Name}}/{{.OSType}}'
if($LASTEXITCODE -or $engine -ne 'docker-desktop/linux'){throw 'Expected a local Docker Desktop Linux engine.'}
$folder=Join-Path $PSScriptRoot 'Windows-Worker'
if($StorageRoot){
  & "$folder\Set-Storage.ps1" -StorageRoot $StorageRoot -DeveloperCaches:$DeveloperCaches -TestTempVariable $TestTempVariable -CheckOnly:$CheckOnly
}elseif($DeveloperCaches -or $TestTempVariable){throw 'Specify -StorageRoot for build storage options.'}
foreach($name in 'hosts.json','projects.json'){
  $path=Join-Path $folder $name
  if(Test-Path -LiteralPath $path){
    $null=(Get-Content -Raw -LiteralPath $path | ConvertFrom-Json)
    Write-Output "Existing $name retained."
  }elseif(!$CheckOnly){
    $data=if($name -eq 'hosts.json'){'{"hosts":[],"maxJobs":"auto"}'}else{'{}'}
    [IO.File]::WriteAllText($path,$data)
  }
}
if($CheckOnly){Write-Output 'Prerequisites available. Nothing changed.';return}
& $python -I -B -S "$folder\scout_setup.py" $ScoutBackgroundIndexing.ToLowerInvariant()
if($LASTEXITCODE){throw 'Could not configure the Docker Desktop background indexing preference.'}
if($DockerMemoryReclaim){
  $path=Join-Path $folder 'hosts.json'
  $config=Get-Content -Raw -LiteralPath $path | ConvertFrom-Json
  $config | Add-Member -Force -NotePropertyName dockerMemoryReclaim -NotePropertyValue ($DockerMemoryReclaim -eq 'auto')
  $tmp="$path.$([guid]::NewGuid().ToString('N')).tmp"
  [IO.File]::WriteAllText($tmp,($config | ConvertTo-Json -Depth 32))
  [IO.File]::Replace($tmp,$path,[NullString]::Value)
}
$image=& docker.exe --context desktop-linux image ls --quiet node:24-bookworm
if($LASTEXITCODE){throw 'Cannot inspect Docker images.'}
if(!$image){& docker.exe --context desktop-linux pull node:24-bookworm; if($LASTEXITCODE){throw 'Cannot prepare the Node image.'}}
& docker.exe --context desktop-linux run --rm --network none --cap-drop ALL --user node --memory=128m node:24-bookworm node -v
if($LASTEXITCODE){throw 'Offline container check failed.'}
if(!$SkipClaudeWake){
  & (Join-Path $PSScriptRoot 'VPS-Setup\ClaudeWake\wake.ps1') install
}
if($AntigravityWake){
  & $python -I -B -S (Join-Path $PSScriptRoot 'AntigravityWake\wake.py') install
  if($LASTEXITCODE){throw 'AntigravityWake installation failed.'}
}
if($Start){
  & "$folder\Worker.ps1" Start
  if(!$SkipLocalQueue -and (Test-Path -LiteralPath "$HOME\.claude" -PathType Container)){
    $hookOptions=@()
    if($AllowWorkerCommands){$hookOptions+='--allow-worker'}
    & $python -I -B -S "$folder\local_slots.py" enable @hookOptions
    if($LASTEXITCODE){throw 'Worker started, but Claude queue setup failed.'}
  }
}
else{Write-Output 'Worker ready. Use .\Windows-Worker\Worker.ps1 Start to begin polling.'}
