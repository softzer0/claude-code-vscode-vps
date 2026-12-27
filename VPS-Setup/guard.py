#!/usr/bin/env python3
# Claude development guard. Resource safeguard, not a shell sandbox.
import ast
import json
import os
import posixpath
import re
import shlex
import sys

# INSERT_WORKLOADS
if 'workload_size' not in globals():
    # Use the same rules from a checkout and in the self-contained installed hook.
    from pathlib import Path
    import runpy
    workload_size=runpy.run_path(str(Path(__file__).resolve().parents[1]/'Windows-Worker'/'workloads.py'))['workload_size']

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
                'For other toolchains list approved targets with local-check run. Preserve the requested scope. '
                'For browser layout run local-check layout separately in the opted-in checkout. '
                'Check local-check status JOBID. Do not retry directly.')
    return None

def blocked(command):
    return bool(reason_for(command))

# Only inspect /proc when a tool tries to launch a persistent GitHub watcher.
# A title filter changes coverage, but does not make another process cheaper.
WATCH_SCRIPT=re.compile(r'watch-github(?:\.[cm]?js|\.ts|\.py|\.sh)?$')
WATCH_HELP=(' Check recent activity with a single gh issue list, gh pr list or gh run view. '
            'Reuse your existing watcher if it covers the work. For different title filters, '
            'consolidate your own tasks into one repository watcher and catch up on missed events. '
            'Never stop another session or retry in a loop.')

def watch_target(argv):
    if not argv:return None
    name=posixpath.basename(argv[0])
    args=argv[1:]
    if name in ('python','python3') and args[:3]==['-I','-B','-S'] and args[4:5]==['--wait-watch']:
        args=args[5:]
    elif name in ('node','nodejs','bun','deno','tsx','python','python3','bash','sh'):
        while args and args[0] in ('--','--no-warnings','--enable-source-maps','run'):args=args[1:]
        if not args or not WATCH_SCRIPT.fullmatch(posixpath.basename(args[0])):return None
        args=args[1:]
    elif name=='gh-webhook':
        if args[:1]!=['forward']:return None
    elif name=='gh':
        if not (args[:2] in (['run','watch'],['webhook','forward']) or
                args[:2]==['pr','checks'] and '--watch' in args):return None
    elif not WATCH_SCRIPT.fullmatch(name):return None
    for i,arg in enumerate(args):
        if arg in ('--repo','-R'):repo=next(iter(args[i+1:]),'')
        elif arg.startswith('--repo='):repo=arg[7:]
        elif arg.startswith('-R') and len(arg)>2:repo=arg[2:]
        else:continue
        repo=repo.lower().removeprefix('github.com/').removesuffix('.git')
        return repo if re.fullmatch(r'(?:[\w.-]+/)?[\w.-]+/[\w.-]+',repo) else '@default'
    return '@default'

def watch_request(text,depth=0):
    if 'watch' not in text and 'webhook' not in text and 'gh' not in text:return None
    if depth>3:return '!'
    target=None
    many=False
    forever=False
    for segment,_ in parts(text):
        try:args=shlex.split(segment,comments=True)
        except ValueError:continue
        if not args:continue
        if args[0] in ('for','while','until','select','parallel','xargs'):many=True
        if args[:2] in (['while','true'],['while',':'],['until','false']):forever=True
        if args[0]=='done':many=forever=False
        while args:
            tool=posixpath.basename(args[0])
            if tool in ('do','then','if','else','elif','!','{','nohup','exec','command','time','setsid') or re.match(r'^[A-Za-z_]\w*=',args[0]):
                args=args[1:]
            elif tool in ('timeout','nice','env','parallel','xargs'):
                if tool in ('parallel','xargs'):many=True
                args=args[1:]
                while args and args[0].startswith('-'):
                    args=args[2:] if args[0] in ('-k','--kill-after','-s','--signal','-n','-u','-I','-P','-j') else args[1:]
                if tool=='timeout':args=args[1:]
            else:break
        if not args:continue
        if forever and tool=='gh':return '!'
        if tool=='watch' and any(re.match(r'^(?:.*/)?gh(?:\s|$)',arg) for arg in args[1:]):return '!'
        if tool in ('bash','sh','dash','zsh') and len(args)>2 and re.fullmatch(r'-[a-z]*c[a-z]*',args[1]):
            repo=watch_request(args[2],depth+1)
        else:repo=watch_target(args)
        if repo:
            if many or target:return '!'
            target=repo
    return target

def watch_owner(proc,pid):
    # Session processes survive cwd changes and worktree switches. A start time
    # prevents a reused PID from inheriting a dead session's subscriptions.
    for _ in range(20):
        if pid<=1:break
        try:label,fields=(proc/str(pid)/'stat').read_text().rsplit(')',1)
        except (OSError,ValueError):break
        fields=fields.split()
        if label.partition('(')[2] in ('claude','claude-code'):
            return str(pid)+'-'+fields[19]
        pid=int(fields[1])
    return 'unscoped'

def running_watches(proc):
    # Inspect only this user's likely watcher processes. Do not read environments,
    # shell text or webhook secrets into the reservation file or hook response.
    found={}
    for p in proc.iterdir():
        if not p.name.isdigit():continue
        try:
            if p.stat().st_uid!=os.getuid():continue
            name=(p/'comm').read_text().strip()
            if name not in ('node','nodejs','bun','deno','tsx','python','python3','bash','sh','gh','gh-webhook') and not name.startswith('watch-github'):continue
            with (p/'cmdline').open('rb') as f:argv=f.read(16384).rstrip(b'\0').decode(errors='replace').split('\0')
            repo=watch_target(argv)
            if repo:
                parent=int((p/'stat').read_text().rsplit(')',1)[1].split()[1])
                found[int(p.name)]=(parent,repo)
        except (OSError,ValueError,IndexError):continue
    # A Node watcher starts its own gh webhook forward. Count that tree once.
    return [(watch_owner(proc,pid),repo) for pid,(parent,repo) in found.items() if parent not in found]

def watch_capacity(group,waiting=False):
    def number(key,default):
        try:return int((group/key).read_text().strip())
        except (OSError,ValueError):return default
    mib=1024**2
    hard=number('memory.max',1<<60)
    high=min(number('memory.high',1<<60),hard)
    tasks=number('pids.max',1<<30)
    limit=max(1,min(8,high//(256*mib),tasks//40))
    if high==1<<60 and tasks==1<<30:limit=4
    used=number('pids.current',-1)
    free_tasks=tasks-max(0,used)
    if free_tasks<24:return limit,'Too few free tasks for a watcher.'
    stall=None
    try:
        pressure=(group/'memory.pressure').read_text().splitlines()[0]
        stall=float(pressure.split('avg10=')[1].split()[0])
        if stall>=10:return limit,'Memory pressure is too high in the shared Claude group for a watcher.'
    except (OSError,ValueError,IndexError):pass
    try:
        stats=dict(line.split() for line in (group/'memory.stat').read_text().splitlines())
        current=number('memory.current',-1)
        room=high-max(0,current)+int(stats.get('inactive_file',0))
        # Allow a conservative fraction of reclaimable kernel cache against the
        # soft threshold only. Never spend the last 96 MiB under the hard limit.
        if high<hard<1<<60 and hard-current>=96*mib and stall is not None and stall<1:
            room+=min(48*mib,int(stats.get('slab_reclaimable',0))//2)
        # The configured share is a baseline, not a permanent reservation.
        # Expand only with complete, fresh counters and low pressure. Budget
        # each extra watcher and its forwarder, retaining a launch margin.
        # Pending tickets count against this same ceiling under the caller's lock.
        if (0<=used<tasks<1<<30 and 0<=current<hard<1<<60
                and stall is not None and 0<=stall<1 and 'inactive_file' in stats):
            extra=min((room//mib-64)//64,((hard-current)//mib-96)//64,
                      (free_tasks-24)//24)
            limit=min(8,limit+max(0,extra))
        # The managed launcher only waits and execs Node after a second, full check.
        # Do not admit even a waiter under hard-limit, process or pressure stress.
        if waiting and high<hard<1<<60 and hard-current>=96*mib and stall is not None:
            return limit,None
        if room<64*mib:
            return limit,('Shared Claude group has '+str(max(0,room)//mib)+' MiB of estimated memory '
                          'headroom for a watcher (64 MiB needed). Host RAM is measured separately.')
    except (OSError,ValueError):pass
    return limit,None

def watch_group(proc,root=None):
    from pathlib import Path
    if root is None:root=Path('/sys/fs/cgroup')
    path=(proc/'self/cgroup').read_text().partition('0::')[2].strip()
    if not path.startswith('/') or '..' in path.split('/'):return root
    group=root/path.lstrip('/')
    # An ordinary SSH session may be a sibling of the user manager. Use
    # the same active Claude slice even for a hook started outside VS Code.
    uid=os.getuid()
    manager=root/'user.slice'/f'user-{uid}.slice'/f'user@{uid}.service'
    if manager.is_dir():
        managed=manager/'claudedev.slice'
        if (managed/'memory.high').is_file():return managed
        # Existing installations can have a customized development slice.
        older=[p for p in manager.glob('*dev.slice') if (p/'memory.high').is_file()
               and (p/'memory.high').read_text().strip().isdigit() and (p/'pids.max').is_file()]
        if len(older)==1:return older[0]
    for p in (group,*group.parents):
        if p==root:break
        if p.name.endswith('.slice'):return p
    return group

def watch_started(folder,row):
    # A short-lived watcher can wake and exit between two guard calls. A marker
    # from a previous start must never release a new in-flight reservation.
    if len(row)!=5 or not re.fullmatch('[0-9a-f]{32}',row[1]):return False
    try:return (folder/('started-'+row[1])).read_text()==row[4]
    except OSError:return False

def reserve_watch(repo,tool_id,proc,group,folder,now=None,waiting=False):
    import fcntl,hashlib,time
    digest=lambda v:hashlib.sha256(v.encode()).hexdigest()[:32]
    folder.mkdir(parents=True,mode=0o700,exist_ok=True)
    if folder.resolve()!=folder or folder.stat().st_uid!=os.getuid() or folder.stat().st_mode&0o077:
        return 'Unsafe watcher state directory.'
    # Serialize simultaneous PreToolUse calls. Cover the gap between permission
    # checks and exec without starting a resident supervisor or holding a lock
    # while the user considers a prompt. Older, pre-install processes count too.
    with (folder/'.lock').open('a') as lock:
        deadline=time.monotonic()+1
        while True:
            try:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic()>=deadline:return 'Watcher admission is busy.'
                time.sleep(.02)
        # Sample only after acquiring the lock. Callers may acquire it in
        # reverse start order, otherwise a new claim can look like a future one.
        if now is None:now=time.monotonic()
        path=folder/'starting.json'
        owner=watch_owner(proc,os.getpid())
        live=[(who,digest(target)) for who,target in running_watches(proc)]
        wanted=(owner,digest(repo))
        if wanted in live:return 'Already watching this repository in this session.'
        ticket=digest(tool_id) if tool_id else None
        prior=json.loads(path.read_text()) if path.is_file() else []
        pending=[row for row in prior if 0<=now-row[2]<20 and tuple(row[:2]) not in live and not watch_started(folder,row)
                 and not (ticket and row[3]==ticket and tuple(row[:2])==wanted)]
        if any(tuple(row[:2])==wanted for row in pending):return 'A watcher for this repository is already starting.'
        limit,reason=watch_capacity(group,waiting)
        if reason:return reason
        if sum(row[0]==owner for row in live+pending)>=3:return 'This session already has three GitHub watchers.'
        if len(live)+len(pending)>=limit:return 'Shared watcher limit reached ('+str(limit)+'). Capacity is recalculated on each start.'
        pending.append([*wanted,now,ticket,os.urandom(16).hex()])
        import tempfile
        with tempfile.NamedTemporaryFile(mode='w',dir=folder,delete=False) as tmp:
            json.dump(pending,tmp)
        os.replace(tmp.name,path)
    return None

def managed_watch_args(command):
    # Only the installed script with literal arguments can use deferred admission.
    if sys.platform!='linux' or 'watch-github.mjs' not in command or len(command)>2048:return None
    if not re.fullmatch(r"""[\w./~:@+= '"\[\]-]+""",command):return None
    try:argv=shlex.split(command)
    except ValueError:return None
    script='~/.local/bin/watch-github.mjs'
    if len(argv)<4 or argv[0]!='node' or argv[1] not in (script,os.path.expanduser(script)):return None
    args=argv[2:]
    if len(args)%2 or len(set(args[::2]))!=len(args)//2:return None
    flags=dict(zip(args[::2],args[1::2]))
    if set(flags)-{'--repo','--except','--wake-on','--title','--since'}:return None
    if not re.fullmatch(r'[\w-]+/[\w.-]+',flags.get('--repo','')):return None
    if ('--except' in flags)==('--wake-on' in flags):return None
    return args

def await_watch_slot(group,folder,timeout=120):
    import fcntl,time
    # Space starts across sessions. Don't hold the launch lock while waiting.
    deadline=time.monotonic()+timeout
    path=folder/'.admission'
    if folder.resolve()!=folder or folder.stat().st_uid!=os.getuid() or folder.stat().st_mode&0o077:
        raise SystemExit('Unsafe watcher state directory.')
    with path.open('a+') as lock:
        while True:
            try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:reason='Watcher admission busy.'
            else:
                try:
                    _,reason=watch_capacity(group)
                    lock.seek(0)
                    last=float(lock.read() or '-10')
                    now=time.monotonic()
                    if not reason and not 0<=now-last<5:
                        lock.truncate(0)
                        lock.write(str(now));lock.flush()
                        return
                finally:fcntl.flock(lock,fcntl.LOCK_UN)
            if time.monotonic()>=deadline:
                raise SystemExit('Watcher wait timed out. '+(reason or 'Concurrent starts.'))
            time.sleep(2)

def start_watch(args):
    from pathlib import Path
    home=Path.home()
    if managed_watch_args(shlex.join(['node','~/.local/bin/watch-github.mjs',*args]))!=args:
        raise SystemExit('Expected managed GitHub watcher options.')
    await_watch_slot(watch_group(Path('/proc')),home/'.local/state/claude-watches')
    os.execvp('node',['node',str(home/'.local/bin/watch-github.mjs'),*args])

def watch_reason(command,tool_id,waiting=False):
    if 'watch' not in command and 'webhook' not in command and not ('gh' in command and ('while' in command or 'until' in command)):return None
    repo=watch_request(DOC.sub(data_document,command.replace('\\\n','')))
    if not repo:return None
    if repo=='!':return 'Start one GitHub watcher per command, outside loops.'+WATCH_HELP
    if sys.platform!='linux':return None
    from pathlib import Path
    proc=Path('/proc')
    try:
        reason=reserve_watch(repo,tool_id,proc,watch_group(proc),Path.home()/'.local/state/claude-watches',waiting=waiting)
    except (OSError,TypeError,ValueError,IndexError,KeyError):
        reason='Could not verify GitHub watcher capacity.'
    return reason+WATCH_HELP if reason else None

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
        if workload_size(words) or heavy(seg) or heavy(' '.join(words)):return True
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
        if not reason:
            managed=managed_watch_args(command) if event.get('tool_name')=='Bash' else None
            reason=watch_reason(command,event.get('tool_use_id'),waiting=bool(managed))
            if reason:
                deny(reason)
                return
            if managed:
                launch=shlex.join(['python3','-I','-B','-S',os.path.abspath(__file__),'--wait-watch',*managed])
                change=dict(inputs,command=launch)
                print(json.dumps({'hookSpecificOutput':{'hookEventName':'PreToolUse','updatedInput':change,
                    'additionalContext':'This background watcher can wait up to two minutes for capacity. Leave it running during admission.'}}))
                return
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
if __name__=='__main__':
    if sys.argv[1:2]==['--wait-watch']:start_watch(sys.argv[2:])
    else:main()
