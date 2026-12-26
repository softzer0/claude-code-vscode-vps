#!/usr/bin/env python3
"""Resource-aware outbound worker for a dedicated Linux user, independent of the development host."""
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

def host_available():
    return int(next(s.split()[1] for s in Path('/proc/meminfo').read_text().splitlines()
                    if s.startswith('MemAvailable:')))//1024

def capacity(policy=r.FAST):
    if MAC:return desktop.capacity(r)
    if os.geteuid()==0 or os.access('/var/run/docker.sock',os.W_OK) or not os.access('/usr/bin/podman',os.X_OK):return 'engine',0
    info=json.loads(r.dc('info','--format','json',timeout=10))['host']
    if not info['security']['rootless'] or info['cgroupVersion']!='v2':return 'engine',0
    if shutil.disk_usage(ROOT).free<8192*1048576:return 'storage',0
    available=host_available()
    available-={r.FAST:896,r.BALANCED:1536,r.CAUTIOUS:2048}[policy]
    cg=Path('/sys/fs/cgroup')/Path('/proc/self/cgroup').read_text().split('::')[-1].strip().lstrip('/')
    for folder in (cg,*cg.parents):
        if folder==Path('/sys/fs/cgroup'):break
        if folder.name=='claude-check-worker.service' or not (folder/'memory.max').exists():continue
        used=int((folder/'memory.current').read_text())
        for key in ('memory.max','memory.high'):
            bound=(folder/key).read_text().strip()
            if bound.isdigit():available=min(available,(int(bound)-used)//1048576-policy.floor)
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

def cpu_capacity(samples=None):
    # A constrained parent can saturate even when the host is mostly idle.
    if MAC:return 1,None
    cores=min(os.cpu_count() or 1,len(os.sched_getaffinity(0)))
    pressure=None
    now=time.monotonic()
    # A process may see more logical CPUs than its parent cgroup can use.
    root=Path('/sys/fs/cgroup')
    try:
        relative=Path('/proc/self/cgroup').read_text().split('::')[-1].strip().lstrip('/')
        group=root/relative if '..' not in Path(relative).parts else root
        while True:
            quota=group/'cpu.max'
            if quota.is_file():
                maximum,period=quota.read_text().split()
                if maximum!='max':
                    share=int(maximum)/int(period)
                    cores=min(cores,max(1,int(share)))
                    if samples is not None:
                        stats=(group/'cpu.stat').read_text().splitlines()
                        usage=int(next(line.split()[1] for line in stats if line.startswith('usage_usec ')))
                        old=samples.get(group)
                        samples[group]=(now,usage)
                        if old and now>old[0] and usage>=old[1]:
                            ratio=(usage-old[1])/((now-old[0])*1_000_000*share)
                            pressure=max(pressure or 0,min(1.,ratio))
            if group==root:break
            group=group.parent
    except (OSError,ValueError,ZeroDivisionError,StopIteration,IndexError):return 1,1.
    return cores,pressure


def slots():
    # Optional local ceiling. Host registrations still live in projects.json.
    if MAC:return 1
    try:configured=json.loads((ROOT/'hosts.json').read_bytes()).get('maxJobs','auto')
    except FileNotFoundError:configured='auto'
    except (OSError,ValueError,AttributeError):return 1
    return r.slot_limit(configured)


def available(plan,active):
    status,free=capacity(plan.policy)
    # capacity() has already deducted Linux host and parent cgroup headroom.
    plan.observe_room(free)
    growth=r.growth_budget(plan.running(active,0))[1]
    plan.maximum=max(0,free-r.growth_budget(plan.retained)[1])
    free=max(0,free-growth)
    if status=='ready' and free<128:status='memory'
    return status,free


def serve():
    with (r.state/'listener.lock').open('a') as lock,r.job_executor() as pool:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        for marker in r.state.glob('*/podman.pending'):
            if re.fullmatch('[0-9a-f]{16}',marker.parent.name):clean(marker.parent)
        jobs={}
        active={}
        cpu=r.CpuPlan()
        load=r.CpuPlan()
        quota_samples={}
        admission=r.Admission()
        plan=r.MemoryPlan()
        index=0
        last=last_poll=-1000
        while True:
            try:
                for task,job in list(jobs.items()):
                    if not task.done():continue
                    key=job.j['id']
                    if task.exception():r.log(key+' worker error '+type(task.exception()).__name__)
                    plan.record(active.pop(key))
                    del jobs[task]
                admission.policy=plan.policy=r.scheduling()
                cores,pressure=cpu_capacity(quota_samples)
                limit=slots()
                if active:plan.refresh(active.values())
                now=time.monotonic()
                try:
                    used=load.utilization(cores)
                    if pressure is not None and used is not None:used=max(pressure,used)
                except (OSError,ValueError):used=None
                # Sample between polls. Shorten the next poll for known queued
                # work, including when the previous job finished early.
                pending=any(rows for _,rows in plan.offers.values())
                interval=3 if pending and (limit is None or len(jobs)<limit) else 12 if jobs else 25
                if now-last_poll<interval:
                    admission.budget(now,used,len(jobs),limit,0,cores)
                    time.sleep(1 if jobs or pending else 3)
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
                cpu.refresh(active.values(),free,engine_cores=cores)
                waiting=sum(len(rows) for at,rows in plan.offers.values() if 0<=time.time()-at<55)
                width,_=r.parallelism(cores,admission.mean,free,len(jobs),waiting,limit,plan.policy)
                r.tune_jobs(jobs.values(),active,width)
                if hosts:
                    index=(index+1)%len(hosts)
                    ordered=hosts[index:]+hosts[:index]
                    # Renew running leases even when another host wins the next slot.
                    for host in ordered:
                        try:
                            renew={j.j['id']:j.j['lease'] for j in jobs.values() if j.j['host']==host}
                            base=admission.budget(time.monotonic(),used,len(jobs),limit,free,cores)
                            budget=base if MAC else plan.flexible(base,admission)
                            choice=plan.choose([],[],len(jobs),budget,time.time(),hosts,base=base,gate=admission)
                            budget=plan.dispatch_budget
                            plan.floor=plan.poll_floor(host,choice,budget)
                            if not MAC:plan.host_available=host_available()
                            busy=bool(admission.reason and status=='ready') or plan.floor>100
                            plan.queue_hold=admission.reason
                            if not plan.queue_hold and plan.floor>100:
                                plan.queue_hold='older job priority' if plan.reserved else 'higher priority work'
                            if status!='ready':plan.queue_hold=None
                            target_slots=admission.target(len(jobs),budget,plan,choice)
                            advertised=max(1,target_slots,len(jobs)+int(not busy and status=='ready'))
                            offer=plan.offer_budget(host,base,admission,plan.backfill_budget) if not busy else budget
                            # A previous host in this same cycle may just have
                            # started work, even if capacity sampling failed.
                            plan.active_report=list(active.values())
                            j=peer.poll(r,host,'macos' if MAC else 'linux','busy' if busy else status,
                                        len(jobs),advertised,offer,renew,plan=plan)
                            if not j:continue
                            folder=r.state/j['id']
                            if folder.exists():
                                if r.replay_result(j,folder):continue
                                if (folder/'podman.pending').exists():clean(folder)
                                if not r.prepare_retry(j,folder):continue
                            if active:plan.refresh(active.values())
                            current,remaining=available(plan,active.values())
                            cost=plan.predict(j)
                            baseline=remaining-admission.reserve(len(jobs))
                            checked=baseline
                            if not MAC and cost>baseline:
                                score=plan.confidence(j)
                                checked=plan.flexible(baseline,admission,score)
                                if checked<cost<=plan.flexible(baseline,admission):
                                    plan.restricted_offers[host]=(cost,score,time.monotonic())
                            if busy or current!='ready' or cost>min(budget,checked):
                                r.rpc(j,'_release')
                                continue
                            job=r.Job(j) if MAC else local_job.LocalJob(j)
                            # The prediction is an admission estimate. A lighter history
                            # does not shrink the configured heap or container limit.
                            job.cost=min(max(remaining,cost),5120,r.estimate(r.projects[j['project']],j['suite']))
                            item=plan.start(j,job.name)
                            # Include this claim even on the very first poll.
                            width,_=r.parallelism(cores,admission.mean,remaining,len(jobs),max(1,waiting),limit,plan.policy)
                            r.tune_jobs(jobs.values(),active,width)
                            r.tune_jobs([job],{j['id']:item},width)
                            jobs[pool.submit(execute,job)]=job
                            active[j['id']]=item
                            admission.started(time.monotonic())
                            if cost>baseline:r.log('Admitted managed check borrowedMiB='+str(cost-baseline))
                            plan.admitted()
                            if peer.postgres(r.projects[j['project']],j['suite']):plan.postgres_busy=True
                            free=max(0,remaining-cost)
                        except Exception as ex:
                            plan.offers.pop(host,None)
                            r.log(host+' contact failed '+type(ex).__name__)
                # Keep active IDs available to the local queue display even
                # when a coordinator cannot be reached. Never persist leases.
                hold={'engine':'engine unavailable','storage':'low disk space','memory':'waiting for memory'}.get(status)
                if not hold and pending:hold=getattr(plan,'queue_hold',None)
                r.publish_status(dict(time=int(time.time()),pid=os.getpid(),jobs=list(active.values()),
                    active=list(active),availableMiB=plan.host_available,queueHold=hold,
                    dispatchBudgetMiB=getattr(plan,'dispatch_budget',None) if hosts else None,
                    recentCpuPercent=round(admission.mean*100) if admission.mean is not None else None))
            except Exception as ex:r.log('listener '+type(ex).__name__)
            time.sleep(1 if active or any(rows for _,rows in plan.offers.values()) else 5)

if __name__=='__main__':
    if sys.argv[1:]==['check']:print(capacity(r.scheduling()))
    elif sys.argv[1:]==['serve']:serve()
    elif sys.argv[1:2]==['queue']:r.manage_queue('queue',sys.argv[2:])
    else:raise SystemExit('Expected check, queue or serve')
