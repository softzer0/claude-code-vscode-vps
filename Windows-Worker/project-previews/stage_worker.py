"""One startup lane, independent preview lifetimes and a catalog per authorized host."""
import concurrent.futures
import json
import os
import re
import threading
import time

from recipes import HOME, SHA, Problem, digest, live_config, load, r, registration
from stack import Stack

STATE = HOME/'status.json'
BUSY = {'building','starting','database','checking'}
READY = {'ready-preview','ready-live'}
FINISHED = READY | {'expired','stopped','error'}


def valid(q):
    return (type(q) is dict and set(q)=={'action','id','commit'}
            and q['action'] in ('start','stop')
            and isinstance(q['id'],str) and re.fullmatch(r'[a-f0-9]{16}',q['id'])
            and isinstance(q['commit'],str) and bool(re.fullmatch(SHA,q['commit'])))


def permitted(snapshot,cost,host,vm):
    jobs=snapshot.get('jobs',[])
    if len(snapshot['active'])>=snapshot['maxJobs'] or len(jobs)!=len(snapshot['active']):
        return False
    running=[(max(j['estimate'],j['peak']),j['used']) for j in jobs]
    return r.fit(host,vm,cost,running)[0]


def capacity(cost):
    snapshot=json.loads((r.state/'status.json').read_text())
    if not 0<=time.time()-snapshot['time']<=65 or r.mem()<cost+524:
        return False
    return permitted(snapshot,cost,r.mem(),r.dockmem())


def save(path,data):
    tmp=path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data))
    # Windows can deny a rename while a status reader still holds the old file.
    for attempt in range(6):
        try:
            os.replace(tmp,path)
            return
        except PermissionError:
            if attempt==5:
                raise
            time.sleep(.025*(2**attempt))


def publish(stages,starting=False):
    rows={name:dict(stage.data) for name,stage in stages.items()}
    phase=next((d['status'] for d in rows.values() if d['status'] in BUSY),'idle')
    try:
        save(STATE,dict(status='starting' if starting else phase,pid=os.getpid(),at=int(time.time()),profiles=rows))
        return True
    except PermissionError:
        r.log('preview status locked, deferring starts until the next update')
        return False


def exchange(host,stages):
    if host not in registration()[1]:
        raise Problem('unregistered-host')
    profiles, reports = {}, {}
    for name,stage in stages.items():
        if stage.cfg['host']!=host:
            continue
        profiles[name]=dict(slug=stage.slug,commit=stage.cfg['commit'],port=stage.cfg['port'])
        d=stage.data
        if d.get('id'):
            reports[name]={k:d[k] for k in ('id','status','detail','until') if k in d}
    raw=r.get(r.ssh(host)[:-1]+['~/.local/bin/local-stage','_exchange'],
              input=json.dumps(dict(profiles=profiles,reports=reports)).encode(),timeout=14)
    payload=json.loads(raw)
    if type(payload) is not dict:
        raise Problem('invalid-list')
    return {k:q for k,q in payload.items() if k in profiles and valid(q)}


class Stage:
    def __init__(self,name,cfg,projects):
        self.name,self.cfg,self.projects=name,cfg,projects
        self.slug=projects[cfg['project']]['slug']
        self.path=HOME/('profile-'+name)/'status.json'
        self.data=json.loads(self.path.read_text()) if self.path.is_file() else {}
        self.key=digest(name,cfg)
        if self.data.get('key')!=self.key:
            if self.data.get('until') or self.data.get('live') or self.data.get('status') in BUSY:
                raise Problem('stop-before-profile-change')
            self.data=dict(status='idle',key=self.key,detail='')
        if self.data.get('adopted') and not re.fullmatch('[a-f0-9]{20}',self.data['adopted']):
            raise Problem('invalid-adoption')
        self.stack=Stack(name,cfg,self.data.get('adopted'))
        self.cancel=threading.Event()
        self.checked=0
        if self.data['status'] in BUSY:
            self.stack.remove(builder=True)
            self.stack.stop(self.data.get('live',False))
            self.record('error','interrupted-retry-start',until=0)

    def record(self,status,detail='',**extra):
        self.data={**self.data,**extra,'status':status,'detail':detail}
        save(self.path,self.data)

    def stop(self,reason,**extra):
        self.stack.stop(self.data.get('live',False))
        if self.data.get('adopted'):
            self.stack=Stack(self.name,self.cfg)
            self.data.pop('adopted')
        self.record(reason,until=0,**extra)

    def maintain(self):
        if self.data.get('until') and time.time()>=self.data['until']:
            self.stop('expired')
        elif self.data['status'] in READY and time.time()-self.checked>35:
            self.checked=time.time()
            if not self.stack.health():
                self.record('error','health-check-failed')

    def update(self,q):
        if not valid(q):
            return
        if q['commit']!=self.cfg['commit']:
            if not self.data.get('until'):
                self.record('error','unapproved-commit',id=q['id'])
            return
        if q['id']==self.data.get('id') and self.data['status'] in FINISHED:
            return
        if q['action']=='stop':
            self.stop('stopped',id=q['id'])
            return
        if self.data.get('until'):
            self.record(self.data['status'],self.data['detail'],id=q['id'])
            return
        if r.dc('info','--format','{{.Name}}')!='docker-desktop':
            raise Problem('wrong-runtime')
        live=live_config(self.cfg,self.projects)
        if bool(live)!=self.data.get('live',False) and self.stack.owned():
            raise Problem('mode-change-needs-local-reset')
        if not self.stack.cached():
            if not capacity(self.cfg.get('buildMiB',1536)):
                self.record('waiting-memory','build',id=q['id'])
                return
            self.record('building',id=q['id'],live=bool(live))
            self.stack.build()
            # Re-poll after building. A newer stop must win.
            self.record('queued','built')
            return
        if self.cancel.is_set():
            return
        if not capacity(self.stack.runtime_cost):
            self.record('waiting-memory','runtime',id=q['id'])
            return
        self.record('starting',id=q['id'],live=bool(live))
        self.stack.start(self.record,live)
        if self.cancel.is_set():
            self.stop('stopped')
            return
        detail=','.join(m['project']+'='+m['commit'][:12] for m in self.cfg.get('modules',[]))[:160]
        self.record('ready-live' if live else 'ready-preview',detail,
                    until=int(time.time())+60*self.cfg.get('ttlMinutes',240))

    def run(self,q):
        try:
            self.update(q)
        except Exception as exc:
            self.record('error',str(exc) if isinstance(exc,Problem) else type(exc).__name__,id=q['id'])


def reload_profiles(stages):
    configs, projects = load()
    updated={}
    for name,stage in stages.items():
        if configs.get(name)!=stage.cfg and (stage.data.get('until') or stage.data.get('live')
                                           or stage.data['status'] in BUSY):
            raise Problem('stop-before-profile-change')
    r.projects.update(projects)
    for name,cfg in configs.items():
        if name in stages and cfg==stages[name].cfg:
            updated[name]=stages[name]
        else:
            updated[name]=Stage(name,cfg,projects)
    return updated


def stopping():
    return (r.state/r.STOP_MARKER).exists() or (HOME/'stop').exists()


def serve():
    import msvcrt
    HOME.mkdir(exist_ok=True)
    if HOME.resolve()!=HOME:
        raise Problem('unexpected-state-path')
    with (HOME/'controller.lock').open('a+b') as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:
            return
        stages={}
        busy=task=None
        cursor=0
        previous_hosts=set()
        last_error={}
        def log_issue(label,exc):
            reason=str(exc) if isinstance(exc,Problem) else type(exc).__name__
            if time.time()-last_error.get(label,0)>120:
                r.log('staging '+label+' '+reason)
                last_error[label]=time.time()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            while not stopping():
                if task and task.done():
                    if task.exception():
                        log_issue('task',task.exception())
                    task=busy=None
                if not busy:
                    try:
                        stages=reload_profiles(stages)
                    except Exception as exc:
                        log_issue('configuration',exc)
                for name,stage in stages.items():
                    if stage is not busy:
                        try:
                            stage.maintain()
                        except Exception as exc:
                            log_issue(name,exc)
                published=publish(stages)
                hosts={s.cfg['host'] for s in stages.values()}
                pending=[]
                for host in sorted(hosts|previous_hosts):
                    try:
                        for name,q in exchange(host,stages).items():
                            s=stages[name]
                            if s is busy:
                                if q['id']!=busy_id:
                                    busy.cancel.set()
                            elif q['id']!=s.data.get('id') or s.data['status'] not in FINISHED:
                                pending.append((s,q))
                    except Exception as exc:
                        log_issue(host,exc)
                previous_hosts=hosts
                if not busy and pending and published:
                    stops=[pair for pair in pending if pair[1]['action']=='stop']
                    busy,q=stops[0] if stops else pending[cursor%len(pending)]
                    cursor+=1
                    busy_id=q['id']
                    busy.cancel.clear()
                    if publish(stages,True):
                        task=pool.submit(busy.run,q)
                    else:
                        busy=None
                for _ in range(8):
                    if stopping():
                        break
                    time.sleep(1)
                    if task:
                        if task.done():
                            break
                        publish(stages)
            if busy:
                busy.cancel.set()
        for name,s in stages.items():
            if s.data.get('until'):
                try:
                    s.stop('stopped')
                except Exception as exc:
                    log_issue(name,exc)
        for host in previous_hosts:
            try:
                exchange(host,stages)
            except Exception as exc:
                log_issue(host,exc)
        publish(stages)


if __name__=='__main__':
    serve()
