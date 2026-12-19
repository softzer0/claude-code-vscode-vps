"""Local Docker Desktop and per-user launchd support on macOS."""
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys

LABEL='dev.claude.check-worker'


def docker():
    cli=shutil.which('docker')
    if not cli:
        raise RuntimeError('Install Docker Desktop and add the Docker CLI to PATH.')
    return [cli,'--context','desktop-linux']


def engine():
    cli=docker()
    def read(*args):
        return subprocess.check_output(cli+list(args),timeout=15,text=True).strip()
    endpoint=read('context','inspect','desktop-linux','--format','{{.Endpoints.docker.Host}}')
    if not endpoint.startswith('unix:///') or read('info','--format','{{.Name}}/{{.OSType}}')!='docker-desktop/linux':
        raise RuntimeError('Expected a local Docker Desktop Linux engine.')
    return cli


def available(report):
    page=int(re.search(r'page size of (\d+) bytes',report)[1])
    pages=sum(int(n) for n in re.findall(r'^Pages (?:free|inactive):\s+(\d+)',report,re.M))
    return page*pages//1048576


def capacity(r):
    engine()
    free=available(subprocess.check_output(['/usr/bin/vm_stat'],text=True,timeout=10))
    free=min(free,r.dockmem())-1024
    if shutil.disk_usage(r.state).free<8192*1048576:
        return 'storage',0
    return ('ready' if free>=1024 else 'memory'),max(0,min(5120,free))


def plist(dest,python,cli):
    folders=[str(Path(cli).parent),str(Path(python).parent),'/opt/homebrew/bin','/usr/local/bin','/usr/bin','/bin','/usr/sbin','/sbin']
    return plistlib.dumps(dict(Label=LABEL,ProgramArguments=[python,'-I','-B',str(dest/'worker.py'),'serve'],
        EnvironmentVariables={'PATH':':'.join(dict.fromkeys(folders))},RunAtLoad=True,KeepAlive=True,
        ThrottleInterval=30,ProcessType='Background',StandardErrorPath=str(dest/'service.log')))


def launch(dest,put):
    unit=Path.home()/'Library/LaunchAgents'/(LABEL+'.plist')
    unit.parent.mkdir(parents=True,exist_ok=True)
    body=plist(dest,sys.executable,docker()[0])
    if unit.exists() and unit.read_bytes()!=body:
        raise SystemExit('Review the existing launch agent first.')
    put(unit,body)
    domain='gui/'+str(os.getuid())
    if subprocess.run(['launchctl','print',domain+'/'+LABEL],stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL).returncode:
        subprocess.run(['launchctl','bootstrap',domain,str(unit)],check=True)
    else:
        print('Worker already loaded. Restart when idle after code upgrades.')
