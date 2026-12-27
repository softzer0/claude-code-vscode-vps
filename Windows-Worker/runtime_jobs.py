"""Operator-defined offline jobs. A request can only select a profile and an optional Git file."""
import argparse,hashlib,json,os,re,shlex,subprocess,sys,tarfile,tempfile
from pathlib import Path
ROOT=Path(__file__).resolve().parent
NAME=r'[a-z][a-z0-9-]{0,23}'
SUITE=re.compile(r'run-('+NAME+r')(?:_([0-9a-f]{24}))?')
IMAGE=re.compile(r'sha256:[a-f0-9]{64}')
def check(cfg):
    if not (isinstance(cfg,dict) and IMAGE.fullmatch(cfg['image'])
            and type(cfg['argv']) is list and 1<=len(cfg['argv'])<=64
            and all(isinstance(t,str) and 0<len(t)<=512 and t.isprintable() for t in cfg['argv'])
            and cfg['argv'][0]!='{file}' and cfg['argv'].count('{file}')<=1
            and type(cfg.get('postgres',False)) is bool
            and type(cfg.get('fixtures',False)) is bool):
        raise ValueError('Invalid worker runtime profile')
    return cfg

def resolve(archive,suite,project):
    match=SUITE.fullmatch(suite)
    if not match:raise ValueError('Bad runtime name')
    cfg=check(project['runtimes'][match[1]])
    argv=cfg['argv'][:]
    if bool(match[2])!=('{file}' in argv):raise ValueError('Wrong file selection')
    if match[2]:
        with tarfile.open(archive,'r:') as tf:
            hits=[m for m in tf if m.isfile() and hashlib.sha256(m.name.encode()).hexdigest()[:24]==match[2]]
        if len(hits)!=1:raise ValueError('Missing test in archive')
        path=hits[0].name
        if (len(path)>240 or not path.isprintable() or path.startswith('/') or '\\' in path or
                any(p in ('','.','..','.git') for p in path.split('/'))):raise ValueError('Invalid test path')
        argv[argv.index('{file}')]='./'+path
    return cfg,shlex.join(argv)

def execute(job,archive,r):
    job.stage='runtime-profile'
    j=job.j
    profile=r.projects[j['project']]
    if j['host']=='local':
        if not profile.get('path'):raise ValueError('Missing registered checkout')
    elif j['host'] not in profile.get('workerHosts',profile.get('dockerDiscovery',{})):raise ValueError('Unregistered host')
    cfg,command=resolve(archive,j['suite'],profile)
    if j['host']=='local' and cfg.get('fixtures'):raise ValueError('Fixtures need a registered SSH host')
    image=cfg['image']
    try:r.dc('image','inspect',image,'--format','{{.Id}}')
    except r.sp.CalledProcessError:
        with job.out.open('ab') as f:f.write(b'\nError: Cached worker image is missing. Restore or register the prepared image.\n')
        raise
    n=job.name+'-js'
    job.containers.append(n)
    job.stage='container'
    extra=[]
    if cfg.get('fixtures'):
        if not job.managed:raise ValueError('Fixture bridge needs Windows')
        volume=job.name+'-data'
        r.dc('volume','create','--label',job.label,volume)
        if r.dc('volume','ls','--filter','label='+job.label,'--format','{{.Name}}')!=volume:raise ValueError('Volume mismatch')
        extra=['--mount','type=volume,src='+volume+',dst=/fixtures,volume-nocopy']
    memory='2048m' if extra else str(min(5120,int(profile.get('jobMiB',3072))))+'m'
    r.dc('run','--init','--pull=never','--network=none','--cap-drop=ALL','--security-opt=no-new-privileges',
         '--user=1000:1000','--label',job.label,'--name',n,'--memory='+memory,'--memory-swap='+memory,
         '--pids-limit=240','--cpus=1','-e','HOME=/tmp/runner','-e','CI=1','--entrypoint=sh',
         *extra,'-d',image,'-ec','mkdir -p /tmp/project /tmp/runner && exec sleep 25200')
    if extra:r.dc('exec','-u','0',n,'chmod','1777','/fixtures')
    r.dc('cp',str(archive),n+':/tmp/input.tar',timeout=120)
    r.dc('exec','-u','0',n,'chmod','0444','/tmp/input.tar')
    job.cmd(n,'unpack','tar --no-same-owner --no-same-permissions -xf /tmp/input.tar')
    if extra:
        import docker_jobs
        images={**docker_jobs.BASE_IMAGES,**profile['dockerDiscovery'][j['host']]}
        docker_jobs.install_bridge(job,n,r.dc)
        with docker_jobs.Bridge(job,n,r.docker,{'images':images},runtime=True) as bridge:
            job.cmd(n,'runtime','PATH=/tmp/worker-bin:$PATH TMPDIR=/fixtures '+command,timeout=7200)
            if bridge.failed or not bridge.policy.used:
                with job.out.open('ab') as f:f.write(b'\nError: The requested fixture did not run.\n')
                raise docker_jobs.IncompleteDockerTests()
    else:job.cmd(n,'runtime',command,timeout=7200)

def main():
    p=argparse.ArgumentParser(description='Register a local image once. No build or pull is performed.')
    p.add_argument('--postgres',action='store_true',help='Serialize this PostgreSQL-heavy runtime with other database resets')
    p.add_argument('--fixtures',action='store_true',help='Require a Windows Docker fixture through the limited CLI bridge')
    p.add_argument('project')
    p.add_argument('name')
    p.add_argument('image')
    p.add_argument('command',nargs=argparse.REMAINDER)
    a=p.parse_args()
    path=ROOT/'projects.json'
    before=path.read_bytes()
    projects=json.loads(before)
    if a.project not in projects or not re.fullmatch(NAME,a.name):p.error('Use a registered project and a short lowercase profile name.')
    if a.fixtures and os.name!='nt':p.error('The optional fixture bridge requires Windows.')
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._:/@-]{0,255}',a.image):p.error('Invalid image')
    engine=['docker.exe','--context','desktop-linux'] if os.name=='nt' else ['/usr/bin/podman','--remote=false']
    if sys.platform=='darwin':
        import desktop
        engine=desktop.engine()
    raw=json.loads(subprocess.check_output(engine+['image','inspect',a.image],timeout=25))[0]
    ident=raw.get('Id') or raw.get('ID')
    if not ident.startswith('sha256:'):ident='sha256:'+ident
    if raw.get('Os',raw.get('OsName','linux'))!='linux':p.error('Expected Linux image')
    cfg=check(dict(argv=a.command,image=ident,fixtures=a.fixtures))
    if a.postgres:cfg['postgres']=True
    probe='for x in sh tar mkdir sleep chmod'+(' node' if a.fixtures else '')+'; do command -v "$x" >/dev/null || exit 1; done'
    subprocess.run(engine+['run','--rm','--pull=never','--network=none','--cpus=1','--memory=128m',
        '--pids-limit=24','--user=1000:1000','--cap-drop=ALL','--security-opt=no-new-privileges',
        '--entrypoint=sh',ident,'-ec',probe],timeout=20,check=True)
    projects[a.project].setdefault('runtimes',{})[a.name]=cfg
    if path.read_bytes()!=before:p.error('Concurrent project change. Retry.')
    with tempfile.NamedTemporaryFile(dir=ROOT,delete=False) as f:
        f.write(json.dumps(projects,indent=2).encode())
    os.replace(f.name,path)
    print('Registered',a.name,ident[:19],'for',a.project)

if __name__=='__main__':main()
