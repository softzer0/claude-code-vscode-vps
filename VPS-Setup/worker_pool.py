"""Serialized by the SSH queue lock. The coordinator never runs project commands."""
import json, os, re, secrets, time

LEASE=300
OFFLINE=120
PEER=re.compile(r'(?:windows|linux|macos)-[a-f0-9]{16}')
STATES={'ready','busy','memory','preview','engine','starting','storage'}
SUITES={'test','check','lint','build','typecheck','js','php','incident','layout','docker-auto'}
def require(ok):
    if not ok:raise ValueError('Invalid worker advertisement')

def validate(data,projects):
    require(isinstance(data,dict) and PEER.fullmatch(data['worker']) and data['state'] in STATES)
    for k,limit in [('busy',6),('slots',6),('free',16777216)]:
        require(type(data[k]) is int and 0<=data[k]<=limit)
    require(1<=data['slots'] and isinstance(data['projects'],dict) and len(data['projects'])<=256)
    result={k:data[k] for k in ('worker','state','busy','slots','free')}
    result['failFast']=data.get('failFast') is True
    result['projects']={}
    for name,info in data['projects'].items():
        if name not in projects or info.get('slug')!=projects[name]['slug']:continue
        if projects[name].get('profile') and info.get('profile')!=projects[name]['profile']:continue
        suites=info['suites']
        require(isinstance(suites,dict) and len(suites)<=128)
        require(all((s in SUITES or re.fullmatch(r'(?:docker-[a-z][a-z0-9_-]{0,30}|run-[a-z][a-z0-9-]{0,23}(?:_file)?)',s))
                    and type(cost) is int and 128<=cost<=65536 for s,cost in suites.items()))
        result['projects'][name]=suites
    return result

def permits(peer,j):
    if j.get('failFast') and not peer.get('failFast'):return 0
    suites=peer['projects'].get(j['project'],{})
    key='docker-auto' if re.fullmatch('docker-auto-[a-f0-9]{24}',j['suite']) else j['suite']
    if key.startswith('run-') and '_' in key:key=key.split('_')[0]+'_file'
    return suites.get(key,0)

def runtimes(base,project):
    names=set()
    for f in (base/'workers').glob('*'):
        if PEER.fullmatch(f.name) and not f.is_symlink():
            names.update(k for k in json.loads(f.read_text())['projects'].get(project,{}) if k.startswith('run-'))
    return sorted(names)

def poll(base,data,projects,jobs,save,now=None):
    now=int(time.time() if now is None else now)
    peer=validate(data,projects)
    worker=peer['worker']
    renew=data.get('renew',{})
    require(isinstance(renew,dict) and len(renew)<=6)
    peer['at']=now
    pending=[j for j in jobs() if j['status'] in ('queued','running')]
    candidate=None
    low=False
    for j in pending:
        if j['status']=='running':
            if j.get('worker')==worker and j.get('lease') and renew.get(j['id'])==j['lease']:
                j.update(expires=now+LEASE)
                save(j)
                continue
            if j.get('expires',0)>now:continue
        if j.get('delay',0)>now or candidate or peer['state']!='ready' or peer['busy']>=peer['slots']:continue
        cost=permits(peer,j)
        if not cost:continue
        if peer['free']<cost:
            low=True
            continue
        candidate=j
    if low and not candidate:peer['state']='memory'
    if candidate:
        candidate.pop('progress',None)
        candidate.pop('alert',None)
        candidate.update(status='running',worker=worker,route=worker.split('-')[0],lease=secrets.token_hex(16),
                         expires=now+LEASE,summary='claimed')
        save(candidate)
        peer['busy']+=1
        if peer['busy']>=peer['slots']:peer['state']='busy'
    directory=base/'workers'
    require(directory.resolve()==directory)
    directory.mkdir(mode=0o700,exist_ok=True)
    path=directory/worker
    tmp=path.with_suffix('.tmp')
    tmp.write_text(json.dumps(peer))
    os.replace(tmp,path)
    if candidate:return {k:candidate[k] for k in ('id','project','suite','commit','lease','worker','failFast') if k in candidate}
    return None

def node_lock(base,authorize,source,out):
    """Exchange only a generated lock for the leased job's project, never source or commands."""
    import hashlib, shutil, tempfile
    maximum=24*1024*1024
    owner=authorize()
    header=re.fullmatch(rb'(get|put) ([a-f0-9]{64}) (-|[a-f0-9]{64})\n',source.readline(140))
    if not header:raise ValueError('Bad lock header')
    method,key,digest=header.groups()
    scope=hashlib.sha256(json.dumps(owner).encode()).hexdigest()
    directory=base/'node-locks'/scope
    if directory.resolve()!=directory:raise ValueError('Unsafe lock directory')
    path=directory/key.decode()
    if method==b'put':
        if digest==b'-':raise ValueError('Missing digest')
        directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        # Stream outside the global queue lock. A hard link publishes the first
        # verified upload atomically and cannot replace another worker's choice.
        tmp=tempfile.NamedTemporaryFile(dir=directory,delete=False)
        try:
            with tmp:
                tmp.write(digest+b'\n')
                hasher=hashlib.sha256()
                size=0
                while chunk:=source.read(65536):
                    if not size and not chunk.lstrip().startswith((b'{',b'lockfileVersion:')):
                        raise ValueError('Unexpected lock format')
                    size+=len(chunk)
                    if size>maximum:raise ValueError('Lock too large')
                    hasher.update(chunk)
                    tmp.write(chunk)
                if not size or hasher.hexdigest().encode()!=digest:raise ValueError('Bad lock digest')
            if authorize()!=owner:raise ValueError('Job changed')
            try:
                os.link(tmp.name,path)
            except FileExistsError:
                pass
        finally:
            os.unlink(tmp.name)
    if path.is_symlink():raise ValueError('Unsafe lock path')
    if not path.exists() and method==b'get':
        out.write(b'miss\n')
        return
    if not path.is_file() or not 65<path.stat().st_size<=maximum+65:
        raise ValueError('Invalid lock size')
    with path.open('rb') as f:
        stored=f.readline(66)
        if not re.fullmatch(rb'[0-9a-f]{64}\n',stored):raise ValueError('Invalid lock digest')
        if stored==digest+b'\n':
            out.write(b'match\n')
        else:
            out.write(b'data '+stored)
            shutil.copyfileobj(f,out,65536)


def describe(base,job=None):
    now=int(time.time())
    directory=base/'workers'
    rows=[]
    for f in sorted(directory.glob('*')):
        if not PEER.fullmatch(f.name) or f.is_symlink():continue
        try:
            d=json.loads(f.read_text())
            age=max(0,now-d['at'])
            if job and not permits(d,job):continue
            state='offline' if age>OFFLINE else d['state']
            if job and state=='ready' and permits(d,job)>d['free']:state='memory'
            rows.append(f"{f.name} {state} slots={d['busy']}/{d['slots']} spare={d['free']}MiB last-seen={age}s")
        except (KeyError,OSError,ValueError,TypeError):continue
    return '\n'.join(rows) or 'No matching worker has checked in yet.'
