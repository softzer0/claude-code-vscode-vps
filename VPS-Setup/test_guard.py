import json, pathlib, sys
from guard import blocked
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
if __name__=='__main__':
 failed=[]
 for i,(want,command) in enumerate(cases):
    actual='block' if blocked(command) else 'allow'
    if actual!=want:failed.append((i,want,actual,str(command)[:60]))
 print(len(cases),'guard cases,',len(failed),'failures',failed)
 if failed:sys.exit(1)
