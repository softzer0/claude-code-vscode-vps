"""Linux integration test for a real Git checkout and two subprocess clients. No SSH or model."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE=Path(__file__).resolve().parent
# Discovery can prepend other worker directories ahead of this one. Exclude
# the relay's queue.py just while the executor imports the standard library.
with patch.object(sys, "path", [p for p in sys.path if Path(p).resolve() != HERE]):
    from concurrent.futures import ThreadPoolExecutor


@unittest.skipUnless(sys.platform=='linux' and shutil.which('git'),'Linux and git required')
class QueueTest(unittest.TestCase):
    def test_linux_scheduler_memory_and_slots(self):
        # Exercise the actual installed files with simulated Podman and SSH.
        import runpy
        src=HERE.parent
        install=runpy.run_path(str(src/'Linux-Worker/install.py'))['install']
        with tempfile.TemporaryDirectory() as tmp:
            dest=Path(tmp)/'worker'
            install(src,dest,'example','sample','example/demo','npm',4096)
            program="""
import sys
from unittest.mock import patch
sys.path.insert(0,sys.argv[1])
import worker as w
r=w.r
assert r.queue_hosts()==['example']
with patch.object(r,'get',return_value='{"version":1,"running":[],"waiting":[],"workers":[]}') as call:
    r.manage_queue('queue',[])
    assert call.call_args.args[0][-4:]==['example','~/.local/bin/local-check','queue','json']
assert 'local_slots' not in sys.modules
activity=r.MemoryPlan()
active_job={'id':'f'*16,'host':'second','suite':'test','project':'sample','priority':72}
activity.active_report=[activity.start(active_job,'container')]
activity.queue_details={'second':(r.time.time(),[['view-'+'b'*16,'sample','lint',5,22,512]])}
activity.queue_hold='sustained CPU load'
with patch.object(r,'get',return_value='{"ticket":null,"offers":[]}') as send:
    w.peer.poll(r,'example','linux','busy',1,1,0,{},plan=activity)
    observed=r.json.loads(send.call_args.kwargs['input'])['activity']
    assert [row[1] for row in observed]==['running','waiting']
    assert observed[0][4]==72 and observed[1][-1]=='sustained CPU load'
    assert active_job['id'] not in str(observed)
plan=r.MemoryPlan()
assert w.slots() is None
settings=w.ROOT/'hosts.json'
settings.write_text('{"maxJobs":2}')
assert w.slots()==2
settings.write_text('{"maxJobs":"auto"}')
assert w.slots() is None
with patch.object(w.os,'sched_getaffinity',return_value=set(range(16))),patch.object(w.os,'cpu_count',return_value=16),patch.object(w.Path,'is_file',return_value=True),patch.object(w.Path,'read_text',side_effect=['0::/a/b','max 100000','400000 100000','1200000 100000']):
    assert w.cpu_capacity()==(4,None)
with patch.object(w.os,'sched_getaffinity',return_value=set(range(12))),patch.object(w.os,'cpu_count',return_value=12),patch.object(w.Path,'is_file',return_value=True),patch.object(w.Path,'read_text',side_effect=['0::/a','200000 100000','usage_usec 100','max 100000','0::/a','200000 100000','usage_usec 1960100','max 100000']),patch.object(w.time,'monotonic',side_effect=[20,21]):
    readings={}
    assert w.cpu_capacity(readings)==(2,None)
    assert w.cpu_capacity(readings)==(2,.98)
job=dict(project='sample',suite='test',id='a'*16)
row=plan.start(job,'opscheck-'+'a'*14)
assert row['estimate']==4096
from types import SimpleNamespace
managed=SimpleNamespace(j=job,cost=4096)
for waiting,expected in [(0,2),(8,1)]:
    width,_=r.parallelism(8,.2,5000,1,waiting,3,plan.policy)
    r.tune_jobs([managed],{row['id']:row},width)
    assert managed.parallelism==row['parallelism']==expected
with patch.object(r,'dc',return_value=row['name']+'-js 1.0GiB / 4GiB'):
    plan.refresh([row],force=True)
    plan.refresh([row],force=True)
with patch.object(w,'capacity',return_value=('ready',5000)):
    assert w.available(plan,[row])==('ready',1928)
assert row['used']==row['peak']==1024
for i in range(2):
    row['id']=str(i)*16
    folder=r.state/row['id']
    folder.mkdir()
    (folder/'result.json').write_text('{"status":"passed"}')
    plan.record(row)
    if i==0:assert plan.predict(job)==3072
new=r.MemoryPlan()
assert new.predict(job)==2048
assert w.peer.projects_for(r,'example','linux',new)['sample']['suites']['test']==2048
assert w.host_available()>=0
typed=dict(job,suite='typecheck')
new.history(typed).write_text('[[1934,true],[1002,false]]')
assert w.peer.projects_for(r,'example','linux',new)['sample']['suites']['typecheck']==3072
turn=r.MemoryPlan()
turn.offers={'example':(5000,[[80,4608,3000],[99,768,20]])}
choice=turn.choose([],[],1,3000,5000,['example'])
assert choice==turn.reserved and turn.poll_floor('example',choice,3000)==101
assert turn.poll_floor('example',choice,5000)==80
assert new.predict(dict(job,sizeHint='small'))==2048
assert new.predict(dict(job,sizeHint='large'))==2048
assert r.scheduling()==r.FAST
for policy in r.MODES.values():
    r.set_mode([policy.name])
    assert r.scheduling()==policy
    with patch.object(w,'capacity',return_value=('ready',5000)) as cap:
        w.available(r.MemoryPlan(policy),[])
        cap.assert_called_once_with(policy)
r.set_mode(['throughput'])
bounded=dict(row,estimate=5120)
with patch.object(r,'dc',return_value=row['name']+'-js 1GiB / 2GiB'):
    new.refresh([bounded],force=True)
with patch.object(w,'capacity',return_value=('ready',5000)):
    assert w.available(new,[bounded])==('ready',3976)
# A third lightweight check can reuse an open slot while the two
# long-running jobs still hold the same identities.
active=[dict(row,id=str(i)*16) for i in range(2)]
new.offers={'example':(10,[[70,4096,750],[50,1536,20]])}
gate=r.Admission()
gate.budget(8,.3,2,3,3000)
for now in (10,15):
    with patch.object(w,'capacity',return_value=('ready',9144)):
        status,free=w.available(new,active)
    assert status=='ready' and free==3000
    budget=gate.budget(now,.25,len(active),3,free)
    assert new.choose([],[],len(active),budget,now,['example'])[3]==1536
    assert new.backfill
    new.admitted()
    gate.started(now)
assert gate.budget(16,.1,3,3,5000)==0
assert new.choose([],[],2,5000,20,['example'])[3]==4096
gate=r.Admission()
new.offers={'example':(10,[[50,1536,25],[50,1536,10]])}
gate.budget(8,.2,3,w.slots(),4000,12)
budget=gate.budget(11,.2,3,w.slots(),4000,12)
choice=new.choose([],[],3,budget,11,['example'])
assert gate.target(3,budget,new,choice)==5
budget=gate.budget(14,.2,7,w.slots(),4000,4)
choice=new.choose([],[],7,budget,14,['example'])
assert gate.target(7,budget,new,choice)==9
assert gate.budget(16,.98,7,w.slots(),4000,4)==0
# Podman readings can release a short-lived startup peak on the same job.
with patch.object(r.time,'monotonic') as clock,patch.object(w,'capacity',return_value=('ready',5000)):
    for t in range(0,37,6):
        clock.return_value=t
        mib=2800 if t==18 else 512
        with patch.object(r,'dc',return_value=row['name']+'-js '+str(mib)+'MiB / 4GiB'):
            new.refresh([row],force=True)
        status,available=w.available(new,[row])
        if t==30:assert available<2500
    assert available>3500 and row['peak']==2800
    for t in range(42,85,6):
        clock.return_value=t
        with patch.object(r,'dc',return_value=row['name']+'-js 512MiB / 4GiB'):
            new.refresh([row],force=True)
    assert row['projected']==1024 and w.available(new,[row])==('ready',4488)
    for t in range(90,121,6):
        clock.return_value=t
        with patch.object(r,'dc',return_value=row['name']+'-js 512MiB / 4GiB'):
            new.refresh([row],force=True)
    assert row['projected']==768
    # Verify both the first Linux offer and the post-claim capacity check.
    gate=r.Admission()
    gate.budget(117,.2,1,None,2688)
    gate.budget(120,.2,1,None,2688)
    new.room=[(117,3456)]
    stable=dict(row,projected=1280)
    with patch.object(w,'capacity',return_value=('ready',3456)):
        _,free=w.available(new,[stable])
    assert free==2688 and new.flexible(free,gate)==3072
    with patch.object(w,'capacity',return_value=('ready',3400)):
        _,free=w.available(new,[stable])
    assert new.flexible(free,gate)<3072
    # Check a 4 GiB request that needs another 575 MiB, then shrink
    # the cgroup budget before dispatch. Retain the job's real estimate.
    larger=dict(row,projected=1853)
    new.room=[(117,4862)]
    with patch.object(w,'capacity',return_value=('ready',4862)):
        _,free=w.available(new,[larger])
    assert free==3521 and new.lendable==1085
    assert new.flexible(free,gate,.8)>=4096
    with patch.object(w,'capacity',return_value=('ready',4400)):
        _,free=w.available(new,[larger])
    assert new.flexible(free,gate,.8)<4096
    stale=dict(stable,observedAt=1)
    new.room=[(117,3456+4096)]
    with patch.object(w,'capacity',return_value=('ready',3456+4096)):
        _,free=w.available(new,[stale,stable])
    assert free==2688 and new.flexible(free,gate)==3072
    with patch.object(w,'capacity',return_value=('ready',2688+4096)):
        _,free=w.available(new,[stale])
    assert free==2688 and new.flexible(free,gate)==2688
    # Adding a runtime must preserve the two recorded base suite peaks.
    assert new.predict(job)==2048
    w.r.projects['sample']['runtimes']={'py':{'argv':['pytest','{file}']}}
    first=dict(job,suite='run-py_'+'b'*24)
    second=dict(job,suite='run-py_'+'c'*24)
    assert new.predict(job)==2048 and new.predict(first)==4096
    new.history(first).write_text('[[550,true]]')
    assert new.predict(second)==3072 and new.predict(job)==2048
    assert w.peer.projects_for(r,'example','linux',new)['sample']['suites']['run-py_file']==3072
    w.r.projects['sample']['runtimes']['py']['argv']=['python','-m','pytest','{file}']
    assert new.predict(second)==4096 and new.predict(job)==2048
    with patch.object(r,'dc',side_effect=OSError):
        new.refresh([row],force=True)
    assert row['missed'] and row['projected']==row['estimate']==4096
"""
            subprocess.run([sys.executable,'-I','-B','-c',program,str(dest)],check=True,timeout=20)

    def test_claim_race_and_inbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            repo=root/'checkout'
            repo.mkdir()
            library=root/'.local/share/claude-checks'
            library.mkdir(parents=True)
            (library/'projects.json').write_text('{}')
            for name in ('scheduler.py','worker_pool.py'):
                shutil.copyfile(HERE/name,library/name)
            shutil.copyfile(HERE/'check-notices.py',library/'notices.py')
            for name in ('failure_report.py','docker_scan.py'):
                shutil.copyfile(HERE.parent/'Windows-Worker'/name,library/name)
            env={'HOME':tmp,'PATH':os.environ['PATH'],'CLAUDE_CODE_SESSION_ID':'author'}
            def git(*args):
                return subprocess.check_output(['git',*args],cwd=repo,env=env,text=True).strip()
            def call(*args,body=None,session='author',ok=True):
                done=subprocess.run([sys.executable,'-I','-B',str(HERE/'queue.py'),*args],
                    cwd=repo,env={**env,'CLAUDE_CODE_SESSION_ID':session},
                    input=json.dumps(body) if body else '',capture_output=True,text=True,timeout=15)
                self.assertEqual(done.returncode==0,ok,done.stderr)
                return done.stdout.strip()
            git('init','-q')
            git('remote','add','origin','https://github.com/example/demo.git')
            (repo/'demo.rs').write_text('fn main() {}\n')
            git('add','demo.rs')
            git('-c','user.name=Example','-c','user.email=sample@example.invalid','commit','-qm','demo')
            sha=git('rev-parse','HEAD')
            call('register','sample','example/demo','runtime','2048')
            def poll(worker):
                data={'worker':worker,'state':'ready','busy':0,'slots':1,'free':4096,
                      'projects':{'sample':{'slug':'example/demo','profile':'runtime','suites':{'run-rust_file':2048}}}}
                return json.loads(call('_poll',body=data))
            names=['linux-'+'a'*16,'windows-'+'b'*16]
            for name in names:self.assertIsNone(poll(name))
            self.assertEqual(call('run'),'local-check run rust FILE')
            call('run','rust','../untrusted',ok=False)
            call('run','rust','demo.rs','--priority','101',ok=False)
            call('run','rust','demo.rs','--size','tiny',ok=False)
            receipt=call('run','rust','demo.rs','--priority','70','--size','small','--wake')
            self.assertIn('size=small',receipt)
            self.assertIn('size=small',call('queue'))
            key=receipt.split()[0]
            self.assertIn(sha,receipt)
            self.assertIn('priority=70',call('queue'))
            self.assertIn('priority=85',call('priority',key,'85',session='lead'))
            call('priority',key,'-4',ok=False)
            self.assertIn('priority=85',call('run','rust','demo.rs','--priority','10'))
            self.assertIn('priority=85',call('queue'))
            self.assertEqual(call('run','rust','demo.rs').split()[0],key)
            self.assertIn('wake',call('inbox'))
            self.assertEqual(call('inbox',session='other'),'Inbox empty.')
            call('ack',key,ok=False)
            with ThreadPoolExecutor(max_workers=2) as pool:
                matches=[j for j in pool.map(poll,names) if j]
            self.assertEqual(len(matches),1)
            job=matches[0]
            self.assertEqual(job['id'],key)
            call('priority',key,'55',ok=False)
            summary=call('queue')
            self.assertIn('vpsWaiting=0',summary)
            self.assertIn('vpsRunning=1',summary)
            self.assertIn(key+' running',summary)
            view=json.loads(call('queue','json'))
            self.assertEqual(view['running'][0][0],key)
            self.assertEqual(view['waiting'],[])
            self.assertNotIn(job['lease'],json.dumps(view))
            self.assertNotIn(str(repo),json.dumps(view))
            data={'worker':job['worker'],'state':'busy','busy':1,'slots':1,'free':400,
                  'renew':{key:job['lease']},'projects':{},
                  'activity':[['view-'+'f'*16,'waiting','cli-tests','regular',70,5,2048,None,'waiting for memory']]}
            self.assertIsNone(json.loads(call('_poll',body=data)))
            combined=call('queue')
            self.assertIn('Queue running=1 waiting=1 vpsRunning=1 vpsWaiting=0',combined)
            self.assertIn('cli-tests regular priority=70 estimateMiB=2048',combined)
            self.assertIn('hold=waiting for memory',combined)
            self.assertNotIn(job['lease'],combined)
            call('priority','view-'+'f'*16,'55',ok=False)
            data['activity']=[]
            call('_poll',body=data)
            self.assertNotIn('cli-tests',call('queue'))
            self.assertIn('dispatchBudgetMiB=4096',summary)
            self.assertIn(job['worker'],call('status',key))
            alert=dict(stage='runtime',detail='test demo ... FAILED')
            call('_alert',key,'0'*32,body=alert,ok=False)
            call('_alert',key,job['lease'],body=dict(alert,detail='TOKEN=private'),ok=False)
            self.assertEqual(call('_alert',key,job['lease'],body=alert),'saved')
            self.assertEqual(call('_alert',key,job['lease'],body=dict(alert,detail='later')),'saved')
            self.assertIn('test demo ... FAILED',call('logs',key))
            self.assertIn('still running',call('inbox'))
            call('ack',key,ok=False)
            result={'commit':sha,'status':'passed','summary':'stage=runtime, seconds=9'}
            self.assertEqual(call('_result',key,'0'*32,body=result),'stale')
            self.assertEqual(call('_result',key,job['lease'],body=result),'saved')
            self.assertIn('passed',call('inbox'))
            call('ack',key,session='other',ok=False)
            call('follow',key,session='other')
            call('ack',key)
            self.assertIn('passed',call('inbox',session='other'))
            self.assertEqual(call('inbox'),'Inbox empty.')
            self.assertIn('passed',call('status',key))
            # Larger than the old 64 KiB envelope. Test names are independent
            # of the normal four-line excerpts, including over the real CLI.
            key=call('run','rust','demo.rs').split()[0]
            upgraded={'worker':names[0],'state':'ready','busy':0,'slots':1,'free':4096,'testIndex':True,
                      'projects':{'sample':{'slug':'example/demo','profile':'runtime','suites':{'run-rust_file':2048}}}}
            claim=json.loads(call('_poll',body=upgraded))
            self.assertTrue(claim['testIndex'])
            self.assertEqual(claim['id'],key)
            index=['Failed case | src/a.test.ts > suite > case '+str(i)+' data '*10 for i in range(730)]
            result=dict(commit=sha,status='failed',summary='stage=unit, failed=730',diagnostics=['AssertionError']+index)
            self.assertEqual(call('_result',key,claim['lease'],body=result),'saved')
            self.assertIn('Indexed failed tests: 730',call('logs',key))
            self.assertIn('case 729 ',call('logs',key,'--tests','73'))
            call('logs',key,'--tests','74',ok=False)
            call('ack',key)
            call('register','second','example/second','auto','2048')
            git('remote','set-url','origin','https://github.com/example/second.git')
            mac={'worker':'macos-'+'c'*16,'state':'ready','busy':0,'slots':1,'free':4096,
                 'projects':{'second':{'slug':'example/second','profile':'auto',
                                        'suites':{'test':2048,'run-auto-rust':2048}}}}
            self.assertEqual(call('_poll',body=mac),'null')
            self.assertIn('local-check run auto-rust',call('run'))
            second=call('run','auto-rust').split()[0]
            self.assertEqual(json.loads(call('_poll',body=mac))['id'],second)
            call('lint','--fail-fast',ok=False)
            fast=call('test','--wake','--fail-fast').split()[0]
            self.assertEqual(call('test').split()[0],fast)
            self.assertEqual(call('_poll',body=mac),'null')
            claim=json.loads(call('_poll',body=dict(mac,failFast=True)))
            self.assertEqual(claim['id'],fast)
            self.assertTrue(claim['failFast'])
            (repo/'package.json').write_text('{"scripts":{"test":"node --test"}}')
            git('add','package.json')
            git('-c','user.name=Example','-c','user.email=sample@example.invalid','commit','-qm','Node fixture')
            mac['projects']['second']['suites']['run-node-test_file']=1024
            self.assertEqual(call('_poll',body=mac),'null')
            self.assertIn('local-check run node-test FILE',call('run'))
            self.assertNotIn('local-check js',call('run'))
            call('run','node-test','../package.json',ok=False)
            call('run','node-test','missing.test.js',ok=False)
            queued=call('run','node-test','package.json')
            self.assertIn('Target package.json',queued)
            job=json.loads(call('_poll',body=mac))
            self.assertEqual(job['id'],queued.split()[0])
            self.assertRegex(job['suite'],r'^run-node-test_[0-9a-f]{24}$')
            self.assertNotIn('targetFile',job)
            # Two separately leased jobs can race a first publication.
            def exchange(ticket,body,ok=True):
                done=subprocess.run([sys.executable,'-I','-B',str(HERE/'queue.py'),'_node_lock',
                    ticket['id'],ticket['lease']],cwd=repo,env=env,input=body,capture_output=True,timeout=15)
                self.assertEqual(done.returncode==0,ok,done.stderr)
                return done.stdout
            identity=b'a'*64
            lookup=b'get '+identity+b' -\n'
            self.assertEqual(exchange(job,lookup),b'miss\n')
            exchange(dict(job,lease='0'*32),lookup,ok=False)
            exchange(job,b'get ../invalid -\n',ok=False)
            exchange(job,b'put '+identity+b' '+b'0'*64+b'\n{}',ok=False)
            self.assertEqual(exchange(job,lookup),b'miss\n')
            def upload(pair):
                ticket,body=pair
                digest=hashlib.sha256(body).hexdigest().encode()
                return exchange(ticket,b'put '+identity+b' '+digest+b'\n'+body)
            other=claim
            bodies=[b'{"lockfileVersion":3,"name":"one"}\n',b'{"lockfileVersion":3,"name":"two"}\n']
            with ThreadPoolExecutor(max_workers=2) as pool:
                replies=list(pool.map(upload,zip((job,other),bodies)))
            self.assertEqual(replies.count(b'match\n'),1)
            winner=bodies[replies.index(b'match\n')]
            digest=hashlib.sha256(winner).hexdigest().encode()
            expected=b'data '+digest+b'\n'+winner
            self.assertIn(expected,replies)
            self.assertEqual(exchange(job,lookup),expected)
            # Confirming only the digest must refresh last use just like a download.
            locks=root/'.local/state/claude-checks/node-locks'
            path=next(locks.glob('*/'+identity.decode()))
            os.utime(path,(1,1))
            self.assertEqual(exchange(other,b'get '+identity+b' '+digest+b'\n'),b'match\n')
            self.assertGreater(path.stat().st_mtime,1)
            # A new publication must force a sweep even inside the normal interval.
            (locks/'.sweep').touch()
            new_key=b'd'*64
            self.assertEqual(exchange(job,b'put '+new_key+b' '+digest+b'\n'+winner),b'match\n')
            self.assertFalse((locks/'.sweep').exists())
            old=path.with_name('e'*64)
            old.write_bytes(path.read_bytes())
            outside=root/'outside'
            outside.mkdir()
            outside_file=outside/('c'*64)
            outside_file.write_bytes(path.read_bytes())
            (locks/('f'*64)).symlink_to(outside,target_is_directory=True)
            path.with_name('9'*64).symlink_to(outside_file)
            for entry in (old,path,outside_file):
                os.utime(entry,(1,1))
            self.assertEqual(call('_poll',body=dict(mac,state='busy')),'null')
            self.assertFalse(old.exists())
            self.assertTrue(path.exists())  # The other lease still pins this exact lock.
            self.assertTrue(outside_file.exists() and path.with_name('9'*64).is_symlink())
            self.assertEqual(exchange(job,b'get '+b'b'*64+b' -\n'),b'miss\n')
            call('_release',job['id'],job['lease'])
            exchange(job,lookup,ok=False)
            status=root/'.local/state/claude-checks'/(other['id']+'.json')
            status.write_text(json.dumps(dict(json.loads(status.read_text()),expires=0)))
            exchange(other,lookup,ok=False)
            config=json.loads((library/'projects.json').read_text())
            config['second']['profile']='fullstack'
            (library/'projects.json').write_text(json.dumps(config))
            self.assertIn('local-check js',call('run'))
            first=call('lint',session='focus').split()[0]
            for suite in ('check','test','build'):call(suite,session='focus')
            self.assertEqual(first,call('lint',session='focus').split()[0])
            call('typecheck',session='focus',ok=False)
            self.assertIn('queued',call('typecheck',session='another'))
            self.assertIn(first,call('queue'))


if __name__=='__main__':unittest.main()
