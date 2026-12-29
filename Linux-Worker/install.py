#!/usr/bin/env python3
"""Install an outbound worker on Linux or macOS."""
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
    for directory,names in [('Windows-Worker',['runner.py','failure_report.py','peer.py','runtime_jobs.py','auto_runtime.py']),
            ('VPS-Setup',['vps-worker.py','scheduler.py']),('Linux-Worker',['worker.py','desktop.py','queue_permissions.py'])]:
        for k in names:
            body=(src/directory/k).read_bytes()
            compile(body,k,'exec')
            put(dest/('local_job.py' if k=='vps-worker.py' else k),body)
    put(file,json.dumps(cfg,indent=2).encode())

def preflight(mac):
    if not os.getuid() or (not mac and os.access('/var/run/docker.sock',os.W_OK)):
        raise SystemExit('Use a non-root worker account. Linux requires a dedicated user without Docker access.')
    commands=['ssh','git']+(['docker','launchctl'] if mac else ['podman','systemctl','slirp4netns'])
    for cmd in commands:
        if not shutil.which(cmd):raise SystemExit('Missing '+cmd)
    if mac:
        import desktop
        desktop.engine()
    else:
        data=json.loads(subprocess.check_output(['/usr/bin/podman','--remote=false','info','--format','json'],timeout=15))['host']
        if not data['security']['rootless'] or data['cgroupVersion']!='v2':
            raise SystemExit('Rootless Podman and cgroup v2 required.')
        subprocess.run(['systemctl','--user','show-environment'],stdout=subprocess.DEVNULL,check=True,timeout=15)

def main():
    sys.path.insert(0,str(Path(__file__).resolve().parent))
    import wake_setup
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--skip-claudewake','--skip-claude-wake',action='store_true',
                        help='Skip the local ClaudeWake reset watcher. Enabled by default and may use credits.')
    parser.add_argument('--register',action='store_true',help='Also register the project on the SSH queue host.')
    parser.add_argument('--antigravity-wake',action='store_true',
                        help='Enable usage pacing and quota recovery for Antigravity in VS Code on Linux.')
    parser.add_argument('--allow-worker-commands',action='store_true',
                        help='Allow local Claude Bash calls to the installed worker and its Linux user service.')
    parser.add_argument('--check-only',action='store_true',help='Check local prerequisites without SSH or installation.')
    mac=sys.platform=='darwin'
    if sys.platform not in ('linux','darwin'):parser.error('Use Setup-Windows.ps1 on Windows.')
    if '--check-only' in sys.argv[1:] and set(sys.argv[1:]) <= {'--check-only','--skip-claudewake','--skip-claude-wake','--allow-worker-commands','--antigravity-wake'}:
        preflight(mac)
        print('Prerequisites available. No worker installed.')
        return
    parser.add_argument('host',help='Pinned OpenSSH alias of the queue host')
    parser.add_argument('project')
    parser.add_argument('repository',help='owner/repository')
    parser.add_argument('profile',nargs='?',default='auto',choices=['auto','runtime','npm','pnpm','editor','monorepo','module','scripts','templates','modular','backend','static-site'])
    parser.add_argument('--mib',type=int,default=3072,choices=[1024,2048,3072,4096,5120])
    a=parser.parse_args()
    if a.antigravity_wake and mac:parser.error('AntigravityWake requires Linux or Windows.')
    if not (re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.-]{0,80}',a.host) and a.host!='local' and
            re.fullmatch('[a-z0-9][a-z0-9_-]{0,62}',a.project) and re.fullmatch('[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',a.repository)):
        parser.error('Expected an SSH alias, project name and owner/repository')
    if a.check_only:parser.error('Pass --check-only by itself.')
    if a.register and (a.profile not in ('auto','npm','pnpm','runtime') or a.mib==4096):
        parser.error('Remote registration needs auto, npm, pnpm or runtime and a supported budget.')
    preflight(mac)
    os.umask(0o077)
    src=Path(__file__).resolve().parents[1]
    dest=Path.home()/'.local/share/claude-worker'
    ssh=['ssh','-T','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ForwardAgent=no',
         '-o','ClearAllForwardings=yes','-o','ConnectTimeout=10',a.host,'~/.local/bin/local-check']
    subprocess.run(ssh+['workers'],check=True)
    if a.register:
        subprocess.run(ssh+['register',a.project,a.repository,a.profile,str(a.mib)],check=True)
    if mac:
        import desktop
        cli=desktop.engine()
        if not subprocess.check_output(cli+['image','ls','--quiet','node:24-bookworm']).strip():
            subprocess.run(cli+['pull','node:24-bookworm'],check=True)
        subprocess.run(cli+['run','--rm','--pull=never','--network=none','--cap-drop=ALL','--memory=128m',
                            '--user=node','node:24-bookworm','node','-v'],check=True)
    install(src,dest,a.host,a.project,a.repository,a.profile,a.mib)
    state=subprocess.check_output([sys.executable,'-I','-B',str(dest/'worker.py'),'check'],text=True)
    if 'engine' in state:parser.error('Check rootless Podman, cgroup v2 and subuid/subgid')
    if mac:
        desktop.launch(dest,put)
    else:
        enable_linux(parser)
    if a.allow_worker_commands:
        subprocess.run([sys.executable,'-I','-B','-S',str(dest/'queue_permissions.py'),'enable'],check=True)
    if not a.skip_claudewake:
        wake_setup.install(src,mac)
    if a.antigravity_wake:
        subprocess.run([sys.executable,'-I','-B','-S',str(src/'AntigravityWake/wake.py'),'install'],check=True)
    print('Worker installed. Verify with local-check workers on the submitting host.')

def enable_linux(parser):
    ctl=['systemctl','--user']
    unit=Path.home()/'.config/systemd/user/claude-check-worker.service'
    unit.parent.mkdir(parents=True,exist_ok=True)
    if sys.version_info<(3,11) or not re.fullmatch(r'/[a-zA-Z0-9_./+-]+',sys.executable):
        parser.error('Use Python 3.11+ in a simple absolute path for systemd.')
    body=b"""[Unit]
Description=Remote project check worker
[Service]
ExecStart=/usr/bin/python3 -I -B %h/.local/share/claude-worker/worker.py serve
Restart=always
RestartSec=30
Nice=10
MemoryMax=1G
CPUQuota=75%
UMask=0077
[Install]
WantedBy=default.target
"""
    body=body.replace(b'/usr/bin/python3 ',os.fsencode(sys.executable)+b' ')
    # Upgrade only an exact copy of the prior generated unit. Explicit
    # systemctl stops remain effective with Restart=always.
    previous=body.replace(b'Restart=always\n',b'Restart=on-failure\n')
    if unit.exists() and unit.read_bytes() not in (body,previous):parser.error('Review the existing service first')
    put(unit,body)
    subprocess.run(ctl+['daemon-reload'],check=True)
    subprocess.run(ctl+['enable','--now',unit.name],check=True)
if __name__=='__main__':main()
