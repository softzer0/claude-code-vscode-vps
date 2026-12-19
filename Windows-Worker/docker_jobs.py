"""Local Docker test profiles. No engine socket, Windows paths, or published ports in jobs."""
import base64
import json
import os
from pathlib import Path
import re
import shlex
import subprocess as sp
import threading

NAME = r'[a-z][a-z0-9_-]{0,30}'
IMAGE = r'[a-z0-9][a-z0-9._/-]{0,160}(?::[\w.-]{1,80})?@sha256:[a-f0-9]{64}'
TARGET = r'/(?:[A-Za-z0-9_][A-Za-z0-9._-]*/)*[A-Za-z0-9_][A-Za-z0-9._-]*'


class InvalidDockerProfile(ValueError):
    pass


class IncompleteDockerTests(RuntimeError):
    pass


def require(condition):
    if not condition:
        raise InvalidDockerProfile()


# Offline fixture defaults are fixed by the worker. Tags resolve to these exact digests.
# The archive can select an existing capability, never add one.
BASE_IMAGES={
    'node:24-bookworm@sha256:49f7adaf9f1574bc45c20ea317139b39a59d7e758d0e93745e112fd85cb42623':{},
    'node:24-alpine@sha256:a34ab6d7f6f4813f4d0c5469d74685604b962fbdbf5793a7bc7b4998ecb867c8':{},
    'alpine:3@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc':{},
    'debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e':{},
}


def is_auto(suite):
    return bool(re.fullmatch(r'docker-auto-[a-f0-9]{24}',suite))


def discover(job,projects,archive):
    import docker_scan
    j=job.j
    project=projects[j['project']]
    grant=project.get('dockerDiscovery',{}).get(j['host'])
    if type(grant)!=dict:
        raise docker_scan.DiscoveryError('This project and SSH host need Windows registration')
    path,folder,argv,gate,package=docker_scan.inspect_archive(archive,j['suite'][7:])
    # If an operator already registered this precise package and test, preserve
    # its full command, minimum test count and narrower image policy.
    for registered in project.get('dockerTests',{}).values():
        cmd=registered.get('argv',[])
        if (registered.get('host')==j['host'] and gate==registered.get('enable') and package
                and argv[0]=='vitest' and cmd[:6]==['pnpm','--filter',package,'exec','vitest','run']
                and len(cmd)>6 and argv[2].removeprefix('./')==cmd[6].removeprefix('./')):
            return validate(registered)
    images={**BASE_IMAGES,**grant}
    job.docker_dir=folder
    return validate(dict(argv=argv,enable=gate,images=images,minPassed=1,host=j['host']))


class CapabilityDenied(InvalidDockerProfile):
    pass


def image_ref(images,requested):
    if requested in images:return requested
    if '@' not in requested:
        hits=[ref for ref in images if ref.partition('@')[0]==requested]
        if len(hits)==1:return hits[0]
    label=requested if re.fullmatch(r'[A-Za-z0-9./_:-]{1,160}(?:@sha256:[a-f0-9]{64})?',requested) else 'unknown'
    # Preserve the image name when the log scrubber suppresses long tokens.
    if '@sha256:' in label:label=label.split('@')[0]+' (digest prefix '+label.split(':')[-1][:12]+')'
    raise CapabilityDenied('Image needs Windows approval or an exact pin: '+label)

def validate(cfg):
    require(type(cfg) is dict and set(cfg)=={'argv','enable','images','minPassed','host'})
    require(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,80}',cfg['host']))
    require(type(cfg['argv']) is list and 1<=len(cfg['argv'])<=32)
    require(cfg['argv'][0] in ('pnpm','npm','node','vitest','mocha','jest','python3'))
    require(all(re.fullmatch(r'[a-zA-Z0-9@_/.+:=-]{1,224}',s) for s in cfg['argv']))
    require(cfg['enable'] is None or re.fullmatch(r'(?:[A-Z][A-Z0-9_]{0,60}_)?DOCKER_TESTS',cfg['enable']))
    require(type(cfg['minPassed']) is int and 1<=cfg['minPassed']<=100000)
    validate_images(cfg)
    return cfg


def validate_images(cfg):
    require(type(cfg['images']) is dict and 1<=len(cfg['images'])<=32)
    for ref,options in cfg['images'].items():
        require(re.fullmatch(IMAGE,ref) and type(options) is dict)
        require(set(options)<= {'network','sudo'} and all(type(v) is bool for v in options.values()))
    return cfg


def extra_count(text,tool):
    text=re.sub(r'\x1b\[[0-9;]*m','',text)
    if tool=='python3':
        hit=re.search(r'(?m)^Ran (\d+) tests? in [\d.]+s\s+OK\s*\Z',text)
    elif tool=='jest':
        hit=re.search(r'(?m)^Tests:\s+(\d+) passed, \1 total\s*$',text)
        if re.search(r'(?m)^Test Suites:.*(?:skipped|failed|todo)',text):return 0
    elif tool=='mocha':
        if re.search(r'(?m)^\s*\d+ (?:pending|failing)',text):return 0
        hit=re.search(r'(?m)^\s*(\d+) passing\b',text)
    else:return None
    return int(hit[1]) if hit else 0


def passed(text,minimum):
    # Accept a complete green Vitest or node:test run only. No empty or partial suites.
    text=re.sub(r'\x1b\[[0-9;]*m','',text)
    counts=re.findall(r'(?m)^\s*Tests\s+(\d+) passed \((\d+)\)\s*$',text)
    if counts:
        return len(counts)==1 and counts[0][0]==counts[0][1] and int(counts[0][0])>=minimum
    totals=dict(re.findall(r'(?m)^(?:#|ℹ) (tests|pass|fail|skipped|cancelled|todo) (\d+)\s*$',text))
    return (int(totals.get('pass',0))>=minimum and totals.get('tests')==totals.get('pass')
            and all(totals.get(k)=='0' for k in ['fail','skipped','cancelled','todo']))


class Fixtures:
    def __init__(self,name,label,cfg,runtime=False):
        self.name=name
        self.label=label
        self.images=(validate_images(cfg) if runtime else validate(cfg))['images']
        self.aliases={}
        self.used=set()
        self.launched={}
        self.serial=0

    def mount(self,s):
        parts=s.split(':')
        require(len(parts)==2 or len(parts)==3 and parts[2]=='ro')
        source,dest=parts[:2]
        require(source.startswith('/fixtures/') and re.fullmatch(TARGET,source))
        require(re.fullmatch(TARGET,dest) and dest.split('/')[1] not in ('proc','sys','dev','run'))
        return ('type=volume,src='+self.name+'-data,volume-subpath='+source[len('/fixtures/'):]
                +',dst='+dest+',volume-nocopy'+(',readonly' if len(parts)==3 else ''))

    def command(self,args):
        require(type(args) is list and 1<=len(args)<=100 and
                all(type(t) is str and '\0' not in t for t in args) and sum(map(len,args))<=22000)
        if args==['info','--format','{{.OSType}}']:
            return args
        if args in (['--version'],['version','--format','{{.Server.Version}}']):return args
        if len(args)==3 and args[:2]==['image','inspect']:
            return ['image','inspect','--format','{{.Id}}',image_ref(self.images,args[2])]
        if args[:1]==['pull'] and (len(args)==2 or len(args)==3 and args[1]=='-q'):
            return ['pull','-q',image_ref(self.images,args[-1])]
        if len(args)==3 and args[:2]==['rm','-f'] and args[2] in self.aliases:
            return ['rm','-f','-v',self.aliases.pop(args[2])]
        if args[0]=='exec':
            rest=list(args[1:])
            result=['exec']
            if rest[:1]==['-i']:
                result.append(rest.pop(0))
            while len(rest)>=2 and rest[0] in ('-e','-u','--user'):
                k,v=rest[:2]
                require(re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*=.*' if k=='-e' else r'[\w][\w:.-]{0,63}',v))
                result.extend([k,v])
                del rest[:2]
            require(len(rest)>=2 and rest[0] in self.aliases and not rest[1].startswith('-'))
            return [*result,self.aliases[rest[0]],*rest[1:]]
        if args[0]!='run':
            raise CapabilityDenied('Unsupported Docker operation. No host engine access is available.')
        require(len(self.aliases)<2 and self.serial<12)
        rest=list(args[1:])
        opts=[]
        alias=None
        detached=remove=offline=False
        pull='missing'
        while rest and rest[0].startswith('-'):
            k=rest.pop(0)
            if k=='--network=none':
                offline=True
                continue
            if k in ('--pull=never','--pull=missing'):
                pull=k.split('=')[1]
                continue
            k={'--env':'-e','--volume':'-v','-u':'--user','--interactive':'-i'}.get(k,k)
            if k in ('-d','--detach'):
                detached=True
                continue
            if k=='--rm':
                remove=True
                continue
            if k in ('--read-only','--init','-i'):
                opts.append(k)
                continue
            if k not in ('--name','-v','--cpus','--memory','-e','--user','--network','--cap-drop','--entrypoint'):
                raise CapabilityDenied('Unsupported Docker run option '+(k if re.fullmatch(r'--?[a-z-]+',k) else 'unknown'))
            require(rest)
            v=rest.pop(0)
            if k=='--name':
                require(alias is None and re.fullmatch(r'[\w][\w.-]{0,90}',v) and v not in self.aliases)
                alias=v
            elif k=='-v':
                opts.extend(['--mount',self.mount(v)])
            elif k in ('--cpus','--memory'):
                require(re.fullmatch(r'[0-9.]+[gmk]?',v))
            elif k=='--network':
                if v!='none':raise CapabilityDenied('Explicit Docker networking requires a reviewed profile')
                offline=True
            elif k=='--cap-drop':
                require(v.upper()=='ALL')
                opts.append('--cap-drop=ALL')
            elif k=='--entrypoint':
                require(re.fullmatch(r'[A-Za-z0-9_./-]{1,130}',v))
                opts.append('--entrypoint='+v)
            elif k in ('-e','--user'):
                require(re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*=.*' if k=='-e' else r'[\w][\w:.-]{0,63}',v))
                opts.extend([k,v])
            else:
                raise InvalidDockerProfile()
        require(rest and (alias or not detached))
        rest[0]=image_ref(self.images,rest[0])
        policy=self.images[rest[0]]
        self.serial+=1
        name=self.name+'-fixture'+str(self.serial)
        self.aliases[alias or name]=name
        self.launched[name]=(rest[0],detached)
        if detached:opts.append('-d')
        if remove:opts.append('--rm')
        if not policy.get('sudo'):
            opts.append('--security-opt=no-new-privileges')
        return ['run','--name',name,'--label',self.label,'--pull='+pull,'--cpus=1',
                '--memory=1g','--memory-swap=1g','--pids-limit=128',
                '--network='+('bridge' if policy.get('network') and not offline else 'none'),
                *opts,*rest]

    def finished(self,cmd,code):
        if cmd[:2]!=['run','--name']:return
        name=cmd[2]
        image,detached=self.launched.pop(name)
        if code==0:self.used.add(image)
        if not detached or code:
            for key in list(self.aliases):
                if self.aliases[key]==name:self.aliases.pop(key)


class Bridge:
    """One stdin/stdout link to the test container, with a bounded set of child clients."""
    def __init__(self,job,container,engine,cfg,runtime=False):
        self.job=job
        self.container=container
        self.engine=engine
        self.policy=Fixtures(job.name,job.label,cfg,runtime)
        self.lock=threading.Lock()
        self.send_lock=threading.Lock()
        self.processes={}
        self.ready=threading.Event()
        self.failed=False
        self.denial=None
        self.closed=False
        self.seen=set()

    def send(self,packet):
        with self.send_lock:
            if self.closed:return
            try:
                self.link.stdin.write(json.dumps(packet).encode()+b'\n')
                self.link.stdin.flush()
            except (BrokenPipeError,OSError,ValueError):
                self.failed=True

    def pump(self,key,proc,channel):
        stream=getattr(proc,channel)
        try:
            while data:=os.read(stream.fileno(),16384):
                self.send([key,channel,base64.b64encode(data).decode()])
        finally:
            stream.close()

    def forward(self,key,proc,cmd):
        err=threading.Thread(target=self.pump,args=(key,proc,'stderr'),daemon=True)
        err.start()
        self.pump(key,proc,'stdout')
        err.join()
        code=proc.wait()
        with self.lock:
            self.processes.pop(key,None)
            self.policy.finished(cmd,code)
        self.send([key,'exit',code if 0<=code<=255 else 125])

    def dispatch(self,packet):
        key,op,*more=packet
        require(type(key) is int and 0<key<=512)
        with self.lock:
            if self.closed:return
            if op=='open':
                require(key not in self.seen and len(self.processes)<12)
                self.seen.add(key)
                cmd=self.policy.command(more[0])
                interactive=cmd[:2]==['exec','-i'] or cmd[0]=='run' and '-i' in cmd
                proc=sp.Popen([*self.engine,*cmd],stdin=sp.PIPE if interactive else sp.DEVNULL,
                    stdout=sp.PIPE,stderr=sp.PIPE,creationflags=getattr(sp,'CREATE_NO_WINDOW',0))
                self.processes[key]=proc
                threading.Thread(target=self.forward,args=(key,proc,cmd),daemon=True).start()
                return
            proc=self.processes.get(key)
        if proc is None or proc.stdin is None:return
        try:
            if op=='end':
                proc.stdin.close()
            elif op=='data':
                proc.stdin.write(base64.b64decode(more[0],validate=True))
                proc.stdin.flush()
        except BrokenPipeError:
            pass

    def listen(self):
        try:
            while line:=self.link.stdout.readline(160000):
                require(line.endswith(b'\n'))
                packet=json.loads(line)
                if packet==[0,'ready']:
                    self.ready.set()
                    continue
                self.dispatch(packet)
        except Exception as ex:
            if not self.closed:
                self.failed=True
                self.denial=str(ex) if isinstance(ex,CapabilityDenied) else 'Unsupported fixture operation '+type(ex).__name__
        finally:
            if not self.closed:
                self.failed=True
                self.link.kill()
            self.ready.set()

    def __enter__(self):
        self.link=sp.Popen([*self.engine,'exec','-i',self.container,'node','/tmp/worker-bridge.cjs','--serve-worker'],
                stdin=sp.PIPE,stdout=sp.PIPE,stderr=sp.DEVNULL,creationflags=getattr(sp,'CREATE_NO_WINDOW',0))
        self.thread=threading.Thread(target=self.listen,daemon=True)
        self.thread.start()
        if not self.ready.wait(15) or self.failed:
            self.close()
            raise InvalidDockerProfile()
        return self

    def close(self):
        with self.lock:
            self.closed=True
            procs=[self.link,*self.processes.values()]
        for proc in procs:
            if proc.poll() is None:proc.kill()
        for proc in procs:
            proc.wait(timeout=8)
        self.thread.join(timeout=3)

    def __exit__(self,*_):
        self.close()
        # On Windows the child still writing stdout can overwrite messages
        # appended by another handle. Report policy errors after it exits.
        if self.denial:
            self.job.stage='docker-policy'
            with self.job.out.open('ab') as f:
                f.write(('\n--- docker-policy ---\nError: '+self.denial+'\n').encode())
            raise CapabilityDenied(self.denial)


def profile(job,projects):
    try:
        cfg=validate(projects[job['project']]['dockerTests'][job['suite'][7:]])
        require(cfg['host']==job['host'])
        return cfg
    except (ValueError,KeyError,TypeError):
        raise InvalidDockerProfile() from None


def install_bridge(job,n,dc):
    dc('cp',str(Path(__file__).with_name('worker-bridge.cjs')),n+':/tmp/worker-bridge.cjs')
    job.cmd(n,'fixture-client',"""mkdir /tmp/worker-bin && printf '%s\\n' '#!/bin/sh' 'exec node /tmp/worker-bridge.cjs "$@"' > /tmp/worker-bin/docker && chmod 700 /tmp/worker-bin/docker""")


def execute(job,n,engine,dc):
    cfg=job.docker_profile
    job.stage='fixture-images'
    automatic=hasattr(job,'docker_dir')
    for ref in ([] if automatic else cfg['images']):
        try:dc('image','inspect',ref,'--format','{{.Id}}')
        except sp.CalledProcessError:dc('pull','-q',ref,timeout=300)
    install_bridge(job,n,dc)
    cwd='cd '+shlex.quote(job.docker_dir)+' && ' if automatic else ''
    flag=(cfg['enable']+'=1 ') if cfg['enable'] else ''
    command=cwd+'PATH=/tmp/worker-bin:./node_modules/.bin:/tmp/project/node_modules/.bin:$PATH TMPDIR=/fixtures '+flag+shlex.join(cfg['argv'])
    with Bridge(job,n,engine,cfg) as bridge:
        job.cmd(n,'docker-test',command,timeout=1800)
        with job.out.open('rb') as f:
            f.seek(max(0,job.out.stat().st_size-65536))
            text=f.read().decode('utf8','replace').rsplit('--- docker-test ---',1)[-1]
        complete=bool(bridge.policy.used) if automatic else bridge.policy.used==set(cfg['images'])
        count=extra_count(text,cfg['argv'][0])
        if count is not None and count>=cfg['minPassed']:
            with job.out.open('ab') as f:f.write(('\nTests '+str(count)+' passed ('+str(count)+')\n').encode())
        green=passed(text,cfg['minPassed']) if count is None else count>=cfg['minPassed']
        if bridge.failed or not complete or not green:
            with job.out.open('ab') as f:
                f.write(b'\nError: missing Docker fixture or incomplete test count. Check for skipped tests.\n')
            raise IncompleteDockerTests()
