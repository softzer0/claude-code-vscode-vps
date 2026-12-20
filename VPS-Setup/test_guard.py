import io, json, pathlib, sys, unittest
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

if __name__=='__main__':
 failed=[]
 for i,(want,command) in enumerate(cases):
    actual='block' if blocked(command) else 'allow'
    if actual!=want:failed.append((i,want,actual,str(command)[:60]))
 print(len(cases),'guard cases,',len(failed),'failures',failed)
 if failed:sys.exit(1)
