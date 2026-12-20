#!/usr/bin/env python3
# Claude development guard. Resource safeguard, not a shell sandbox.
import ast
import json
import os
import posixpath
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

SEARCH={'grep','egrep','fgrep','ugrep','rg','ripgrep','zgrep','ag'}
WALK={'find','fd','du','tree','ls','tar','zip','rsync','cp','sort','wc','cat','strings'}
BULK_HINT=(' Narrow the operation to specific source paths or a small batch. Prefer git grep -F '
           'on tracked files or select fields with gh --jq. A trailing head only limits output.')

def broad_path(value):
    # Never expand globs or walk a tree from inside the hook.
    home=os.path.expanduser('~')
    path=value.rstrip('/')
    for prefix in ('$HOME','$'+'{HOME}','~'):
        if path==prefix or path.startswith(prefix+'/'):
            path=home+path[len(prefix):]
            break
    path=posixpath.normpath(path or '/')
    return (path in ('/','..',home,'/home','/root','/var','/usr','/opt','/srv','/etc','/tmp',
                     '/dev','/sys','/proc','/mnt','/media','/dev/zero','/dev/random','/dev/urandom')
            or path.startswith(('../','/*','/proc/*','/sys/*','/dev/*','/home/*',home+'/*'))
            or path.split('/')[-1] in ('.git','node_modules','.pnpm-store','.cache')
            or path.endswith(('/node_modules/*','/.git/*')))

def costly_pattern(pattern):
    # Inspect syntax only. Never evaluate an untrusted expression in the hook.
    return (len(pattern)>2048 or
            bool(re.search(r'\.\{\d*,(?:[3-9]\d|\d{3,})\}',pattern) and
                 ('|' in pattern or pattern.count('.{')>1)) or
            bool(re.search(r'\([^()]{0,160}[+*]\)[+*]',pattern)))

def search_args(args):
    patterns,targets,flags=[],[],set()
    options=True
    explicit=False
    it=iter(args)
    for a in it:
        if options and a=='--':
            options=False
        elif options and a in ('-e','--regexp','-f','--file'):
            explicit=True
            value=next(it,'')
            if a in ('-e','--regexp'):patterns.append(value)
        elif options and (a.startswith('--regexp=') or a.startswith('-e') and len(a)>2):
            explicit=True
            patterns.append(a.partition('=')[2] if a.startswith('--') else a[2:])
        elif options and a.startswith('-') and a!='-':
            if a.startswith('--'):flags.add(a.split('=')[0])
            else:flags.update(a[1:])
            if a in ('-A','-B','-C','-m','-g','-t','-T','--glob','--type','--max-count',
                     '--include','--exclude','--exclude-dir','--max-depth','--threads','-j'):
                next(it,None)
        elif not patterns and not explicit and '--files' not in flags:patterns.append(a)
        else:targets.append(a)
    return patterns,targets,flags

def bulk_reason(text,depth=0):
    """Reject common accidental high-cost commands without matching quoted prose."""
    if depth>3:return 'Too many nested shell commands.'
    loops=0
    api=search=False
    for segment,_ in parts(text):
        try:words=shlex.split(segment)
        except ValueError:continue
        if not words:continue
        if words[0] in ('for','while','until','select'):loops+=1
        if words[0]=='done':loops=max(0,loops-1)
        i=0
        while i<len(words):
            tool=words[i].rsplit('/',1)[-1]
            if tool in ('do','then','if','else','elif','while','until','!','{','command','exec','env','time','nice') or re.match(r'^[A-Za-z_]\w*=',words[i]):
                i+=1
            elif tool=='timeout' and i+1<len(words):i+=2
            else:break
        if i>=len(words):continue
        args=words[i+1:]
        if tool in ('bash','sh','zsh','dash') and len(args)>1 and re.fullmatch(r'-[a-z]*c[a-z]*',args[0]):
            reason=bulk_reason(args[1],depth+1)
            if reason:return reason
        if tool in ('parallel','xargs','rg','ugrep','fd'):
            sizes=re.findall(r'(?:^|\s)(?:-P\s*|--max-procs[= ]|--jobs[= ]|-j\s*|--threads[= ])(\d+)(?=\s|$)',' '.join(args))
            if any(len(n)>3 or int(n) not in (1,2) for n in sizes) or (tool=='parallel' and not sizes):
                return 'Unbounded or excessive parallelism.'
        if tool=='xargs':
            for j,item in enumerate(args):
                if item.rsplit('/',1)[-1] in SEARCH|WALK:
                    tool=item.rsplit('/',1)[-1]
                    args=args[j+1:]
                    break
        if tool=='gh' and ('--paginate' in args or loops):api=True
        if tool=='git' and args[:1]==['grep']:
            tool='git-grep'
            args=args[1:]
        if tool in WALK:
            short=''.join(a[1:] for a in args if a.startswith('-') and not a.startswith('--'))
            recursive=(tool not in ('ls','cp','zip','rsync') or 'R' in short or
                       (tool!='ls' and 'r' in short) or '--recursive' in args or
                       (tool=='rsync' and 'a' in short))
            if recursive and any(broad_path(a) for a in args if a and not a.startswith('-')):
                return 'System-wide or dependency tree traversal.'
            if tool in ('find','du','tree','ls','fd') and recursive and (not args or '.' in args or '**' in args):
                if not any(a in ('-maxdepth','--max-depth','-d','-L','-prune') or
                           a.startswith('--max-depth=') for a in args):
                    return 'Unbounded directory walk.'
        if tool not in SEARCH and tool!='git-grep':continue
        patterns,targets,flags=search_args(args)
        if tool!='fgrep' and not flags&{'F','--fixed-strings'} and any(costly_pattern(p) for p in patterns):
            return 'Expensive repeated or nested regular expression.'
        if tool=='git-grep':continue
        if loops or api:search=True
        if any(broad_path(t) for t in targets if t):
            return 'Search reaches outside a scoped source tree.'
        recursive=tool in ('rg','ripgrep','ag') or flags&{'r','R','--recursive','--dereference-recursive'}
        scoped=flags&{'g','--glob','--type','t','--include','--max-depth'}
        if recursive and not scoped and (not targets or any(t in ('.','./','*','**','./*','./**') for t in targets)):
            return 'Unscoped recursive search.'
        if any(t.startswith(('**/','./**/')) for t in targets):
            return 'Unbounded shell expansion.'
    if api and search:return 'Repeated API responses piped into searches.'
    return None

def native_reason(tool,inputs):
    target=inputs.get('path','')
    pattern=inputs.get('pattern','')
    if target and broad_path(target):return 'Unscoped search path.'
    if tool=='Grep':
        if costly_pattern(pattern):return 'Expensive repeated or nested regular expression.'
        if inputs.get('head_limit')==0 or inputs.get('head_limit',0)>1000:
            return 'Unbounded results.'
    if tool=='Glob' and pattern in ('**','**/*','**/*.*','/**/*','/**') and target in ('','.','./'):
        return 'Unscoped file listing.'
    return None

def reason_for(command):
    if not isinstance(command,str) or len(command)>262144:return 'Invalid or oversized shell command.'
    text=DOC.sub(data_document,command.replace('\\\n',''))
    reason=bulk_reason(text)
    if reason:return reason+BULK_HINT
    if build_command(text):
        return ('Use local-format for one file or local-check test, build, lint, check or typecheck. '
                'For browser layout run local-check layout separately in the opted-in checkout. '
                'Check local-check status JOBID. Do not retry directly.')
    return None

def blocked(command):
    return bool(reason_for(command))

def build_command(text):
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
        if event.get('tool_name') in ('Grep','Glob'):
            reason=native_reason(event['tool_name'],inputs)
            if reason:deny(reason+BULK_HINT)
            return
        command=inputs['command']
        reason=reason_for(command)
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
    except Exception:reason='Unable to validate tool input. Narrow the command.'
    if reason:deny(reason)

def deny(reason):
    print(json.dumps({'hookSpecificOutput':{'hookEventName':'PreToolUse','permissionDecision':'deny','permissionDecisionReason':reason}}))
if __name__=='__main__':main()
