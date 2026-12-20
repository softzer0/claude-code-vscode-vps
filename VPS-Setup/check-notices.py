#!/usr/bin/python3 -I
"""Session-scoped, one-shot local-check notifications. No model or network calls."""
import fcntl, hashlib, json, os, re, sys, time
from contextlib import contextmanager
from pathlib import Path

BASE = Path.home()/'.local/state/claude-checks'
ID = re.compile(r'[a-f0-9]{16}')
FINAL = {'passed','failed','error','no-tests','cancelled'}


def session_dir(session):
    key = hashlib.sha256(session.encode()).hexdigest()
    return BASE/'notifications'/key


@contextmanager
def editing(folder):
    # Serialize registration, priority changes and delivery, never the wait.
    if folder.resolve()!=folder:
        raise OSError('Unexpected notification path')
    folder.mkdir(parents=True,mode=0o700,exist_ok=True)
    with (folder/'.edit').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        # Older watchers only inspect the parent. Hand off on the next hook
        # without killing the old process or changing the queued jobs.
        for old in folder.parent.iterdir():
            if ID.fullmatch(old.name) and not old.is_symlink() and old.is_file():
                try:
                    old.rename(folder/old.name)
                except FileNotFoundError:
                    pass
        yield


def subscribe(item,commit,early):
    tmp=item.with_suffix('.tmp')
    tmp.write_text(commit+('\nwake' if early else ''))
    os.replace(tmp,item)


def track(job, session=None, *, early=False, recover=False):
    session = session or os.environ.get('CLAUDE_CODE_SESSION_ID')
    if not session or (not recover and job['status'] not in ('queued','running')) or not ID.fullmatch(job['id']):
        return
    folder = session_dir(session)/'batch'
    item = folder/job['id']
    with editing(folder):
        if recover and job['status'] in FINAL:
            remember(item,job,early)
            return
        if not item.exists():
            subscribe(item,job['commit'],early)
        elif early and not item.is_symlink() and item.read_text()==job['commit']:
            subscribe(item,job['commit'],True)
        remember(item,job,early)


def subscription(item):
    path=BASE/(item.name+'.json')
    if item.is_symlink() or path.is_symlink():
        raise ValueError('Unexpected link')
    job=json.loads(path.read_text())
    commit,_,mode=item.read_text().partition('\n')
    if job['id']!=item.name or job['commit']!=commit or mode not in ('','wake'):
        raise ValueError('Unmatched job')
    return job,mode=='wake'


def remember(item,job,early):
    # The subscription survives the one-shot hook until explicit review.
    records=item.parent.parent/'records'
    if records.resolve()!=records:raise OSError('Unexpected inbox link')
    records.mkdir(mode=0o700,exist_ok=True)
    target=records/item.name
    if not target.exists() or early:subscribe(target,job['commit'],early)
    binding=target.with_suffix('.scope')
    if not binding.exists():
        stamp=scope(job.get('folder'))
        if stamp:
            tmp=binding.with_suffix('.new')
            tmp.write_text(stamp)
            os.replace(tmp,binding)


def scope(folder):
    if not folder:return None
    try:
        path=Path(folder).resolve(strict=True)
        st=path.stat()
        return hashlib.sha256((str(path)+'\0'+str(st.st_dev)+'\0'+str(st.st_ino)).encode()).hexdigest()
    except (OSError,ValueError):return None


def live_sessions():
    active=set()
    sessions=Path.home()/'.claude/sessions'
    if not sessions.is_dir():return None
    for entry in sessions.glob('*.json'):
        try:
            if entry.is_symlink():continue
            data=json.loads(entry.read_text())
            sid=data['sessionId']
            pid=data['pid']
            if isinstance(pid,int) and pid>0 and (Path('/proc')/str(pid)).exists():
                active.add(session_dir(sid).name)
        except (OSError,KeyError,ValueError,TypeError,AttributeError):return None
    return active


def handover(session,cwd):
    # Only the same canonical checkout and the same Unix account may inherit.
    # Never steal work from a second live session in the same checkout.
    if not cwd:return
    path=Path(cwd).resolve()
    root=next((p for p in (path,*path.parents) if (p/'.git').exists()),None)
    token=scope(root)
    target=session_dir(session)
    if not token or not target.parent.is_dir() or target.parent.resolve()!=target.parent:return
    live=live_sessions()
    if live is None or target.name not in live:return
    with (target.parent/'.handover').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        for old in target.parent.iterdir():
            if not re.fullmatch('[a-f0-9]{64}',old.name) or old.name in live or old.is_symlink():continue
            store=old/'records'
            if not store.is_dir() or store.resolve()!=store:continue
            for record in store.glob('*.scope'):
                if record.is_symlink() or not ID.fullmatch(record.stem):continue
                try:
                    if record.read_text()!=token:continue
                    item=record.with_suffix('')
                    with editing(old/'batch'):
                        job,early=subscription(item)
                        if scope(job.get('folder'))!=token:continue
                        with editing(target/'batch'):
                            new=target/'batch'/item.name
                            remember(new,job,early)
                            if job['status'] not in FINAL:subscribe(new,job['commit'],early)
                            (old/'batch'/item.name).unlink(missing_ok=True)
                            item.unlink(missing_ok=True)
                            record.unlink(missing_ok=True)
                except (ValueError,OSError,KeyError):continue


def inbox(session,args=(),ack=False):
    folder=session_dir(session)
    records=folder/'records'
    if records.resolve()!=records:raise SystemExit('Unexpected inbox link')
    if (ack and not args) or any(not ID.fullmatch(k) for k in args):
        raise SystemExit('Use local-check ack JOBID [JOBID...]')
    rows=[]
    with editing(folder/'batch'):
        # Upgrade pending pre-inbox subscriptions, including running jobs.
        for item in (folder/'batch').iterdir():
            if ID.fullmatch(item.name):
                try:
                    j,early=subscription(item)
                    remember(item,j,early)
                except (OSError,ValueError,KeyError):continue
        items=[records/k for k in dict.fromkeys(args)] if args else sorted(records.glob('*'))
        for item in items:
            if not ID.fullmatch(item.name):continue
            try:job,early=subscription(item)
            except (ValueError,KeyError,OSError):
                if args:raise SystemExit('No matching receipt for this session')
                continue
            if ack and job['status'] not in FINAL:raise SystemExit('Still running. Review the final result before acknowledging.')
            rows.append((item,job,early))
        if ack:
            for item,job,_ in rows:
                (folder/'batch'/item.name).unlink(missing_ok=True)
                item.unlink(missing_ok=True)
                item.with_suffix('.scope').unlink(missing_ok=True)
    return ['acknowledged '+item.name if ack else compact(job)+(' wake' if early else ' batch')
            for item,job,early in rows]


def review(session,event,cwd):
    # No model call or forced wake. A reconnect or user prompt can recover
    # even when an earlier async notification was consumed during a limit.
    handover(session,cwd)
    rows=inbox(session)
    if not rows:return
    folder=session_dir(session)
    mark=folder/'.reminder'
    key=hashlib.sha256('\n'.join(rows).encode()).hexdigest()
    if event!='SessionStart' and mark.is_file() and mark.read_text()==key and time.time()-mark.stat().st_mtime<1800:return
    msg='Worker inbox: '+' | '.join(rows[:5])+'. Run local-check inbox for all. Review each final result with status, then local-check ack JOBID.'
    print(json.dumps({'hookSpecificOutput':{'hookEventName':event,'additionalContext':msg}}),flush=True)
    mark.write_text(key)


def configure(args):
    session=os.environ.get('CLAUDE_CODE_SESSION_ID')
    if not session:
        raise SystemExit('Use notify from Bash in the submitting Claude session.')
    if args and (len(args)!=2 or not ID.fullmatch(args[0]) or args[1] not in ('wake','batch')):
        raise SystemExit('Usage: local-check notify [JOBID wake|batch]')
    folder=session_dir(session)/'batch'
    with editing(folder):
        if args:
            item=folder/args[0]
            try:
                job,_=subscription(item)
            except (OSError,ValueError,KeyError):
                raise SystemExit('No matching subscription in this session.')
            subscribe(item,job['commit'],args[1]=='wake')
            remember(item,job,args[1]=='wake')
            subscribe(folder.parent/'records'/item.name,job['commit'],args[1]=='wake')
            print(item.name,args[1])
            return
        for item in sorted(folder.iterdir()):
            if not ID.fullmatch(item.name):
                continue
            try:
                job,early=subscription(item)
                print(compact(job),'wake' if early else 'batch')
            except (OSError,ValueError,KeyError):
                continue


def compact(job):
    # Pass fixed labels, identifiers and counts only. Never reflect log text.
    parts = [job['project'],job['suite'],job['commit'][:8],job['status'],job['id']]
    if not all(re.fullmatch(r'[a-zA-Z0-9_-]{1,64}',s) for s in parts):
        raise ValueError('Invalid job labels')
    summary=job.get('summary','')
    if job['status']=='running' and job.get('alert'):
        parts.append('first failure, still running. local-check logs '+job['id'])
    if job['status'] in ('failed','error'):
        for key in ('stage','reason','failed','seconds'):
            hit=re.search(r'(?:^|, )'+key+r'=([a-zA-Z0-9_/-]{1,32})(?:,|$)',summary)
            if hit:
                parts.append(key+'='+hit[1])
        parts.append('local-check logs '+job['id'])
    return ' '.join(parts)


def collect(folder):
    ready=[]
    pending=False
    for item in sorted(folder.iterdir()):
        if not ID.fullmatch(item.name) or item.is_symlink():
            continue
        try:
            job,early=subscription(item)
            if job['status'] in FINAL:
                ready.append((job['status'],compact(job),item,early))
            else:
                pending=True
                if job['status']=='running' and job.get('alert') and not item.with_suffix('.alerted').exists():
                    ready.append(('alert',compact(job),item,early))
        except (OSError,ValueError,KeyError,TypeError):
            continue
    if pending:
        ready=[r for r in ready if r[0] in ('alert','failed','error') or r[3] and r[0]!='cancelled']
    return ready,pending


def deliver(ready, event, wake):
    if not ready:
        return
    for _,_,item,early in ready:
        job,_=subscription(item)
        remember(item,job,early)
    note='local-check '+ ' | '.join(msg for _,msg,_,_ in ready)
    if wake:
        # asyncRewake uses exit 2 for any wake, including a successful check.
        action=' Review the failure now. Wait for final status before ack.' if any(r[0]=='alert' for r in ready) else ' Resume work unblocked by these commits.'
        print(note+'.'+action,file=sys.stderr,flush=True)
    else:
        print(json.dumps({'hookSpecificOutput':{'hookEventName':event,'additionalContext':note}}),flush=True)
    for status,_,item,_ in ready:
        if status=='alert':
            # The final result still needs its normal wake, receipt and explicit ack.
            item.with_suffix('.alerted').touch(mode=0o600)
        else:
            item.with_suffix('.alerted').unlink(missing_ok=True)
            item.unlink(missing_ok=True)


def watch(session,event,wait=86400):
    folder=session_dir(session)/'batch'
    if not folder.parent.is_dir() or folder.resolve()!=folder:
        return 0
    folder.mkdir(mode=0o700,exist_ok=True)
    # At most one waiting process per session, even with several pending checks.
    with (folder/'.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            # A pre-upgrade watcher may still hold the final-result lock.
            with editing(folder):
                alerts=[r for r in collect(folder)[0] if r[0]=='alert']
                if alerts:
                    deliver(alerts,event,True)
                    return 2
            return 0
        end=time.monotonic()+wait
        while True:
            with editing(folder):
                ready,pending=collect(folder)
                if ready:
                    wake=any(r[0]!='cancelled' for r in ready)
                    deliver(ready,event,wake)
                    return 2 if wake else 0
                if not pending or time.monotonic()>=end:
                    return 0
            time.sleep(15)


def main():
    os.umask(0o077)
    if sys.argv[1:]==['review']:
        info=json.load(sys.stdin)
        if info.get('session_id') and info.get('hook_event_name') in ('SessionStart','UserPromptSubmit'):
            review(info['session_id'],info['hook_event_name'],info.get('cwd'))
        return 0
    session=os.environ.get('CLAUDE_CODE_SESSION_ID')
    if session and len(sys.argv)==2:
        event=sys.argv[1]
        while sys.stdin.buffer.read(65536):
            pass
    else:
        info=json.load(sys.stdin)
        session=info.get('session_id')
        event=info.get('hook_event_name')
    if not session or event not in ('PostToolUse','SessionStart','Stop'):
        return 0
    return watch(session,event)


if __name__=='__main__':
    try:
        sys.exit(main())
    except (ValueError,KeyError,OSError):
        sys.exit(0)
