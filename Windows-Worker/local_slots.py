"""Cooperative Windows queue for local Claude commands. Tickets carry no shell input."""
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import sys
import subprocess
import time
import threading

ROOT=Path(__file__).resolve().parent

def storage(root):
    """Resolve the one configured storage location before validating job paths."""
    config=root/'storage.local.json'
    state=root/'state'
    try:
        raw=config.read_bytes()
    except FileNotFoundError:
        if state.resolve()!=state:
            raise ValueError('Unregistered worker state link')
        return state,{}
    if config.resolve()!=config:
        raise ValueError('Unexpected storage settings link')
    settings=json.loads(raw)
    home=Path(settings['root'])
    if not home.is_absolute() or not re.fullmatch('[a-zA-Z]:',home.drive) or home==home.parent:
        raise ValueError('Expected a dedicated local storage directory')
    expected=home/'state'
    if not expected.is_dir() or expected.resolve()!=expected or state.resolve()!=expected:
        raise ValueError('Worker storage unavailable or redirected. Check the configured volume.')
    variables={'TEMP':'temp','TMP':'temp','TMPDIR':'temp','npm_config_cache':'cache/npm',
               'YARN_CACHE_FOLDER':'cache/yarn','PIP_CACHE_DIR':'cache/pip','TURBO_CACHE_DIR':'cache/turbo'}
    for name in settings.get('testTemp',[]):
        if not re.fullmatch('[A-Z][A-Z0-9_]*_TEST_TMP',name):
            raise ValueError('Invalid test temp variable')
        variables[name]='test-tmp'
    env={}
    for name,relative in variables.items():
        folder=home/relative
        if folder.resolve()!=folder or not folder.is_dir():
            raise ValueError('Missing or redirected build directory: '+relative)
        env[name]=folder.as_posix()
    return expected,env


STATE,BUILD_ENV=storage(ROOT) if os.name=='nt' else (ROOT/'state',{})

# Same byte range that runner.serve owns for its entire lifetime. Windows
# releases it on process exit even if the last heartbeat still looks fresh.
DISPATCH_VERSION=19
DISPATCH_LOCK=f'dispatcher-v{DISPATCH_VERSION}.lock'
STOP_MARKER=f'stop-v{DISPATCH_VERSION}'

COSTS={'light':1536,'regular':3072,'large':4096}
TICKET=re.compile('[0-9a-f]{32}')
HEAVY=re.compile(r'(?i)(?:^|[\s;/|&(])(?:'
    r'(?:pnpm|npm|yarn|bun|composer)(?:\.cmd)?\s+[^;|&\n]*?\b(?:test|check|typecheck|build|lint|ci|install|tsc|vitest|jest|turbo)\b'
    r'|(?:npx\s+)?(?:vitest|jest|turbo|tsc|tsgo|vue-tsc|phpunit|pest|pytest|playwright|esbuild|webpack|gradle|mvn|eslint)(?:\.cmd)?\b'
    r'|(?:python[0-9.]*\s+-m\s+(?:pytest|unittest)|php\s+artisan\s+test|node\s+--test|(?:cargo|go|dotnet|bun|deno)\s+(?:build|test)|(?:vite|astro|next)\s+build)\b'
    r'|(?:docker|podman)(?:\.exe)?\s+(?:--context[= ]\S+\s+)?(?:compose\s+(?:[^;&|\n]*?\s+)?(?:build|up|run)|buildx?\b|(?:container\s+)?run\b|exec\s+[^;\n]*\b(?:test|tsc|typecheck|phpunit|pytest|vitest|check|jest|build)\b))')
READER=re.compile(r'(?i)^(?:git\s+(?:show|status|diff|grep|log|commit)|gh\s+(?:issue|pr)\s+(?:comment|view)|rg|grep|cat|echo|printf|ls|head|tail|select-string|get-content|write-output)\b')


def bounded_vitest(command):
    """Use a smaller estimate only for explicit, low-fan-out test files."""
    match=re.search(r'(?:^|\s)(?:\S*/)?vitest(?:\.cmd)?\s+run\s+(.+)$',command)
    if not match or re.search(r'\b(?:turbo|recursive|docker|podman|coverage)\b|(?:^|\s)-r\s',command):return False
    args=match[1].split()
    if args.count('--maxWorkers')==1:
        pos=args.index('--maxWorkers')
        if pos+1<len(args):args[pos:pos+2]=['--maxWorkers='+args[pos+1]]
    caps=[x for x in args if x in ('--maxWorkers=1','--maxWorkers=2')]
    if len(caps)!=1:return False
    args.remove(caps[0])
    return 1<=len(args)<=5 and all(re.fullmatch(r'[\w./@-]+\.(?:test|spec)\.[cm]?[jt]sx?',x) for x in args)


def classify(command):
    # Quoted examples and simple read-only commands do not need a slot.
    if not command or ('local_slots.py' in command.splitlines()[0] and 'wait' in command.splitlines()[0]):return None
    command=re.sub(r"(?ms)<<-?\s*(['\x22])(\w+)\1\s*\n.*?^\2[ \t]*$",'',command)
    import workloads
    sizes=[]
    # Explicit admission for an unknown tool. It cannot lower a known class.
    for line in command.splitlines():
        if not line.strip().startswith('#'):break
        match=re.fullmatch(r'#\s*queue-class:\s*(light|regular|large)',line.strip())
        if match:sizes.append(match[1])
    for part in re.split(r'[;&|\n]',command):
        part=part.strip()
        if not part or part.startswith('#'):continue
        if READER.match(part) and '$(' not in part and chr(96) not in part:continue
        value=part.replace('\\','/').replace('"','').replace("'","")
        if not HEAVY.search(value) and not re.search(r'(?i)\bcheck_storage\.py\s+node\s+',value):
            size=workloads.workload_text(part)
            if size:sizes.append(size)
            continue
        if re.search(r'\b(?:lint|eslint)\b',value,re.I):sizes.append('light')
        elif re.search(r'\b(?:phpunit|pytest|pest|artisan|typecheck|tsc|install)\b',value,re.I):sizes.append('regular')
        elif bounded_vitest(value):sizes.append('regular')
        else:return 'large'
    return max(sizes,key=COSTS.get,default=None)


PROFILE=re.compile('[a-f0-9]{32}')
EXTERNAL=re.compile(r'(?i)(?:^|[^\w])(?:docker|podman|wsl|ssh|kubectl|nerdctl)(?:\.exe)?\b')


def container_key(command):
    # Accept a single literal target. Do not evaluate variables, shell code
    # or alternate contexts, or attribute managed worker containers twice.
    if re.search(r'(?i)\b(?:podman|ssh|kubectl|nerdctl|wsl|DOCKER_HOST|DOCKER_CONTEXT)\b',command):return '-'
    names=set()
    for part in re.split(r'[;&|\n]',command):
        if part.strip().startswith('#'):continue
        tool=re.search(r'(?i)(?:^|\s)docker(?:\.exe)?\s+(?:--context\s+desktop-linux\s+)?(\S+)\s+(.*)',part)
        if not tool:continue
        op,tail=tool.groups()
        if op in ('rm','stop','cp','logs','ps','inspect','wait'):continue
        if op=='run':match=re.search(r'(?:^|\s)--name[= ]+["\x27]?([a-zA-Z0-9][\w.-]*)["\x27]?(?:\s|$)',tail,re.ASCII)
        elif op=='exec':
            match=re.match(r'(?:(?:-i|-t|-it|--interactive|--tty)\s+|(?:-w|-u|-e|--workdir|--user|--env)[= ]\S+\s+)*["\x27]?([a-zA-Z0-9][\w.-]*)["\x27]?\s+',tail,re.ASCII)
        else:return '-'
        if not match or match[1].startswith('opscheck-'):return '-'
        names.add(match[1])
    if len(names)!=1:return '-'
    return hashlib.sha256(names.pop().encode()).hexdigest()[:32]


def docker_target(args,anonymous=False,profile=False):
    """Identify a single local CLI target before the image or command."""
    if args[:2]==['--context','desktop-linux']:args=args[2:]
    elif args[:1]==['--context=desktop-linux']:args=args[1:]
    if not args or args[0] not in ('run','exec'):return None
    op=args[0]
    flags={'--rm','--init','--interactive','--tty','--read-only','-i','-it','-ti','-t'}
    options={'-e','-v','-w','-u','-m','-p','--name','--memory','--cpus','--env','--label',
             '--user','--workdir','--volume','--entrypoint','--network','--env-file','--platform',
             '--memory-swap','--security-opt','--cap-drop','--tmpfs','--mount','--pull',
             '--add-host','--pids-limit','--shm-size','--network-alias','--publish'}
    target=None
    shape=[]
    ceiling=0
    i=1
    while i<len(args):
        arg=args[i]
        i+=1
        if arg in flags:
            shape.append(arg)
            continue
        if not arg.startswith('-'):
            if profile:
                if op!='run' or '--rm' not in shape or not re.fullmatch(r'[\w.:/@-]+',arg):return None
                return [*shape,*args[i-1:]],ceiling
            if op=='exec':target=arg
            elif anonymous and target is None and '--rm' in args[1:i-1] and i<len(args):
                # Compare the post-expansion invocation without storing it.
                return (hashlib.sha256(arg.encode()).digest(),
                        hashlib.sha256(json.dumps(args[i:]).encode()).digest())
            break
        key,sep,value=arg.partition('=')
        if key not in options:return None
        if not sep:
            if i>=len(args):return None
            value=args[i]
            i+=1
        if key=='--name':
            if op!='run' or target is not None:return None
            target=value
        elif profile:
            shape.extend([key,value])
            if key in ('--memory','-m'):
                match=re.fullmatch(r'([1-9]\d{0,4})([mMgG])',value)
                if not match or ceiling:return None
                ceiling=int(match[1])*(1024 if match[2].lower()=='g' else 1)
    else:return None
    if not target or target.startswith('opscheck-') or not re.fullmatch(r'[a-zA-Z0-9][\w.-]*',target,re.ASCII):
        return None
    return hashlib.sha256(target.encode()).hexdigest()[:32]


def live_target(client):
    # The ticket can predate shell expansion. Read only the verified Docker
    # child once, outside the scheduling loop. Never persist its arguments.
    pid,started=client
    if sys.platform!='win32' or type(pid) is not int or birth(pid)!=started:return None
    ps=Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
    query=("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
           f"(Get-CimInstance Win32_Process -Filter \"ProcessId={pid} AND Name='docker.exe'\").CommandLine")
    try:
        result=subprocess.run([str(ps),'-NoProfile','-NonInteractive','-Command',query],
                              creationflags=subprocess.CREATE_NO_WINDOW,timeout=5,
                              stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
        if result.returncode or not result.stdout or birth(pid)!=started:return None
        command=result.stdout.decode('utf-8-sig').rstrip('\r\n')
        argc=ctypes.c_int()
        split=ctypes.windll.shell32.CommandLineToArgvW
        split.restype=ctypes.POINTER(ctypes.c_wchar_p)
        argv=split(ctypes.c_wchar_p(command),ctypes.byref(argc))
        if not argv:return None
        try:return docker_target(argv[1:argc.value],anonymous=True)
        finally:api.LocalFree(argv)
    except (subprocess.SubprocessError,OSError,ValueError):return None


def worktree_scope(folder):
    # Resolve a linked checkout lexically. Never follow a path supplied in .git.
    source=Path(folder)
    if not source.is_absolute() or str(source).startswith('\\\\'):return None
    for directory in (source,*source.parents):
        marker=directory/'.git'
        try:
            if marker.is_symlink():return None
            if marker.is_dir():common=marker
            elif marker.is_file() and marker.stat().st_size<=4096:
                prefix,sep,raw=marker.read_text(encoding='utf8').strip().partition(': ')
                if prefix!='gitdir' or not sep:return None
                target=Path(os.path.normpath(directory/raw))
                if target.parent.name!='worktrees' or target.parent.parent.name!='.git':return None
                common=target.parent.parent
            else:continue
            return (os.path.normcase(str(common)),source.relative_to(directory).as_posix(),directory)
        except (OSError,ValueError):return None
    return None


def without_reporting(text):
    """Discard simple log/exit wrappers for matching only. Never execute or rewrite them."""
    text=re.sub(r'^set -o pipefail[ \t]*(?:;|\n)\s*','',text.strip())
    # Keep a compound workload distinct if anything except reporting follows it.
    status=re.search(r'(?:;|\n)\s*(\w{1,32})=\$\?\s*(?:;|\n)',text)
    if status:
        var=r'\$'+re.escape(status[1])
        tail=[x.strip() for x in re.split(r'[;\n]',text[status.end():]) if x.strip()]
        if (tail and re.fullmatch(r'exit\s+"?'+var+'"?',tail[-1])
            and all(re.fullmatch(r'(?:head|tail)\s+(?:-n\s*)?-?\d+\s+[\w.:/-]+|echo\s+["\w .:=-]*'+var+'"?',x)
                    for x in tail[:-1])):
            text=text[:status.start()].strip()
    text=re.sub(r'\s+2>&1(?=\s|$)','',text)
    text=re.sub(r'\s*\|\s*(?:head|tail)\s+(?:-n\s*)?-?\d+\s*$','',text)
    text=re.sub(r'\s+(?:1?>|>>)\s*[\w.:/-]+\s*$','',text)
    return re.sub(r'^timeout\s+\d+[smh]?\s+','',text).strip()


def disposable(command):
    """One literal Docker run. Never treat a limit inside the image command as a host limit."""
    text=re.sub(r'\A(?:\s*#\s*queue-(?:priority|size):[^\n]*\n)*','',command)
    text=without_reporting(text)
    if re.search(r'[;&|\n\r$\x60<>%*?]',text):return None
    match=re.match(r'^(?:MSYS_NO_PATHCONV=1\s+)?docker(?:\.exe)?\s+',text)
    if not match:return None
    try:args=shlex.split(text[match.end():].replace('\\','/'))
    except ValueError:return None
    return docker_target(args,profile=True)


def wrapped_run(body):
    """Recognize a single literal Bash run with simple host-side reporting.

    A quoted sh -c payload is just one argument. Do not expand variables,
    follow redirects, run commands, or give one container's limit to a pipeline.
    """
    # Only the restricted, non-expanding shell grammar below can qualify.
    # Keep ambiguous quoting, substitutions and redirects on the exact-only path.
    tokens=re.compile(r"""'[^']*'|"[^"$\x60\\]*"|[^'"$\\\x60\n\r<>*?~#(){}]+""")
    pos=0
    while pos<len(body):
        match=tokens.match(body,pos)
        if not match:return None
        pos=match.end()
    lexer=shlex.shlex(body,posix=True,punctuation_chars=True)
    lexer.whitespace_split=True
    lexer.commenters=''
    parts=[[]]
    try:
        for word in lexer:
            if word in (';','&&','|'):
                if not parts[-1]:return None
                parts.append([])
            elif re.fullmatch(r'[();<>|&]+',word):return None
            else:parts[-1].append(word)
    except ValueError:return None
    run=None
    for args in parts:
        if not args:return None
        if args[0]=='cd' and len(args)==2 and not run:continue
        if args[0] in ('wc','cat','head','tail','grep'):continue
        if args[:3]==['docker','image','ls'] and run:continue
        if args[0]=='MSYS_NO_PATHCONV=1':args=args[1:]
        if run or not args or args[0] not in ('docker','docker.exe'):return None
        run=docker_target(args[1:],profile=True)
        if not run:return None
    return run


def docker_scope(command,tool):
    """Separate local workload identity from per-container RAM attribution."""
    body=re.sub(r'\A(?:\s*#\s*queue-(?:priority|size):[^\n]*\n)*','',command).strip()
    if not EXTERNAL.search(body):return None,None
    direct=disposable(body)
    if direct:return 'direct',direct
    if re.search(r'(?i)\b(?:ssh|wsl|podman|kubectl|nerdctl|DOCKER_HOST|DOCKER_CONTEXT)\b'
                 r'|(?:^|\s)(?:-H|--host|--context)(?:[=\s]|$)',body):return None,None
    if tool=='Bash':
        run=wrapped_run(body)
        if run:return 'wrapped',run
    # BuildKit and composed workflows can consume daemon RAM which is not
    # visible in a single container. A matching digest permits a size hint,
    # never a learned discount from just the CLI or one service.
    operations=re.findall(r'(?i)(?:^|[\s;&|])docker(?:\.exe)?\s+(buildx?|compose|run|exec)\b',body)
    operations=[op.lower() for op in operations]
    if operations in (['build'],['buildx']):return 'build',None
    if len(operations)>1 or 'compose' in operations or ('run' in operations and container_key(body)=='-'):
        return 'compound',None
    return None,None


def command_shape(cwd,command):
    # Resolve one literal cd. Complex shell scripts retain exact matching.
    text=without_reporting(command)
    move=re.match(r"""^cd\s+(?:--\s+)?(?:"([^"]+)"|'([^']+)'|([^\s;&|]+))\s*(?:&&|;|\n)\s*""",text)
    if move:
        dest=next(x for x in move.groups() if x is not None)
        if re.search(r'[$\x60~%*?]',dest) or dest.startswith(('//','\\\\')):return None
        if os.name=='nt':dest=re.sub(r'^/([a-zA-Z])/',r'\1:/',dest)
        cwd=os.path.normpath(os.path.join(cwd,dest))
        text=text[move.end():]
    scope=worktree_scope(cwd)
    if not scope or EXTERNAL.search(text):return None
    common,relative,root=scope
    # Ignore cosmetic output differences. Keep filters, coverage, concurrency,
    # package selection and the number and directories of test files.
    text=without_reporting(text)
    if re.search(r'[;&|\n$\x60<>]',text):return None
    try:args=shlex.split(text.replace('\\','/'))
    except ValueError:return None
    if not args:return None
    args=[a.replace(root.as_posix()+'/', './') for a in args]
    if args[0].startswith('node_modules/.bin/'):args[0]='./'+args[0]
    if args[0].startswith('./node_modules/.bin/') and re.fullmatch(r'vitest|jest|tsc|eslint',args[0].split('/')[-1]):
        args[0]=args[0].split('/')[-1]
    if 'vitest' in args and args.count('--maxWorkers')==1:
        pos=args.index('--maxWorkers')
        if pos+1<len(args) and args[pos+1].isdigit():args[pos:pos+2]=['--maxWorkers='+args[pos+1]]
    import workloads
    if not workloads.workload_size(args) and not re.fullmatch(r'(?:[.]/node_modules/.bin/)?(?:pnpm|npm|npx|yarn|bun|vitest|jest|node|tsc|tsgo|eslint|pytest|python3?|cargo|go|dotnet|turbo)(?:\.cmd)?',args[0]):return None
    shape=[]
    for arg in args:
        if arg in ('--reporter=dot','--reporter=default','--reporter=verbose'):continue
        if not arg.startswith('-') and re.fullmatch(r'[\w./@-]+\.(?:test|spec)\.[cm]?[jt]sx?',arg):
            arg=Path(arg).parent.as_posix()+'/*.'+arg.rsplit('.',2)[-2]+'.'+arg.rsplit('.',1)[-1]
        elif not arg.startswith('-') and re.fullmatch(r'[\w./-]*\btest_\w+\.py',arg):
            arg=Path(arg).parent.as_posix()+'/test_*.py'
        elif not arg.startswith('-') and re.fullmatch(r'[\w./-]+',arg):
            testfile=re.fullmatch(r'\w+?(_(?:spec|test)\.(?:rb|py|go|dart|exs)|(?:Tests?|Spec)\.(?:php|java|kt|cs|scala|swift))',Path(arg).name)
            if testfile:arg=Path(arg).parent.as_posix()+'/*'+testfile[1]
        shape.append(arg)
    return ['workload-v2',common,relative,shape]


def fingerprint(event,command):
    # Labels and priority are routing metadata, not part of the workload.
    lines=command.splitlines()
    while lines and re.match(r'#\s*queue-(?:priority|size|class):',lines[0].strip()):lines=lines[1:]
    if not event.get('cwd'):return '-'
    body='\n'.join(lines).strip()
    if EXTERNAL.search(re.sub(r'(?i)\.docker\.(?=(?:test|spec)\.)','.',body)):
        scope_kind,run=docker_scope(body,event['tool_name'])
        if scope_kind=='direct':
            scope=worktree_scope(event['cwd'])
            location=scope[:2] if scope else os.path.normcase(os.path.normpath(event['cwd']))
            key=['docker-run-v1',location,event['tool_name'],run[0]]
            return hashlib.sha256(json.dumps(key).encode()).hexdigest()[:32]
        if scope_kind:
            # Include every argument, host-side operation and input redirect.
            key=['docker-shell-v1',scope_kind,os.path.normcase(os.path.normpath(event['cwd'])),event['tool_name'],body]
            return hashlib.sha256(json.dumps(key).encode()).hexdigest()[:32]
        if container_key(command)=='-':return '-'
    shape=command_shape(event['cwd'],body)
    key=[event['tool_name'],shape] if shape else [os.path.normcase(os.path.normpath(event['cwd'])),event['tool_name'],body]
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()[:32]


def family_key(event,command):
    """Pool similar targeted tests inside one repository, package and runner."""
    if not event.get('cwd'):return '-'
    body=re.sub(r'\A(?:\s*#\s*queue-(?:priority|size|class):[^\n]*\n)*','',command)
    shape=command_shape(event['cwd'],body)
    if not shape:return '-'
    _,common,relative,args=shape
    # Preserve filters, coverage, parallelism, number of files and package.
    # A full suite never inherits the estimate of a targeted test.
    normalized=[]
    targeted=False
    pattern=False
    for arg in args:
        if pattern:
            normalized.append('<match>')
            pattern=False
            targeted=True
            continue
        if arg in ('-t','--testNamePattern','--test-name-pattern','-k'):
            pattern=True
        elif arg.startswith(('--testNamePattern=','--test-name-pattern=')):
            arg=arg.partition('=')[0]+'=<match>'
            targeted=True
        elif ('*.' in arg or 'test_*.' in arg or '/*' in arg) and '..' not in arg.split('/'):
            # Retain the package prefix, collapsing only subdirectories of
            # conventional source/test roots. Never fold an unknown path.
            match=re.fullmatch(r'((?:[^/]+/)*?(?:src|tests?|spec|__tests__)/)(?:[^/]+/)*([^/]+)',arg)
            if match:
                arg=match[1]+match[2]
                targeted=True
        normalized.append(arg)
    if not targeted or pattern:return '-'
    key=['related-tests-v1',common,relative,event['tool_name'],normalized]
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()[:32]


def load_peaks(state):
    path=state/'shell-ram.json'
    try:
        if path.resolve()!=path or path.stat().st_size>524288:return {}
        raw=json.loads(path.read_bytes())
        if not isinstance(raw,dict):return {}
        now=int(time.time())
        return {key:[stamp,rows] for key,(stamp,rows) in raw.items()
                if PROFILE.fullmatch(key) and type(stamp) is int and 0<=now-stamp<30*86400
                and type(rows) is list and 1<=len(rows)<=6
                and all(type(p) is int and 0<p<=1048576 and type(ok) is bool for p,ok in rows)}
    except (ValueError,OSError,TypeError):return {}


def forecast(info,history):
    if info.get('dockerScope'):
        # No trustworthy per-job accounting for this whole command.
        return _forecast(info,{})
    cost,hits=_forecast(info,history)
    limit=info.get('dockerLimitMiB')
    # Only a literal single-container command supplies this bound. Allow
    # for the native CLI and never use it for a running job's measured peak.
    if type(limit) is int and 0<limit<=65536:
        cost=min(cost,max(1024,limit+256))
    return cost,hits


def _forecast(info,history):
    default=COSTS[info['size']]
    _,rows=history.get(info.get('profile'),(0,()))
    successes=sum(ok for _,ok in rows)
    hint=info.get("sizeHint")
    if hint=="large" and successes<2:default=default*5//4
    if not rows:
        if hint=="small" and PROFILE.fullmatch(info.get("profile","")):
            # No observation yet. A focused check gets the two-success floor.
            # Keep compound builds/unknown VM scopes at their old reservation.
            if info.get('dockerScope') or info.get('postgres'):default=default*3//4
            else:default=max(1024,default*3//8)
        # The exact profile always wins. Related runs give a bounded
        # starting point only when this workload has never been measured.
        family=info.get('family')
        if isinstance(family,str) and PROFILE.fullmatch(family) and PROFILE.fullmatch(info.get('profile','')):
            _,peers=history.get(family,(0,()))
            good=sum(ok for _,ok in peers)
            if peers:
                peak=max(value for value,_ in peers)
                safe=peak+max(512,(peak+2)//3)
                floor=COSTS[info['size']] if not good and hint=='small' else default
                if good>=2:floor=max(1024,(default+1)//2)
                elif good==len(peers)==1:floor=max(1024,(default*3+3)//4)
                return max(floor,((safe+127)//128)*128),0
        return default,0
    peak=max(value for value,_ in rows)
    padded=peak+max(384,(peak+3)//4)
    # A clean first observation can save at most a quarter. Repeated
    # successes unlock the normal floor. Never ignore a larger peak.
    floor=default
    if successes>=2:floor=max(1024,default*3//8)
    elif successes==len(rows)==1:floor=max(1024,(default*3+3)//4)
    if len(rows)>=3 and all(ok for _,ok in rows[-3:]):floor=min(floor,max(768,default//4))
    return max(floor,((padded+127)//128)*128),successes


def _track_shell(info):
    # Keep a handle for the exit status. A newly reused PID cannot qualify.
    handle=api.OpenProcess(0x101000,False,info['pid'])
    if not handle:return None
    if birth(info['pid'])==info['birth']:return w.HANDLE(handle)
    api.CloseHandle(w.HANDLE(handle))
    return None


def _group_name(key):
    return 'Local\\ClaudeWorker-'+key if key and TICKET.fullmatch(key) else None


def _reopen_group(info,key):
    # Only reopen the ticket's own group. Never regroup a running shell.
    name=_group_name(key)
    if not name:return None
    handle=api.OpenJobObjectW(6,False,name) or api.OpenJobObjectW(4,False,name)
    if not handle:return None
    group=w.HANDLE(handle)
    if info['pid'] in (_members(group) or ()) and birth(info['pid'])==info['birth']:return group
    api.CloseHandle(group)
    return None


def _group(info,key=None):
    """Account for shell descendants after a short-lived launcher exits."""
    if not info.get('waiter') or birth(info['waiter'])!=info['started']:return None
    children,_=_children()
    # Only group the shell while the slot helper is still waiting below it.
    direct=children.get(info['pid'],())
    if info['waiter'] not in direct and not any(info['waiter'] in children.get(p,()) for p in direct):
        return None
    process=api.OpenProcess(0x1101,False,info['pid'])
    if not process:return None
    try:
        if birth(info['pid'])!=info['birth']:return None
        ctypes.set_last_error(0)
        group=api.CreateJobObjectW(None,_group_name(key))
        if not group:return None
        if ctypes.get_last_error()==183:  # Never join a pre-existing object.
            api.CloseHandle(w.HANDLE(group))
            return None
        # Scheduler affinity only. No process-count, memory or kill limits.
        if api.AssignProcessToJobObject(w.HANDLE(group),w.HANDLE(process)):return w.HANDLE(group)
        api.CloseHandle(w.HANDLE(group))
        return None
    finally:api.CloseHandle(w.HANDLE(process))


def _members(group):
    # JOBOBJECT_BASIC_PROCESS_ID_LIST has two DWORDs followed by ULONG_PTRs.
    for limit in (128,1024,4096):
        data=ctypes.create_string_buffer(8+limit*ctypes.sizeof(ctypes.c_size_t))
        if api.QueryInformationJobObject(group,3,data,len(data),None):
            assigned,count=(w.DWORD*2).from_buffer(data)
            if assigned==count and count<=limit:return list((ctypes.c_size_t*count).from_buffer(data,8))
        elif ctypes.get_last_error()!=234:break
    return None


def cpu_mask(allowed,lane,width):
    # Use only processors available to this worker. Rotate concurrent groups.
    bits=[1<<i for i in range(allowed.bit_length()) if allowed & (1<<i)]
    return sum(bits[(lane*width+i)%len(bits)] for i in range(min(width,len(bits))))


def _limit_group(job,width):
    group=job.get('group')
    if not group or not width or sys.platform!='win32':return False
    if job.get('width')==width:return True
    allowed=ctypes.c_size_t()
    system=ctypes.c_size_t()
    if not api.GetProcessAffinityMask(w.HANDLE(-1),ctypes.byref(allowed),ctypes.byref(system)):return False
    mask=cpu_mask(allowed.value,job['lane'],width)
    if not mask:return False
    # JobObjectBasicLimitInformation. Inherited CPU affinity also makes
    # Node's availableParallelism reflect the job's share of the host.
    limits=BasicLimits()
    if not api.QueryInformationJobObject(group,2,ctypes.byref(limits),ctypes.sizeof(limits),None):return False
    if limits.flags & ~0x10:return False
    limits.flags=0x10
    limits.affinity=mask
    if not api.SetInformationJobObject(group,2,ctypes.byref(limits),ctypes.sizeof(limits)):return False
    job['width']=width
    return True


def _close_job(job):
    api.CloseHandle(job['handle'])
    if job.get('group'):api.CloseHandle(job['group'])


def _finished(handle):
    if api.WaitForSingleObject(handle,0)==258:return None
    code=w.DWORD()
    return bool(api.GetExitCodeProcess(handle,ctypes.byref(code)) and code.value==0)


def hold_groups(state,handles,pinned):
    """Keep the job names alive until the replacement has reopened them."""
    folder=state/'slots'
    if not folder.is_dir() or folder.resolve()!=folder:return
    for path in folder.glob('*.live'):
        if not TICKET.fullmatch(path.stem) or path.stem in pinned:continue
        try:
            if path.resolve()!=path or path.stat().st_size>512:continue
            group=_reopen_group(json.loads(path.read_bytes()),path.stem)
            if group:
                handles.callback(api.CloseHandle,group)
                pinned.add(path.stem)
        except (ValueError,KeyError,OSError,TypeError,OverflowError):continue


def handover(state,previous,handles):
    """Request a cooperative exit of this exact listener, never a forced stop."""
    if not TICKET.fullmatch(previous):raise ValueError('Invalid previous launch')
    def current():
        snap=json.loads((state/'status.json').read_bytes())
        if (snap.get('launchId')!=previous or not snap.get('canReload') or
                snap.get('active') or snap.get('draining') or not 0<=time.time()-snap['time']<20):
            raise RuntimeError('Reload needs a current listener with no managed jobs')
        return snap['pid']
    pid=current()
    owner=api.OpenProcess(0x100000,False,pid)
    if not owner:raise RuntimeError('Previous listener unavailable')
    owner=w.HANDLE(owner)
    handles.callback(api.CloseHandle,owner)
    pinned=set()
    hold_groups(state,handles,pinned)
    if current()!=pid:raise RuntimeError('Listener changed')
    # The old listener removes its marker when it exits. Keep collecting
    # handles for any last native grant in flight when the signal arrived.
    marker=state/('reload-'+previous)
    marker.touch(exist_ok=False)
    while True:
        ready=api.WaitForSingleObject(owner,200)
        if ready==0:return
        if ready!=258:raise OSError('Cannot wait for previous listener')
        hold_groups(state,handles,pinned)


class ShellHistory:
    """One sampler per listener. Never infer success from a disappeared ticket."""
    def __init__(self,state,read_containers=None,resolve=None):
        self.resolve=resolve
        self.state=state
        self.read_containers=read_containers
        self.width=None
        self.probe=threading.Thread(target=self._containers,daemon=True,name='shell-containers')
        self.history=load_peaks(state)
        self.jobs={}
        self.lock=threading.Lock()
        self.stop=threading.Event()
        self.thread=threading.Thread(target=self._run,daemon=True,name='shell-memory')

    def __enter__(self):
        self.resume()
        self.thread.start()
        if self.read_containers:self.probe.start()
        return self

    def __exit__(self,*args):
        self.stop.set()
        self.thread.join()
        if self.read_containers:self.probe.join(timeout=1)

    def _restore(self,path,info):
        # Only the current ticket, shell and process creation times can
        # re-establish ownership. Do not assume a reused PID is a child.
        checkpoint=path.with_suffix('.sample')
        try:
            if (checkpoint.resolve()!=checkpoint or not checkpoint.is_file()
                    or checkpoint.stat().st_size>65536):return 0
            data=json.loads(checkpoint.read_bytes())
            if data['root']!=[info['pid'],info['birth'],info['started']]:return 0
            if type(data['peak']) is not int or not 0<=data['peak']<=1048576:return 0
            members={pid:start for pid,start in data['members']
                     if type(pid) is int and 0<pid<2**32 and type(start) is int and
                     start>=info['started'] and birth(pid)==start}
            info['restored']=members
            info['members']=list(members)
            return data['peak']
        except (OSError,ValueError,TypeError,KeyError,RuntimeError):return 0

    def _save(self,key,job,final=False):
        if not TICKET.fullmatch(key):return
        now=time.monotonic()
        if not final and now-job.get('saved',-10)<5:return
        info=job['info']
        path=self.state/'slots'/(key+'.sample')
        tmp=path.with_suffix('.'+secrets.token_hex(8)+'.tmp')
        try:
            if not path.with_suffix('.live').is_file():return
            members=list(info.get('identities',{}).items())[:1024]
            data=dict(root=[info['pid'],info['birth'],info['started']],peak=job['peak'],members=members)
            if data!=job.get('checkpoint'):
                with tmp.open('x') as stream:json.dump(data,stream,separators=(',',':'))
                os.replace(tmp,path)
                job['checkpoint']=data
            job['saved']=now
        except (OSError,TypeError,KeyError,ValueError):pass
        finally:
            try:tmp.unlink(missing_ok=True)
            except OSError:pass

    def resume(self):
        folder=self.state/'slots'
        if not folder.is_dir() or folder.resolve()!=folder:return
        for path in folder.glob('*.live'):
            try:
                if TICKET.fullmatch(path.stem) and path.resolve()==path and path.stat().st_size<=512:
                    self.watch(path,inherited=True)
            except (OSError,RuntimeError):continue

    def watch(self,path,inherited=False):
        try:
            info=json.loads(path.read_bytes())
            for field in ('members','identities','restored','external','unmeasured','vmMiB','vmAt','vmLimitMiB','clients','groupVerified'):
                info.pop(field,None)
            if inherited and (info['size'] not in COSTS or type(info['started']) is not int
                              or type(info['waiter']) is not int):return
            handle=_track_shell(info)
            if handle:
                peak=self._restore(path,info) if inherited else 0
                try:group=_reopen_group(info,path.stem) if inherited else _group(info,path.stem)
                except (OSError,AttributeError,KeyError):group=None
                with self.lock:
                    occupied={j.get('lane') for j in self.jobs.values()}
                    lane=next(n for n in range(len(occupied)+1) if n not in occupied)
                    job=dict(info=info,handle=handle,group=group,peak=peak,count=0,inherited=inherited,lane=lane,declared=info.get('container'))
                    self.jobs[path.stem]=job
                    _limit_group(job,self.width)
        except (OSError,ValueError,TypeError,KeyError):pass

    def tune(self,width):
        with self.lock:
            self.width=width
            return sum(_limit_group(job,width) for job in self.jobs.values())

    def learn(self,key,peak,ok,family=None):
        if not peak:return
        now=int(time.time())
        history={k:v for k,v in self.history.items() if 0<=now-v[0]<30*86400}
        keys=[key]
        if isinstance(family,str) and PROFILE.fullmatch(family) and family!=key:keys.append(family)
        for name in keys:
            rows=history.pop(name,[0,[]])[1]
            history[name]=[now,(rows+[[peak,ok]])[-6:]]
        self.history=dict(list(history.items())[-512:])
        tmp=self.state/('shell-ram-'+secrets.token_hex(8)+'.tmp')
        try:
            with tmp.open('x') as f:json.dump(self.history,f,separators=(',',':'))
            os.replace(tmp,self.state/'shell-ram.json')
        finally:tmp.unlink(missing_ok=True)

    def _discover(self):
        # Only unique, in-group clients can fill in a missing ticket name.
        with self.lock:jobs=list(self.jobs.values())
        for job in jobs:
            info=job['info']
            if info.get('dockerScope'):continue
            clients=info.get('clients',{})
            owner=next(iter(clients)) if len(clients)==1 and all(clients.values()) else None
            if job.get('lookup')==owner:continue
            key=live_target(owner) if owner and not job.get('declared') else None
            cid=None
            if isinstance(key,tuple):
                started=owner[1]/10_000_000-11644473600
                if time.time()-started<2:continue
                try:match=self.resolve(started,*key) if self.resolve else None
                except (OSError,ValueError,subprocess.SubprocessError):match=None
                key,cid=match or (None,None)
                if birth(owner[0])!=owner[1]:continue
            with self.lock:
                if clients!=info.get('clients'):continue
                job['lookup']=owner
                job['containerId']=cid
                job.pop('vm_at',None)
                if job.get('declared'):continue
                info.pop('container',None)
                if key:
                    info['container']=key
                    job['discovered']=True

    def _update_containers(self,rows,now):
        with self.lock:
            keys=[j['info'].get('container') for j in self.jobs.values()]
            for job in self.jobs.values():
                key=job['info'].get('container')
                if not key:continue
                if key not in rows:
                    job.pop('vm_at',None)
                    continue
                if keys.count(key)!=1:
                    job['ambiguous']=True
                    job['missed']=True
                    job.pop('vm_at',None)
                    continue
                clients=job['info'].get('clients',{})
                if ((job.get('discovered') and job.get('lookup') not in clients)
                        or (clients and (len(clients)!=1 or not all(clients.values())))):
                    job['missed']=True
                    job.pop('vm_at',None)
                    continue
                job['vm_owner']=clients
                used,limit,*ids=rows[key]
                if job.get('containerId') and ids!=[job['containerId']]:
                    job.pop('vm_at',None)
                    job['missed']=True
                    continue
                if job.get('ambiguous'):
                    # A peer has left. Resume only after a fresh, exclusive
                    # observation. The incomplete history stays disqualified.
                    if not (len(clients)==1 and all(clients.values()) and used and limit and
                            len(ids)==1 and re.fullmatch('[a-f0-9]{64}',ids[0])):continue
                    job.pop('ambiguous')
                if 'dockerLimitMiB' in job['info']:
                    # A disposable container can get a new name on each run.
                    # Require one immutable ID, promptly sampled without gaps.
                    first=job.get('dockerSince',now)
                    if (not ids or not ids[0] or not clients
                            or job.setdefault('measuredId',ids[0])!=ids[0]
                            or now-job.get('measuredAt',first)>8):
                        job['missed']=True
                    job['measuredAt']=now
                job['limit']=limit
                job['vm']=used
                job['vm_at']=now
                job['vm_samples']=job.get('vm_samples',0)+int(used>=64)
                job['peak']=max(job['peak'],used)

    def _containers(self):
        while not self.stop.wait(1):
            try:self._discover()
            except (OSError,ValueError,AttributeError):continue
            with self.lock:
                needed=any(j['info'].get('container') for j in self.jobs.values())
            if not needed:continue
            try:self._update_containers(self.read_containers(),time.monotonic())
            except Exception:pass  # A failed probe must never stall shell admission.
            self.stop.wait(2)

    @staticmethod
    def _vm(job):
        if job.get('vm_owner',{})!=job['info'].get('clients',{}):return 0
        if job.get('ambiguous') or time.monotonic()-job.get('vm_at',-10)>8:return 0
        return job.get('vm',0)

    def _sample_jobs(self):
        with self.lock:jobs=list(self.jobs.items())
        if not jobs:return
        for _,job in jobs:
            info=job['info']
            members=_members(job['group']) if job.get('group') else []
            # Keep children observed below a short-lived parent, even on
            # hosts without grouping. Check birth times on every reading.
            info['groupVerified']=info['pid'] in (members or ())
            if info.pop('unmeasured',False):job['missed']=True
            info.pop('external',None)
            pinned=info.get('identities',info.get('restored',{}))
            info['restored']=pinned
            info['members']=set(members or ()).union(pinned)
        samples=reservations([job['info'] for _,job in jobs],observe=True)
        for (key,job),(_,used) in zip(jobs,samples):
            info=job['info']
            if 'dockerLimitMiB' in info and info.get('external'):
                clients=info.get('clients',{})
                job.setdefault('dockerSince',time.monotonic())
                if (len(clients)!=1 or not all(clients.values())
                        or job.setdefault('singleClient',clients)!=clients):
                    job['missed']=True
            elif info.get('external') and not info.get('container'):job['missed']=True
            used+=self._vm(job)
            job['peak']=max(job['peak'],used)
            job['count']+=int(used>=32)
            ok=_finished(job['handle'])
            if ok is None:
                self._save(key,job)
                continue
            with self.lock:
                if self.jobs.pop(key,None) is None:continue
            _close_job(job)
            try:(self.state/'slots'/(key+'.sample')).unlink(missing_ok=True)
            except OSError:pass
            # A listener handover may miss an interim peak or container.
            if job.get('inherited') or job.get('missed') or info.get('unmeasured') or info.get('dockerScope'):continue
            if not PROFILE.fullmatch(info.get('profile','')):continue
            if 'dockerLimitMiB' in info:
                if (not job.get('ambiguous') and job.get('singleClient') and job.get('measuredId')
                        and job.get('vm_samples',0)>=3 and time.monotonic()-job['measuredAt']<=8):
                    self.learn(info['profile'],job['peak'],ok)
            elif job.get('discovered'):continue
            elif info.get('container'):
                if not job.get('ambiguous') and job.get('vm_samples',0)>=2:
                    self.learn(info['profile'],job['peak'],ok)
            elif not info.get('external'):
                self.learn(info['profile'],job['peak'],ok and job['count']>=3 and not info.get('unmeasured'),info.get('family'))

    def _run(self):
        try:
            while not self.stop.wait(.5):
                try:self._sample_jobs()
                except (AttributeError,ValueError,OSError,OverflowError):pass
        finally:
            for key,job in self.jobs.items():
                self._save(key,job,final=True)
                _close_job(job)

    def estimate(self,path,info):
        cost,hits=forecast(info,self.history)
        with self.lock:
            job=self.jobs.get(path.stem)
            if not job and path.suffix=='.live' and (hits<2 or info.get('container')):
                # A listener restart loses the old process group and peak.
                # Only a qualified native history can justify a lower reservation.
                return max(cost,COSTS[info['size']])
            if job:
                # Use the last complete sample, never an in-progress traversal.
                info['restored']=job['info'].get('identities',job['info'].get('restored',{}))
                info['members']=tuple(info['restored'])
                info['inherited']=job.get('inherited',False)
                info['groupVerified']=job['info'].get('groupVerified',False)
                if job['info'].get('unmeasured'):info['unmeasured']=True
                info['seenPeak']=job['peak']
                if info['inherited'] and hits<2:cost=max(cost,COSTS[info['size']])
                if job['info'].get('container'):
                    info['container']=job['info']['container']
                    info['vmMiB']=self._vm(job)
                    info['vmLimitMiB']=job.get('limit',0) if info['vmMiB'] else 0
                    info['vmAt']=job.get('vm_at',-100)
                    if not info['vmMiB']:cost=max(cost,COSTS[info['size']])
                elif job['info'].get('external') or job['info'].get('unmeasured'):cost=max(cost,COSTS[info['size']])
                cost=max(cost,job['peak'])
                info['sampled']=not (info.get('dockerScope') or job['info'].get('unmeasured') or job['info'].get('external')
                                     or job['info'].get('container'))
        return cost


def uses_postgres(command):
    # A lane for shared test databases, never a query parser or an SQL rewrite.
    # Leave reads such as pg_isready and psql -c SELECT outside this queue.
    text=re.sub(r"(?ms)<<-?\s*(['\x22])(\w+)\1\s*\n.*?^\2[ \t]*$",'',command)
    text='\n'.join(line for line in text.splitlines() if not line.lstrip().startswith('#')
                   and not (READER.match(line.lstrip()) and not re.search(r'[;&|]|\$\(|\x60',line)))
    if re.search(r'(?i)\b(?:PGHOST|PGDATABASE|DB_CONNECTION\s*=\s*pgsql)\b|postgres(?:ql)?://',text):
        import workloads
        if any(workloads.workload_text(seg) for seg in re.split(r'[;&|\n]',text)):return True
    return (bool(re.search(r'(?im)^\s*#\s*queue-postgres:\s*shared\s*$',command))
            or bool(re.search(r'(?i)(?:^|[\s;/&|])(?:dropdb|createdb|pg_restore)(?:\.exe)?\s',text))
            or bool(re.search(r'(?i)\bpsql\b',text) and re.search(
                r'(?i)\b(?:drop|create)\s+database\b|\b(?:drop|create)db\b',text))
            or bool(re.search(r'(?i)\b(?:phpunit|pest|artisan\s+(?:test|migrate)|pytest|vitest|jest|test)\b',text)
                    and re.search(r'(?i)\b(?:DB_HOST|PGHOST|DB_CONNECTION\s*=\s*pgsql|postgres|pgsql\b)',text))
            or bool(re.search(r'(?i)\b(?:phpunit|pest|artisan\s+(?:test|migrate))\b',text)
                    and re.search(r'(?i)--(?:network|net)(?:=|\s+)(?!none\b)\S+',text)))


def pressure(state,source):
    # Attribute subagents to the parent session. This is a bound on waiting
    # shells only. Running checks and every accepted ticket stay untouched.
    root=state/'slots'
    if os.name!='nt' or not root.is_dir() or root.resolve()!=root:return
    width=max(1,sum(1 for _ in root.glob('*.live')))
    session_limit=min(8,max(4,2*width))
    total_limit=min(32,max(12,4*width))
    total=own=0
    for path in root.glob('*.wait'):
        try:
            if not TICKET.fullmatch(path.stem) or path.is_symlink() or path.stat().st_size>512:continue
            info=json.loads(path.read_bytes())
            if (birth(info['pid'])!=info['birth'] or birth(info['waiter'])!=info['started']):continue
            total+=1
            if info.get('sourceSession')==source:own+=1
        except (OSError,KeyError,ValueError,TypeError,AttributeError,OverflowError):continue
    if total>=total_limit or own>=session_limit:
        return (f'Not queued. Waiting checks: {own} from this source, {total} total. '
                'Keep existing jobs. Wait for a completion and check Worker.ps1 Queue '
                'before submitting more. Do not retry in a loop or bypass the worker.')


def publish_ticket(tmp,path,source):
    # The hook is a cheap preflight. Serialize the final check to handle
    # simultaneous calls and explicit slot users, including non-Claude shells.
    with (STATE/'submit.lock').open('a+b') as lock:
        for _ in range(100):
            if _try_lock(lock):break
            time.sleep(.02)
        else:raise SystemExit('Submission busy. Nothing queued. Wait for a completion.')
        reason=pressure(STATE,source)
        if reason:raise SystemExit(reason)
        tmp.rename(path)


def ticket_options(event,command):
    # Optional first-line directive, identical in Bash and PowerShell. Never
    # copy a command, working directory or raw session identifier to the queue.
    rank=label=hint=None
    for line in command.splitlines():
        line=line.strip()
        if re.fullmatch(r'#\s*queue-(?:docker:\s*(?:disposable|keep)|postgres:\s*shared|class:\s*(?:light|regular|large))',line):continue
        if not re.match(r'#\s*queue-(?:priority|size):',line):break
        match=re.fullmatch(r'#\s*queue-priority:\s*(100|[1-9]?[0-9])(?:\s+([\w.-]{1,48}))?',line,re.ASCII)
        size=re.fullmatch(r'#\s*queue-size:\s*(small|normal|large)',line)
        if match and rank is None:rank,label=match.groups()
        elif size and hint is None:hint=size[1]
        else:raise ValueError('Use # queue-priority: 0..100 [label] and # queue-size: small|normal|large once each.')
    label=label or re.sub('[^a-zA-Z0-9_.-]','_',Path(event.get('cwd') or '.').name)[:48] or 'shell'
    session=event.get('session_id') or os.environ.get('CLAUDE_CODE_SESSION_ID','')
    source=hashlib.sha256(session.encode()).hexdigest()[:10] if session else '-'
    return [rank or '50',label,source,fingerprint(event,command),hint or 'normal']


# Only the installed worker can be approved. Treat other shell syntax as an
# ordinary Claude request, including any extra statements or output redirects.
WORKER_OPTIONS={
    'status':(), 'list':(), 'stop':(), 'reload':('listeneronly',),
    'start':('listeneronly','ondemand'), 'register':('sshalias',),
    'mode':('schedulingmode',), 'queue':('sshalias',),
    'priority':('jobid','priority','sshalias'),
    'submit':('project','suite','target','size','priority','failfast'),
}
WORKER_VALUES={
    'project':r'[a-z0-9][a-z0-9_.-]{0,62}',
    'suite':r'[a-z][a-z0-9_-]{0,63}',
    'sshalias':r'[a-z0-9][a-z0-9_.-]*',
    'jobid':r'(?:[a-f0-9]{16}|[a-f0-9]{32})',
    'priority':r'(?:100|[1-9]?[0-9])',
    'target':r'[a-z0-9_@.][a-z0-9_@. /\\+-]{0,239}',
    'size':r'(?:small|normal|large)',
    'schedulingmode':r'(?:throughput|balanced|conservative)',
}


def worker_action(tool,command):
    """Accept one literal invocation. Never infer trust from a basename."""
    if tool not in ('PowerShell','Bash') or not isinstance(command,str) or len(command)>4096:return None
    if '\n' in command or '\r' in command:return None
    script=ROOT/'Worker.ps1'
    path=script.as_posix()
    if not re.fullmatch(r'[a-zA-Z0-9_:. /()+-]+',path) or path.startswith('//'):return None
    text=command.strip(' \t')
    ps=tool=='PowerShell'
    preview=False
    if ps:
        text,n=re.subn(r'[ \t]*\|[ \t]*Select-Object[ \t]+-(?:First|Last)[ \t]+[1-9][0-9]{0,3}$',
                      '',text,flags=re.I|re.ASCII)
        preview=bool(n)
        # Older sessions surrounded Queue with this fixed line-count preview.
        # Never grant a general assignment, expression or second statement.
        if preview and text.startswith('$q = ') and text.endswith('; "waiting: $(@($q).Count)"; $q'):
            text=text[5:].removesuffix('; "waiting: $(@($q).Count)"; $q')
            if not text.endswith(' Queue'):return None
    # Recognize literal arguments only. Avoid interpreting shell operators,
    # escapes, variable references, expressions, splats or wildcard paths.
    tokens=re.findall(r"""'[^']*'|"[^"]*"|[^ \t'"]+""",text)
    if not tokens or re.sub(r'[ \t]+',' ',text)!=re.sub(r'[ \t]+',' ',' '.join(tokens)):return None
    launcher=tokens.pop(0)
    if re.fullmatch(r'pwsh(?:\.exe)?',launcher,re.I|re.ASCII):
        for flag in ('-noprofile','-noninteractive'):
            if tokens and tokens[0].lower()==flag:tokens.pop(0)
        if not tokens or tokens.pop(0).lower()!='-file':return None
    elif not ps:return None
    elif launcher!='&':
        if launcher.startswith(("'",'"')):return None
        tokens.insert(0,launcher)
    if not tokens:return None
    literal=tokens.pop(0)
    if literal.startswith(("'",'"')):literal=literal[1:-1]
    elif any(ch in literal for ch in '()'):return None
    if ps:literal=literal.replace('\\','/')
    if literal!=path or not script.is_file() or script.resolve()!=script:return None
    if not tokens:return 'status'
    if tokens[0].lower()=='-action':tokens.pop(0)
    if not tokens:return None
    action=tokens.pop(0).lower()
    if action not in WORKER_OPTIONS:return None
    if preview and action not in ('queue','status','list'):return None
    seen=set()
    while tokens:
        option=tokens.pop(0).lower()
        if not option.startswith('-'):return None
        key=option[1:]
        if key not in WORKER_OPTIONS[action] or key in seen:return None
        seen.add(key)
        if key not in WORKER_VALUES:continue
        if not tokens:return None
        value=tokens.pop(0)
        if value.startswith(("'",'"')):value=value[1:-1]
        elif value.startswith('@') or '\\' in value and not ps:return None
        if not re.fullmatch(WORKER_VALUES[key],value,re.I|re.ASCII):return None
        if key=='target' and '..' in value.replace('\\','/').split('/'):return None
    if action=='submit' and 'project' not in seen:return None
    if action=='priority' and not {'jobid','priority'}<=seen:return None
    if action=='register' and 'sshalias' not in seen:return None
    if 'ondemand' in seen and 'listeneronly' not in seen:return None
    return action


def hook(event,allow_worker=False):
    tool=event.get('tool_name')
    if tool not in ('Bash','PowerShell'):return
    inputs=event.get('tool_input') or {}
    command=inputs.get('command','')
    if allow_worker and event.get('permission_mode','default') in ('default','acceptEdits','auto'):
        action=worker_action(tool,command)
        if action:
            return {'hookSpecificOutput':{'hookEventName':'PreToolUse','permissionDecision':'allow',
                    'permissionDecisionReason':'Approved installed Worker.ps1 action: '+action}}
    for line in command.splitlines():
        line=line.strip()
        if not line.startswith('#'):break
        if re.match(r'#\s*queue-class:',line) and not re.fullmatch(r'#\s*queue-class:\s*(light|regular|large)',line):
            return {'hookSpecificOutput':{'hookEventName':'PreToolUse','permissionDecision':'deny',
                    'permissionDecisionReason':'Use # queue-class: light, regular or large for an unfamiliar tool.'}}
    size=classify(command)
    pg=uses_postgres(command)
    if pg and not size:size='light'
    import check_storage,shell_cleanup
    if not size and shell_cleanup.policy(command)=='disposable':size='regular'
    if not size:return
    # The permission system still sees the original command. No allow rule,
    # shell payload, working directory or environment crosses the worker boundary.
    args=[Path(sys.executable).as_posix(),'-I','-B','-S',Path(__file__).resolve().as_posix(),'wait-width',size]
    try:
        options=ticket_options(event,command)
        reason=pressure(STATE,options[2])
        if reason:raise ValueError(reason)
        adjusted=check_storage.docker_command(command,BUILD_ENV,state=STATE)
        adjusted,lease=shell_cleanup.mark(adjusted)
    except ValueError as exc:
        return {'hookSpecificOutput':{'hookEventName':'PreToolUse','permissionDecision':'deny','permissionDecisionReason':str(exc)}}
    kind,run=docker_scope(command,tool)
    opaque=kind in ('build','compound')
    args+=options+['-' if opaque else container_key(command)]
    family=family_key(event,command)
    if opaque:args.extend(['-',kind])
    elif run and run[1]<=65536:args.extend([family,str(run[1])])
    elif family!='-':args.append(family)
    if pg:args.insert(6,'--postgres')
    if lease:
        # A separate flag leaves the positional protocol for pre-upgrade waiters intact.
        args.insert(6,'--cleanup='+lease)
    # Only the validated digit crosses back to the shell. Capture the parent
    # before command substitution so the ticket belongs to the actual shell.
    keys=('TURBO_CONCURRENCY','npm_config_workspace_concurrency','GOMAXPROCS',
          'RAYON_NUM_THREADS','CARGO_BUILD_JOBS','CMAKE_BUILD_PARALLEL_LEVEL',
          'DOTNET_PROCESSOR_COUNT','CTEST_PARALLEL_LEVEL','PYTEST_XDIST_AUTO_NUM_WORKERS')
    if tool=='Bash':
        prefix='__cw_pid=$(< /proc/$BASHPID/winpid); __cw_tasks=$('+shlex.join(args)+' "$__cw_pid") || exit $?\n'
        prefix+='case "$__cw_tasks" in 1|2) ;; *) exit 1 ;; esac\n'
        for key in keys:
            prefix+='[ "$'+'{'+key+'-}" = 1 ] || export '+key+'="$__cw_tasks"\n'
        prefix+='unset __cw_pid __cw_tasks\n'
    else:
        prefix='$__cw_tasks = & '+' '.join("'"+s.replace("'","''")+"'" for s in args)+' $PID\n'
        prefix+="if ($LASTEXITCODE -ne 0 -or $__cw_tasks -notin '1','2') {throw 'Local worker slot unavailable'}\n"
        for key in keys:
            prefix+="if ($env:"+key+" -ne '1') { $env:"+key+" = $__cw_tasks }\n"
        prefix+='Remove-Variable __cw_tasks\n'
    if BUILD_ENV:
        if tool=='Bash':
            prefix+='export '+' '.join(k+'='+shlex.quote(v) for k,v in BUILD_ENV.items())+'\n'
        else:
            prefix+=''.join("$env:"+k+"='"+v.replace("'","''")+"'\n" for k,v in BUILD_ENV.items())
    return {'hookSpecificOutput':{'hookEventName':'PreToolUse',
            'updatedInput':dict(inputs,command=prefix+adjusted),
            'additionalContext':'This command waits for a shared Windows worker slot. Use the background option for long checks. A wait is not a pass.'}}


if sys.platform=='win32':
    from ctypes import wintypes as w
    api=ctypes.WinDLL('kernel32',use_last_error=True)
    api.OpenProcess.restype=w.HANDLE
    api.CreateJobObjectW.restype=w.HANDLE
    api.OpenJobObjectW.restype=w.HANDLE
    api.CreateToolhelp32Snapshot.restype=w.HANDLE

    class BasicLimits(ctypes.Structure):
        _fields_=[('process_time',ctypes.c_int64),('job_time',ctypes.c_int64),('flags',w.DWORD),
                  ('minimum',ctypes.c_size_t),('maximum',ctypes.c_size_t),('processes',w.DWORD),
                  ('affinity',ctypes.c_size_t),('priority',w.DWORD),('scheduling',w.DWORD)]

    class ProcessEntry(ctypes.Structure):  # PROCESSENTRY32W
        _fields_=[('size',w.DWORD),('usage',w.DWORD),('pid',w.DWORD),
                  ('heap',ctypes.c_size_t),('module',w.DWORD),('threads',w.DWORD),
                  ('parent',w.DWORD),('priority',w.LONG),('flags',w.DWORD),('exe',w.WCHAR*260)]

    class Counters(ctypes.Structure):  # PROCESS_MEMORY_COUNTERS_EX2
        _fields_=[('cb',w.DWORD),('faults',w.DWORD),('peak',ctypes.c_size_t),
                  ('working',ctypes.c_size_t),('quota_and_pagefile',ctypes.c_size_t*6),
                  ('commit',ctypes.c_size_t),('private_working',ctypes.c_size_t),
                  ('shared_commit',ctypes.c_uint64)]


def _sample(pid,measure=True):
    # Read identity and private resident bytes through the same process handle.
    handle=api.OpenProcess(0x1000,False,pid)
    if not handle:return None,None
    try:
        opened,exit_time,kernel,user=(ctypes.c_uint64() for _ in range(4))
        code=w.DWORD()
        if not api.GetExitCodeProcess(w.HANDLE(handle),ctypes.byref(code)) or code.value!=259:return None,None
        if not api.GetProcessTimes(w.HANDLE(handle),ctypes.byref(opened),ctypes.byref(exit_time),
                                   ctypes.byref(kernel),ctypes.byref(user)):return None,None
        if measure:
            counters=Counters()
            counters.cb=ctypes.sizeof(counters)
            if api.K32GetProcessMemoryInfo(w.HANDLE(handle),ctypes.byref(counters),counters.cb):
                if counters.private_working<=counters.working:
                    return opened.value,counters.private_working
        return opened.value,None
    finally:api.CloseHandle(w.HANDLE(handle))


def birth(pid):
    return _sample(pid,False)[0]


def shell_finished(pid,opened):
    current=birth(pid)
    if current is not None:return current!=opened
    # An access error is not proof of exit. Confirm absence independently.
    children,_=_children()
    return bool(children) and not any(pid in group for group in children.values())


def _children(external=None,names=None):
    # Reject PIDs born after the snapshot began, even if Windows recycles one.
    if sys.platform!='win32':raise OSError('Windows process data unavailable')
    cutoff=ctypes.c_uint64()
    api.GetSystemTimeAsFileTime(ctypes.byref(cutoff))
    snapshot=api.CreateToolhelp32Snapshot(2,0)  # TH32CS_SNAPPROCESS
    if snapshot==w.HANDLE(-1).value:raise ctypes.WinError(ctypes.get_last_error())
    try:
        children={}
        entry=ProcessEntry()
        entry.size=ctypes.sizeof(entry)
        more=api.Process32FirstW(w.HANDLE(snapshot),ctypes.byref(entry))
        while more:
            if names is not None:names.add(entry.exe.lower())
            children.setdefault(entry.parent,[]).append(entry.pid)
            if external is not None and EXTERNAL.search(entry.exe):external[entry.pid]=entry.exe.lower()=='docker.exe'
            more=api.Process32NextW(w.HANDLE(snapshot),ctypes.byref(entry))
        return children,cutoff.value
    finally:api.CloseHandle(w.HANDLE(snapshot))


def reservations(active,observe=False):
    """Pair each forecast with only the private RAM already charged to Windows."""
    if not active:return []
    fallback=[(t.get('estimateMiB',COSTS[t['size']]),0) for t in active]
    try:
        external={}
        children,cutoff=_children(external) if observe else _children()
        roots={t['pid'] for t in active}
        seen=set()
        result=[]
        for ticket,(cost,_) in zip(active,fallback):
            root=ticket['pid']
            if observe:
                identities={}
                clients={}
                ticket['rootSeen']=False
            used=0
            stack=[(p,ticket['started']) for p in ticket.get('members',()) if p not in roots]
            stack.append((root,ticket['birth']))
            while stack:
                pid,earliest=stack.pop()
                if pid in seen:continue
                opened,resident=_sample(pid)
                if not opened or not earliest<=opened<=cutoff:continue
                if pid in ticket.get('restored',{}) and ticket['restored'][pid]!=opened:continue
                if pid==root and opened!=ticket['birth']:continue
                seen.add(pid)
                if observe:
                    if pid in external:
                        ticket['external']=True
                        clients[(pid,opened)]=external[pid]
                    if resident is None:ticket['unmeasured']=True
                if pid==root:
                    if observe:ticket['rootSeen']=resident is not None
                    # Exclude pre-existing shell memory and its older children.
                    baseline=ticket.get('baseline')
                    if resident and type(baseline) is int and baseline>=0:
                        used+=max(0,resident-baseline)
                    opened=max(opened,ticket['started'])
                else:
                    if pid==ticket['waiter'] and opened==ticket['started']:continue
                    if observe:identities[pid]=opened
                    used+=resident or 0
                # An inner ticket owns its subtree. Never credit a PID twice.
                stack.extend((child,opened) for child in children.get(pid,()) if child not in roots)
            if observe:
                ticket['identities']=identities
                ticket['clients']=clients
            result.append((cost,used//1048576+ticket.get('vmMiB',0)))
        return result
    except (AttributeError,OSError,OverflowError):
        if observe:
            for ticket in active:ticket['unmeasured']=True
        return fallback


def tickets(state,now,history=None):
    active=[];pending=[]
    root=state/'slots'
    if not root.is_dir() or root.resolve()!=root:return active,pending
    for path in root.iterdir():
        if not TICKET.fullmatch(path.stem) or path.suffix not in ('.wait','.live'):continue
        try:
            if path.resolve()!=path or path.stat().st_size>512:continue
            info=json.loads(path.read_bytes())
            for field in ('members','estimateMiB','vmMiB','vmAt','vmLimitMiB','sampled','inherited','restored','identities','seenPeak','rootSeen','groupVerified','clients','external','unmeasured'):info.pop(field,None)
            if info['size'] not in COSTS or not (0<info['pid']<2**32 and info['birth']>0):continue
            created=path.stat().st_mtime
            if (birth(info['pid'])!=info['birth'] or
                (path.suffix=='.wait' and birth(info['waiter'])!=info['started'])):
                path.unlink(missing_ok=True)
                path.with_suffix('.priority').unlink(missing_ok=True)
                path.with_suffix('.sample').unlink(missing_ok=True)
                continue
            cost=history.estimate(path,info) if history else COSTS[info['size']]
            if path.suffix=='.live':
                # Enrich only the listener's in-memory measurement. Plain
                # ticket readers still get the on-disk fields unchanged.
                if history:info.update(estimateMiB=cost,ticketKey=path.stem,ticketTime=created)
                if type(info.get('started')) is not int or type(info.get('waiter')) is not int:
                    # Unknown ticket format still occupies a slot without a RAM discount.
                    info.update(started=2**64,waiter=0,baseline=None)
                active.append(info)
            else:pending.append((created,path,cost))
        except (ValueError,KeyError,TypeError,OSError,OverflowError):continue
    return active,sorted(pending)


def grant(pending,free,history=None):
    for _,path,cost in pending:
        if free<cost:continue
        if history:history.watch(path)
        try:path.rename(path.with_suffix('.live'))
        except OSError:
            if history:
                with history.lock:job=history.jobs.pop(path.stem,None)
                if job:_close_job(job)
            continue
        try:path.with_suffix('.priority').unlink(missing_ok=True)
        except OSError:pass
        return True
    return False


class ListenerUnavailable(RuntimeError):
    pass


def _try_lock(file):
    import msvcrt
    file.seek(0)
    try:msvcrt.locking(file.fileno(),msvcrt.LK_NBLCK,1)
    except OSError as exc:
        if exc.errno in (errno.EACCES,errno.EAGAIN,errno.EDEADLK):return False
        raise
    return True


def _listener_running():
    with (STATE/DISPATCH_LOCK).open('a+b') as lock:
        return not _try_lock(lock)


def _launch_listener():
    # Only invoke the installed launcher, with no job payload or project cwd.
    # Keep its output separate from the numeric wait-width protocol.
    powershell=Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
    env=dict(os.environ,PATH=str(Path(sys.executable).parent)+os.pathsep+os.environ.get('PATH',''))
    result=subprocess.run([str(powershell),'-NoProfile','-NonInteractive','-File',
        str(ROOT/'Worker.ps1'),'Start','-ListenerOnly','-OnDemand'],
        cwd=ROOT,env=env,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
        timeout=45,creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        raise ListenerUnavailable('Could not start the Windows worker. Check Worker.ps1 Status and the startup log.')


def ensure_listener():
    """Coalesce simultaneous local requests. Never replace a live dispatcher."""
    try:
        # Close releases the gate on every path, including a cancelled request.
        # The dispatcher never needs this gate to publish its first heartbeat.
        with (STATE/'listener-start.lock').open('a+b') as gate:
            deadline=time.monotonic()+50
            while not _try_lock(gate):
                if time.monotonic()>=deadline:
                    raise ListenerUnavailable('Worker startup is still pending. Check Worker.ps1 Status.')
                time.sleep(.2)
            if (STATE/STOP_MARKER).exists():
                raise ListenerUnavailable('Windows worker was stopped intentionally. Use Worker.ps1 Start to resume.')
            if _listener_running():return False
            # A planned reload can briefly leave the dispatcher lock free.
            time.sleep(.4)
            if _listener_running():return False
            if not all((ROOT/name).is_file() for name in ('hosts.json','projects.json','Worker.ps1','runner.py')):
                raise ListenerUnavailable('Use the installed Windows worker folder and complete Setup-Windows.ps1.')
            # A failed start or rapid crash must not cause a launch per waiter.
            retry=STATE/'listener-last-attempt'
            if retry.exists() and 0<=time.time()-retry.stat().st_mtime<60:
                raise ListenerUnavailable('Worker recovery was already attempted. Check Worker.ps1 Status before retrying.')
            retry.touch()
            _launch_listener()
            if not _listener_running():
                raise ListenerUnavailable('Windows worker exited during startup. Check Worker.ps1 Status.')
            return True
    except (OSError,subprocess.TimeoutExpired) as exc:
        raise ListenerUnavailable('Could not verify or start the Windows worker. Check Worker.ps1 Status.') from exc


def wait(size,shell_pid=None,rank='50',label='shell',source='-',profile='-',hint='normal',container='-',family='-',docker_limit='-',lease=None,postgres=False):
    root=STATE/'slots'
    if size not in COSTS or root.resolve()!=root:raise SystemExit('Invalid worker slot')
    root.mkdir(parents=True,exist_ok=True)
    parent=os.getppid()
    pid=int(shell_pid) if shell_pid else parent
    if pid!=parent:
        children,_=_children()
        if parent not in children.get(pid,()):
            raise SystemExit('Cannot verify the calling shell.')
    opened,baseline=_sample(pid)
    if (not re.fullmatch(r'100|[1-9]?[0-9]',rank) or not re.fullmatch(r'[\w.-]{1,48}',label,re.ASCII)
            or not re.fullmatch('[0-9a-f]{10}|-',source)):raise SystemExit('Invalid ticket metadata')
    if (profile!='-' and not PROFILE.fullmatch(profile)) or hint not in ('small','normal','large'):
        raise SystemExit('Invalid check metadata')
    data={'size':size,'priority':int(rank),'label':label,'sourceSession':source,
          'profile':profile,'sizeHint':hint,
          'pid':pid,'birth':opened,'baseline':baseline,
          'waiter':os.getpid(),'started':birth(os.getpid())}
    if postgres:data['postgres']=True
    if PROFILE.fullmatch(container):data['container']=container
    elif PROFILE.fullmatch(family) and PROFILE.fullmatch(profile):data['family']=family
    if docker_limit in ('build','compound'):
        data.pop('container',None)
        data['dockerScope']=docker_limit
    elif re.fullmatch('0|[1-9][0-9]{0,4}',docker_limit) and int(docker_limit)<=65536:
        data['dockerLimitMiB']=int(docker_limit)
    if not data['birth'] or not data['started']:raise SystemExit('Cannot identify the calling shell.')
    path=root/(secrets.token_hex(16)+'.wait')
    tmp=path.with_suffix('.new')
    try:
        tmp.write_text(json.dumps(data,separators=(',',':')))
        publish_ticket(tmp,path,source)
    finally:tmp.unlink(missing_ok=True)
    try:
        await_grant(path,STATE/'status.json',restore=ensure_listener)
        if lease:
            import shell_cleanup
            shell_cleanup.register(STATE,lease,pid,opened)
        try:
            snapshot=json.loads((STATE/'status.json').read_bytes())
            if 0<=time.time()-snapshot['time']<=10 and snapshot.get('taskParallelism')==2:return 2
        except (OSError,ValueError,KeyError,TypeError):pass
        return 1
    finally:
        path.unlink(missing_ok=True)
        path.with_suffix('.priority').unlink(missing_ok=True)


def recovering(heartbeat,now):
    # Sidecar health can extend a wait, but only the dispatcher can grant it.
    # Ignore a stale file left by another launch, even after Windows reuses a PID.
    try:
        status=json.loads(heartbeat.read_bytes())
        pulse=json.loads(heartbeat.with_name('listener.json').read_bytes())
        token=status['listenerId']
        return (status['localQueue'] is True and isinstance(token,str) and TICKET.fullmatch(token)
                and pulse['listenerId']==token and pulse['pid']==status['pid']
                and 0<=now-pulse['time']<30 and 0<=pulse['dispatchAge']<600
                and 0<=now-status['time']<600)
    except (OSError,ValueError,TypeError,KeyError):
        return False


def await_grant(path,heartbeat,*,restore=None):
    # No capacity deadline. The live shell and waiter own this ticket.
    # Job execution limits start after admission. A dead listener still fails closed.
    live=path.with_suffix('.live')
    verified=False
    last_good=time.monotonic()
    next_check=0
    # Only trim the idle Python waiter itself, never the user's shell or tests.
    trim_at=time.monotonic()+12
    while not live.is_file():
        if os.name=='nt' and time.monotonic()>=trim_at:
            trim_at=float('inf')
            try:api.SetProcessWorkingSetSize(ctypes.c_void_p(-1),ctypes.c_size_t(-1),ctypes.c_size_t(-1))
            except (OSError,AttributeError):pass
        if restore and time.monotonic()>=next_check:
            try:
                if restore():
                    verified=False
                    last_good=time.monotonic()
            except ListenerUnavailable as exc:
                if live.is_file():return
                raise SystemExit(f'{exc} The command did not run.') from None
            if live.is_file():return
            next_check=time.monotonic()+15
        try:
            if not verified:
                if json.loads(heartbeat.read_bytes()).get('localQueue') is not True:
                    raise SystemExit('Start the updated Windows worker. The command did not run.')
                verified=True
            age=time.time()-heartbeat.stat().st_mtime
        except (OSError,ValueError):
            # An atomic heartbeat replacement can briefly deny Windows readers.
            if time.monotonic()-last_good < (150 if verified else 5):
                time.sleep(1)
                continue
            age=151
        if live.is_file():return
        if age>150:
            if not recovering(heartbeat,time.time()):
                if live.is_file():return
                raise SystemExit('Windows worker heartbeat lost or dispatcher stalled. Check Worker.ps1 Status. The command did not run.')
        else:
            last_good=time.monotonic()-max(0,age)
        if not path.is_file() and not live.is_file():
            raise SystemExit('Local queue ticket removed. The command did not run.')
        time.sleep(1)


def queue_guidance(folder,enable):
    """Keep instructions scoped to this optional Windows hook."""
    path=folder/'CLAUDE.md'
    if path.is_symlink() or path.resolve()!=path:raise ValueError('Unexpected Claude instructions link')
    before=path.read_bytes() if path.exists() else b''
    start=b'<!-- worker-queue-priority -->'
    end=b'<!-- /worker-queue-priority -->'
    wrapper=(ROOT/'Worker.ps1').as_posix().replace("'","''")
    text=("Use the installed Worker.ps1 in a standalone PowerShell action. Use its literal absolute path and literal arguments, "
          "without variables, extra statements or shell wrappers. Read running= and waiting= from the Queue header. "
          "Never count output lines as jobs. A partial report can omit jobs. "
          "Use priority when the user or orchestrator specifies an order. Default 50, range 0 to 100, higher first. "
          "For a queued Bash or PowerShell test put `# queue-priority: 90 PR-123` on its own first line "
          "(optional short label). Add a separate leading `# queue-size: small` line for a focused, low-memory check "
          "or `# queue-size: large` for a heavy build. Omit when uncertain. In PowerShell use `& '"+wrapper+"' Queue` to see waiting jobs. "
          "Replace Queue with `Priority -JobId ID -Priority 80` to reorder a waiting job across sessions. "
          "Append `-SshAlias ALIAS` for a registered VPS queue. Never resubmit to reorder or interrupt running work. "
          "For an unfamiliar runner include a leading '# queue-class: regular' line (large for a full suite, light for lint). "
          "Keep at most two checks waiting per session across agents when the queue is busy. If not queued, wait for "
          "a completion before submitting again. Never count a deferred command as run. Use '# queue-postgres: shared' "
          "for hidden PostgreSQL migrations or fixture resets. Avoid parallel resets and repeated cleanup attempts. "
          "For a self-contained disposable Node test bundle prefer `python \""+
          (ROOT/'check_storage.py').as_posix()+"\" node FILE.mjs` (no host mounts, dependencies or network). "
          "Use the native runner for Windows, network, sibling file or installed dependency requirements. "
          "Keep native scratch in the worker temp directory. Avoid overriding TEMP or TMP with worktree paths. "
          "Use foreground docker run --rm for disposable tests. For temporary Docker fixtures use one Bash or PowerShell "
          "call starting with '# queue-docker: disposable'. Use plain literal docker network create, docker volume create, "
          "docker build -t queue-tmp-NAME, docker run and the test in that same call. Use unique names. "
          "Those resources are removed when the shell exits. Never include persistent services or shared data. "
          "Use '# queue-docker: keep' to retain test containers for debugging.")
    if before.count(start)!=before.count(end) or before.count(start)>1 or before.find(end)<before.find(start):
        raise ValueError('Ambiguous queue guidance section')
    nl=b'\r\n' if b'\r\n' in before else b'\n'
    block=start+nl+text.encode()+nl+end+nl if enable else b''
    if start in before:
        tail=before.split(end,1)[1]
        updated=before.split(start,1)[0]+block+tail.removeprefix(b'\r\n' if tail.startswith(b'\r\n') else b'\n')
    else:
        updated=before+(nl if enable and before and not before.endswith(b'\n') else b'')+block
    if updated==before:return
    tmp=folder/('instructions-'+secrets.token_hex(8)+'.tmp')
    try:
        tmp.write_bytes(updated)
        if (path.read_bytes() if path.exists() else b'')!=before:raise RuntimeError('Instructions changed during update')
        os.replace(tmp,path)
    finally:tmp.unlink(missing_ok=True)


def configure(home,enable,allow_worker=None):
    folder=home/'.claude'
    path=folder/'settings.json'
    if not folder.exists() and not enable:return
    folder.mkdir(exist_ok=True)
    if path.is_symlink() or path.resolve()!=path:raise ValueError('Unexpected Claude settings link')
    before=path.read_bytes() if path.exists() else b'{}'
    data=json.loads(before)
    hooklist=data.setdefault('hooks',{}).setdefault('PreToolUse',[])
    command=shlex.join([Path(sys.executable).as_posix(),'-I','-B','-S',Path(__file__).resolve().as_posix(),'hook'])
    def managed(approved):
        cmd=command+(' --allow-worker' if approved else '')
        return {'matcher':'Bash|PowerShell','hooks':[{'type':'command','command':cmd,'timeout':15}]}
    if allow_worker is None:allow_worker=managed(True) in hooklist
    hooklist[:]=[entry for entry in hooklist if entry not in (managed(False),managed(True))]
    if enable:hooklist.append(managed(allow_worker))
    queue_guidance(folder,enable)
    if data==json.loads(before):return
    tmp=folder/('settings-'+secrets.token_hex(8)+'.tmp')
    try:
        tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf8')
        if (path.read_bytes() if path.exists() else b'{}')!=before:raise RuntimeError('Settings changed during update')
        os.replace(tmp,path)
    finally:tmp.unlink(missing_ok=True)


if __name__=='__main__':
    mode=sys.argv[1]
    sys.path.insert(0,str(ROOT))
    if mode in ('wait','wait-width'):
        lease=sys.argv.pop(2)[10:] if len(sys.argv)>2 and sys.argv[2].startswith('--cleanup=') else None
        pg=len(sys.argv)>2 and sys.argv[2]=='--postgres'
        if pg:sys.argv.pop(2)
        if len(sys.argv) in (7,9,10,11,12):width=wait(sys.argv[2],sys.argv[-1],*sys.argv[3:-1],lease=lease,postgres=pg)
        elif lease:sys.exit('Invalid Docker cleanup ticket')
        else:width=wait(sys.argv[2],sys.argv[3] if len(sys.argv)>3 else None)
        if mode=='wait-width':print(width)
    elif mode=='wake' and len(sys.argv)==2 and os.name=='nt':
        # Remote SSH sends a hint only. No ticket, command or job parameters.
        try:print('started' if ensure_listener() else 'running')
        except ListenerUnavailable as exc:
            if (STATE/STOP_MARKER).exists():print('stopped')
            else:raise SystemExit(str(exc)) from None
    elif mode=='hook':
        # Isolated Python excludes even the directory of this trusted script.
        result=hook(json.load(sys.stdin.buffer),allow_worker=sys.argv[2:]==['--allow-worker'])
        if result:print(json.dumps(result))
    elif mode=='enable' and sys.argv[2:] in ([],['--allow-worker'],['--ask-worker']):
        configure(Path.home(),True,None if len(sys.argv)==2 else sys.argv[2]=='--allow-worker')
    elif mode=='disable' and len(sys.argv)==2:configure(Path.home(),False)
    else:sys.exit('Use enable or disable')
