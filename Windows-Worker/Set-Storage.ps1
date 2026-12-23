#requires -Version 7.2
[CmdletBinding()]
param(
  [Parameter(Mandatory)][string]$StorageRoot,
  [switch]$DeveloperCaches,
  [switch]$UseInShell,
  [string[]]$TestTempVariable=@(),
  [string[]]$ArtifactPath=@(),
  [string]$PnpmStore,
  [switch]$CheckOnly
)
$ErrorActionPreference='Stop'
if(!$IsWindows){throw 'This installer uses Windows NTFS junctions.'}
$worker=[IO.Path]::GetFullPath($PSScriptRoot)
$settings=Join-Path $worker 'storage.local.json'
$state=Join-Path $worker 'state'
$utf8=[Text.UTF8Encoding]::new($false)

function Get-LocalDirectoryName([string]$Path){
  if($Path -notmatch '^[a-zA-Z]:[\\/]' -or $Path.Substring(2) -match '[:*?"<>|\x00-\x1f]'){throw 'Use an absolute local directory.'}
  $full=[IO.Path]::TrimEndingDirectorySeparator([IO.Path]::GetFullPath($Path))
  $disk=[IO.DriveInfo]::new([IO.Path]::GetPathRoot($full))
  if($full -eq $disk.Name -or $disk.DriveType -ne 'Fixed' -or $disk.DriveFormat -ne 'NTFS'){throw "Use a dedicated folder on a fixed NTFS disk: $Path"}
  return $full
}

function Assert-DirectPath([string]$Path){
  $part=[IO.DirectoryInfo]::new($Path)
  while($part){
    if($part.LinkTarget -or ($part.Exists -and ($part.Attributes -band [IO.FileAttributes]::ReparsePoint))){throw "Redirected path: $part"}
    $part=$part.Parent
  }
}

function New-PrivateDirectory([string]$Path){
  Assert-DirectPath $Path
  if(!(Test-Path -LiteralPath $Path)){
    $acl=[Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true,$false)
    $user=[Security.Principal.WindowsIdentity]::GetCurrent().User
    foreach($sid in @($user,[Security.Principal.SecurityIdentifier]::new('S-1-5-18'),[Security.Principal.SecurityIdentifier]::new('S-1-5-32-544'))){
      $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($sid,'FullControl','ContainerInherit,ObjectInherit','None','Allow'))
    }
    [IO.FileSystemAclExtensions]::Create([IO.DirectoryInfo]::new($Path),$acl)
  }
}

function Assert-CopySource([string]$Path){
  # Refuse nested checkouts and links. Never copy through a dependency junction.
  & python.exe -I -B -S -c @'
import os,sys
todo=[sys.argv[1]]
while todo:
    with os.scandir(todo.pop()) as items:
        for item in items:
            if item.name.lower()=='.git' or item.stat(follow_symlinks=False).st_file_attributes & 1024:
                sys.exit('Checkout or link inside '+item.path)
            if item.is_dir():todo.append(item.path)
'@ $Path
  if($LASTEXITCODE){throw "Unsafe or unreadable tree: $Path"}
}

function Move-GeneratedDirectory([string]$Path,[string]$Target){
  $src=Get-LocalDirectoryName $Path
  $dst=Get-LocalDirectoryName $Target
  if(!$dst.StartsWith($homeDir+'\',[StringComparison]::OrdinalIgnoreCase) -or
    ($homeDir+'\').StartsWith($src+'\',[StringComparison]::OrdinalIgnoreCase) -or
    ($src+'\').StartsWith($homeDir+'\',[StringComparison]::OrdinalIgnoreCase)){throw 'Overlapping paths.'}
  Assert-DirectPath (Split-Path -Parent $src)
  Assert-DirectPath $dst
  if($src -ne $state -and ($worker+'\').StartsWith($src+'\',[StringComparison]::OrdinalIgnoreCase)){throw 'Cannot relocate the installation.'}
  $dir=[IO.DirectoryInfo]::new($src)
  if($dir.LinkTarget){
    if($dir.Exists -and $dir.ResolveLinkTarget($true).FullName -eq $dst){Write-Output "Already linked $src";return}
    throw "Existing link does not match: $src"
  }
  Assert-DirectPath $src
  if(!(Test-Path -LiteralPath $dir.Parent.FullName -PathType Container)){throw "Missing parent of $src"}
  if(!$dir.Exists -and $src -ne $state){throw "Missing output directory: $src"}
  if($dir.Exists){Assert-CopySource $src}
  if(Test-Path -LiteralPath $dst){throw "Destination already exists. Verify it before retrying: $dst"}
  if($CheckOnly){Write-Output "Would redirect $src to $dst";return}
  $previous=$null
  if($dir.Exists){
    $recovery=Join-Path $worker 'storage-recovery'
    if([IO.Path]::GetPathRoot($src) -ne [IO.Path]::GetPathRoot($recovery)){
      $recovery=Join-Path $dir.Parent.FullName '.build-storage-recovery'
    }
    New-PrivateDirectory $recovery
    $prior=Join-Path $recovery ($dir.Name+'-'+[guid]::NewGuid().ToString('N'))
    if(($recovery+'\').StartsWith($src+'\',[StringComparison]::OrdinalIgnoreCase)){throw 'Recovery overlaps source.'}
    $options=@('/E','/XJ','/COPY:DAT','/DCOPY:DAT','/R:1','/W:1','/NFL','/NDL','/NP','/NJH','/NJS','/MT:2')
    & robocopy.exe $src $dst @options
    if($LASTEXITCODE -ge 2){throw "Copy incomplete or unrelated files at $dst. Source retained."}
    & robocopy.exe $src $dst @options /L
    if($LASTEXITCODE){throw "Source changed, retry when idle: $src"}
    Assert-DirectPath $src
    Assert-DirectPath $prior
    [IO.Directory]::Move($src,$prior)
    $previous=$prior
  }else{
    [void][IO.Directory]::CreateDirectory($dst)
  }
  try {
    New-Item -ItemType Junction -Path $src -Target $dst | Out-Null
    if([IO.DirectoryInfo]::new($src).ResolveLinkTarget($true).FullName -ne $dst){throw 'Junction check failed'}
  }catch{
    if($previous -and !(Test-Path -LiteralPath $src)){[IO.Directory]::Move($previous,$src)}
    throw
  }
  Write-Output "Linked $src to $dst"
  if($previous){Write-Output "Original retained at $previous"}
}

$homeDir=Get-LocalDirectoryName $StorageRoot
Assert-DirectPath $homeDir
Assert-DirectPath $worker
if(($worker+'\').StartsWith($homeDir+'\',[StringComparison]::OrdinalIgnoreCase) -or
   ($homeDir+'\').StartsWith($worker+'\',[StringComparison]::OrdinalIgnoreCase)){throw 'Keep build storage outside the worker folder.'}
$registered=Test-Path -LiteralPath $settings -PathType Leaf
if($registered){
  if([IO.FileInfo]::new($settings).LinkTarget){throw 'Unexpected storage configuration link.'}
  $saved=Get-Content -Raw -LiteralPath $settings | ConvertFrom-Json
  if($saved.root -ne $homeDir){throw 'A different volume is already configured.'}
  if(!$PSBoundParameters.ContainsKey('TestTempVariable') -or !$TestTempVariable){$TestTempVariable=@($saved.testTemp)}
  $current=[IO.DirectoryInfo]::new($state)
  if(!$current.Exists -or !$current.LinkTarget -or $current.ResolveLinkTarget($true).FullName -ne (Join-Path $homeDir 'state')){
    throw 'The worker state junction is missing or the storage volume changed.'
  }
}elseif(Test-Path -LiteralPath $state){
  if(Test-Path -LiteralPath "$state\status.json"){throw 'Stop the listener and wait for managed jobs to drain before moving state.'}
}
foreach($key in $TestTempVariable){
  if($key -cnotmatch '^[A-Z][A-Z0-9_]*_TEST_TMP$'){throw 'Only names ending in _TEST_TMP are supported.'}
}
$cache=@{npm_config_cache='cache\npm';YARN_CACHE_FOLDER='cache\yarn';PIP_CACHE_DIR='cache\pip';TURBO_CACHE_DIR='cache\turbo'}
foreach($key in $TestTempVariable){$cache[$key]='test-tmp'}
if(!$registered -and (Test-Path -LiteralPath $homeDir) -and (Get-ChildItem -LiteralPath $homeDir -Force | Select-Object -First 1)){
  throw 'Choose a new empty storage folder.'
}
if(!$CheckOnly){
  New-PrivateDirectory $homeDir
  $rights=Get-Acl -LiteralPath $homeDir
  $trusted=@([Security.Principal.WindowsIdentity]::GetCurrent().User.Value,'S-1-5-18','S-1-5-32-544')
  foreach($rule in $rights.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier])){
    if($rule.AccessControlType -eq 'Allow' -and $rule.IdentityReference.Value -notin $trusted){
      throw 'Choose a new private storage directory without other users.'
    }
  }
  foreach($relative in @('temp','test-tmp','outputs')+@($cache.Values)){
    $folder=Join-Path $homeDir $relative
    Assert-DirectPath $folder
    [void][IO.Directory]::CreateDirectory($folder)
  }
}
Move-GeneratedDirectory $state (Join-Path $homeDir 'state')
if(!$CheckOnly){
  $json=[ordered]@{root=$homeDir;testTemp=@($TestTempVariable)} | ConvertTo-Json -Compress
  if(!$registered -or [IO.File]::ReadAllText($settings) -ne $json){
    $tmp=$settings+'.'+[guid]::NewGuid().ToString('N')
    [IO.File]::WriteAllText($tmp,$json,$utf8)
    [IO.File]::Move($tmp,$settings,$true)
  }
  if($UseInShell){
    foreach($k in $cache.Keys){[Environment]::SetEnvironmentVariable($k,(Join-Path $homeDir $cache[$k]),'Process')}
    foreach($k in 'TEMP','TMP','TMPDIR'){[Environment]::SetEnvironmentVariable($k,(Join-Path $homeDir 'temp'),'Process')}
  }
  if($DeveloperCaches){
    foreach($k in $cache.Keys){
      [Environment]::SetEnvironmentVariable($k,(Join-Path $homeDir $cache[$k]),'User')
    }
    Write-Output 'Developer caches set for this user. Restart terminals to inherit them.'
  }
}

if($PnpmStore){
  $store=Get-LocalDirectoryName $PnpmStore
  if((Split-Path -Leaf $store) -notmatch '^v[0-9]+$'){throw 'Use the versioned directory from pnpm store path.'}
  if(!(Test-Path -LiteralPath "$store\files" -PathType Container)){throw 'Initialize this pnpm store first.'}
  foreach($name in 'files','index'){
    $path=Join-Path $store $name
    $key=[Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($utf8.GetBytes($store.ToUpperInvariant()))).Substring(0,16)
    $base=Join-Path $homeDir "cache\pnpm\$(Split-Path -Leaf $store)"
    if((Test-Path -LiteralPath "$base\$name") -and [IO.DirectoryInfo]::new($path).LinkTarget -ne "$base\$name"){
      $base=Join-Path $homeDir "cache\pnpm\$key\$(Split-Path -Leaf $store)"
    }
    if(Test-Path -LiteralPath $path){Move-GeneratedDirectory $path (Join-Path $base $name)}
  }
}
foreach($output in $ArtifactPath){
  $src=Get-LocalDirectoryName $output
  $parent=Split-Path -Parent $src
  $name=Split-Path -Leaf $src
  if($name -notin '.next','.turbo','.vite','.cache','.nuxt','dist','build','coverage','out','.output','.astro','.svelte-kit' -and
    !($name -eq 'cache' -and ((Split-Path -Leaf $parent) -in '.next','.turbo' -or $parent -match '\\\.next\\dev$'))){throw "Expected a generated directory: $src"}
  & git.exe -C $parent check-ignore --quiet -- $name
  if($LASTEXITCODE){throw "Only ignored output directories can move: $src"}
  $tracked=& git.exe -C $parent ls-files -- $name
  if($LASTEXITCODE -or $tracked){throw "Cannot move tracked files: $src"}
  $key=[Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($utf8.GetBytes($src.ToUpperInvariant()))).Substring(0,16)
  Move-GeneratedDirectory $src (Join-Path $homeDir "outputs\$key\$name")
}
