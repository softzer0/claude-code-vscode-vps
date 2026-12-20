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

def projects_for(r,host,kind):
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
        if profile=='auto':
            import auto_runtime
            names.extend('run-auto-'+k for k in auto_runtime.LANGUAGES if 'auto-'+k not in cfg.get('runtimes',{}))
        for k,v in cfg.get('runtimes',{}).items():
            if kind!='windows' and v.get('fixtures'):continue
            names.append('run-'+k+('_file' if '{file}' in v['argv'] else ''))
        costs={s:min(65536,max(128,r.estimate(cfg,s))) for s in names}
        roster[name]={'slug':cfg['slug'],'profile':profile,'suites':costs}
    return roster

def poll(r,host,kind,status,busy,slots,free,renew):
    data={'worker':identity(r.state,kind),'projects':projects_for(r,host,kind),'state':status,'failFast':True,
          'busy':min(6,busy),'slots':slots,'free':min(16777216,max(0,int(free))),'renew':renew}
    value=json.loads(r.get(r.ssh(host,'_poll'),input=json.dumps(data).encode(),timeout=14))
    if value is None:return None
    j={k:value[k] for k in ('project','suite','commit','id','lease','worker')}
    if 'failFast' in value:
        if value['failFast'] is not True or j['suite'] not in ('check','test'):
            raise ValueError('Invalid fail-fast request')
        j['failFast']=True
    j['host']=host
    key='docker-auto' if re.fullmatch('docker-auto-[a-f0-9]{24}',j['suite']) else j['suite']
    if key.startswith('run-') and '_' in key:key=key.split('_')[0]+'_file'
    if (status!='ready' or j['worker']!=data['worker'] or not r.valid(j)
        or key not in data['projects'].get(j['project'],{}).get('suites',{})):raise ValueError('Unexpected worker claim')
    return j

def persist(folder,j,result):
    if j['host']!='local' and 'lease' in j:
        ticket=folder/'report.pending'
        tmp=ticket.with_suffix('.new')
        tmp.write_text(json.dumps({k:j[k] for k in ('host','project','suite','commit','id','lease')}))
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
