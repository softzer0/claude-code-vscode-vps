"""Offline detection, cache identity and Unix worker tests."""
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import plistlib
import runpy
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

ROOT=Path(__file__).resolve().parent.parent
sys.path[:0]=[str(ROOT/'Windows-Worker'),str(ROOT/'Linux-Worker')]
import auto_runtime as auto
import desktop
import install
import peer
import runner
import runtime_jobs


class ContainerInit(unittest.TestCase):
    """A sleep process cannot reap orphaned descendants of a test run via exec."""

    def setUp(self):
        self.calls=[]
        self.job=SimpleNamespace(j={'host':'dev','project':'demo','suite':'run-example'},
                                 containers=[],managed=True,label='label',name='demo',cost=1024,
                                 cmd=lambda *args,**kw:None)
        self.engine=SimpleNamespace(projects={'demo':{}},Job=runner.Job,
                                    dc=lambda *args,**kw:self.calls.append(args))

    def assert_init(self,image):
        launches=[args for args in self.calls if args[0]=='run']
        self.calls.clear()
        self.assertEqual(len(launches),1)
        self.assertIn('--init',launches[0][:launches[0].index(image)])

    def test_automatic_containers(self):
        for managed in (True,False):
            for online in (True,False):
                with self.subTest(managed=managed,online=online):
                    self.job.managed=managed
                    auto.start(self.job,self.engine,SimpleNamespace(env=[]),'image',online,'key')
                    self.assert_init('image')

    def test_registered_runtime(self):
        image='sha256:'+'a'*64
        self.engine.projects['demo']={'workerHosts':['dev'],
            'runtimes':{'example':{'image':image,'argv':['test-driver']}}}
        runtime_jobs.execute(self.job,Path('source.tar'),self.engine)
        self.assert_init(image)

    def test_vps_container(self):
        with patch.dict(sys.modules,runner=self.engine,fcntl=SimpleNamespace()), \
             patch.dict('os.environ'),patch('os.umask'):
            local=runpy.run_path(str(ROOT/'VPS-Setup'/'vps-worker.py'))['LocalJob']
        for online in (True,False):
            local.start(self.job,online)
            self.assert_init('docker.io/library/node:24-bookworm')


class Detection(unittest.TestCase):
    def detect(self,data,suite='test',native_target=None,**kwargs):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'source.tar'
            with tarfile.open(path,'w') as tar:
                for name,text in data.items():
                    info=tarfile.TarInfo(name)
                    if text is None:
                        info.type=tarfile.SYMTYPE
                        info.linkname='other'
                        tar.addfile(info)
                    else:
                        body=text.encode()
                        info.size=len(body)
                        tar.addfile(info,io.BytesIO(body))
            if native_target:
                key=hashlib.sha256(native_target.encode()).hexdigest()[:24]
                return auto.node_test_plan(path,'run-node-test_'+key)
            return auto.detect(path,suite,**kwargs)

    def test_node_cache_identity(self):
        source={'package.json':'{"scripts":{"test":"node a.js"}}','package-lock.json':'{}',
                'a.js':'private-source','Dockerfile':'RUN echo untrusted'}
        plan=self.detect(source)
        self.assertEqual(plan.manager,'npm')
        self.assertIn('ignore-scripts',plan.install)
        self.assertNotIn(b'private-source',auto.payload(plan))
        self.assertNotIn(b'untrusted',auto.payload(plan))
        def key(data,base='id',project='sample'):
            return auto.cache_key(self.detect(data),base,project)
        self.assertEqual(key(source),key(dict(source,other='changed')))
        self.assertNotEqual(key(source),key({**source,'package-lock.json':'{ }'}))
        self.assertNotEqual(key(source),key(source,base='upgraded'))
        self.assertNotEqual(key(source),key(source,project='other'))

    def test_workspace(self):
        data={'package.json':'{"scripts":{"test":"pnpm -r test"},"packageManager":"pnpm@10.29.1"}',
              'pnpm-lock.yaml':'lockfileVersion: 9','pnpm-workspace.yaml':"packages:\n  - 'packages/*'\n",
              'packages/library/package.json':'{}'}
        plan=self.detect(data)
        self.assertIn('pnpm@10.29.1',plan.install)
        self.assertIn('packages/library/package.json',plan.files)
        self.assertRaises(auto.Unsupported,self.detect,{**data,'package-lock.json':'{}'})
        self.assertRaises(auto.Unsupported,self.detect,{**data,'.npmrc':'//private/:_authToken=private'})

    def test_no_shell_image_or_ambiguous_lock(self):
        for data in [{'Dockerfile':'FROM untrusted'}, {'package.json':None},
                     {'package.json':'{"dependencies":{"lib":"2"}}'},
                     {'package.json':'{}','yarn.lock':''},
                     {'requirements.txt':'--index-url https://untrusted.invalid'},
                     {'pyproject.toml':'[project]\ndependencies=["a @ file:bad"]'},
                     {'../go.mod':'module invalid'}, {'Cargo.toml':'[package]'}]:
            with self.assertRaises(auto.Unsupported):
                self.detect(data)

    def test_python(self):
        plan=self.detect({'requirements.txt':'abc==1\n','requirements-dev.txt':'-r requirements.txt\npytest>=8',
                          'tests/test_me.py':'pass'})
        self.assertIn('pytest',plan.command)
        self.assertIn('--only-binary',plan.install)
        self.assertEqual(plan.files['requirements.txt'],b'abc==1\npytest>=8\n')
        other=self.detect({'tests/test_me.py':'pass'})
        self.assertIn('discover("tests")',other.command)
        self.assertIn('countTestCases',other.command)
        self.assertFalse(other.install)
        self.assertRaises(auto.Unsupported,self.detect,{'requirements.txt':'abc'},suite='build')

    def test_multiple_roots(self):
        data={'package.json':'{"scripts":{"test":"node --test"}}','requirements.txt':'pytest==8.3.3'}
        self.assertRaisesRegex(auto.Unsupported,'Multiple roots',self.detect,data)
        self.assertEqual(self.detect(data,choice='node').manager,'npm')
        self.assertEqual(self.detect(data,choice='python').language,'python')
        self.assertRaises(auto.Unsupported,self.detect,data,choice='go')

    def test_compiled(self):
        go=self.detect({'go.mod':'module example.org/demo'})
        self.assertIn('go test',go.command)
        self.assertIn('GOPROXY=off',go.env)
        self.assertRaises(auto.Unsupported,self.detect,{'go.mod':'module x\nrequire example.org/demo v1.0.1'})
        rust=self.detect({'Cargo.toml':'[package]\nname="demo"','Cargo.lock':'version=3'},'build')
        self.assertIn('cargo build --offline --locked',rust.command)
        self.assertNotIn('cargo build',rust.install)

    def test_no_commit_on_install_failure(self):
        with tempfile.TemporaryDirectory() as root:
            calls=[]
            plan=self.detect({'requirements.txt':'abc==1'})
            def fail(*args,**kwargs):
                raise subprocess.CalledProcessError(1,'install')
            job=SimpleNamespace(j={'host':'dev','project':'demo'},containers=[],managed=True,
                                label='label',name='demo',cmd=fail)
            r=SimpleNamespace(projects={'demo':{}},state=Path(root),dc=lambda *args,**kwargs:calls.append(args))
            with patch.object(auto,'inspect',side_effect=['base',None]):
                self.assertRaises(subprocess.CalledProcessError,auto.prepare,job,r,plan)
            self.assertNotIn('commit',[x[0] for x in calls])
            self.assertEqual(calls[-1][0],'rm')

    def test_offer(self):
        cfg={'profile':'auto','slug':'example/demo','workerHosts':['dev']}
        with patch.dict(runner.projects,{'sample':cfg},clear=True):
            for platform in ('windows','linux','macos'):
                suites=peer.projects_for(runner,'dev',platform)['sample']['suites']
                self.assertIn('test',suites)
                self.assertIn('run-auto-python',suites)
                self.assertNotIn('docker-auto',suites)
                self.assertFalse(peer.projects_for(runner,'unknown',platform))

    def test_node_target_offer_and_custom_override(self):
        cfg={'profile':'auto','slug':'example/demo','workerHosts':['dev']}
        with patch.dict(runner.projects,{'sample':cfg},clear=True):
            for platform in ('windows','linux','macos'):
                suites=peer.projects_for(runner,'dev',platform)['sample']['suites']
                self.assertEqual(suites['run-node-test_file'],1024)
                self.assertEqual(runner.estimate(cfg,'run-node-test_'+'a'*24),1024)
            cfg['profile']='fullstack'
            suites=peer.projects_for(runner,'dev','windows')['sample']['suites']
            self.assertIn('js',suites)
            self.assertIn('run-node-test_file',suites)
            cfg['profile']='runtime'
            self.assertNotIn('run-node-test_file',peer.projects_for(runner,'dev','windows')['sample']['suites'])
            cfg.update(profile='npm',runtimes={'node-test':{'argv':['existing']}})
            suites=peer.projects_for(runner,'dev','windows')['sample']['suites']
            self.assertNotIn('run-node-test_file',suites)
            self.assertIn('run-node-test',suites)

    def test_native_node_targets(self):
        import shlex
        with tempfile.TemporaryDirectory() as tmp:
            archive=Path(tmp)/'input.tar'
            manifest='tools/sample app/package.json'
            target='tools/sample app/test/runner.test.mjs'
            def plan(path,script='node --test test/*.test.mjs',link=False):
                with tarfile.open(archive,'w') as tf:
                    for name,content in [('package.json',b'{}'),(manifest,json.dumps({'scripts':{'test':script}}).encode()),
                                         (target,b''),('tools/sample app/test/extra.test.mjs',b''),
                                         ('sibling/test/another.test.mjs',b''),('src/file.js',b'')]:
                        item=tarfile.TarInfo(name)
                        if name==path and link:item.type=tarfile.SYMTYPE
                        item.size=len(content)
                        tf.addfile(item,io.BytesIO(content))
                return auto.node_test_plan(archive,'run-node-test_'+hashlib.sha256(path.encode()).hexdigest()[:24])
            whole=plan(manifest)
            self.assertEqual(whole.install,'')
            self.assertEqual(whole.image,'node:24-bookworm')
            cmd=shlex.split(whole.command)
            self.assertEqual(cmd[:5],['cd','./tools/sample app','&&','node','--test'])
            self.assertEqual(cmd[-2:],['./test/extra.test.mjs','./test/runner.test.mjs'])
            single=shlex.split(plan(target).command)
            self.assertEqual(single,cmd[:-2]+[cmd[-1]])
            self.assertEqual(shlex.split(plan(manifest,'node --test').command),cmd[:-2])
            for bad in ('npm test','node --test; echo extra','node --test test/*.test.js','node --test ../*'):
                self.assertRaises(auto.Unsupported,plan,manifest,bad)
            for path in ('src/file.js','missing.test.js'):
                self.assertRaises(auto.Unsupported,plan,path)
            self.assertRaises(auto.Unsupported,plan,target,link=True)

    def test_native_node_nested_install_and_cache(self):
        root='tools/sample app/'
        manifest=root+'package.json'
        target=root+'test/single.test.mjs'
        data={'package.json':'{"name":"parent"}','yarn.lock':'unrelated',
              manifest:'{"scripts":{"test":"node --test"},"devDependencies":{"example":"1"}}',
              root+'package-lock.json':'{}',root+'.node-version':'22',target:'test-source',
              root+'.env':'secret',root+'sibling/package.json':'{}'}
        plan=self.detect(data,native_target=manifest)
        self.assertEqual(plan.image,'node:22-bookworm')
        self.assertEqual(plan.install,"cd './tools/sample app' && npm ci --ignore-scripts --no-audit --no-fund")
        self.assertEqual(set(plan.files),{manifest,root+'package-lock.json'})
        self.assertNotIn(b'test-source',auto.payload(plan))
        self.assertNotIn(b'secret',auto.payload(plan))
        key=auto.cache_key(plan,'base','project')
        def single(change):
            return auto.cache_key(self.detect({**data,**change},native_target=target),'base','project')
        self.assertEqual(key,single({target:'edited','yarn.lock':'changed'}))
        self.assertNotEqual(key,single({root+'package-lock.json':'{ }'}))
        self.assertNotEqual(key,single({manifest:'{"dependencies":{"example":"2"}}'}))

    def test_native_node_workspace_reuses_project_cache(self):
        target='tools/nested/app/test/one.test.js'
        source={'package.json':'{"scripts":{"test":"npm test -ws"},"workspaces":{"packages":["tools/**"]}}',
                'package-lock.json':'{}',target:'','tools/nested/app/package.json':'{"dependencies":{"lib":"1"}}',
                'tools/lib/package.json':'{"name":"lib"}'}
        for manager in ['npm','pnpm']:
            with self.subTest(manager=manager):
                plan=self.detect(source,native_target=target)
                self.assertEqual(plan.manager,manager)
                self.assertIn('ignore-scripts',plan.install)
                self.assertIn('tools/lib/package.json',plan.files)
                self.assertIn('cd ./tools/nested/app && node --test',plan.command)
                self.assertEqual(auto.cache_key(plan,'id','project'),auto.cache_key(self.detect(source),'id','project'))
            if manager=='npm':
                del source['package-lock.json']
                source.update({'package.json':'{"scripts":{"test":"pnpm -r test"},"packageManager":"pnpm@10.29.1"}',
                               'pnpm-lock.yaml':'lockfileVersion: 9',
                               'pnpm-workspace.yaml':"packages:\n  - 'tools/**'\n  - '!tools/private/*'\n"})

    def test_native_node_ignores_unrelated_locks(self):
        target='tools/a/b/package.json'
        data={target:'{"scripts":{"test":"node --test"}}','package.json':'{"workspaces":["tools/*"]}',
              'package-lock.json':'{}','sibling/pnpm-lock.yaml':'x'}
        self.assertFalse(self.detect(data,native_target=target).install)
        data['package.json']='{"workspaces":["tools/**","!tools/a/*"]}'
        self.assertFalse(self.detect(data,native_target=target).install)
        data[target]='{"scripts":{"test":"node --test"},"dependencies":{"lib":"1"}}'
        self.assertRaisesRegex(auto.Unsupported,'Commit the npm',self.detect,data,native_target=target)
        self.assertFalse(self.detect({'single.test.cjs':''},native_target='single.test.cjs').install)

    def test_native_node_rejects_unsafe_or_missing_inputs(self):
        target='pkg/sample.test.js'
        data={target:'','pkg/package.json':'{"dependencies":{"lib":"1"}}'}
        for extra in [{},{'pkg/package.json':None},{'pkg/package-lock.json':None},
                      {'pkg/package-lock.json':'{}','pkg/pnpm-lock.yaml':'x'},
                      {'pkg/package-lock.json':'{"resolved":"https://example.invalid/lib"}'},
                      {'pkg/package-lock.json':'{}','pkg/.npmrc':'//private/:_authToken=secret'},
                      {'pkg/package-lock.json':'{}','pkg/../package.json':'{}'}]:
            with self.subTest(extra=extra):
                self.assertRaises(auto.Unsupported,self.detect,{**data,**extra},native_target=target)

    def test_mac(self):
        data=plistlib.loads(desktop.plist(PurePosixPath('/example worker'),'/opt/python3','/usr/local/bin/docker'))
        self.assertEqual(data['ProgramArguments'][-2:],['/example worker/worker.py','serve'])
        self.assertTrue(data['RunAtLoad'])
        self.assertEqual(desktop.available('page size of 16384 bytes\nPages free: 64.\nPages inactive: 64.'),2)
        with patch.object(desktop,'docker',return_value=['docker']),patch.object(
                subprocess,'check_output',return_value='tcp://remote'):
            self.assertRaises(RuntimeError,desktop.engine)

    def test_install_repeated(self):
        with tempfile.TemporaryDirectory() as tmp:
            target=Path(tmp).resolve()/'worker'
            for _ in range(2):
                install.install(ROOT,target,'dev','sample','example/demo','auto',2048)
            self.assertTrue((target/'auto_runtime.py').is_file())
            self.assertTrue((target/'desktop.py').is_file())
            self.assertEqual(json.loads((target/'projects.json').read_text())['sample']['workerHosts'],['dev'])


if __name__=='__main__':unittest.main()
