"""Local policy regression tests. Run on Windows or Linux, never execute project commands."""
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

from guard import blocked, format_command

root = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('fmt',root/'local-format.py')
fmt = importlib.util.module_from_spec(spec)
if sys.platform=='win32':
    with patch.dict(sys.modules,fcntl=types.SimpleNamespace(LOCK_EX=2,LOCK_NB=4,flock=None)):
        spec.loader.exec_module(fmt)
else:
    spec.loader.exec_module(fmt)


class Format(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.repo = self.home/'repo'
        self.repo.mkdir()
        (self.repo/'.git').mkdir()
        self.path = self.repo/'file.ts'
        self.original = b'const x=1\n'
        self.path.write_bytes(self.original)
        for item in (patch.object(fmt,'HOME',self.home),patch.object(fmt,'STORE',self.home),
                     patch.object(os,'getuid',return_value=self.path.stat().st_uid,create=True)):
            item.start()
            self.addCleanup(item.stop)

    def test_rewrite(self):
        for cmd in ['biome format --write file.ts', 'pnpm biome format file.ts --write',
                    'npx biome format --write file.ts', 'pnpm exec biome format --write file.ts',
                    './node_modules/.bin/biome format --write file.ts']:
            self.assertEqual(format_command(cmd),'"$HOME/.local/bin/local-format" --expect=biome --write file.ts')
        event = {'tool_name':'Bash','tool_input':{'command':"cd /home/dev/p && pnpm exec biome format 'a b.ts'",'timeout':95000}}
        out = subprocess.check_output([sys.executable,'-B',str(root/'guard.py')],input=json.dumps(event).encode())
        hook = json.loads(out)['hookSpecificOutput']
        self.assertNotIn('permissionDecision',hook)
        self.assertEqual(hook['updatedInput']['timeout'],95000)
        self.assertEqual(hook['updatedInput']['command'],'''cd -- /home/dev/p && "$HOME/.local/bin/local-format" --expect=biome 'a b.ts' '''.rstrip())

    def test_prettier_rewrite(self):
        for cmd in ['prettier --write page.astro', 'pnpm exec prettier page.astro --write',
                    'npx prettier --write page.astro','./node_modules/.bin/prettier --write page.astro']:
            self.assertEqual(format_command(cmd),'"$HOME/.local/bin/local-format" --expect=prettier --write page.astro')
        self.assertEqual(format_command('prettier --check f.ts'),'"$HOME/.local/bin/local-format" --expect=prettier f.ts')
        for cmd in ['prettier --write .','prettier --check *.ts','prettier --plugin ./plugin.js app.ts',
                    'prettier --config foo.json app.ts','prettier --write a.ts b.ts',
                    'pnpm exec prettier --write x.ts && npm test','prettier --write "$(npm test).ts"']:
            self.assertIsNone(format_command(cmd),cmd)
            self.assertTrue(blocked(cmd),cmd)
        self.assertFalse(blocked('grep -n "prettier --write ." README.md'))

    def test_locks_and_nested_packages(self):
        (self.repo/'package.json').write_text('{"devDependencies":{"@biomejs/biome":"^2.5.0"}}')
        sub=self.repo/'packages'/'web'
        sub.mkdir(parents=True)
        (sub/'package.json').write_text('{"devDependencies":{"prettier":"^3.4.2"}}')
        (sub/'.prettierrc.yml').write_text('singleQuote: true')
        (self.repo/'pnpm-lock.yaml').write_text("""importers:
  .:
    devDependencies:
      '@biomejs/biome':
        specifier: ^2.5.0
        version: 2.5.15
  packages/web:
    devDependencies:
      prettier:
        specifier: ^3.4.2
        version: 3.10.2
  packages/other:
    dependencies:
      prettier:
        specifier: ^3.4.2
        version: 3.4.2
""")
        self.assertEqual(fmt.choose(self.repo,self.path)[:2],('biome','2.5.15'))
        self.assertEqual(fmt.choose(self.repo,sub/'index.ts')[:3],('prettier','3.10.2',sub/'.prettierrc.yml'))

    def test_prettier_npm_and_package_settings(self):
        pkg=self.repo/'package.json'
        pkg.write_text('{"prettier":{"semi":false},"devDependencies":{"prettier":"^3.4.2"}}')
        (self.repo/'package-lock.json').write_text('{"packages":{"node_modules/prettier":{"version":"3.4.2"}}}')
        self.assertEqual(fmt.choose(self.repo,self.path),('prettier','3.4.2',pkg,None))

    def test_ambiguous_or_unsupported_config(self):
        pkg=self.repo/'package.json'
        self.assertRaises(SystemExit,fmt.choose,self.repo,self.path)
        data={'devDependencies':{'prettier':'3.4.2','@biomejs/biome':'2.6.9'}}
        pkg.write_text(json.dumps(data))
        self.assertRaises(SystemExit,fmt.choose,self.repo,self.path)
        data['scripts']={'format':'prettier --write .'}
        pkg.write_text(json.dumps(data))
        self.assertEqual(fmt.choose(self.repo,self.path)[:2],('prettier','3.4.2'))
        (self.repo/'prettier.config.js').write_text("throw new Error('never execute')")
        self.assertRaises(SystemExit,fmt.choose,self.repo,self.path)
        self.assertEqual(self.path.read_bytes(),self.original)

    def test_explicit_command_cannot_change_engine(self):
        (self.repo/'package.json').write_text('{"devDependencies":{"prettier":"3.4.2"}}')
        with patch.object(sys,'argv',['local-format','--expect=biome','--write',str(self.path)]), \
             patch.object(fmt,'slot',return_value=contextlib.nullcontext()), \
             patch.object(fmt,'format_bytes') as runner,patch.object(os,'umask'):
            self.assertRaisesRegex(SystemExit,'differs',fmt.main)
            runner.assert_not_called()

    def test_denials(self):
        for cmd in ['pnpm format','pnpm exec biome format --write .','biome check --write file.ts',
                    'biome format --write file.ts b.ts','biome format --write *.ts','biome format src/',
                    'biome format --write "$(pnpm test).ts"','biome format --write file.ts && pnpm test',
                    'biome format file.ts > a.ts','biome format --write ../file.ts',
                    'npx biome format --config-path=a.json x.ts','biome format --write --changed x.ts',
                    'biome format a.ts\nnpm install','biome format --write file.ts | cat']:
            self.assertIsNone(format_command(cmd),cmd)
            self.assertTrue(blocked(cmd),cmd)
        self.assertFalse(blocked('local-format --write src/file.ts'))

    def test_source(self):
        self.assertEqual(fmt.source(str(self.path))[:2],(self.repo,self.path))
        secret = self.repo/'.env.json'
        secret.write_text('{}')
        large = self.repo/'large.ts'
        large.write_bytes(b'x'*(fmt.LIMIT+1))
        invalid = self.repo/'folder.ts'
        invalid.mkdir()
        self.assertRaises(SystemExit,fmt.source,str(large))
        for p in [secret,invalid,self.repo,self.home/'x.txt',self.repo/'x'/'..'/'file.ts']:
            self.assertRaises(SystemExit,fmt.source,str(p))
        if sys.platform!='win32':
            link = self.repo/'link.ts'
            link.symlink_to(self.path)
            self.assertRaises(SystemExit,fmt.source,str(link))
        os.link(self.path,self.repo/'hard.ts')
        self.assertRaises(SystemExit,fmt.source,str(self.path))

    def test_worktree_and_pin(self):
        nested=self.repo/'nested'
        nested.mkdir()
        (nested/'.git').write_text('gitdir: example')
        test=nested/'demo.ts'
        test.touch()
        self.assertEqual(fmt.source(str(test))[0],nested)
        (nested/'pnpm-lock.yaml').write_text("      '@biomejs/biome':\n        specifier: ^2.6.7\n        version: 2.6.9\n")
        self.assertEqual(fmt.version(nested),'2.6.9')
        (self.repo/'package.json').write_text('{"devDependencies":{"@biomejs/biome":"^2.5.15"}}')
        self.assertRaises(SystemExit,fmt.version,self.repo)
        (self.repo/'package-lock.json').write_text('{"packages":{"node_modules/@biomejs/biome":{"version":"2.5.15"}}}')
        self.assertEqual(fmt.version(self.repo),'2.5.15')

    def test_capacity(self):
        ok=[1600,300,.5,.1,10,500]
        for available in [768,820,1024,1600]:
            self.assertFalse(fmt.constraints(available,*ok[1:]))
        for i,low in enumerate([767,191,.29,1,20,127]):
            sample=ok.copy()
            sample[i]=low
            self.assertTrue(fmt.constraints(*sample))

    def test_import_assist_preview(self):
        exe=self.home/'biome-2.5.15'
        exe.touch(mode=0o700)
        with patch.object(fmt.subprocess,'run') as run:
            run.return_value=subprocess.CompletedProcess([],0,b'const x = 1;\n',b'')
            fmt.format_bytes(self.repo,self.path,self.original,('biome','2.5.15',None,None),True)
            cmd=run.call_args.args[0]
            self.assertEqual(cmd[-5:],['check','--write','--linter-enabled=false',
                '--only=assist/source/organizeImports','--stdin-file-path=file.ts'])
            self.assertIn('MemoryMax=128M',cmd)
            self.assertNotIn(str(self.path),cmd)
            self.assertEqual(run.call_args.kwargs['input'],self.original)
            self.assertEqual(self.path.read_bytes(),self.original)
            for choice in [('prettier','3.4.2',None,None),('biome','1.9.4',None,None)]:
                self.assertRaises(SystemExit,fmt.format_bytes,self.repo,self.path,self.original,choice,True)
            run.assert_called_once()

    def test_busy_then_available(self):
        with patch.object(fmt.fcntl,'flock',side_effect=[BlockingIOError(),None]), \
             patch.object(fmt,'blockers',side_effect=[['busy'],[]]) as sample, \
             patch.object(fmt.time,'sleep') as sleep, contextlib.redirect_stderr(io.StringIO()):
            with fmt.slot(self.repo):
                self.assertEqual(sample.call_count,2)
                self.assertEqual(sleep.call_count,2)

    def test_timeout(self):
        with patch.object(fmt.fcntl,'flock'),patch.object(fmt,'blockers',return_value=['host RAM 640 < 768 MiB']), \
             patch.object(fmt.time,'monotonic',side_effect=[0,1,62]),patch.object(fmt.time,'sleep'), \
             contextlib.redirect_stderr(io.StringIO()),self.assertRaisesRegex(SystemExit,'640 < 768 MiB'):
            with fmt.slot(self.repo):
                self.fail('ran despite timeout')
        self.assertEqual(self.path.read_bytes(),self.original)

    def test_review_and_write(self):
        before=fmt.inspect_file(self.path,fmt.LIMIT)
        formatted=b'const x = 1;\n'
        with self.assertRaises(SystemExit),contextlib.redirect_stdout(io.StringIO()):
            fmt.apply(self.path,before,self.original,formatted,False)
        self.assertEqual(self.path.read_bytes(),self.original)
        with contextlib.redirect_stdout(io.StringIO()):
            fmt.apply(self.path,before,self.original,formatted,True)
        self.assertEqual(self.path.read_bytes(),formatted)
        self.path.write_bytes(b'newer edits\n')
        self.assertRaises(SystemExit,fmt.apply,self.path,before,self.original,formatted,True)
        self.assertEqual(self.path.read_bytes(),b'newer edits\n')

    def test_failure_preserves_source(self):
        (self.repo/'biome.json').write_text('{}')
        exe=self.home/'biome-2.6.7'
        exe.touch(mode=0o700)
        with patch.object(fmt,'version',return_value='2.6.7'),patch.object(fmt.subprocess,'run') as run:
            run.return_value=subprocess.CompletedProcess([],0,b'',b'')
            self.assertRaises(SystemExit,fmt.format_bytes,self.repo,self.path,self.original)
            cmd=run.call_args.args[0]
            for flag in ['MemoryMax=128M','RuntimeMaxSec=10s','CPUQuota=25%','--stdin-file-path=file.ts']:
                self.assertIn(flag,cmd)
            self.assertNotIn('--write',cmd)
            self.assertEqual(self.path.read_bytes(),self.original)

if __name__=='__main__':
    unittest.main()
