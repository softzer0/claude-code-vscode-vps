"""Offline installation checks. No live scheduler, SSH connection or Claude session."""
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
import plistlib
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from zipfile import ZipFile

VPS=Path(__file__).resolve().parent
WAKE=VPS/'ClaudeWake'
HELPER=VPS.parent/'SSH-Browser-Sign-In'
WORKER=VPS.parent/'Linux-Worker'


class Onboarding(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name).resolve()

    def test_installer_defaults(self):
        windows=(VPS.parent/'Setup-Windows.ps1').read_text()
        self.assertLess(windows.index('if($CheckOnly)'),windows.index('wake.ps1'))
        self.assertIn('if(!$SkipClaudeWake)',windows)
        source=(VPS/'Setup-Vps.ps1').read_text()
        base=next(s for s in source.splitlines() if "'Base' {" in s)
        self.assertIn("'ClaudeCode','ClaudeWake'",base)
        self.assertIn('!$SkipClaudeWake',source)
        self.assertIn('and $SkipClaudeCode',source)
        self.assertIn('-SkipClaudeWake:$SkipClaudeWake',(VPS/'New-DevVps.ps1').read_text())

    def test_no_sender_for_idle_user(self):
        helper=runpy.run_path(str(WAKE/'wake.py'))
        with patch.dict(helper['fire'].__globals__,scan=lambda manual:[('one','session','busy',None)],cli=None):
            helper['fire'](manual=False)

    def test_packaged_helper(self):
        sha,name=(HELPER/'SHA256SUMS.txt').read_text().split()
        self.assertEqual(hashlib.sha256((HELPER/name).read_bytes()).hexdigest(),sha.lower())
        with ZipFile(HELPER/name) as z:
            pkg=json.loads(z.read('extension/package.json'))
            self.assertIn('onStartupFinished',pkg['activationEvents'])
            self.assertTrue(pkg['contributes']['configuration']['properties']['sshBrowserSignin.autoLogin']['default'])
            self.assertEqual(name,'ssh-browser-signin-'+pkg['version']+'.vsix')
            for f in (HELPER/'source/src').glob('*.js'):
                self.assertEqual(z.read('extension/src/'+f.name).replace(b'\r',b''),f.read_bytes().replace(b'\r',b''))

    def test_editor_bootstrap(self):
        sha,name=(HELPER/'SHA256SUMS.txt').read_text().split()
        script=(VPS/'install-claude-code.sh').read_text().split("<<'PY'\n",1)[1].split('\nPY\n')[0]
        script=script.replace('INSERT_SIGNIN_VSIX',base64.b64encode((HELPER/name).read_bytes()).decode()).replace('INSERT_SIGNIN_HASH',sha.lower())
        machine=self.home/'.vscode-server/data/Machine/settings.json'
        machine.parent.mkdir(parents=True)
        machine.write_text('{"workbench.browser.dataStorage":"ephemeral","other":true}')
        with patch.object(Path,'home',return_value=self.home),patch.object(os,'fchmod',create=True):
            exec(compile(script,'setup','exec'),{})
            self.assertEqual(json.loads(machine.read_text()),{'other':True,'workbench.browser.dataStorage':'ephemeral',
                                                              'workbench.browser.enableRemoteProxy':True})
            root=self.home/'.local/share/claude-editor'
            service=(root/'install.py').read_text()
            calls=[]
            extensions=[]
            def code(argv,**kw):
                self.assertEqual(argv[1:3],['--extensions-dir',self.home/'.vscode-server/extensions'])
                if '--list-extensions' in argv:return '\n'.join(extensions)
                calls.append(argv[-1])
                if argv[-1]=='anthropic.claude-code':extensions.append('anthropic.claude-code@2.1.352')
                elif argv[-1]==root/'signin.vsix':extensions.append('local-tools.ssh-browser-signin@0.2.0')
                else:raise AssertionError('Unexpected extension')
                return ''
            with patch.object(subprocess,'check_output',side_effect=code),patch.object(subprocess,'run') as control:
                exec(compile(service,'service','exec'),{})
                self.assertEqual(calls,[])
                self.assertEqual((root/'attempts').read_text(),'0')
                binary=self.home/'.vscode-server/cli/servers/Stable-example/server/bin/code-server'
                binary.parent.mkdir(parents=True)
                binary.touch(mode=0o700)
                with patch.object(os,'access',return_value=True):
                    for _ in range(2):exec(compile(service,'service','exec'),{})
                self.assertEqual(calls,['anthropic.claude-code',root/'signin.vsix'])
                self.assertIn('disable',control.call_args.args[0])

    @unittest.skipUnless(sys.platform=='linux','requires Linux')
    def test_wake_default_and_preserved_schedule(self):
        directory=self.home/'.claude/shared/wake'
        directory.mkdir(parents=True)
        script=directory/'wake.sh'
        # Replace only the scheduler command. Leave all timer and clock logic intact.
        source=(WAKE/'wake.sh').read_text().replace('export PATH=', 'systemctl(){ echo "$*" >> "$HOME/events"; }\nexport PATH=')
        script.write_text(source)
        script.chmod(0o700)
        def invoke(*args):
            return subprocess.check_output([str(script),*args],env={'HOME':str(self.home)},text=True)
        invoke('install')
        self.assertFalse((directory/'next').exists())
        timer=self.home/'.config/systemd/user/claude-wake.timer'
        self.assertIn('*:*:00 UTC',timer.read_text())
        self.assertIn('wake.py auto',timer.with_suffix('.service').read_text())
        events=self.home/'events'
        self.assertIn('enable claude-wake.timer',events.read_text())
        invoke('disable')
        before=events.read_bytes()
        invoke('install')
        self.assertEqual(before,events.read_bytes())
        invoke('install','18:11','UTC')
        self.assertEqual(datetime.fromtimestamp(int((directory/'next').read_text()),timezone.utc).strftime('%H:%M'),'18:11')
        self.assertIn('wake.py tick',timer.with_suffix('.service').read_text())

    def test_unix_worker_modes(self):
        with patch.object(sys,'path',[str(WORKER),*sys.path]),patch.object(Path,'home',return_value=self.home):
            import wake_setup,desktop
            installer=runpy.run_path(str(WORKER/'install.py'))
            for mac in (False,True):
                with patch.object(sys,'platform','darwin' if mac else 'linux'), \
                     patch.dict(installer['main'].__globals__,preflight=lambda mac:None,install=lambda *a:None,
                                enable_linux=lambda parser:None),patch.object(desktop,'engine',return_value=['docker']), \
                     patch.object(desktop,'launch'),patch.object(subprocess,'run') as run, \
                     patch.object(subprocess,'check_output',return_value='ok'),patch.object(wake_setup,'install') as schedule, \
                     patch.object(os,'umask'):
                    def invoke(*args):
                        with patch.object(sys,'argv',['install.py',*args]):installer['main']()
                    invoke('--check-only')
                    run.assert_not_called()
                    args=['example-dev','sample','owner/sample']
                    invoke('--skip-claudewake',*args)
                    schedule.assert_not_called()
                    invoke(*args)
                    schedule.assert_called_once_with(VPS.parent,mac)

    def test_unix_timers_and_preservation(self):
        setup=runpy.run_path(str(WORKER/'wake_setup.py'))
        for mac in (True,False):
            home=self.home/('mac' if mac else 'linux')
            with patch.object(Path,'home',return_value=home),patch.object(os,'getuid',return_value=501,create=True), \
                 patch.object(sys,'executable','/usr/bin/python3'),patch.object(subprocess,'run') as run:
                setup['install'](VPS.parent,mac)
                root=home/'.claude/shared/wake'
                self.assertEqual((root/'wake.py').read_bytes(),(WAKE/'wake.py').read_bytes())
                self.assertFalse((root/'next').exists())
                if mac:
                    unit=home/'Library/LaunchAgents/dev.claude.wake.plist'
                    data=plistlib.loads(unit.read_bytes())
                    self.assertEqual(data['StartInterval'],60)
                    self.assertEqual(data['ProgramArguments'][-2:],['auto','--local'])
                    self.assertEqual(run.call_args.args[0],['launchctl','bootstrap','gui/501',str(unit)])
                else:
                    unit=home/'.config/systemd/user/claude-wake.timer'
                    self.assertIn('*:*:00 UTC',unit.read_text())
                    self.assertIn('wake.py auto --local',unit.with_suffix('.service').read_text())
                    self.assertEqual(run.call_args.args[0][-3:],['enable','--now',unit.name])
                # An existing unit, including a disabled one, must remain untouched.
                unit.write_text('custom')
                run.reset_mock()
                setup['install'](VPS.parent,mac)
                self.assertEqual(unit.read_text(),'custom')
                run.assert_not_called()

    def test_unix_install_rollback(self):
        setup=runpy.run_path(str(WORKER/'wake_setup.py'))
        with patch.object(Path,'home',return_value=self.home),patch.object(os,'getuid',return_value=501,create=True), \
             patch.object(subprocess,'run',side_effect=subprocess.CalledProcessError(1,'launchctl')):
            self.assertRaises(subprocess.CalledProcessError,setup['install'],VPS.parent,True)
            self.assertFalse((self.home/'Library/LaunchAgents/dev.claude.wake.plist').exists())
            self.assertFalse((self.home/'.claude/shared/wake/wake.py').exists())

    def test_mac_session_and_local_cli(self):
        wake=runpy.run_path(str(WAKE/'wake.py'))
        with patch.dict(wake['alive'].__globals__,WINDOWS=False,HOME=self.home), \
             patch.object(os,'getuid',return_value=501,create=True),patch.object(sys,'platform','darwin'), \
             patch.object(subprocess,'check_output') as ps:
            ps.return_value=' 501 /Applications/Code App/claude\n'
            self.assertTrue(wake['alive'](42))
            ps.return_value=' 502 /usr/local/bin/claude\n'
            self.assertFalse(wake['alive'](42))
            ps.return_value=' 501 /bin/bash\n'
            self.assertFalse(wake['alive'](42))
            self.assertRaises(SystemExit,wake['cli'])
            binary=self.home/'.vscode/extensions/anthropic.claude-code-1/resources/native-binary/claude'
            binary.parent.mkdir(parents=True)
            binary.touch(mode=0o700)
            with patch.dict(wake['cli'].__globals__,LOCAL=True),patch.object(os,'access',return_value=True):
                self.assertEqual(wake['cli'](),[str(binary)])
                guard=self.home/'.config/systemd/user/claudedev.slice'
                guard.parent.mkdir(parents=True)
                guard.touch()
                self.assertRaises(SystemExit,wake['cli'])

    @unittest.skipUnless(sys.platform=='linux','requires Linux')
    def test_five_hours_and_no_replay(self):
        wake=runpy.run_path(str(WAKE/'wake.py'))
        due=self.home/'next'
        due.write_text('10000')
        seen=[]
        with patch.dict(wake['tick'].__globals__,BASE=self.home,fire=lambda:seen.append(1)):
            for t in (9999,10000,10002,28000,47000):
                with patch.object(time,'time',return_value=t):wake['tick']()
        self.assertEqual(seen,[1,1])
        self.assertEqual(due.read_text(),'64000')


class ResetWatcher(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        self.base=root/'shared/wake'
        self.sessions=root/'sessions'
        self.sessions.mkdir()
        self.project=root/'projects/sample'
        self.project.mkdir(parents=True)
        self.wake=runpy.run_path(str(WAKE/'wake.py'))
        self.wake['fire'].__globals__.update(CLAUDE=root,BASE=self.base,alive=lambda pid:pid==42,
                                             cli=lambda:['mock-claude'])
        self.reset=1800000000
        clock=patch.object(time,'time',return_value=self.reset)
        self.now=clock.start()
        self.addCleanup(clock.stop)
        runner=patch.object(subprocess,'run',return_value=subprocess.CompletedProcess([],0,b'SENT'))
        self.run=runner.start()
        self.addCleanup(runner.stop)

    def session(self,i=1,name='one',kind='five_hour',age=7200):
        sid=f'00000000-0000-0000-0000-{i:012d}'
        data=dict(pid=42,kind='interactive',sessionId=sid,name=name)
        (self.sessions/f'{i}.json').write_text(json.dumps(data))
        info=dict(status='rejected',resetsAt=self.reset,rateLimitType=kind)
        event=dict(type='assistant',isApiErrorMessage=True,error='rate_limit',sessionId=sid,
                   timestamp=datetime.fromtimestamp(self.reset-age,timezone.utc).isoformat(),
                   quotaLimits=info,apiErrorParams={'rate_limit_info':info.copy()})
        path=self.project/(sid+'.jsonl')
        path.write_text(json.dumps(event)+'\n')
        return path,event

    def auto(self):
        self.wake['fire'](manual=False)

    def test_wait_until_reset_then_batch_once(self):
        self.auto()  # no login and no sessions
        self.session()
        self.session(2,'two')
        p,_=self.session(3,'already resumed')
        with p.open('a') as f:f.write('{"type":"assistant","message":"done"}\n')
        self.now.return_value=self.reset-1
        self.auto()
        self.run.assert_not_called()
        self.now.return_value=self.reset
        self.auto()
        self.auto()
        self.run.assert_called_once()
        prompt=self.run.call_args.args[0][2]
        self.assertEqual(sorted(json.loads(prompt[prompt.index('{'):])['recipients']),['one','two'])
        self.assertIn('recipients=2',(self.base/'wake.log').read_text())
        self.assertNotIn('one',(self.base/'wake.log').read_text())

    def test_weekly_reset_and_bounded_read(self):
        path,event=self.session(kind='seven_day',age=6*86400)
        event.pop('quotaLimits')
        path.write_text('{"type":"user","text":"'+('x'*2050000)+'"}\n'+json.dumps(event)+'\n'+
                        '{"type":"system","text":"'+('y'*33000)+'"}\n')
        self.now.return_value=self.reset-86400
        self.auto()
        self.run.assert_not_called()
        self.now.return_value=self.reset+60
        self.auto()
        self.run.assert_called_once()

    def test_skip_unknown_conflicting_invalid_and_stale(self):
        path,event=self.session()
        for bad in (None,False,'1800000000',self.reset+1,self.reset+80000,self.reset*1000):
            event['quotaLimits']['resetsAt']=bad
            path.write_text(json.dumps(event))
            self.auto()
        for kind in ('unknown','five_hour'):
            path,event=self.session(kind=kind,age=86400)
            self.auto()
        path,event=self.session()
        event.pop('quotaLimits')
        event.pop('apiErrorParams')
        path.write_text(json.dumps(event))
        self.auto()
        self.session()
        self.now.return_value=self.reset+901
        self.auto()
        self.run.assert_not_called()

    def test_skip_busy_duplicate_and_closed_sessions(self):
        self.session(1,'same')
        self.session(2,'SAME')
        self.session(3,'')
        self.session(4,'closed')
        (self.sessions/'4.json').unlink()
        path,_=self.session(5,'busy')
        sub=path.with_suffix('')/'subagents'
        sub.mkdir(parents=True)
        (sub/'child.jsonl').write_text(json.dumps(dict(type='assistant',
                     timestamp=datetime.fromtimestamp(self.reset-20,timezone.utc).isoformat())))
        os.utime(sub/'child.jsonl',(self.reset,self.reset))
        self.auto()
        self.run.assert_not_called()

    def test_timeout_does_not_resend(self):
        self.session()
        self.run.side_effect=subprocess.TimeoutExpired('sender',300)
        self.auto()
        self.auto()
        self.run.assert_called_once()
        self.assertIn('failed',(self.base/'wake.log').read_text())


if __name__=='__main__':unittest.main()
