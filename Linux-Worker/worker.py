#!/usr/bin/env python3
"""Resource-aware outbound worker for a dedicated Linux user, independent of the development host."""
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
    free=available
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

def slots():
    # The standalone service may serve several development hosts. Do not
    # change the development VPS's separate one-shot execution policy.
    if MAC:return 1
    cores=len(os.sched_getaffinity(0))
    return min(3,max(1,cores//2))


def available(plan,active):
    status,free=capacity()
    # capacity() has already deducted Linux host and parent cgroup headroom.
    growth=r.growth_budget(plan.running(active,0))[1]
    free=max(0,free-growth)
    if status=='ready' and free<128:status='memory'
    return status,free


def serve():
    limit=slots()
    with (r.state/'listener.lock').open('a') as lock,cf.ThreadPoolExecutor(max_workers=limit) as pool:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        for marker in r.state.glob('*/podman.pending'):
            if re.fullmatch('[0-9a-f]{16}',marker.parent.name):clean(marker.parent)
        jobs={}
        active={}
        cpu=r.CpuPlan()
        plan=r.MemoryPlan()
        index=0
        last=last_poll=last_start=-1000
        while True:
            try:
                for task,job in list(jobs.items()):
                    if not task.done():continue
                    key=job.j['id']
                    if task.exception():r.log(key+' worker error '+type(task.exception()).__name__)
                    plan.record(active.pop(key))
                    del jobs[task]
                if active:plan.refresh(active.values(),force=True)
                now=time.monotonic()
                if now-last_poll<(12 if active or any(rows for _,rows in plan.offers.values()) else 25):
                    time.sleep(3)
                    continue
                last_poll=now
                if not jobs:
                    updated=json.loads((ROOT/'projects.json').read_text())
                    r.projects.clear()
                    r.projects.update(updated)
                hosts=sorted({h for cfg in r.projects.values() for h in cfg['workerHosts']})
                if now-last>600:
                    r.housekeeping(list(active))
                    last=now
                peer.flush(r,hosts,list(active))
                try:status,free=available(plan,active.values())
                except Exception:status,free='engine',0
                cpu.refresh(active.values(),free)
                if hosts:
                    index=(index+1)%len(hosts)
                    ordered=hosts[index:]+hosts[:index]
                    # Renew running leases even when another host wins the next slot.
                    for host in ordered:
                        try:
                            renew={j.j['id']:j.j['lease'] for j in jobs.values() if j.j['host']==host}
                            choice=plan.choose([],[],bool(jobs),free,time.time(),hosts)
                            plan.floor=0
                            if choice:
                                rank,_,target,cost=choice
                                plan.floor=rank+int(host!=target or cost>free)
                            busy=len(jobs)>=limit or time.monotonic()-last_start<12 or plan.floor>100
                            j=peer.poll(r,host,'macos' if MAC else 'linux','busy' if busy else status,
                                        len(jobs),limit,free,renew,plan=plan)
                            if not j:continue
                            folder=r.state/j['id']
                            if folder.exists():
                                if r.replay_result(j,folder):continue
                                if (folder/'podman.pending').exists():clean(folder)
                                if not r.prepare_retry(j,folder):continue
                            current,remaining=available(plan,active.values())
                            cost=plan.predict(j)
                            if busy or current!='ready' or cost>remaining:
                                r.rpc(j,'_release')
                                continue
                            job=r.Job(j) if MAC else local_job.LocalJob(j)
                            # The prediction is an admission estimate. A lighter history
                            # does not shrink the configured heap or container limit.
                            job.cost=min(remaining,5120,r.estimate(r.projects[j['project']],j['suite']))
                            item=plan.start(j,job.name)
                            jobs[pool.submit(execute,job)]=job
                            active[j['id']]=item
                            last_start=time.monotonic()
                            free=max(0,remaining-cost)
                        except Exception as ex:
                            plan.offers.pop(host,None)
                            r.log(host+' contact failed '+type(ex).__name__)
            except Exception as ex:r.log('listener '+type(ex).__name__)
            time.sleep(3 if active else 5)

if __name__=='__main__':
    if sys.argv[1:]==['check']:print(capacity())
    elif sys.argv[1:]==['serve']:serve()
    else:raise SystemExit('Expected check or serve')
