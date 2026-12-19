[CmdletBinding()]
param()
$ErrorActionPreference='Stop'
$engine=& docker.exe --context desktop-linux info --format '{{.Name}}/{{.OSType}}'
if($LASTEXITCODE -or $engine -ne 'docker-desktop/linux'){throw 'Start the local Docker Desktop Linux engine.'}
# The build receives the Dockerfile alone. No checkout or worker data is sent.
Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'Dockerfile.layout') |
  docker.exe --context desktop-linux build --progress=plain -t claude-dev-layout:node24 -
if($LASTEXITCODE){throw 'Browser image build failed.'}
& docker.exe --context desktop-linux run --rm --network=none --user=1000:1000 --cap-drop=ALL --security-opt=no-new-privileges --memory=256m --cpus=1 claude-dev-layout:node24 chromium --version
if($LASTEXITCODE){throw 'Chromium verification failed.'}
