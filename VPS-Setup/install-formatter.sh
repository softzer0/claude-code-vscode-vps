#!/usr/bin/env bash
# Private standalone formatter. Never run a repository install script.
set -euo pipefail
umask 077
[[ $(id -u) != 0 ]]
systemd-run --user --quiet --scope --collect --expand-environment=no \
  -p CPUQuota=25% -p MemoryMax=192M -p MemorySwapMax=0 -p TasksMax=24 \
  -- /usr/bin/python3 -I - <<'PY'
from pathlib import Path
import base64, hashlib, json, os, platform, re, shutil, subprocess, tarfile, tempfile, time
home = Path.home().resolve()
store = home / '.local/share/claude-format'
tool = home / '.local/bin/local-format'
policy = home / '.claude/CLAUDE.md'
bundle = json.loads('INSERT_FORMATTER')
src = base64.b64decode(bundle['source'],validate=True)
compile(src,'local-format','exec')
arch = {'x86_64':'x64','aarch64':'arm64'}[platform.machine()]
os.umask(0o077)
for d in (store, tool.parent, policy.parent):
    if d.resolve()!=d:
        raise SystemExit('Unexpected symlink in installation path.')
    d.mkdir(mode=0o700,parents=True,exist_ok=True)
    if d.stat().st_uid!=os.getuid() or d.stat().st_mode & 0o022:
        raise SystemExit('Expected private, owned directories.')
for p in (tool,policy):
    if p.is_symlink() or p.exists() and (not p.is_file() or p.stat().st_uid!=os.getuid()):
        raise SystemExit('Unexpected installation target.')
if tool.exists() and not any(tag in tool.read_bytes() for tag in (b'One bounded Biome job per user',b'One bounded formatter job per user')):
    raise SystemExit('Review existing custom local-format before setup.')
def put(path,data,mode):
    if path.exists() and path.read_bytes()==data and path.stat().st_mode & 0o777 == mode:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        f.write(data)
        os.fchmod(f.fileno(),mode)
    os.replace(f.name,path)
def digest(path,algo):
    h=hashlib.new(algo)
    with path.open('rb') as f:
        for chunk in iter(lambda:f.read(262144),b''):
            h.update(chunk)
    return h.digest()
def wait_for_room():
    for attempt in range(31):
        avail=int(Path('/proc/meminfo').read_text().split('MemAvailable:')[1].split()[0])
        psi=float(Path('/proc/pressure/memory').read_text().split('avg10=')[1].split()[0])
        if avail>=1024**2 and psi<1:
            return
        if attempt<30:
            time.sleep(2)
    raise SystemExit('Low available memory. Retry Formatter later.')
for pin, hashes in bundle['pins'].items():
    if not re.fullmatch(r'\d+\.\d+\.\d+', pin):
        raise SystemExit('Invalid pin.')
    expected=base64.b64decode(hashes[arch],validate=True)
    binary=store/('biome-'+pin)
    receipt=store/('biome-'+pin+'.sha256')
    if binary.is_symlink() or receipt.is_symlink():
        raise SystemExit('Unexpected symlink in formatter cache.')
    if (binary.is_file() and receipt.is_file() and os.access(binary,os.X_OK)
            and receipt.read_text()==expected.hex()+' '+digest(binary,'sha256').hex()):
        print('Verified existing Biome',pin)
        continue
    if shutil.disk_usage(store).free < 384*1024**2:
        raise SystemExit('Insufficient space for Biome.')
    wait_for_room()
    with tempfile.TemporaryDirectory(dir=store) as tmp:
        archive=Path(tmp)/'package.tgz'
        target=Path(tmp)/'biome'
        package='cli-linux-'+arch
        url='https://registry.npmjs.org/@biomejs/'+package+'/-/'+package+'-'+pin+'.tgz'
        subprocess.run(['/usr/bin/curl','-q','--proto','=https','-fsS','--max-time','90','--retry','1',
                        '--max-filesize','67108864','--output',str(archive),url],check=True)
        if digest(archive,'sha512')!=expected:
            raise SystemExit('Biome package integrity mismatch.')
        with tarfile.open(archive,'r|gz') as tar:
            for item in tar:
                if item.name=='package/biome' and item.isfile() and 0<item.size<=128*1024**2:
                    with tar.extractfile(item) as source, target.open('xb') as dest:
                        shutil.copyfileobj(source,dest)
                    break
            else:
                raise SystemExit('Missing Biome executable.')
        target.chmod(0o700)
        result=subprocess.check_output([str(target),'--version'],timeout=10).decode()
        if pin not in result.split():
            raise SystemExit('Unexpected Biome version.')
        os.replace(target,binary)
        put(receipt,(expected.hex()+' '+digest(binary,'sha256').hex()).encode(),0o600)
        print('Installed verified Biome',pin)
# Install only reviewed packages. Do not run npm or project lifecycle hooks.
def unpack_package(dest, name, version, sha):
    if not re.fullmatch(r'(?:@[a-z0-9-]+/)?[a-z0-9][a-z0-9.-]*',name) or not re.fullmatch(r'\d+\.\d+\.\d+',version):
        raise SystemExit('Invalid Prettier package pin.')
    wait_for_room()
    archive=dest/'package.tgz'
    url='https://registry.npmjs.org/'+name+'/-/'+name.split('/')[-1]+'-'+version+'.tgz'
    subprocess.run(['/usr/bin/curl','-q','--proto','=https','-fsS','--max-time','90','--retry','1',
                    '--max-filesize','33554432','--output',str(archive),url],check=True)
    if digest(archive,'sha512')!=base64.b64decode(sha,validate=True):
        raise SystemExit('Integrity mismatch for '+name)
    directory=dest/'node_modules'/name
    directory.mkdir(parents=True)
    total=0
    with tarfile.open(archive,'r|gz') as tar:
        for item in tar:
            if item.isdir():
                continue
            parts=item.name.split('/')
            total+=item.size
            if (not item.isfile() or parts[0]!='package' or len(parts)<2 or
                    any(q in ('','.','..') or '\\' in q for q in parts) or total>96*1024**2):
                raise SystemExit('Unexpected package contents for '+name)
            target=directory.joinpath(*parts[1:])
            target.parent.mkdir(parents=True,exist_ok=True)
            with tar.extractfile(item) as source, target.open('xb') as out:
                shutil.copyfileobj(source,out)
    archive.unlink()
    metadata=json.loads((directory/'package.json').read_text())
    if metadata.get('name')!=name or metadata.get('version')!=version:
        raise SystemExit('Unexpected package identity for '+name)

node=home/'.local/bin/node'
if not node.is_file():
    raise SystemExit('Install the Node toolchain before Formatter.')
bridge=base64.b64decode(bundle['bridge'],validate=True)
spec=bundle['prettier']
for version,sha in spec['prettier'].items():
    if not re.fullmatch(r'\d+\.\d+\.\d+',version):
        raise SystemExit('Invalid Prettier version.')
    folder=store/('prettier-'+version)
    packages={'prettier':{'version':version,'sha512':sha},**spec['common']}
    if version==spec['astro']['prettier']:
        for name,meta in spec['astro']['packages'].items():
            if '-linux-' not in name or name.endswith('-linux-'+arch+'-gnu'):
                packages[name]=meta
    stamp=hashlib.sha256(json.dumps(packages,sort_keys=True).encode()).hexdigest()
    if folder.is_symlink():
        raise SystemExit('Unexpected Prettier cache symlink.')
    if not folder.exists():
        if shutil.disk_usage(store).free < 384*1024**2:
            raise SystemExit('Insufficient space for Prettier.')
        with tempfile.TemporaryDirectory(dir=store) as tmp:
            stage=Path(tmp)/'runtime'
            stage.mkdir()
            for name,pin in packages.items():
                unpack_package(stage,name,pin['version'],pin['sha512'])
            put(stage/'manifest.sha256',stamp.encode(),0o600)
            os.rename(stage,folder)
    if (folder/'manifest.sha256').read_text()!=stamp:
        raise SystemExit('Different package manifest at '+str(folder)+'. Review before replacing.')
    put(folder/'format.cjs',bridge,0o600)
    print('Provisioned Prettier',version)
put(tool,src,0o700)
text=policy.read_text() if policy.exists() else ''
managed=base64.b64decode('INSERT_POLICY_BASE64',validate=True).decode()
start,end='<!-- claude-single-format -->','<!-- /claude-single-format -->'
note=managed[managed.index(start):managed.index(end)+len(end)]+'\n'
if start in text or end in text:
    if text.count(start)!=1 or text.count(end)!=1 or text.index(start)>text.index(end):
        raise SystemExit('Conflicting formatter instruction markers.')
    text=text[:text.index(start)]+note.strip()+text[text.index(end)+len(end):]
else:
    text=text.rstrip()+'\n'+note
put(policy,text.encode(),0o600)
PY
