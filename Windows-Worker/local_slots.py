"""Cooperative Windows queue for local Claude commands. Tickets carry no shell input."""
import ctypes
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import sys
import time

ROOT=Path(__file__).resolve().parent
STATE=ROOT/'state'
COSTS={'light':1536,'regular':3072,'large':4096}
TICKET=re.compile('[0-9a-f]{32}')
HEAVY=re.compile(r'(?i)(?:^|[\s;/|&(])(?:'
    r'(?:pnpm|npm|yarn|bun|composer)(?:\.cmd)?\s+[^;|&\n]*?\b(?:test|check|typecheck|build|lint|ci|install|tsc|vitest|jest|turbo)\b'
    r'|(?:npx\s+)?(?:vitest|jest|turbo|tsc|tsgo|vue-tsc|phpunit|pest|pytest|playwright|esbuild|webpack|gradle|mvn|eslint)(?:\.cmd)?\b'
    r'|(?:python[0-9.]*\s+-m\s+(?:pytest|unittest)|php\s+artisan\s+test|node\s+--test|(?:cargo|go|dotnet|bun|deno)\s+(?:build|test)|(?:vite|astro|next)\s+build)\b'
    r'|(?:docker|podman)(?:\.exe)?\s+(?:--context\s+\S+\s+)?(?:compose\s+(?:[^;&|\n]*?\s+)?(?:build|up|run)|buildx?\b|run\b|exec\s+[^;\n]*\b(?:test|tsc|typecheck|phpunit|pytest|vitest|check|jest|build)\b))')
READER=re.compile(r'(?i)^(?:git\s+(?:show|status|diff|grep|log|commit)|gh\s+(?:issue|pr)\s+(?:comment|view)|rg|grep|cat|echo|printf|ls|head|tail|select-string|get-content|write-output)\b')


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
        else:return 'large'
    return max(sizes,key=COSTS.get,default=None)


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
    if tool=='Bash':
        prefix=shlex.join(args)+' || exit $?\n'
    else:
        prefix='& '+' '.join("'"+s.replace("'","''")+"'" for s in args)+"\nif ($LASTEXITCODE -ne 0) {throw 'Local worker slot unavailable'}\n"
    return {'hookSpecificOutput':{'hookEventName':'PreToolUse',
            'updatedInput':dict(inputs,command=prefix+command),
            'additionalContext':'This command waits for a shared Windows worker slot. Use the background option for long checks. A wait is not a pass.'}}


def birth(pid):
    # Include the Windows creation time so a reused PID never keeps a slot.
    from ctypes import wintypes as w
    api=ctypes.WinDLL('kernel32',use_last_error=True)
    api.OpenProcess.restype=w.HANDLE
    handle=api.OpenProcess(0x1000,False,pid)
    if not handle:return None
    try:
        opened,exit_time,kernel,user=(ctypes.c_uint64() for _ in range(4))
        code=w.DWORD()
        if not api.GetExitCodeProcess(w.HANDLE(handle),ctypes.byref(code)) or code.value!=259:return None
        if api.GetProcessTimes(w.HANDLE(handle),ctypes.byref(opened),ctypes.byref(exit_time),
                               ctypes.byref(kernel),ctypes.byref(user)):
            return opened.value
    finally:api.CloseHandle(w.HANDLE(handle))
    return None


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
                (path.suffix=='.wait' and (now-created>7200 or birth(info['waiter'])!=info['started']))):
                path.unlink(missing_ok=True)
                continue
            if path.suffix=='.live':active.append(COSTS[info['size']])
            else:pending.append((created,path,COSTS[info['size']]))
        except (ValueError,KeyError,TypeError,OSError,OverflowError):continue
    return active,sorted(pending)


def grant(pending,free):
    for _,path,cost in pending:
        if free<cost:continue
        try:path.rename(path.with_suffix('.live'))
        except OSError:continue
        return True
    return False


def wait(size):
    root=STATE/'slots'
    if size not in COSTS or root.resolve()!=root:raise SystemExit('Invalid worker slot')
    root.mkdir(parents=True,exist_ok=True)
    pid=os.getppid()
    data={'size':size,'pid':pid,'birth':birth(pid),'waiter':os.getpid(),'started':birth(os.getpid())}
    if not data['birth'] or not data['started']:raise SystemExit('Cannot identify the calling shell.')
    path=root/(secrets.token_hex(16)+'.wait')
    tmp=path.with_suffix('.new')
    tmp.write_text(json.dumps(data))
    tmp.rename(path)
    end=time.monotonic()+7200
    heartbeat=STATE/'status.json'
    verified=False
    try:
        while time.monotonic()<end:
            if path.with_suffix('.live').is_file():return
            # Windows can reject atomic replacement while a reader has the
            # snapshot open. Check its version once, then use metadata only.
            try:
                if not verified:verified=json.loads(heartbeat.read_bytes()).get('localQueue') is True
                age=time.time()-heartbeat.stat().st_mtime
            except (ValueError,OSError):age=151
            if age>150 or not verified:
                raise SystemExit('Start the updated Windows worker with Worker.ps1 Start -ListenerOnly. The command did not run.')
            if not path.is_file() and not path.with_suffix('.live').is_file():
                raise SystemExit('Local queue ticket expired. The command did not run.')
            time.sleep(1)
        raise SystemExit('Timed out waiting for Windows worker capacity. The command did not run.')
    finally:path.unlink(missing_ok=True)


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
    if data==json.loads(before):return
    tmp=folder/('settings-'+secrets.token_hex(8)+'.tmp')
    try:
        tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf8')
        if (path.read_bytes() if path.exists() else b'{}')!=before:raise RuntimeError('Settings changed during update')
        os.replace(tmp,path)
    finally:tmp.unlink(missing_ok=True)


if __name__=='__main__':
    mode=sys.argv[1]
    if mode=='wait':wait(sys.argv[2])
    elif mode=='hook':
        result=hook(json.load(sys.stdin.buffer))
        if result:print(json.dumps(result))
    elif mode in ('enable','disable'):configure(Path.home(),mode=='enable')
    else:sys.exit('Use enable or disable')
