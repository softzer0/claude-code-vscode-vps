"""Detect supported project roots and prepare dependency layers on the selected worker."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import tarfile
import tempfile
import time
import tomllib

# Bump when changing the preparation environment or installer policy.
VERSION = 'v1'
LANGUAGES = ('node', 'python', 'go', 'rust')
ROOTS = {
    'node': {'package.json'},
    'python': {'pyproject.toml', 'requirements.txt', 'requirements-dev.txt', 'setup.py', 'setup.cfg'},
    'go': {'go.mod'},
    'rust': {'Cargo.toml'},
}
EXTRA = {'package-lock.json', 'pnpm-lock.yaml', 'pnpm-workspace.yaml', 'yarn.lock',
         'bun.lock', 'bun.lockb', '.npmrc', '.nvmrc', '.node-version', 'npm-shrinkwrap.json',
         'go.sum', 'go.work', 'Cargo.lock', '.python-version', 'Pipfile', 'poetry.lock',
         'uv.lock', 'pdm.lock', 'pytest.ini', 'requirements-test.txt'}
ENV = ['CI=1', 'HOME=/tmp/runner', 'GIT_TERMINAL_PROMPT=0',
       'GOMAXPROCS=1', 'RAYON_NUM_THREADS=1', 'CARGO_BUILD_JOBS=1',
       'VITEST_MAX_WORKERS=1', 'TURBO_CONCURRENCY=1', 'ASTRO_TELEMETRY_DISABLED=1',
       'TURBO_TELEMETRY_DISABLED=1', 'npm_config_audit=false', 'npm_config_fund=false',
       'npm_config_update_notifier=false', 'PYTHONNOUSERSITE=1', 'PIP_DISABLE_PIP_VERSION_CHECK=1']
NODE_PATH = 'PATH=/tmp/tools/bin:/usr/local/bin:/usr/bin:/bin'
# Official BusyBox 1.37.0-musl multi-platform index. The default glibc
# variant needs a newer libc than the Debian Bookworm Node images provide.
BUSYBOX_IMAGE = 'docker.io/library/busybox@sha256:ab3c17bffe320906cb217e1ef8d840a2c188a4a133b53216f6f10acb6360981d'
BUSYBOX_LABEL = 'dev.claude.busybox'


class Unsupported(ValueError):
    """Only static, safe messages from the worker are returned to the client."""


@dataclass
class Plan:
    language: str
    image: str
    files: dict
    install: str
    command: str
    env: list
    manager: str = ''
    resolve: str = ''
    lockfile: str = ''


def archive_index(tf):
    entries = {}
    for item in tf:
        p = item.name
        if len(entries) >= 100000 or p in entries or p.startswith('/') or '\\' in p or any(
                x in ('', '.', '..', '.git', 'node_modules') for x in p.split('/')):
            raise Unsupported('Invalid or oversized archive. Check tracked paths.')
        entries[p] = item
    return entries


def manifest_reader(tf, entries):
    remaining = 24 * 1024 * 1024
    seen = {}

    def read(path):
        nonlocal remaining
        if path not in seen:
            item = entries[path]
            remaining -= item.size
            if not item.isfile() or remaining < 0 or len(seen) >= 512:
                raise Unsupported('Expected regular, size-limited dependency manifests.')
            seen[path] = tf.extractfile(item).read()
        return seen[path]
    return read


def inventory(archive):
    interesting = EXTRA.union(*ROOTS.values())
    with tarfile.open(archive, 'r:') as tf:
        entries = archive_index(tf)
        read = manifest_reader(tf, entries)
        return set(entries), {p: read(p) for p in entries
                              if p in interesting or p.endswith('/package.json')}


NODE_LOCKS = {'pnpm-lock.yaml', 'package-lock.json', 'yarn.lock', 'bun.lock', 'bun.lockb', 'npm-shrinkwrap.json'}
DEP_GROUPS = ('dependencies','devDependencies','optionalDependencies','peerDependencies')


def check_resolution_inputs(files, pn):
    """Only ordinary registry versions and local pnpm workspace ranges may be resolved."""
    for path,data in files.items():
        if path != 'package.json' and not path.endswith('/package.json'):
            continue
        pkg = json.loads(data)
        if pkg.get('overrides') or (pn and pkg.get('pnpm')):
            raise Unsupported('Custom dependency overrides need a committed lockfile or registered runtime.')
        for group in DEP_GROUPS:
            for name,spec in pkg.get(group,{}).items():
                if pn and isinstance(spec,str) and spec.startswith('workspace:'):
                    spec = spec.removeprefix('workspace:')
                if (not re.fullmatch(r'(?:@[\w.~-]+/)?[\w.~-]+',name,re.ASCII)
                        or not isinstance(spec,str) or not re.fullmatch(r'[\w .*~^<>=|+-]{0,256}',spec,re.ASCII)):
                    raise Unsupported('Automatic lock generation requires public registry versions or simple workspace ranges.')


def check_lock_source(data):
    if any(re.search(rb'(?:git\+|git://|git@|file:|https?://(?!registry\.npmjs\.org/))', line)
           for line in data.splitlines() if b'resolved' in line or b'tarball' in line):
        raise Unsupported('A lockfile uses a nonstandard dependency source. Use a registered runtime.')


def node(files, suite, explicit):
    pkg = json.loads(files['package.json'])
    locks = set(files) & NODE_LOCKS
    if len(locks) > 1 or locks - {'pnpm-lock.yaml', 'package-lock.json'}:
        raise Unsupported('Select one supported root lockfile, package-lock.json or pnpm-lock.yaml.')
    pn = 'pnpm-lock.yaml' in locks or (not locks and (
        'pnpm-workspace.yaml' in files or pkg.get('packageManager','').split('@')[0]=='pnpm'
        or explicit in ('pnpm','modular')))
    pm = 'pnpm' if pn else 'npm'
    generate = not locks and (any(pkg.get(x) for x in DEP_GROUPS) or bool(pkg.get('workspaces'))
                              or 'pnpm-workspace.yaml' in files)
    if not locks and not generate and explicit == 'node-test':
        # Native tests with no dependencies need no package manager.
        pn = False
        pm = 'npm'
    manager = pkg.get('packageManager', pm)
    if (locks or generate or explicit != 'node-test') and manager.split('@')[0] != pm:
        raise Unsupported('The package manager and lockfile disagree. Check packageManager.')
    if explicit == 'auto' and not pkg.get('scripts', {}).get(suite):
        raise Unsupported('Missing root package script for this suite. Select an existing script or a registered runtime.')
    inputs = {'package.json': files['package.json']}
    if '.npmrc' in files:
        # Never copy registry credentials or package-manager hooks into an image.
        for line in files['.npmrc'].decode().splitlines():
            if line.strip() and not line.strip().startswith(('#',';')) and not re.fullmatch(
                    r'(?:shell-emulator|strict-peer-dependencies|auto-install-peers|legacy-peer-deps|shamefully-hoist)=(?:true|false)',line.strip()):
                raise Unsupported('Custom npm configuration needs a registered runtime.')
        inputs['.npmrc'] = files['.npmrc']
    if pkg.get('workspaces') or 'pnpm-workspace.yaml' in files:
        for path, data in files.items():
            if path.endswith('/package.json'):
                if not re.fullmatch(r'[\w@./+-]+', path, re.ASCII):
                    raise Unsupported('Unsupported workspace manifest path.')
                inputs[path] = data
    if 'pnpm-workspace.yaml' in files:
        workspace = files['pnpm-workspace.yaml']
        if not pn or any(not re.fullmatch(rb"""(?:packages:|[ \t]*-[ \t]+['"]?[\w!@*/.-]+['"]?)""", line.rstrip())
                         for line in workspace.splitlines() if line.strip() and not line.lstrip().startswith(b'#')):
            raise Unsupported('Custom workspace configuration needs a registered runtime.')
        inputs['pnpm-workspace.yaml'] = workspace
    inputs.update({k: files[k] for k in locks})
    for k in locks:
        check_lock_source(files[k])
    resolve = lockfile = ''
    if generate:
        check_resolution_inputs(inputs, pn)
        lockfile = 'pnpm-lock.yaml' if pn else 'package-lock.json'
    if pn:
        version = '10.29.1'
        if manager != pm:
            match = re.fullmatch(r'pnpm@(10\.\d{1,3}\.\d{1,3})(?:\+sha\d+\.[a-f0-9]+)?', manager)
            if not match:
                raise Unsupported('Automatic preparation supports pnpm 10. Use a registered runtime for other releases.')
            version = match[1]
        bootstrap = 'npm install -g --prefix /tmp/tools --ignore-scripts pnpm@'+version
        flags = (' --ignore-scripts --ignore-pnpmfile'
                 ' --child-concurrency=1 --network-concurrency=4 --reporter=append-only')
        install = bootstrap+' && pnpm install --frozen-lockfile'+flags if locks or generate else bootstrap
        if generate:
            resolve = bootstrap+' && pnpm install --lockfile-only --no-frozen-lockfile'+flags
    else:
        flags = ' --ignore-scripts --no-audit --no-fund'
        if explicit == 'backend':
            flags += ' --legacy-peer-deps'
        install = 'npm ci'+flags if locks or generate else ''
        if generate:
            resolve = 'npm install --package-lock-only'+flags
    major = '24'
    for k in ('.nvmrc', '.node-version'):
        if k in files:
            wanted = files[k].decode().strip().lstrip('v').split('.')[0]
            if wanted not in ('20','22','24'):
                raise Unsupported('Unsupported Node version. Select a compatible runtime.')
            major = wanted
    return Plan('node', 'node:'+major+'-bookworm', inputs, install, '', [NODE_PATH], pm, resolve, lockfile)


def python_plan(names, files, suite):
    if any(k in files for k in ('uv.lock','poetry.lock','Pipfile','pdm.lock')) or (
            ('setup.py' in files or 'setup.cfg' in files) and 'requirements.txt' not in files):
        raise Unsupported('Python needs exported pip requirements or a registered runtime for this package manager.')
    py = tomllib.loads(files.get('pyproject.toml', b'').decode())
    project = py.get('project', {})
    if 'dependencies' in project.get('dynamic', []) or 'poetry' in py.get('tool', {}):
        raise Unsupported('Dynamic Python metadata needs a registered runtime.')
    lines = list(project.get('dependencies', []))
    for group in ('test','tests','dev'):
        lines.extend(project.get('optional-dependencies', {}).get(group, []))
        lines.extend(py.get('dependency-groups', {}).get(group, []))
    for path in ('requirements.txt','requirements-dev.txt','requirements-test.txt'):
        for line in files.get(path,b'').decode().splitlines():
            line = line.split('#')[0].strip()
            if line and not (line in ('-r requirements.txt','-r ./requirements.txt') and 'requirements.txt' in files):
                lines.append(line)
    if any(not isinstance(s,str) or len(s)>512 or not re.fullmatch(
            r"""[a-zA-Z0-9][\w.\[\], *<>=!~+;'"()-]*""", s, re.ASCII) for s in lines):
        raise Unsupported('Use simple public Python packages and version constraints. Private sources need a registered runtime.')
    if suite not in ('test','check'):
        raise Unsupported('Python supports test and check. Select a registered runtime for this suite.')
    minor = '3.12'
    if '.python-version' in files:
        minor = '.'.join(files['.python-version'].decode().strip().split('.')[:2])
        if minor not in ('3.11','3.12','3.13','3.14'):
            raise Unsupported('Unsupported Python version. Select a registered runtime.')
    pytest = any(re.match(r'(?i)pytest\b',s) for s in lines)
    if not pytest and ('pytest.ini' in files or 'pytest' in py.get('tool',{}) or 'conftest.py' in names or 'tests/conftest.py' in names):
        raise Unsupported('Declare pytest in the test requirements to run this suite.')
    command = 'python -m pytest -q' if pytest else (
        """python -c 'import unittest,sys; s=unittest.defaultTestLoader.discover("TESTROOT"); """
        """s.countTestCases() or sys.exit("Error: No unittest cases found. Check the test directory or declare pytest."); """
        """r=unittest.TextTestRunner().run(s); sys.exit(not r.wasSuccessful() or r.testsRun==len(r.skipped))'"""
        .replace('TESTROOT', 'tests' if any(k.startswith('tests/') for k in names) else '.'))
    inputs = {'requirements.txt': ('\n'.join(lines)+'\n').encode()} if lines else {}
    install = ('python -m pip --isolated install --no-input --no-cache-dir --only-binary=:all: '
               '--target=/tmp/tools/python -r requirements.txt && rm requirements.txt') if lines else ''
    return Plan('python','python:'+minor+'-slim',inputs,install,command,['PYTHONPATH=/tmp/tools/python:/tmp/project/src'])


def compiled(files, suite, lang):
    if lang == 'go':
        if 'go.work' in files or re.search(rb'(?m)^\s*replace\b',files['go.mod']):
            raise Unsupported('Go workspaces and replacements need a registered runtime.')
        if b'require' in files['go.mod'] and 'go.sum' not in files:
            raise Unsupported('Commit go.sum to prepare Go dependencies.')
        commands={'test':'go test -mod=readonly -p 1 ./...', 'build':'go build -mod=readonly -p 1 ./...',
                  'lint':'go vet -mod=readonly ./...', 'check':'go vet -mod=readonly ./... && go test -mod=readonly -p 1 ./...'}
        image='golang:1.25-bookworm'
        inputs={k:files[k] for k in ('go.mod','go.sum') if k in files}
        install='GOPROXY=https://proxy.golang.org go mod download'
        env=['GOTOOLCHAIN=local','GOPATH=/tmp/runner/go','GOCACHE=/tmp/runner/cache','GOPROXY=off']
    else:
        manifest=tomllib.loads(files['Cargo.toml'].decode())
        if 'Cargo.lock' not in files or 'workspace' in manifest or b'git+' in files['Cargo.lock']:
            raise Unsupported('Rust needs a single crate and a committed crates.io Cargo.lock.')
        if any(p.get('source','') not in ('','registry+https://github.com/rust-lang/crates.io-index')
               for p in tomllib.loads(files['Cargo.lock'].decode()).get('package',[])):
            raise Unsupported('Custom Cargo registries need a registered runtime.')
        commands={'test':'cargo test --offline --locked','build':'cargo build --offline --locked',
                  'check':'cargo check --offline --locked'}
        image='rust:1-bookworm'
        inputs={k:files[k] for k in ('Cargo.toml','Cargo.lock')}
        install='mkdir -p src && touch src/lib.rs && cargo fetch --locked && rm src/lib.rs'
        env=['CARGO_HOME=/tmp/runner/cargo','PATH=/usr/local/cargo/bin:/usr/local/bin:/usr/bin:/bin']
    if suite not in commands:
        raise Unsupported('This language does not support the requested suite. Select a registered runtime.')
    return Plan(lang,image,inputs,install,commands[suite],env)


def detect(archive, suite, profile='auto', choice=None):
    names, files = inventory(archive)
    matches = [k for k,markers in ROOTS.items() if names & markers]
    if 'python' not in matches and any(re.search(r'(^|/)(?:test_.*|.*_test)\.py$',k) for k in names):
        if not matches or choice=='python':
            matches.append('python')
    if profile!='auto':
        choice='node'
    if choice and choice in matches:
        matches=[choice]
    elif choice or not matches:
        raise Unsupported('No matching root manifest. Check the project root or select a registered runtime with local-check run.')
    if len(matches)>1:
        raise Unsupported('Multiple roots. Inspect CI and choose a test with local-check run auto-LANGUAGE. Candidates: '+', '.join(matches))
    try:
        if matches[0]=='node':
            return node(files,suite,profile)
        if matches[0]=='python':
            return python_plan(names,files,suite)
        return compiled(files,suite,matches[0])
    except Unsupported:
        raise
    except (ValueError,TypeError,AttributeError,KeyError,RecursionError) as exc:
        raise Unsupported('Invalid or unsupported dependency metadata. Check the committed manifest.') from exc


def cache_key(plan, base_id, project):
    key = [VERSION, project, base_id, plan.language, plan.install, ENV, plan.env,
           [(k,hashlib.sha256(v).hexdigest()) for k,v in sorted(plan.files.items())]]
    return hashlib.sha256(json.dumps(key, separators=(',',':')).encode()).hexdigest()


def payload(plan):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf,mode='w') as tf:
        for path, data in sorted(plan.files.items()):
            member = tarfile.TarInfo(path)
            member.size = len(data)
            tf.addfile(member,io.BytesIO(data))
    return buf.getvalue()


@contextmanager
def lock(path, job):
    # OS locks also cover separate one-shot Podman services. Never wait on a stale PID.
    with path.open('a+b') as stream:
        if os.name=='nt':
            import msvcrt
        else:
            import fcntl
        start=time.monotonic()
        while True:
            try:
                if os.name=='nt':
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK,1)
                else:
                    fcntl.flock(stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
                break
            except (BlockingIOError,PermissionError):
                elapsed=int(time.monotonic()-start)
                if elapsed>=2100:
                    raise Unsupported('Dependency preparation is still busy. Check worker status.')
                job.stage='waiting-for-image'
                job.progress(elapsed,0)
                time.sleep(3)
        yield


def inspect(r, ref, expected=None, metadata=None):
    try:
        info = json.loads(r.dc('image','inspect',ref,timeout=30))[0]
    except subprocess.CalledProcessError as err:
        if b'no such' in (err.stderr or b'').lower() or b'not known' in (err.stderr or b'').lower():
            return None
        raise
    ident=info.get('Id') or info.get('ID','')
    if not re.fullmatch(r'(sha256:)?[0-9a-f]{64}',ident) or info.get('Os','linux')!='linux':
        raise Unsupported('Unexpected local container image.')
    labels=info.get('Config',{}).get('Labels') or info.get('Labels') or {}
    if expected and labels.get('dev.claude.dependencies')!=expected:
        raise Unsupported('Unexpected dependency image label. Check the local worker cache.')
    if metadata is not None:
        metadata.update(labels)
    return ident


def start(job, r, plan, image, online, label):
    name=job.name+'-js'
    if name not in job.containers:
        job.containers.append(name)
    net=('bridge' if job.managed else 'slirp4netns:allow_host_loopback=false') if online else 'none'
    # Retain the previous 5 GiB ceiling on specialized Windows registrations.
    memory=getattr(job,'cost',None) or r.projects[job.j['project']].get('jobMiB',5120)
    memory=max(512,min(5120,int(memory)))
    env=ENV+plan.env+['NODE_OPTIONS=--max-old-space-size='+str(memory*3//4)]
    job.stage='container'
    # Reap orphaned test processes. The sleep command only keeps the container alive.
    r.dc('run','-d','--init','--pull=never','--network='+net,'--user=1000:1000','--cap-drop=ALL',
         '--security-opt=no-new-privileges','--name',name,'--label',job.label,
         '--label','dev.claude.dependencies='+label,'--pids-limit=240','--cpus=1',
         '--memory='+str(memory)+'m','--memory-swap='+str(memory)+'m','--entrypoint=sh',
         *[v for s in env for v in ('-e',s)],image,'-ec',
         'mkdir -p /tmp/runner /tmp/project && exec sleep 25200',timeout=60)
    return name


def keep_recent(r, scope, key):
    # Only drop old worker-generated tags whose label still matches their recorded key.
    path=r.state/('recent-'+scope+'.json')
    try:
        previous=json.loads(path.read_text()) if path.is_file() else []
        keys=[key]+[v for v in previous if isinstance(v,str) and re.fullmatch('[0-9a-f]{64}',v) and v!=key]
        for old in keys[3:]:
            tag='localhost/claude-check-deps:'+old
            if inspect(r,tag,old):
                r.dc('image','rm',tag,timeout=60)
        tmp=path.with_suffix('.new')
        tmp.write_text(json.dumps(keys[:3]))
        os.replace(tmp,path)
    except (OSError,ValueError,TypeError,subprocess.SubprocessError):
        r.log('Worker cache maintenance deferred')


def upload_inputs(job,r,name,plan):
    job.stage='dependency-input'
    r.dc('exec','-i','-w','/tmp/project',name,'tar','--no-same-owner','--no-same-permissions',
         '-xf','-',input=payload(plan),timeout=60)


def exchange_node_lock(job,r,plan,raw,limit,*,publish=False):
    """A miss allows preparation, never an independent test run on a remote queue."""
    j=job.j
    # Deliberately exclude the local worker's SSH alias and Docker image ID.
    # The coordinator supplies the project scope from the active lease.
    identity=cache_key(plan,[plan.image,plan.resolve],[]).encode()
    digest=hashlib.sha256(raw).hexdigest().encode() if raw else b'-'
    request=(b'put ' if publish else b'get ')+identity+b' '+digest+b'\n'
    if publish:
        request+=raw
    job.stage='node-lock'
    try:
        command=r.ssh(j['host'],'_node_lock',j['id'],j['lease'])
        response=r.run(command,input=request,stdout=subprocess.PIPE,check=True,timeout=90).stdout
    except (OSError,subprocess.SubprocessError) as exc:
        raise Unsupported('Shared Node lock unavailable. Check the VPS queue version and job lease.') from exc
    if response==b'miss\n' and not publish:
        return None
    if response==b'match\n' and raw:
        return raw
    header,_,data=response.partition(b'\n')
    if not 0<len(data)<=limit or header!=b'data '+hashlib.sha256(data).hexdigest().encode():
        raise Unsupported('Invalid shared Node lock response.')
    check_lock_source(data)
    return data


def resolve_node_lock(job,r,plan,base,project,scope):
    """Called under the project lock. Keep the most recent resolution per package."""
    # Image garbage collection or a base image refresh must not change versions.
    identity=cache_key(plan,[plan.image,plan.resolve],project).encode()
    package=hashlib.sha256(plan.lockfile.encode()).hexdigest()[:24]
    path=r.state/('node-lock-'+scope+'-'+package+'.cache')
    limit=24*1024*1024-sum(map(len,plan.files.values()))
    raw=None
    if path.is_file() and not path.is_symlink():
        with path.open('rb') as stream:
            if stream.readline(66)==identity+b'\n':
                digest=stream.readline(66)
                data=stream.read(limit+1)
                if digest==hashlib.sha256(data).hexdigest().encode()+b'\n':
                    raw=data
    publish=False
    job.node_lock='reused'
    if job.j['host']!='local':
        shared=exchange_node_lock(job,r,plan,raw,limit)
        if shared is None:
            publish=True
        elif shared!=raw:
            raw=shared
            job.node_lock='shared'
    if raw is None:
        # Only metadata is present. Install from the resulting lock in a fresh container.
        name=start(job,r,plan,base,True,identity.decode())
        try:
            upload_inputs(job,r,name,plan)
            job.cmd(name,'dependencies',plan.resolve,timeout=600)
            raw=r.run(r.docker+['exec','-w','/tmp/project',name,'head','-c',str(limit+1),
                                '--',plan.lockfile],stdout=subprocess.PIPE,check=True,timeout=45).stdout
        finally:
            r.dc('rm','-f','-v',name,timeout=45)
        job.node_lock='generated'
    if not raw or len(raw)>limit:
        raise Unsupported('Generated lockfile is empty or too large. Use a registered runtime.')
    check_lock_source(raw)
    return raw,path,identity,limit,publish


def save_resolution(path,body):
    tmp=tempfile.NamedTemporaryFile(dir=path.parent,delete=False)
    try:
        with tmp:
            tmp.write(body)
        os.replace(tmp.name,path)
    finally:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)


def install_busybox(r, name):
    # The engine chooses the native architecture. Transfer only the binary,
    # with no shared mounts, daemon socket or host-side executable.
    binary=r.run(r.docker+['run','--rm','--pull=missing','--network=none',
                 '--user=1000:1000','--cap-drop=ALL','--security-opt=no-new-privileges',
                 '--memory=64m','--pids-limit=24','--entrypoint=/bin/busybox',
                 BUSYBOX_IMAGE,'cat','/bin/busybox'],
                 stdout=subprocess.PIPE,check=True,timeout=210).stdout
    if not binary.startswith(b'\x7fELF') or len(binary)>8*1024*1024:
        raise Unsupported('Invalid BusyBox binary from the pinned worker image.')
    r.dc('exec','-i',name,'sh','-ec',
         'mkdir -p /tmp/tools/bin; cd /tmp/tools/bin; '
         'file=$(mktemp); cat > "$file"; chmod 755 "$file"; mv -T "$file" busybox; '
         'test "$(command -v busybox)" = /tmp/tools/bin/busybox; busybox sh -c true',
         input=binary,timeout=30)


def dependency_image(job,r,plan,base,key):
    tag='localhost/claude-check-deps:'+key
    labels={}
    cached=inspect(r,tag,key,labels)
    node=plan.language=='node'
    job.cache='hit' if cached else 'preparing'
    if not cached or (node and labels.get(BUSYBOX_LABEL)!=BUSYBOX_IMAGE):
        # Under the project lock, upgrade an owned cache in place from its
        # immutable image ID. Existing containers keep running the old image.
        install=not cached and bool(plan.install)
        name=start(job,r,plan,cached or base,install,key)
        try:
            if install:
                upload_inputs(job,r,name,plan)
                job.cmd(name,'dependencies',plan.install,timeout=1500)
            changes=[]
            if node:
                job.stage='dependencies'
                job.progress(0,0)
                install_busybox(r,name)
                changes=['--change','LABEL '+BUSYBOX_LABEL+'='+BUSYBOX_IMAGE]
            job.stage='save-image'
            job.progress(0,0)
            r.dc('commit',*changes,name,tag,timeout=210)
        finally:
            r.dc('rm','-f','-v',name,timeout=45)
        labels.clear()
        cached=inspect(r,tag,key,labels)
        if not cached or (node and labels.get(BUSYBOX_LABEL)!=BUSYBOX_IMAGE):
            raise Unsupported('Could not verify the prepared image.')
        job.cache='created'
    return cached


def prepare(job,r,plan):
    spec=job.j
    project=[spec['host'],spec['project'],r.projects[spec['project']].get('slug','')]
    scope=hashlib.sha256(json.dumps(project).encode()).hexdigest()[:24]
    ref=plan.image if job.managed else 'docker.io/library/'+plan.image
    job.runtime=plan.manager or plan.language
    with lock(r.state/('prepare-'+scope+'.lock'),job):
        job.stage='base-image'
        base=inspect(r,ref)
        if not base:
            job.progress(0,0)
            try:
                r.dc('pull',ref,timeout=210)
            except (subprocess.CalledProcessError,subprocess.TimeoutExpired) as exc:
                raise Unsupported('Could not pull '+plan.image+'. Check the worker registry connection and disk space.') from exc
            base=inspect(r,ref)
            if not base:
                raise Unsupported('Base image unavailable. Check the worker registry connection.')
        if not plan.install and plan.language!='node':
            job.cache='base'
            return start(job,r,plan,base,False,cache_key(plan,base,project))
        prepared=plan
        if plan.resolve:
            raw,path,identity,limit,publish=resolve_node_lock(job,r,plan,base,project,scope)
            prepared=replace(plan,files={**plan.files,plan.lockfile:raw})
        key=cache_key(prepared,base,project)
        cached=dependency_image(job,r,prepared,base,key)
        if plan.resolve:
            if publish:
                # Publish only after a successful frozen install. If another worker
                # won the race, prepare its lock before starting any test process.
                winner=exchange_node_lock(job,r,plan,raw,limit,publish=True)
                if winner!=raw:
                    keep_recent(r,scope,key)
                    raw=winner
                    job.node_lock='shared'
                    prepared=replace(plan,files={**plan.files,plan.lockfile:raw})
                    key=cache_key(prepared,base,project)
                    cached=dependency_image(job,r,prepared,base,key)
            digest=hashlib.sha256(raw).hexdigest()
            job.node_lock_id=digest[:12]
            if job.node_lock!='reused':
                save_resolution(path,identity+b'\n'+digest.encode()+b'\n'+raw)
        name=start(job,r,prepared,cached,False,key)
        keep_recent(r,scope,key)
        return name


def workspace_member(path, patterns):
    """Match simple workspace paths. A single star never crosses directories."""
    included = False
    parts = path.split('/')
    for pattern in patterns:
        negative = pattern.startswith('!')
        pattern = pattern.removeprefix('!').removeprefix('./').rstrip('/')
        offsets = {0}
        for piece in pattern.split('/'):
            if not offsets:
                break
            if piece == '**':
                offsets = set(range(min(offsets), len(parts)+1))
            else:
                offsets = {i+1 for i in offsets if i < len(parts) and fnmatchcase(parts[i], piece)}
        if len(parts) in offsets:
            if negative:
                return False
            included = True
    return included


def node_test_dependencies(entries, read, folder):
    # An independent nested package must never pick up an unrelated parent lock.
    root = folder+'/' if folder else ''
    if root+'package.json' not in entries:
        return Plan('node', 'node:24-bookworm', {}, '', '', [NODE_PATH])
    if not any(root+k in entries for k in NODE_LOCKS):
        parent = folder
        while parent:
            parent = parent.rpartition('/')[0]
            prefix = parent+'/' if parent else ''
            if prefix+'package.json' not in entries:
                continue
            if prefix+'pnpm-workspace.yaml' in entries:
                patterns = [line.strip()[1:].strip().strip("'\"") for line in
                            read(prefix+'pnpm-workspace.yaml').decode().splitlines()
                            if line.lstrip().startswith('-')]
            else:
                patterns = json.loads(read(prefix+'package.json')).get('workspaces') or []
                if isinstance(patterns, dict):
                    patterns = patterns.get('packages', [])
            if workspace_member(folder[len(prefix):], patterns):
                root = prefix
                break
    metadata = NODE_LOCKS | {'package.json', '.npmrc', '.node-version', '.nvmrc', 'pnpm-workspace.yaml'}
    inputs = {k: read(root+k) for k in metadata if root+k in entries}
    if 'pnpm-workspace.yaml' in inputs or json.loads(inputs['package.json']).get('workspaces'):
        inputs.update({p[len(root):]: read(p) for p in entries
                       if p.startswith(root) and p[len(root):].endswith('/package.json')})
    plan = node(inputs, 'test', 'node-test')
    if root and plan.install:
        plan.files = {root+k: v for k,v in plan.files.items()}
        cd = 'cd '+shlex.quote('./'+root[:-1])+' && '
        plan.install = cd+plan.install
        if plan.resolve:
            plan.resolve = cd+plan.resolve
            plan.lockfile = root+plan.lockfile
    return plan


def node_test_plan(archive,suite):
    """Resolve the same committed path as the coordinator. Never run package scripts."""
    key=suite.removeprefix('run-node-test_')
    with tarfile.open(archive,'r:') as tf:
        files=archive_index(tf)
        read=manifest_reader(tf,files)
        targets=[m for p,m in files.items() if hashlib.sha256(p.encode()).hexdigest()[:24]==key]
        if len(targets)!=1 or not targets[0].isfile():
            raise Unsupported('Expected one committed Node test or package.json.')
        target=targets[0].name
        if (not re.fullmatch(r'[a-zA-Z0-9_@.][a-zA-Z0-9_@. /+-]{0,239}',target)
                or any(k in ('','.','..','.git','node_modules') for k in target.split('/'))):
            raise Unsupported('Invalid Node test target.')
        folder=target.rpartition('/')[0]
        def prefix():
            return folder+'/' if folder else ''
        if target==prefix()+'package.json':
            if targets[0].size>1024*1024:
                raise Unsupported('Oversized package.json.')
            try:
                pkg=json.loads(read(target))
                script=pkg.get('scripts',{}).get('test','')
            except (ValueError,AttributeError,RecursionError):
                raise Unsupported('Invalid package.json.') from None
            # Support simple native suites, never shell operators or custom launchers.
            pat=re.fullmatch(r'node\s+--test(?:\s+(?:\./)?(tests?)/\*\.(test|spec)\.([cm]?js))?',script.strip()) if isinstance(script,str) else None
            if not pat:
                raise Unsupported('Expected node --test or node --test test/*.test.mjs. Use the project suite for custom scripts.')
            args=[]
            if pat[1]:
                base=prefix()+pat[1]+'/'
                ext='.'+pat[2]+'.'+pat[3]
                args=sorted('./'+p[len(prefix()):] for p,m in files.items() if m.isfile()
                            and p.startswith(base) and '/' not in p[len(base):] and p.endswith(ext)
                            and not p[len(base):].startswith('.'))
                if not args or sum(len(a.encode())+4 for a in args)>32768:
                    raise Unsupported('No matching tests or too many files. Choose a single Node test.')
        else:
            if not re.search(r'\.(test|spec)\.[cm]?js$',target):
                raise Unsupported('Select package.json or a .test or .spec JavaScript file.')
            while folder and prefix()+'package.json' not in files:
                folder=folder.rpartition('/')[0]
            args=['./'+target[len(prefix()):]]
        try:
            plan=node_test_dependencies(files,read,folder)
        except Unsupported:
            raise
        except (ValueError,TypeError,AttributeError,KeyError,RecursionError) as exc:
            raise Unsupported('Invalid dependency metadata for the selected Node package.') from exc
    plan.command='cd '+shlex.quote('./'+folder)+' && '+shlex.join(
        ['node','--test','--test-concurrency=1','--test-reporter=tap',*args])
    return plan


def execute(job, archive, r):
    profile=r.projects[job.j['project']].get('profile','npm')
    suite=job.j['suite']
    choice=suite.removeprefix('run-auto-') if suite.startswith('run-auto-') else None
    if choice:
        suite='test'
    job.stage='detect'
    native_node=suite.startswith('run-node-test_')
    if native_node:
        plan=node_test_plan(archive,suite)
    else:
        plan=detect(archive,suite,profile,choice)
        if profile!='auto' and (profile in ('npm','editor','backend'))!=(plan.manager=='npm'):
            raise Unsupported('Existing project profile disagrees with the lockfile.')
    n=prepare(job,r,plan)
    job.stage='unpack'
    with archive.open('rb') as stream:
        r.run(r.docker+['exec','-i','-w','/tmp/project',n,'tar','--no-same-owner','--no-same-permissions',
                        '-xf','-'],stdin=stream,check=True,timeout=150)
    if native_node:
        job.runtime='node-test'
        job.cmd(n,'node-test',plan.command)
        with job.out.open('rb') as stream:
            counts=r.test_totals(r.summary_lines(stream))
        if not counts.get('passed'):
            raise Unsupported('No passing Node tests. Check the selected file or package.')
    elif plan.language=='node':
        job.node(archive,ready=(n,plan.manager),requested=suite)
    else:
        job.cmd(n,suite,plan.command)
