"""Cooperative Windows queue for local Claude commands. Tickets carry no shell input."""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import sys
import time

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

COSTS={'light':1536,'regular':3072,'large':4096}
TICKET=re.compile('[0-9a-f]{32}')
HEAVY=re.compile(r'(?i)(?:^|[\s;/|&(])(?:'
    r'(?:pnpm|npm|yarn|bun|composer)(?:\.cmd)?\s+[^;|&\n]*?\b(?:test|check|typecheck|build|lint|ci|install|tsc|vitest|jest|turbo)\b'
    r'|(?:npx\s+)?(?:vitest|jest|turbo|tsc|tsgo|vue-tsc|phpunit|pest|pytest|playwright|esbuild|webpack|gradle|mvn|eslint)(?:\.cmd)?\b'
    r'|(?:python[0-9.]*\s+-m\s+(?:pytest|unittest)|php\s+artisan\s+test|node\s+--test|(?:cargo|go|dotnet|bun|deno)\s+(?:build|test)|(?:vite|astro|next)\s+build)\b'
    r'|(?:docker|podman)(?:\.exe)?\s+(?:--context\s+\S+\s+)?(?:compose\s+(?:[^;&|\n]*?\s+)?(?:build|up|run)|buildx?\b|run\b|exec\s+[^;\n]*\b(?:test|tsc|typecheck|phpunit|pytest|vitest|check|jest|build)\b))')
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
    sizes=[]
    for part in re.split(r'[;&|\n]',command):
        part=part.strip()
        if not part or part.startswith('#'):continue
        if READER.match(part) and '$(' not in part and chr(96) not in part:continue
        value=part.replace('\\','/').replace('"','').replace("'","")
        if not HEAVY.search(value):continue
        if re.search(r'\b(?:lint|eslint)\b',value,re.I):sizes.append('light')
        elif re.search(r'\b(?:phpunit|pytest|pest|artisan|typecheck|tsc|install)\b',value,re.I):sizes.append('regular')
        elif bounded_vitest(value):sizes.append('regular')
        else:return 'large'
    return max(sizes,key=COSTS.get,default=None)


def ticket_options(event,command):
    # Optional first-line directive, identical in Bash and PowerShell. Never
    # copy a command, working directory or raw session identifier to the queue.
    first=command.splitlines()[0].strip()
    match=re.fullmatch(r'#\s*queue-priority:\s*(100|[1-9]?[0-9])(?:\s+([\w.-]{1,48}))?',first,re.ASCII)
    if not match and re.match(r'#\s*queue-priority:',first):
        raise ValueError('Use # queue-priority: 0..100 and an optional short label.')
    rank=match[1] if match else '50'
    label=(match[2] if match else None) or re.sub('[^a-zA-Z0-9_.-]','_',Path(event.get('cwd') or '.').name)[:48] or 'shell'
    session=event.get('session_id') or os.environ.get('CLAUDE_CODE_SESSION_ID','')
    source=hashlib.sha256(session.encode()).hexdigest()[:10] if session else '-'
    return [rank,label,source]


def hook(event):
    tool=event.get('tool_name')
    if tool not in ('Bash','PowerShell'):return
    inputs=event.get('tool_input') or {}
    command=inputs.get('command','')
    size=classify(command)
    if not size:return
    # The permission system still sees the original command. No allow rule,
    # shell payload, working directory or environment crosses the worker boundary.
    args=[Path(sys.executable).as_posix(),'-I','-B','-S',Path(__file__).resolve().as_posix(),'wait',size]
    try:options=ticket_options(event,command)
    except ValueError as exc:
        return {'hookSpecificOutput':{'hookEventName':'PreToolUse','permissionDecision':'deny','permissionDecisionReason':str(exc)}}
    args+=options
    if tool=='Bash':
        # Git Bash forks a short-lived launcher for the helper. The shell's
        # Windows PID survives that launcher and owns the actual check.
        prefix=shlex.join(args)+' "$(< /proc/$BASHPID/winpid)" || exit $?\n'
    else:
        prefix='& '+' '.join("'"+s.replace("'","''")+"'" for s in args)+" $PID\nif ($LASTEXITCODE -ne 0) {throw 'Local worker slot unavailable'}\n"
    if BUILD_ENV:
        if tool=='Bash':
            prefix+='export '+' '.join(k+'='+shlex.quote(v) for k,v in BUILD_ENV.items())+'\n'
        else:
            prefix+=''.join("$env:"+k+"='"+v.replace("'","''")+"'\n" for k,v in BUILD_ENV.items())
    return {'hookSpecificOutput':{'hookEventName':'PreToolUse',
            'updatedInput':dict(inputs,command=prefix+command),
            'additionalContext':'This command waits for a shared Windows worker slot. Use the background option for long checks. A wait is not a pass.'}}


if sys.platform=='win32':
    from ctypes import wintypes as w
    api=ctypes.WinDLL('kernel32',use_last_error=True)
    api.OpenProcess.restype=w.HANDLE
    api.CreateToolhelp32Snapshot.restype=w.HANDLE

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


def _children():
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
            children.setdefault(entry.parent,[]).append(entry.pid)
            more=api.Process32NextW(w.HANDLE(snapshot),ctypes.byref(entry))
        return children,cutoff.value
    finally:api.CloseHandle(w.HANDLE(snapshot))


def reservations(active):
    """Pair each forecast with only the private RAM already charged to Windows."""
    if not active:return []
    fallback=[(COSTS[t['size']],0) for t in active]
    try:
        children,cutoff=_children()
        roots={t['pid'] for t in active}
        seen=set()
        result=[]
        for ticket,(cost,_) in zip(active,fallback):
            root=ticket['pid']
            used=0
            stack=[(root,ticket['birth'])]
            while stack:
                pid,earliest=stack.pop()
                if pid in seen:continue
                seen.add(pid)
                opened,resident=_sample(pid)
                if not opened or not earliest<=opened<=cutoff:continue
                if pid==root:
                    if opened!=ticket['birth']:continue
                    # Exclude pre-existing shell memory and its older children.
                    baseline=ticket.get('baseline')
                    if resident and type(baseline) is int and baseline>=0:
                        used+=max(0,resident-baseline)
                    opened=max(opened,ticket['started'])
                else:
                    if pid==ticket['waiter'] and opened==ticket['started']:continue
                    used+=resident or 0
                # An inner ticket owns its subtree. Never credit a PID twice.
                stack.extend((child,opened) for child in children.get(pid,()) if child not in roots)
            result.append((cost,used//1048576))
        return result
    except (AttributeError,OSError,OverflowError):
        return fallback


def tickets(state,now):
    active=[];pending=[]
    root=state/'slots'
    if not root.is_dir() or root.resolve()!=root:return active,pending
    for path in root.iterdir():
        if not TICKET.fullmatch(path.stem) or path.suffix not in ('.wait','.live'):continue
        try:
            if path.resolve()!=path or path.stat().st_size>512:continue
            info=json.loads(path.read_bytes())
            if info['size'] not in COSTS or not (0<info['pid']<2**32 and info['birth']>0):continue
            created=path.stat().st_mtime
            if (birth(info['pid'])!=info['birth'] or
                (path.suffix=='.wait' and birth(info['waiter'])!=info['started'])):
                path.unlink(missing_ok=True)
                path.with_suffix('.priority').unlink(missing_ok=True)
                continue
            if path.suffix=='.live':
                if type(info.get('started')) is not int or type(info.get('waiter')) is not int:
                    # Unknown ticket format still occupies a slot without a RAM discount.
                    info.update(started=2**64,waiter=0,baseline=None)
                active.append(info)
            else:pending.append((created,path,COSTS[info['size']]))
        except (ValueError,KeyError,TypeError,OSError,OverflowError):continue
    return active,sorted(pending)


def grant(pending,free):
    for _,path,cost in pending:
        if free<cost:continue
        try:path.rename(path.with_suffix('.live'))
        except OSError:continue
        try:path.with_suffix('.priority').unlink(missing_ok=True)
        except OSError:pass
        return True
    return False


def wait(size,shell_pid=None,rank='50',label='shell',source='-'):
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
    data={'size':size,'priority':int(rank),'label':label,'sourceSession':source,
          'pid':pid,'birth':opened,'baseline':baseline,
          'waiter':os.getpid(),'started':birth(os.getpid())}
    if not data['birth'] or not data['started']:raise SystemExit('Cannot identify the calling shell.')
    path=root/(secrets.token_hex(16)+'.wait')
    tmp=path.with_suffix('.new')
    tmp.write_text(json.dumps(data))
    tmp.rename(path)
    try:
        await_grant(path,STATE/'status.json')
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


def await_grant(path,heartbeat):
    # No capacity deadline. The live shell and waiter own this ticket.
    # Job execution limits start after admission. A dead listener still fails closed.
    live=path.with_suffix('.live')
    verified=False
    last_good=time.monotonic()
    while not live.is_file():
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
    text=("Use priority when the user or orchestrator specifies an order. Default 50, range 0 to 100, higher first. "
          "For a queued Bash or PowerShell test put `# queue-priority: 90 PR-123` on its own first line "
          "(optional short label). In PowerShell use `& '"+wrapper+"' Queue` to see waiting jobs. "
          "Replace Queue with `Priority -JobId ID -Priority 80` to reorder a waiting job across sessions. "
          "Append `-SshAlias ALIAS` for a registered VPS queue. Never resubmit to reorder or interrupt running work.")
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


def configure(home,enable):
    folder=home/'.claude'
    path=folder/'settings.json'
    if not folder.exists() and not enable:return
    folder.mkdir(exist_ok=True)
    if path.is_symlink() or path.resolve()!=path:raise ValueError('Unexpected Claude settings link')
    before=path.read_bytes() if path.exists() else b'{}'
    data=json.loads(before)
    hooklist=data.setdefault('hooks',{}).setdefault('PreToolUse',[])
    command=shlex.join([Path(sys.executable).as_posix(),'-I','-B','-S',Path(__file__).resolve().as_posix(),'hook'])
    managed={'matcher':'Bash|PowerShell','hooks':[{'type':'command','command':command,'timeout':15}]}
    hooklist[:]=[entry for entry in hooklist if entry!=managed]
    if enable:hooklist.append(managed)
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
    if mode=='wait':
        if len(sys.argv)==7:wait(sys.argv[2],sys.argv[6],*sys.argv[3:6])
        else:wait(sys.argv[2],sys.argv[3] if len(sys.argv)>3 else None)
    elif mode=='hook':
        result=hook(json.load(sys.stdin.buffer))
        if result:print(json.dumps(result))
    elif mode in ('enable','disable'):configure(Path.home(),mode=='enable')
    else:sys.exit('Use enable or disable')
