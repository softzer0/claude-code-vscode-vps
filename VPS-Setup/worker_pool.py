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
