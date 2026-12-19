#!/usr/bin/env python3
"""Install the portable worker on the Linux machine that will run jobs."""
import argparse,json,os,pathlib,re,shutil,subprocess,sys,tempfile
from pathlib import Path

def put(path,body):
    if path.is_symlink() or path.resolve()!=path:raise SystemExit('Unexpected worker link')
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:f.write(body)
    os.replace(f.name,path)

def install(src,dest,host,name,slug,profile,cost):
    dest.mkdir(parents=True,exist_ok=True,mode=0o700)
    if dest.resolve()!=dest:raise SystemExit('Unexpected worker directory')
    file=dest/'projects.json'
    cfg=json.loads(file.read_text()) if file.exists() else {}
    reg=cfg.setdefault(name,dict(slug=slug,profile=profile,jobMiB=cost,workerHosts=[]))
    if [reg[k] for k in ('slug','profile','jobMiB')]!=[slug,profile,cost]:raise SystemExit('Conflicting project registration')
    if host not in reg['workerHosts']:reg['workerHosts'].append(host)
    for directory,names in [('Windows-Worker',['runner.py','failure_report.py','peer.py','runtime_jobs.py']),
            ('VPS-Setup',['vps-worker.py','scheduler.py']),('Linux-Worker',['worker.py'])]:
        for k in names:
            body=(src/directory/k).read_bytes()
            compile(body,k,'exec')
            put(dest/('local_job.py' if k=='vps-worker.py' else k),body)
    put(file,json.dumps(cfg,indent=2).encode())

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('host',help='Pinned OpenSSH alias of the queue host')
    parser.add_argument('project')
    parser.add_argument('repository',help='owner/repository')
    parser.add_argument('profile',choices=['runtime','npm','pnpm','editor','monorepo','module','scripts','templates','modular','backend','static-site'])
    parser.add_argument('--mib',type=int,default=3072,choices=[1024,2048,3072,4096,5120])
    a=parser.parse_args()
    if not (re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.-]{0,80}',a.host) and a.host!='local' and
            re.fullmatch('[a-z0-9][a-z0-9_-]{0,62}',a.project) and re.fullmatch('[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',a.repository)):
        parser.error('Expected an SSH alias, project name and owner/repository')
    if sys.platform!='linux' or not os.getuid() or os.access('/var/run/docker.sock',os.W_OK):
        parser.error('Use a dedicated Linux user without Docker access')
    for cmd in ('ssh','git','podman','systemctl','slirp4netns'):
        if not shutil.which(cmd):parser.error('Missing '+cmd)
    os.umask(0o077)
    src=Path(__file__).resolve().parents[1]
    dest=Path.home()/'.local/share/claude-worker'
    ctl=['systemctl','--user']
    subprocess.run(['ssh','-T','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ForwardAgent=no',
                    '-o','ClearAllForwardings=yes','-o','ConnectTimeout=10',a.host,'~/.local/bin/local-check','workers'],check=True)
    install(src,dest,a.host,a.project,a.repository,a.profile,a.mib)
    state=subprocess.check_output(['/usr/bin/python3','-I','-B',str(dest/'worker.py'),'check'],text=True)
    if 'engine' in state:parser.error('Check rootless Podman, cgroup v2 and subuid/subgid')
    unit=Path.home()/'.config/systemd/user/claude-check-worker.service'
    unit.parent.mkdir(parents=True,exist_ok=True)
    body=b"""[Unit]
Description=Remote project check worker
[Service]
ExecStart=/usr/bin/python3 -I -B %h/.local/share/claude-worker/worker.py serve
Restart=on-failure
RestartSec=30
Nice=10
MemoryMax=1G
CPUQuota=75%
UMask=0077
[Install]
WantedBy=default.target
"""
    if unit.exists() and unit.read_bytes()!=body:parser.error('Review the existing service first')
    put(unit,body)
    subprocess.run(ctl+['daemon-reload'],check=True)
    subprocess.run(ctl+['enable','--now',unit.name],check=True)
    print('Worker enabled. Check local-check workers on the submitting host.')
if __name__=='__main__':main()
