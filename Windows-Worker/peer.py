"""Shared outbound SSH transport for Windows and rootless Linux workers."""
import json,os,re,secrets,time
from pathlib import Path

def identity(state,kind):
    path=state/'worker-id'
    if not path.exists():
        with path.open('x') as f:f.write(secrets.token_hex(8))
    key=path.read_text().strip()
    if not re.fullmatch('[0-9a-f]{16}',key):raise ValueError('Invalid local worker ID')
    return kind+'-'+key

def suite_key(suite):
    if re.fullmatch('docker-auto-[a-f0-9]{24}',suite):return 'docker-auto'
    if suite.startswith('run-') and '_' in suite:return suite.split('_')[0]+'_file'
    return suite

def focused(suite):
    return suite in ('lint','test') or (suite.startswith('run-') and suite.endswith('_file'))


def postgres(cfg,suite):
    """Serialize PostgreSQL lifecycle work per worker, including custom runtimes."""
    if cfg.get('profile')=='fullstack' and suite in ('php','check','test'):return True
    if suite.startswith('run-'):
        profile=cfg.get('runtimes',{}).get(suite[4:].split('_')[0],{})
        return profile.get('postgres') is True or any(
            re.search(r'(?i)\b(?:pg_restore|dropdb|createdb|initdb|pg_ctl|postgres)\b',arg)
            for arg in profile.get('argv',[]))
    return False


def projects_for(r,host,kind,plan=None):
    roster={}
    for name,cfg in list(r.projects.items()):
        if not cfg.get('slug'):continue
        profile=cfg.get('profile','npm')
        if host not in cfg.get('workerHosts',cfg.get('dockerDiscovery',{})):continue
        if kind!='windows' and profile not in ('auto','runtime','npm','pnpm','monorepo','editor','module','scripts','templates','static-site','backend','modular'):continue
        names=['check','lint','test','build']
        if profile not in ('static-site','editor'):names.append('typecheck')
        if kind=='windows':
            if profile=='fullstack':names+=['php','js']
            if profile=='monorepo' and 'incident' in cfg:names.append('incident')
            if r.layout_settings(cfg) is not None:names.append('layout')
            if host in cfg.get('dockerDiscovery',{}):names.append('docker-auto')
            names.extend('docker-'+k for k,v in cfg.get('dockerTests',{}).items() if v.get('host')==host)
        if profile=='runtime':names=[]
        elif 'node-test' not in cfg.get('runtimes',{}):
            names.append('run-node-test_file')
        if profile=='auto':
            import auto_runtime
            names.extend('run-auto-'+k for k in auto_runtime.LANGUAGES if 'auto-'+k not in cfg.get('runtimes',{}))
        for k,v in cfg.get('runtimes',{}).items():
            if kind!='windows' and v.get('fixtures'):continue
            names.append('run-'+k+('_file' if '{file}' in v['argv'] else ''))
        # A static overestimate here prevents eligible work from ever reaching
        # the local memory check. Use the same per-suite history on both sides.
        costs={}
        deferred=[]
        sizes={}
        for suite in names:
            # Keep advertising unrelated suites and renewing all existing leases.
            if getattr(plan,'postgres_busy',False) and postgres(cfg,suite):
                if suite.startswith('run-'):deferred.append(suite)
                continue
            if plan is None:
                costs[suite]=min(65536,max(128,r.estimate(cfg,suite)))
                continue
            budgets=plan.budgets({'project':name,'suite':suite})
            costs[suite]=budgets['normal']
            if budgets['small']!=budgets['large']:sizes[suite]=[budgets['small'],budgets['large']]
        roster[name]={'slug':cfg['slug'],'profile':profile,'suites':costs}
        if sizes:roster[name]['sizes']=sizes
        if deferred:roster[name]['deferred']=deferred
    return roster

def poll(r,host,kind,status,busy,slots,free,renew,plan=None):
    # Older coordinators validate at most six slots and renewals. Negotiate
    # larger reports per host, without constraining the local scheduler.
    wire=plan.peerLimits.get(host,6) if plan is not None else 6
    data={'worker':identity(r.state,kind),'projects':projects_for(r,host,kind,plan),'state':status,'failFast':True,'testIndex':True,
          'busy':min(wire,busy),'slots':min(wire,slots),'free':min(16777216,max(0,int(free))),'renew':renew}
    if plan is not None:
        data.update(wantOffers=True,minPriority=plan.floor,sizeHints=True,wantSlotLimit=True,wantFocusedHints=True)
        # The first poll and older coordinators enforce the old 75% lower bound.
        if host not in plan.focusedPeers:
            for cfg in data['projects'].values():
                for suite,pair in cfg.get('sizes',{}).items():
                    pair[0]=max(pair[0],cfg['suites'][suite]*3//4)
    value=json.loads(r.get(r.ssh(host,'_poll'),input=json.dumps(data).encode(),timeout=14))
    if data.get('wantOffers') and isinstance(value,dict) and 'offers' in value:
        rows=value['offers']
        if (type(rows)!=list or len(rows)>20 or any(type(row)!=list or len(row)!=3
                or any(type(n)!=int for n in row) or not 0<=row[0]<=100
                or not 128<=row[1]<=65536 or not 0<=row[2]<=31536000 for row in rows)):
            raise ValueError('Invalid queue offers')
        if value.get('focusedHints') is True:plan.focusedPeers.add(host)
        else:plan.focusedPeers.discard(host)
        maximum=value.get('slotLimit',6)
        if type(maximum) is int and 6<=maximum<=256:plan.peerLimits[host]=maximum
        plan.offers[host]=(time.time(),rows)
        value=value['ticket']
    if value is None:return None
    j={k:value[k] for k in ('project','suite','commit','id','lease','worker')}
    if value.get('testIndex') is True:j['testIndex']=True
    if 'failFast' in value:
        if value['failFast'] is not True or j['suite'] not in ('check','test'):
            raise ValueError('Invalid fail-fast request')
        j['failFast']=True
    if 'sizeHint' in value:
        if value['sizeHint'] not in ('small','normal','large'):raise ValueError('Unexpected size hint')
        j['sizeHint']=value['sizeHint']
    j['host']=host
    key=suite_key(j['suite'])
    if (status!='ready' or j['worker']!=data['worker'] or not r.valid(j)
        or key not in data['projects'].get(j['project'],{}).get('suites',{})):raise ValueError('Unexpected worker claim')
    return j

def persist(folder,j,result):
    if j['host']!='local' and 'lease' in j:
        ticket=folder/'report.pending'
        tmp=ticket.with_suffix('.new')
        tmp.write_text(json.dumps({k:j[k] for k in ('host','project','suite','commit','id','lease','testIndex') if k in j}))
        os.replace(tmp,ticket)
    tmp=folder/'result.new'
    tmp.write_text(json.dumps(dict(result,project=j['project'],suite=j['suite'],host=j['host'],id=j['id']),indent=2))
    os.replace(tmp,folder/'result.json')

def flush(r,hosts,live):
    # Deliver only a locally recorded receipt to its original, still registered host.
    for ticket in r.state.glob('*/report.pending'):
        folder=ticket.parent
        if (folder.name in live or not re.fullmatch(r'[a-f0-9]{16}',folder.name)
            or ticket.resolve()!=ticket or not (folder/'result.json').is_file()):continue
        try:
            j=json.loads(ticket.read_text())
            if j['host'] not in hosts or j['host']=='local' or j['id']!=folder.name or not r.valid(j):continue
            if r.replay_result(j,folder):ticket.unlink(missing_ok=True)
        except (OSError,ValueError,KeyError,TypeError,r.sp.SubprocessError):
            break
