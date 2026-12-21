"""Portable offline policy tests. No command from a test case is executed."""
from pathlib import Path
import base64,json,runpy,subprocess,sys,unittest
from unittest.mock import patch
import scheduler
from guard import mapped,blocked

root=Path(__file__).resolve().parent
size=runpy.run_path(str(root/'resource-budget.py'))['size']

class Policy(unittest.TestCase):
    def test_guard_scopes_watcher_permissions_and_preserves_settings(self):
        from fnmatch import fnmatchcase
        import guard as hook
        import io
        setup=(root/'protect-vps.sh').read_text(encoding='utf8')
        block=setup[setup.index('def allow_watchers('):setup.index('pre=hooks.setdefault')]
        path='/home/sample/.local/bin/claude-check-guard'
        settings={'permissions':{'allow':['Bash(git status)'],'ask':['Bash(ssh *)'],
                                 'deny':['Bash(gh auth *)']},'autoMode':{'classifyAllShell':True}}
        before=json.loads(json.dumps(settings))
        env=dict(guard=path,settings=settings)
        for _ in range(2):exec(block,env)
        rules=settings['permissions']['allow'][1:]
        self.assertEqual(len(set(rules)),4)
        self.assertEqual(len(rules),4)
        note=settings['autoMode']['allow'][-1]
        self.assertEqual(settings['autoMode']['allow'],['$defaults',note])
        for part in ('node ~/.local/bin/watch-github.mjs','python3 -I -B -S '+path+' --wait-watch',
                     '--except LOGIN','--wake-on LOGIN','127.0.0.1','read-only catch-up'):
            self.assertIn(part,note)
        before['autoMode']['allow']=['$defaults',note]
        before['permissions']['allow'].extend(rules)
        self.assertEqual(before,settings)
        def permits(cmd):return any(fnmatchcase('Bash('+cmd+')',r) for r in rules)
        prefix='node ~/.local/bin/watch-github.mjs --repo demo/project'
        for flag in ['--except','--wake-on']:
            command=prefix+' '+flag+' alice'
            self.assertTrue(permits(command))
            request=dict(tool_name='Bash',tool_input=dict(command=command,run_in_background=True))
            output=io.StringIO()
            with patch.object(sys,'platform','linux'),patch.object(hook.os.path,'abspath',return_value=path), \
                 patch.object(hook,'watch_reason',return_value=None),patch('sys.stdin',io.StringIO(json.dumps(request))), \
                 patch('sys.stdout',output):
                hook.main()
            rewritten=json.loads(output.getvalue())['hookSpecificOutput']['updatedInput']['command']
            self.assertTrue(permits(rewritten))
            self.assertIn('--wait-watch --repo demo/project '+flag+' alice',rewritten)
        for cmd in ['node other.js','gh webhook forward --repo demo/project','python3 -c pass',
                    prefix,prefix.replace('~/.local/bin','scripts')+' --except alice',
                    'python3 -I -B -S '+path+' --repo demo/project --except alice']:
            self.assertFalse(permits(cmd))
        scoped={}
        env['allow_watchers'](scoped,path,('demo/project --except alice',))
        self.assertEqual(len(scoped['permissions']['allow']),2)
        self.assertIn('--repo demo/project --except alice',scoped['autoMode']['allow'][-1])
        self.assertNotIn('OWNER/REPO',scoped['autoMode']['allow'][-1])
        for initial in (['$defaults','Keep this'],['Custom only'],[]):
            custom={'autoMode':{'allow':initial.copy(),'environment':['Private project'],
                                'hard_deny':['Keep this restriction']}}
            snapshot=json.loads(json.dumps(custom['autoMode']))
            for _ in range(2):env['allow_watchers'](custom,path)
            snapshot['allow'].append(note)
            self.assertEqual(snapshot,custom['autoMode'])
        for invalid in [{'permissions':[]},{'permissions':{'allow':'Bash'}},
                        {'autoMode':False},{'autoMode':{'allow':'Always'}},{'autoMode':{'allow':[{}]}}]:
            with self.assertRaises(SystemExit):env['allow_watchers'](invalid,path)

    def test_browser_companion(self):
        self.assertEqual(scheduler.budget('demo','layout'),0)
        self.assertEqual(scheduler.budget('demo','docker-runtime'),0)
        self.assertFalse(blocked('local-check docker runtime --wake'))
        self.assertEqual(mapped('npm run layout'),'layout')
        self.assertIsNone(mapped('pnpm --filter @demo/web layout'))
        self.assertTrue(blocked('pnpm --filter @demo/web layout'))
        self.assertTrue(blocked('node scripts/layout.ts'))
        self.assertFalse(blocked('local-check layout --wake'))
        self.assertFalse(blocked("grep -n 'pnpm --filter @demo/web layout' README.md"))

    def test_user_instructions_without_memory(self):
        setup=(root/'protect-vps.sh').read_text(encoding='utf8')
        code=setup[setup.index('instructions=read(policy)'):setup.index('put(cfg,json.dumps')]
        data=base64.b64encode((root/'templates/CLAUDE.md').read_bytes()).decode()
        code='import base64\n'+code.replace('INSERT_POLICY_BASE64',data)
        def render(text):
            changes=[]
            env={'policy':'CLAUDE.md','read':lambda p:text,'put':lambda p,s:changes.append(s)}
            exec(compile(code,'guard-policy','exec'),env)
            return changes[0]
        old_watch='User notes\n<!-- claude-github-watchers -->\nOld watcher policy\n<!-- /claude-github-watchers -->\n'
        for initial in ['', old_watch, 'User notes\n<!-- claude-local-tests -->\nAsk before committing or pushing.\n<!-- /claude-local-tests -->\n']:
            result=render(initial)
            self.assertIn('commit your own intended changes',result)
            self.assertIn('product or security decisions',result)
            self.assertIn('rerun the failed check yourself',result)
            self.assertIn('local-check docker NAME',result)
            self.assertEqual(result.count('<!-- claude-plan-usage -->'),1)
            self.assertIn('claude-usage',result)
            self.assertIn('five-hour and seven-day',result)
            self.assertIn('pacing disabled',result)
            self.assertEqual(result.count('<!-- claude-bounded-search -->'),1)
            self.assertEqual(result.count('<!-- claude-github-watchers -->'),1)
            self.assertIn('one background GitHub watcher per repository',result)
            self.assertEqual(result.count('gh extension install cli/gh-webhook'),1)
            self.assertIn('one forwarder per repository across sessions',result)
            self.assertIn('Webhooks > Read and write',result)
            self.assertIn('Never expand token scopes',result)
            self.assertIn('node ~/.local/bin/watch-github.mjs --repo',result)
            self.assertIn('only while disconnected',result)
            self.assertIn('one catch-up',result)
            self.assertIn('restart its own forwarder with backoff',result)
            self.assertIn('Planned update',result)
            self.assertIn('Restart your own watcher once only',result)
            self.assertIn('Verify a live connection or delivery',result)
            self.assertIn('without adding a separate polling loop',result)
            self.assertIn('After each gap, check assigned issues and PRs',result)
            self.assertNotIn('Old watcher policy',result)
            self.assertNotIn('Ask before committing',result)
            self.assertEqual(result.count('<!-- claude-development-workflow -->'),1)
            if initial:self.assertIn('User notes',result)
            extra=result+'\n<!-- claude-single-format -->\nlocal-format\n<!-- /claude-single-format -->\n'
            self.assertEqual(render(extra),extra)
        self.assertNotIn('Ask before committing',(root/'queue.py').read_text())
        with self.assertRaises(SystemExit):render('Unmatched <!-- claude-local-tests -->')
        with self.assertRaises(SystemExit):render('Unmatched <!-- claude-plan-usage -->')

    def test_guard_installs_managed_watcher(self):
        setup=(root/'protect-vps.sh').read_text(encoding='utf8')
        source=(root/'watch-github.mjs').read_bytes()
        install=setup[setup.index('watcher_src='):setup.index('usage_src=')]
        installer=(root/'install-watcher.py').read_text(encoding='utf8')
        rendered=install.replace('INSERT_WATCHER_INSTALLER',installer).replace('INSERT_WATCHER_BASE64',base64.b64encode(source).decode())
        write=[]
        import tempfile,hashlib,shutil
        with tempfile.TemporaryDirectory() as tmp:
            home=Path(tmp)
            watcher=home/'.local/bin/watch-github.mjs'
            env=dict(base64=base64,watcher=watcher,home=home,shutil=shutil,put=lambda *args:write.append(args))
            with patch('shutil.which',return_value=None):
                exec(rendered,env)
            self.assertEqual(write,[(watcher,source.decode(),0o700)])
            write.clear()
            with patch('shutil.which',return_value='node'), patch('subprocess.run') as run:
                run.side_effect=subprocess.CalledProcessError(1,'node')
                with self.assertRaises(subprocess.CalledProcessError):exec(rendered,env)
                self.assertFalse(write)
                run.side_effect=None
                exec(rendered,env)
                self.assertEqual(run.call_args.kwargs['input'],source)
                self.assertTrue(run.call_args.kwargs['check'])
            self.assertEqual(write,[(watcher,source.decode(),0o700),
                (watcher.with_name('watch-github.mjs.reload'),hashlib.sha256(source).hexdigest()+'\n',0o600)])
        self.assertIn('INSERT_WATCHER_BASE64',(root/'Setup-Vps.ps1').read_text())
        self.assertIn('Claude development guard',source.decode())

    @unittest.skipUnless(sys.platform=='linux','Linux installation permissions')
    def test_watcher_only_update(self):
        import tempfile,os,hashlib
        if not os.getuid():self.skipTest('Requires a non-root development login')
        installer=runpy.run_path(str(root/'install-watcher.py'))
        update=installer['update_installed_watcher']
        source=(root/'watch-github.mjs').read_text()
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path,'home',return_value=Path(tmp)), \
             patch('shutil.which',return_value='node'), \
             patch('subprocess.run') as run:
            watcher=Path(tmp)/'.local/bin/watch-github.mjs'
            watcher.parent.mkdir(mode=0o700,parents=True)
            with self.assertRaises(SystemExit):update(source)
            watcher.write_text('custom watcher')
            with self.assertRaises(SystemExit):update(source)
            watcher.write_text(source+'\n// old')
            marker=watcher.with_name(watcher.name+'.reload')
            marker.symlink_to(watcher)
            with self.assertRaises(SystemExit):update(source)
            marker.unlink()
            update(source)
            run.assert_called_once()
            self.assertEqual(watcher.read_text(),source)
            self.assertEqual(marker.read_text(),hashlib.sha256(source.encode()).hexdigest()+'\n')
            before=marker.stat().st_ino
            update(source)
            self.assertEqual(marker.stat().st_ino,before)

    def test_global_policy_refresh(self):
        import tempfile
        data=base64.b64encode((root/'templates/CLAUDE.md').read_bytes()).decode()
        with tempfile.TemporaryDirectory() as tmp:
            home=Path(tmp).resolve()
            policy=home/'.claude/CLAUDE.md'
            policy.parent.mkdir()
            policy.write_text('User preference\n')
            for name,first in [('install-relay.sh',"policy=home/'.claude/CLAUDE.md'"),
                               ('install-formatter.sh','text=policy.read_text()')]:
                raw=(root/name).read_text(encoding='utf8')
                code=raw[raw.index(first):].split('\nPY\n')[0].replace('INSERT_POLICY_BASE64',data)
                env=dict(policy=policy,home=home,base64=base64,put=lambda p,b,m:p.write_bytes(b))
                exec(code,env)
                previous=policy.read_text()
                exec(code,env)
                self.assertEqual(previous,policy.read_text())
            self.assertTrue(previous.startswith('User preference'))
            self.assertIn('local-format --organize-imports FILE',previous)
            self.assertIn('local-check logs JOBID --ts',previous)

    def test_docker_request_handles_files_and_profiles(self):
        with patch.object(sys,'path',[str(root.parent/'Windows-Worker'),*sys.path]):
            import docker_scan
        setup=(root/'queue.py').read_text()
        code=setup[setup.index("if cmd=='docker':"):setup.index("if cmd=='notify':")]
        def submit(args):
            fake=type('Request',(),{'argv':['local-check','docker',*args]})
            env=dict(cmd='docker',sys=fake,P=Path,git=lambda *a:'a'*40 if a[-1]=='HEAD' else '.',repo=lambda p:'demo',
                     subprocess=subprocess,
                     os=type('Env',(),{'environ':{'CLAUDE_CODE_SESSION_ID':'sample'}}),
                     projects={'demo':{'dockerTests':['example']}},
                     stop=lambda msg:sys.exit(msg))
            with patch.object(docker_scan,'inventory',return_value={}),patch.object(
                    docker_scan,'git_bytes',return_value=['100644 blob abc\tapp/one.test.ts']):
                exec(code,env)
            return env['cmd'],fake.argv
        self.assertEqual(submit(['example','--wake']),('docker-example',['local-check','docker-example','--wake']))
        self.assertEqual(submit(['example'])[0],'docker-example')
        selected='docker-'+docker_scan.key('app/one.test.ts')
        self.assertEqual(submit(['app/one.test.ts','--wake']),(selected,['local-check',selected,'--wake']))
        for args in [['unknown'],['example','--privileged'],['example','--wake','extra'],
                     ['app/missing.test.ts'],['../one.test.ts'],['--privileged']]:
            with self.assertRaises(SystemExit):submit(args)

    def test_claude_soft_limit_and_deadline(self):
        setup=(root/'protect-vps.sh').read_text(encoding='utf8')
        code=setup[setup.index('claude_mem=min'):setup.index('claude_cpu=max')]
        for account in (1280,1920,2048,8192,32768):
            values={'account_mem':account}
            exec(code,values)
            hard=values['claude_mem']
            high=values['claude_high']
            self.assertEqual(hard,min(4096,account*3//5))
            self.assertTrue(hard*.80<=high<=hard-128)
            if hard==1152:self.assertEqual(high,1024)
        code=setup[setup.index('pre=hooks.setdefault'):setup.index('startup=hooks.setdefault')]
        groups=[{'matcher':'Bash','hooks':[dict(command='other',timeout=5)]}]
        env={'hooks':{'PreToolUse':groups}}
        exec(code,env)
        self.assertEqual(len(groups),2)
        self.assertEqual(groups[1]['matcher'],'Bash|Grep|Glob')
        groups[1]['matcher']='Bash'
        exec(code,env)
        self.assertEqual(groups[1]['matcher'],'Bash|Grep|Glob')
        target=groups[1]['hooks'][0]
        self.assertEqual(target['timeout'],15)
        target['timeout']=5
        exec(code,env)
        self.assertEqual(target['timeout'],15)
        self.assertEqual(groups[0]['hooks'][0]['timeout'],5)
        target['timeout']=30
        exec(code,env)
        self.assertEqual(target['timeout'],30)
        self.assertEqual(len(groups),2)

    def test_small_editor_budget(self):
        setup=(root/'protect-vps.sh').read_text(encoding='utf8')
        code=setup[setup.index('if account_mem < 4096:'):setup.index("vscode['claudeCode.claudeProcessWrapper']")]
        def render(limit,settings):
            exec(code,dict(account_mem=limit,vscode=settings))
            return settings
        low=render(1984,{'custom':True})
        self.assertTrue(low['custom'])
        self.assertEqual(low['js/ts.tsserver.useSyntaxServer'],'always')
        self.assertEqual(low['typescript.tsserver.useSyntaxServer'],'always')
        self.assertEqual(low['js/ts.tsserver.maxMemory'],512)
        self.assertEqual(render(1984,low.copy()),low)
        self.assertEqual(render(4096,{}),{})
        custom={'typescript.tsserver.useSyntaxServer':'never','js/ts.tsserver.maxMemory':1024}
        self.assertEqual(render(1984,custom.copy()),custom)

    def test_size(self):
        self.assertEqual(size(4096,3072,2,2),(1984,100,496))
        self.assertEqual(size(32768,30000,8,7),(16384,400,1536))
        for metrics in [(1024,400,2,2),(4096,3072,2,.1)]:
            with self.assertRaises(SystemExit):size(*metrics)

    def test_pressure(self):
        free=[8192,6144,200,2,False,32768,False]
        self.assertEqual(scheduler.decide(3072,*free),'vps')
        for i,low in enumerate((4000,3500,100,.7,True,2048,True)):
            test=free.copy();test[i]=low
            self.assertNotEqual(scheduler.decide(3072,*test),'vps')

    def test_schedule(self):
        j=dict(project='demo',suite='test',id='a'*16)
        with patch.object(scheduler,'budget',return_value=2048),patch.object(scheduler,'measure',return_value=(8192,4096,200,2,False,30000)),patch.object(scheduler.subprocess,'run') as launch:
            scheduler.submit(j,[],lambda x:None)
            self.assertEqual(j['route'],'vps')
            self.assertEqual(launch.call_count,1)
            other=dict(j,id='b'*16)
            scheduler.submit(other,[j],lambda x:None)
            self.assertEqual(other['route'],'windows')
            self.assertEqual(launch.call_count,1)
            launch.side_effect=OSError()
            scheduler.submit(j,[],lambda x:None)
            self.assertEqual(j['route'],'windows')
            self.assertEqual(j['status'],'queued')

    def test_hook_input(self):
        for cmd in ['pnpm test','npm run build','pnpm run typecheck','yarn check','pnpm lint','npm run lint']:
            self.assertTrue(blocked(cmd))
            event={'tool_name':'Bash','tool_input':{'command':cmd,'timeout':12000}}
            data=subprocess.check_output([sys.executable,'-B',str(root/'guard.py')],input=json.dumps(event).encode())
            result=json.loads(data)['hookSpecificOutput']
            self.assertNotIn('permissionDecision',result)
            self.assertEqual(result['updatedInput']['command'],'"$HOME/.local/bin/local-check" '+cmd.split()[-1])
            self.assertEqual(result['updatedInput']['timeout'],12000)
        for cmd in ['pnpm test --filter x','grep "npm test" x','pnpm test && whoami','npm install']:
            self.assertIsNone(mapped(cmd))
if __name__=='__main__':unittest.main()
