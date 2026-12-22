"""Linux integration test for a real Git checkout and two subprocess clients. No SSH or model."""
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
            receipt=call('run','rust','demo.rs','--wake')
            key=receipt.split()[0]
            self.assertIn(sha,receipt)
            self.assertEqual(call('run','rust','demo.rs').split()[0],key)
            self.assertIn('wake',call('inbox'))
            self.assertEqual(call('inbox',session='other'),'Inbox empty.')
            call('ack',key,ok=False)
            with ThreadPoolExecutor(max_workers=2) as pool:
                matches=[j for j in pool.map(poll,names) if j]
            self.assertEqual(len(matches),1)
            job=matches[0]
            self.assertEqual(job['id'],key)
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
            config=json.loads((library/'projects.json').read_text())
            config['second']['profile']='fullstack'
            (library/'projects.json').write_text(json.dumps(config))
            self.assertIn('local-check js',call('run'))


if __name__=='__main__':unittest.main()
