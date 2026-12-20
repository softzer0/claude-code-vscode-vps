#!/usr/bin/env python3
"""Single-slot outbound worker for a dedicated Linux user, independent of the development host."""
import concurrent.futures as cf
import fcntl,json,os,re,shutil,sys,time
from pathlib import Path
os.umask(0o077)
ROOT=Path(__file__).resolve().parent
sys.path.insert(0,str(ROOT))
import runner as r,peer
MAC=sys.platform=='darwin'
if MAC:
    import desktop
    r.docker=desktop.docker()
else:
    import local_job

def capacity():
    if MAC:return desktop.capacity(r)
    if os.geteuid()==0 or os.access('/var/run/docker.sock',os.W_OK) or not os.access('/usr/bin/podman',os.X_OK):return 'engine',0
    info=json.loads(r.dc('info','--format','json',timeout=10))['host']
    if not info['security']['rootless'] or info['cgroupVersion']!='v2':return 'engine',0
    if shutil.disk_usage(ROOT).free<8192*1048576:return 'storage',0
    available=int(next(s.split()[1] for s in Path('/proc/meminfo').read_text().splitlines()
                       if s.startswith('MemAvailable:')))//1024-1536
    cg=Path('/sys/fs/cgroup')/Path('/proc/self/cgroup').read_text().split('::')[-1].strip().lstrip('/')
    for folder in (cg,*cg.parents):
        if folder==Path('/sys/fs/cgroup'):break
        if folder.name=='claude-check-worker.service' or not (folder/'memory.max').exists():continue
        used=int((folder/'memory.current').read_text())
        for key in ('memory.max','memory.high'):
            bound=(folder/key).read_text().strip()
            if bound.isdigit():available=min(available,(int(bound)-used)//1048576-512)
    load=os.getloadavg()[0]
    if load>len(os.sched_getaffinity(0))*0.85:return 'busy',0
    free=min(5120,available)
    return ('ready' if free>=1024 else 'memory'),max(0,free)

def clean(folder):
    marker=folder/'podman.pending'
    if not marker.is_file() or marker.resolve()!=marker:return False
    name=marker.read_text()
    if not re.fullmatch(r'opscheck-[0-9a-f]{14}',name):return False
    r.dc('rm','--ignore','--force',name+'-js')
    r.dc('volume','rm','--ignore',name)
    marker.unlink()
    return True

def execute(job):
    if MAC:return job.execute()
    marker=job.folder/'podman.pending'
    marker.write_text(job.name)
    try:return job.execute()
    finally:clean(job.folder)

def serve():
    with (r.state/'listener.lock').open('a') as lock,cf.ThreadPoolExecutor(max_workers=1) as pool:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        for marker in r.state.glob('*/podman.pending'):
            if re.fullmatch('[0-9a-f]{16}',marker.parent.name):clean(marker.parent)
        task=None
        cpu=r.CpuPlan()
        index=0
        last=0
        while True:
            try:
                if task and task.done():
                    if task.exception():r.log(job.j['id']+' worker error '+type(task.exception()).__name__)
                    task=None
                if not task:
                    updated=json.loads((ROOT/'projects.json').read_text())
                    r.projects.clear()
                    r.projects.update(updated)
                hosts=sorted({h for cfg in r.projects.values() for h in cfg['workerHosts']})
                live=[job.j['id']] if task else []
                if time.monotonic()-last>600:
                    r.housekeeping(live)
                    last=time.monotonic()
                peer.flush(r,hosts,live)
                try:status,free=capacity()
                except Exception:status,free='engine',0
                if task:
                    cpu.refresh([{'id':job.j['id'],'name':job.name,'suite':job.j['suite']}],free)
                    status='busy'
                if hosts:
                    index=(index+1)%len(hosts)
                    ordered=hosts[index:]+hosts[:index]
                    if task:ordered.sort(key=lambda h:h!=job.j['host'])
                    for host in ordered:
                        try:
                            renew={job.j['id']:job.j['lease']} if task and job.j['host']==host else {}
                            j=peer.poll(r,host,'macos' if MAC else 'linux','busy' if task else status,int(bool(task)),1,free,renew)
                            if not j:continue
                            folder=r.state/j['id']
                            if folder.exists():
                                if r.replay_result(j,folder):continue
                                if (folder/'podman.pending').exists():clean(folder)
                                if not r.prepare_retry(j,folder):continue
                            cost=r.estimate(r.projects[j['project']],j['suite'])
                            if task or cost>free or cost>5120:
                                r.rpc(j,'_release')
                                continue
                            job=r.Job(j) if MAC else local_job.LocalJob(j)
                            job.cost=cost
                            task=pool.submit(execute,job)
                        except Exception as ex:r.log(host+' contact failed '+type(ex).__name__)
            except Exception as ex:r.log('listener '+type(ex).__name__)
            time.sleep(25)

if __name__=='__main__':
    if sys.argv[1:]==['check']:print(capacity())
    elif sys.argv[1:]==['serve']:serve()
    else:raise SystemExit('Expected check or serve')
