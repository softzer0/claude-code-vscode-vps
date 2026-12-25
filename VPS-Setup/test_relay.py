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
plan=r.MemoryPlan()
with patch.object(w.os,'sched_getaffinity',return_value=set(range(8))):assert w.slots()==3
with patch.object(w.os,'sched_getaffinity',return_value={0,1}):assert w.slots()==1
job=dict(project='sample',suite='test',id='a'*16)
row=plan.start(job,'opscheck-'+'a'*14)
assert row['estimate']==4096
with patch.object(r,'dc',return_value=row['name']+'-js 1.0GiB / 4GiB'):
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
new=r.MemoryPlan()
assert new.predict(job)==2048
assert w.peer.projects_for(r,'example','linux',new)['sample']['suites']['test']==2048
assert new.predict(dict(job,sizeHint='small'))==2048
assert new.predict(dict(job,sizeHint='large'))==2560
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
            self.assertEqual(call('queue'),'Queue empty.')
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


if __name__=='__main__':unittest.main()
