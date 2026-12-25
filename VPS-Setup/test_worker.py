"""Offline worker and notification checks. No SSH, model call or container is used."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

here=Path(__file__).resolve().parent
if not (here/'runner.py').is_file():
    sys.path.insert(0,str(here.parent/'Windows-Worker'))
import runner
import failure_report as reports
spec=importlib.util.spec_from_file_location('notices',here/'check-notices.py')
notices=importlib.util.module_from_spec(spec)
if sys.platform=='win32':
    with patch.dict(sys.modules,fcntl=types.SimpleNamespace(LOCK_EX=2,LOCK_NB=4,flock=lambda *a:None)):
        spec.loader.exec_module(notices)
else:
    spec.loader.exec_module(notices)


@unittest.skipUnless(os.name=='nt','Windows storage and junctions')
class StorageTests(unittest.TestCase):
    def test_windows_storage(self):
        import shutil,local_slots as slots
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            worker=root/'worker'
            state=worker/'state'
            state.mkdir(parents=True)
            source=state/'history.txt'
            source.write_text('old job')
            setup=worker/'Set-Storage.ps1'
            shutil.copyfile(Path(slots.__file__).with_name(setup.name),setup)
            target=root/"new worker's storage"
            project=root/'project'
            project.mkdir()
            subprocess.run(['git','init','-q',str(project)],check=True)
            (project/'.gitignore').write_text('.next/\nbuild/\n')
            output=project/'.next'
            output.mkdir()
            (output/'sample').write_text('cache')
            def run(*args,ok=True):
                result=subprocess.run(['pwsh.exe','-NoProfile','-File',str(setup),
                    '-StorageRoot',str(target),*map(str,args)],capture_output=True,text=True)
                self.assertEqual(result.returncode==0,ok,result.stdout+result.stderr)
            run('-CheckOnly')
            store=root/'packages'/'v1'
            (store/'files').mkdir(parents=True)
            (store/'files'/'example').write_text('cached')
            self.assertFalse(target.exists())
            (state/'status.json').write_text('{}')
            run(ok=False)
            (state/'status.json').unlink()
            run('-TestTempVariable','APP_TEST_TMP','-ArtifactPath',output)
            run('-ArtifactPath',output,'-PnpmStore',store)
            run('-PnpmStore',store,'-UseInShell')
            self.assertEqual((store/'files'/'example').read_text(),'cached')
            self.assertTrue((store/'files').resolve().is_relative_to(target))
            self.assertEqual(source.read_text(),'old job')
            self.assertEqual((output/'sample').read_text(),'cache')
            self.assertTrue(output.resolve().is_relative_to(target))
            self.assertEqual(state.resolve(),target/'state')
            location,env=slots.storage(worker)
            self.assertEqual(location,state.resolve())
            self.assertEqual(env['APP_TEST_TMP'],(target/'test-tmp').as_posix())
            with patch.object(slots,'BUILD_ENV',env):
                for shell in ['Bash','PowerShell']:
                    result=slots.hook({'tool_name':shell,'tool_input':{'command':'npm test'}})
                    cmd=result['hookSpecificOutput']['updatedInput']['command']
                    self.assertIn('npm_config_cache',cmd)
                    self.assertIn('APP_TEST_TMP',cmd)
                    self.assertTrue(cmd.endswith('\nnpm test'))
                    self.assertIsNone(slots.hook({'tool_name':shell,'tool_input':{'command':'git status'}}))
            tracked=project/'build'
            tracked.mkdir()
            (tracked/'source.txt').write_text('untouched')
            subprocess.run(['git','-C',str(project),'add','-f','build/source.txt'],check=True)
            run('-ArtifactPath',tracked,ok=False)
            self.assertEqual(tracked.resolve(),tracked)
            self.assertEqual((tracked/'source.txt').read_text(),'untouched')
            run('-TestTempVariable','PATH',ok=False)
            nested=project/'dist'
            nested.mkdir()
            (nested/'.git').write_text('nested checkout')
            (project/'.gitignore').write_text('.next/\nbuild/\ndist/\n')
            run('-ArtifactPath',nested,ok=False)
            self.assertTrue((nested/'.git').is_file())
            (worker/'storage.local.json').write_text(json.dumps({'root':str(project)}))
            with self.assertRaises(ValueError):slots.storage(worker)

    def test_new_install(self):
        import shutil,local_slots as slots
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            self.assertEqual(slots.storage(root),(root/'state',{}))
            setup=root/'Set-Storage.ps1'
            shutil.copyfile(Path(slots.__file__).with_name(setup.name),setup)
            # Use a sibling folder, as on a fresh second drive.
            worker=root/'worker'
            worker.mkdir()
            setup=setup.rename(worker/setup.name)
            dest=root/'storage'
            subprocess.run(['pwsh.exe','-NoProfile','-File',str(setup),
                            '-StorageRoot',str(dest)],check=True,capture_output=True)
            self.assertEqual(slots.storage(worker)[0],dest/'state')


class DockerTests(unittest.TestCase):
    def setUp(self):
        import docker_jobs as dj
        self.dj=dj
        self.img='node:test@sha256:'+'a'*64
        self.cfg=dict(host='dev',argv=['pnpm','test'],enable='RUN_DOCKER_TESTS',
                      images={self.img:{}},minPassed=2)
        self.entry=dj.Fixtures('worker','label=x',self.cfg)

    def test_scope(self):
        projects={'demo':{'dockerTests':{'example':self.cfg}}}
        job=dict(project='demo',suite='docker-example',host='dev')
        self.assertEqual(self.dj.profile(job,projects),self.cfg)
        for key,value in [('project','other'),('host','unregistered'),('suite','docker-unknown')]:
            with self.assertRaises(ValueError):
                self.dj.profile({**job,key:value},projects)
        for change in [dict(argv=['pnpm','test;other']),dict(images={'node:latest':{}}),
                       dict(images={self.img:{'privileged':True}}),dict(minPassed=0)]:
            self.assertRaises(ValueError,self.dj.validate,{**self.cfg,**change})

    def test_restricted_runtime(self):
        cmd=self.entry.command(['run','-d','--name','demo','--memory','8g','--cpus','8',
             '-v','/fixtures/tmp/sample.json:/app/data.json:ro',self.img,'tail','-f','/dev/null'])
        self.assertIn('--memory=1g',cmd)
        self.assertIn('--network=none',cmd)
        self.assertIn('--security-opt=no-new-privileges',cmd)
        self.assertIn('worker-fixture1',cmd)
        self.assertIn('volume-subpath=tmp/sample.json',cmd[cmd.index('--mount')+1])
        self.assertEqual(self.entry.command(['exec','-i','demo','node']),
                         ['exec','-i','worker-fixture1','node'])
        self.assertEqual(self.entry.command(['rm','-f','demo']),['rm','-f','-v','worker-fixture1'])
        self.assertRaises(ValueError,self.entry.command,['exec','demo','id'])

    def test_denials(self):
        for opts in [['--privileged'],['--network','host'],['-p','8080:80'],
                     ['-v','/var/run/docker.sock:/app/sock'],['-v','/fixtures/../host:/host'],
                     ['-v','/fixtures/test:/proc'],['-e','HOST_SECRET'],['--pid','host']]:
            self.assertRaises(ValueError,self.entry.command,['run','-d','--name','demo',*opts,self.img])
        for req in [['exec','foreign','id'],['rm','-f','foreign'],['pull','evil'],
                    ['image','rm',self.img],['run','-d','--name','demo','another']]:
            self.assertRaises(ValueError,self.entry.command,req)

    def test_complete_results_only(self):
        self.assertTrue(self.dj.passed(' Tests  13 passed (13)\n',13))
        self.assertTrue(self.dj.passed('# tests 2\n# pass 2\n# fail 0\n# skipped 0\n# cancelled 0\n# todo 0\n',2))
        for text in ['Tests 2 skipped (2)','Tests 1 passed (1)','Tests 2 passed (3)',
                     'Tests 2 passed | 1 skipped (3)','Tests 0 passed (0)','']:
            self.assertFalse(self.dj.passed(text,2))

    def test_exact_file_skips_inventory_and_records_path(self):
        import docker_scan as ds
        target='unit/sub/alpha.test.ts'
        selected=[]
        with patch.object(ds,'inventory',side_effect=AssertionError),patch.object(
                ds,'git_bytes',return_value=['100644 blob def\t'+target]) as git:
            key=ds.choose('.','e'*40,[],'./'+target,selected.append)
            self.assertEqual(key,ds.key(target))
            self.assertEqual(selected,[target])
            git.assert_called_once_with('.','ls-tree','-z','e'*40,'--',target)
            git.return_value=['120000 blob def\t'+target]
            self.assertRaises(ValueError,ds.choose,'.','e'*40,[],target)
        for bad in ['../foo.test.ts','/a.test.ts','--foo.test.ts','x/../y.test.ts',
                    'x;touch.test.ts','fixtures/x.test.ts',r'a\b.test.ts','lib/build/x.spec.js']:
            self.assertFalse(ds.candidate(bad))

    def test_duplicate_aliases_and_auto(self):
        import docker_scan as ds
        a,b='packages/a/same.docker.test.ts','packages/b/same.docker.test.ts'
        aliases=ds.names([a,b],['same'])
        self.assertEqual(set(aliases.values()),{a,b})
        self.assertEqual(aliases,ds.names([b,a],['same']))
        self.assertNotIn('same',aliases)
        self.assertFalse(ds.named('code/docker/utils.test.ts'))
        self.assertTrue(ds.named('tests/docker/feature.spec.mts'))
        with patch.object(ds,'inventory',return_value=aliases),patch.object(
                ds,'git_bytes',return_value=[a,b]) as changes:
            self.assertRaises(ValueError,ds.choose,'.','e'*40,[],'auto')
            changes.return_value=[b]
            capture=[]
            self.assertEqual(ds.choose('.','e'*40,[],'auto',capture.append),ds.key(b))
            self.assertEqual(capture,[b])

    def test_git_inventory_filters_generated_data(self):
        import docker_scan as ds
        a,b,c,d='a.docker.test.ts','b.test.js','src/docker/c.test.ts','fixtures/test.docker.test.js'
        sha='e'*40
        rows=['100644 blob abc\t'+path for path in (a,b,c,d)]+['120000 blob abc\tlink.docker.test.ts']
        with patch.object(ds,'git_bytes',side_effect=[rows,[sha+':'+b,sha+':'+d]]):
            self.assertEqual(set(ds.inventory('.',sha).values()),{a,b})

    def make_archive(self,items):
        import tarfile
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        archive=Path(tmp.name)/'test.tar'
        with tarfile.open(archive,'w') as tf:
            for name,body in items.items():
                info=tarfile.TarInfo(name)
                if body is None:
                    info.type=tarfile.SYMTYPE
                    info.linkname='link'
                    tf.addfile(info)
                else:
                    raw=body.encode()
                    info.size=len(raw)
                    tf.addfile(info,io.BytesIO(raw))
        return archive

    def test_bound_package_and_manual_policy(self):
        import docker_scan as ds
        target='lib/src/a.docker.test.ts'
        archive=self.make_archive({'package.json':'{}','lib/package.json':'{"name":"@demo/lib"}',
                  target:'import "vitest"; if (process.env.RUN_DOCKER_TESTS) {}'})
        job=types.SimpleNamespace(j={'suite':'docker-'+ds.key(target),'host':'dev','project':'demo'})
        projects={'demo':{'dockerDiscovery':{'dev':{self.img:{}}}}}
        cfg=self.dj.discover(job,projects,archive)
        self.assertEqual(job.docker_dir,'lib')
        self.assertEqual(cfg['argv'],['vitest','run','./src/a.docker.test.ts','--maxWorkers=1','--no-file-parallelism'])
        self.assertEqual(cfg['enable'],'RUN_DOCKER_TESTS')
        self.assertIn(self.img,cfg['images'])
        self.assertIn('alpine:3',[ref.split('@')[0] for ref in cfg['images']])
        manual=dict(self.cfg,argv=['pnpm','--filter','@demo/lib','exec','vitest','run','src/a.docker.test.ts'])
        projects['demo']['dockerTests']={'earlier':manual}
        self.assertEqual(self.dj.discover(types.SimpleNamespace(j=job.j),projects,archive),manual)
        job.j['host']='other'
        self.assertRaises(ValueError,self.dj.discover,job,projects,archive)
        self.assertRaises(ValueError,ds.inspect_archive,archive,ds.key('lib/src/missing.test.js'))

    def test_archive_rejections(self):
        import docker_scan as ds
        p='spec.docker.test.cjs'
        for source in [None,'unknown runner','require("node:test");process.env.DOCKER_TESTS;process.env.RUN_DOCKER_TESTS']:
            archive=self.make_archive({'package.json':'{}',p:source})
            self.assertRaises(ValueError,ds.inspect_archive,archive,ds.key(p))
        archive=self.make_archive({'package.json':'{}',p:'require("node:test")'})
        self.assertEqual(ds.inspect_archive(archive,ds.key(p))[1:4],
                         ('.',['node','--test','--test-concurrency=1','./'+p],None))

    def test_new_image_and_permissions(self):
        denied=self.dj.CapabilityDenied
        self.assertRaises(denied,self.entry.command,['run','--rm','unknown:latest'])
        self.assertRaises(denied,self.entry.command,['run','--privileged',self.img])
        self.assertRaises(denied,self.entry.command,['compose','up'])
        for code in [1,0,0]:
            args=self.entry.command(['run','--rm','node:test','echo','ok'])
            self.assertIn(self.img,args)
            self.assertIn('--network=none',args)
            self.entry.finished(args,code)
            self.assertFalse(self.entry.aliases)
            self.assertEqual(self.entry.used,{self.img} if code==0 else set())
        self.assertRaises(denied,self.dj.image_ref,{self.img:{},'node:test@sha256:'+'e'*64:{}},'node:test')

    def test_image_denial_survives_test_output(self):
        with tempfile.TemporaryDirectory() as d:
            job=types.SimpleNamespace(name='worker',label='label=x',out=Path(d)/'checks.log',stage='docker-test')
            bridge=self.dj.Bridge(job,'container',[],self.cfg)
            ref='unapproved:1@sha256:'+'f'*64
            msg=json.dumps([1,'open',['run','--rm',ref]]).encode()+b'\n'
            bridge.link=types.SimpleNamespace(stdout=io.BytesIO(msg),kill=lambda:None)
            bridge.listen()
            job.out.write_bytes(b'--- docker-test ---\nError: test runner output\n'*30)
            with patch.object(bridge,'close'):
                self.assertRaises(self.dj.CapabilityDenied,bridge.__exit__)
            self.assertEqual(job.stage,'docker-policy')
            rows=reports.extract(job.out,job.stage)
            self.assertEqual(len(rows),1)
            self.assertIn('Image needs Windows approval',rows[0])
            self.assertIn('unapproved:1',rows[0])

    def test_worker_accounts_for_all_containers(self):
        key='opscheck-'+'a'*14
        self.assertEqual(runner.memory_samples(key+'-js 50MiB / 2GiB\n'+key+'-fixture1 100MiB / 1GiB'),{key:150})
        self.assertEqual(runner.estimate({},'docker-smoke',[(8,True)]*4),4096)
        self.assertEqual(runner.estimate({},'docker-smoke'),4096)

class Worker(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.job=dict(id='f'*16,commit='c'*40,status='running',host='vps',suite='check',project='demo')
        for change in [patch.object(runner,'state',self.root),patch.object(notices,'BASE',self.root)]:
            change.start()
            self.addCleanup(change.stop)

    def test_cpu_headroom_and_pressure(self):
        quota=runner.CpuPlan.quota
        self.assertEqual(quota(12,.23,2200,3,1),2)
        self.assertEqual(quota(4,.20,3000,2,2),1)
        self.assertEqual(quota(12,.91,3000,1,2),1)
        self.assertEqual(quota(12,.20,980,2,2),1)
        for prior in (1,2):
            self.assertEqual(quota(8,.74,1200,2,prior),prior)

    def test_owned_container_only(self):
        p=runner.CpuPlan()
        job=dict(id='a'*16,name='opscheck-'+'e'*14)
        ids=iter(['', '1'*64, '1'*64, '2'*64, '2'*64])
        calls=[]
        def engine(op,*args,**kw):
            if op=='info':return '12'
            if op=='ps':
                self.assertIn('label='+runner.marker_for(self.root/job['id'],job['name']),args)
                self.assertIn('name=^/?'+job['name']+'-js$',args)
                return next(ids)
            self.assertEqual(op,'update')
            calls.append(args)
        with patch.object(runner,'dc',side_effect=engine),patch.object(p,'utilization',return_value=.30), \
                patch.object(runner.os,'cpu_count',return_value=12),patch.object(runner.os,'sched_getaffinity',return_value=range(12),create=True):
            for free in [2048,2048,2048,2048,960]:
                p.next=0
                p.refresh([job],free)
        self.assertEqual(calls,[('--cpus=2','1'*64),('--cpus=2','2'*64),('--cpus=1','2'*64)])

    def test_incremental_test_failure(self):
        path=self.root/'checks.log'
        path.write_bytes(b'FAIL is mentioned in docs\nerror: expected\n> test /tmp/project/modules/module\n')
        scan=reports.FirstFailure()
        self.assertIsNone(scan.scan(path))
        with path.open('ab') as f:f.write(b'\x1b[31msrc/a.test.ts (20 tests | 1 failed)')
        self.assertIsNone(scan.scan(path))
        with path.open('ab') as f:f.write('\x1b[0m\n  × sorts by name 12ms\n'.encode())
        self.assertEqual(scan.scan(path),'Failed test file: modules/module/src/a.test.ts | sorts by name')
        self.assertIsNone(scan.scan(path))
        path.write_bytes('❯ a.test.js (1 test | 1 failed)\n × TOKEN=private\n'.encode())
        self.assertNotIn('private',reports.FirstFailure().scan(path))
        for line in ['FAIL test/demo.spec.ts','--- FAIL: TestDemo (0.1s)','FAILED test.py::test_it',
                     'not ok 3 - name','test module::test_name ... FAILED']:
            path.write_text(line+'\n')
            self.assertTrue(reports.FirstFailure().scan(path))

    def test_provisional_then_final_notice(self):
        x=runner.Job(self.job)
        x.stage='unit'
        x.out.write_bytes(b'FAIL src/a.test.ts\n')
        with patch.object(runner,'rpc',side_effect=[OSError(),'saved']) as rpc:
            reader=reports.FirstFailure()
            x.inspect_output(reader)
            self.assertFalse(x.alert_sent)
            x.retry_alert=0
            x.inspect_output(reader)
            x.inspect_output(reader)
            self.assertEqual(rpc.call_count,2)
            self.assertEqual(rpc.call_args.args[1],'_alert')
        self.job['alert']=x.alert
        notices.track(self.job,'one')
        self.report('running')
        self.assertEqual(self.watch('two'),(0,'',''))
        code,_,note=self.watch()
        self.assertEqual(code,2)
        self.assertIn('still running',note)
        self.assertNotIn('src/a.test.ts',note)
        self.assertIn('src/a.test.ts',reports.fetch(self.root,self.job)[0])
        self.assertEqual(self.watch(),(0,'',''))
        self.report('failed')
        self.assertIn('failed',self.watch()[2])
        self.assertEqual(self.watch(),(0,'',''))

    def test_fail_fast_stops_only_this_command_and_cleans(self):
        x=runner.Job(dict(self.job,failFast=True))
        def run(job,a,r):
            job.cmd(job.name+'-js','unit','unused')
        with patch.dict(runner.projects,demo={'profile':'auto'}),patch.object(runner,'grab'), \
             patch('auto_runtime.execute',side_effect=run),patch.object(runner.sp,'Popen') as popen, \
             patch.object(x,'clean') as clean,patch.object(runner,'rpc',return_value='saved') as rpc:
            proc=popen.return_value
            proc.poll.return_value=None
            def timeout(timeout):
                if timeout==10:return 0
                popen.call_args.kwargs['stdout'].write(b'FAIL src/demo.test.js\n')
                popen.call_args.kwargs['stdout'].flush()
                raise subprocess.TimeoutExpired('unit',timeout)
            proc.wait.side_effect=timeout
            result=x.execute()
            proc.kill.assert_called_once()
            clean.assert_called_once()
            self.assertEqual(result['status'],'failed')
            self.assertIn('reason=fail_fast',result['summary'])
            self.assertIn('demo.test.js',result['diagnostics'][0])
            self.assertEqual(rpc.call_args.args[1],'_result')

    def test_native_node_receipt_in_fullstack_and_auto_projects(self):
        import hashlib,io,tarfile
        target='lib/example/package.json'
        suite='run-node-test_'+hashlib.sha256(target.encode()).hexdigest()[:24]
        def source(j,path):
            with tarfile.open(path,'w') as tf:
                payload=b'{"scripts":{"test":"node --test test/*.test.mjs"}}'
                f=tarfile.TarInfo(target)
                f.size=len(payload)
                tf.addfile(f,io.BytesIO(payload))
                tf.addfile(tarfile.TarInfo('lib/example/test/one.test.mjs'))
        for i,(mode,passed) in enumerate([('fullstack',40),('auto',1),('npm',0)]):
            job=runner.Job(dict(self.job,id=str(i)*16,suite=suite))
            def command(n,stage,line):
                job.stage=stage
                job.out.write_text(f'--- {stage} ---\n# pass {passed}\n# fail 0\n')
            with patch.dict(runner.projects,demo={'profile':mode,'workerHosts':['vps']}), \
                 patch.object(runner,'grab',side_effect=source),patch.object(job,'node') as node, \
                 patch('auto_runtime.prepare',return_value='test-container'),patch.object(runner,'run'), \
                 patch.object(job,'cmd',side_effect=command) as cmd,patch.object(job,'clean'), \
                 patch.object(runner,'rpc',return_value='saved'):
                result=job.execute()
                node.assert_not_called()
                cmd.assert_called_once()
                self.assertEqual(cmd.call_args.args[1],'node-test')
                self.assertIn('cd ./lib/example && node --test',cmd.call_args.args[2])
                self.assertEqual(job.cost,1024)
                self.assertEqual(result['status'],'passed' if passed else 'error')
                self.assertIn('passed='+str(passed),result['summary'])

    def test_layout_opt_in(self):
        job=dict(self.job,suite='layout',lease='e'*32)
        project={'profile':'npm'}
        with patch.dict(runner.projects,demo=project):
            self.assertFalse(runner.valid(job))
            project['layout']={}
            self.assertTrue(runner.valid(job))
            self.assertEqual(runner.layout_command(project,False),'npm run layout')
            for bad in [{'script':'build;id'},{'package':'-r'},{'browserEnv':'PATH'},{'command':'ignored'}]:
                project['layout']=bad
                self.assertFalse(runner.valid(job))

    def test_layout_separate_offline_suite(self):
        job=runner.Job(dict(self.job,suite='layout',lease='e'*32))
        config={'profile':'modular','layout':{'package':'@team/site','browserEnv':'SITE_BROWSER'}}
        calls=[]
        with patch.dict(runner.projects,demo=config),patch.object(job,'container',return_value='web'), \
             patch.object(job,'offline',side_effect=lambda n:calls.append('offline')), \
             patch.object(job,'cmd',side_effect=lambda n,k,cmd:calls.append((k,cmd))):
            job.node('archive')
            self.assertEqual(calls[1:],[ 'offline',('generate','node scripts/modules.mjs generate'),
                                    ('layout','pnpm --filter @team/site run layout')])
            calls.clear()
            job.j['suite']='check'
            job.node('archive')
            self.assertFalse(any(i[0]=='layout' for i in calls))

    def test_layout_image(self):
        job=runner.Job(dict(self.job,suite='layout',lease='e'*32))
        config={'profile':'pnpm','layout':{'browserEnv':'SITE_BROWSER','tmpEnv':'SITE_TEMP'}}
        with patch.dict(runner.projects,demo=config),patch.object(job,'cmd'),patch.object(runner,'dc') as dc:
            job.container('source',False)
            args=dc.call_args_list[0].args
            for marker in ['claude-dev-layout:node24','--pull=never','SITE_BROWSER=/usr/bin/chromium',
                           'SITE_TEMP=/tmp/layout-output','--cap-drop=ALL','--user','1000:1000']:
                self.assertIn(marker,args)

    def test_package_totals_include_early_results_in_receipt_and_relay(self):
        job=runner.Job(dict(self.job,lease='e'*32))
        def run(job,archive,r):
            job.stage='unit'
            job.out.write_bytes(
                b'--- dependencies ---\nTests  88 passed (88)\n--- unit ---\n'
                b'\x1b[32m Tests \x1b[0m 13 passed | 5 skipped (18)\r\n'
                b'Test Files  4 passed (4)\n'+b'noise\n'*12000+
                b'Tests  24 passed | 6 skipped (30)\n'
                b'Tests  7 passed (7)\n')
        with patch.dict(runner.projects,demo={'profile':'auto'}),patch.object(runner,'grab'), \
             patch('auto_runtime.execute',side_effect=run),patch.object(job,'clean'), \
             patch.object(runner,'rpc',return_value='saved') as rpc:
            result=job.execute()
        self.assertEqual(result['status'],'passed')
        self.assertIn('passed=44, skipped=11',result['summary'])
        self.assertEqual(result['summary'],json.loads((job.folder/'result.json').read_text())['summary'])
        self.assertEqual(result['summary'],json.loads(rpc.call_args.kwargs['input'])['summary'])

    def test_mixed_reports_and_failure_detail(self):
        path=self.root/'checks.log'
        path.write_text(
            '--- vitest ---\n@demo/lib:test: Tests  9 passed | 1 skipped (10)\n'
            '--- scripts ---\n# pass 3\n# fail 0\n# skipped 2\n'
            '\u2139 pass 4\n\u2139 fail 0\n'
            '--- unit ---\npackages/api test: Tests: 2 failed, 6 passed, 1 todo, 9 total\n'
            'FAIL src/api.test.js:14:2 private assertion\n',encoding='utf8')
        out=runner.log_diagnostics(path,'unit',True,'')
        self.assertIn('passed=22, failed=2, skipped=3, todo=1',out)
        self.assertIn('src/api.test.js:14',out)
        self.assertNotIn('private',out)
        hint=runner.log_diagnostics(path,'unit',True,'TS1234')
        self.assertIn('passed=22, failed=2, skipped=3, todo=1, TS1234',hint)

    def test_summary_ignores_malformed_records_and_missing_totals(self):
        path=self.root/'checks.log'
        path.write_bytes(b'--- check ---\nTests  1 passed (1)\n'+b'x'*16384+
                         b'Tests  99 skipped (99)\nTests '+b'7'*6000+b' passed\n'
                         b'--- build ---\nTests  100 passed (100)\n')
        self.assertEqual(runner.log_diagnostics(path,'build',False,''),', passed=1')
        self.assertEqual(runner.diagnostics('Test Files  3 passed (3)\nTests did not finish'),'')

    def test_layout_summary(self):
        out=runner.diagnostics('FAIL apps at 360px: clipped: private value\n2 layout problems in 232 screenshots',True)
        self.assertIn('apps at 360px',out)
        self.assertIn('layout-issues=2, screenshots=232',out)
        self.assertNotIn('private',out)
        self.assertIn('layout-issues=0',runner.diagnostics('No layout problems in 120 screenshots'))

    def test_lint_only_after_disconnect(self):
        for profile in ['pnpm','npm','monorepo','modular']:
            job=runner.Job(dict(self.job,suite='lint',lease='a'*32))
            calls=[]
            with patch.dict(runner.projects,demo={'profile':profile}),patch.object(job,'container',return_value='web'), \
                 patch.object(job,'offline',side_effect=lambda n:calls.append('offline')), \
                 patch.object(job,'cmd',side_effect=lambda n,k,cmd:calls.append(k)) as run:
                self.assertTrue(runner.valid(job.j))
                job.node('archive')
                self.assertEqual(calls,['dependencies','offline']+(['generate'] if profile=='modular' else [])+['lint'])
                cmd=run.call_args.args[-1]
                pm='npm' if profile=='npm' else 'pnpm'
                self.assertIn(pm+' run lint '+('-- ' if pm=='npm' else '')+'--diagnostic-level=error',cmd)
                self.assertIn('else '+pm+' run lint; fi',cmd)
                self.assertNotIn('--write',cmd)
                if profile=='monorepo':
                    job.j['suite']='check'
                    job.node('archive')
                    self.assertIn(('web','lint',cmd),[c.args for c in run.call_args_list[2:]])

    def test_biome_locationless_errors_and_imports(self):
        log=self.root/'checks.log'
        log.write_text('--- lint ---\n> @team/web lint /tmp/project/packages/web\n'
            'src/old.ts:37:1 lint/style/noVar ━━━━━━━\n\n  ! irrelevant warning\n'
            'src/page.ts format ━━━━━━━\n\n  × Formatter would have printed the following content:\n'
            '   23 │ - untrusted diff body\n'
            'src\\new.ts:14:1 assist/source/organizeImports  FIXABLE  ━━━━━━━\n\n'
            '  \x1b[31m× Sort the imported names.\x1b[0m\n'
            'src/hidden.ts:2:4 lint/foo/bar ━━\n × API_TOKEN=hidden-value\n'
            '× Some errors were emitted while running checks.\n',encoding='utf8')
        rows=reports.extract(log,'lint')
        self.assertEqual(rows,[
            'Biome format packages/web/src/page.ts - Formatter would have printed the following content:',
            'Biome assist/source/organizeImports packages/web/src/new.ts:14:1 - Sort the imported names.',
            'Biome lint/foo/bar packages/web/src/hidden.ts:2:4 - [sensitive diagnostic omitted]'])
        hint=reports.summary_hint(rows)
        self.assertIn('format packages/web/src/page.ts',hint)
        self.assertIn('organizeImports packages/web/src/new.ts:14:1',hint)
        self.assertNotIn('Sort',hint)

    def test_omitted_diagnostics_are_not_warning_locations(self):
        log=self.root/'checks.log'
        log.write_text('--- lint ---\nsrc/old.ts:37:1 lint/style/noVar ━━━━━━━\n  i unrelated\n'
                       'Diagnostics not shown: 138.\nFound 2 errors.\n',encoding='utf8')
        rows=reports.extract(log,'lint')
        self.assertEqual(reports.summary_hint(rows),'Diagnostics omitted by tool=138')
        self.assertNotIn('old.ts',str(rows))

    def test_priority_over_lint_and_noisy_tail(self):
        job=runner.Job(dict(self.job,suite='check'))
        def fail(_):
            job.stage='typecheck'
            job.out.write_text('--- lint ---\n'+'src/noise.ts(1,4): error TS1000: earlier\n'*12+
                '--- typecheck ---\n> @team/module typecheck /tmp/project/packages/site\n'
                '\x1b[31msrc/sample.test.ts(33,5): error TS2741: Property \'edge\' is missing in type.\x1b[0m\n'+
                ('filler\n'*12000))
            raise subprocess.CalledProcessError(1,'typecheck')
        with patch.dict(runner.projects,demo={'profile':'auto'}),patch.object(runner,'grab'), \
             patch('auto_runtime.execute',side_effect=lambda job,a,r:fail(a)), \
             patch.object(job,'clean'),patch.object(runner,'rpc') as send,patch.object(runner,'log'):
            result=job.execute()
            self.assertEqual(result['status'],'failed')
            self.assertIn('TS2741 packages/site/src/sample.test.ts:33:5',result['summary'])
            self.assertNotIn('noise',str(result))
            self.assertEqual(len(result['diagnostics']),1)
            self.assertIn("Property 'edge'",result['diagnostics'][0])
            self.assertNotIn('Property',result['summary'])
            wire=send.call_args.kwargs['input']
            self.assertEqual(result,json.loads(wire))
            runner.replay_result(job.j,job.folder)
            self.assertEqual(json.loads(send.call_args.kwargs['input']),result)

    def test_redacted_and_bounded(self):
        path=self.root/'checks.log'
        path.write_text('--- typecheck ---\nerror TS5000: API_TOKEN=hidden-value\n'
                        'src/code.ts:1:2 - error TS3000: https://secret.invalid/?param=private\n'
                        'Authorization: Bearer secret\n'+''.join('src/a.ts(%s,4): error TS2345: wrong type\n'%i for i in range(50)))
        rows=reports.extract(path,'typecheck')
        self.assertEqual(len(rows),reports.MAX_ROWS)
        self.assertTrue(reports.valid(rows))
        self.assertNotIn('hidden-value',str(rows))
        self.assertNotIn('private',str(rows))
        self.assertNotIn('Bearer',str(rows))
        self.assertFalse(reports.valid(['bad\nline']))
        self.assertFalse(reports.valid(['x'*1001]))
        self.assertFalse(reports.valid(['\x1b[31mFAIL']))

    def test_index_after_noisy_excerpts_and_early_alert(self):
        path=self.root/'checks.log'
        path.write_text('--- lint ---\nFAIL ignore.test.ts > old\n--- unit ---\n'
                        '> x@ test /tmp/project/packages/app\n'
                        +''.join('AssertionError '+str(i)+'\n' for i in range(55))
                        +''.join(' FAIL  src/file.test.ts > suite > test '+str(i)+'\n' for i in range(38))
                        +'FAIL src/file.test.ts > KEY_TOKEN=hidden-value\n',encoding='utf8')
        lines=reports.prepend(reports.extract(path,'unit'),'Failure while running')
        self.assertTrue(reports.valid(lines))
        self.assertNotIn('hidden-value',str(lines))
        self.assertNotIn('ignore.test',str(lines))
        self.assertEqual(len(reports.for_peer(lines,{})),24)
        self.assertEqual(reports.for_peer(lines,{'testIndex':True}),lines)
        j=dict(self.job,status='failed',finished=int(runner.time.time()))
        reports.store(self.root,j,lines)
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            for page in range(1,5):reports.display(self.root,j,['--tests',str(page)])
        actual=[r for r in out.getvalue().splitlines() if r.startswith('| ')]
        self.assertEqual(actual[:-1],['| packages/app/src/file.test.ts > suite > test '+str(i) for i in range(38)])
        self.assertIn('omitted',actual[-1])
        self.assertIn(' --tests 4',out.getvalue())
        self.assertNotIn(' --tests 5',out.getvalue())
        with self.assertRaises(SystemExit):reports.display(self.root,j,['--tests','--ts'])

    def test_index_safety_limit_and_reporter_fallback(self):
        path=self.root/'checks.log'
        path.write_text('--- unit ---\n'+''.join('FAIL x.test.ts > suite > case '+str(i)+'\n'
                        for i in range(reports.MAX_TESTS+2)),encoding='utf8')
        lines=reports.extract(path,'unit')
        self.assertEqual(lines[-1],reports.TRUNCATED)
        self.assertTrue(reports.valid(lines))
        path.write_text('--- test ---\n❯ example.test.ts (2 tests | 1 failed)\n × message 4ms\n',encoding='utf8')
        self.assertIn(reports.TEST_ROW+'example.test.ts > message',reports.extract(path,'test'))

    def test_background_probe_single_flight_and_fresh_admission(self):
        import threading
        engine=runner.EngineHealth()
        started,release=threading.Event(),threading.Event()
        def slow():
            started.set()
            release.wait(3)
            return 12
        with patch.object(engine,'probe',side_effect=slow) as probe:
            try:
                engine.refresh()
                self.assertTrue(started.wait(1))
                self.assertTrue(engine.thread.is_alive())
                self.assertFalse(engine.ready())
                engine.refresh(force=True)
                self.assertEqual(probe.call_count,1)
            finally:
                release.set()
                engine.thread.join(4)
        self.assertTrue(engine.ready(admission=True))
        self.assertEqual(engine.cores(),12)
        engine.sample=(runner.time.monotonic()-10,12)
        self.assertTrue(engine.ready())
        with patch.object(engine,'probe',side_effect=subprocess.TimeoutExpired('probe',6)):
            self.assertFalse(engine.ready(admission=True))
        self.assertIsNone(engine.cores())

    def test_probe_checks_context_identity_and_does_not_enumerate_plugins(self):
        import engine_probe
        engine=runner.EngineHealth()
        with patch.object(runner,'get',side_effect=[engine_probe.ENDPOINT,'["docker-desktop","linux",12]']) as calls:
            self.assertEqual(engine.probe(),12)
            self.assertEqual(calls.call_args.args[0][1:4],['-I','-B','-S'])
            self.assertTrue(calls.call_args.args[0][-1].endswith('engine_probe.py'))
            self.assertEqual(calls.call_args.kwargs['timeout'],6)
        for response in ['["other","linux",8]','["docker-desktop","windows",4]',
                         '["docker-desktop","linux",true]','{}']:
            with patch.object(runner,'get',return_value=response),self.assertRaises(ValueError):
                engine.probe()
        with patch.object(runner,'get',return_value='tcp://remote'),self.assertRaises(ValueError):
            runner.EngineHealth().probe()
        with patch.object(runner,'get',return_value='npipe:////./pipe/alternative'), \
             patch.object(runner,'dc',return_value='["docker-desktop","linux",4]'):
            self.assertEqual(runner.EngineHealth().probe(),4)

    def test_listener_pulse_is_not_a_grant_or_capacity_sample(self):
        import local_slots as slots
        monitor=runner.ListenerMonitor()
        path=self.root/('a'*32+'.wait')
        path.write_text('{}')
        now=runner.time.time()
        beat=self.root/'status.json'
        data=dict(pid=os.getpid(),localQueue=True,listenerId=monitor.token,time=int(now-210))
        runner.publish_status(data)
        os.utime(beat,(now-210,now-210))
        monitor.progress-=210
        monitor.operation=('SSH poll',monitor.progress)
        monitor.write()
        self.assertIn('operation=SSH poll',(self.root/'worker.log').read_text())
        self.assertEqual(json.loads(beat.read_text()),data)
        self.assertTrue(slots.recovering(beat,now+1))
        def grant(_):
            self.assertTrue(path.exists())
            path.rename(path.with_suffix('.live'))
        with patch.object(slots.time,'sleep',side_effect=grant) as delay:
            slots.await_grant(path,beat)
            self.assertEqual(delay.call_count,1)
        side=self.root/'listener.json'
        pulse=json.loads(side.read_text())
        for change in [dict(pid=-1),dict(listenerId='old'),dict(time=now-60),
                       dict(dispatchAge=600),dict(dispatchAge=-1)]:
            side.write_text(json.dumps({**pulse,**change}))
            self.assertFalse(slots.recovering(beat,now+1))
        side.write_text('invalid')
        self.assertFalse(slots.recovering(beat,now))
        monitor.progress=runner.time.monotonic()
        monitor.write()
        self.assertIn('Dispatcher recovered',(self.root/'worker.log').read_text())
        runner.publish_status({**data,'time':int(now-605)})
        self.assertFalse(slots.recovering(beat,now+1))

    def test_monitor_survives_a_blocked_dispatcher_and_stops_on_exit(self):
        import threading
        saved=runner.publish_status
        published=threading.Event()
        def observe(pulse,stem='status'):
            saved(pulse,stem)
            if stem=='listener' and pulse['operation']=='SSH poll':
                published.set()
        with patch.object(runner,'publish_status',side_effect=observe):
            with runner.ListenerMonitor() as monitor:
                monitor.phase('SSH poll')
                self.assertTrue(published.wait(8))
                self.assertTrue((self.root/'listener.json').exists())
                self.assertFalse((self.root/'status.json').exists())
        self.assertFalse((self.root/'listener.json').exists())
        self.assertFalse(monitor.thread.is_alive())

    def test_timeout_rechecks_progress_and_has_ceiling(self):
        w=runner.Watch(0,0,10800,12600)
        for t in (10200,10500,10800,11300,11700,12100):
            w.tick(t,t,lambda:0)
        self.assertEqual(w.limit,12600)
        with self.assertRaises(runner.CheckLimit):w.tick(12600,12600,lambda:50)
        w=runner.Watch(0,0,10800,21600)
        w.tick(200,5,lambda:0)
        with self.assertRaises(runner.CheckLimit):w.tick(10800,7,lambda:100)
        w=runner.Watch(0,0,10800,21600)
        w.tick(10300,3,lambda:0)
        w.tick(10800,4,lambda:0)
        with self.assertRaises(runner.CheckLimit):w.tick(11700,4,lambda:100)

    def test_report_lookup_retention_and_paging(self):
        j=dict(self.job,status='failed',finished=int(runner.time.time()))
        rows=['error TS1000: failure '+str(i) for i in range(7)]+['FAIL unrelated']
        reports.store(self.root,j,rows)
        self.assertEqual(reports.fetch(self.root,j),rows)
        for field in ['commit','suite','project','finished','status']:
            self.assertEqual(reports.fetch(self.root,{**j,field:'changed'}),[])
        with self.assertRaises(ValueError):
            reports.fetch(self.root,dict(j,id='../other'))
        out=io.StringIO()
        with contextlib.redirect_stdout(out):
            reports.display(self.root,j,['--ts','2'])
        self.assertIn('failure 6',out.getvalue())
        self.assertNotIn('unrelated',out.getvalue())
        self.assertNotIn('failure 0',out.getvalue())
        with patch.object(reports.time,'time',return_value=j['finished']+reports.RETAIN+10):
            self.assertEqual(reports.fetch(self.root,j),[])
            reports.prune(self.root)
            self.assertFalse(reports.path_for(self.root,j).exists())

    def test_layout_failure_details(self):
        path=self.root/'checks.log'
        path.write_text('--- layout ---\nFAIL submit at 390px: clipped button\n')
        self.assertEqual(reports.extract(path,'layout'),['FAIL submit at 390px: clipped button'])
        self.assertEqual(reports.extract(path,'build'),[])

    def test_estimates(self):
        profile=dict(profile='monorepo')
        self.assertEqual(runner.estimate(profile,'check'),4096)
        self.assertGreaterEqual(runner.estimate(profile,'check',[(3600,True)]),4320)
        self.assertEqual(runner.estimate(profile,'check',[(300,False)]*4),4096)
        self.assertLess(runner.estimate(profile,'check',[(1400,True)]*2),4096)
        self.assertEqual(runner.estimate(dict(profile='npm',jobMiB=2048),'test'),2048)

    def test_completed_failure_teaches_memory_without_becoming_a_pass(self):
        plan=runner.MemoryPlan()
        job=dict(self.job,suite='php')
        folder=self.root/job['id']
        folder.mkdir()
        failed=dict(status='failed',summary='stage=php, seconds=2400, reason=exit_1, passed=600, failed=2')
        receipt=folder/'result.json'
        receipt.write_text(json.dumps(failed))
        with patch.dict(runner.projects,{'demo':{'profile':'fullstack'}}):
            plan.record(dict(job,peak=1072))
            self.assertEqual(plan.predict(job),3072)
            plan.record(dict(job,peak=1000))
            self.assertEqual(plan.predict(job),1536)
            self.assertEqual(json.loads(receipt.read_text()),failed)
            self.assertEqual(json.loads(plan.history(job).read_text())[1],[1000,'tests-failed'])
            receipt.write_text(json.dumps(dict(status='error',summary='stage=php, reason=killed_137')))
            plan.record(dict(job,peak=3000))
            self.assertGreaterEqual(plan.predict(job),3600)
        for summary in ('stage=php, reason=exit_1','stage=unit, reason=fail_fast, failed=3',
                        'stage=unit, reason=exit_1, cleanup=pending, failed=1',
                        'stage=php, reason=exit_1, failed=0','stage=dependencies, reason=exit_1, failed=2',
                        'stage=unit, reason=killed_137, failed=4','stage=php, reason=tool_timeout, failed=1'):
            self.assertIs(runner.sample_outcome(dict(failed,summary=summary)),False)
        self.assertIs(runner.sample_outcome(dict(failed,status='error')),False)
        self.assertEqual(runner.sample_outcome(dict(status='failed',summary='stage=unit, reason=exit_2, failed=1')),'tests-failed')

    def test_priority_aging_and_fit_across_queues(self):
        from local_slots import grant
        plan=runner.MemoryPlan()
        large=self.root/('a'*32+'.wait')
        small=self.root/('b'*32+'.wait')
        large.write_text('{}')
        small.write_text('{}')
        pending=[(100,large,4096),(110,small,1536)]
        now=100+runner.AGE_SECONDS
        self.assertEqual(plan.choose(pending,[],1,1600,now-1)[2],small)
        self.assertEqual(plan.choose(pending,[],1,1600,now)[2],large)
        self.assertFalse(grant(pending[:1],4095))
        self.assertEqual(plan.choose(pending,[],0,1600,now)[2],small)
        self.assertEqual(plan.choose(pending,[],0,4096,now)[2],large)
        small.write_text('{"priority":80}')
        self.assertEqual(plan.choose(pending,[],1,1600,now)[2],small)
        arc=self.root/('e'*16+'.request')
        arc.write_text(json.dumps(dict(self.job,priority=90,host='local',lease='0'*32)))
        with patch.dict(runner.projects,{'demo':{'profile':'monorepo'}}):
            self.assertEqual(plan.choose(pending,[arc],1,5120,now)[2],arc)
            self.assertEqual(plan.choose(pending,[arc],1,1536,now)[2],small)
            plan.offers['dev']=(now,[[95,2048,12]])
            self.assertEqual(plan.choose(pending,[arc],1,5120,now,['dev'])[2],'dev')
            self.assertEqual(plan.choose(pending,[arc],1,5120,now,['dev'],engine_ready=False)[2],small)
            self.assertEqual(plan.choose(pending,[arc],1,5120,now+60,['dev'])[2],arc)
        plan.native=[{},{}]
        self.assertIsNone(plan.choose(pending,[],2,5120,now))
        self.assertIsNone(plan.choose(pending[:1],[],2,4800,now,extra_slot=True))
        self.assertEqual(plan.choose(pending[:1],[],2,5120,now,extra_slot=True)[2],large)
        self.assertIsNone(plan.choose(pending,[],2,1600,now,light_slot=True))
        self.assertEqual(plan.choose(pending,[],2,5120,now,light_slot=True)[2],small)
        self.assertTrue(grant(pending[:1],4096))
        self.assertTrue(small.exists())

    def test_named_shell_container_is_exclusive_and_expires(self):
        import local_slots as slots
        name='my-suite'
        key=slots.container_key('docker run --rm --name my-suite node:24 pnpm test')
        self.assertRegex(key,'^[a-f0-9]{32}$')
        self.assertEqual(slots.container_key('docker exec -i my-suite pnpm test'),key)
        for cmd in ['docker run node:24 pnpm test','docker exec "$id" pnpm test',
                    'docker exec first test && docker exec second test',
                    'docker run --name opscheck-example node pnpm test',
                    'docker --context other exec my-suite pnpm test']:
            self.assertEqual(slots.container_key(cmd),'-')
        with patch.object(runner,'dc',return_value=name+' 1.5GiB / 4GiB\nopscheck-test 1GiB / 3GiB'):
            samples=runner.shell_containers()
        self.assertEqual(samples,{key:1536})
        history=slots.ShellHistory(self.root)
        path=self.root/'one.live'
        info=dict(size='large',container=key)
        job=dict(info=info.copy(),peak=0)
        history.jobs['one']=job
        history._update_containers(samples,slots.time.monotonic())
        self.assertEqual(history.estimate(path,info),4096)
        self.assertEqual(info['vmMiB'],1536)
        job['vm_at']-=9
        history.estimate(path,info)
        self.assertEqual(info['vmMiB'],0)
        history.jobs['two']=dict(info=info.copy(),peak=0)
        history._update_containers(samples,slots.time.monotonic())
        self.assertTrue(job['ambiguous'])
        self.assertEqual(history._vm(job),0)

    def test_shell_profile_scope_hints_and_retention(self):
        import local_slots as slots
        e=dict(cwd='private-project',tool_name='Bash')
        cmd='pnpm vitest run a.test.ts'
        key=slots.fingerprint(e,cmd)
        self.assertRegex(key,'^[a-f0-9]{32}$')
        self.assertEqual(slots.fingerprint(e,'# queue-size: small\n# queue-priority: 91 JOB\n'+cmd),key)
        for changed in (dict(e,cwd='other'),dict(e,tool_name='PowerShell')):
            self.assertNotEqual(slots.fingerprint(changed,cmd),key)
        self.assertNotEqual(slots.fingerprint(e,cmd+' --coverage'),key)
        self.assertEqual(slots.fingerprint(e,'docker exec "$name" '+cmd),'-')
        self.assertRegex(slots.fingerprint(e,'docker exec demo '+cmd),'^[a-f0-9]{32}$')
        self.assertRaises(ValueError,slots.ticket_options,e,'# queue-size: tiny\n'+cmd)
        self.assertEqual(slots.ticket_options(e,'# queue-size: small\n'+cmd)[-2:],[key,'small'])
        h=slots.ShellHistory(self.root)
        ticket=dict(size='large',profile=key)
        def predict(**changes):return slots.forecast(dict(ticket,**changes),h.history)[0]
        self.assertEqual(predict(),4096)
        self.assertEqual(predict(sizeHint='small'),3072)
        self.assertEqual(predict(sizeHint='large'),5120)
        self.assertEqual(predict(profile='-',sizeHint='small'),4096)
        h.learn(key,800,False)
        h.learn(key,820,True)
        self.assertEqual(predict(sizeHint='small'),4096)
        h.learn(key,900,True)
        self.assertEqual(predict(),1536)
        self.assertEqual(predict(sizeHint='small'),1536)
        h.learn(key,4100,False)
        self.assertGreaterEqual(predict(),5125)
        for _ in range(6):h.learn(key,2000,True)
        self.assertEqual(predict(),2560)
        self.assertEqual(len(h.history[key][1]),6)
        self.assertEqual(slots.load_peaks(self.root),h.history)
        src=self.root/'shell-ram.json'
        self.assertNotIn('private-project',src.read_text())
        self.assertNotIn('vitest',src.read_text())
        with patch.object(slots.time,'time',return_value=slots.time.time()+31*86400):
            self.assertEqual(slots.load_peaks(self.root),{})
        src.write_text('[]')
        self.assertEqual(slots.load_peaks(self.root),{})

    @unittest.skipUnless(sys.platform=='win32','Windows private process sampling')
    def test_account_for_orphaned_launcher_children(self):
        import local_slots as slots
        # Use files for synchronization so descendants never wait on inherited
        # console pipes. Each helper times out even if its parent disappears.
        shared="""from pathlib import Path
import subprocess,sys,time
def wait(name):
    until=time.monotonic()+18
    while not Path(name).exists() and time.monotonic()<until:time.sleep(.05)
def launch(src):
    return subprocess.Popen([sys.executable,'-I','-S','-c',src],
        stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW)
"""
        test=shared+"buf=bytearray(64*1048576);Path('ready').touch();wait('done')"
        relay=shared+"launch("+repr(test)+")"
        shell=shared+"p=launch("+repr(shared+"wait('go')")+")\n"+"""Path('waiter').write_text(str(p.pid))
wait('go')
p.wait(timeout=12)
launch("""+repr(relay)+""").wait(timeout=12)
Path('launcher-gone').touch()
wait('done')"""
        def until(name):
            path=self.root/name
            deadline=runner.time.monotonic()+12
            while runner.time.monotonic()<deadline:
                if path.exists() and (name!='waiter' or path.stat().st_size):return path
                runner.time.sleep(.05)
            self.fail('Timed out waiting for '+name)
        with subprocess.Popen([sys.executable,'-I','-S','-c',shell],cwd=self.root,
                              stdin=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW) as child:
            group=None
            try:
                waiter=int(until('waiter').read_text())
                info=dict(size='large',pid=child.pid,birth=slots.birth(child.pid),waiter=waiter,
                          baseline=slots._sample(child.pid)[1],started=slots.birth(waiter))
                group=slots._group(info)
                self.assertIsNotNone(group)
                (self.root/'go').touch()
                until('ready')
                until('launcher-gone')
                info['members']=slots._members(group)
                self.assertGreaterEqual(slots.reservations([info])[0][1],60)
            finally:
                (self.root/'go').touch()
                (self.root/'done').touch()
                try:
                    child.wait(timeout=15)
                    deadline=runner.time.monotonic()+10
                    while group and slots._members(group) and runner.time.monotonic()<deadline:
                        runner.time.sleep(.05)
                finally:
                    if group:slots.api.CloseHandle(group)

    @unittest.skipUnless(sys.platform=='win32','Windows private process sampling')
    def test_real_shell_history_success_and_failure(self):
        import local_slots as slots
        directory=self.root/'slots';directory.mkdir()
        history=slots.ShellHistory(self.root)
        key='e'*32
        path=directory/('f'*32+'.live')
        for code in (1,0,0):
            cmd='import sys; buf=bytearray(70*1048576); print("ready",flush=True); sys.stdin.read(1); sys.exit('+str(code)+')'
            with subprocess.Popen([sys.executable,'-I','-S','-c',cmd],stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW) as child:
                try:
                    self.assertEqual(child.stdout.readline().strip(),b'ready')
                    created=slots.birth(child.pid)
                    info=dict(size='large',pid=child.pid,birth=created,baseline=0,profile=key,started=created,waiter=0)
                    path.write_text(json.dumps(info))
                    history.watch(path)
                    for _ in range(3):history._sample_jobs()
                    self.assertGreater(history.jobs[path.stem]['peak'],63)
                finally:child.communicate(b'x',timeout=10)
            history._sample_jobs()
            self.assertFalse(history.jobs)
            self.assertEqual(history.history[key][1][-1][1],code==0)
        self.assertEqual(slots.forecast(info,slots.load_peaks(self.root)),(1536,2))
        path.rename(path.with_suffix('.wait'))
        with patch.object(slots,'birth',return_value=created):
            active,waiting=slots.tickets(self.root,runner.time.time(),history)
            self.assertEqual(waiting[0][2],1536)
            self.assertTrue(slots.grant(waiting,1700))
            self.assertEqual(slots.tickets(self.root,runner.time.time(),history)[0][0]['estimateMiB'],1536)

    def test_portable_worker_memory_units_and_profiles(self):
        key='opscheck-'+'6'*14
        self.assertEqual(runner.memory_samples(key+'-js 1.25GB / 2GB\n'+key+'-pg 104.86MB / 512MB'),{key:1292})
        self.assertEqual(runner.estimate({},'run-auto-go',[[900,True],[1000,True]]),1536)
        self.assertEqual(runner.estimate({},'docker-smoke',[[1800,True],[2000,True]]),3072)

    def test_bounded_vitest_cost(self):
        import local_slots as slots
        base='pnpm exec vitest run src/a.test.ts src/b.spec.js --maxWorkers=2'
        self.assertEqual(slots.classify(base),'regular')
        self.assertEqual(slots.classify(base.replace('=2',' 1')),'regular')
        for cmd in (base+' --coverage',base.replace('=2','=3'),base+' && pnpm build',
                    'vitest run --maxWorkers=2',base+' src/other','docker run node '+base,
                    base+' extra.test.ts'*4):
            self.assertEqual(slots.classify(cmd),'large',cmd)

    def test_native_priority_labels_and_reorder(self):
        import local_slots as slots
        for tool in ('Bash','PowerShell'):
            event=dict(tool_name=tool,session_id='private-session',cwd=str(self.root),
                       tool_input={'command':'# queue-priority: 87 PR-45\npnpm test'})
            cmd=slots.hook(event)['hookSpecificOutput']['updatedInput']['command']
            self.assertIn('PR-45',cmd.splitlines()[0])
            self.assertNotIn('private-session',cmd)
            self.assertIn('87',cmd.splitlines()[0])
            event['tool_input']['command']='# queue-priority: 101\nnpm test'
            self.assertEqual(slots.hook(event)['hookSpecificOutput']['permissionDecision'],'deny')
        root=self.root/'slots'
        root.mkdir()
        key='a'*32
        path=root/(key+'.wait')
        path.write_text('{"label":"PR-45","size":"regular","priority":5}')
        stamp=path.stat().st_mtime
        req=self.root/('b'*16+'.request')
        req.write_text(json.dumps(self.job))
        self.assertEqual(runner.queue_rows()[0][2],req.stem)
        with contextlib.redirect_stdout(io.StringIO()):
            runner.reprioritize(key,'100')
            runner.reprioritize(req.stem,'0')
        self.assertEqual(runner.queue_rows()[0][:3],(-100,stamp,key))
        for invalid in ('-1','101','99.5','abc',''):
            self.assertRaises(SystemExit,runner.reprioritize,key,invalid)
        self.assertRaises(SystemExit,runner.reprioritize,'../'+key,'50')
        slots.grant([(stamp,path,3072)],4096)
        self.assertFalse(path.with_suffix('.priority').exists())
        self.assertRaises(SystemExit,runner.reprioritize,key,'50')
        self.assertFalse(path.exists())

    def test_healthy_local_wait_outlives_two_hours_and_dead_waiters_are_removed(self):
        import local_slots as slots
        root=self.root/'slots'
        root.mkdir()
        path=root/('a'*32+'.wait')
        path.write_text(json.dumps(dict(pid=11,birth=100,waiter=22,started=101,size='regular')))
        now=runner.time.time()
        os.utime(path,(now-9000,now-9000))
        beat=self.root/'status.json'
        beat.write_text('{"localQueue":true}')
        with patch.object(slots,'birth',side_effect={11:100,22:101}.get):
            active,pending=slots.tickets(self.root,now)
            self.assertEqual(len(pending),1)
            def grant(_):
                self.assertTrue(slots.grant(pending,3072))
            with patch.object(slots.time,'sleep',side_effect=grant):
                slots.await_grant(path,beat)
        path.with_suffix('.live').rename(path)
        os.utime(beat,(now-200,now-200))
        with self.assertRaisesRegex(SystemExit,'heartbeat lost'):
            slots.await_grant(path,beat)
        with patch.object(slots,'birth',side_effect={11:100}.get):
            self.assertEqual(slots.tickets(self.root,now),([],[]))
        self.assertFalse(path.exists())

    def test_worker_heartbeat_retries_windows_sharing_violation(self):
        original=os.replace
        def once(src,dst):
            if replace.call_count==1:raise PermissionError()
            return original(src,dst)
        with patch.object(runner.os,'replace',side_effect=once) as replace:
            runner.publish_status({'time':12})
        self.assertEqual(json.loads((self.root/'status.json').read_text()),{'time':12})

    def test_lint_learns_only_from_its_own_success(self):
        profile={'profile':'monorepo'}
        samples=[[557,False],[891,True]]
        for history in ([],samples[:1],[None,{},[5],['230',True],[555,'false']]):
            self.assertEqual(runner.estimate(profile,'lint',history),4096)
        self.assertEqual(runner.estimate(profile,'lint',samples),1536)
        self.assertEqual(runner.estimate(profile,'check',samples),4096)
        self.assertEqual(runner.estimate(dict(profile,jobMiB=3072),'lint',samples),3072)
        self.assertGreaterEqual(runner.estimate(profile,'lint',samples+[[3000,False]]),3600)
        self.assertEqual(runner.estimate(profile,'lint',samples+[[300,False]]*6),4096)

    def test_advertised_capacity_matches_final_check(self):
        for running in [[],[(4096,2000)],[(2432,2900),(1536,850)],[(3072,0),(4096,0)]]:
            for host,vm in [(6000,2457),(5103,4800),(13999,14444),(1800,1700),(300,1000)]:
                free=runner.admissible(min(host,vm),running)
                for cost in {128,640,1536,4096,free+1,max(free,1)}:
                    self.assertEqual(cost<=free,runner.fit(host,vm,cost,running)[0])
        plan=runner.MemoryPlan()
        self.assertEqual(plan.capacity(6000,[],unknown=1),runner.admissible(6000,[(4096,0)]))
        plan.wait=dict(at=runner.time.time(),dockerMiB=2000)
        self.assertLess(plan.capacity(6000,[]),1536)
        plan.wait['at']-=45
        self.assertGreater(plan.capacity(6000,[]),4096)

    def test_local_requests_pick_oldest_fit_and_leave_queue_intact(self):
        plan=runner.MemoryPlan()
        paths=[self.root/(str(i)+'.request') for i in range(3)]
        for i,path in enumerate(paths):
            job=dict(self.job,suite='lint' if i else 'check',host='local',lease='0'*32,id=str(i)*16)
            path.write_text(json.dumps(job))
        plan.history(dict(self.job,suite='lint')).write_text('[[891,true]]')
        with patch.dict(runner.projects,{'demo':dict(profile='monorepo')}):
            self.assertEqual(plan.local_candidate(paths,1535),(None,None))
            self.assertEqual(plan.local_candidate(paths,1536)[0],paths[1])
            self.assertEqual(plan.local_candidate(paths,4096)[0],paths[0])
            self.assertTrue(all(path.exists() for path in paths))
            plan.history(dict(self.job,suite='lint')).write_text('null')
            self.assertEqual(plan.local_candidate(paths,1536),(None,None))

    def test_staging_admission(self):
        self.assertFalse(runner.stage_busy())
        path=self.root/'project-previews'/'status.json'
        path.parent.mkdir()
        for state,age,expected in [('building',2,True),('checking',1,True),('ready-preview',2,False),
                                    ('waiting-memory',2,False),('building',140,False)]:
            path.write_text(json.dumps(dict(status=state,at=runner.time.time()-age)))
            self.assertEqual(runner.stage_busy(),expected)

    def test_memory_budget_and_headroom(self):
        # 3000 padded means 2500 expected. Exactly 1024 expected, 524 worst case.
        self.assertTrue(runner.fit(3524,8000,3000,[])[0])
        self.assertFalse(runner.fit(3523,8000,3000,[])[0])
        self.assertFalse(runner.fit(8000,3523,3000,[])[0])
        self.assertFalse(runner.fit(4523,9000,4000,[])[0])
        self.assertFalse(runner.fit(5000,9000,3000,[(3000,200)])[0])
        self.assertTrue(runner.fit(5000,9000,3000,[(3000,2800)])[0])
        self.assertEqual(runner.fit(5000,9000,3000,[(3000,3200)])[2],0)

    def test_combined_usage(self):
        rows='opscheck-aaaaaaaabbbbbb-js 2.5GiB / 5GiB\nopscheck-aaaaaaaabbbbbb-pg 120MiB / 768MiB\nother 200MiB / 1GiB'
        self.assertEqual(runner.memory_samples(rows),{'opscheck-aaaaaaaabbbbbb':2680})

    def test_cleanup_matches_only_own_job_and_rechecks(self):
        j=runner.Job(self.job)
        flag=j.folder/'cleanup.json'
        flag.write_text(json.dumps(dict(name=j.name)))
        (j.folder/'input.tar').touch()
        with patch.object(runner,'dc',side_effect=['other-js','','','','']) as dc:
            self.assertFalse(runner.release_owned(j.folder))
            self.assertTrue(flag.exists())
            self.assertFalse(any('rm' in call.args for call in dc.call_args_list))
        with patch.object(runner.time,'sleep'),patch.object(runner,'dc',side_effect=[j.name+'-js',j.net,'','','','']) as dc:
            self.assertTrue(runner.release_owned(j.folder))
            self.assertFalse(flag.exists())
            self.assertFalse((j.folder/'input.tar').exists())
            self.assertIn('label='+j.label,dc.call_args_list[0].args)
            self.assertEqual(dc.call_args_list[2].args,('rm','-f','-v',j.name+'-js'))
            self.assertEqual(dc.call_args_list[3].args,('network','rm',j.net))

    def test_retry_retains_ownership_until_cleanup_succeeds(self):
        job=runner.Job(self.job)
        flag=job.folder/'cleanup.json'
        flag.write_text(json.dumps(dict(name=job.name)))
        job.out.touch()
        os.utime(job.out,(0,0))
        with patch.object(runner,'release_owned',return_value=False),patch.object(runner,'rpc') as rpc:
            self.assertFalse(runner.prepare_retry(self.job,job.folder))
            rpc.assert_called_once_with(self.job,'_release')
            self.assertTrue(flag.is_file())
        with patch.object(runner,'dc',return_value=''):
            self.assertTrue(runner.prepare_retry(self.job,job.folder))
        archive=next(self.root.glob(self.job['id']+'.partial-*'))
        self.assertFalse((archive/'cleanup.json').exists())
        self.assertTrue((archive/'checks.log').exists())
        runner.housekeeping([])
        self.assertFalse((archive/'checks.log').exists())

    def test_replay_requires_match_and_no_docker(self):
        job=runner.Job(self.job)
        prior=dict(self.job,status='error',summary='stage=unit, reason=time_limit')
        (job.folder/'result.json').write_text(json.dumps(prior))
        with patch.object(runner,'rpc') as rpc,patch.object(runner,'dc') as dc:
            with self.assertRaises(ValueError):
                runner.replay_result(dict(self.job,host='another'),job.folder)
            rpc.assert_not_called()
            self.assertTrue(runner.replay_result(self.job,job.folder))
            dc.assert_not_called()
            self.assertEqual(rpc.call_args.args,(self.job,'_result'))
            self.assertEqual(json.loads(rpc.call_args.kwargs['input']),
                             {k:prior[k] for k in ['commit','status','summary']})

    def test_log_retention(self):
        job=runner.Job(self.job)
        job.out.touch()
        result=job.folder/'result.json'
        result.write_text('{"status":"passed"}')
        os.utime(result,(0,0))
        runner.housekeeping([self.job['id']])
        self.assertTrue(job.out.exists())
        runner.housekeeping([])
        self.assertFalse(job.out.exists())
        self.assertTrue(result.exists())

    def test_scoped_filesystem_flush_only_on_opt_in(self):
        for value in [None, False, 'true', 1]:
            self.assertEqual(runner.unit_command({'scopeTestSync':value},'run-tests'),'run-tests')
        script=runner.unit_command({'scopeTestSync':True},'run-tests')
        self.assertIn('exec /usr/bin/sync -f .',script)
        self.assertIn('exec /usr/bin/sync "$@"',script)
        self.assertTrue(script.endswith('\nrun-tests'))

    def test_timeout_context_is_bounded_and_stage_specific(self):
        x=runner.Job(self.job)
        raw=('--- test ---\nPASS tests/previous.spec.js\n--- unit ---\n'
             '> demo@1 test /tmp/project/modules/util\n'
             'PASS a.spec.js\nPASS b.test.js\nPASS c.spec.ts\n'
             '\x1b[32m\u2713\x1b[0m src/last.test.ts (4 tests) 12ms\n'
             'PASS ../private.spec.ts\nPASS ghp_abcdef.test.js\n'
             'WorkerWait sync request_wait_answer\nWorkerWait private-data hidden\n')
        x.out.write_text(raw,encoding='utf8')
        self.assertEqual(reports.extract(x.out,'unit'),[])
        x.out.write_text(raw+'CheckLimit unit \n',encoding='utf8')
        rows=reports.extract(x.out,'unit')
        self.assertEqual(len(rows),3)
        self.assertIn('sync (request_wait_answer)',rows[1])
        self.assertTrue(rows[2].endswith('modules/util/src/last.test.ts, modules/util/c.spec.ts, modules/util/b.test.js'))
        self.assertTrue(reports.valid(rows))
        self.assertEqual(reports.extract(x.out,'test'),[])

    def test_timeout_snapshots_only_blocked_tasks_before_cleanup(self):
        x=runner.Job(self.job)
        top='PID S COMMAND WCHAN\n100 S sh sleep\n405 D sync request_wait_answer\n406 D sensitive -\n'
        def run(job,a,r):
            job.cmd(job.name+'-js','unit','unused')
        with patch.dict(runner.projects,demo={'profile':'auto'}),patch.object(runner,'grab'), \
             patch('auto_runtime.execute',side_effect=run),patch.object(runner.sp,'Popen') as popen, \
             patch.object(runner.Watch,'tick',side_effect=runner.CheckLimit('idle_timeout',900,960)), \
             patch.object(runner,'dc',return_value=top) as dc,patch.object(x,'clean'), \
             patch.object(runner,'rpc',return_value='saved'):
            proc=popen.return_value
            proc.wait.side_effect=[subprocess.TimeoutExpired('test',10),0]
            proc.poll.return_value=None
            result=x.execute()
            dc.assert_called_once_with('top',x.name+'-js','-eo','pid,state,comm,wchan:48',timeout=5)
            proc.kill.assert_called_once()
            self.assertEqual(result['status'],'error')
            self.assertIn('reason=idle_timeout',result['summary'])
            self.assertIn('sync (request_wait_answer)',result['diagnostics'][1])
            self.assertNotIn('sensitive',str(result['diagnostics']))
        with patch.object(runner,'dc',side_effect=subprocess.TimeoutExpired('top',5)):
            self.assertEqual(runner.blocked_tasks('demo'),[])

    def test_sweep_ignores_new_and_running_jobs(self):
        job=runner.Job(self.job)
        old=runner.Job(dict(self.job,id='1'*16))
        snapshot=tuple(self.root.iterdir())
        new=runner.Job(dict(self.job,id='2'*16))
        for x in (job,old,new):(x.folder/'cleanup.json').touch()
        with patch.object(runner,'release_owned',return_value=True) as release:
            runner.housekeeping([job.j['id']],snapshot)
            release.assert_called_once_with(old.folder)

    def test_native_claude_shared_slots(self):
        import local_slots as slots
        for command in ['pnpm run check','npm test','cd work && pnpm exec vitest run','docker run --rm demo',
                        'docker exec test-db php artisan test','python -m pytest','node --test foo','tsc --noEmit']:
            for shell in ('Bash','PowerShell'):
                data={'command':command,'run_in_background':True}
                output=slots.hook({'tool_name':shell,'tool_input':data})['hookSpecificOutput']
                self.assertNotIn('permissionDecision',output)
                self.assertTrue(output['updatedInput']['command'].endswith('\n'+command))
                self.assertIn('/proc/$BASHPID/winpid' if shell=='Bash' else ' $PID',
                              output['updatedInput']['command'].splitlines()[0])
                self.assertTrue(output['updatedInput']['run_in_background'])
                self.assertIsNone(slots.classify(output['updatedInput']['command']))
        for command in ['git grep "npm test"','rg "vitest" src','docker ps','git status',
                        "cat > note <<'EOF'\npnpm run build\nEOF",'echo npm test']:
            self.assertIsNone(slots.classify(command))
        self.assertEqual(slots.classify('npm run lint && pnpm test'),'large')
        root=self.root/'slots';root.mkdir()
        item=root/('a'*32+'.wait')
        item.write_text(json.dumps(dict(pid=123,birth=23,waiter=456,started=56,size='regular')))
        with patch.object(slots,'birth',side_effect=lambda pid:pid%100):
            active,pending=slots.tickets(self.root,runner.time.time())
            self.assertEqual(active,[])
            self.assertFalse(slots.grant(pending,3071))
            self.assertTrue(slots.grant(pending,3072))
            active,pending=slots.tickets(self.root,runner.time.time())
            self.assertEqual(active,[json.loads(item.with_suffix('.live').read_text())])
            self.assertEqual(pending,[])
            plan=runner.MemoryPlan()
            before=plan.capacity(5200,[])
            plan.native=active
            with patch.object(slots,'_children',side_effect=OSError):
                self.assertLess(plan.capacity(5200,[]),before-2500)
        with patch.object(slots,'birth',return_value=999):
            self.assertEqual(slots.tickets(self.root,runner.time.time()),([],[]))
        self.assertFalse(list(root.iterdir()))

    def test_shell_memory_excludes_unrelated_reused_and_nested_processes(self):
        import local_slots as slots
        mb=1048576
        outer=dict(pid=1,birth=10,waiter=2,started=20,baseline=10*mb,size='regular')
        inner=dict(pid=4,birth=30,waiter=5,started=40,size='light')
        children={1:[2,3,4,6,7,8],4:[5,9],3:[10,11],7:[12]}
        samples={1:(10,14*mb),2:(20,25*mb),3:(25,500*mb),4:(30,50*mb),5:(40,30*mb),
                 6:(15,700*mb),7:(None,None),8:(80,900*mb),9:(44,200*mb),
                 10:(23,100*mb),11:(29,100*mb)}
        with patch.object(slots,'_children',return_value=(children,60)), \
             patch.object(slots,'_sample',side_effect=samples.get):
            self.assertEqual(slots.reservations([outer,inner,outer]),
                             [(3072,604),(1536,200),(3072,0)])
            samples[1]=(11,900*mb)
            self.assertEqual(slots.reservations([inner,outer]),[(1536,200),(3072,0)])
        with patch.object(slots,'_children',side_effect=OSError):
            self.assertEqual(slots.reservations([outer]),[(3072,0)])

    def test_native_ram_only_charges_growth_and_rechecks_before_start(self):
        import local_slots as slots
        plan=runner.MemoryPlan()
        plan.native=[dict(pid=1,birth=10,waiter=2,started=20,size='regular')]
        job=dict(self.job,suite='lint')
        samples={1:(10,None),3:(30,1536*1048576)}
        with patch.object(slots,'_children',return_value=({1:[3]},60)), \
             patch.object(slots,'_sample',side_effect=samples.get), \
             patch.object(plan,'predict',return_value=1536), \
             patch.object(runner,'mem',return_value=4000),patch.object(runner,'dockmem',return_value=6000):
            self.assertLess(runner.admissible(4000,[(3072,0)]),1536)
            self.assertEqual(plan.capacity(4000,[]),runner.admissible(4000,[(3072,1536)]))
            self.assertTrue(plan.can_start(job,[]))
            samples[3]=(30,5000*1048576)
            self.assertEqual(plan.capacity(4000,[]),runner.admissible(4000,[]))
            samples[3]=(None,None)
            self.assertFalse(plan.can_start(job,[]))
            self.assertEqual(plan.wait['growthMiB'],3072)

    @unittest.skipUnless(sys.platform=='win32','Windows private working set')
    def test_windows_child_allocation_and_exit(self):
        import local_slots as slots
        pid=os.getpid()
        ticket=dict(pid=pid,birth=slots.birth(pid),size='light',waiter=0,started=slots.birth(pid))
        def measured():
            return slots.reservations([ticket])[0][1]
        baseline=measured()
        code='import sys; buf=bytearray(32*1048576); print("ready",flush=True); sys.stdin.read(1)'
        with subprocess.Popen([sys.executable,'-I','-S','-c',code],stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(),b'ready')
                if not slots._sample(child.pid)[1]:
                    self.skipTest('Private working set unavailable on this Windows version')
                self.assertGreaterEqual(measured()-baseline,28)
            finally:
                child.communicate(b'x',timeout=15)
        self.assertLessEqual(measured(),baseline+1)

    def test_local_claude_install_merge_and_remove(self):
        import local_slots as slots
        root=self.root/'.claude';root.mkdir()
        path=root/'settings.json'
        original={'model':'preserved','hooks':{'PreToolUse':[{'matcher':'Read','hooks':[]}]}}
        path.write_text(json.dumps(original))
        guide=root/'CLAUDE.md'
        guide.write_bytes(b'Keep this.\r\n')
        slots.configure(self.root,True)
        slots.configure(self.root,True)
        self.assertEqual(guide.read_bytes().count(b'# queue-priority:'),1)
        current=json.loads(path.read_text())
        self.assertEqual(len(current['hooks']['PreToolUse']),2)
        slots.configure(self.root,False)
        self.assertEqual(guide.read_bytes(),b'Keep this.\r\n')
        self.assertEqual(json.loads(path.read_text()),original)

    def test_long_productive_job(self):
        w=runner.Watch(0,20,10800)
        for n in range(1,300):
            self.assertEqual(w.tick(n*30,n,lambda:self.fail('Unnecessary probe')),(n*30,0))
        with self.assertRaises(runner.CheckLimit) as raised:
            w.tick(10800,500,lambda:50)
        self.assertIn('reason=time_limit, limit_s=10800',runner.describe_error(raised.exception))

    def test_requires_sustained_idle_and_silence(self):
        w=runner.Watch(0,0,10800)
        for n in (900,930): w.tick(n,0,lambda:0)
        w.tick(960,0,lambda:None)
        w.tick(990,0,lambda:0)
        w.tick(1020,0,lambda:30)
        w.tick(1050,0,lambda:0)
        w.tick(1080,1,lambda:0)
        for n in (1980,1990,2000,2010):w.tick(n,1,lambda:0)
        with self.assertRaises(runner.CheckLimit) as raised:
            w.tick(2040,1,lambda:0)
        self.assertIn('reason=idle_timeout',runner.describe_error(raised.exception))

    def test_short_errors(self):
        self.assertEqual(runner.describe_error(subprocess.TimeoutExpired('PRIVATE',1800)),
                         'reason=tool_timeout, limit_s=1800')
        self.assertEqual(runner.describe_error(subprocess.CalledProcessError(137,'PRIVATE')),'reason=killed_137')

    def test_timeout_cleans_up_and_reports(self):
        x=runner.Job(self.job)
        def timeout(_):
            x.stage='unit'
            raise runner.CheckLimit('idle_timeout',900,960)
        with patch.dict(runner.projects,demo={'profile':'auto'}),patch.object(runner,'grab'), \
             patch('auto_runtime.execute',side_effect=lambda job,a,r:timeout(a)), \
             patch.object(x,'clean') as clean,patch.object(runner,'rpc') as report:
            result=x.execute()
            clean.assert_called_once()
            self.assertEqual(result['status'],'error')
            self.assertIn('reason=idle_timeout',result['summary'])
            self.assertEqual(json.loads(report.call_args.kwargs['input']),result)

    def test_progress_is_rate_limited_and_small(self):
        x=runner.Job(self.job)
        x.stage='unit'
        with patch.object(runner,'rpc') as rpc,patch.object(runner.time,'monotonic',side_effect=[2,32,93]):
            for n in (10,40,100):x.progress(n,0)
            self.assertEqual(rpc.call_count,2)
            self.assertEqual(rpc.call_args.args[1],'_heartbeat')
            self.assertEqual(json.loads(rpc.call_args.kwargs['input']),dict(stage='unit',elapsed=100,quiet=0))

    def report(self,status):
        (self.root/(self.job['id']+'.json')).write_text(json.dumps(dict(self.job,status=status,
            summary='stage=unit, seconds=2103, reason=time_limit, passed=85, PRIVATE')),
            encoding='utf8')

    def watch(self,session='one'):
        out,err=io.StringIO(),io.StringIO()
        with contextlib.redirect_stdout(out),contextlib.redirect_stderr(err):
            code=notices.watch(session,'PostToolUse',wait=0)
        return code,out.getvalue(),err.getvalue()

    def test_failure_once_only_to_submitter(self):
        notices.track(self.job,'one')
        notices.track(self.job,'one')
        self.report('running')
        self.assertEqual(self.watch(),(0,'',''))
        self.report('error')
        self.assertEqual(self.watch('two'),(0,'',''))
        code,out,note=self.watch()
        self.assertEqual((code,out),(2,''))
        self.assertIn('reason=time_limit',note)
        self.assertIn('local-check logs '+self.job['id'],note)
        self.assertNotIn('PRIVATE',note)
        self.assertLess(len(note),180)
        self.assertEqual(self.watch(),(0,'',''))

    def test_last_success_wakes_once(self):
        with patch.dict(os.environ,CLAUDE_CODE_SESSION_ID='one'):
            notices.track(self.job)
        self.report('passed')
        code,out,note=self.watch()
        self.assertEqual((code,out),(2,''))
        self.assertIn('passed',note)
        self.assertNotIn('PRIVATE',note)
        self.assertEqual(self.watch(),(0,'',''))

    def another(self,early=False):
        self.job=dict(self.job,id='a'*16,commit='d'*40)
        notices.track(self.job,'one',early=early)
        self.report('running')

    def test_group_success_until_all_done(self):
        notices.track(self.job,'one')
        self.report('passed')
        self.another()
        self.assertEqual(self.watch(),(0,'',''))
        self.report('passed')
        code,out,note=self.watch()
        self.assertEqual((code,out),(2,''))
        self.assertEqual(note.count('passed'),2)
        self.assertEqual(self.watch(),(0,'',''))

    def test_early_success_per_job_and_session(self):
        notices.track(self.job,'one',early=True)
        notices.track(self.job,'one')
        notices.track(self.job,'two')
        self.report('passed')
        self.another()
        notices.track(self.job,'two')
        self.assertIn('cccccccc passed',self.watch()[2])
        self.assertEqual(self.watch('two'),(0,'',''))
        self.report('passed')
        self.assertEqual(self.watch()[2].count('passed'),1)
        self.assertEqual(self.watch('two')[2].count('passed'),2)

    def test_change_pending_without_resubmit(self):
        notices.track(self.job,'one')
        self.report('passed')
        key=self.job['id']
        self.another()
        with patch.dict(os.environ,CLAUDE_CODE_SESSION_ID='two'):
            with self.assertRaises(SystemExit):
                notices.configure([key,'wake'])
        with patch.dict(os.environ,CLAUDE_CODE_SESSION_ID='one'),contextlib.redirect_stdout(io.StringIO()):
            notices.configure([key,'wake'])
            notices.configure([key,'batch'])
            self.assertEqual(self.watch(),(0,'',''))
            notices.configure([key,'wake'])
            self.assertIn(key,self.watch()[2])
            self.assertEqual(self.watch(),(0,'',''))

    def test_failure_immediate_followed_by_pass(self):
        notices.track(self.job,'one')
        self.report('failed')
        self.another()
        self.assertIn('failed',self.watch()[2])
        self.report('passed')
        self.assertIn('passed',self.watch()[2])
        self.assertEqual(self.watch(),(0,'',''))

    def test_legacy_subscription_and_passive_cancel(self):
        root=notices.session_dir('one')
        root.mkdir(parents=True)
        legacy=root/self.job['id']
        legacy.write_text(self.job['commit'])
        self.report('running')
        self.assertEqual(self.watch(),(0,'',''))
        self.assertFalse(legacy.exists())
        self.report('cancelled')
        code,out,note=self.watch()
        self.assertEqual((code,note),(0,''))
        self.assertIn('cancelled',json.loads(out)['hookSpecificOutput']['additionalContext'])
        self.assertEqual(self.watch(),(0,'',''))

    def test_reject_different_commit(self):
        notices.track(self.job,'one')
        self.job['commit']='d'*40
        self.report('failed')
        self.assertEqual(self.watch(),(0,'',''))

class PoolTests(unittest.TestCase):
    def setUp(self):
        import worker_pool
        self.w=worker_pool
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base=Path(temp.name)
        self.projects={'demo':{'slug':'examples/project','profile':'npm'}}
        self.job=dict(id='a'*16,project='demo',suite='test',commit='d'*40,status='queued',folder='never-shared')
        self.data=dict(worker='windows-'+'a'*16,slots=2,busy=0,free=4096,state='ready',
                       projects={'demo':dict(slug='examples/project',profile='npm',suites={'test':1024})})

    def poll(self,now=100,**kwargs):
        return self.w.poll(self.base,dict(self.data,**kwargs),self.projects,lambda:[self.job],lambda j:None,now)

    def cached_lock(self,key,used,size=100,scope=None):
        scope=scope or self.w.lock_scope(('demo','examples/project'))
        path=self.base/'node-locks'/scope/key
        path.parent.mkdir(parents=True,exist_ok=True)
        body=b'{' + b' '*(size-67) + b'}'
        path.write_bytes(self.w.hashlib.sha256(body).hexdigest().encode()+b'\n'+body)
        os.utime(path,(used,used))
        return path

    def test_lock_sweep_age_and_poll_interval(self):
        now=2_000_000_000
        old=self.cached_lock('a'*64,now-self.w.LOCK_TTL)
        fresh=self.cached_lock('b'*64,now-self.w.LOCK_TTL+2)
        self.poll(now,state='busy')
        self.assertFalse(old.exists())
        self.poll(now+5,state='busy')
        self.assertTrue(fresh.exists())
        self.poll(now+3600,state='busy')
        self.assertFalse(fresh.parent.exists())

    def test_lock_sweep_pins_only_active_project_and_lease(self):
        now=2_000_000_000
        active=self.cached_lock('a'*64,now-self.w.LOCK_TTL-10)
        same_key=self.cached_lock('a'*64,now-self.w.LOCK_TTL-10,scope='f'*64)
        sibling=self.cached_lock('b'*64,now-self.w.LOCK_TTL-10)
        self.job.update(status='running',nodeLock=active.name,worker=self.data['worker'],
                        lease='1'*32,expires=now-1)
        self.poll(now,state='busy',renew={self.job['id']:self.job['lease']})
        self.assertTrue(active.exists())
        self.assertFalse(same_key.exists())
        self.assertFalse(sibling.exists())
        self.poll(now+3600,state='busy')
        self.assertFalse(active.exists())

    def test_lock_sweep_lru_under_byte_and_count_pressure(self):
        now=2_000_000_000
        active=self.cached_lock('a'*64,now-1000)
        oldest=self.cached_lock('b'*64,now-500)
        newest=self.cached_lock('c'*64,now-100,scope='d'*64)
        self.job.update(status='running',nodeLock=active.name,expires=now+7200)
        with patch.object(self.w,'LOCK_COUNT',2):
            self.poll(now,state='busy')
        self.assertTrue(active.exists() and newest.exists())
        self.assertFalse(oldest.exists())
        with patch.object(self.w,'LOCK_BYTES',99):
            self.poll(now+3600,state='busy')
            self.assertTrue(active.exists())
            self.assertFalse(newest.exists())
            self.job['status']='passed'
            self.poll(now+7200,state='busy')
            self.assertFalse(active.exists())

    def test_lock_sweep_protects_unknown_files_and_fresh_uploads(self):
        now=2_000_000_000
        other=self.cached_lock('a'*64,now-self.w.LOCK_TTL)
        other.write_bytes(b'unrelated data')
        expired=other.with_name('.upload-abc12345')
        fresh=other.with_name('.upload-abc12346')
        for path in (other,expired,fresh,other.with_name('notes.txt')):
            path.touch()
            used=now-60 if path==fresh else now-self.w.LOCK_TTL
            os.utime(path,(used,used))
        self.poll(now,state='busy')
        self.assertFalse(expired.exists())
        self.assertTrue(fresh.exists() and other.exists() and other.with_name('notes.txt').exists())

    def test_lock_sweep_failure_does_not_block_a_claim(self):
        with patch.object(self.w,'prune_node_locks',side_effect=OSError('cache unavailable')):
            self.assertEqual(self.poll()['id'],self.job['id'])

    def test_order_capacity_and_nonidentifying_worker_hints(self):
        low=dict(self.job,priority=5,created=10)
        normal=dict(self.job,id='b'*16,created=20)
        high=dict(self.job,id='c'*16,priority=90,created=30)
        other=dict(self.job,id='d'*16,priority=90,created=31)
        jobs=lambda:[low,normal,other,high]
        result=self.w.poll(self.base,dict(self.data,wantOffers=True,minPriority=95),self.projects,jobs,lambda j:None,100)
        self.assertIsNone(result['ticket'])
        self.assertEqual(result['offers'],[[90,1024,70],[90,1024,69],[50,1024,80],[5,1024,90]])
        result=self.w.poll(self.base,dict(self.data,wantOffers=True,minPriority=90),self.projects,jobs,lambda j:None,100)
        self.assertEqual(result['ticket']['id'],high['id'])
        self.assertEqual(len(result['offers']),3)
        self.assertNotIn('folder',str(result))
        lease=high['lease']
        self.w.poll(self.base,dict(self.data,state='busy',renew={high['id']:lease},minPriority=101),self.projects,jobs,lambda j:None,200)
        self.assertEqual(high['expires'],200+self.w.LEASE)
        self.assertRaises(ValueError,self.poll,minPriority=True)
        self.assertRaises(ValueError,self.poll,minPriority=-1)

    def test_machine_hints_match_lease_and_recent_peaks(self):
        import peer
        plan=runner.MemoryPlan()
        cfg={'demo':dict(slug='examples/project',profile='npm',jobMiB=4096,workerHosts=['dev'])}
        with patch.object(runner,'state',self.base),patch.object(runner,'projects',cfg):
            for platform in ('windows','linux','macos'):
                data=peer.projects_for(runner,'dev',platform,plan)
                record=self.w.validate(dict(self.data,projects=data),cfg)
                for hint,expected in [('small',3072),('normal',4096),('large',5120)]:
                    job=dict(self.job,sizeHint=hint)
                    self.assertEqual(plan.predict(job),expected)
                    self.assertEqual(self.w.permits(record,job),expected)
            data['demo']['sizes']['test']=[128,4096]
            self.assertRaises(ValueError,self.w.validate,dict(self.data,projects=data),cfg)
            self.job['sizeHint']='small'
            plan.history(self.job).write_text('[[1800,true],[1900,true]]')
            data=peer.projects_for(runner,'dev','linux',plan)
            cost=plan.predict(self.job)
            self.assertEqual(cost,2304)
            self.assertIsNone(self.poll(free=cost-1,projects=data,sizeHints=True))
            self.assertEqual(self.poll(free=cost,projects=data,sizeHints=True)['sizeHint'],'small')
            plan.history(self.job).write_text('[[4100,false]]')
            self.assertGreater(plan.predict(self.job),4900)

    def test_remote_hints_update_windows_plan(self):
        import peer
        plan=runner.MemoryPlan()
        with patch.object(runner,'state',self.base),patch.object(runner,'get',return_value='{"offers":[[80,1024,10]],"ticket":null}'):
            self.assertIsNone(peer.poll(runner,'dev','windows','busy',1,2,1024,{},plan=plan))
            self.assertEqual(plan.offers['dev'][1],[[80,1024,10]])
        with patch.object(runner,'state',self.base),patch.object(runner,'get',return_value='{"offers":[[101,1024,0]],"ticket":null}'):
            self.assertRaises(ValueError,peer.poll,runner,'dev','windows','busy',1,2,1024,{},plan=plan)

    def test_poll_and_start_use_matching_suite_estimates(self):
        import peer
        plan=runner.MemoryPlan()
        cfg={'demo':dict(slug='examples/project',profile='monorepo',workerHosts=['dev'])}
        lint=dict(self.job,id='b'*16,suite='lint')
        older=dict(self.job,suite='check')
        with patch.object(runner,'state',self.base),patch.object(runner,'projects',cfg):
            plan.history(lint).write_text('[[557,false],[891,true]]')
            plan.history(older).write_text('[[2000,true],[2010,true]]')
            ad=peer.projects_for(runner,'dev','windows',plan)
            self.assertEqual(ad['demo']['suites']['lint'],1536)
            self.assertEqual(ad['demo']['suites']['check'],plan.predict(older))
            self.assertEqual(ad['demo']['suites']['check'],2432)
            self.assertEqual(peer.projects_for(runner,'dev','linux')['demo']['suites']['lint'],4096)
            data=dict(self.data,free=1536,projects=ad)
            chosen=self.w.poll(self.base,data,cfg,lambda:[older,lint],lambda j:None,100)
            self.assertEqual(chosen['id'],lint['id'])
            self.assertEqual(older['status'],'queued')
            with patch.object(runner,'mem',return_value=2600),patch.object(runner,'dockmem',return_value=2600):
                self.assertTrue(plan.can_start(chosen,[]))
                self.assertFalse(plan.can_start(older,[]))
            self.assertEqual(plan.history(dict(lint,suite='run-rust_'+'a'*24)),
                             plan.history(dict(lint,suite='run-rust_file')))

    def test_fail_fast_requires_capable_peer(self):
        self.job.update(failFast=True)
        self.assertIsNone(self.poll())
        self.assertIsNone(self.poll(failFast=1))
        self.assertTrue(self.poll(failFast=True)['failFast'])

    def test_takeover_only_after_lost_lease(self):
        a=self.poll()
        self.assertNotIn('folder',a)
        b='linux-'+'b'*16
        self.assertIsNone(self.poll(200,worker=b))
        self.assertIsNone(self.poll(290,state='busy',renew={a['id']:a['lease']}))
        self.assertIsNone(self.poll(401,worker=b))
        new=self.poll(591,worker=b)
        self.assertEqual(new['worker'],b)
        self.assertNotEqual(a['lease'],new['lease'])
        self.assertIsNone(self.poll(600,renew={a['id']:a['lease']}))
        self.assertEqual(self.job['expires'],891)

    def test_capacity_and_routes(self):
        for limits in [{'state':'engine'},{'free':500},{'busy':2},{'projects':{}},
                       {'projects':{'demo':dict(slug='other/source',suites={'test':1024})}}]:
            self.assertIsNone(self.poll(**limits))
        self.assertIn('offline',self.w.describe(self.base))
        self.assertRaises(ValueError,self.poll,worker='../file')
        self.job['suite']='docker-auto-'+'f'*24
        self.assertIsNone(self.poll())
        self.data['projects']['demo']['suites']['docker-auto']=4096
        self.assertEqual(self.poll()['suite'],self.job['suite'])

    def test_runtime_exact_file(self):
        self.job['suite']='run-rust_'+'f'*24
        self.data['projects']['demo']['suites']['run-rust']=2048
        self.assertIsNone(self.poll())
        self.data['projects']['demo']['suites']['run-rust_file']=2048
        self.assertEqual(self.poll()['suite'],self.job['suite'])
        self.assertIn('run-rust_file',self.w.runtimes(self.base,'demo'))
        self.assertEqual(self.w.runtimes(self.base,'other'),[])

    def test_spooled_result_recovers_without_execution(self):
        import peer
        folder=self.base/self.job['id']
        folder.mkdir()
        request=dict(self.job,host='machine',lease='c'*32)
        result=dict(status='passed',commit=request['commit'],summary='stage=test')
        peer.persist(folder,request,result)
        with patch.object(runner,'state',self.base),patch.dict(runner.projects,self.projects),patch.object(
                runner,'rpc',side_effect=[OSError(),'saved']) as rpc,patch.object(runner,'dc') as dc:
            peer.flush(runner,['other'],[])
            peer.flush(runner,['machine'],[request['id']])
            rpc.assert_not_called()
            peer.flush(runner,['machine'],[])
            self.assertTrue((folder/'report.pending').exists())
            peer.flush(runner,['machine'],[])
            self.assertFalse((folder/'report.pending').exists())
            self.assertEqual(json.loads(rpc.call_args.kwargs['input']),result)
            dc.assert_not_called()

    def test_additional_counts(self):
        import docker_jobs as dj
        for tool,good,bad in [
            ('mocha','  3 passing (50ms)','  3 passing (50ms)\n  2 pending'),
            ('jest','Tests: 3 passed, 3 total','Tests: 1 skipped, 3 passed, 4 total'),
            ('python3','Ran 3 tests in 0.01s\n\nOK\n','Ran 3 tests in 0.1s\nOK (skipped=2)')]:
            self.assertEqual(dj.extra_count(good,tool),3)
            self.assertFalse(dj.extra_count(bad,tool))

    def test_runtime_matching(self):
        import runtime_jobs as rt
        import hashlib,tarfile,shlex
        target='checks/one file.rs'
        key=hashlib.sha256(target.encode()).hexdigest()[:24]
        cfg={'runtimes':{'rust':{'image':'sha256:'+'a'*64,'argv':['driver','{file}']}}}
        archive=self.base/'probe.tar'
        with tarfile.open(archive,'w') as tf:tf.addfile(tarfile.TarInfo(target))
        self.assertEqual(shlex.split(rt.resolve(archive,'run-rust_'+key,cfg)[1]),['driver','./'+target])
        for invalid in ['run-rust','run-rust_'+'c'*24,'run-rust;bad']:
            self.assertRaises(ValueError,rt.resolve,archive,invalid,cfg)
        self.assertRaises(ValueError,rt.check,dict(image='floating:latest',argv=['driver']))

    def test_inbox_replay_ack_and_handover(self):
        checkout=self.base/'project'
        (checkout/'.git').mkdir(parents=True)
        other=self.base/'unrelated'
        (other/'.git').mkdir(parents=True)
        job=dict(self.job,folder=str(checkout),status='running')
        path=self.base/(job['id']+'.json')
        path.write_text(json.dumps(job))
        with patch.object(notices,'BASE',self.base):
            notices.track(job,'original',early=True)
            self.assertRaises(SystemExit,notices.inbox,'original',[job['id']],True)
            job.update(status='passed')
            path.write_text(json.dumps(job))
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(notices.watch('original','Stop',wait=0),2)
                self.assertEqual(notices.watch('original','Stop',wait=0),0)
            self.assertTrue(notices.inbox('original'))
            new=notices.session_dir('next').name
            with patch.object(notices,'live_sessions',return_value={new,notices.session_dir('original').name}):
                notices.handover('next',checkout)
                self.assertFalse(notices.inbox('next'))
            with patch.object(notices,'live_sessions',return_value={new}):
                notices.handover('next',other)
                self.assertFalse(notices.inbox('next'))
                notices.handover('next',checkout)
                self.assertFalse(notices.inbox('original'))
                self.assertIn('wake',notices.inbox('next')[0])
                output=io.StringIO()
                with contextlib.redirect_stdout(output):notices.review('next','SessionStart',checkout)
                self.assertIn(job['id'],output.getvalue())
                notices.inbox('next',[job['id']],True)
                self.assertFalse(notices.inbox('next'))
                self.assertTrue(path.is_file())


if __name__=='__main__':
    unittest.main()
