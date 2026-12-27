import io, json, pathlib, sys, unittest
import os, subprocess, tempfile
import guard
from unittest.mock import patch
from guard import blocked, main, reason_for
base=pathlib.Path(__file__).resolve().parent
cases=json.loads((base/'guard-cases.json').read_text())
cases.extend([
 ('allow',r'''cd /work; grep -rn "\"snapshot\"\|command(\"snapshot\|name: \"snapshot\"" packages/cli/src --include=*.ts | grep -v test | head -3; grep -n "npx example-cli snapshot\b\|example-cli snapshot\`" docs/guide/snapshots.md | head -4; grep -n "async function moveHarness" -A25 packages/agents/src/retarget/run.test.ts | grep -n "provider\|target\|testPlan\|plan" | head'''),
 ('allow',"""cd /tmp/guard-new && python3 - <<'PYEOF'
p="claude-check-guard"
s=open(p).read()
a=''' segment = segment.replace('"', "").replace("'", "") '''
b=''' runs_inside = "$(" in segment or "`" in segment '''
assert s.count(a)==1
s=s.replace(a,b)
open(p,"w").write(s)
import json
c=json.load(open("/tmp/guard-cases/cases.json"))
c+= [["block",'grep "$(pnpm test)" file.txt'],["block",'git log --grep "`npx vitest`"'],["allow","gh issue view 433 --comments | grep -n vitest"]]
json.dump(c,open("/tmp/guard-cases/cases.json","w"),indent=1)
PYEOF
cd /tmp/guard-cases && python3 run_cases.py /tmp/guard-new/claude-check-guard cases.json | grep -E "FAIL|failures" """),
 ('block',"cat <<EOF\n$(pnpm test)\nEOF"),
 ('block',"cat <<'END' | bash\npnpm build\nEND"),
 ('block',"git commit -F - <<EOF\n`npx vitest`\nEOF"),
 ('block',"grep abc file; pnpm test"),
 ('block',"grep 'ok' file && bash -lc 'npm run build'"),
 ('block',r'grep "ok" <(pnpm typecheck)'),
 ('block',"grep x | xargs -r pnpm test"),
 ('block',"grep x && pnpm \\\n test"),
 ('block','rg --pre "npx vitest" pattern'),
 ('block',"sed '1e pnpm test' input"),
 ('allow',r"""cd /home/dev/memory && cat > local-format-imports.md <<'EOF'
Use Biome for formatting. Plain local-format keeps the import order.
EOF
sed -i '/^- \[local-check logs\]/a - [local-format imports](local-format-imports.md) use --organize-imports for Biome import order; local-check lint; 768 MiB RAM gate' MEMORY.md"""),
 ('allow',"sed -i -e '1i Use Biome for this file' README.md"),
 ('block',"sed -i '/abc/e pnpm test' MEMORY.md"),
 ('block',"sed -i 's/a/pnpm test/e' MEMORY.md"),
 ('block',"sed -i '1a use Biome\ne pnpm test' MEMORY.md"),
 ('block',"sed -i -e '1a note' -e 'e pnpm test' MEMORY.md"),
 ('block','sed -i "1a $(pnpm test)" MEMORY.md'),
 ('block','sed -i "1a `npx vitest`" MEMORY.md'),
 ('block',"sed -i '1a use Biome' MEMORY.md && pnpm build"),
 ('block',"git -c 'alias.c=!pnpm test' c"),
 ('block',"python3 - <<'END'\nimport os\nos.system('npm run build')\nEND"),
 ('allow',"git grep -n 'vitest' -- '*.ts'"),
 ('allow',r'''grep '$(pnpm test)' fixtures | grep -F '`npx vitest`' '''),
 ('allow','grep -F "\\$(pnpm test)" cases.json'),
 ('allow','rg -n "npx|pnpm test|tsc" src'),
 ('allow','local-check test && local-check status'),
 ('allow',"cat <<'END'\n$(pnpm test)\nEND"),
 ('allow',"git diff -- packages/cli/tests/test.ts"),
])
class ResourceGuard(unittest.TestCase):
 def test_additional_toolchains_in_source_and_standalone_guard(self):
    source=(base/'guard.py').read_text(encoding='utf8')
    rules=(base.parent/'Windows-Worker'/'workloads.py').read_text(encoding='utf8')
    embedded={'__name__':'standalone'}
    exec(compile(source.replace('# INSERT_WORKLOADS',rules),'standalone','exec'),embedded)
    for check in (blocked,embedded['blocked']):
        for command in ('./gradlew :lib:test','./mvnw verify','dotnet test','bundle exec rspec spec/auth_spec.rb',
                        'php vendor/bin/phpstan analyse','uv run ruff check src','python manage.py test',
                        'flutter test','mix test','cmake --build out','swift test','go vet ./...','cargo clippy',
                        'cd app && env CI=1 dart analyze','ctest --test-dir build','deno check main.ts'):
            with self.subTest(command=command):
                self.assertTrue(check(command))
        for command in ('git log --grep="bundle exec rspec"','rg "dotnet test" src','cat notes.md',
                        'local-check run phpstan','dotnet --info','go version','ruby -e "puts 1"'):
            with self.subTest(command=command):
                self.assertFalse(check(command))

 def test_existing_examples(self):
    for expected,command in cases:
        with self.subTest(command=command):
            self.assertEqual(blocked(command),expected=='block')

 def test_expensive_search(self):
    commands=[
      "for repo in one two; do for id in $(gh api list -q .id); do gh api item | grep -noiE '.{0,60}(one|two|x.{8}).{0,30}' | sed 's/a/b/' | head -3; done; done",
      "for id in 1 2; do gh api item | grep -n value; done",
      "gh api --paginate items | grep -i x | head",
      "grep -E '(a+)+' file", "rg '.*(a*)+' src", "grep -nR key /", "grep -r -e name .",
      'rg --hidden --no-ignore token "$HOME"', "rg --files /", "rg -g '*.ts' needle /",
      "cd /project && rg foo . | head", "timeout 5s grep -r abc ..",
      "bash -lc 'find / -type f'", "find . -type f", "du -ah /home", "tree ~",
      "ls -R /", "tar -cf out.tar /", "cat /dev/zero", "rg x node_modules",
      "cat files | xargs -P0 /usr/bin/grep foo", "xargs --max-procs=30 echo", "parallel echo",
    ]
    for cmd in commands:
        with self.subTest(cmd=cmd):
            self.assertIn("Narrow",reason_for(cmd) or "")
    for cmd in ["grep -F '.{0,60}(a|b).{0,30}' file", "grep -n '/' README.md",
                "git grep -F 'node_modules' -- src", "rg -n 'a|b' src",
                "rg --files -g '*.py' .", "find . -maxdepth 2 -name '*.ts'",
                "du -sh ./src", "gh api item --jq '.data[:4]'", "grep -n 'find /' guide.md",
                "xargs -P 2 echo", "printf '%s' 'grep -r key /'", "local-check inbox"]:
        with self.subTest(cmd=cmd):self.assertFalse(blocked(cmd))

 def test_tool_decisions(self):
    for tool,inputs,should_deny in [
        ('Grep',dict(pattern='foo',path='/'),True),
        ('Grep',dict(pattern='foo',head_limit=0),True),
        ('Grep',dict(pattern='foo',path='src'),False),
        ('Glob',dict(pattern='**/*'),True),
        ('Glob',dict(pattern='src/**/*.py'),False),
        ('Bash',dict(command='find / -type f'),True),
        ('Bash',dict(command='git grep -F text -- src'),False),
    ]:
        output=io.StringIO()
        with patch('sys.stdin',io.StringIO(json.dumps(dict(tool_name=tool,tool_input=inputs)))),patch('sys.stdout',output):
            main()
        if should_deny:
            self.assertEqual(json.loads(output.getvalue())['hookSpecificOutput']['permissionDecision'],'deny')
        else:self.assertEqual(output.getvalue(),'')

class GitHubWatchers(unittest.TestCase):
 def test_deferred_launch_only_for_literal_managed_watches(self):
    cmd='node ~/.local/bin/watch-github.mjs --repo demo/sample --except alice'
    item=dict(tool_name='Bash',tool_input={'command':cmd,'run_in_background':True},tool_use_id='req')
    with patch.object(sys,'platform','linux'),patch.object(guard,'watch_reason',return_value=None) as gate:
        for bad in [cmd+'; echo x',cmd+' && ls',cmd+' > file',cmd.replace('~/.local/bin','scripts'),
                    cmd+' --title "$(echo x)"',cmd+' --other yes']:
            self.assertIsNone(guard.managed_watch_args(bad))
        output=io.StringIO()
        with patch('sys.stdin',io.StringIO(json.dumps(item))),patch('sys.stdout',output):
            guard.main()
        gate.assert_called_once_with(cmd,'req',waiting=True)
        hook=json.loads(output.getvalue())['hookSpecificOutput']
        self.assertNotIn('permissionDecision',hook)
        self.assertTrue(hook['updatedInput']['run_in_background'])
        launch=guard.shlex.split(hook['updatedInput']['command'])
        self.assertEqual(guard.watch_target(launch),'demo/sample')
        self.assertEqual(launch[-5:],['--wait-watch','--repo','demo/sample','--except','alice'])
        with patch.object(guard,'watch_group'),patch.object(guard,'await_watch_slot') as slot,patch.object(guard.os,'execvp') as execute:
            guard.start_watch(launch[-4:])
            slot.assert_called_once()
            self.assertEqual(execute.call_args[0][1][-4:],launch[-4:])

 @unittest.skipUnless(sys.platform=='linux','Linux process ownership and locking')
 def test_deferred_start_rechecks_capacity_and_spaces_parallel_launches(self):
    import time
    with tempfile.TemporaryDirectory() as temp:
        root=pathlib.Path(temp)
        (root/'memory.high').write_text(str(1024*2**20))
        (root/'memory.max').write_text(str(1152*2**20))
        (root/'memory.current').write_text(str(1012*2**20))
        (root/'memory.pressure').write_text('some avg10=4.52 avg60=0.9 total=66')
        (root/'memory.stat').write_text(f'inactive_file {18*2**20}\nslab_reclaimable {100*2**20}\n')
        self.assertIn('headroom',guard.watch_capacity(root)[1])
        self.assertEqual(guard.watch_capacity(root,waiting=True),(4,None))
        now=[100]
        def tick(seconds):
            now[0]+=seconds
            if now[0]>=104:(root/'memory.pressure').write_text('some avg10=0.03 avg60=0.4 total=66')
        with patch.object(time,'sleep',side_effect=tick),patch.object(time,'monotonic',side_effect=lambda:now[0]):
            guard.await_watch_slot(root,root)
            self.assertEqual(now[0],104)
            guard.await_watch_slot(root,root)
            self.assertGreaterEqual(now[0],109)
            (root/'memory.pressure').write_text('some avg10=19.8 avg60=0.9 total=66')
            self.assertIn('pressure',guard.watch_capacity(root,waiting=True)[1])
            with self.assertRaisesRegex(SystemExit,'timed out'):
                guard.await_watch_slot(root,root,timeout=0)

 def test_recognize_launch_not_quoted_data(self):
    direct='node scripts/watch-github.mjs --repo Group/Sample --except me --title "two words"'
    for cmd in [direct,'cd /repo && '+direct,'PATH=/bin:$PATH nohup '+direct+' &',
                'timeout --signal TERM 1h '+direct,"bash -lc '"+direct+"'",
                'gh run watch 5 -R group/sample','gh pr checks 5 --repo=group/sample --watch',
                'gh webhook forward --repo=group/sample',
                '/bin/node ./scripts/watch-github.mjs --repo github.com/GROUP/sample.git']:
        with self.subTest(cmd=cmd):self.assertEqual(guard.watch_request(cmd),'group/sample')
    self.assertEqual(guard.watch_request('node scripts/watch-github.mjs --except me'),'@default')
    for cmd in ['gh pr view 80 --json comments','gh issue list','gh pr checks 5',
                'cat scripts/watch-github.mjs','node --check scripts/watch-github.mjs',
                'grep "watch-github" README.md',"echo '"+direct+"'",
                "gh issue comment 1 --body '"+direct+"'","git log --grep 'gh run watch'",
                'for n in 80 82; do gh pr view "$n" --json comments; done',
                'while read n; do gh pr view "$n"; done < ids',
                "cat <<'DOC'\n"+direct+"\nDOC"]:
        with self.subTest(cmd=cmd):self.assertIsNone(guard.watch_reason(cmd,'tool'))
    for cmd in [direct+' & '+direct,'while true; do '+direct+'; done',
                'while :; do gh pr list; sleep 10; done','watch -n 15 "gh run list"',
                'for repo in a b; do '+direct+'; done','xargs -n 1 '+direct]:
        self.assertIn('one GitHub watcher',guard.watch_reason(cmd,'tool'))

 def test_pretool_denial_preserves_normal_permissions(self):
    for tool in ['Bash','Monitor']:
        item=dict(tool_name=tool,tool_input={'command':'node scripts/watch-github.mjs'},tool_use_id='id')
        for refusal in ['Shared watcher limit reached.',None]:
            out=io.StringIO()
            with patch.object(guard,'watch_reason',return_value=refusal),patch('sys.stdin',io.StringIO(json.dumps(item))),patch('sys.stdout',out):
                main()
            if refusal:
                hook=json.loads(out.getvalue())['hookSpecificOutput']
                self.assertEqual(hook['permissionDecision'],'deny')
                self.assertEqual(hook['permissionDecisionReason'],refusal)
            else:self.assertFalse(out.getvalue())

 def test_plain_ssh_and_editor_share_the_managed_limit(self):
    with tempfile.TemporaryDirectory() as temp,patch.object(guard.os,'getuid',return_value=1000,create=True):
        root=pathlib.Path(temp)
        (root/'self').mkdir()
        account=root/'user.slice/user-1000.slice'
        manager=account/'user@1000.service'
        older=manager/'customdev.slice'
        older.mkdir(parents=True)
        (account/'pids.max').write_text('9983')
        (older/'memory.high').write_text(str(1024*2**20))
        (older/'pids.max').write_text('160')
        for launch in ['session-10.scope','user@1000.service/customdev.slice/run-1.scope']:
            (root/'self/cgroup').write_text('0::/user.slice/user-1000.slice/'+launch)
            self.assertEqual(guard.watch_group(root,root),older)
            self.assertEqual(guard.watch_capacity(guard.watch_group(root,root)),(4,None))
        managed=manager/'claudedev.slice'
        older.rename(managed)
        self.assertEqual(guard.watch_group(root,root),managed)

 def test_sizing_and_pressure(self):
    with tempfile.TemporaryDirectory() as root:
        d=pathlib.Path(root)
        self.assertEqual(guard.watch_capacity(d),(4,None))
        for memory,slots in [(640,2),(1024,4),(2048,8),(4096,8)]:
            (d/'memory.high').write_text(str(memory*2**20))
            self.assertEqual(guard.watch_capacity(d),(slots,None))
        (d/'pids.max').write_text('160')
        self.assertEqual(guard.watch_capacity(d),(4,None))
        (d/'pids.current').write_text('140')
        self.assertIn('tasks',guard.watch_capacity(d)[1])
        (d/'pids.current').write_text('80')
        (d/'memory.max').write_text(str(1024*2**20))
        (d/'memory.stat').write_text('anon 100\ninactive_file 0\n')
        (d/'memory.current').write_text(str(990*2**20))
        self.assertIn('memory',guard.watch_capacity(d)[1])
        (d/'memory.stat').write_text('inactive_file '+str(96*2**20))
        self.assertEqual(guard.watch_capacity(d),(4,None))
        (d/'memory.pressure').write_text('some avg10=12.34 avg60=1.2 total=100')
        self.assertIn('pressure',guard.watch_capacity(d)[1])

 def test_elastic_watcher_capacity(self):
    with tempfile.TemporaryDirectory() as root:
        d=pathlib.Path(root)
        def put(key,n):(d/key).write_text(str(n))
        put('memory.high',1024*2**20)
        put('memory.max',1152*2**20)
        put('memory.stat','inactive_file 0')
        put('pids.max',160)
        put('pids.current',64)
        put('memory.pressure','some avg10=0.01 avg60=0 total=10')
        self.assertEqual(guard.watch_capacity(d),(4,None)) # no current usage
        for used,limit in [(960,4),(896,5),(832,6),(640,7)]:
            put('memory.current',used*2**20)
            self.assertEqual(guard.watch_capacity(d,waiting=True),(limit,None))
        put('pids.current',20)
        self.assertEqual(guard.watch_capacity(d),(8,None))
        put('pids.current',113)
        self.assertEqual(guard.watch_capacity(d),(4,None))
        put('pids.current',60)
        put('memory.current',940*2**20)
        put('memory.stat','inactive_file '+str(192*2**20))
        put('memory.max',1080*2**20)
        self.assertEqual(guard.watch_capacity(d),(4,None)) # hard reserve
        put('memory.max',1152*2**20)
        put('memory.pressure','some avg10=1.0 avg60=0 total=10')
        self.assertEqual(guard.watch_capacity(d),(4,None))
        put('memory.pressure','some avg10=14.1 avg60=0 total=10')
        self.assertIn('pressure',guard.watch_capacity(d)[1])

 def test_reclaimable_cache_only_helps_at_a_soft_limit_under_low_pressure(self):
    with tempfile.TemporaryDirectory() as root:
        d=pathlib.Path(root)
        def memory(name,value):(d/('memory.'+name)).write_text(str(value*2**20))
        memory('high',1024)
        memory('max',1152)
        memory('current',1022)
        (d/'memory.stat').write_text(f'inactive_file {25*2**20}\nslab_reclaimable {90*2**20}\n')
        self.assertIn('Shared Claude group',guard.watch_capacity(d)[1])
        (d/'memory.pressure').write_text('some avg10=0.05 avg60=0.12 total=100')
        self.assertEqual(guard.watch_capacity(d),(4,None))
        memory('max',1100)
        self.assertIn('memory',guard.watch_capacity(d)[1])
        memory('max',1152)
        (d/'memory.pressure').write_text('some avg10=2.0 avg60=1.2 total=100')
        self.assertIn('memory',guard.watch_capacity(d)[1])
        (d/'memory.pressure').write_text('some avg10=0 avg60=0 total=100')
        (d/'memory.stat').write_text(f'inactive_file 0\nslab_reclaimable {256*2**20}\n')
        self.assertIn('memory',guard.watch_capacity(d)[1])

 @unittest.skipUnless(sys.platform=='linux','Linux process ownership and locking')
 def test_short_lived_watcher_releases_only_its_own_start(self):
    with tempfile.TemporaryDirectory() as temp:
        root=pathlib.Path(temp)
        folder=root/'state'
        def admit(ticket):
            return guard.reserve_watch('group/one',ticket,root,root,folder,now=100)
        self.assertIsNone(admit('initial'))
        owner,target,when,token,nonce=json.loads((folder/'starting.json').read_text())[0]
        self.assertFalse(guard.watch_started(folder,[owner,target,when,token]))
        self.assertIn('starting',admit('concurrent'))
        (folder/('started-'+target)).write_text(nonce)
        with patch.object(guard,'running_watches',return_value=[(owner,'group/one')]):
            self.assertIn('Already watching',admit('running'))
        self.assertIsNone(admit('after-wake'))
        self.assertIn('starting',admit('stale-marker'))

 @unittest.skipUnless(sys.platform=='linux','Linux process ownership and locking')
 def test_existing_watches_and_sessions(self):
    with tempfile.TemporaryDirectory() as root:
        folder=pathlib.Path(root)
        proc=folder/'proc'
        def add(pid,ppid,name,*args):
            d=proc/str(pid)
            d.mkdir(parents=True,exist_ok=True)
            (d/'comm').write_text(name)
            (d/'stat').write_text(str(pid)+' ('+name+') S '+str(ppid)+' '+'0 '*17+'999 0')
            (d/'cmdline').write_bytes(('\0'.join((name,*args))+'\0').encode())
        def admit(repo,at=100,ticket='try'):
            return guard.reserve_watch(repo,ticket,proc,folder,folder/'state',at)
        a,b=os.getpid()+100,os.getpid()+200
        add(a,1,'claude')
        add(b,1,'claude')
        add(os.getpid(),a,'python3')
        add(a+1,a,'bash','-c','node scripts/watch-github.mjs')
        add(a+2,a+1,'node','scripts/watch-github.mjs','--repo','Group/One','--title','private-name')
        add(a+3,a+2,'gh','webhook','forward','--repo=Group/One','--secret=private-value')
        add(a+4,a+2,'gh','pr','list')
        add(b+1,b,'node','scripts/watch-github.mjs','--repo','group/two')
        self.assertEqual(len(guard.running_watches(proc)),2)
        self.assertIn('Already watching',admit('group/one'))
        self.assertIsNone(admit('group/two'))
        self.assertIsNone(admit('group/two'))
        self.assertIn('starting',admit('group/two',ticket='parallel'))
        self.assertIsNone(admit('group/three'))
        self.assertIn('three',admit('group/four'))
        add(os.getpid(),b,'python3')
        self.assertIn('Shared watcher limit',admit('group/four'))
        self.assertIsNone(admit('group/four',at=121))
        data=(folder/'state/starting.json').read_text()
        for private in ('group/','private-value','private-name','try'):self.assertNotIn(private,data)
        add(a+2,a+1,'node','scripts/run.mjs')
        add(a+3,a+2,'gh','issue','view')
        add(os.getpid(),a,'python3')
        self.assertIsNone(admit('group/one',at=122))

 @unittest.skipUnless(sys.platform=='linux','Requires Linux flock')
 def test_simultaneous_hook_invocations(self):
    with tempfile.TemporaryDirectory() as root:
        cmd='node scripts/watch-github.mjs --repo example/test-app --title '
        procs=[]
        for n in range(5):
            child=subprocess.Popen([sys.executable,'-B',str(base/'guard.py')],stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,stderr=subprocess.PIPE,env={**os.environ,'HOME':root})
            procs.append(child)
        for n,p in enumerate(procs):
            p.stdin.write(json.dumps(dict(tool_name='Bash',tool_use_id=str(n),tool_input=dict(command=cmd+str(n)))).encode())
            p.stdin.close()
        results=[]
        for p in procs:
            p.wait(timeout=10)
            with p.stdout,p.stderr:
                self.assertEqual(p.returncode,0,p.stderr.read())
                results.append(p.stdout.read())
        self.assertEqual(results.count(b''),1,results)
        for out in filter(bool,results):
            self.assertEqual(json.loads(out)['hookSpecificOutput']['permissionDecision'],'deny')

if __name__=='__main__':
 failed=[]
 for i,(want,command) in enumerate(cases):
    actual='block' if blocked(command) else 'allow'
    if actual!=want:failed.append((i,want,actual,str(command)[:60]))
 print(len(cases),'guard cases,',len(failed),'failures',failed)
 if failed:sys.exit(1)
