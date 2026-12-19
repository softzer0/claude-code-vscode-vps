#!/usr/bin/env python3
# Claude development guard. Resource safeguard, not a shell sandbox.
import ast
import json
import re
import shlex
import sys

TOOLS = r'(?:turbo|vitest|jest|playwright|phpunit|pest|pytest|tsc|tsgo|vue-tsc|tsup|vite|nest|biome|prettier|eslint|webpack|esbuild|rollup|next|astro|cargo|mvn|gradle|make|gmake|buildx|npx|bunx)'
PKG = r'(?:pnpm|npm|yarn|bun|composer|corepack)\b[^;&|\n]*?\b(?:i|ci|install|add|update|rebuild|run|build|check|lint|format|test|typecheck|layout|exec|dlx|recursive|prepare|dev|start)\b'
OTHER = r'(?:node\s+--test|php\s+artisan\s+test|docker(?:\s+compose)?\s+(?:build|run|up)|go\s+(?:test|build)|python[0-9.]*\s+-m\s+(?:pytest|unittest)|pip[0-9.]*\s+install)'
OTHER += r'|node\s+(?:\./)?(?:[\w.-]+/)*layout\.[cm]?[jt]s'
HEAVY = re.compile(r'(?:^|[\s;&|(/=,\[`])(?:'+TOOLS+'|'+PKG+'|'+OTHER+r')(?=$|[\s;&|),\]`:])',re.I)
READERS = set('grep egrep fgrep cat head tail wc ls cmp uniq cut tr stat readlink realpath basename dirname nl column local-check local-format cd pwd true'.split())
# Narrow exceptions for quoted, stand-alone data documents. Never skip a pipe into a shell.
DOC = re.compile(r"""(?m)^(?:[ \t]*cd[ \t]+[./\w-]+[ \t]*(?:&&|;)[ \t]*)?(?P<target>gh[ \t]+(?:pr|issue)[ \t]+comment\b|git[ \t]+commit\b|cat\b|tee\b|python[0-9.]*[ \t]+-)(?P<args>[^$`;&|<()\n]*)<<[ \t]*(?P<quote>['"])(?P<mark>[A-Za-z_]\w*)(?P=quote)[ \t]*\n(?P<body>[\s\S]*?)^(?P=mark)$""")
def data_document(m):
    if m['target'].startswith('python'):
        # Only recognize plain edits of fixture data. Unknown code still gets scanned.
        try:
            tree=ast.parse(m['body'])
        except (SyntaxError,ValueError):
            return m[0]
        safe={'open','read','write','replace','count','load','dump','loads','dumps','append','extend','print','len','split','join','strip','read_text','write_text','Path'}
        for node in ast.walk(tree):
            if isinstance(node,(ast.Import,ast.ImportFrom)):
                names=[n.name for n in node.names] if isinstance(node,ast.Import) else [node.module]
                if any(n not in ('json','pathlib') for n in names):return m[0]
            if isinstance(node,ast.Call):
                fn=node.func
                name=fn.id if isinstance(fn,ast.Name) else fn.attr if isinstance(fn,ast.Attribute) else None
                if name not in safe:return m[0]
    return m['target']+m['args']+'\n'

def heavy(text):
    return bool(HEAVY.search(text.replace('"','').replace("'","").replace('\\','').replace('!',' ')))

def parts(text):
    # Keep escaped punctuation and quoted data intact. Only live substitutions
    # inside a reader's arguments need a second pass.
    quote=None
    escaped=False
    start=0
    active=False
    for i,c in enumerate(text):
        if escaped:
            escaped=False
            continue
        if c=='\\' and quote!="'":
            escaped=True
            continue
        if quote:
            if c==quote:quote=None
            elif quote=='"' and (c=='`' or text.startswith('$(',i)):active=True
        elif c in "'\"":quote=c
        elif c in ';&|()\n`':
            yield text[start:i],active
            start=i+1
            active=False
    yield text[start:],active or bool(quote)

def literal_sed_edit(args):
    # One in-place append/insert/change with a literal text payload. sed's e
    # command, s///e, additional scripts and multiline programs still get scanned.
    if args[:1] not in (['-i'],['--in-place']):return False
    args=args[1:]
    if args[:1]==['-e']:args=args[1:]
    if len(args)!=2 or args[1].startswith('-'):return False
    return bool(re.fullmatch(r'(?:\d+|\$|/(?:\\[^\r\n]|[^/\\\[\]\r\n])*/)?[ \t]*[aic][ \t]+[^\r\n]+',args[0]))

def blocked(command):
    if not isinstance(command,str) or len(command)>262144:return True
    text=DOC.sub(data_document,command.replace('\\\n',''))
    if re.search(r'\|\s*(?:/[\w/.-]+/)?(?:ba|da|z|k)?sh\b',text) and heavy(text):return True
    for seg,active in parts(text):
        if not seg.strip():continue
        try:words=shlex.split(seg,comments=False)
        except ValueError:
            if heavy(seg):return True
            continue
        if not words:continue
        tool=words[0].rsplit('/',1)[-1]
        args=words[1:]
        if tool=='sed' and not active and literal_sed_edit(args):continue
        if tool=='sed' and any(re.search(r'[^a-zA-Z0-9\s][0-9gIp]*e[0-9gIp]*(?:$|[;\s])',a)
                               and heavy(re.sub(r'[^\w.-]',' ',a)) for a in args):return True
        reader=(tool in READERS
           or tool in ('echo','printf') and '|' not in text and not any(t in text for t in ('eval ','$(',chr(96)))
           or tool=='git' and args[:1]==['commit'] and not any(a.startswith('--exec') for a in args)
           or tool=='gh' and args[:2] in (['pr','comment'],['issue','comment'])
           or tool=='rg' and not any(a.startswith('--pre') for a in args)
           or tool=='sed' and args[:1]==['-n'] and not any(re.search(r'(?:^|[;/\d\s])e(?:\s|$)',a) for a in args)
           or tool=='git' and args[:1] in (['grep'],['log'],['show'],['status'],['diff']) and not any(a.startswith(('--exec','--ext-diff','--open-files-in-pager','-O')) for a in args)
           or tool=='gh' and args[:2] in (['issue','view'],['pr','view']))
        if reader and not active:continue
        if heavy(seg) or heavy(' '.join(words)):return True
        if tool in ('yarn','pnpm') and not args:return True
    return False

def mapped(command):
    # Only direct, unfiltered scripts. Never interpolate shell input into the replacement.
    match=re.fullmatch(r'(?:pnpm|npm|yarn)\s+(?:run\s+)?(check|test|lint|typecheck|build|layout)',command.strip())
    return match[1] if match else None

def format_command(command):
    # Rewrite literals only. Never execute a project script or let npx fetch a package.
    if len(command)>4096 or re.search(r'[^\w ./@+,\-:\x22\x27&\t]',command):return None
    head,sep,tail=command.partition('&&')
    try:
        prefix=''
        if sep:
            cd=shlex.split(head)
            if len(cd)!=2 or cd[0]!='cd' or not cd[1] or cd[1].startswith('-') or '&' in head:return None
            prefix='cd -- '+shlex.quote(cd[1])+' && '
        raw=tail if sep else head
        if '&' in raw:return None
        args=shlex.split(raw)
    except ValueError:return None
    if args[:2]==['pnpm','exec']:args=args[2:]
    elif args[:1] in (['pnpm'],['npx'],['yarn']):args=args[1:]
    if len(args)<2:return None
    if args[0] in ('biome','./node_modules/.bin/biome','node_modules/.bin/biome','@biomejs/biome') and args[1]=='format':
        expected='biome'
        args=args[2:]
    elif args[0] in ('prettier','./node_modules/.bin/prettier','node_modules/.bin/prettier'):
        expected='prettier'
        args=args[1:]
        if '--check' in args and '--write' not in args:args.remove('--check')
    else:return None
    write='--write' in args
    if write:args.remove('--write')
    if len(args)!=1 or not args[0] or args[0].startswith('-') or '..' in args[0].split('/'):return None
    if not re.search(r'\.(?:[cm]?[jt]sx?|jsonc?|json5|css|graphql|gql|html|mdx?|ya?ml|scss|less|vue|astro|hbs)$',args[0]):return None
    return prefix+'"$HOME/.local/bin/local-format" --expect='+expected+' '+('--write ' if write else '')+shlex.quote(args[0])

def main():
    try:
        event=json.load(sys.stdin)
        inputs=event['tool_input']
        command=inputs['command']
        deny=blocked(command)
        suite=mapped(command)
        fmt=format_command(command) if event.get('tool_name')=='Bash' else None
        if fmt:
            change=dict(inputs,command=fmt,description='Wait for capacity and run bounded single-file formatting')
            print(json.dumps({'hookSpecificOutput':{'hookEventName':'PreToolUse','updatedInput':change,
                'additionalContext':'Only this file is formatted. Preview prints a diff. Check the exit status before relying on the result.'}}))
            return
        if suite and event.get('tool_name')=='Bash':
            # The queue samples live resources and takes its lock when this tool
            # actually executes, after Claude's usual permission checks.
            change=dict(inputs,command='"$HOME/.local/bin/local-check" '+suite,
                        description='Queue '+suite+' on an eligible worker and return the job ID')
            print(json.dumps({'hookSpecificOutput':{'hookEventName':'PreToolUse','updatedInput':change,
                'additionalContext':'Receipt only. If this result independently unlocks work, use local-check notify JOBID wake. Otherwise successes are grouped.'}}))
            return
    except Exception:deny=True
    if deny:
        reason='Use local-format for one file or local-check test, build, lint, check or typecheck. For browser layout run local-check layout separately in the opted-in checkout. Check local-check status JOBID. Do not retry directly.'
        print(json.dumps({'hookSpecificOutput':{'hookEventName':'PreToolUse','permissionDecision':'deny','permissionDecisionReason':reason}}))
if __name__=='__main__':main()
