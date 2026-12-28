"""Exercise installed Unix hooks without SSH, real user settings or live jobs."""
import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
LINUX = ROOT / 'Linux-Worker'
SOURCE = LINUX / 'queue_permissions.py'
PERMS = runpy.run_path(str(SOURCE))


def event(text, mode='acceptEdits'):
    return dict(tool_name='Bash', permission_mode=mode, tool_input=dict(command=text))


@unittest.skipUnless(os.name == 'posix', 'Unix permissions')
class Permissions(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix='queue test ')
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.cfg = self.home/'.claude/settings.json'
        self.cfg.parent.mkdir()
        self.other = {'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': 'guard'}]}
        self.original = {'hooks': {'PreToolUse': [self.other]}, 'permissions': {'ask': ['Bash(other)']}}
        self.cfg.write_text(json.dumps(self.original))
        self.cfg.chmod(0o600)
        self.worker = self.home/'.local/share/claude-worker'
        self.relay = self.home/'.local/share/claude-checks'
        runpy.run_path(str(LINUX/'install.py'))['install'](
            ROOT, self.worker, 'dev', 'demo', 'owner/demo', 'auto', 3072)
        self.relay.mkdir()
        shutil.copyfile(SOURCE, self.relay/SOURCE.name)
        self.bin = self.home/'.local/bin'
        self.bin.mkdir()
        for name in ('local-check', 'local-format', 'local-stage'):
            path = self.bin/name
            path.write_text('import sys\nprint(sys.argv[1])\n')
            path.chmod(0o700)

    def decision(self, command, role='relay', mode='acceptEdits'):
        return PERMS['decision'](event(command, mode), self.home, role)

    def allowed(self, command, role='relay', mode='acceptEdits'):
        decision = self.decision(command, role, mode)
        self.assertIsNotNone(decision, command)
        output = decision['hookSpecificOutput']
        self.assertEqual(output['permissionDecision'], 'allow')
        return shlex.split(output['updatedInput']['command'])

    def test_public_relay_surface(self):
        for action in ('', 'queue', 'queue json', 'workers', 'capacity', 'status', 'priority 0123456789abcdef 80',
                       'check --size large --priority 80 --wake --fail-fast', 'test', 'lint', 'typecheck',
                       'build', 'php', 'js', 'incident', 'layout', 'docker auto', 'run', 'run node-test "a b.mjs"',
                       'logs 0123456789abcdef --tests 2', 'inbox', 'ack a', 'follow a', 'notify a wake',
                       'cancel a', 'register demo owner/repo npm 3072'):
            result = self.allowed('local-check '+action)
            self.assertEqual(result[3:], [str(self.bin/'local-check'), *shlex.split(action)])
        for cmd in ('~/.local/bin/local-check status', '"$HOME/.local/bin/local-check" status'):
            self.assertEqual(self.allowed(cmd)[-1], 'status')
        for action in ('start', 'stop', 'status', 'list', 'wait 10', '--profile one status', 'start --profile two'):
            self.allowed('local-stage '+action)
        for flags in ('--write', '--organize-imports --write', '--detect', ''):
            self.allowed('local-format '+flags+' foo.ts')
        self.assertEqual(self.allowed('local-check queue', mode='default'),
                         self.allowed('local-check queue', mode='auto'))

    def test_worker_surface(self):
        runner = 'python3 ~/.local/share/claude-worker/runner.py '
        for action in ('queue --host local', 'mode balanced', 'list', 'status',
                       'priority 0123456789abcdef 42 --host dev', 'submit demo lint'):
            args = self.allowed(runner+action, 'worker')
            self.assertEqual(args, [sys.executable, '-E', '-s', '-B', '-S',
                                    str(self.worker/'runner.py'), *shlex.split(action)])
        for action in ('check', 'queue --host local', 'serve'):
            self.allowed('python3 -I -B "$HOME/.local/share/claude-worker/worker.py" '+action, 'worker')
        # Actually execute the rewritten read-only command with the installed imports.
        cmd = self.allowed(runner+'list', 'worker')
        self.assertEqual(subprocess.check_output(cmd, text=True, cwd=self.home).strip(), 'demo')
        with patch.object(sys, 'platform', 'linux'), patch.object(Path, 'is_file', return_value=True):
            for op in ('start', 'stop', 'restart', 'is-active', 'status', 'is-enabled'):
                cmd = self.allowed('systemctl --user '+op+' claude-check-worker.service', 'worker')
                self.assertEqual(cmd, ['/usr/bin/systemctl', '--user', '--no-pager', op, 'claude-check-worker.service'])

    def test_unrelated_commands_and_private_protocol_stay_unapproved(self):
        for command in ('local-check _archive', 'local-check _claim', 'local-check docker-config',
                        'local-check layout-config', 'local-stage _exchange', 'local-stage --profile one _exchange',
                        'local-check check; id',
                        'local-check queue | head', 'local-check queue && id', 'local-check queue > out',
                        'local-check test $(id)', 'local-check test "x\ny"', 'local-check test ' + chr(96)+'id'+chr(96),
                        'local-check test $OTHER', 'local-check "test', 'local-check test &', 'sudo local-check',
                        '/tmp/local-check test', './local-check test', 'python3 -c "print(1)"', 'python3 /tmp/runner.py queue',
                        'python3 ~/.local/share/claude-worker/runner.py serve', 'systemctl --user restart other.service',
                        'systemctl --user stop claude-check-worker.service other', 'systemctl stop claude-check-worker.service'):
            for role in ('worker', 'relay'):
                self.assertIsNone(self.decision(command, role), command)
        self.assertIsNone(self.decision('local-check queue', 'worker'))
        for mode in ('plan', 'dontAsk', 'unknown'):
            self.assertIsNone(self.decision('local-check queue', mode=mode))
        sample = event('local-check queue')
        sample['tool_input']['dangerouslyDisableSandbox'] = True
        self.assertIsNone(PERMS['decision'](sample, self.home, 'relay'))
        tool = self.bin/'local-check'
        tool.chmod(0o777)
        self.assertIsNone(self.decision('local-check test'))
        tool.unlink()
        tool.symlink_to(self.bin/'local-stage')
        self.assertIsNone(self.decision('local-check test'))

    def test_worker_installer_requires_opt_in(self):
        install = runpy.run_path(str(LINUX/'install.py'))['main']
        calls = []
        def record(cmd, **kw):
            if 'queue_permissions.py' in ' '.join(cmd):
                calls.append(cmd)
        with patch.object(sys, 'path', [str(LINUX), *sys.path]), patch.object(sys, 'platform', 'linux'), \
             patch.object(Path, 'home', return_value=self.home), patch.object(os, 'umask'), \
             patch.dict(install.__globals__, preflight=lambda mac: None, enable_linux=lambda parser: None), \
             patch.object(subprocess, 'run', side_effect=record), patch.object(subprocess, 'check_output', return_value='ok'):
            def invoke(*options):
                with patch.object(sys, 'argv', ['install.py', '--skip-claudewake', *options]):
                    install()
            args = ['dev', 'demo', 'owner/demo']
            invoke('--allow-worker-commands', '--check-only')
            invoke(*args)
            self.assertEqual(calls, [])
            invoke('--allow-worker-commands', *args)
            self.assertEqual(calls, [[sys.executable, '-I', '-B', '-S', str(self.worker/SOURCE.name), 'enable']])

    def test_enable_disable_both_roles_and_run_real_hooks(self):
        env = dict(os.environ, HOME=str(self.home))
        def configure(folder, action):
            subprocess.run([sys.executable, '-I', '-B', '-S', str(folder/SOURCE.name), action],
                           check=True, env=env)
        for folder in (self.worker, self.relay):
            configure(folder, 'enable')
            configure(folder, 'enable')
        groups = json.loads(self.cfg.read_text())['hooks']['PreToolUse']
        self.assertEqual(len(groups), 3)
        self.assertEqual(groups[0], self.other)
        self.assertEqual(self.cfg.stat().st_mode & 0o777, 0o600)
        for group, command in zip(groups[1:], ('python3 ~/.local/share/claude-worker/runner.py list', 'local-check queue')):
            hook = shlex.split(group['hooks'][0]['command'])
            def evaluate(text):
                return subprocess.check_output(hook, input=json.dumps(event(text)), text=True, env=env)
            self.assertEqual(evaluate(command+'; id'), '')
            self.assertEqual(evaluate('git status'), '')
            output = json.loads(evaluate(command))['hookSpecificOutput']
            argv = shlex.split(output['updatedInput']['command'])
            result = subprocess.check_output(argv, text=True, env=env).strip()
            self.assertIn(result, ('demo', 'queue'))
        for folder in (self.relay, self.worker):
            configure(folder, 'disable')
        self.assertEqual(json.loads(self.cfg.read_text()), self.original)
        self.cfg.unlink()
        self.cfg.symlink_to(self.home/'unrelated')
        with self.assertRaises(SystemExit):
            PERMS['configure'](self.home, self.worker/SOURCE.name, True)


if __name__ == '__main__':
    unittest.main()
