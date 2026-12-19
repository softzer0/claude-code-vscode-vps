"""Admission for a single bounded job on a dedicated development VPS."""
import json, os, pathlib, secrets, shutil, subprocess, time

ROOT=pathlib.Path(__file__).resolve().parent
MIB=1024**2

def budget(key,suite):
    if suite=='layout' or suite.startswith(('docker-','run-')):return 0
    profile=json.loads((ROOT/'projects.json').read_text())[key]
    name=profile.get('profile','npm')
    if name in ('auto','npm','pnpm'):return int(profile.get('jobMiB',3072))
    if name=='fullstack' and suite in ('check','test','php'):return 0
    if name=='editor':return 1024
    if name=='templates' or (name=='static-site' and suite=='test'):return 2048
    if name not in ('monorepo','modular','fullstack','backend','static-site') and suite!='build':return 3072
    return 5120

def decide(cost,host_free,account_free,cpu,idle,pressure,disk,busy):
    if not cost:return 'requires Windows image'
    if busy:return 'VPS slot occupied'
    if host_free<cost+1536 or account_free<cost+768:return 'limited memory'
    if cpu<150 or idle<1.35:return 'limited CPU'
    if pressure:return 'host pressure'
    if disk<8192:return 'limited disk'
    return 'vps'

def idle_time():
    allowed=os.sched_getaffinity(0)
    return sum(int(row.split()[4]) for row in pathlib.Path('/proc/stat').read_text().splitlines()
               if row.startswith('cpu') and row.split()[0][3:].isdigit() and int(row.split()[0][3:]) in allowed)

def measure():
    import pwd
    uid=os.getuid()
    if pwd.getpwuid(uid).pw_name!='claudedev' or uid==0:raise ValueError()
    group=f'user-{uid}.slice'
    if not pathlib.Path('/proc/self/cgroup').read_text().startswith('0::/user.slice/'+group+'/'):raise ValueError()
    if not (pathlib.Path('/etc/systemd/system')/(group+'.d')/'90-claude-dev.conf').is_file():raise ValueError()
    if not pathlib.Path('/usr/bin/podman').is_file() or os.access('/var/run/docker.sock',os.W_OK):raise ValueError()
    cg=pathlib.Path('/sys/fs/cgroup/user.slice')/group
    quota,period=map(int,(cg/'cpu.max').read_text().split())
    t=time.monotonic();i=idle_time()
    usage=lambda:int((cg/'cpu.stat').read_text().split('usage_usec ')[1].split()[0])
    first=usage()
    time.sleep(.35)
    duration=time.monotonic()-t
    idle=(idle_time()-i)/os.sysconf('SC_CLK_TCK')/duration
    capacity=100*quota/period
    available_cpu=min(idle,capacity/100-(usage()-first)/1000000/duration)
    host=int(pathlib.Path('/proc/meminfo').read_text().split('MemAvailable:')[1].split()[0])//1024
    free=(int((cg/'memory.high').read_text())-int((cg/'memory.current').read_text()))//MIB
    psi=lambda path:float(path.read_text().split('avg10=')[1].split()[0])
    pressure=(psi(pathlib.Path('/proc/pressure/memory'))>=1 or psi(cg/'memory.pressure')>=1 or
              psi(pathlib.Path('/proc/pressure/cpu'))>=20 or psi(cg/'cpu.pressure')>=20)
    disk=min(shutil.disk_usage(ROOT).free,shutil.disk_usage('/tmp').free)//MIB
    return host,free,capacity,available_cpu,pressure,disk

def describe():
    try:
        stats=measure()
        return 'Host free %d MiB, account headroom %d MiB, CPU cap %.0f%%, idle %.2f cores, pressure %s, disk %d MiB. '%stats + ', '.join(
            str(cost)+' MiB '+decide(cost,*stats,False) for cost in (1024,2048,3072,5120))
    except Exception:return 'Windows only. No verified dedicated cgroup budget or rootless Podman.'

def submit(j,queue,save):
    cost=budget(j['project'],j['suite'])
    reason='Windows only'
    try:
        busy=any(q.get('route')=='vps' and q.get('expires',0)>time.time() for q in queue)
        reason=decide(cost,*measure(),busy)
    except Exception:pass
    if reason=='vps':
        j.update(status='running',route='vps',lease=secrets.token_hex(16),expires=int(time.time())+7200)
        save(j)
        try:
            subprocess.run(['/usr/bin/systemd-run','--user','--quiet','--no-block','--collect',
                '--unit=claude-check-'+j['id'],'-p','RuntimeMaxSec=6600','-p','CPUQuota=100%',
                '-p','MemoryMax='+str(cost+384)+'M','-p','TasksMax=320',
                '/usr/bin/python3','-B',str(ROOT/'vps-worker.py'),j['id']],check=True,timeout=8,
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            return
        except Exception:reason='VPS runner unavailable'
    j.update(status='queued',route='windows',summary=reason)
    save(j)
