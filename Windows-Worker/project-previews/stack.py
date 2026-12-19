"""Run a Windows-approved profile with isolated storage, network and limits."""
import base64
import hashlib
import http.client
import json
import os
import secrets
import shlex
import subprocess as sp
import tempfile
import time
from pathlib import Path

from recipes import HERE, HOME, Problem, digest, r

NODE = 'node:24-bookworm'
JS = (HERE/'services.js').read_text(encoding='utf8')
LIMITS = ['--user','1000:1000','--cap-drop=ALL','--security-opt=no-new-privileges','--init']
LOG = ['--log-opt','max-size=4m','--log-opt','max-file=2']


def stream(args, source=None, dest=None, limit=120):
    with (dest.open('wb') if dest else open(os.devnull,'wb')) as out:
        with (source.open('rb') if source else open(os.devnull,'rb')) as inp:
            r.run(r.docker+args, stdin=inp, stdout=out, check=True, timeout=limit)


class Stack:
    def __init__(self, name, cfg, adopted=None):
        self.name, self.cfg = name, cfg
        self.key = digest(name,cfg)
        self.home = HOME / ('profile-'+name)
        if self.home.resolve()!=self.home:
            raise Problem('unexpected-state-path')
        self.home.mkdir(parents=True,exist_ok=True)
        self.cache = self.home/(self.key+'.tar.gz')
        suffix = adopted or self.key
        self.label = 'dev.claude.preview='+suffix
        self.prefix = 'devstage-'+suffix+'-'
        self.net = self.prefix+'net'
        self.node = cfg.get('image',NODE)
        self.port = cfg.get('internalPort',8080)
        self.url = 'http://127.0.0.1:'+str(cfg['port'])
        self.services = []
        if cfg.get('postgres'):
            self.services.append('db')
        if cfg.get('redis'):
            self.services.append('redis')
        if cfg.get('mocks'):
            self.services.append('fixtures')
        self.services.extend(['web','gate'])
        self.runtime_cost = (cfg.get('appMiB',512) + 64 + 448*bool(cfg.get('postgres'))
                             + 160*bool(cfg.get('redis')) + 96*bool(cfg.get('mocks')))

    def owned(self, network=False):
        args = ['network','ls'] if network else ['ps','-a']
        fmt = '{{.Name}}' if network else '{{.Names}}'
        return set(r.dc(*args,'--filter','label='+self.label,'--format',fmt).splitlines())

    def remove(self, builder=False):
        names = [self.prefix+s for s in (['build'] if builder else reversed(self.services))]
        owned = self.owned()
        for name in names:
            if name in owned:
                r.dc('rm','-f','-v',name,timeout=35)
        if not builder and self.net in self.owned(True):
            r.dc('network','rm',self.net)
        if self.owned().intersection(names) or (not builder and self.net in self.owned(True)):
            raise Problem('cleanup-pending')

    def stop(self, live):
        if not live:
            self.remove()
            return
        names = self.owned()
        for service in reversed(self.services):
            name = self.prefix+service
            if name in names:
                r.dc('stop','--time','15',name,timeout=30)

    def cached(self):
        checksum = self.cache.with_suffix('.sha256')
        if not all(f.is_file() and not f.is_symlink() for f in (self.cache,checksum)):
            return False
        with self.cache.open('rb') as f:
            return hashlib.file_digest(f,'sha256').hexdigest()==checksum.read_text()

    def launch(self, service, image, memory, cpus, args, env=None, extra=(), database=False):
        # Pass only explicitly chosen variables to the container, never the host environment.
        env = env or {}
        network = 'bridge' if service in ('build','gate') else self.net
        r.dc('run','-d','--name',self.prefix+service,'--label',self.label,
             '--network',network,'--cpus='+str(cpus),f'--memory={memory}m',f'--memory-swap={memory}m',
             '--pids-limit=160',*LOG,*([] if database else LIMITS),*extra,
             *[arg for key in env for arg in ('-e',key)],image,*args,
             env=dict(os.environ,**env),timeout=160)

    def build(self):
        cfg = self.cfg
        memory = cfg.get('buildMiB',1536)
        builder = self.prefix+'build'
        self.remove(builder=True)
        with tempfile.TemporaryDirectory(dir=self.home) as tmp:
            archives = []
            for src in [cfg,*cfg.get('modules',[])]:
                path = Path(tmp)/(src['project']+'.tar')
                r.grab(dict(project=src['project'],host='local',commit=src['commit']),path)
                archives.append((path,src.get('path','.')))
            log = self.home/'build.log'
            log.write_text('')
            def step(label, command, timeout):
                with log.open('ab') as out:
                    out.write(('--- '+label+' ---\n').encode())
                    out.flush()
                    try:
                        sp.run(r.docker+['exec','-w','/tmp/app',builder,'sh','-ec',command],
                               stdout=out,stderr=sp.STDOUT,check=True,timeout=timeout,
                               creationflags=getattr(sp,'CREATE_NO_WINDOW',0))
                    except sp.SubprocessError:
                        raise Problem(label+'-failed') from None
            try:
                self.launch('build',self.node,memory,1,['sh','-ec',
                      'mkdir -p /tmp/home /tmp/app; exec sleep 3000'],
                      dict(CI='1',HOME='/tmp/home',NODE_OPTIONS='--max-old-space-size='+str(max(96,memory*72//100)),
                           RAYON_NUM_THREADS='1',GOMAXPROCS='1',
                           PATH='/tmp/tools/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin'))
                if not cfg.get('install'):
                    r.dc('network','disconnect','bridge',builder)
                for archive,folder in archives:
                    if folder!='.':
                        r.dc('exec',builder,'mkdir','-p','/tmp/app/'+folder)
                    stream(['exec','-i','-w','/tmp/app/'+folder,builder,'tar','--no-same-owner',
                            '--no-same-permissions','-xf','-'],source=archive)
                if cfg.get('install'):
                    step('dependencies',cfg['install'],750)
                    r.dc('network','disconnect','bridge',builder)
                for i,command in enumerate(cfg.get('build',[])):
                    step('build-'+str(i+1),command,600)
                artifact = Path(tmp)/'bundle.tar.gz'
                stream(['exec','-w','/tmp/app',builder,'tar','czf','-','--',*(cfg.get('artifacts') or ['.'])],
                       dest=artifact,limit=240)
                os.replace(artifact,self.cache)
                with self.cache.open('rb') as f:
                    self.cache.with_suffix('.sha256').write_text(hashlib.file_digest(f,'sha256').hexdigest())
            finally:
                self.remove(builder=True)

    def health(self):
        try:
            names = self.owned()
            if not all(self.prefix+k in names for k in self.services):
                return False
            for path in self.cfg.get('health',['/']):
                conn = http.client.HTTPConnection('127.0.0.1',self.cfg['port'],timeout=3)
                try:
                    conn.request('GET',path)
                    res = conn.getresponse()
                    if res.status!=200 or (path=='/' and self.cfg.get('html') and b'<html' not in res.read(5000).lower()):
                        return False
                finally:
                    conn.close()
            return True
        except (OSError,sp.SubprocessError,http.client.HTTPException):
            return False

    def ready(self):
        needle = self.cfg.get('readyLog')
        for _ in range(55):
            if self.health() and (not needle or needle in r.dc('logs','--tail','150',self.prefix+'web',timeout=6)):
                return
            if r.dc('inspect','--format','{{.State.Running}}',self.prefix+'web')!='true':
                break
            time.sleep(1)
        raise Problem('app-not-ready')

    def wait_db(self):
        for _ in range(45):
            if r.run(r.docker+['exec',self.prefix+'db','pg_isready','-h','127.0.0.1','-U','postgres'],
                     stdout=sp.DEVNULL,timeout=5).returncode==0:
                return
            time.sleep(1)
        raise Problem('db-not-ready')

    def start(self, report, live):
        owned = self.owned()
        if live and self.prefix+'web' in owned:
            if any(self.prefix+s not in owned for s in self.services):
                raise Problem('incomplete-live-stack')
            for s in self.services:
                r.dc('start',self.prefix+s)
                if s=='db':
                    self.wait_db()
            self.ready()
            return
        if owned or self.net in self.owned(True):
            raise Problem('stop-old-preview-first')
        if not self.cached():
            raise Problem('missing-bundle')
        cfg = self.cfg
        env = {'PORT':str(self.port),'HOST':'0.0.0.0','HOME':'/tmp/home'}
        for k,v in cfg.get('env',{}).items():
            env[k] = base64.b64encode(secrets.token_bytes(32)).decode() if v=='{random}' else v.replace('{origin}',self.url)
        try:
            r.dc('network','create','--internal','--label',self.label,self.net)
            if cfg.get('postgres'):
                report('database')
                password = secrets.token_hex(24)
                self.launch('db','postgres:17-alpine',448,.4,['postgres','-c','shared_buffers=48MB'],
                            {'POSTGRES_PASSWORD':password},['--network-alias','db'],database=True)
                self.wait_db()
                env['DATABASE_URL']='postgres://postgres:'+password+'@db:5432/postgres'
            if cfg.get('redis'):
                self.launch('redis','redis:7-alpine',160,.25,
                            ['redis-server','--save','','--appendonly','no','--maxmemory','96mb'],
                            extra=['--network-alias','redis'])
                env['REDIS_URL']='redis://redis:6379'
            if cfg.get('mocks'):
                self.launch('fixtures',NODE,96,.2,['node','-e',JS,'--','service','fixtures'],
                            dict(PORT='9090',FIXTURES=json.dumps(cfg['mocks'])),['--network-alias','fixtures'])
                env['MOCK_BASE_URL']='http://fixtures:9090'
            env.update(live)
            command = cfg.get('start')
            if 'static' in cfg:
                command = 'exec '+shlex.join(['node','-e',JS,'--','service','static',cfg['static']])
            startup = ('mkdir -p /tmp/home /tmp/app; cd /tmp/app; '
                       'while [ ! -f /tmp/start ]; do sleep 1; done; '+command)
            self.launch('web',NODE if 'static' in cfg else self.node,cfg.get('appMiB',512),.8,
                        ['sh','-ec',startup],env,['--network-alias','app'])
            if live:
                r.dc('network','connect','bridge',self.prefix+'web')
            self.launch('gate',NODE,64,.2,['node','-e',JS,'--','service','gate'],
                        dict(PORT=str(self.port)),['--publish',f"127.0.0.1:{cfg['port']}:{self.port}"])
            r.dc('network','connect',self.net,self.prefix+'gate')
            stream(['exec','-i',self.prefix+'web','tar','--no-same-owner','--no-same-permissions',
                    '-xzf','-','-C','/tmp/app'],source=self.cache,limit=240)
            r.dc('exec',self.prefix+'web','touch','/tmp/start')
            report('checking')
            self.ready()
        except Exception:
            try:
                if self.prefix+'web' in self.owned():
                    with (self.home/'preview.log').open('wb') as out:
                        r.run(r.docker+['logs','--tail','60',self.prefix+'web'],stdout=out,timeout=10)
            finally:
                self.stop(bool(live))
            raise
