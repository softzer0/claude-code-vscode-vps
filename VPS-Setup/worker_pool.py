"""Serialized by the SSH queue lock. The coordinator never runs project commands."""
import hashlib, json, os, re, secrets, stat, time

LEASE=300
SLOT_LIMIT=256
OFFLINE=120
PEER=re.compile(r'(?:windows|linux|macos)-[a-f0-9]{16}')
STATES={'ready','busy','memory','preview','engine','starting','storage'}
SUITES={'test','check','lint','build','typecheck','js','php','incident','layout','docker-auto'}
HOLDS={'all slots occupied','sustained CPU load','start spacing','waiting for CPU samples',
       'CPU spike','waiting for memory','preview startup','Docker unavailable','waiting for PostgreSQL',
       'older job priority','CPU or memory headroom','next SSH poll','higher priority work','dispatch order'}

def reference(key):
    return 'view-'+hashlib.sha256(('queue:'+key).encode()).hexdigest()[:16]

def public_label(value):
    if (not isinstance(value,str) or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,47}',value)
            or re.search(r'(?i)token|secret|password|credential|api[-_]?key|^sk[-_]|^gh[pousr]_|^github_pat_|^AKIA|[a-z0-9]{24}',value)):
        return 'private'
    return value

def activity_rows(raw):
    # Telemetry must never affect a lease. Copy only checked display fields,
    # ignoring optional data from an incompatible or malformed sender.
    if type(raw) is not list or len(raw)>256:return
    for row in raw:
        if type(row) is not list or len(row)!=9:continue
        ref,kind,label,suite,rank,age,cost,used,hold=row
        if (not isinstance(ref,str) or not re.fullmatch('view-[a-f0-9]{16}',ref)
                or kind not in ('running','waiting') or type(suite) is not str
                or suite not in SUITES|{'light','regular','large','docker','custom'}
                or type(rank) is not int or not 0<=rank<=100 or type(age) is not int or not 0<=age<=31536000
                or type(cost) is not int or not 0<=cost<=16777216 or type(hold) is not str
                or (used is not None and (type(used) is not int or not 0<=used<=16777216))
                or (hold and hold not in HOLDS)):continue
        yield [ref,kind,public_label(label),suite,rank,age,cost,used,hold]

def require(ok):
    if not ok:raise ValueError('Invalid worker advertisement')

def validate(data,projects):
    require(isinstance(data,dict) and PEER.fullmatch(data['worker']) and data['state'] in STATES)
    for k,limit in [('busy',SLOT_LIMIT),('slots',SLOT_LIMIT),('free',16777216)]:
        require(type(data[k]) is int and 0<=data[k]<=limit)
    require(1<=data['slots'] and isinstance(data['projects'],dict) and len(data['projects'])<=256)
    result={k:data[k] for k in ('worker','state','busy','slots','free')}
    if isinstance(data.get('hold'),str) and data['hold'] in HOLDS:
        result['hold']=data['hold']
    result['activity']=list(activity_rows(data.get('activity')))
    if type(data.get('omitted')) is int and 0<data['omitted']<=16777216:result['omitted']=data['omitted']
    for k in ('hostAvailableMiB','localWaiting','otherWaiting','reservedMiB'):
        if k in data:
            require(type(data[k]) is int and 0<=data[k]<=16777216)
            result[k]=data[k]
    result['failFast']=data.get('failFast') is True
    result['projects']={}
    result['sizes']={}
    for name,info in data['projects'].items():
        if name not in projects or info.get('slug')!=projects[name]['slug']:continue
        if projects[name].get('profile') and info.get('profile')!=projects[name]['profile']:continue
        suites=info['suites']
        require(isinstance(suites,dict) and len(suites)<=128)
        require(all((s in SUITES or re.fullmatch(r'(?:docker-[a-z][a-z0-9_-]{0,30}|run-[a-z][a-z0-9-]{0,23}(?:_file)?)',s))
                    and type(cost) is int and 128<=cost<=65536 for s,cost in suites.items()))
        result['projects'][name]=suites
        # A busy database runtime remains discoverable for submissions. Only
        # advertised costs in projects can grant a lease on this poll.
        deferred=info.get('deferred',[])
        require(type(deferred) is list and len(deferred)+len(suites)<=128 and all(
            type(k) is str and re.fullmatch(r'run-[a-z][a-z0-9-]{0,23}(?:_file)?',k) and k not in suites for k in deferred))
        if deferred:result.setdefault('deferred',{})[name]=deferred
        sizes=info.get('sizes',{})
        require(type(sizes) is dict and len(sizes)<=len(suites))
        for key,pair in sizes.items():
            require(key in suites and type(pair) is list and len(pair)==2 and all(type(x) is int for x in pair))
            minimum=max(128,suites[key]*3//4)
            if key in ('test','lint') or (key.startswith('run-') and key.endswith('_file')):
                minimum=min(minimum,max(1024,(3*suites[key]+7)//8))
            require(minimum<=pair[0]<=suites[key]<=pair[1]<=min(65536,(suites[key]*5+3)//4))
        result['sizes'][name]=sizes
    return result

def permits(peer,j):
    if j.get('failFast') and not peer.get('failFast'):return 0
    suites=peer['projects'].get(j['project'],{})
    key='docker-auto' if re.fullmatch('docker-auto-[a-f0-9]{24}',j['suite']) else j['suite']
    if key.startswith('run-') and '_' in key:key=key.split('_')[0]+'_file'
    cost=suites.get(key,0)
    pair=peer.get('sizes',{}).get(j['project'],{}).get(key)
    if pair and j.get('sizeHint') in ('small','large'):return pair[0 if j['sizeHint']=='small' else 1]
    return cost

def runtimes(base,project):
    names=set()
    for f in (base/'workers').glob('*'):
        if PEER.fullmatch(f.name) and not f.is_symlink():
            record=json.loads(f.read_text())
            names.update(k for k in record['projects'].get(project,{}) if k.startswith('run-'))
            names.update(record.get('deferred',{}).get(project,[]))
    return sorted(names)

def order(job):
    return (-job.get('priority',50),job.get('submittedNs',job.get('created',0)*10**9))


def poll(base,data,projects,jobs,save,now=None):
    now=int(time.time() if now is None else now)
    peer=validate(data,projects)
    worker=peer['worker']
    renew=data.get('renew',{})
    require(isinstance(renew,dict) and len(renew)<=SLOT_LIMIT)
    peer['at']=now
    pending=[j for j in jobs() if j['status'] in ('queued','running')]
    candidate=None
    low=False
    offers=[]
    details=[]
    floor=data.get('minPriority',0)
    require(type(floor) is int and 0<=floor<=101)
    selection=data.get('selection')
    if selection is not None:
        require(type(selection) is list and len(selection)==2 and all(type(n) is int for n in selection)
                and 0<=selection[0]<=100 and 128<=selection[1]<=65536)
    for j in sorted(pending,key=order):
        if j['status']=='running':
            if j.get('worker')==worker and j.get('lease') and renew.get(j['id'])==j['lease']:
                j.update(expires=now+LEASE)
                save(j)
                continue
            if j.get('expires',0)>now:continue
        if j.get('delay',0)>now:continue
        cost=permits(peer,j)
        if not cost:continue
        rank=j.get('priority',50)
        if (not candidate and peer['state']=='ready' and peer['busy']<peer['slots'] and rank>=floor
                and (selection is None or selection==[rank,cost])):
            if peer['free']>=cost:
                candidate=j
                continue
            low=True
        age=max(0,now-j.get('created',now))
        offers.append([rank,cost,age])
        # A separate display channel never participates in ordering or leasing.
        if data.get('wantActivity') is True and len(details)<256:
            suite=j['suite'] if j['suite'] in SUITES else 'docker' if j['suite'].startswith('docker-') else 'custom'
            details.append([reference(j['id']),public_label(j['project']),suite,rank,age,cost])
    if low and not candidate:peer['state']='memory'
    if candidate:
        candidate.pop('progress',None)
        candidate.pop('alert',None)
        candidate.update(status='running',worker=worker,route=worker.split('-')[0],lease=secrets.token_hex(16),
                         expires=now+LEASE,summary='claimed')
        save(candidate)
        peer['busy']+=1
        if peer['busy']>=peer['slots']:peer['state']='busy'
    try:prune_node_locks(base,projects,pending,now)
    except OSError:pass  # Maintenance must not prevent dispatch or lease renewal.
    directory=base/'workers'
    require(directory.resolve()==directory)
    directory.mkdir(mode=0o700,exist_ok=True)
    path=directory/worker
    # An older listener can still be draining during a rolling upgrade.
    # Keep a recent independent observation until the first native report.
    # An explicit empty list clears the display immediately.
    if 'activity' in data:
        peer['activityAt']=now
    elif path.is_file() and not path.is_symlink():
        try:
            previous=json.loads(path.read_text())
            if 0<=now-previous['activityAt']<30:
                peer['activityAt']=previous['activityAt']
                peer['activity']=list(activity_rows(previous.get('activity')))
        except (OSError,KeyError,ValueError,TypeError):pass
    tmp=path.with_suffix('.tmp')
    tmp.write_text(json.dumps(peer))
    os.replace(tmp,path)
    ticket=None
    if candidate:
        ticket={k:candidate[k] for k in ('id','project','suite','commit','lease','worker','failFast') if k in candidate}
        if data.get('testIndex') is True:ticket['testIndex']=True
        if data.get('sizeHints') is True:ticket['sizeHint']=candidate.get('sizeHint','normal')
        if data.get('wantActivity') is True:ticket['priority']=candidate.get('priority',50)
    if data.get('wantOffers') is True:
        reply={'ticket':ticket,'offers':offers[:20]}
        if data.get('wantActivity') is True:reply['queueDetails']=details
        if data.get('wantSlotLimit') is True:reply['slotLimit']=SLOT_LIMIT
        if data.get('wantFocusedHints') is True:reply['focusedHints']=True
        return reply
    return ticket

LOCK_TTL=30*86400
LOCK_COUNT=128
LOCK_BYTES=256*1024*1024
LOCK_KEY=re.compile(r'[0-9a-f]{64}')


def lock_scope(owner):
    return hashlib.sha256(json.dumps(owner).encode()).hexdigest()


def prune_node_locks(base,projects,pending,now):
    """Called under the queue lock, once an hour or after a new publication."""
    root=base/'node-locks'
    if not root.is_dir() or root.resolve()!=root:return
    stamp=root/'.sweep'
    if stamp.is_symlink():return
    if stamp.exists() and 0<=now-stamp.stat().st_mtime<3600:return
    # A lease pins only its selected dependency graph, not the entire project.
    pinned=set()
    for j in pending:
        project=j['project']
        if (j['status']=='running' and j.get('expires',0)>now and LOCK_KEY.fullmatch(j.get('nodeLock',''))
                and project in projects):
            pinned.add(root/lock_scope((project,projects[project]['slug']))/j['nodeLock'])
    stamp.touch(mode=0o600)
    os.utime(stamp,(now,now))
    entries=[]
    directories=[]
    for directory in root.iterdir():
        if not LOCK_KEY.fullmatch(directory.name) or directory.is_symlink() or not directory.is_dir():
            continue
        directories.append(directory)
        for path in directory.iterdir():
            info=path.lstat()
            if not stat.S_ISREG(info.st_mode):continue
            if re.fullmatch(r'\.upload-[a-z0-9_]{8}',path.name) and now-info.st_mtime>86400:
                path.unlink(missing_ok=True)
            elif LOCK_KEY.fullmatch(path.name) and info.st_nlink==1:
                entries.append((info.st_mtime,path,info.st_size))
    count=len(entries)
    total=sum(item[2] for item in entries)
    for used,path,size in sorted(entries):
        if now-used<LOCK_TTL and count<=LOCK_COUNT and total<=LOCK_BYTES:break
        if path in pinned:continue
        # Check the worker-specific digest header before deleting an old entry.
        try:
            with path.open('rb') as stream:
                if not re.fullmatch(rb'[a-f0-9]{64}\n',stream.readline(66)):continue
            path.unlink()
        except OSError:
            continue
        count-=1
        total-=size
    busy={path.parent for path in pinned}
    for directory in directories:
        if directory not in busy:
            try:directory.rmdir()  # Empty generated scopes only.
            except OSError:pass


def node_lock(base,authorize,source,out):
    """Exchange only a generated lock for the leased job's project, never source or commands."""
    import shutil, tempfile
    maximum=24*1024*1024
    header=re.fullmatch(rb'(get|put) ([a-f0-9]{64}) (-|[a-f0-9]{64})\n',source.readline(140))
    if not header:raise ValueError('Bad lock header')
    method,key,digest=header.groups()
    owner=authorize(key.decode())
    scope=lock_scope(owner)
    directory=base/'node-locks'/scope
    if directory.resolve()!=directory:raise ValueError('Unsafe lock directory')
    path=directory/key.decode()
    if method==b'put':
        if digest==b'-':raise ValueError('Missing digest')
        directory.mkdir(parents=True,exist_ok=True,mode=0o700)
        # Stream outside the global queue lock. A hard link publishes the first
        # verified upload atomically and cannot replace another worker's choice.
        tmp=tempfile.NamedTemporaryFile(dir=directory,prefix='.upload-',delete=False)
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
            if authorize(key.decode())!=owner:raise ValueError('Job changed')
            try:
                os.link(tmp.name,path)
            except FileExistsError:
                pass
            else:
                # Request a budget check at the next poll, even during a busy hour.
                try:(directory.parent/'.sweep').unlink(missing_ok=True)
                except OSError:pass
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
        # A matching local digest is a cache hit too. Do not rely on filesystem atime.
        os.utime(path)
        if stored==digest+b'\n':
            out.write(b'match\n')
        else:
            out.write(b'data '+stored)
            shutil.copyfileobj(f,out,65536)


def reports(base,now):
    directory=base/'workers'
    for f in sorted(directory.glob('*')):
        if not PEER.fullmatch(f.name) or f.is_symlink():continue
        try:
            d=json.loads(f.read_text())
            age=max(0,now-d['at'])
            state='offline' if age>OFFLINE else d['state']
            if state not in STATES|{'offline'} or not all(type(d[k]) is int for k in ('busy','free','slots')):continue
            yield f.name,state,age,d
        except (KeyError,OSError,ValueError,TypeError):continue

def worker_lines(peers,job=None):
    rows=[]
    for name,state,age,d in peers:
        if job and not permits(d,job):continue
        if job and state=='ready' and permits(d,job)>d['free']:state='memory'
        fields=[f"{name} {state}",f"running={d['busy']}",f"dispatchBudgetMiB={d['free']}"]
        for key in ('hostAvailableMiB','localWaiting','otherWaiting','reservedMiB'):
            if key in d:fields.append(f"{key}={d[key]}")
        if job:fields.append(f"estimateMiB={permits(d,job)}")
        if state!='offline' and d.get('hold'):fields.append('hold='+d['hold'])
        if state!='offline' and d.get('omitted'):fields.append('omitted='+str(d['omitted']))
        rows.append(' '.join(fields+[f"last-seen={age}s"]))
    return rows

def describe(base,job=None):
    rows=worker_lines(reports(base,int(time.time())),job)
    return '\n'.join(rows) or 'No matching worker has checked in yet.'

def waiting_reason(job,peers,now):
    if job.get('delay',0)>now:return 'retry in '+str(int(job['delay']-now))+'s'
    # Report the best eligible worker. A full or offline peer cannot explain
    # a delay if a second worker can claim this job on its next poll.
    choices=[]
    for name,state,age,d in peers:
        cost=permits(d,job)
        if not cost:
            suite=job['suite'].split('_')[0]+'_file' if '_' in job['suite'] else job['suite']
            if suite not in d.get('deferred',{}).get(job['project'],[]):continue
        if state=='offline':reason='offline'
        elif not cost:reason='waiting for PostgreSQL'
        elif state in ('engine','storage','preview','starting'):reason=state
        elif d.get('hold') not in (None,'next SSH poll','waiting for memory'):reason=d['hold']
        elif cost>d['free']:reason=f"memory {d['free']}/{cost} MiB available"
        elif state=='ready' and d['busy']<d['slots']:reason='next poll'
        elif d.get('reservedMiB'):reason='older job priority'
        else:reason=d.get('hold') or ('all slots occupied' if d['busy']>=d['slots'] else state)
        choices.append((reason!='next poll',state=='offline',-d['free'],name,reason,cost))
    if not choices:return 'no compatible worker' if peers else 'no worker reports'
    _,_,_,name,reason,cost=min(choices)
    return reason+' worker='+name+(' estimateMiB='+str(cost) if cost else '')

def shared_activity(peers,known):
    # If multiple workers see the same eligible request, show a single
    # observation. A current lease wins over a prior waiting report.
    selected={}
    for name,state,seen,d in peers:
        if state=='offline':continue
        seen+=max(0,d['at']-d.get('activityAt',d['at']))
        if seen>OFFLINE:continue
        for ref,kind,label,suite,rank,age,cost,used,hold in activity_rows(d.get('activity')):
            if ref in known:continue
            fields=[label,suite,'priority='+str(rank),'estimateMiB='+str(cost)]
            if kind=='waiting':
                fields.extend(['wait='+str(age+seen)+'s','hold='+(hold or 'dispatch order')])
            else:
                fields.append('age='+str(age+seen)+'s')
                if used is not None:fields.append('usedMiB='+str(used))
            row=(kind!='running',seen,name,kind,' '.join(fields))
            if ref not in selected or row<selected[ref]:selected[ref]=row
    return [[ref,kind,name,seen,detail] for ref,(_,seen,name,kind,detail) in selected.items()]

def queue_snapshot(base,jobs):
    # Only display fields cross the SSH boundary. Never serialize an entire
    # ticket, its lease, a worktree path, a command or a result excerpt.
    now=int(time.time())
    peers=list(reports(base,now))
    result=dict(version=1,running=[],waiting=[],workers=worker_lines(peers),
                activity=shared_activity(peers,{reference(j['id']) for j in jobs}))
    for j in sorted((x for x in jobs if x['status'] in ('running','queued')),key=order):
        fields=[j['project'],j['suite'],j['commit'][:10],'priority='+str(j.get('priority',50)),
                'size='+j.get('sizeHint','normal'),'session='+j.get('sourceSession','-')]
        if j['status']=='running' and j.get('expires',now+1)>now:
            fields.append('worker='+j.get('worker',j.get('route','unknown')))
            p=j.get('progress')
            if p:
                fields.extend(['stage='+p['stage'],f"elapsed={p['elapsed']}s",f"quiet={p['quiet']}s"])
                if now-p['time']>240:fields.append(f"last-update={now-p['time']}s")
            result['running'].append([j['id'],' '.join(fields)])
        else:
            reason=waiting_reason(j,peers,now)
            if j['status']=='running':reason='expired lease, awaiting reclaim. '+reason
            fields.extend(['wait='+str(max(0,now-int(j['created'])))+'s','hold='+reason])
            result['waiting'].append([j['id'],' '.join(fields)])
    return result
