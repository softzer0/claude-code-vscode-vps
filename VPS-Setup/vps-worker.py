#!/usr/bin/env python3
"""One short-lived unprivileged service. Never receives a shell command."""
import os, sys, re, json, fcntl, pathlib, tempfile, time, subprocess

os.umask(0o077)
for var in ('CONTAINER_HOST','CONTAINER_CONNECTION','DOCKER_HOST','DOCKER_CONTEXT'):
    os.environ.pop(var,None)
import scheduler, runner, failure_report
runner.docker=['/usr/bin/podman','--remote=false']
base=pathlib.Path.home()/'.local/state/claude-checks'

class LocalJob(runner.Job):
    def send_alert(self):
        if self.j['host']!='local':return super().send_alert()
        if not failure_report.valid_alert(self.alert):return False
        path=base/(self.j['id']+'.json')
        with (base/'.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            current=json.loads(path.read_text())
            if current.get('lease')!=self.j['lease'] or current.get('route')!='vps' or current['status']!='running':
                return False
            current.setdefault('alert',self.alert)
            with tempfile.NamedTemporaryFile(dir=base,delete=False) as f:f.write(json.dumps(current).encode())
            os.replace(f.name,path)
        return True

    def start(self,net):
        n=self.name+'-js'
        cpu='1'
        opts=['--cpus='+cpu,'--memory='+str(self.cost)+'m','--memory-swap='+str(self.cost)+'m',
              '--pids-limit=240','--security-opt=no-new-privileges','--cap-drop=ALL','--user=1000:1000',
              '--network='+('slirp4netns:allow_host_loopback=false' if net else 'none'),
              '--volume',self.name+':/tmp'+(':U' if net else ''),'--entrypoint=sh',
              '--timeout=3600','--pull=missing' if net else '--pull=never']
        env=['HOME=/tmp/runner','PATH=/tmp/tools/bin:/usr/local/bin:/usr/bin:/bin','CI=1','GOMAXPROCS=1',
             'VITEST_MAX_WORKERS=1','TURBO_CONCURRENCY=1','RAYON_NUM_THREADS=1','TURBO_TELEMETRY_DISABLED=1',
             'ASTRO_TELEMETRY_DISABLED=1','GIT_TERMINAL_PROMPT=0','npm_config_audit=false','npm_config_fund=false',
             'NODE_OPTIONS=--max-old-space-size='+str(self.cost*3//4)]
        runner.dc('run','-d','--init','--name',n,'--label',self.label,*opts,*[v for s in env for v in ('-e',s)],
                  'docker.io/library/node:24-bookworm','-ec','mkdir -p /tmp/runner /tmp/project; exec sleep 3600',timeout=240)
        return n

    def container(self,archive,php):
        if php:raise ValueError()
        self.stage='container'
        self.containers.append(self.name+'-js')
        runner.dc('volume','create',self.name)
        n=self.start(True)
        with archive.open('rb') as stream:
            runner.run(runner.docker+['exec','-i',n,'sh','-ec',
                'cd /tmp/project && tar --no-same-owner --no-same-permissions -xf - && test -f package.json'],
                stdin=stream,check=True,timeout=120)
        return n

    def offline(self,n):
        self.stage='container'
        runner.dc('rm','-f',n)
        self.start(False)
        runner.dc('exec',n,'sh','-ec','test "$(ls /sys/class/net)" = lo')

    def clean(self):
        super().clean()
        try:runner.dc('volume','rm',self.name)
        except Exception:pass

def execute(request):
    cost=scheduler.budget(request['project'],request['suite'])
    if scheduler.decide(cost,*scheduler.measure(),False)!='vps':return None
    root=pathlib.Path(request['folder']).resolve(strict=True)
    origin=runner.get(['/usr/bin/git','-C',str(root),'remote','get-url','origin']).removesuffix('.git')
    config=runner.projects[request['project']]
    if origin not in ('https://github.com/'+config['slug'],'git@github.com:'+config['slug']):return None
    config['path']=str(root)
    payload=dict(request,host='local')
    if not runner.valid(payload):return None
    job=LocalJob(payload)
    job.cost=cost
    return job.execute()

def main():
    identifier=sys.argv[1]
    if not re.fullmatch('[0-9a-f]{16}',identifier):return
    path=base/(identifier+'.json')
    j=json.loads(path.read_text())
    if j['id']!=identifier or j['status']!='running' or j['route']!='vps':return
    result=None
    try:
        with (base/'.vps-slot').open('a') as slot:
            fcntl.flock(slot,fcntl.LOCK_EX|fcntl.LOCK_NB)
            result=execute(j)
    except Exception:pass
    with (base/'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        current=json.loads(path.read_text())
        if current.get('lease')!=j['lease'] or current['status']!='running' or current.get('route')!='vps':return
        if not result or result['status']=='error':
            current.pop('alert',None)
            current.update(route='windows',status='queued',summary='VPS capacity or container unavailable')
        else:
            rows=result.pop('diagnostics',[])
            current.update(result,finished=int(time.time()))
            failure_report.store(base,current,rows)
            failure_report.prune(base)
        with tempfile.NamedTemporaryFile(dir=base,delete=False) as f:f.write(json.dumps(current).encode())
        os.replace(f.name,path)

if __name__=='__main__':main()
