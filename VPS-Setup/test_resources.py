"""Offline tests for the Claude slice and optional MCP runtime."""
import base64
import hashlib
import os
from pathlib import Path
import runpy
import select
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent
CPU = runpy.run_path(str(ROOT / 'claude-cpu.py'))
LINUX = sys.platform == 'linux'


class Allocation(unittest.TestCase):
    def test_limits_and_pressure(self):
        quota = CPU['target']
        for budget in (35, 100, 450):
            base, high = budget * 65 // 100, budget * 90 // 100
            self.assertEqual(quota(base, high, 900, 10, 1200, 1, 0, 0, 99), high)
            self.assertEqual(quota(base, high, 900, 10, 650, 1, 0, 0, 99), base)
            for stats in [(20, 1000, 0, 0, 0, 99), (190, 450, 1, 0, 0, 99),
                          (150, 850, 21, 0, 0, 99), (170, 800, 3, 5, 0, 99),
                          (155, 800, 3, 0, 18, 99), (150, 810, 3, 0, 1, 45)]:
                self.assertEqual(quota(base, high, stats[0], 2, *stats[1:]), base * 3 // 4)

    def test_slow_rise_fast_backoff(self):
        decide = CPU['decision']
        state = (65, None, 0)
        for wanted, expected in [(90, 65), (90, 65), (65, 65), (90, 65), (90, 65),
                                 (90, 90), (48, 48), (65, 48), (65, 48), (65, 65)]:
            state = decide(state[0], wanted, *state[1:])
            self.assertEqual(state[0], expected)

    def test_installer_renders_service(self):
        source = (ROOT / 'protect-vps.sh').read_text(encoding='utf8')
        block = source[source.index("cpu=home/"):source.index('guard_src=base64')]
        files = {}
        for name, filename in [('CPU','claude-cpu.py'), ('POOL','claude-mcp-pool.py'),
                               ('HOST','claude-mcp-host.mjs')]:
            data = base64.b64encode((ROOT / filename).read_bytes()).decode()
            block = block.replace('INSERT_' + name + '_BASE64', data)
        with tempfile.TemporaryDirectory() as d:
            env = dict(home=Path(d), unit=Path(d)/'claudedev.slice', base64=base64,
                       put=lambda path,data,*args: files.update({path.name:data}),
                       claude_cpu=65, account_cpu=100)
            exec(block, env)
        self.assertEqual(len(files), 4)
        service = files['claude-cpu.service']
        self.assertIn('claudedev.slice 65 100', service)
        self.assertIn('set-property --runtime claudedev.slice CPUQuota=65%%', service)
        with self.assertRaises(ValueError):
            CPU['unit']('bad.slice\nOther=1', 10, 20)


@unittest.skipUnless(LINUX, 'Linux Unix-domain transport')
class Pool(unittest.TestCase):
    def test_identity_and_permissions(self):
        pool = runpy.run_path(str(ROOT / 'claude-mcp-pool.py'))
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            directory = pool['private_dir'](root)
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
            key = pool['identity']
            first = key(directory, ['node'], {'TOKEN': 'first'})
            self.assertNotEqual(first, key(directory, ['node'], {'TOKEN': 'second'}))
            self.assertNotEqual(first, key(directory, ['other'], {'TOKEN': 'first'}))
            self.assertNotIn('first', first.name)
            directory.chmod(0o755)
            with self.assertRaises(ValueError):
                pool['private_dir'](root)

    def test_pinned_profile_is_specific_idempotent_and_reversible(self):
        import json
        pool = runpy.run_path(str(ROOT / 'claude-mcp-pool.py'))
        configure = pool['configure']
        with tempfile.TemporaryDirectory() as d:
            home = Path(d).resolve()
            root = home / '.claude/plugins/cache/example/demo/1'
            profile = dict(plugin='example/demo/1', server='demo', version='1',
                           module='server.mjs', factory='start', args=['mcp'],
                           sha256=hashlib.sha256(b'module').hexdigest())
            configure(home, [profile])
            self.assertFalse(root.exists())
            root.mkdir(parents=True)
            path = root / '.mcp.json'
            entry = root / 'server.mjs'
            entry.write_bytes(b'module')
            plain = {'command':'node', 'args':['${CLAUDE_PLUGIN_ROOT}/server.mjs','mcp']}
            initial = {'mcpServers':{'demo': plain, 'extra': {'command':'other'}}}
            path.write_text(json.dumps(initial))
            configure(home, [profile])
            first = path.stat().st_ino
            configure(home, [profile])
            self.assertEqual(first, path.stat().st_ino)
            self.assertEqual(json.loads(path.read_bytes())['mcpServers']['demo']['args'][-1], 'mcp')
            entry.write_bytes(b'changed')
            with self.assertRaises(ValueError):
                configure(home, [profile])
            configure(home, [profile], restore=True)
            self.assertEqual(json.loads(path.read_bytes()), initial)
            with self.assertRaises(ValueError):
                configure(home, [dict(profile, module='../server.mjs')])
            plain['env'] = {'keep':'me'}
            entry.write_bytes(b'module')
            path.write_text(json.dumps(initial))
            with self.assertRaises(ValueError):
                configure(home, [profile])
            self.assertEqual(json.loads(path.read_bytes()), initial)

    def test_shared_host_independent_clients(self):
        # Only substitute systemd and the runtime directory in the Linux test container.
        script = """
import runpy,sys
main = runpy.run_path(sys.argv.pop(1))['main']
main.__globals__['scope'] = lambda: []
main.__globals__['private_dir'] = lambda root: root.__class__.cwd()
main()
"""
        with tempfile.TemporaryDirectory() as d:
            module = Path(d)/'fixture.mjs'
            module.write_text("""
function start({stdin,stdout,env}) {
  let count = 0;
  stdin.on('data', data => stdout.write([process.pid, ++count, String(data).trim(),
      env.CLAUDE_CODE_MESSAGING_TOKEN || 'absent'].join(' ') + '\\n'));
  return { close() {} };
}
throw Error("CLI should never execute");
""")
            cmd = [sys.executable,'-IS','-c',script,str(ROOT/'claude-mcp-pool.py'),
                   '--sha256',hashlib.sha256(module.read_bytes()).hexdigest(),
                   '--factory','start','--version','1','--footer','throw Error("CLI should never execute");',
                   '--','node',str(module)]
            def open_client(i):
                return subprocess.Popen(cmd, cwd=d, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        env=dict(os.environ, CLAUDE_CODE_MESSAGING_TOKEN=str(i)))
            def request(p, label, count):
                p.stdin.write((label+'\n').encode())
                p.stdin.flush()
                self.assertTrue(select.select([p.stdout], [], [], 10)[0])
                result = p.stdout.readline().decode().strip().split()
                self.assertEqual(result[1:], [str(count), label, 'absent'])
                return result[0]
            with open_client(1) as a, open_client(2) as b:
                try:
                    first = request(a,'one',1)
                    self.assertEqual(request(b,'two',1), first)
                    a.stdin.close()
                    a.wait(timeout=4)
                    self.assertEqual(request(b,'three',2), first)
                finally:
                    a.stdin.close()
                    b.stdin.close()
            for _ in range(50):
                if not list(Path(d).glob('*.sock')):
                    break
                time.sleep(0.1)
            self.assertFalse(list(Path(d).glob('*.sock')))
            module.write_text('throw Error("changed");')
            bad = subprocess.run(cmd, cwd=d, capture_output=True, timeout=5)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn(b'module changed', bad.stderr)
