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
# The relay's queue.py is Linux-only. Prime the executor's standard-library
# queue import before the standalone test script can shadow it.
with patch.object(sys, 'path', [p for p in sys.path if Path(p).resolve() != here]):
    from concurrent.futures import ThreadPoolExecutor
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


def mock_environment(**overrides):
    # Restoring patch.dict(os.environ) can delete empty Windows variables
    # from the native environment, breaking later Git subprocesses.
    return patch.object(os,'environ',dict(os.environ,**overrides))


@unittest.skipUnless(os.name=='nt','Windows listener launch')
class ListenerLaunchTests(unittest.TestCase):
    def test_concurrent_tickets_wake_one_detached_listener(self):
        import local_slots as slots, shutil, time
        # Exercise the real wait-width and PowerShell launcher in an isolated
        # installation. The stub owns the real lock and can grant only here.
        stub=r"""
from pathlib import Path
import json, os, sys, time, local_slots as slots
assert sys.argv[1]=='serve' and sys.argv[3:]==['--on-demand']
state=slots.STATE
os.chdir(state.parent.parent.parent)
with (state/'launches').open('a') as log:print(os.getpid(),file=log)
with (state/slots.DISPATCH_LOCK).open('a+b') as lock:
    assert slots._try_lock(lock)
    data=dict(launchId=sys.argv[2],pid=os.getpid(),localQueue=True,taskParallelism=2,time=time.time())
    tmp=state/'startup.tmp'
    tmp.write_text(json.dumps(data))
    tmp.replace(state/'status.json')
    for _ in range(600):
        for path in (state/'slots').glob('*.wait'):
            # Match the real dispatcher's retry on a transient sharing violation.
            slots.grant([(0,path,1)],1)
        if (state/'finish').exists():break
        time.sleep(.05)
(state/'finished').touch()
"""
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()/'offline worker'
            state=root/'state'
            state.mkdir(parents=True)
            for name in ('Worker.ps1','local_slots.py'):
                shutil.copyfile(Path(runner.__file__).with_name(name),root/name)
            for name in ('hosts.json','projects.json'):(root/name).write_text('{}')
            (root/'runner.py').write_text(stub)
            # Simulate a crash immediately after a fresh heartbeat, even
            # with a currently valid PID. A PID or timestamp alone can lie.
            (state/'status.json').write_text(json.dumps(dict(pid=os.getpid(),localQueue=True,time=time.time())))
            def ticket(_):
                return subprocess.run([sys.executable,'-I','-B','-S',str(root/'local_slots.py'),
                    'wait-width','light',str(os.getpid())],capture_output=True,text=True,timeout=65)
            try:
                with ThreadPoolExecutor(3) as pool:
                    results=list(pool.map(ticket,range(3)))
                for result in results:
                    self.assertEqual(result.returncode,0,result.stderr)
                    self.assertEqual(result.stdout.strip(),'2')
                self.assertEqual(len((state/'launches').read_text().splitlines()),1)
                self.assertEqual(len(list((state/'slots').glob('*.live'))),3)
            finally:
                (state/'finish').touch()
                if (state/'launches').exists():
                    for _ in range(100):
                        if (state/'finished').exists():break
                        time.sleep(.05)
                    self.assertTrue((state/'finished').exists())

    def test_detached_start_and_reload_outlive_powershell(self):
        import shutil, time
        # Run the real launcher against a short-lived stand-in. No access to
        # the installation's queue or services, even if a check fails.
        stub=r"""
import ctypes, json, os, sys, time
from pathlib import Path
if sys.argv[1]=='status': sys.exit(0)
root=Path(__file__).resolve().parent
assert Path.cwd()==root and sys.argv[1]=='serve'
state=root/'state'
kernel=ctypes.WinDLL('kernel32',use_last_error=True)
in_job=ctypes.c_int()
assert kernel.IsProcessInJob(ctypes.c_void_p(-1),None,ctypes.byref(in_job))
snapshot=dict(pid=os.getpid(),launchId=sys.argv[2],previous=sys.argv[3:],
              active=[],draining=[],canReload=True,console=bool(kernel.GetConsoleWindow()),
              inJob=bool(in_job.value),home=str(Path.home()))
os.chdir(root.parent.parent)
tmp=state/'status.tmp'
tmp.write_text(json.dumps(snapshot))
tmp.replace(state/'status.json')
for _ in range(600):
    if (root/'ping').is_file():
        (root/'pong').touch()
        break
    time.sleep(.05)
"""
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()/"worker with spaces"
            root.mkdir()
            script=root/'Worker.ps1'
            shutil.copyfile(Path(runner.__file__).with_name(script.name),script)
            (root/'runner.py').write_text(stub)
            previous=[]
            for action in ('Start','Reload'):
                with self.subTest(action=action):
                    run=subprocess.run(['pwsh.exe','-NoProfile','-NonInteractive','-File',
                        str(script),action,'-ListenerOnly'],capture_output=True,text=True,timeout=55)
                    self.assertEqual(run.returncode,0,run.stdout+run.stderr)
                    data=json.loads((root/'state/status.json').read_bytes())
                    self.assertEqual(data['previous'],previous)
                    self.assertNotIn(data['launchId'],previous)
                    previous=[data['launchId']]
                    self.assertIn('Started detached worker '+str(data['pid']),run.stdout)
                    self.assertEqual(Path(data['home']),Path.home())
                    self.assertFalse(data['inJob'] or data['console'])
                    # Answer a request that was issued only after the caller exited.
                    (root/'ping').touch()
                    for _ in range(100):
                        if (root/'pong').exists():break
                        time.sleep(.05)
                    self.assertTrue((root/'pong').exists())
                    (root/'ping').unlink()
                    (root/'pong').unlink()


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

    @unittest.skipUnless(os.name=='nt','Windows process locks')
    def test_live_lock_manual_stop_and_failed_recovery(self):
        import local_slots as slots
        with patch.object(slots,'ROOT',self.root),patch.object(slots,'STATE',self.root), \
                patch.object(slots,'_launch_listener',side_effect=OSError()) as launch:
            for name in ('hosts.json','projects.json','Worker.ps1','runner.py'):(self.root/name).touch()
            with (self.root/slots.DISPATCH_LOCK).open('a+b') as held:
                self.assertTrue(slots._try_lock(held))
                self.assertFalse(slots.ensure_listener())
            stop=self.root/slots.STOP_MARKER
            stop.touch()
            with self.assertRaisesRegex(slots.ListenerUnavailable,'intentionally'):slots.ensure_listener()
            launch.assert_not_called()
            stop.unlink()
            with self.assertRaisesRegex(slots.ListenerUnavailable,'verify or start'):slots.ensure_listener()
            with self.assertRaisesRegex(slots.ListenerUnavailable,'already attempted'):slots.ensure_listener()
            launch.assert_called_once()

    @unittest.skipUnless(os.name=='nt','Windows managed submission')
    def test_managed_request_is_durable_before_wake_failure(self):
        import local_slots as slots
        request=dict(self.job,host='local',priority=50)
        path=self.root/(request['id']+'.request')
        def wake():
            self.assertEqual(json.loads(path.read_bytes()),request)
            raise slots.ListenerUnavailable('unavailable')
        with patch.object(slots,'ensure_listener',side_effect=wake) as launch, \
                contextlib.redirect_stdout(io.StringIO()) as out,contextlib.redirect_stderr(io.StringIO()) as err:
            runner.submit_local(request)
        launch.assert_called_once()
        self.assertIn(request['id'],out.getvalue())
        self.assertIn('Do not resubmit',err.getvalue())
        self.assertEqual(list(self.root.glob('*.request')),[path])

    def test_managed_duplicate_before_per_source_limit(self):
        with contextlib.ExitStack() as stack:
            if os.name=='nt':stack.enter_context(patch.object(runner.local_slots,'ensure_listener'))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            for i in range(4):
                runner.submit_local(dict(self.job,host='local',priority=50,id='%016x'%i,commit='%040x'%i))
            runner.submit_local(dict(self.job,host='local',priority=80,id='a'*16,commit='0'*40))
            self.assertEqual(len(list(self.root.glob('*.request'))),4)
            with self.assertRaisesRegex(SystemExit,'Not queued'):
                runner.submit_local(dict(self.job,host='local',priority=50))

    def test_waiting_ticket_rechecks_listener_without_resubmitting(self):
        import local_slots as slots
        path=self.root/('b'*32+'.wait')
        path.touch()
        beat=self.root/'status.json'
        beat.write_text('{"localQueue":true}')
        def restart():
            self.assertTrue(path.exists())
            if wake.call_count==2:path.rename(path.with_suffix('.live'))
            return wake.call_count==2
        wake=unittest.mock.Mock(side_effect=restart)
        clock=[10]
        def tick(_):
            clock[0]+=16
            self.assertLess(clock[0],50)
        with patch.object(slots.time,'monotonic',side_effect=lambda:clock[0]),patch.object(slots.time,'sleep',side_effect=tick):
            slots.await_grant(path,beat,restore=wake)
        self.assertEqual(wake.call_count,2)
        self.assertTrue(path.with_suffix('.live').exists())

    def test_inner_limits_follow_demand_and_do_not_multiply(self):
        import local_slots as slots
        limits=runner.parallelism
        self.assertEqual(limits(12,.3,6000,1,0,3,runner.FAST),(2,6))
        self.assertEqual(limits(12,.3,6000,1,12,3,runner.FAST),(1,3))
        self.assertEqual(limits(12,.95,6000,1,0,3,runner.FAST),(1,2))
        self.assertEqual(limits(2,None,0,2,0,3,runner.FAST),(1,1))
        self.assertEqual(limits(12,.2,8000,1,0,3,runner.CAUTIOUS)[0],1)
        self.assertEqual(slots.cpu_mask(0b110011,0,2),3)
        self.assertEqual(slots.cpu_mask(0b110011,1,2),48)
        self.assertEqual(slots.cpu_mask(1,3,5),1)
        job=runner.Job(self.job)
        item=dict(self.job,limitMiB=4096)
        active={item['id']:item}
        commands=[]
        def run(name,phase,line):
            commands.append((phase,line))
            if phase=='typecheck':runner.tune_jobs([job],active,1)
        with patch.dict(runner.projects,demo=dict(profile='monorepo')),patch.object(job,'cmd',side_effect=run):
            runner.tune_jobs([job],active,2)
            job.node(None,ready=('primary','pnpm'))
            self.assertIn('--workspace-concurrency=2',dict(commands)['typecheck'])
            self.assertIn('--workspace-concurrency=1',dict(commands)['unit'])
            self.assertIn('--maxWorkers=1',dict(commands)['unit'])
            item['limitMiB']=2048
            runner.tune_jobs([job],active,2)
            self.assertEqual(job.parallelism,1)
            item.update(limitMiB=4096,suite='layout')
            runner.tune_jobs([job],active,2)
            self.assertEqual(job.parallelism,1)

    def test_stage_environment_counts_only_one_layer(self):
        job=runner.Job(self.job)
        job.parallelism=2
        with patch.object(runner.sp,'Popen') as call:
            call.return_value.wait.return_value=0
            for line,width in [('pnpm test',2),('pnpm exec turbo run build --concurrency=2',1)]:
                job.cmd('primary','build',line)
                argv=call.call_args.args[0]
                self.assertIn('TURBO_CONCURRENCY='+str(width),argv)
                self.assertEqual(argv[-1],line)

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
        job=dict(self.job,suite='php',readings=3)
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

    def test_adaptive_spacing_and_capacity(self):
        ctl=runner.Admission(runner.BALANCED)
        ctl.started(0)
        self.assertEqual(ctl.budget(1,.15,0,3,8192),8192)
        self.assertEqual(ctl.budget(1,.15,1,3,8192),0)
        self.assertEqual(ctl.reason,'start spacing')
        self.assertEqual(ctl.budget(3,.21,1,3,4096),4096)
        self.assertEqual(ctl.delay,2)
        self.assertEqual(ctl.budget(4,.22,2,3,4608),4352)
        self.assertEqual(ctl.budget(5,.95,2,3,4096),0)
        self.assertEqual(ctl.budget(6,.12,3,3,8192),0)
        self.assertEqual(ctl.budget(7,.12,2,3,240),0)
        self.assertEqual(ctl.budget(8,.12,1,1,12000),0)
        self.assertEqual(ctl.budget(9,.12,0,3,0),0)
        ctl.budget(30,.76,1,3,8192)
        self.assertEqual(ctl.budget(33,.76,2,3,8192),runner.LIGHT_MIB)
        self.assertEqual(ctl.delay,6)
        ctl.budget(60,.93,1,3,8192)
        self.assertEqual(ctl.budget(63,.95,1,3,8192),0)
        self.assertEqual(ctl.ceiling,1)
        self.assertEqual(ctl.delay,12)
        ctl.budget(90,.2,1,3,8192)
        self.assertEqual(ctl.budget(93,.2,1,3,8192),8192)
        self.assertEqual(ctl.ceiling,3)

    def test_auto_slot_ceiling_and_shrinking_demand(self):
        self.assertIsNone(runner.slot_limit())
        self.assertIsNone(runner.slot_limit('auto'))
        self.assertEqual(runner.slot_limit(4),4)
        self.assertEqual(runner.slot_limit(99),99)
        for invalid in [0,-1,True,'eight',None]:
            self.assertEqual(runner.slot_limit(invalid),1)
        gate=runner.Admission()
        plan=runner.MemoryPlan()
        plan.offers={'dev':(10,[[50,2304,5],[50,3072,4],[50,4096,2]])}
        gate.budget(10,.25,3,6,12000)
        def target(now,busy,free,limit=6,cpu=.25):
            budget=gate.budget(now,cpu,busy,limit,free,12)
            choice=plan.choose([],[],busy,budget,now,['dev'])
            return gate.target(busy,budget,plan,choice)
        self.assertEqual(target(13,3,2303),3)
        self.assertEqual(target(14,3,2304),4)
        self.assertEqual(target(15,3,5376),5)
        self.assertEqual(target(16,3,12000),6)
        self.assertEqual(target(17,3,12000,4),4)
        gate.started(17)
        self.assertEqual(target(18,3,12000),3)
        self.assertEqual(target(21,4,7000),6)
        self.assertEqual(target(24,5,7000,3),5)
        self.assertEqual(gate.reason,'all slots occupied')
        self.assertEqual(target(25,4,10000,cpu=.99),4)
        self.assertEqual(gate.reason,'CPU spike')
        self.assertEqual(target(41,4,10000),4)
        self.assertEqual(gate.reason,'waiting for CPU samples')

    def test_no_fixed_cpu_cap_or_hidden_executor_queue(self):
        import threading
        gate=runner.Admission()
        plan=runner.MemoryPlan()
        plan.offers={'dev':(10,[[50,800,20]]*10)}
        for busy in (6,12,17):
            gate.budget(10,.25,busy,None,6400,12)
            free=gate.budget(13,.25,busy,None,6400,12)
            choice=plan.choose([],[],busy,free,13,['dev'])
            self.assertEqual(gate.target(busy,free,plan,choice),busy+8)
        self.assertEqual(gate.budget(15,.3,8,8,8000,12),0)
        self.assertEqual(gate.budget(18,.98,8,None,8000,12),0)
        self.assertEqual(gate.budget(20,.3,8,None,0,12),0)
        self.assertEqual(runner.parallelism(12,.2,4000,14,1,None,runner.FAST),(1,1))
        barrier=threading.Barrier(8,timeout=4)
        with runner.job_executor() as pool:
            tasks=[pool.submit(barrier.wait) for i in range(8)]
            self.assertEqual(sorted(task.result() for task in tasks),list(range(8)))

    def test_backfill_expands_above_three_without_replacing_blockers(self):
        plan=runner.MemoryPlan()
        plan.offers={'dev':(100,[[60,5120,1200],[50,2304,40]])}
        def choose(ids,now,free=3000):
            plan.running([dict(id=i,estimate=3072,peak=100,used=100) for i in ids],0)
            return plan.choose([],[],len(ids),free,now,['dev'])[3]
        self.assertEqual(choose('abc',100),2304)
        plan.admitted()
        self.assertEqual(choose('abcd',105),5120)
        self.assertEqual(choose('abde',116),5120)
        self.assertEqual(choose('abcd',117),2304)
        plan.admitted()
        self.assertEqual(choose('abcde',135,5200),5120)

    def test_live_admission_modes_bound_third_slot(self):
        with patch.object(runner,'state',self.root),patch('builtins.print'):
            self.assertEqual(runner.scheduling(),runner.FAST)
            for policy in runner.MODES.values():
                runner.set_mode([policy.name])
                self.assertEqual(runner.scheduling(),policy)
                gate=runner.Admission(policy)
                gate.budget(0,.78,2,3,4000)
                budget=gate.budget(4,.78,2,3,4000)
                self.assertEqual(budget,{'throughput':4000,'balanced':2304,'conservative':0}[policy.name])
                self.assertEqual(gate.budget(5,.3,3,3,8000),0)
                running=[(3000,1800)]
                free=runner.admissible(6000,running,policy)
                self.assertTrue(runner.fit(6000,6000,free,running,policy)[0])
                self.assertFalse(runner.fit(6000,6000,free+1,running,policy)[0])
            self.assertRaises(SystemExit,runner.set_mode,['off'])
            (self.root/'scheduling-mode').write_text('broken')
            self.assertEqual(runner.scheduling(),runner.CAUTIOUS)

    def test_cap_requires_current_single_container(self):
        name='opscheck-'+'c'*14
        plan=runner.MemoryPlan()
        item=dict(estimate=5120,peak=0,name=name,suite='test')
        self.assertEqual(runner.memory_reading('1GiB / 1.5GB'),(1024,1431))
        self.assertEqual(runner.memory_reading('1GiB / 500MiB'),(1024,0))
        self.assertEqual(runner.memory_reading('1GiB / unknown'),(1024,0))
        with patch.object(runner,'dc',return_value=name+'-js 1GiB / 2GiB') as stats:
            plan.refresh([item],True)
            self.assertEqual(plan.running([item],0),[(2048,1024)])
            item['observedAt']-=16
            self.assertEqual(plan.running([item],0),[(5120,0)])
            item['suite']='docker-example'
            plan.refresh([item],True)
            self.assertEqual(plan.running([item],0),[(5120,1024)])
            item['suite']='test'
            stats.return_value+='\n'+name+'-pg 256MiB / 1GiB'
            plan.refresh([item],True)
            self.assertEqual(plan.running([item],0),[(5120,1280)])
            stats.return_value=''
            plan.refresh([item],True)
            self.assertEqual(plan.running([item],0),[(5120,0)])

    def test_named_vm_and_quiet_shell_release_third_slot(self):
        import local_slots as slots
        plan=runner.MemoryPlan()
        vm=dict(pid=1,birth=10,started=20,container='test',sizeHint='large',
                vmMiB=1600,vmLimitMiB=4096,rootSeen=True)
        shell=dict(pid=2,birth=11,started=22,inherited=True,rootSeen=True)
        plan.native=[vm,shell]
        with patch.object(slots,'reservations',return_value=[(5120,1640),(4096,0)]), \
                patch.object(runner.time,'monotonic') as clock:
            for t in range(0,31,5):
                clock.return_value=vm['vmAt']=t
                free=plan.capacity(5650,[])
                if t==0:self.assertEqual(plan.native_samples[0],(4264,1640))
            self.assertGreaterEqual(free,3072)
            self.assertEqual(plan.quiet,1)
            clock.return_value=40
            self.assertEqual(plan.running([],0)[0],(5120,40))
            row={'sizeHint':'large'}
            for t in range(0,21,5):need=runner.projected(row,5120,1200,t)
            self.assertLess(need,4096)
            self.assertEqual(runner.projected(row,5120,2200,21),5120)

    def test_child_pinned_across_launcher_exit_and_pid_reuse(self):
        import local_slots as slots
        h=slots.ShellHistory(self.root)
        info=dict(pid=11,birth=10,started=20,waiter=12,size='regular')
        h.jobs['one']=dict(info=info,peak=0,handle=None,count=0)
        tree={11:[15],15:[18]}
        procs={11:(10,0),15:(21,0),18:(28,512*1048576)}
        with patch.object(slots,'_children',return_value=(tree,100)), \
                patch.object(slots,'_sample',side_effect=procs.get),patch.object(slots,'_finished',return_value=None):
            h._sample_jobs()
            tree.clear()
            procs[15]=(None,None)
            h._sample_jobs()
            self.assertEqual(info['identities'],{18:28})
            ticket=dict(info)
            h.estimate(self.root/'one.live',ticket)
            self.assertEqual(slots.reservations([ticket]),[(3072,512)])
            procs[18]=(35,900*1048576)
            h._sample_jobs()
            self.assertEqual(info['identities'],{})
            self.assertEqual(h.jobs['one']['peak'],512)

    def test_plateau_keeps_growth_and_resets_on_pressure(self):
        row={}
        for t in [0,6,12]:
            self.assertEqual(runner.projected(row,4096,500,t),4096)
        self.assertEqual(runner.projected(row,4096,520,24),1844)
        self.assertEqual(runner.projected(row,4096,1300,25),4096)
        self.assertEqual(runner.projected(row,4096,5100,26),5100)
        for info,used,valid in [({},0,True),({},420,False),({'sizeHint':'large'},900,False)]:
            for t in range(0,60,5):
                self.assertEqual(runner.projected(info,4096,used,t,valid),4096)
        row={}
        for t in range(0,30,5):runner.projected(row,4096,600,t)
        self.assertEqual(runner.projected(row,4096,600,42),4096)

    def test_small_measured_work_does_not_reset_at_quiet_shell_boundary(self):
        row={}
        for t in range(18):
            cost=runner.projected(row,4096,85 if t%2 else 164,t)
        self.assertEqual(cost,1844)
        self.assertEqual(runner.projected(row,4096,0,18),4096)
        self.assertEqual(runner.projected(row,4096,100,19),4096)
        for t in range(20,50):
            self.assertEqual(runner.projected(row,4096,85,t,False),4096)

    def test_memory_recovers_after_sustained_samples_only(self):
        for mode,seconds in [(runner.FAST,6),(runner.BALANCED,10),(runner.CAUTIOUS,15)]:
            row={}
            def measure(t,free):
                return runner.quiet_growth(row,4096,0,t,free,mode)
            for t in range(31):measure(t,8500)
            self.assertEqual(measure(31,2500),(4096,0))
            for t in range(32,32+seconds):
                self.assertEqual(measure(t,8500),(4096,0))
            cost,missing=measure(32+seconds,8500)
            self.assertLess(cost,4096)
            self.assertEqual(missing,0)
            self.assertEqual(measure(32+seconds,2500),(4096,0))
            self.assertEqual(measure(60+seconds,8500),(4096,0))
        # No recovery on two isolated high readings after a long low.
        row={}
        for t in (0,6,12,18,24,30,36,42):
            cost,_=runner.quiet_growth(row,4096,0,t,2400 if t==30 else 8000)
        self.assertEqual(cost,4096)
        self.assertLess(runner.quiet_growth(row,4096,0,48,8000)[0],4096)

    def test_running_job_releases_transient_peak_without_losing_history(self):
        row={}
        for t in range(19):runner.projected(row,4096,512,t)
        self.assertEqual(runner.projected(row,4096,2700,19),4096)
        for t in range(20,26):
            self.assertGreaterEqual(runner.projected(row,4096,512,t),2700)
        self.assertEqual(runner.projected(row,4096,512,26),1844)
        self.assertEqual(row['highWater'],2700)
        self.assertEqual(runner.projected(row,4096,1800,27),4096)

    def test_quiet_inherited_shell_counts_growth_without_claiming_memory(self):
        import local_slots as slots
        plan=runner.MemoryPlan(runner.BALANCED)
        plan.native=[dict(pid=i,birth=10,started=30,rootSeen=True,inherited=True,sampled=True)
                     for i in (1,2)]
        with patch.object(slots,'reservations',return_value=[(3072,0),(4096,0)]), \
                patch.object(runner.time,'monotonic') as clock:
            for clock.return_value in range(0,30,5):
                self.assertEqual(plan.capacity(6380,[]),0)
            clock.return_value=30
            available=plan.capacity(6540,[])
            self.assertEqual(available,runner.admissible(6380,[(1152,0),(1536,0)]))
            self.assertGreaterEqual(available,runner.LIGHT_MIB+256)
            self.assertEqual((plan.resumed,plan.partial,plan.quiet),(2,2,2))
            clock.return_value=32
            self.assertEqual(plan.capacity(5400,[]),0)
            self.assertEqual(plan.quiet,0)
            clock.return_value=35
            plan.native[0]['rootSeen']=False
            plan.native[1]['seenPeak']=3900
            self.assertEqual(plan.capacity(6580,[]),0)
            self.assertEqual(plan.quiet,0)
        for row in ({'sizeHint':'large'},{}):
            for t in range(40):
                cost,_=runner.quiet_growth(row,4096,256,t,6500)
                self.assertEqual(cost,4096)

    def test_restart_snapshot_uses_ticket_identity_and_rejects_reused_pids(self):
        import local_slots as slots
        directory=self.root/'slots'
        directory.mkdir()
        key='f'*32
        path=directory/(key+'.live')
        info=dict(pid=9,birth=10,started=20,waiter=11,identities={15:40,16:50})
        path.touch()
        old=slots.ShellHistory(self.root)
        old._save(key,dict(info=info,peak=870),final=True)
        fresh=slots.ShellHistory(self.root)
        updated=dict(info)
        with patch.object(slots,'birth',side_effect=lambda p:40 if p==15 else 80):
            self.assertEqual(fresh._restore(path,updated),870)
            self.assertEqual(updated['members'],[15])
            self.assertEqual(fresh._restore(path,dict(info,birth=12)),0)
        with patch.object(slots,'_children',return_value=({9:[]},100)), \
                patch.object(slots,'_sample',side_effect={9:(10,50),15:(70,1024*1024*300)}.get):
            self.assertEqual(slots.reservations([dict(updated,size='regular')]),[(3072,0)])

    @unittest.skipUnless(sys.platform=='win32','Windows listener handover')
    def test_listener_handover_resumes_live_process_without_learning_partial_run(self):
        import local_slots as slots
        directory=self.root/'slots'
        directory.mkdir()
        key='a'*32
        path=directory/(key+'.live')
        cmd='import sys; data=bytearray(72*1048576); print("ready",flush=True); sys.stdin.read(1)'
        with subprocess.Popen([sys.executable,'-I','-S','-c',cmd],stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW) as child:
            try:
                self.assertEqual(child.stdout.readline().strip(),b'ready')
                created=slots.birth(child.pid)
                info=dict(size='regular',pid=child.pid,birth=created,baseline=0,profile=key,started=created,waiter=0)
                path.write_text(json.dumps(info))
                with slots.ShellHistory(self.root) as h:
                    h._sample_jobs()
                    self.assertGreaterEqual(h.jobs[key]['peak'],60)
                self.assertIsNone(child.poll())
                self.assertTrue(path.with_suffix('.sample').exists())
                h=slots.ShellHistory(self.root)
                h.resume()
                self.assertTrue(h.jobs[key]['inherited'])
                self.assertGreaterEqual(h.jobs[key]['peak'],60)
                child.stdin.write(b'x')
                child.stdin.flush()
                child.wait(timeout=10)
                h._sample_jobs()
                self.assertFalse(h.jobs)
                self.assertFalse(h.history)
                self.assertFalse(path.with_suffix('.sample').exists())
            finally:
                if child.poll() is None:child.stdin.close()

    @unittest.skipUnless(sys.platform=='win32','Windows process groups')
    def test_planned_reload_keeps_groups_and_rejects_busy_listener(self):
        import local_slots as slots
        import time
        old='c'*32
        ticket='d'*32
        status=self.root/'status.json'
        marker=self.root/('reload-'+old)
        folder=self.root/'slots'
        folder.mkdir()
        cmd='import time,sys,pathlib; p=pathlib.Path(sys.argv[1]); print("ready",flush=True)\nfor _ in range(200):\n if p.exists(): break\n time.sleep(.05)'
        with contextlib.ExitStack() as stack:
            def start(path):
                child=stack.enter_context(subprocess.Popen([sys.executable,'-I','-S','-c',cmd,str(path)],
                    stdout=subprocess.PIPE,creationflags=subprocess.CREATE_NO_WINDOW))
                stack.callback(child.terminate)
                self.assertEqual(child.stdout.readline().strip(),b'ready')
                return child.pid
            owner=start(marker)
            process=start(self.root/'done')
            row=dict(pid=owner,time=time.time(),active=['busy'],launchId=old,canReload=True)
            status.write_text(json.dumps(row))
            with self.assertRaises(RuntimeError):slots.handover(self.root,old,stack)
            self.assertFalse(marker.exists())
            status.write_text(json.dumps(dict(row,active=[])))
            with self.assertRaises(RuntimeError):slots.handover(self.root,'a'*32,stack)
            self.assertFalse(marker.exists())
            info=dict(pid=process,birth=slots.birth(process))
            (folder/(ticket+'.live')).write_text(json.dumps(info))
            group=slots.w.HANDLE(slots.api.CreateJobObjectW(None,slots._group_name(ticket)))
            self.assertTrue(group)
            with contextlib.ExitStack() as held:
                try:
                    handle=slots.w.HANDLE(slots.api.OpenProcess(0x1101,False,process))
                    try:self.assertTrue(slots.api.AssignProcessToJobObject(group,handle))
                    finally:slots.api.CloseHandle(handle)
                    slots.handover(self.root,old,held)
                finally:slots.api.CloseHandle(group)
                reopened=slots._reopen_group(info,ticket)
                self.assertTrue(reopened)
                stack.callback(slots.api.CloseHandle,reopened)
            self.assertIn(process,slots._members(reopened))

    def test_native_forecast_recovers_at_phase_change_and_exit(self):
        import local_slots as slots
        plan=runner.MemoryPlan()
        info=dict(pid=11,birth=12,started=20,sampled=True)
        plan.native=[info]
        with patch.object(slots,'reservations',return_value=[(4096,512)]) as readings, \
                patch.object(runner.time,'monotonic',side_effect=[0,6,12,18,24,26,29,30]):
            for _ in range(5):result=plan.running([],0)
            self.assertEqual(result,[(1844,512)])
            readings.return_value=[(4096,1200)]
            self.assertEqual(plan.running([],0),[(4096,1200)])
            plan.native=[]
            self.assertFalse(plan.running([],0))
            plan.native=[dict(info,birth=99)]
            self.assertEqual(plan.running([],0),[(4096,1200)])

    def test_throughput_third_slot_waits_for_observations_and_preserves_priority(self):
        for mode in runner.MODES.values():
            plan=runner.MemoryPlan(mode)
            plan.offers={'dev':(100,[[50,4096,900],[50,3072,700]])}
            def choose(ids,now,free=3873):
                plan.running([dict(id=i,estimate=4096,used=100,peak=100) for i in ids],0)
                return plan.choose([],[],len(ids),free,now,['dev'])[3]
            self.assertEqual(choose(['original'],100),3072)
            plan.admitted()
            self.assertEqual(choose(['original','second'],110),4096)
            self.assertTrue(plan.backfill_blocked)
            self.assertEqual(choose(['original','second'],115,4096),4096)
            self.assertFalse(plan.backfill)
            self.assertEqual(choose(['second','other'],117),4096)
            self.assertEqual(choose(['original','second'],118),3072 if mode==runner.FAST else 4096)
            if mode==runner.FAST:
                self.assertTrue(plan.backfill)
                self.assertFalse(plan.backfill_blocked)
                plan.admitted()
                self.assertEqual(choose(['second','third'],120),4096)

    def test_refill_only_when_the_same_blockers_remain(self):
        plan=runner.MemoryPlan()
        plan.offers={'dev':(100,[[50,5120,900],[50,2304,25]])}
        def choose(ids,now,free=3000):
            plan.running([dict(id=i,estimate=4096,used=100,peak=100) for i in ids],0)
            return plan.choose([],[],len(ids),free,now,['dev'])[3]
        self.assertEqual(choose(['slow'],100),2304)
        plan.admitted()
        self.assertEqual(choose(['slow','extra'],105),5120)
        self.assertEqual(choose(['slow'],110),2304)
        plan.admitted()
        self.assertEqual(choose(['extra'],115),5120)
        self.assertEqual(choose(['extra'],120,5400),5120)
        self.assertFalse(plan.backfill)

    def test_overdue_turn_blocks_new_work_until_it_can_start(self):
        plan=runner.MemoryPlan()
        hosts=['a','b']
        path=self.root/('a'*32+'.wait')
        path.write_text('{"priority":100}')
        pending=[(4999,path,768)]
        plan.offers={'a':(5000,[[80,4608,3000],[80,2432,30]]),'b':(5000,[[95,768,60]])}
        short=plan.choose(pending,[],3,2800,5000,hosts)
        self.assertEqual(short,plan.reserved)
        self.assertEqual(short[2:4],('a',4608))
        self.assertEqual(plan.poll_floor('a',short,2800),101)
        self.assertEqual(plan.poll_floor('b',short,2800),101)
        self.assertFalse(plan.backfill)
        eligible=plan.choose(pending,[],1,4800,5001,hosts)
        self.assertEqual(plan.poll_floor('a',eligible,4800),80)
        self.assertEqual(plan.poll_floor('b',eligible,4800),101)
        # An impossible request cannot stop a completely idle worker.
        self.assertEqual(plan.choose(pending,[],0,2800,5002,hosts)[2],path)
        self.assertIsNone(plan.reserved)
        # An older local shell gets the same protection as an SSH check.
        self.assertEqual(plan.choose([(1,path,4096)],[],1,2000,5003,hosts)[2],path)
        self.assertEqual(plan.local_waiting,1)
        self.assertEqual(plan.poll_floor('a',plan.reserved,2000),101)

    def test_typecheck_estimates_keep_complete_peak_after_short_failure(self):
        cfg={'profile':'monorepo'}
        samples=[[1934,True],[1002,False]]
        self.assertEqual(runner.estimate(cfg,'typecheck',samples),3072)
        self.assertEqual(runner.estimate(cfg,'typecheck',samples[:1]),3072)
        self.assertEqual(runner.estimate(cfg,'typecheck',samples[1:]),4096)
        self.assertEqual(runner.estimate(dict(cfg,jobMiB=4096),'typecheck',samples),3072)
        self.assertEqual(runner.estimate(cfg,'typecheck',samples+[[3975,True]]),4864)
        self.assertGreaterEqual(runner.estimate(cfg,'typecheck',samples+[[3400,False]]),4080)
        self.assertEqual(runner.estimate(cfg,'check',samples),4096)

    def test_cross_host_backfill_keeps_oldest_priority(self):
        plan=runner.MemoryPlan()
        hosts=['one','two']
        plan.offers={'one':(100,[[50,5120,900]]),'two':(100,[[50,3072,30]])}
        self.assertEqual(plan.choose([],[],1,4007,100,hosts)[2],'two')
        self.assertEqual(plan.backfill_budget,3072)
        plan.admitted()
        self.assertEqual(plan.choose([],[],1,4007,115,hosts)[2],'one')
        self.assertEqual(plan.choose([],[],1,5200,120,hosts)[2],'one')
        self.assertFalse(plan.backfill)
        plan.admitted()
        self.assertEqual(plan.backfill_after,0)

    def test_aliases_and_legacy_ram_history(self):
        plan=runner.MemoryPlan()
        cfg=dict(profile='monorepo',slug='example/code',jobMiB=4096)
        with patch.dict(runner.projects,{'demo':cfg,'linked':cfg,'other':dict(cfg,slug='example/other'),
                                         'special':dict(cfg,jobMiB=2048)}):
            j=dict(self.job,project='demo',suite='test')
            plan.history(j,legacy=True).write_text('[[515,true],[529,true]]')
            self.assertEqual(plan.predict(j),2048)
            plan.history(j).write_text('[[1100,true],[1200,true]]')
            alias=dict(j,project='linked')
            self.assertEqual(plan.history(j),plan.history(alias))
            self.assertEqual(plan.predict(alias),2048)
            for alt in (dict(j,project='other'),dict(j,project='special'),dict(j,suite='check')):
                self.assertNotEqual(plan.history(j),plan.history(alt))

    def test_linked_worktree_workload_fingerprints(self):
        import local_slots as slots
        main=self.root/'main'
        linked=self.root/'linked checkout'
        (main/'.git/worktrees/linked').mkdir(parents=True)
        linked.mkdir()
        (linked/'.git').write_text('gitdir: '+str(main/'.git/worktrees/linked')+'\n')
        event=dict(cwd=str(main),tool_name='Bash')
        command='pnpm --filter app exec vitest run src/a.test.ts --maxWorkers=2'
        key=slots.fingerprint(event,command)
        similar=command.replace('a.test.ts','b.test.ts')+' --reporter=dot 2>&1 | tail -n 20'
        self.assertEqual(slots.fingerprint(dict(event,cwd=str(linked)),similar),key)
        self.assertEqual(slots.fingerprint(event,'cd "'+str(linked)+'" && '+similar),key)
        self.assertEqual(slots.fingerprint(event,'timeout 300 '+command+' > /tmp/build-log 2>&1'),key)
        for other in (command+' --coverage',command.replace('app','library'),command.replace('=2','=4'),
                      command.replace('src/','integration/'),command+' src/b.test.ts',command+' && pnpm build'):
            self.assertNotEqual(slots.fingerprint(event,other),key)
        (linked/'.git').write_text('gitdir: /not/a/worktree\n')
        self.assertNotEqual(slots.fingerprint(dict(event,cwd=str(linked)),similar),key)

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
        self.assertEqual(plan.choose(pending,[],1,1600,now)[2],small)
        self.assertTrue(plan.backfill)
        # A failed admission cannot consume the only bypass.
        self.assertEqual(plan.choose(pending,[],1,1600,now)[2],small)
        plan.admitted()
        self.assertEqual(plan.choose(pending,[],1,1600,now)[2],large)
        self.assertEqual(plan.choose(pending,[],2,1600,now+100)[2],large)
        self.assertEqual(plan.choose(pending,[],1,1600,now+100)[2],small)
        self.assertEqual(plan.choose(pending,[],1,4096,now+101)[2],large)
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
        gate=runner.Admission()
        gate.budget(0,.3,2,3,5120)
        self.assertEqual(plan.choose(pending[:1],[],2,gate.budget(3,.4,2,3,5120),now)[2],large)
        self.assertEqual(plan.choose(pending,[],2,gate.budget(4,.4,2,3,2048),now)[2],small)
        self.assertTrue(grant(pending[:1],4096))
        self.assertTrue(small.exists())

    def test_lookup_only_for_verified_local_docker_children(self):
        import local_slots as slots
        key=slots.container_key('docker run --name sandbox node npm test')
        for argv in (['run','--rm','--memory','4g','--name=sandbox','node','npm','test'],
                     ['--context','desktop-linux','exec','-w','/tmp','sandbox','npm','test']):
            self.assertEqual(slots.docker_target(argv),key)
        for argv in (['run','node','--name','sandbox'],['--context','remote','exec','sandbox','test'],
                     ['run','--name','one','--name','two','img'],['run','--name','opscheck-owned','node'],
                     ['run','--name','sandbox'],['exec','--unknown','sandbox','test']):
            self.assertIsNone(slots.docker_target(argv))
        h=slots.ShellHistory(self.root)
        info=dict(size='large',clients={(9,22):True})
        job=dict(info=info,peak=0)
        h.jobs['one']=job
        with patch.object(slots,'live_target',return_value=key) as read:
            h._discover()
            h._discover()
            read.assert_called_once_with((9,22))
            h._update_containers({key:(440,2048)},slots.time.monotonic())
            meta=dict(size='large')
            h.estimate(self.root/'one.live',meta)
            self.assertEqual((meta['container'],meta['vmMiB']),(key,440))
            info['clients']={(9,33):True}
            self.assertEqual(h._vm(job),0)
            h._discover()
            read.assert_called_with((9,33))
            info['clients']={(9,33):True,(10,41):True}
            h._discover()
            self.assertNotIn('container',info)
            self.assertEqual(read.call_count,2)

    def test_live_coverage_is_separate_from_historical_completeness(self):
        import local_slots as slots
        plan=runner.MemoryPlan()
        first=dict(pid=1,birth=10,started=20,inherited=True,groupVerified=True,rootSeen=True,sampled=True)
        vm=dict(pid=2,birth=11,started=21,rootSeen=True,external=True,container='key',
                vmAt=20,vmMiB=640,vmLimitMiB=1536)
        plan.native=[first,vm]
        with patch.object(slots,'reservations',return_value=[(3072,720),(4096,660)]), \
                patch.object(runner.time,'monotonic',return_value=21):
            self.assertEqual(plan.running([],0),[(3072,720),(1684,660)])
            self.assertEqual((plan.resumed,plan.partial),(1,0))
            self.assertEqual([row['source'] for row in plan.native_readings],['processes','processes+container'])
            self.assertEqual(plan.native_readings[1]['growthMiB'],1024)
            first['groupVerified']=False
            vm['vmAt']=12
            self.assertEqual(plan.running([],0)[1],(4096,20))
            self.assertEqual(plan.partial,2)
            self.assertEqual(plan.native_readings[1]['containerMiB'],0)

    def test_related_targets_keep_exact_history_private_and_preferred(self):
        import local_slots as slots
        main=self.root/'code'
        (main/'.git').mkdir(parents=True)
        event=dict(tool_name='Bash',cwd=str(main))
        a='pnpm --filter app exec vitest run src/one/a.test.ts --maxWorkers=2'
        b=a.replace('one/a','two/b')
        family=slots.family_key(event,a)
        self.assertRegex(family,'^[a-f0-9]{32}$')
        self.assertEqual(slots.family_key(event,'# queue-size: small\n'+b),family)
        self.assertNotEqual(slots.fingerprint(event,a),slots.fingerprint(event,b))
        self.assertIn(family,slots.hook(dict(event,tool_input=dict(command=b)))['hookSpecificOutput']['updatedInput']['command'])
        for other in [a+' --coverage',a.replace('app','lib'),a+' src/more.test.ts',
                      a.replace('=2','=4'),a.replace('src/','other/src/'),a+' && pnpm build']:
            self.assertNotEqual(slots.family_key(event,other),family)
        self.assertEqual(slots.family_key(event,'pnpm test'),'-')
        alt=self.root/'other'
        (alt/'.git').mkdir(parents=True)
        self.assertNotEqual(slots.family_key(dict(event,cwd=str(alt)),a),family)
        h=slots.ShellHistory(self.root)
        ticket=dict(size='large',profile=slots.fingerprint(event,b),family=family)
        h.learn(slots.fingerprint(event,a),600,True,family)
        self.assertEqual(slots.forecast(ticket,h.history),(3072,0))
        h.learn(slots.fingerprint(event,a),620,True,family)
        self.assertEqual(slots.forecast(ticket,slots.load_peaks(self.root)),(2048,0))
        # A bad exit may raise an estimate, never qualify for a discount.
        h.learn(ticket['profile'],4100,False,family)
        self.assertGreaterEqual(slots.forecast(ticket,h.history)[0],5125)
        self.assertNotIn('vitest',(self.root/'shell-ram.json').read_text())
        self.assertEqual(slots.forecast(ticket,{family:[0,[[150,False]]]}),(4096,0))

    def test_logged_workloads_share_peaks_without_merging_unrelated_commands(self):
        import local_slots as slots
        (self.root/'.git').mkdir()
        event=dict(tool_name='Bash',cwd=str(self.root))
        command='pnpm check'
        wrapped='cd -- . && pnpm check > /tmp/log.42 2>&1; rc=$?; tail -20 /tmp/log.42; echo "exit $rc"; exit $rc'
        key=slots.fingerprint(event,command)
        self.assertEqual(slots.fingerprint(event,wrapped),key)
        for other in [wrapped.replace('tail','pnpm build; tail'),command+' --prod',command+' && pnpm test']:
            self.assertNotEqual(slots.fingerprint(event,other),key)
        test='vitest run src/demo.test.ts --maxWorkers=2'
        self.assertEqual(slots.fingerprint(event,test),slots.fingerprint(event,
                         'set -o pipefail; timeout 300 node_modules/.bin/'+test.replace('=2',' 2')+' 2>&1 | tail -5'))
        self.assertNotEqual(slots.fingerprint(event,test),slots.fingerprint(event,test+' --coverage'))

    def test_disposable_limits_are_literal_and_scoped(self):
        import local_slots as slots
        event=dict(tool_name='Bash',cwd=str(self.root))
        cmd='docker run --rm --memory 3g --name task-A image:1 pnpm check'
        key=slots.fingerprint(event,cmd)
        self.assertRegex(key,'^[a-f0-9]{32}$')
        for other in [cmd.replace('task-A','task-B'),cmd.replace('--name task-A ','')]:
            self.assertEqual(slots.fingerprint(event,other),key)
        self.assertNotEqual(slots.fingerprint(event,cmd.replace('image:1','image:2')),key)
        self.assertNotEqual(slots.fingerprint(event,cmd+' --coverage'),key)
        self.assertEqual(slots.disposable(cmd)[1],3072)
        self.assertEqual(slots.disposable('docker run --rm image run --memory 1g')[1],0)
        for other in [cmd+' && pnpm test',cmd+'; npm run build',cmd.replace('3g','$SIZE'),
                      cmd.replace('--rm','--rm -m 1g'),cmd.replace('run','--context remote run')]:
            self.assertIsNone(slots.disposable(other),other)
        ticket=dict(profile=key,size='large',dockerLimitMiB=3072)
        self.assertEqual(slots.forecast(ticket,{}),(3328,0))
        self.assertEqual(slots.forecast(dict(ticket,dockerLimitMiB=0),{}),(4096,0))
        output=slots.hook(dict(event,tool_input=dict(command=cmd)))['hookSpecificOutput']
        self.assertRegex(output['updatedInput']['command'],r'--cleanup=[a-f0-9]{32}-c ')
        self.assertIn(' - 3072 "$__cw_pid"',output['updatedInput']['command'])
        self.assertTrue(output['updatedInput']['command'].endswith(cmd.removeprefix('docker run ')))

    def test_quoted_docker_workloads_and_builds(self):
        import local_slots as slots
        e=dict(tool_name='Bash',cwd=str(self.root))
        cmd="cd /tmp && docker run --rm --memory 1g --entrypoint sh image -c 'x=$(node -v); echo $x | head'"
        self.assertEqual(slots.docker_scope(cmd,'Bash')[0],'wrapped')
        self.assertEqual(slots.docker_scope(cmd,'Bash')[1][1],1024)
        self.assertEqual(slots.docker_scope(cmd,'PowerShell'),('compound',None))
        for body in [cmd+'; docker image ls | grep test', 'wc -l f; cat f | head -1; '+cmd]:
            self.assertEqual(slots.docker_scope(body,'Bash')[0],'wrapped')
        for body in [cmd+'; pnpm build',cmd+' && docker run --rm demo',
                     cmd.replace('1g','$LIMIT'),cmd+'; git status',cmd+'; echo "$HOME"']:
            self.assertEqual(slots.docker_scope(body,'Bash'),('compound',None))
        for body in ['docker build --memory 1g -f File . 2>&1 | tail -5',
                     'docker build -t demo - < Dockerfile | tail -2']:
            tagged='# queue-size: small\n'+body
            key=slots.fingerprint(e,tagged)
            self.assertRegex(key,'^[a-f0-9]{32}$')
            self.assertEqual(key,slots.fingerprint(e,body))
            self.assertNotEqual(key,slots.fingerprint(e,body+' --no-cache'))
            self.assertNotEqual(key,slots.fingerprint(dict(e,cwd='elsewhere'),body))
            out=slots.hook(dict(e,tool_input=dict(command=tagged)))['hookSpecificOutput']
            prefix=out['updatedInput']['command'].splitlines()[0]
            self.assertIn(' - build "$__cw_pid"',prefix)
            self.assertNotIn('Dockerfile',prefix)
            info=dict(size='large',profile=key,dockerScope='build',sizeHint='small')
            self.assertEqual(slots.forecast(info,{key:[0,[[160,True]]*3]}),(3072,0))
        group='docker run -d --name db --memory 1g image && docker run --rm --memory 3g tool; docker rm -f db'
        self.assertEqual(slots.docker_scope(group,'Bash'),('compound',None))
        self.assertRegex(slots.fingerprint(e,group),'^[a-f0-9]{32}$')
        self.assertRegex(slots.fingerprint(e,'pnpm test file.docker.test.ts'),'^[a-f0-9]{32}$')
        self.assertEqual(slots.fingerprint(e,'docker --context remote run --rm image'),'-')

    def test_anonymous_peak_requires_continuous_exclusive_measurements(self):
        import local_slots as slots
        history=slots.ShellHistory(self.root)
        owner=(123,456)
        for change in ('steady','gap','replacement','ambiguous','short'):
            key='a'*32
            info=dict(pid=123,started=1,profile=key,clients={owner:True},external=True,
                      dockerLimitMiB=2048,container='demo')
            job=dict(info=info,group=None,handle=1,peak=0,count=0,discovered=True,lookup=owner)
            history.jobs={key:job}
            def measured(tickets,observe):
                tickets[0]['external']=True
                return [(2048,10)]
            with patch.object(slots,'reservations',side_effect=measured), \
                 patch.object(slots,'_finished',return_value=True),patch.object(slots,'_close_job'), \
                 patch.object(slots.time,'monotonic',return_value=18),patch.object(history,'learn') as learn:
                job['dockerSince']=0
                for t in ([6,12] if change=='short' else [4,8,12,16]):
                    cid='b' if change=='replacement' and t==12 else 'a'
                    if change=='gap' and t in (8,12):continue
                    history._update_containers({'demo':(700,2048,cid*64)},t)
                job['ambiguous']=change=='ambiguous'
                history._sample_jobs()
                self.assertEqual(learn.called,change=='steady',change)

    def test_repeated_peaks_expire_and_reset_on_genuine_growth(self):
        for step in (1,6):
            row={}
            for t in range(0,91,step):
                cost=runner.projected(row,5120,1100 if t in (24,54,90) else 280,t)
                if t in (24,54):self.assertEqual(cost,5120)
            self.assertTrue(1100<=cost<3000)
            self.assertIn('steadySince',row)
            self.assertEqual(runner.projected(row,5120,2050,91),5120)
            self.assertNotIn('steadySince',row)
            for t in range(92,231,step):runner.projected(row,5120,280,t)
            self.assertEqual(runner.projected(row,5120,1100,232),5120)
            self.assertLessEqual(len(row['plateau']),122)

    def test_gradual_sharing_and_confirmed_ram_recovery(self):
        self.assertEqual(runner.growth_share(1280,15),0)
        self.assertTrue(0<runner.growth_share(1280,20)<runner.growth_share(1280,25)<1024)
        self.assertEqual(runner.growth_share(1280,30),1024)
        self.assertEqual(runner.growth_share(128,70),0)
        plan=runner.MemoryPlan()
        gate=runner.Admission()
        gate.budget(57,.3,2,None,3000)
        gate.budget(60,.3,2,None,3000)
        plan.lendable=1024
        with patch.object(runner.time,'monotonic',return_value=60):
            plan.room=[(48,7200),(52,3900),(60,7200)]
            self.assertEqual(plan.flexible(3000,gate),3000)
            plan.room=[(48,7200),(52,3900),(53,7200),(56,7150),(60,7100)]
            self.assertGreater(plan.flexible(3000,gate),3000)
            plan.room[-1]=(60,4000)
            self.assertEqual(plan.flexible(3000,gate),3000)

    def test_managed_keys_follow_only_the_selected_suite_across_workers(self):
        import peer
        plan=runner.MemoryPlan()
        cfg=dict(profile='monorepo',slug='sample/repository',workerHosts=['worker'],
                 runtimes={'python':dict(argv=['python','{file}'])})
        with patch.dict(runner.projects,{'demo':cfg}):
            prior=plan.history(self.job,all_settings=True)
            prior.write_text('[[490,true],[505,true],[510,true]]')
            self.assertEqual(plan.predict(self.job),1024)
            plan.history(self.job).write_text(prior.read_text())
            other=dict(self.job,suite='run-python_file')
            exact=plan.history(other)
            cfg['runtimes']['other']=dict(argv=['tool'])
            cfg['layout']=dict(script='ui')
            self.assertEqual(exact,plan.history(other))
            self.assertEqual(plan.predict(self.job),1024)
            for kind in ('windows','linux'):
                data=peer.projects_for(runner,'worker',kind,plan)
                self.assertEqual(data['demo']['suites']['check'],1024)
            cfg['runtimes']['python']['argv'][0]='another'
            self.assertNotEqual(exact,plan.history(other))
            self.assertEqual(plan.predict(dict(self.job,suite='test')),4096)
            self.assertGreaterEqual(runner.estimate(cfg,'check',[[3900,False]]+[[500,True]]*3),4680)
            self.assertEqual(runner.estimate(dict(cfg,jobMiB=4096),'check',[[500,True]]*3),2048)

    def test_throughput_reduces_only_long_stable_growth(self):
        row={}
        for t in range(90):
            result=runner.projected(row,5120,320,t)
        self.assertEqual(result,1280)
        self.assertEqual(runner.projected(row,5120,320,90),640)
        self.assertEqual(runner.projected(row,5120,2000,91),5120)
        self.assertEqual(runner.projected(row,5120,2000,92,False),5120)
        for mode in (runner.BALANCED,runner.CAUTIOUS):
            row={}
            for t in range(150):
                result=runner.projected(row,4096,320,t,policy=mode)
            self.assertGreaterEqual(result,4096*mode.fraction/100)

    def test_dynamic_borrowing_uses_room_cpu_history_and_donor_limits(self):
        plan=runner.MemoryPlan()
        gate=runner.Admission()
        gate.budget(57,.42,2,None,3521)
        gate.budget(60,.42,2,None,3521)
        row=dict(estimate=5120,peak=600,projected=1941,used=600,
                 observedAt=58,steadySince=10,limitMiB=5120)
        with patch.object(runner.time,'monotonic',return_value=60):
            plan.room=[(57,5386)]
            free=plan.capacity(5386,[row])
            self.assertEqual((free,plan.lendable),(3521,1085))
            # A 575 MiB shortfall exceeds both former caps, on a 4 GiB check.
            effective=plan.flexible(free,gate,.8)
            self.assertGreaterEqual(effective,4096)
            self.assertLessEqual(effective,free+plan.lendable)
            self.assertLess(plan.flexible(free,gate,.3),4096)
            self.assertLess(plan.flexible(1300,gate,.8)-1300,effective-free)
            self.assertGreater(plan.flexible(free,gate,1),effective)
            plan.room=[(57,7400),(60,5386)]
            self.assertLess(plan.flexible(free,gate),4096)
            plan.room=[(57,9600),(60,5386)]
            self.assertEqual(plan.flexible(free,gate),free)
            plan.room=[(57,5386),(60,5386)]
            gate.budget(61,.68,2,None,free)
        with patch.object(runner.time,'monotonic',return_value=61):
            self.assertLess(plan.flexible(free,gate),4096)
            gate.budget(62,.96,2,None,free)
            self.assertEqual(plan.flexible(free,gate),free)
        with patch.object(runner.time,'monotonic',return_value=80):
            gate.budget(78,.2,2,None,free)
            gate.budget(80,.2,2,None,free)
            self.assertEqual(plan.flexible(free,gate),free)

    def test_borrower_confidence_and_queue_order(self):
        plan=runner.MemoryPlan()
        gate=runner.Admission()
        gate.budget(57,.35,2,None,3521)
        gate.budget(60,.35,2,None,3521)
        plan.room=[(57,7000),(60,7000)]
        plan.lendable=1085
        keys=['a'*32,'b'*32]
        history={keys[0]:[1,[[250,True],[250,True],[5800,True]]],
                 keys[1]:[1,[[2800,True],[2900,True]]]}
        pending=[]
        for i,key in enumerate(keys):
            path=self.root/(key+'.wait')
            path.write_text(json.dumps(dict(size='large',profile=key)))
            pending.append((1+i,path,4096))
        with patch.object(runner.time,'monotonic',return_value=60):
            high=plan.flexible(3521,gate)
            choice=plan.choose(pending,[],2,high,61,base=3521,gate=gate,history=history)
            self.assertEqual(choice[2],pending[1][1])
            self.assertEqual(plan.selected_confidence,1)
            self.assertEqual(gate.target(2,high,plan,choice),3)
            self.assertEqual(plan.choose(pending,[],2,5000,61,base=5000,gate=gate,history=history)[2],pending[0][1])
            with patch.dict(runner.projects,demo=dict(profile='monorepo')):
                with patch.object(plan,'prior',return_value=[[200,True],[220,True],[5700,True]]):
                    self.assertLess(plan.confidence(self.job),.5)
                with patch.object(plan,'prior',return_value=[[200,False]]):
                    self.assertEqual(plan.confidence(self.job),0)
            plan.restricted_offers['host']=(4096,.1,60)
            self.assertLess(plan.offer_budget('host',3521,gate,high),4096)
            self.assertEqual(plan.offer_budget('host',4096,gate,high),high)

    def test_growth_allowance_rechecks_visibility_and_pressure(self):
        gate=runner.Admission()
        plan=runner.MemoryPlan()
        gate.budget(57,.2,2,None,2688)
        self.assertEqual(plan.flexible(2688,gate),2688)
        gate.budget(60,.3,2,None,2688)
        plan.room=[(57,4600),(60,4600)]
        row=dict(estimate=4096,peak=600,projected=1368,used=600,steadySince=10,
                 observedAt=58,limitMiB=4096)
        with patch.object(runner.time,'monotonic',return_value=60):
            plan.running([row],0)
            self.assertEqual(plan.flexible(2688,gate),3072)
            self.assertEqual(plan.flexible(2687,gate),3070)
            self.assertGreater(plan.flexible(3999,gate),3999)
            self.assertGreater(plan.flexible(1400,gate),1400)
            self.assertEqual(plan.flexible(0,gate),0)
            for changes in (dict(observedAt=10),dict(used=0),dict(steadySince=59),dict(limitMiB=0)):
                plan.running([dict(row,**changes)],0)
                self.assertEqual(plan.flexible(2688,gate),2688)
            plan.running([row],1)
            self.assertEqual(plan.flexible(2688,gate),2688)
            plan.running([row],0)
            gate.budget(60,.89,2,None,2688)
            self.assertEqual(plan.flexible(2688,gate),2688)
            gate.budget(60,.1,2,None,2688)
            gate.started(59)
            gate.budget(60,.2,2,None,2688)
            self.assertEqual(plan.flexible(2688,gate),2688)
            gate.last_start=None
            gate.budget(60,.2,2,None,2688)
            plan.policy=runner.BALANCED
            self.assertEqual(plan.flexible(2688,gate),2688)

    def test_two_unverified_groups_do_not_veto_another_shell(self):
        import local_slots as slots
        plan=runner.MemoryPlan()
        plan.native=[dict(pid=n,birth=n,started=1,rootSeen=True,sampled=True,
                          inherited=True,groupVerified=n==3) for n in (1,2,3)]
        gate=runner.Admission()
        gate.budget(42,.2,3,None,2816)
        gate.budget(45,.2,3,None,2816)
        with patch.object(slots,'reservations',return_value=[(4096,600)]*3), \
             patch.object(runner.time,'monotonic') as clock:
            for t in range(46):
                clock.return_value=t
                free=plan.capacity(4876,[])
            self.assertEqual((plan.partial,free),(2,2816))
            self.assertEqual(plan.native_samples,[(1112,600)]*3)
            self.assertEqual([r['lendableMiB'] for r in plan.native_readings],[0,0,256])
            self.assertTrue(free<plan.flexible(free,gate)<=free+256)
            # Losing the last verified group removes only its contribution.
            plan.native[-1]['groupVerified']=False
            clock.return_value=46
            self.assertEqual(plan.capacity(4876,[]),free)
            self.assertEqual(plan.flexible(free,gate),free)
            plan.native[0]['groupVerified']=True
            for t in range(47,76):
                clock.return_value=t
                plan.running([],0)
                self.assertEqual(plan.lendable,0)
            clock.return_value=76
            plan.running([],0)
            self.assertEqual(plan.lendable,256)
            plan.native=[]
            plan.running([],0)
            self.assertEqual(plan.lendable,0)

    def test_only_qualified_managed_jobs_supply_growth_allowance(self):
        gate=runner.Admission()
        gate.budget(57,.2,3,None,2688)
        gate.budget(60,.2,3,None,2688)
        plan=runner.MemoryPlan()
        plan.room=[(57,8500),(60,8500)]
        stable=dict(estimate=4096,peak=600,projected=1368,used=600,
                    observedAt=58,steadySince=10,limitMiB=4096)
        stale=dict(stable,observedAt=8)
        starting=dict(stable,steadySince=59)
        with patch.object(runner.time,'monotonic',return_value=60):
            for rows in ([stable,stale,starting],[stale,starting,stable]):
                samples=plan.running(rows,0)
                self.assertIn((4096,0),samples)
                self.assertEqual(plan.lendable,512)
                self.assertEqual(plan.flexible(2688,gate),3072)
            plan.running([starting,stale],0)
            self.assertEqual(plan.flexible(2688,gate),2688)

    def test_near_fit_checked_again_after_docker_probe(self):
        gate=runner.Admission()
        gate.budget(57,.2,1,None,2688)
        gate.budget(60,.2,1,None,2688)
        row=dict(estimate=4096,peak=600,projected=1368,used=600,steadySince=10,
                 observedAt=58,limitMiB=4096)
        plan=runner.MemoryPlan()
        plan.room=[(57,3980)]
        with patch.object(runner.time,'monotonic',return_value=60),patch.object(plan,'refresh'), patch.object(plan,'confidence',return_value=1.), \
             patch.object(runner,'mem',return_value=3980),patch.object(plan,'predict',return_value=3072):
            with patch.object(runner,'dockmem',return_value=3980):
                self.assertFalse(plan.can_start(self.job,[row]))
                plan.wait=None
                self.assertTrue(plan.can_start(self.job,[row],gate=gate))
            with patch.object(runner,'dockmem',return_value=3979):
                self.assertFalse(plan.can_start(self.job,[row],gate=gate))

    def test_recurring_test_wave_and_new_peak_are_distinct(self):
        row={}
        for t in range(60):
            current=850 if t%10<5 else 220
            result=runner.projected(row,5120,current,t)
        self.assertEqual(result,1362)
        # Back to an established high. Include burst headroom even in a dip.
        self.assertEqual(runner.projected(row,5120,860,60),1372)
        self.assertEqual(runner.projected(row,5120,1580,61),5120)
        self.assertEqual(runner.projected(row,5120,1670,62),5120)

    def test_stable_live_estimate_recovers_but_resets_on_growth(self):
        row={}
        for t in range(46):
            cost=runner.projected(row,4096,360,t)
        self.assertEqual(cost,1024)
        self.assertEqual(runner.projected(row,4096,1400,46),4096)
        self.assertEqual(runner.projected(row,4096,350,47,False),4096)
        self.assertEqual(runner.projected(row,4096,350,48),4096)
        self.assertEqual(row['highWater'],1400)

    def test_early_estimate_requires_a_clean_completed_run(self):
        import local_slots as slots
        ticket=dict(profile='a'*32,size='large')
        self.assertEqual(slots.forecast(ticket,{'a'*32:(10,[[750,True]])}),(3072,1))
        self.assertEqual(slots.forecast(ticket,{'a'*32:(10,[[750,False]])}),(4096,0))
        self.assertEqual(runner.estimate(dict(profile='monorepo'),'test',[[750,True]]),3072)
        self.assertEqual(runner.estimate(dict(profile='monorepo'),'test',[[3500,True]]),4224)
        plan=runner.MemoryPlan()
        folder=self.root/self.job['id']
        folder.mkdir()
        (folder/'result.json').write_text('{"status":"passed"}')
        plan.record(dict(self.job,peak=550,readings=1))
        plan.record(dict(self.job,peak=650,readings=8,missed=True))
        self.assertEqual(plan.prior(self.job),[[550,False],[650,False]])

    def test_anonymous_cli_requires_matching_identity_time_and_command(self):
        import local_slots as slots
        args=['run','--rm','-v','src:/src','-w','/src','demo','npm','test']
        lookup=slots.docker_target(args,anonymous=True)
        cid='a'*64
        row=cid+'\tdemo\tbright_name\t2026-01-01 12:00:00 +0000 UTC'
        details='true\t2026-01-01T12:00:00.123456789Z\t["npm","test"]'
        start=runner.datetime.datetime.fromisoformat('2026-01-01T12:00:00+00:00').timestamp()
        with patch.object(runner,'dc',side_effect=[row,details]):
            key,matched=runner.resolve_anonymous(start,*lookup)
        self.assertEqual(matched,cid)
        self.assertEqual(key,slots.container_key('docker exec bright_name npm test'))
        with patch.object(runner,'dc',side_effect=[row+'\n'+row]):
            self.assertIsNone(runner.resolve_anonymous(start,*lookup))
        with patch.object(runner,'dc',side_effect=[row]):
            self.assertIsNone(runner.resolve_anonymous(start-60,*lookup))
        with patch.object(runner,'dc',side_effect=[row,details.replace('test','start')]):
            self.assertIsNone(runner.resolve_anonymous(start,*lookup))
        h=slots.ShellHistory(self.root)
        job=dict(info=dict(container=key),containerId=cid,peak=0)
        h.jobs['one']=job
        h._update_containers({key:(500,4096,cid)},slots.time.monotonic())
        self.assertEqual(h._vm(job),500)
        h._update_containers({key:(600,4096,'b'*64)},slots.time.monotonic())
        self.assertEqual(h._vm(job),0)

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
        with patch.object(runner,'dc',return_value=name+' '+'b'*64+' 1.5GiB / 4GiB\nopscheck-test '+'a'*64+' 1GiB / 3GiB'):
            samples=runner.shell_containers()
        self.assertEqual(samples,{key:(1536,4096,'b'*64)})
        history=slots.ShellHistory(self.root)
        path=self.root/'one.live'
        info=dict(size='large',container=key)
        job=dict(info=info.copy(),peak=0)
        history.jobs['one']=job
        history._update_containers(samples,slots.time.monotonic())
        self.assertEqual(history.estimate(path,info),4096)
        self.assertEqual(info['vmMiB'],1536)
        self.assertEqual(info['vmLimitMiB'],4096)
        job['vm_at']-=9
        history.estimate(path,info)
        self.assertEqual(info['vmMiB'],0)
        self.assertEqual(info['vmLimitMiB'],0)
        history.jobs['two']=dict(info=info.copy(),peak=0)
        history._update_containers(samples,slots.time.monotonic())
        self.assertTrue(job['ambiguous'])
        self.assertEqual(history._vm(job),0)
        del history.jobs['two']
        job['info']['clients']={(781,999):True}
        history._update_containers({key:(800,4096)},slots.time.monotonic())
        self.assertEqual(history._vm(job),0)
        history._update_containers({key:(800,4096,'a'*64)},slots.time.monotonic())
        self.assertEqual(history._vm(job),800)
        self.assertTrue(job['missed'])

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
        self.assertEqual(predict(sizeHint='small'),1536)
        self.assertEqual(predict(sizeHint='large'),5120)
        self.assertEqual(predict(profile='-',sizeHint='small'),4096)
        h.learn(key,800,False)
        h.learn(key,820,True)
        self.assertEqual(predict(sizeHint='small'),4096)
        h.learn(key,900,True)
        self.assertEqual(predict(),1536)
        self.assertEqual(predict(sizeHint="large"),1536)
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
                key=slots.secrets.token_hex(16)
                group=slots._group(info,key)
                self.assertIsNotNone(group)
                reopened=slots._reopen_group(info,key)
                self.assertIsNotNone(reopened)
                slots.api.CloseHandle(group)
                group=reopened
                owned=dict(group=group,lane=0)
                self.assertTrue(slots._limit_group(owned,2))
                self.assertTrue(slots._limit_group(owned,1))
                self.assertEqual(owned['width'],1)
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

    def test_shell_admission_beyond_node_and_explicit_unknown_tool(self):
        import local_slots as slots
        for cmd in ('./mvnw verify','gradlew.bat :lib:test','dotnet.exe publish app','cargo check',
                    'go vet ./...','swift test','mix test','cmake --build out','ctest --test-dir out',
                    'bundle exec rspec spec/a_spec.rb','flutter test','php vendor/bin/phpstan analyse',
                    'uv run ruff check .','python manage.py test','deno check mod.ts','zig build',
                    'poetry run python -m mypy src','npx ng test','pnpm exec nx affected -t build'):
            with self.subTest(cmd=cmd):
                self.assertIn(slots.classify(cmd),slots.COSTS)
                self.assertIsNone(slots.classify("rg '"+cmd+"' notes"))
        for cmd in ('dotnet --info','uv --version','custom-runner test','go version','cat README.md'):
            self.assertIsNone(slots.classify(cmd))
        event=dict(cwd=str(self.root),tool_name='Bash')
        cmd='# queue-class: regular\n# queue-size: large\n# queue-priority: 62 example\ncustom-runner test'
        self.assertEqual(slots.classify(cmd),'regular')
        opts=slots.ticket_options(event,cmd)
        self.assertEqual((opts[0],opts[1],opts[4]),('62','example','large'))
        self.assertEqual(opts[3],slots.fingerprint(event,'custom-runner test'))
        self.assertEqual(slots.classify('# queue-class: light\n./gradlew check'),'large')
        self.assertTrue(slots.uses_postgres('PGHOST=db bundle exec rspec'))
        self.assertTrue(slots.uses_postgres('PGDATABASE=app ./gradlew test'))
        self.assertFalse(slots.uses_postgres('echo "PGHOST=db bundle exec rspec"'))
        bad=slots.hook(dict(tool_name='Bash',tool_input=dict(command='# queue-class: typo\nunknown')))
        self.assertEqual(bad['hookSpecificOutput']['permissionDecision'],'deny')
        for tool in ('Bash','PowerShell'):
            data=dict(tool_name=tool,cwd=str(self.root),tool_input={'command':cmd})
            with patch.object(slots,'pressure',return_value=None):
                out=slots.hook(data)['hookSpecificOutput']['updatedInput']['command']
            self.assertIn('wait-width',out)
            self.assertTrue(out.endswith(cmd))
            self.assertIsNone(slots.classify(out))

    def test_native_related_test_profiles_preserve_runner_and_scope(self):
        import local_slots as slots
        (self.root/'.git').mkdir(exist_ok=True)
        event=dict(cwd=str(self.root),tool_name='Bash')
        for command in ('bundle exec rspec spec/user_spec.rb','phpunit tests/UserTest.php',
                        'flutter test test/user_test.dart','mix test test/user_test.exs',
                        'go test tests/user_test.go','pytest tests/user_test.py'):
            key=slots.family_key(event,command)
            with self.subTest(cmd=command):
                self.assertNotEqual(key,'-')
                self.assertEqual(key,slots.family_key(event,command.replace('User','Auth').replace('user','auth')))
                self.assertNotEqual(key,slots.family_key(event,command+' --coverage'))
                self.assertNotEqual(key,slots.family_key(event,command.rsplit(' ',1)[0]))

    def test_local_registered_runtime_and_exact_file(self):
        import runtime_jobs
        profile=dict(profile='runtime',path=str(self.root),runtimes={
            'ruby':dict(argv=['bundle','exec','rspec'],image='sha256:'+'d'*64),
            'one':dict(argv=['driver','{file}'],image='sha256:'+'d'*64),
            'fixture':dict(argv=['driver'],image='sha256:'+'d'*64,fixtures=True)})
        sha='1'*40
        target='tests/My Test.cs'
        calls=[]
        def git(argv):
            calls.append(argv)
            if argv[-1]=='HEAD':return sha
            return '100644 blob '+'b'*40+'\t'+target
        with patch.dict(runner.projects,example=profile),patch.object(runner,'get',side_effect=git):
            whole=runner.local_job('example','run-ruby')
            self.assertTrue(runner.valid(whole))
            single=runner.local_job('example','run-one',target.replace('/','\\'))
            self.assertTrue(runner.valid(single))
            self.assertEqual(calls[-1][-5:],['--literal-pathspecs','ls-tree',sha,'--',target])
            self.assertEqual(single['suite'],'run-one_'+runtime_jobs.hashlib.sha256(target.encode()).hexdigest()[:24])
            self.assertNotIn(target,str(single))
            for suite,file in [('run-nope',None),('test',None),('run-one',None),('run-fixture',None),
                               ('run-one','../file'),('run-one','C:/file'),('run-one','tests/link'),
                               ('run-ruby',target),('run-one_abcdef',None)]:
                self.assertRaises(ValueError,runner.local_job,'example',suite,file)
            self.assertEqual(runner.estimate(profile,'run-ruby',[(500,True),(10,False)]),2304)
            self.assertEqual(runner.estimate(profile,'run-fixture',[(500,True)]),4096)

    def test_bounded_vitest_cost(self):
        import local_slots as slots
        base='pnpm exec vitest run src/a.test.ts src/b.spec.js --maxWorkers=2'
        self.assertEqual(slots.classify(base),'regular')
        self.assertEqual(slots.classify(base.replace('=2',' 1')),'regular')
        for cmd in (base+' --coverage',base.replace('=2','=3'),base+' && pnpm build',
                    'vitest run --maxWorkers=2',base+' src/other','docker run node '+base,
                    base+' extra.test.ts'*4):
            self.assertEqual(slots.classify(cmd),'large',cmd)

    @unittest.skipUnless(os.name=='nt','Windows native queue')
    def test_waiter_pressure_and_postgres_detection(self):
        import local_slots as slots
        root=self.root/'slots'
        root.mkdir()
        with patch.object(slots,'STATE',self.root),patch.object(slots,'birth',return_value=42):
            event=dict(tool_name='Bash',session_id='example',cwd=str(self.root),
                       tool_input={'command':'dropdb --if-exists test_tmp'})
            source=slots.ticket_options(event,'pnpm test')[2]
            cmd=slots.hook(event)['hookSpecificOutput']['updatedInput']['command']
            self.assertIn('--postgres',cmd.splitlines()[0])
            self.assertFalse(slots.uses_postgres('psql -c "select 1"'))
            self.assertFalse(slots.uses_postgres('echo "dropdb demo"'))
            self.assertFalse(slots.uses_postgres("cat <<'EOF'\ndropdb demo\nEOF"))
            self.assertTrue(slots.uses_postgres('docker exec db psql -c "DROP DATABASE test_tmp"'))
            self.assertTrue(slots.uses_postgres('DB_HOST=fixture php artisan test'))
            self.assertTrue(slots.uses_postgres('docker run --network tests php phpunit tests/PostgresFixtureTest.php'))
            self.assertFalse(slots.uses_postgres('docker run --network=none php phpunit tests/Unit'))
            for i in range(12):
                data=dict(pid=123,waiter=124,birth=42,started=42,sourceSession=source if i<4 else 'other')
                (root/('%032x.wait'%i)).write_text(json.dumps(data))
                if i==3:
                    self.assertIsNone(slots.pressure(self.root,'elsewhere'))
                    self.assertIn('Not queued',slots.hook(event)['hookSpecificOutput']['permissionDecisionReason'])
            self.assertIn('Not queued',slots.pressure(self.root,'elsewhere'))
            self.assertEqual(len(list(root.glob('*.wait'))),12)
            with patch.object(slots,'birth',return_value=43):
                self.assertIsNone(slots.pressure(self.root,source))

    def test_postgres_busy_skips_only_database_work(self):
        import peer
        cfg={'demo':dict(profile='npm',workerHosts=['dev'],slug='sample/repo',
                         runtimes={'db':dict(postgres=True,argv=['my-test'])})}
        plan=runner.MemoryPlan()
        db=self.root/('c'*32+'.wait')
        other=self.root/('d'*32+'.wait')
        db.write_text('{"priority":99,"postgres":true}')
        other.write_text('{}')
        pending=[(10,db,1024),(15,other,1024)]
        with patch.object(runner,'projects',cfg),patch.object(runner,'state',self.root):
            plan.running([dict(project='demo',suite='run-db',estimate=2048,peak=1,used=1)],0)
            self.assertEqual(plan.choose(pending,[],1,3000,1000)[2],other)
            self.assertEqual(plan.postgres_waiting,1)
            for kind in ('windows','linux'):
                suites=peer.projects_for(runner,'dev',kind,plan)['demo']['suites']
                self.assertNotIn('run-db',suites)
                self.assertIn('test',suites)
                self.assertLess(suites['lint'],suites['check'])
            plan.running([],0)
            self.assertEqual(plan.choose(pending,[],0,3000,1000)[2],db)
            self.assertIn('run-db',peer.projects_for(runner,'dev','linux',plan)['demo']['suites'])

    def test_queue_unifies_all_sources_without_double_counting_leases(self):
        key=self.job['id']
        snap=dict(time=runner.time.time(),active=[key,'1'*16],queueHold='sustained CPU load',
                  dispatchBudgetMiB=0,availableMiB=5000,jobs=[self.job])
        (self.root/'status.json').write_text(json.dumps(snap))
        (self.root/('2'*16+'.request')).write_text(json.dumps(dict(self.job,priority=75)))
        data=dict(version=1,running=[[key,'demo check worker=linux-abc stage=unit']],
                  waiting=[['3'*16,'demo lint hold=memory']],workers=['linux-abc running=9'])
        second=dict(version=1,running=[],waiting=[['4'*16,'demo test hold=engine']],workers=[])
        def fetch(argv,timeout):
            self.assertEqual(argv[-3:],['~/.local/bin/local-check','queue','json'])
            return json.dumps(data if argv[-4]=='one' else second)
        out=io.StringIO()
        with patch.object(runner,'queue_hosts',return_value=['one','two']),patch.object(runner,'get',fetch), \
             contextlib.redirect_stdout(out):
            runner.manage_queue('queue',[])
        text=out.getvalue()
        self.assertIn('Queue running=2 waiting=3',text)
        self.assertEqual(text.count(key),1)
        self.assertIn('running source=one demo check',text)
        self.assertIn('waiting source=two demo test hold=engine',text)
        self.assertIn('waiting source=local priority=75',text)
        self.assertIn('hold=sustained CPU load',text)

    def test_queue_offline_and_malformed_peers_do_not_hide_work(self):
        (self.root/'status.json').write_text(json.dumps(dict(time=1,active=['a'*16])))
        def fetch(argv,timeout):
            if argv[-4]=='one':raise subprocess.TimeoutExpired('ssh',timeout)
            return json.dumps(dict(version=1,running=[],waiting=[['b'*16,'\x1b[31munsafe']],workers=[]))
        with patch.object(runner,'queue_hosts',return_value=['one','two']),patch.object(runner,'get',fetch):
            out=io.StringIO()
            with contextlib.redirect_stdout(out):runner.manage_queue('queue',[])
            self.assertIn('Queue (partial) running=0 waiting=0',out.getvalue())
            self.assertIn('SSH timeout',out.getvalue())
            self.assertIn('invalid',out.getvalue())
            self.assertIn('stale',out.getvalue())
            self.assertNotIn('unsafe',out.getvalue())
            self.assertRaises(SystemExit,runner.manage_queue,'queue',['--host','unregistered'])
            with patch.object(runner,'get',side_effect=AssertionError),contextlib.redirect_stdout(io.StringIO()):
                runner.manage_queue('queue',['--host','local'])

    def test_live_slot_view_is_read_only(self):
        import local_slots
        folder=self.root/'slots'
        folder.mkdir()
        ticket=folder/('7'*32+'.live')
        ticket.write_text(json.dumps(dict(size='regular',label='active-shell',birth=5,pid=23,priority=80)))
        with patch.object(local_slots,'birth',return_value=5):
            view=runner.local_report(set())
        self.assertIn('active-shell',view['running'][0][1])
        self.assertEqual(view['waiting'],[])
        self.assertTrue(ticket.is_file())
        status=self.root/'status.json'
        snap=dict(time=ticket.stat().st_mtime,nativeReadings=[dict(pid=23,estimateMiB=735,usedMiB=351)])
        with patch.object(local_slots,'birth',return_value=5):
            status.write_text(json.dumps(snap))
            detail=runner.local_report(set())['running'][0][1]
            self.assertIn('estimateMiB=735',detail)
            self.assertIn('usedMiB=351',detail)
            snap['time']-=1
            status.write_text(json.dumps(snap))
            fallback=runner.local_report(set())['running'][0][1]
            self.assertIn('estimateMiB=',fallback)
            self.assertNotIn('estimateMiB=735',fallback)
            self.assertNotIn('usedMiB=',fallback)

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
        plan.wait['at']-=7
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
                if command.startswith('docker run '):
                    self.assertRegex(output['updatedInput']['command'],r'\ndocker run --label=dev\.claude-checks\.shell-container=[a-f0-9]{32} --rm demo$')
                else:
                    self.assertTrue(output['updatedInput']['command'].endswith('\n'+command))
                self.assertIn('TURBO_CONCURRENCY',output['updatedInput']['command'])
                self.assertIn('wait-width',output['updatedInput']['command'])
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
            history=types.SimpleNamespace(estimate=lambda *args:3072)
            measured,_=slots.tickets(self.root,runner.time.time(),history)
            self.assertEqual(measured[0]['ticketKey'],item.stem)
            self.assertEqual(measured[0]['ticketTime'],item.with_suffix('.live').stat().st_mtime)
            self.assertNotIn('ticketKey',item.with_suffix('.live').read_text())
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

    def test_approved_worker_actions_are_literal_and_complete(self):
        import local_slots as slots
        script=slots.ROOT/'Worker.ps1'
        actions={
            'Status':'', 'List':'', 'Stop':'', 'Reload':' -ListenerOnly',
            'Start':' -ListenerOnly -OnDemand', 'Mode':' -SchedulingMode balanced',
            'Register':' -SshAlias dev-1', 'Queue':' -SshAlias local',
            'Submit':" -Project app -Suite run-one -Target 'tests/One Test.py' -Priority 8 -Size normal",
            'Priority':' -JobId '+'a'*16+' -Priority 89 -SshAlias dev-1',
        }
        declared=script.read_text(encoding='utf8').split('[ValidateSet(',1)[1].split(')',1)[0]
        self.assertEqual(set(actions),{a.strip("' ") for a in declared.split(',')})
        original=script.as_posix()
        for tool,prefix in [('PowerShell',"& '"+original+"' "),('Bash',"pwsh.exe -NoProfile -File '"+original+"' ")]:
            for action,options in actions.items():
                with self.subTest(tool=tool,action=action):
                    cmd=prefix+action+options
                    event=dict(tool_name=tool,permission_mode='acceptEdits',tool_input={'command':cmd})
                    self.assertIsNone(slots.hook(event))
                    answer=slots.hook(event,True)['hookSpecificOutput']
                    self.assertEqual(answer['permissionDecision'],'allow')
                    self.assertNotIn('updatedInput',answer)
                    self.assertIsNone(slots.hook(dict(event,permission_mode='plan'),True))
        prefix="& '"+original+"' "
        sample='$q = '+prefix+'Queue; "waiting: $(@($q).Count)"; $q | Select-Object -First 4'
        self.assertEqual(slots.worker_action('PowerShell',sample),'queue')
        self.assertEqual(slots.worker_action('PowerShell',prefix+'Queue | Select-Object -First 1'),'queue')
        self.assertEqual(slots.worker_action('PowerShell',prefix+'-Action Submit -Project example -Suite test -FailFast'),'submit')
        self.assertEqual(slots.worker_action('PowerShell',prefix+'Priority -JobId '+'d'*32+' -Priority 0'),'priority')
        folder=self.root/'Worker Files (dev)';folder.mkdir()
        (folder/'Worker.ps1').write_text('throw "never executed"')
        with patch.object(slots,'ROOT',folder):
            path=(folder/'Worker.ps1').as_posix().replace('/','\\')
            self.assertEqual(slots.worker_action('PowerShell','& "'+path+'" Status'),'status')
            self.assertIsNone(slots.worker_action('PowerShell',prefix+'Queue'))

    def test_worker_grant_cannot_approve_other_shell_commands(self):
        import local_slots as slots
        prefix="& '"+(slots.ROOT/'Worker.ps1').as_posix()+"' "
        for suffix in ['Queue; echo extra','Queue | iex','Queue | Select-Object -First 1; echo extra',
                       'Queue && echo extra','Queue > file','Queue\nGet-Process','Queue -SshAlias $(whoami)',
                       'Queue -SshAlias "$env:HOST"','Queue -SshAlias -oProxyCommand=bad',
                       'Queue -OutFile output','Submit -Project x -Target @params','Submit -Project x -Target ../test',
                       'Submit -Project x -Target "a$(whoami)"','Priority -JobId abc -Priority 500','Register',
                       'Mode -SchedulingMode unknown','Unknown','Queue -SshAlias dev -SshAlias more']:
            self.assertIsNone(slots.worker_action('PowerShell',prefix+suffix),suffix)
        for tool,command in [('PowerShell','& $w Queue'),('PowerShell',"& './Worker.ps1' Queue"),
                             ('PowerShell','pwsh -Command '+prefix+'Queue'),('Bash',prefix+'Queue'),
                             ('Bash','pwsh -File ./Worker.ps1 Queue'),('PowerShell','npm test')]:
            self.assertIsNone(slots.worker_action(tool,command))
        event=dict(tool_name='PowerShell',tool_input={'command':'npm test'})
        with patch.object(slots,'pressure',return_value=None):
            self.assertNotIn('permissionDecision',slots.hook(event,True)['hookSpecificOutput'])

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
        self.assertNotIn('--allow-worker',path.read_text())
        self.assertIn('Never count output lines as jobs',guide.read_text())
        slots.configure(self.root,True,True)
        slots.configure(self.root,True)
        self.assertEqual(path.read_text().count('--allow-worker'),1)
        self.assertEqual(len(json.loads(path.read_text())['hooks']['PreToolUse']),2)
        slots.configure(self.root,True,False)
        self.assertEqual(json.loads(path.read_text()),current)
        slots.configure(self.root,True,True)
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
        with mock_environment(CLAUDE_CODE_SESSION_ID='one'):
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
        with mock_environment(CLAUDE_CODE_SESSION_ID='two'):
            with self.assertRaises(SystemExit):
                notices.configure([key,'wake'])
        with mock_environment(CLAUDE_CODE_SESSION_ID='one'),contextlib.redirect_stdout(io.StringIO()):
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

    def test_queue_explains_capacity_offline_and_next_poll(self):
        self.job.update(created=10,lease='never-shared')
        def reason(now=110):
            with patch.object(self.w.time,'time',return_value=now):
                view=self.w.queue_snapshot(self.base,[self.job])
            self.assertNotIn('never-shared',json.dumps(view))
            return view['waiting'][0][1]
        self.assertIn('no worker reports',reason())
        self.poll(free=512)
        self.assertIn('memory 512/1024 MiB',reason())
        self.poll(state='busy',hold='sustained CPU load')
        self.assertIn('sustained CPU load',reason())
        self.poll(worker='linux-'+'b'*16,minPriority=101)
        self.assertIn('next poll',reason())
        self.assertIn('offline',reason(500))
        self.job.update(status='running',expires=105)
        self.assertIn('expired lease',reason())
        self.job.update(status='queued',delay=120)
        self.assertIn('retry in 10s',reason())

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

    def test_queue_counts_budget_and_reserved_lease(self):
        old=dict(self.job,created=10,priority=80)
        newer=dict(self.job,created=20,id='b'*16,priority=100,suite='lint')
        self.data['projects']['demo']['suites']['lint']=512
        data=dict(self.data,localWaiting=10,otherWaiting=2,hostAvailableMiB=5100,
                  free=800,reservedMiB=1024,selection=[80,1024])
        def poll():
            return self.w.poll(self.base,data,self.projects,lambda:[newer,old],lambda j:None,100)
        self.assertIsNone(poll())
        summary=self.w.describe(self.base,old)
        for field in ('hostAvailableMiB=5100','dispatchBudgetMiB=800','estimateMiB=1024',
                      'localWaiting=10','otherWaiting=2','reservedMiB=1024','running=0'):
            self.assertIn(field,summary)
        self.assertNotIn('spare=',summary)
        self.assertNotIn('slots=',summary)
        self.assertNotIn('never-shared',summary)
        data['free']=1300
        self.assertEqual(poll()['id'],old['id'])
        self.assertEqual(newer['status'],'queued')
        for invalid in (dict(localWaiting=-1),dict(hostAvailableMiB=True),dict(selection=[80,'123'])):
            self.assertRaises(ValueError,self.poll,**invalid)

    def test_both_workers_share_forecast_and_counts(self):
        import peer
        plan=runner.MemoryPlan()
        cfg={'demo':dict(slug='examples/project',profile='monorepo',jobMiB=4096,workerHosts=['dev'])}
        with patch.object(runner,'projects',cfg),patch.object(runner,'state',self.base), \
                patch.object(runner,'get',return_value='{"ticket":null,"offers":[]}') as rpc:
            j=dict(project='demo',suite='typecheck')
            plan.history(j).write_text('[[1934,true],[1002,false]]')
            plan.host_available=5120
            plan.local_waiting=10
            plan.offers={'other':(runner.time.time(),[[80,4608,3000]])}
            plan.reserved=(80,0,'dev',3072)
            for kind in ('windows','linux'):
                peer.poll(runner,'dev',kind,'ready',1,2,3300,{},plan=plan)
                wire=json.loads(rpc.call_args.kwargs['input'])
                ad=self.w.validate(wire,cfg)
                self.assertEqual(ad['localWaiting'],10)
                self.assertEqual(ad['otherWaiting'],1)
                self.assertEqual(ad['hostAvailableMiB'],5120)
                self.assertEqual(ad['free'],3300)
                self.assertEqual(ad['projects']['demo']['typecheck'],3072)
                self.assertEqual(wire['selection'],[80,3072])
                self.assertNotIn('other',wire)

    def test_activity_round_trip_on_both_workers(self):
        import peer
        now=int(runner.time.time())
        plan=runner.MemoryPlan()
        plan.native=[dict(ticketKey='a'*32,ticketTime=now-25,label='unit-client',size='regular',priority=90,
                          sourceSession='never-shared',command='do not send',pid=20444)]
        plan.native_readings=[dict(estimateMiB=1856,usedMiB=1201)]
        plan.local_report=[('b'*32,'PR-123','large',70,now-20,4096,False),
                           ('c'*32,'sk-test-secret','regular',55,now-10,1200,True)]
        plan.dispatch_budget=900
        plan.postgres_busy=True
        plan.queue_hold='waiting for memory'
        plan.active_report=[dict(self.job,host='dev',estimate=2048),
                            dict(self.job,id='d'*16,host='elsewhere',estimate=1280)]
        cfg={'demo':dict(slug='examples/project',profile='npm',jobMiB=4096,workerHosts=['dev'])}
        with patch.object(runner,'projects',cfg),patch.object(runner,'state',self.base), \
                patch.object(runner,'get',return_value='{"ticket":null,"offers":[]}') as rpc:
            for kind in ('windows','linux'):
                peer.poll(runner,'dev',kind,'busy',2,2,900,{},plan=plan)
                wire=json.loads(rpc.call_args.kwargs['input'])
                self.assertEqual(len(wire['activity']),4)
                self.w.poll(self.base,wire,cfg,lambda:[],lambda j:self.fail('claim'),now)
        report=self.w.queue_snapshot(self.base,[])
        self.assertEqual(len(report['activity']),4)
        for item in ('unit-client','priority=90','usedMiB=1201','PR-123','waiting for memory',
                     'waiting for PostgreSQL','private',peer.reference('d'*16)):
            self.assertIn(item,json.dumps(report))
        for item in ('a'*32,'never-shared','sk-test-secret','do not send','elsewhere',peer.reference(self.job['id'])):
            self.assertNotIn(item,json.dumps(wire['activity']))
        with patch.object(self.w.time,'time',return_value=now+121):
            self.assertEqual(self.w.queue_snapshot(self.base,[])['activity'],[])

    def test_display_data_cannot_change_claims_or_relay_private_text(self):
        import peer
        row=['view-'+'f'*16,'waiting','/private/path','test',20,1,256,None,'dispatch order']
        invalid=[row+['unexpected'],None,[],row[:-1]+['unsafe text'],row[:4]+[False]+row[5:]]
        self.assertEqual(list(self.w.activity_rows(invalid)),[])
        self.assertEqual(list(self.w.activity_rows([row]))[0][2],'private')
        self.assertEqual(peer.short_label('github_pat_danger'),'private')
        self.assertEqual(peer.short_label('demo-app'),'demo-app')
        result=self.poll(activity=invalid,wantOffers=True,wantActivity=True)
        self.assertEqual(result['ticket']['id'],self.job['id'])
        self.assertEqual(result['queueDetails'],[])
        self.assertEqual(self.w.reference(self.job['id']),peer.reference(self.job['id']))

    def test_rolling_upgrade_never_renews_an_old_observation(self):
        rows=[['view-'+'e'*16,'running','demo','test',50,10,512,200,'']]
        for at,extra,count in [(100,dict(activity=rows),1),(110,{},1),(131,{},0),
                                (140,dict(activity=rows),1),(141,dict(activity=[]),0)]:
            self.poll(now=at,state='busy',**extra)
            with patch.object(self.w.time,'time',return_value=at):
                self.assertEqual(len(self.w.queue_snapshot(self.base,[])['activity']),count)

    def test_cross_host_offers_have_no_control_identifiers(self):
        import peer
        self.job.update(created=80,priority=80)
        packet=self.poll(state='busy',wantOffers=True,wantActivity=True)
        self.assertNotIn(self.job['id'],json.dumps(packet))
        self.assertEqual(packet['queueDetails'],[[peer.reference(self.job['id']),'demo','test',80,20,1024]])
        plan=runner.MemoryPlan()
        plan.queue_details={'dev':(100,packet['queueDetails'])}
        self.assertEqual(peer.activity(plan,'dev',105),[])
        self.assertEqual(peer.activity(plan,'other',105)[0][5],25)
        self.assertEqual(peer.activity(plan,'other',156),[])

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
                for hint,expected in [('small',1536),('normal',4096),('large',5120)]:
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

    def test_paused_database_runtime_remains_discoverable(self):
        self.data['projects']['demo']['deferred']=['run-db_file']
        self.job['suite']='run-db_'+'1'*24
        self.assertIsNone(self.poll())
        self.assertIn('run-db_file',self.w.runtimes(self.base,'demo'))
        self.data['projects']['demo']['deferred']=['run-bad profile']
        self.assertRaises(ValueError,self.poll)

    def test_smaller_hints_negotiated_per_coordinator_and_never_for_builds(self):
        import peer
        plan=runner.MemoryPlan()
        cfg={'demo':dict(slug='examples/project',profile='npm',jobMiB=4096,workerHosts=['dev','old'])}
        with patch.object(runner,'projects',cfg),patch.object(runner,'state',self.base), \
                patch.object(runner,'get',return_value='{"ticket":null,"offers":[],"focusedHints":true}') as rpc:
            for host,expected in [('dev',3072),('dev',1536),('old',3072)]:
                peer.poll(runner,host,'linux','busy',1,2,3000,{},plan=plan)
                wire=json.loads(rpc.call_args.kwargs['input'])
                ad=self.w.validate(wire,cfg)
                self.assertEqual(ad['sizes']['demo']['test'][0],expected)
                self.assertEqual(ad['sizes']['demo']['build'][0],3072)
            wire['projects']['demo']['sizes']['build'][0]=1536
            self.assertRaises(ValueError,self.w.validate,wire,cfg)

    def test_large_worker_negotiates_each_coordinator_separately(self):
        import peer
        plan=runner.MemoryPlan()
        self.assertEqual(self.poll(state='busy',wantOffers=True,wantSlotLimit=True)['slotLimit'],256)
        self.assertNotIn('slotLimit',self.poll(state='busy',wantOffers=True))
        self.assertIsNone(self.poll(state='busy',slots=12,busy=10,renew={str(n):'0'*32 for n in range(10)}))
        self.assertRaises(ValueError,self.poll,slots=257)
        with patch.object(runner,'state',self.base),patch.object(runner,'get',return_value='{"offers":[],"ticket":null,"slotLimit":256}') as get:
            for host,expected in [('dev',6),('dev',10),('other',6)]:
                peer.poll(runner,host,'linux','busy',8,10,3072,{},plan=plan)
                ad=json.loads(get.call_args.kwargs['input'])
                self.assertEqual(ad['slots'],expected)
                self.assertEqual(ad['busy'],min(8,expected))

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


class ShellCleanupTests(unittest.TestCase):
    def setUp(self):
        import shell_cleanup,local_slots
        self.sc,self.slots=shell_cleanup,local_slots
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve()
        self.nonce='1'*32
        self.lease=self.nonce+'-cnvi'
        self.sc.register(self.root,self.lease,123,456)
        self.path=self.root/'shell-cleanup'/(self.lease+'.json')
        self.logs=[]
        self.removed=[]
        self.ids={'container':'a'*64,'network':'b'*64,'volume':'disk','image':'sha256:'+'d'*64}
        self.labels=dict.fromkeys(self.ids,self.nonce)
        self.tags=['queue-tmp-test:latest']

    def dc(self,resource,op,*args,timeout):
        ident=self.ids[resource]
        if op=='ls':
            self.assertIn('label='+self.sc.LABEL+resource+'='+self.nonce,args)
            return '' if resource in self.removed else ident
        self.assertEqual(args[-1],ident)
        if op=='inspect':
            return ident+' '+self.labels[resource]+{'image':' '+json.dumps(self.tags),'volume':' local plain'}.get(resource,'')
        self.assertEqual(op,'rm')
        self.assertEqual(args[:-1],{'container':('-f','-v'),'image':('--no-prune',)}.get(resource,()))
        self.removed.append(resource)
        return ident

    def test_waiter_registers_before_command_only_after_grant(self):
        slots=self.slots
        if os.name!='nt':
            # Exercise the grant/cleanup order without a Windows file lock.
            self.enterContext(patch.object(slots,'_try_lock',return_value=True))
        lease='2'*32+'-c'
        path=self.path.with_name(lease+'.json')
        with patch.object(slots,'STATE',self.root),patch.object(slots,'birth',return_value=456), \
                patch.object(slots,'_sample',return_value=(456,12)),patch.object(slots,'await_grant') as grant:
            grant.side_effect=SystemExit('cancelled')
            with self.assertRaises(SystemExit):slots.wait('regular',lease=lease)
            self.assertFalse(path.exists())
            grant.side_effect=None
            self.assertEqual(slots.wait('regular',lease=lease),1)
            self.assertEqual(json.loads(path.read_text()),[os.getppid(),456])
            with self.assertRaises(FileExistsError):slots.wait('regular',lease=lease)

    def test_default_disposable_detection_and_keep(self):
        for text in ('docker run --rm image anything','docker run --name test node npm test',
                     'docker run --rm image npm test 2>&1 | tail -20',
                     'docker run node sh -lc "pnpm test"', 'docker --context desktop-linux run python pytest',
                     'docker run --rm -v cache:/deps alpine true'):
            marked,lease=self.sc.mark(text)
            self.assertEqual(lease[32:],'-c')
            self.assertEqual(marked.replace('--label='+self.sc.LABEL+'container='+lease[:32]+' ',''),text)
            self.assertEqual(self.sc.mark('# queue-docker: keep\n'+text)[1],None)
        for text in ('docker run -d --rm db','docker run --name web app npm start','docker run pg postgres',
                     'docker run node npm test --watch','docker run --restart=always node npm test',
                     'docker run --name cache redis','docker exec existing node --test','docker build -t app .',
                     'docker volume create db','docker network create net','docker --context elsewhere run --rm image',
                     'echo "docker run --rm image"',"cat <<'EOF'\ndocker run --rm image\nEOF",
                     'docker run --rm image &','docker run --rm "$IMAGE" npm test'):
            self.assertEqual(self.sc.mark(text),(text,None))

    def test_fixture_directive_and_literal_boundaries(self):
        import re
        self.enterContext(patch.object(self.slots,'STATE',self.root))
        header='# queue-docker: disposable\n# queue-priority: 80\n'
        commands=('docker network create net && docker volume create db\n'
                  'docker build -t queue-tmp-test .; docker run -d --name pg pg\n'
                  'docker run --rm test sh -c "echo hello; docker run fake"')
        for shell in ('PowerShell','Bash'):
            event=dict(tool_name=shell,tool_input=dict(command=header+commands))
            out=self.slots.hook(event)['hookSpecificOutput']['updatedInput']['command']
            nonce=re.search(r'--cleanup=([0-9a-f]{32})-cnvi',out)[1]
            self.assertEqual(out.count('='+nonce+' '),5)
            self.assertIn('echo hello; docker run fake',out)
            self.assertNotIn('shell-volume=',self.slots.hook(dict(event,tool_input=dict(
                command='docker run --rm -v existing:/data node npm test')))['hookSpecificOutput']['updatedInput']['command'])
        for body in ('docker build -t production .','docker --context remote run --rm img',
                     'docker compose up','docker build -t queue-tmp-test --push .','docker network create $NAME'):
            with self.assertRaises(ValueError):self.sc.mark(header+body)

    def test_owner_identity_and_recovery_without_live_ticket(self):
        slots=self.slots
        with patch.object(slots,'birth',return_value=456):
            self.sc.sweep(self.root,self.dc,slots.shell_finished,self.logs.append)
        with patch.object(slots,'birth',return_value=None),patch.object(slots,'_children',return_value=({1:[123]},0)):
            self.sc.sweep(self.root,self.dc,slots.shell_finished,self.logs.append)
        self.assertEqual(self.removed,[])
        def offline(*a,**kw):raise subprocess.TimeoutExpired('docker',1)
        self.sc.sweep(self.root,offline,lambda *a:True,self.logs.append)
        self.assertTrue(self.path.exists())
        os.utime(self.path.with_suffix('.drain'),(1,1))
        with patch.object(slots,'birth',return_value=999):
            self.sc.sweep(self.root,self.dc,slots.shell_finished,self.logs.append)
        self.assertEqual(self.removed,['container','network','volume','image'])
        self.assertFalse(self.path.exists())

    def test_late_daemon_creation(self):
        self.removed=list(self.ids)
        self.sc.sweep(self.root,self.dc,lambda *a:True,self.logs.append)
        self.assertTrue(self.path.exists())
        self.removed.remove('container')
        os.utime(self.path.with_suffix('.drain'),(1,1))
        self.sc.sweep(self.root,self.dc,lambda *a:True,self.logs.append)
        self.assertIn('container',self.removed)
        self.assertFalse(self.path.exists())

    def test_mismatched_or_shared_ownership_is_preserved(self):
        for kind in ('container','network','volume'):self.labels[kind]='0'*32
        self.tags.append('retained:latest')
        self.sc.sweep(self.root,self.dc,lambda *a:True,self.logs.append)
        self.assertFalse(self.removed)
        self.path.unlink()
        self.sc.sweep(self.root,None,None,None)
        with self.assertRaises(ValueError):self.sc.register(self.root,'../bad',123,456)


class ContainerStorageTests(unittest.TestCase):
    def setUp(self):
        import check_storage
        self.storage = check_storage
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / 'a worktree'
        self.root.mkdir()
        self.state = self.root.parent / 'worker'
        self.state.mkdir()
        self.rewrite = lambda command: self.storage.docker_command(command, state=self.state)
        self.config = self.root / 'phpstan.neon.dist'
        self.config.write_text('parameters:\n    tmpDir: storage/cache/phpstan\n')
        self.run_php = ('docker run --rm --memory 3g --cpus 2 -v "' + self.root.as_posix() +
                        ':/app" -v libraries:/app/vendor -w /app example/php:8 sh -c "php test.php; sh /q/static.sh"')

    def test_docker_hooks_keep_payload_and_isolate_cache_per_worktree(self):
        import local_slots
        cmd = self.run_php
        first = self.rewrite(cmd)
        self.assertRegex(first, r'--mount=type=volume,src=check-phpstan-[0-9a-f]{24},dst=/app/storage/cache/phpstan,volume-nocopy,volume-label=dev\.claude\.framework-cache=[0-9a-f]{32} ')
        self.assertTrue(first.endswith(cmd.removeprefix('docker run ')))
        self.assertEqual(self.rewrite(first), first)
        other = self.root.parent / 'another'
        other.mkdir()
        (other / self.config.name).write_bytes(self.config.read_bytes())
        second = self.rewrite(cmd.replace(self.root.as_posix(),other.as_posix()))
        self.assertNotEqual(first.split()[2], second.split()[2])
        for tool in ('Bash','PowerShell'):
            prefix = 'MSYS_NO_PATHCONV=1 ' if tool == 'Bash' else ''
            raw = '# queue-size: small\n' + prefix + cmd
            with patch.object(local_slots,'STATE',self.state):
                result=local_slots.hook(dict(tool_name=tool,tool_input=dict(command=raw)))
            import re
            adjusted=result['hookSpecificOutput']['updatedInput']['command']
            self.assertTrue(re.sub(r'--label=dev\.claude-checks\.shell-container=[0-9a-f]{32} ', '', adjusted).endswith(prefix+first))

    def test_unsafe_or_ambiguous_cache_paths_and_commands_unchanged(self):
        cmd = self.run_php
        for option in ('--user=1000', '--workdir=$DIR', '--env-file .env',
                       '-v old:/app/storage/cache', '--mount=type=volume,src=old,dst=/app/storage/cache/phpstan',
                       '--tmpfs /app/storage/cache/phpstan'):
            case=cmd.replace('--rm','--rm '+option)
            self.assertEqual(self.rewrite(case),case)
        for case in ('echo '+cmd,cmd.replace('--rm',''),cmd.replace('docker run','docker --context remote run')):
            self.assertEqual(self.rewrite(case),case)
        for path in ('../../escape','cache/../../phpstan','src','tmp/$(touch x)','cache/other',
                     '/tmp/phpstan','cache/phpstan\n    tmpDir: tmp/phpstan'):
            self.config.write_text('parameters:\n    tmpDir: '+path+'\n')
            self.assertEqual(self.rewrite(cmd),cmd)

    def test_framework_cache_reuse_and_version_isolation(self):
        self.config.unlink()
        (self.root/'package.json').write_text('{"scripts":{"build":"next build"}}')
        cmd = 'docker run --rm -v "' + self.root.as_posix() + ':/app" -w /app example/dev:1 '
        for payload, target in (('npm run build','.next/cache'), ('npx vite build','node_modules/.vite'),
                ('pnpm exec turbo run test','.turbo/cache'), ('python -m pytest -q','.pytest_cache'),
                ('sh -ec "uv run ruff check ."','.ruff_cache'), ('mypy src','.mypy_cache')):
            with self.subTest(payload=payload):
                first = self.rewrite(cmd + payload)
                self.assertIn(',dst=/app/' + target + ',volume-nocopy,volume-label=',first)
                self.assertEqual(self.rewrite(cmd + payload),first)
                self.assertEqual(self.rewrite(first),first)
                self.assertFalse((self.root/target).exists())
        key = lambda s: self.rewrite(s).split('src=')[1].split(',')[0]
        before = key(cmd + 'npm run build')
        self.assertEqual(before,key(cmd + 'next build'))
        (self.root/'pnpm-lock.yaml').write_text('next: 16')
        self.assertNotEqual(key(cmd + 'next build'),before)
        self.assertNotEqual(key(cmd + 'next build'),key(cmd.replace('dev:1','dev:2') + 'next build'))
        py = key(cmd + 'pytest')
        (self.root/'requirements.txt').write_text('pytest==8.2.1')
        self.assertNotEqual(key(cmd + 'pytest'),py)

    def test_framework_overrides_do_not_get_shadowed(self):
        self.config.unlink()
        (self.root/'package.json').write_text('{"scripts":{"build":"npm ci && next build"}}')
        cmd = 'docker run --rm -v "' + self.root.as_posix() + ':/app" -w /app example/dev '
        (self.root/'pyproject.toml').write_text('[tool.ruff]\ncache-dir="custom"')
        (self.root/'next.config.ts').write_text('export default {distDir:"output"}')
        for payload in ('next build','npm run build','ruff check','mypy --cache-dir out','echo pytest',
                        'pytest -o cache_dir=foo','sh -c "cd sub && pytest"', 'mytool pytest'):
            self.assertNotIn('volume-label=',self.rewrite(cmd + payload))
        for option in ('--user 1000', '-e PYTEST_ADDOPTS', '--mount=type=volume,src=custom,dst=/app/.pytest_cache',
                       '-v old:/app/.pytest_cache/x', '-v old:/app/./.pytest_cache'):
            self.assertNotIn('volume-label=',self.rewrite(cmd.replace('--rm','--rm '+option) + 'pytest'))
        self.assertNotIn('volume-label=',self.rewrite(cmd.replace(':/app"',':/app:ro"') + 'pytest'))
        self.assertNotIn('volume-label=',self.rewrite(cmd.replace(' -w /app','') + 'pytest'))
        self.assertNotIn('volume-label=',self.rewrite(cmd.replace('--rm','--rm -v deps:/app/node_modules') + 'vite'))
        with mock_environment(DOCKER_HOST='tcp://remote'):
            self.assertNotIn('volume-label=',self.rewrite(cmd + 'pytest'))
        self.assertFalse((self.state/'framework-caches').exists())

    def test_cache_cleanup_requires_age_receipt_label_and_no_references(self):
        storage = self.storage
        registry = self.state/'framework-caches'
        self.rewrite(self.run_php)
        path, = registry.glob('*.use')
        name, token = storage.receipt(path)
        info = {'Name':name,'Driver':'local','Labels':{storage.CACHE_LABEL:token}}
        removed = []
        def dc(*args, timeout):
            if args[:2] == ('volume','ls'):
                return name + '\ncheck-phpstan-legacy'
            if args[:2] == ('volume','inspect'):
                self.assertEqual(args[-1],name)
                return json.dumps(info)
            if args[0] == 'ps':
                self.assertEqual(args,('ps','-aq','--filter','volume='+name))
                return use()
            self.assertEqual(args,('volume','rm',name))
            removed.append(name)
            return name
        self.assertEqual(storage.prune_caches(self.state,None),0)
        expire = lambda: os.utime(path,(1,1))
        expire()
        use = lambda: 'stopped-container'
        self.assertEqual(storage.prune_caches(self.state,dc),0)
        self.assertGreater(path.stat().st_mtime,1)
        expire()
        use = lambda: ''
        for extra in ({'Labels':{}},{'Labels':{storage.CACHE_LABEL:'wrong'}},{'Driver':'other'},
                      {'Options':{'device':'outside'}},{'Name':'other'}):
            with patch.dict(info,extra):
                self.assertEqual(storage.prune_caches(self.state,dc),0)
        def use():
            self.rewrite(self.run_php)
            return ''
        self.assertEqual(storage.prune_caches(self.state,dc),0)
        self.assertEqual(removed,[])
        use = lambda: ''
        expire()
        self.assertEqual(storage.prune_caches(self.state,dc),1)
        self.assertFalse(path.exists())
        self.assertEqual(removed,[name])
        self.rewrite(self.run_php)
        self.assertNotEqual(storage.receipt(path)[0],name)
        expire()
        self.assertEqual(storage.prune_caches(self.state,lambda *a,**kw:''),0)
        self.assertFalse(path.exists())

    def test_custom_cache_and_scratch_overrides(self):
        import local_slots
        self.config.unlink()
        cmd=self.run_php.replace('example/php:8','node:24')
        keys=['DEMO_TEST_TMP','PATH','OTHER=bad']
        new=self.storage.docker_command(cmd,keys)
        self.assertIn('--env=TMPDIR=/tmp',new)
        self.assertIn('--env=DEMO_TEST_TMP=/tmp',new)
        self.assertNotIn('PATH=',new)
        self.assertNotIn('OTHER',new)
        self.assertEqual(self.storage.docker_command(new,keys),new)
        explicit=cmd.replace('--rm','--rm -e TMPDIR=/explicit')
        self.assertNotIn('TMPDIR=/tmp',self.storage.docker_command(explicit))
        bound=cmd.replace('--rm','--rm -v custom:/tmp')
        self.assertEqual(self.storage.docker_command(bound),bound)
        self.assertIn('DEMO_TEST_TMP=/tmp',runner.container_temp({'testTemp':keys}))
        self.assertNotIn('PATH=/tmp',runner.container_temp({'testTemp':keys}))
        self.assertIsNotNone(local_slots.classify('python "C:/tools/check_storage.py" node script.mjs'))

    def test_node_scratch_no_mount_network_or_argument_interpolation(self):
        file=self.root/'bundle.mjs'
        file.write_text('console.log(1)')
        with patch.object(self.storage.subprocess,'run',return_value=types.SimpleNamespace(returncode=13)) as call:
            self.assertEqual(self.storage.node_scratch(file,['a b','$(test)']),13)
            args=call.call_args.args[0]
            self.assertIn('--network=none',args)
            self.assertIn('--rm',args)
            self.assertNotIn('-v',args)
            self.assertNotIn('--mount',args)
            self.assertNotIn(str(file),args)
            self.assertEqual(args[-2:],['a b','$(test)'])
            self.assertIn('stdin',call.call_args.kwargs)

    def test_desktop_offline_only_and_preserve_manual_scout(self):
        import scout_setup
        settings=self.root/'settings-store.json'
        before=b'{"UseBackgroundIndexing": true, "SbomIndexing": true, "unrelated": [123]}'
        settings.write_bytes(before)
        marker=self.root/'request'
        marker.touch()
        scout_setup.apply(self.root,marker,lambda:True)
        self.assertTrue(marker.exists())
        self.assertEqual(settings.read_bytes(),before)
        scout_setup.apply(self.root,marker,lambda:False)
        self.assertFalse(marker.exists())
        self.assertEqual(settings.read_bytes(),before.replace(b'true',b'false',1))
        self.assertEqual(scout_setup.setting(b'{"newSchema":true}'),b'{"newSchema":true}')
        with self.assertRaises(ValueError):
            scout_setup.setting(b'{"UseBackgroundIndexing":true,"UseBackgroundIndexing":true}')

    def test_cancel_deferred_change(self):
        import scout_setup
        marker=self.root/'scout-setup.pending'
        marker.touch()
        scout_setup.configure(types.SimpleNamespace(STATE=self.root),'keep')
        self.assertFalse(marker.exists())


class WslCacheTests(unittest.TestCase):
    sample = ('5.15-microsoft-standard-WSL2\nMemFree: 4194304 kB\n'
              'Cached: 8388608 kB\nShmem: 1048576 kB\nDirty: 1048576 kB\n'
              'Writeback: 1048576 kB\nInactive(file): 6291456 kB\n'
              'Node 0, zone Normal 0 0 0 0 0 0 0 0 512 9999 25\n')

    def setUp(self):
        import wsl_cache as w
        self.w = w
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name)
        self.cache = w.Reclaimer(self.state, None, lambda: self.host, lambda msg: None)
        self.host = 3000
        self.cache.request = (w.time.monotonic(), self.host, 900)
        self.commands = []

    def recover(self, probe):
        with patch.object(self.w, 'permitted', return_value=True), \
             patch.object(self.w.time, 'sleep'), patch.object(self.cache, '_wsl', side_effect=probe):
            self.cache._recover()

    def vm(self, *args):
        if args[0] == '--list':
            return 'docker-desktop\r\n'.encode('utf-16-le')
        self.commands.append(args[-1])
        if args[-1] == self.w.READ:
            return self.sample.encode()
        return b''

    def test_clean_file_and_fragment_bounds(self):
        self.assertEqual(self.w.memory(self.sample), (5120, 512))
        with self.assertRaises(ValueError):
            self.w.memory(self.sample.replace('WSL2', 'generic'))
        self.assertFalse(self.w.only_desktop(b'docker-desktop\nUbuntu\n'))
        self.assertFalse(self.w.only_desktop(b''))
        self.assertTrue(self.w.only_desktop(b'docker-desktop\r\n'))
        path = self.state / 'test.ini'
        self.assertTrue(self.w.permitted(path))
        for value in ('[experimental]\nautoMemoryReclaim=disabled','[wsl2]\npageReporting=false'):
            path.write_text(value)
            self.assertFalse(self.w.permitted(path))

    def test_reclaim_tracks_the_reserved_check_even_when_a_smaller_job_fits(self):
        snap=dict(queueHold='waiting for memory',smallestWaitingMiB=768,
                  dispatchBudgetMiB=3010,availableMiB=self.host,reservedMiB=4096)
        self.cache.tick(snap,unittest.mock.Mock(),True,True)
        self.assertEqual(self.cache.request[2],1086)
        self.cache.tick(dict(snap,reservedMiB=None),unittest.mock.Mock(),True,True)
        self.assertIsNone(self.cache.request)

    def test_only_for_sustained_memory_holds_and_healthy_engine(self):
        snap = dict(queueHold='waiting for memory', smallestWaitingMiB=4096,
                    dispatchBudgetMiB=3010, availableMiB=self.host)
        engine = unittest.mock.Mock()
        engine.ready.return_value = False
        with patch.object(self.w.time, 'monotonic') as now, patch.object(self.w.threading, 'Thread') as thread:
            thread.return_value.is_alive.return_value = False
            for second in range(0, 36, 5):
                now.return_value = second
                self.cache.tick(snap, engine, True, True)
            engine.refresh.assert_called()
            thread.assert_not_called()
            engine.ready.return_value = True
            for enabled, cpu, hold in [(False, True, snap['queueHold']), (True, False, snap['queueHold']),
                                        (True, True, None), (True, True, 'older job priority')]:
                self.cache.tick(dict(snap, queueHold=hold), engine, cpu, enabled)
                self.assertIsNone(self.cache.request)
            for second in range(40, 65, 5):
                now.return_value = second
                self.cache.tick(snap, engine, True, True)
            thread.assert_not_called()
            now.return_value = 65
            self.cache.tick(snap, engine, True, True)
            self.cache.tick(snap, engine, True, True)
            thread.return_value.start.assert_called_once()

    def test_drop_once_and_persist_cooldown_even_on_reload(self):
        def probe(*args):
            if args[-1] == self.w.DROP:
                self.host += 1500
            return self.vm(*args)
        self.recover(probe)
        self.assertEqual(self.commands, [self.w.READ, self.w.DROP])
        self.assertEqual(self.cache.last['afterMiB'], 4500)
        self.assertEqual(self.cache.last['beforeMiB'], 3000)
        self.cache = self.w.Reclaimer(self.state, None, lambda: self.host, None)
        self.recover(self.vm)
        self.assertEqual(self.cache.last['result'], 'cooldown')
        self.assertEqual(len(self.commands), 2)

    def test_pressure_disappears_or_distro_joins_before_write(self):
        def probe(*args):
            if self.commands and args[0] == '--list':
                self.cache.request = None
            return self.vm(*args)
        self.recover(probe)
        self.assertEqual(self.commands, [self.w.READ])
        self.assertEqual(self.cache.last['result'], 'pressure cleared')
        self.cache.marker.unlink()
        self.recover(lambda *a: b'docker-desktop\nUbuntu\n')
        self.assertEqual(self.commands, [self.w.READ])
        self.assertEqual(self.cache.last['result'], 'unavailable')

    def test_small_cache_no_write_and_timeout_is_bounded(self):
        self.sample = self.sample.replace('6291456', '65536')
        self.recover(self.vm)
        self.assertEqual(self.commands, [self.w.READ])
        self.assertFalse(self.cache.marker.exists())
        self.recover(subprocess.TimeoutExpired('wsl', 10))
        self.assertEqual(self.cache.last['reason'], 'TimeoutExpired')

    def test_fragmentation_first_and_backoff_if_windows_does_not_gain(self):
        self.sample = self.sample.replace('512 9999', '2048 9999')
        self.recover(self.vm)
        self.assertEqual(self.commands, [self.w.READ, self.w.COMPACT])
        self.assertGreater(int(self.cache.marker.read_text()) - self.w.time.time(), 2 * self.w.COOLDOWN)

    def test_compact_only_if_still_blocked_after_drop(self):
        def probe(*args):
            if args[-1] == self.w.DROP:
                self.sample = self.sample.replace('512 9999', '2048 9999')
            return self.vm(*args)
        self.recover(probe)
        self.assertEqual(self.commands, [self.w.READ, self.w.DROP, self.w.READ, self.w.COMPACT])

    def test_slow_compaction_keeps_successful_drop_and_cooldown(self):
        def probe(*args):
            if args[-1] == self.w.DROP:
                self.sample = self.sample.replace('512 9999', '2048 9999')
            if args[-1] == self.w.COMPACT:
                self.host += 1700
                raise subprocess.TimeoutExpired('wsl', 45)
            return self.vm(*args)
        self.recover(probe)
        self.assertEqual(self.cache.last['result'], 'clean-cache')
        self.assertEqual(self.cache.last['phase'], 'compact')
        self.assertEqual(self.cache.last['reason'], 'TimeoutExpired')
        self.assertEqual(self.cache.last['afterMiB'], 4700)
        self.recover(probe)
        self.assertEqual(self.commands.count(self.w.DROP), 1)

    def test_only_fixed_commands_with_bounded_timeouts(self):
        self.cache.run = unittest.mock.Mock()
        self.cache.run.return_value.stdout = b''
        with mock_environment(SystemRoot='system'):
            for action, timeout in [(self.w.READ, 10), (self.w.DROP, 20), (self.w.COMPACT, 45)]:
                self.cache._wsl(action)
                self.assertEqual(self.cache.run.call_args.kwargs['timeout'], timeout)
            with self.assertRaises(ValueError):
                self.cache._guest('echo arbitrary-input')
            self.assertEqual(self.cache.run.call_count, 3)


if __name__=='__main__':
    unittest.main()
