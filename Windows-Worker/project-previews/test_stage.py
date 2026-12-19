"""Offline profile, protocol, isolation and lifecycle tests. No Docker or SSH required."""
import json
from pathlib import Path
import runpy
import sys
import tempfile
import types
import unittest
from unittest.mock import patch, Mock

import recipes as p
import stage_worker as ctl
import stack


class TestStage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for module, name, value in [(ctl,'HOME',self.root),(stack,'HOME',self.root),
                                    (p,'DIRECTORY',self.root)]:
            self.enterContext(patch.object(module,name,value))
        with patch.dict(sys.modules,fcntl=types.SimpleNamespace()):
            self.client=types.SimpleNamespace(**runpy.run_path(str(p.HERE/'local-stage')))
        self.projects={'sample':dict(path='checkout',slug='team/example')}
        self.cfg=dict(host='alpha',commit='a'*40,project='sample',port=14000,start='exec npm start')
        self.q=dict(id='4'*16,action='start',commit='a'*40)
        self.s=ctl.Stage('blue',self.cfg,self.projects)
        self.stack=self.s.stack
        self.s.stack=Mock(runtime_cost=640)
        self.s.stack.owned.return_value=set()
        self.s.stack.cached.return_value=True
        self.dc=self.enterContext(patch.object(p.r,'dc',return_value='docker-desktop'))
        self.capacity=self.enterContext(patch.object(ctl,'capacity',return_value=True))

    def test_reader_lock_during_status_update(self):
        path=self.root/'status.json'
        original=ctl.os.replace
        calls=[]
        def replace(src,dst):
            calls.append(dst)
            if len(calls)==1:
                raise PermissionError()
            original(src,dst)
        with patch.object(ctl,'STATE',path),patch.object(ctl.os,'replace',side_effect=replace), \
                patch.object(ctl.time,'sleep'):
            self.assertTrue(ctl.publish({}))
            self.assertEqual(len(calls),2)
            self.assertEqual(json.loads(path.read_text())['status'],'idle')
        with patch.object(ctl,'STATE',path),patch.object(ctl.os,'replace',side_effect=PermissionError()), \
                patch.object(ctl.time,'sleep'), patch.object(ctl.r,'log'):
            self.assertFalse(ctl.publish({},True))
            self.assertEqual(json.loads(path.read_text())['status'],'idle')

    def test_reject_request_overrides(self):
        for q in [dict(self.q,command='ls'),dict(self.q,port=80),dict(self.q,id='../x'),
                  dict(self.q,commit='HEAD'),dict(self.q,action='exec'),None,[]]:
            self.assertFalse(ctl.valid(q))

    def test_pin(self):
        self.s.run(dict(self.q,commit='0'*40))
        self.assertEqual(self.s.data['status'],'error')
        self.dc.assert_not_called()

    def test_config(self):
        p.validate('demo',self.cfg,self.projects,['alpha'])
        for change in [dict(host='other'),dict(project='missing'),dict(commit='HEAD'),dict(port=80),
                       dict(artifacts=['../file']),dict(image='--privileged'),dict(health=['//another']),
                       dict(ttlMinutes=-1),dict(mounts=['anything']),dict(start=''),dict(redis='false'),
                       dict(mocks={'unexpected':{}}),dict(env={'bad name':'x'})]:
            with self.assertRaises(ValueError):
                p.validate('demo',dict(self.cfg,**change),self.projects,['alpha'])

    def test_port_collision(self):
        for name in ['blue','green']:
            (self.root/(name+'.json')).write_text(json.dumps(self.cfg))
        with patch.object(p,'registration',return_value=(self.projects,['alpha'])),self.assertRaises(ValueError):
            p.load()

    def test_separate_stack_and_cache(self):
        other=stack.Stack('green',dict(self.cfg,port=14001))
        self.assertNotEqual(other.prefix,self.stack.prefix)
        self.assertNotEqual(other.net,self.stack.net)
        self.assertNotEqual(other.cache,self.stack.cache)
        self.assertNotEqual(p.digest('blue',self.cfg),p.digest('blue',dict(self.cfg,build=['new'])))

    def test_no_optional_services_by_default(self):
        self.assertEqual(self.stack.services,['web','gate'])
        other=stack.Stack('green',dict(self.cfg,postgres=True,redis=True,mocks={'GET /':{}}))
        self.assertEqual(other.services,['db','redis','fixtures','web','gate'])
        self.assertGreater(other.runtime_cost,self.stack.runtime_cost)

    def test_repeated_start(self):
        self.s.update(self.q)
        until=self.s.data['until']
        self.s.update(self.q)
        self.assertEqual(self.s.data['status'],'ready-preview')
        self.assertEqual(self.s.data['until'],until)
        self.s.stack.start.assert_called_once()

    def test_wait_memory(self):
        self.capacity.return_value=False
        self.s.update(self.q)
        self.assertEqual(self.s.data['status'],'waiting-memory')
        self.s.stack.start.assert_not_called()

    def test_respect_parallel_jobs(self):
        sample=dict(active=['x'],maxJobs=2,jobs=[dict(used=350,peak=1100,estimate=2100)])
        self.assertFalse(ctl.permitted(sample,2304,4200,12000))
        self.assertTrue(ctl.permitted(sample,2304,7000,12000))
        sample['maxJobs']=1
        self.assertFalse(ctl.permitted(sample,2304,7000,12000))

    def test_stop_after_build(self):
        self.s.stack.cached.return_value=False
        self.s.update(self.q)
        self.s.stack.build.assert_called_once()
        self.s.update(dict(self.q,id='b'*16,action='stop'))
        self.s.stack.start.assert_not_called()
        self.assertEqual(self.s.data['status'],'stopped')

    def test_expiry(self):
        self.s.record('ready-preview',live=False,until=1)
        self.s.maintain()
        self.s.stack.stop.assert_called_once_with(False)
        self.assertEqual(self.s.data['status'],'expired')

    def test_live_approval_directory(self):
        policy=dict(file='approval.json',approvals={'commit':'sample'},required=['ORIGIN'],https='ORIGIN')
        cfg=dict(self.cfg,live=policy)
        with patch.dict(p.os.environ,LOCALAPPDATA=str(self.root)):
            self.assertEqual(p.live_config(cfg,self.projects),{})
            folder=self.root/'Claude-Code-VSCode-VPS'
            folder.mkdir()
            data=dict(commit=cfg['commit'],ORIGIN='https://example.test')
            (folder/policy['file']).write_text(json.dumps(data))
            self.assertEqual(p.live_config(cfg,self.projects),{'ORIGIN':data['ORIGIN']})

    def test_live_preserves_data(self):
        with patch.object(self.stack,'owned',return_value={self.stack.prefix+'web'}):
            self.stack.stop(True)
        self.dc.assert_called_once_with('stop','--time','15',self.stack.prefix+'web',timeout=30)

    def test_remove_only_owned(self):
        with patch.object(self.stack,'owned',return_value={'unrelated'}):
            self.stack.remove()
        self.dc.assert_not_called()

    def test_sanitized_errors(self):
        self.dc.side_effect=ValueError('private-value')
        self.s.run(self.q)
        self.assertEqual(self.s.data['status'],'error')
        self.assertNotIn('private-value',json.dumps(self.s.data))

    def test_required_merge_and_tree(self):
        gate=dict(project='sample',pr=17,branch='main')
        info=dict(merged=False,base='main',merge_commit_sha='9'*40)
        with patch.object(p.r,'get',return_value=json.dumps(info)),self.assertRaises(p.Problem):
            p.check_merge(gate,{'sample':'a'*40},self.projects)
        info['merged']=True
        with patch.object(p.r,'get',side_effect=[json.dumps(info),'1'*40,'2'*40]),self.assertRaises(p.Problem):
            p.check_merge(gate,{'sample':'a'*40},self.projects)
        with patch.object(p.r,'get',side_effect=[json.dumps(info),'1'*40,'1'*40]):
            p.check_merge(gate,{'sample':'a'*40},self.projects)

    def test_host_scoping(self):
        other=ctl.Stage('green',dict(self.cfg,host='beta',port=15000),self.projects)
        with patch.object(ctl,'registration',return_value=(self.projects,['alpha','beta'])), \
             patch.object(p.r,'get',return_value=json.dumps({'green':self.q,'blue':self.q})) as ssh:
            result=ctl.exchange('alpha',{'blue':self.s,'green':other})
            body=json.loads(ssh.call_args.kwargs['input'])
            self.assertEqual(list(body['profiles']),['blue'])
            self.assertNotIn('start',str(body))
            self.assertEqual(result,{'blue':self.q})

    def test_wrong_checkout_and_ambiguity(self):
        state=dict(profiles={'one':{'slug':'org/demo'}},jobs={})
        self.assertEqual(self.client.choose(state,None,'git@github.com:org/demo.git'),'one')
        with self.assertRaises(SystemExit):
            self.client.choose(state,None,'https://github.com/org/unregistered')
        state['profiles']['two']={'slug':'org/demo'}
        with self.assertRaises(SystemExit):
            self.client.choose(state,None,'git@github.com:org/demo.git')

    def test_stale_receipt_cannot_stop_new_run(self):
        catalog={'one':dict(slug='org/demo',port=11000,commit='1'*40)}
        j=self.client.request(None,'start','1'*40)
        self.assertEqual(j,self.client.request(j,'start','1'*40))
        state=dict(profiles=catalog,jobs={'one':j})
        got=self.client.exchange(state,dict(profiles=catalog,reports={'one':dict(id='bad',status='stopped')}))
        self.assertEqual(state['jobs']['one']['status'],'queued')
        self.assertEqual(got['one']['id'],j['id'])

    def test_version_disclosure(self):
        j=dict(self.q,status='ready-preview',updated=1)
        answer=self.client.describe('blue',self.cfg,j,'b'*40)
        self.assertIn('127.0.0.1:14000',answer)
        self.assertIn('checkout=bbbbbbbbbbbb differs',answer)


if __name__=='__main__':
    unittest.main()
