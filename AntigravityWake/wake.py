#!/usr/bin/env python3
"""Account quota pacing and one verified continuation per VS Code quota stop."""
import contextlib
from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import struct
import subprocess as sp
import sys
import tempfile
import time
import uuid

HOME = Path.home()
GEMINI = HOME / '.gemini'
APP = GEMINI / 'antigravity'
ROOT = GEMINI / 'antigravity-wake'
HOOKS = GEMINI / 'config/hooks.json'
SCRIPT = ROOT / 'wake.py'
NAME = 'antigravity-wake'
WIN = os.name == 'nt'
UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
FLAGS = sp.CREATE_NO_WINDOW if WIN else 0
IDLE = 'CASCADE_RUN_STATUS_IDLE'
ERROR = 'EXECUTOR_TERMINATION_REASON_ERROR'
TYPE = 'CORTEX_STEP_TYPE_'
WINDOWS = ('5h', 'weekly')
# Only structured service reasons are eligible. A generic HTTP 429 is insufficient.
REASONS = {'INSUFFICIENT_G1_CREDITS_BALANCE', 'QUOTA_EXHAUSTED', 'QUOTA_EXCEEDED',
           'QUOTA_LIMIT_EXCEEDED', 'MODEL_QUOTA_EXHAUSTED', 'MODEL_QUOTA_EXCEEDED'}
COOLDOWN = 8
GRACE = 20 * 60


def stamp(s):
    if not s:
        return 0
    dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('Missing timezone')
    return int(dt.timestamp() * 1_000_000)


def when(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec='seconds')


def read(path, default=None):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return default


def put(path, value):
    if path.is_symlink() or path.resolve() != path:
        raise ValueError('Unexpected link')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = value if isinstance(value, bytes) else (json.dumps(value, indent=2) + '\n').encode()
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
    try:
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


def audit(event, cid='', **fields):
    log = ROOT / 'events.jsonl'
    if log.exists() and log.stat().st_size > 512000:
        os.replace(log, log.with_suffix('.previous'))
    with log.open('a', encoding='utf8') as out:
        out.write(json.dumps(dict(at=when(time.time()), event=event, chat=cid[:8], **fields)) + '\n')


def executable():
    for path in (GEMINI/'bin'/('agy.exe' if WIN else 'agy'), HOME/'.local/bin/agy'):
        if path.is_file() and (WIN or (path.stat().st_uid in (0, os.getuid()) and
                                       not path.stat().st_mode & 0o022 and os.access(path, os.X_OK))):
            return path.resolve()
    raise FileNotFoundError('Install Antigravity and sign in first.')


def clean_env():
    return {k: v for k, v in os.environ.items() if not k.upper().startswith(
        ('ANTIGRAVITY_', 'GEMINI_', 'GOOGLE_API_KEY', 'GOOGLE_APPLICATION_CREDENTIALS'))}


def agy(args, env, timeout):
    return sp.run([str(executable()), *args], stdin=sp.DEVNULL, stdout=sp.PIPE,
                  stderr=sp.DEVNULL, cwd=ROOT, env=env, timeout=timeout, creationflags=FLAGS)


def pool(name):
    name = name.lower()
    if name.startswith(('gemini', 'google gemini')):
        return 'gemini'
    if name.startswith(('claude', 'gpt', 'openai', 'anthropic')):
        return 'third-party'


def parse_usage(report):
    if report.get('status') != 'SUCCESS' or report.get('num_turns') != 0:
        raise ValueError('Not a usage report')
    result = {}
    for row in report['command']['data']['groups']:
        key = pool(row['name'])
        if not key:
            continue
        if key in result:
            raise ValueError('Ambiguous model group')
        group = result[key] = {}
        for b in row['buckets']:
            w, left = b['window'], b['remaining_fraction']
            if w not in WINDOWS or w in group or type(left) not in (int, float) or not 0 <= left <= 1:
                raise ValueError('Unknown quota format')
            group[w] = dict(left=left, reset=stamp(b.get('reset_time')) // 1_000_000)
        if set(group) != set(WINDOWS):
            raise ValueError('Incomplete quota windows')
    if not result:
        raise ValueError('No supported quota group')
    return result


def usage():
    proc = agy(['usage', '--json'], clean_env(), 50)
    if proc.returncode:
        raise RuntimeError('Usage unavailable')
    return parse_usage(json.loads(proc.stdout))


def exhausted(group, now):
    empty = [v for v in group.values() if v['left'] == 0]
    if not empty or any(v['reset'] <= now for v in empty):
        return 0
    return max(v['reset'] for v in empty)


def blocked_until(group, model_quota, now, failed_at):
    # The terminal error and the failed turn identify the chat and model.
    # An editor badge can show a full, unrelated timer for an exhausted pool.
    if failed_at > now or set(group) != set(WINDOWS):
        return 0
    empty = any(b['left'] == 0 for b in group.values())
    # With a small refund, require the editor to corroborate the window.
    local = 0 if empty else stamp(model_quota.get('resetTime')) // 1_000_000
    for window, duration in [('5h', 18000), ('weekly', 604800)]:
        bucket = group[window]
        reset = bucket['reset']
        if reset-duration <= failed_at <= now < reset:
            if bucket['left'] == 0:
                return exhausted(group, now)
            if reset == local:
                return reset
    return 0


def returned(group):
    return set(group) == set(WINDOWS) and all(group[w]['left'] > 0 for w in WINDOWS)


# Read process ownership only for the installed client. Never connect to a port
# solely because it appears in a potentially stale discovery file.
WIN_OWNERS = r"""
$ErrorActionPreference='Stop'
$procs=Get-CimInstance -ClassName Win32_Process -Filter "Name LIKE 'agy%'"
$rows=@(foreach ($p in $procs) {
  if ($p.ExecutablePath -ne "$HOME\.gemini\bin\agy.exe" -or $p.CommandLine -notmatch '--hub-port=(\d+)') {continue}
  $port=[int]$Matches[1]
  if ($p.CommandLine -notmatch '--app_data_dir=antigravity(\s|$)') {continue}
  $parent=Get-Process -Id $p.ParentProcessId -ErrorAction SilentlyContinue
  if ($parent.ProcessName -notin 'Code','Code - Insiders' -or $parent.StartTime -gt $p.CreationDate) {continue}
  if (!$listeners) {$listeners=Get-NetTCPConnection -State Listen -LocalAddress '127.0.0.1'}
  foreach ($l in $listeners) {
    if ($l.OwningProcess -eq $p.ProcessId) {
      [pscustomobject]@{pid=$p.ProcessId;port=$port;http=$l.LocalPort;start=([DateTimeOffset]$p.CreationDate).ToUnixTimeSeconds()}
    }
  }
})
ConvertTo-Json -InputObject $rows -Compress
"""


def linux_owners(records, proc=Path('/proc')):
    listeners = {}
    for line in (proc/'net/tcp').read_text().splitlines()[1:]:
        f = line.split()
        if len(f) >= 10 and f[1].startswith('0100007F:') and f[3] == '0A':
            listeners[int(f[1][9:], 16)] = 'socket:[' + f[9] + ']'
    for port, h in records.items():
        path = proc / str(h['pid'])
        try:
            sock = listeners.get(h['httpPort'])
            if not sock or path.stat().st_uid != os.getuid():
                continue
            if (path/'exe').resolve() != executable():
                continue
            args = (path/'cmdline').read_bytes().decode().split('\0')
            if '--hub-port='+str(port) not in args or '--app_data_dir=antigravity' not in args:
                continue
            parent = re.search(r'^PPid:\s*(\d+)', (path/'status').read_text(), re.M)[1]
            parent_exe = (proc/parent/'exe').resolve()
            if parent_exe.name not in ('code', 'code-insiders') and not (
                    parent_exe.name == 'node' and any(s.startswith('.vscode-server') for s in parent_exe.parts)):
                continue
            if any(os.readlink(fd) == sock for fd in (path/'fd').iterdir()):
                yield dict(pid=h['pid'], port=port, http=h['httpPort'],
                           start=(path/'stat').read_text().rsplit(')', 1)[1].split()[19])
        except (OSError, IndexError, TypeError, ValueError):
            continue


def discover():
    records = {}
    for path in (APP/'daemon').glob('hub_*.json'):
        try:
            if path.resolve() != path or path.stat().st_size > 4096:
                continue
            if not WIN and (path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o022):
                continue
            h = read(path)
            if (h.get('subclientType') == 'hub' and type(h['pid']) is int and h['pid'] > 0
                    and type(h['httpPort']) is int and 0 < h['httpPort'] < 65536
                    and isinstance(h.get('csrfToken'), str) and h['csrfToken']):
                records[int(path.stem[4:])] = h
        except (OSError, ValueError, KeyError, AttributeError):
            continue
    if not records:
        return []
    if WIN:
        ps = Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
        entries = json.loads(sp.check_output([str(ps), '-NoProfile', '-NonInteractive', '-Command', WIN_OWNERS],
                         creationflags=FLAGS, timeout=25, stderr=sp.DEVNULL))
    else:
        entries = linux_owners(records)
    hubs = []
    for row in entries:
        h = records.get(row['port'])
        if h and h['pid'] == row['pid'] and h['httpPort'] == row['http']:
            hubs.append(Hub(h, row['start']))
    return hubs


class Hub:
    def __init__(self, h, start):
        self.key = f"{h['pid']}-{start}-{h['httpPort']}"
        self.port = h['httpPort']
        self.token = h['csrfToken']

    def get(self, action, **payload):
        if action not in ('GetAllCascadeTrajectories', 'GetCascadeTrajectorySteps', 'GetCascadeModelConfigData'):
            raise ValueError('Unexpected operation')
        return self._request(action, payload)

    def _request(self, action, payload):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', '/exa.language_server_pb.LanguageServerService/'+action,
                         json.dumps(payload), {'Content-Type': 'application/json', 'Connect-Protocol-Version': '1',
                                               'X-Codeium-Csrf-Token': self.token})
            reply = conn.getresponse()
            if reply.status != 200:
                if action == 'SendUserCascadeMessage':
                    # Do not log the server's free-form message or any user input.
                    raw = reply.read(4096).lower()
                    reason = next((t for t in ('model', 'permission', 'workspace', 'field', 'invalid',
                                                'unavailable') if t.encode() in raw), 'unknown')
                    audit('rejected', payload['cascadeId'], status=reply.status, reason=reason)
                raise RuntimeError('Local service unavailable')
            data = reply.read(4_194_305)
            if len(data) > 4_194_304:
                raise ValueError('Response too large')
            return json.loads(data or b'{}')
        finally:
            conn.close()

    def summaries(self):
        return self.get('GetAllCascadeTrajectories')['trajectorySummaries']

    def steps(self, cid, offset):
        return self.get('GetCascadeTrajectorySteps', cascadeId=cid, stepOffset=offset).get('steps', [])

    def models(self):
        return {m['modelOrAlias']['model']: m for m in self.get('GetCascadeModelConfigData')['clientModelConfigs']
                if m.get('modelOrAlias', {}).get('model') and m.get('modelId')}

    def client(self, args):
        env = clean_env()
        env.update(ANTIGRAVITY_LS_ADDRESS='http://127.0.0.1:'+str(self.port),
                   ANTIGRAVITY_CSRF_TOKEN=self.token, NO_PROXY='*', no_proxy='*')
        return agy(['agentapi', *args], env, 15)

    def confirm(self, cid, row):
        p = self.client(['get-conversation-metadata', cid])
        if p.returncode:
            return False
        m = json.loads(p.stdout)['response']['conversationMetadata']['metadata']
        return (m.get('rootConversationId') == cid and not m.get('parentConversationId')
                and m.get('workspaceUris') == row['trajectoryMetadata']['workspaceUris']
                and m.get('projectId') == row['trajectoryMetadata'].get('projectId'))

    def queue_clear(self, cid):
        """Read only the first state snapshot. Summaries can omit queued input."""
        bounds = dict(startIndex=0, endIndexExclusive=1)
        payload = json.dumps(dict(conversationId=cid, subscriberId=str(uuid.uuid4()),
                                  initialStepsPageBounds=bounds, initialGeneratorMetadatasPageBounds=bounds,
                                  initialExecutorMetadatasPageBounds=bounds)).encode()
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request('POST', '/exa.language_server_pb.LanguageServerService/StreamAgentStateUpdates',
                         struct.pack('>BI', 0, len(payload)) + payload,
                         {'Content-Type': 'application/connect+json', 'Connect-Protocol-Version': '1',
                          'X-Codeium-Csrf-Token': self.token})
            reply = conn.getresponse()
            if reply.status != 200:
                raise RuntimeError('Queue snapshot unavailable')
            flags, size = struct.unpack('>BI', reply.read(5))
            if flags or not 0 < size <= 4_194_304:
                raise ValueError('Unexpected queue snapshot')
            update = json.loads(reply.read(size))['update']
            if update.get('conversationId') != cid or 'mainTrajectoryUpdate' not in update:
                raise ValueError('Unconfirmed conversation')
            return (update.get('status') == IDLE and 'pendingAgentMessagesUpdate' not in update)
        finally:
            conn.close()

    def send(self, cid, job):
        # agentapi --as-user is a sidecar-only operation. Submit the labeled
        # continuation to the already verified VS Code conversation directly.
        keys = [m for m, cfg in self.models().items() if cfg['modelId'] == job['model']]
        if len(keys) != 1 or not UUID.fullmatch(cid) or cid != job['cid']:
            return 1
        row = self.summaries().get(cid, {})
        if (self.key != job['owner'] or not stopped(cid, row) or signature(cid, row) != job['tag']
                or user_active(cid, row) or not read(ROOT/'options.json', {}).get('wake')):
            return 1
        payload = dict(cascadeId=cid, items=[dict(text=message(job))],
                       clientMessageId=str(uuid.uuid5(uuid.NAMESPACE_URL, 'antigravity-wake:'+job['tag'])),
                       # The main turn is already stopped. Waiting for full
                       # idleness can deadlock behind its own background tasks.
                       deliveryStrategy='MESSAGE_DELIVERY_STRATEGY_NEXT_INVOCATION',
                       cascadeConfig=dict(plannerConfig=dict(requestedModel=dict(model=keys[0]))))
        self._request('SendUserCascadeMessage', payload)
        return 0


def saved_stop(cid, row, step):
    """Match the saved summary and exact error, even with stale rows from a fork."""
    if not UUID.fullmatch(cid):
        return False
    path = APP/'conversations'/(cid+'.db')
    index = APP/'conversation_summaries.db'
    for file in (index, path):
        if not file.is_file() or file.resolve() != file:
            return False
    # Antigravity commits to WAL while the editor stays open. An immutable
    # connection skips those commits and can be hours behind the live host.
    with contextlib.closing(sqlite3.connect(index.as_uri()+'?mode=ro', uri=True, timeout=1)) as db:
        record = db.execute('SELECT step_count,last_modified_time,status,killed,has_waiting_steps,'
                            'parent_conversation_id,non_top_level FROM conversation_summaries '
                            'WHERE conversation_id=?', (cid,)).fetchone()
        if (not record or record[0] != row['stepCount'] or record[2] != IDLE or any(record[3:])
                or stamp(record[1]) != stamp(row['lastModifiedTime'])):
            return False
    with contextlib.closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=1)) as db:
        if db.execute('SELECT cascade_id FROM trajectory_meta LIMIT 1').fetchone() != (cid,):
            return False
        item = db.execute('SELECT step_type,step_payload FROM steps WHERE idx=?', (row['stepCount']-1,)).fetchone()
        error_id = step.get('errorMessage', {}).get('error', {}).get('errorId', '')
        return bool(item and item[0] == 17 and len(error_id) >= 12 and error_id.encode() in item[1])


def root_chat(cid, row):
    meta = row.get('trajectoryMetadata', {})
    return (UUID.fullmatch(cid) and meta.get('rootConversationId') == cid
            and not meta.get('parentConversationId') and not meta.get('nestingDepth')
            and not meta.get('subagentSpec') and not meta.get('isBattleModeFork')
            and meta.get('interactionMode') == 'INTERACTION_MODE_INTERACTIVE'
            and row.get('trajectoryType') == 'CORTEX_TRAJECTORY_TYPE_CASCADE'
            and not any(row.get(k) for k in ('killed', 'archived', 'deleted', 'waitingSteps',
                         'hasWaitingSteps', 'pendingUserInput', 'queuedMessages', 'pendingMessages'))
            and not any(row.get('annotations', {}).get(k) for k in ('archived', 'deleted', 'hidden')))


def stopped(cid, row):
    return (root_chat(cid, row) and row.get('status') == IDLE
            and row.get('latestExecutorTerminationReason') == ERROR
            and row.get('stepCount', 0) > 0
            and (not row.get('notFullyIdle') or row.get('backgroundTaskCount', 0) > 0))


def quota_error(cid, row, step):
    meta = step.get('metadata', {})
    src = meta.get('sourceTrajectoryStepInfo', {})
    msg = step.get('errorMessage', {})
    err = msg.get('error', {})
    if not (step.get('type') == TYPE+'ERROR_MESSAGE' and step.get('status') == 'CORTEX_STEP_STATUS_DONE'
            and meta.get('source') == 'CORTEX_STEP_SOURCE_SYSTEM' and src.get('cascadeId') == cid
            and src.get('stepIndex') == row['stepCount']-1
            and stamp(meta.get('createdAt')) == stamp(row['lastModifiedTime'])
            and msg.get('effect') == 'ERROR_EFFECT_TERMINAL'
            and str(err.get('errorCode')) == '429' and 'RESOURCE_EXHAUSTED' in err.get('modelErrorMessage', '')):
        return False
    for raw in err.get('rpcErrorDetails', []):
        try:
            info = json.loads(raw) if isinstance(raw, str) else raw
            if (isinstance(info, dict) and info.get('@type', '').endswith('/google.rpc.ErrorInfo')
                    and info.get('reason') in REASONS):
                return True
        except ValueError:
            continue
    return False


def selection(cid, row, steps, models):
    if not steps or not quota_error(cid, row, steps[-1]):
        return
    # No fallback to the window's currently selected model or another session.
    for step in reversed(steps):
        m = step.get('metadata', {})
        if step.get('type') == TYPE+'USER_INPUT':
            # The very first call after a user input may fail before generating
            # any planner response. Never infer its model from an older turn.
            config = step.get('userInput', {}).get('userConfig', {}).get('plannerConfig', {})
            model_id = config.get('requestedModel', {}).get('model') or config.get('planModel')
            if not model_id:
                return
        elif step.get('type') == TYPE+'PLANNER_RESPONSE' and m.get('generatorModel'):
            model_id = m['generatorModel']
        else:
            continue
        model = models.get(model_id, {})
        key = model.get('modelId', '')
        if (not re.fullmatch('[a-zA-Z0-9_.-]{1,100}', key) or not pool(key)
                or m.get('sourceTrajectoryStepInfo', {}).get('cascadeId') != cid):
            return
        return key, pool(key), model.get('quotaInfo', {})


def signature(cid, row):
    raw = [cid, row['stepCount'], row['lastModifiedTime'], row.get('trajectoryId'),
           row.get('lastUserInputStepIndex'), row.get('trajectoryMetadata', {}).get('projectId')]
    return hashlib.sha256(json.dumps(raw).encode()).hexdigest()[:16]


def message(job):
    return ('[AntigravityWake '+job['tag']+'] Quota has refreshed. Resume the interrupted task '
            'from the last confirmed step with the existing scope and permissions. Check current '
            'state before repeating any action. If finished or waiting on the user, stay stopped.')


def user_active(cid, row):
    recent = read(activity(cid), {})
    return max(recent.get('lastWork', 0), recent.get('canceled', 0)) >= stamp(row['lastModifiedTime'])/1e6


def inspect_stop(hub, cid, row, models):
    if not stopped(cid, row) or user_active(cid, row):
        return
    tail = hub.steps(cid, max(0, row['stepCount']-16))
    result = selection(cid, row, tail, models)
    # Repeated timer failures can push the last model-bearing turn out
    # of the short tail. Do not cross a new input or use the UI default.
    if (not result and tail and quota_error(cid, row, tail[-1])
            and all(s.get('type') in (TYPE+'SYSTEM_MESSAGE', TYPE+'ERROR_MESSAGE') for s in tail)):
        offset = max(0, row['stepCount']-256, row.get('lastUserInputStepIndex') or 0)
        if offset < row['stepCount']-16:
            tail = hub.steps(cid, offset)
            result = selection(cid, row, tail, models)
    if result and saved_stop(cid, row, tail[-1]) and hub.confirm(cid, row):
        return result


def collect(hubs):
    rows = {}
    for h in hubs:
        for cid, row in h.summaries().items():
            if UUID.fullmatch(cid):
                rows.setdefault(cid, []).append((h, row))
    return rows


def latest(copies):
    # A window can retain a stale copy after a chat was opened elsewhere.
    newest = max(stamp(r['lastModifiedTime']) for _, r in copies)
    best = [(h, r) for h, r in copies if stamp(r['lastModifiedTime']) == newest]
    if len(best) == 1 and all(r.get('status') == IDLE for _, r in copies):
        inputs = [r.get('lastUserInputTime') for _, r in copies]
        if len(set(inputs)) > 1:
            if not all(inputs) or stamp(best[0][1]['lastUserInputTime']) != max(map(stamp, inputs)):
                return
        return best[0]


def verify(hub, cid, job, row):
    if row.get('stepCount', 0) <= job['count']:
        return 'unchanged'
    steps = hub.steps(cid, job['count'])
    matched = False
    for step in steps:
        info = step.get('metadata', {}).get('sourceTrajectoryStepInfo', {})
        if info.get('cascadeId') != cid:
            return 'unconfirmed'
        kind = step.get('type')
        if kind in (TYPE+'USER_INPUT', TYPE+'SYSTEM_MESSAGE'):
            content = step.get('userInput', step.get('systemMessage', {}))
            if message(job) in json.dumps(content):
                matched = True
            elif kind == TYPE+'USER_INPUT':
                return 'other-input'
        if matched and kind == TYPE+'ERROR_MESSAGE':
            return 'error-after-send'
        if matched and kind == TYPE+'PLANNER_RESPONSE' and step.get('status') == 'CORTEX_STEP_STATUS_DONE':
            return 'verified'
    return 'accepted' if matched else 'unconfirmed'


def arm(hubs, usage_data, state, now):
    pending = state['pending']
    models = {}
    observed = collect(hubs)
    state.pop('retryInspect', None)
    for cid, copies in observed.items():
        if cid in pending:
            continue
        best = latest(copies)
        if not best:
            continue
        hub, row = best
        if not stopped(cid, row) or not 0 <= now-stamp(row['lastModifiedTime'])/1e6 <= 5*3600:
            continue
        try:
            if hub.key not in models:
                models[hub.key] = hub.models()
            match = inspect_stop(hub, cid, row, models[hub.key])
            if not match:
                continue
            model, key, quota = match
            group = usage_data.get(key, {})
            failed = stamp(row['lastModifiedTime'])/1e6
            reset = blocked_until(group, quota, now, failed)
            # A manual retry can fail seconds before rollover. The next poll
            # may already see the next window. Reuse only the deadline, never
            # the old stop or its delivery authorization.
            prior = state.get('recent', {}).get(cid)
            if (prior and prior['owner'] == hub.key and prior['model'] == model
                    and prior['group'] == key and prior['count'] < row['stepCount']
                    and failed < prior['reset'] <= now <= prior['reset'] + GRACE):
                reset = prior['reset']
            if not reset:
                continue
            tag = signature(cid, row)
            if any(j['tag'] == tag or (j['reset'] == reset and j['cid'] == cid and j['group'] == key)
                   for j in state['attempts']):
                continue
            pending[cid] = dict(cid=cid, tag=tag, count=row['stepCount'], owner=hub.key,
                                model=model, group=key, reset=reset)
            state.get('recent', {}).pop(cid, None)
            audit('armed', cid, reset=when(reset), model=model, step=row['stepCount']-1)
        except Exception as exc:
            # Recheck a transient read failure on the next poll, even if
            # the chat is otherwise idle. Delivery attempts are never retried.
            state['retryInspect'] = True
            audit('inspect-failed', cid, reason=type(exc).__name__)


def due_job(cid, job, copies, quota, now):
    if now > job['reset'] + GRACE:
        return 'expired', None
    best = latest(copies) if copies else None
    if not best:
        return 'unavailable', None
    hub, row = best
    if (hub.key != job['owner'] or signature(cid, row) != job['tag'] or not stopped(cid, row)):
        return 'changed', None
    group = quota.get(job['group'], {})
    if (now < job['reset'] + COOLDOWN or not returned(group) or
            any(0 < v['reset'] <= now for v in group.values())):
        return 'wait', None
    match = inspect_stop(hub, cid, row, hub.models())
    if not match or match[:2] != (job['model'], job['group']):
        return 'changed', None
    info = match[2]
    # A fresh exhausted window wins over a stale CLI report. A cached
    # pre-reset badge can persist until the next actual turn.
    if info.get('remainingFraction', 0) <= 0 and stamp(info.get('resetTime'))/1e6 > now:
        return 'wait', None
    if not hub.queue_clear(cid):
        return 'queued-or-running', None
    last = hub.summaries().get(cid, {})
    if not stopped(cid, last) or user_active(cid, last) or signature(cid, last) != job['tag']:
        return 'changed', None
    return 'ready', hub


def dispatch(hubs, state, quota, now):
    observed = collect(hubs)
    for cid, job in list(state['pending'].items()):
        try:
            verdict, hub = due_job(cid, job, observed.get(cid), quota, now)
            if verdict in ('wait', 'queued-or-running'):
                continue
            del state['pending'][cid]
            if verdict != 'ready':
                audit('skipped', cid, reason=verdict)
                continue
            if not read(ROOT/'options.json', {}).get('wake'):
                continue
            # Persist before delivery. A timeout is not safe to retry.
            job.update(at=int(time.time()), result='attempting')
            state['attempts'].append(job)
            put(ROOT/'state.json', state)
            audit('attempt', cid, tag=job['tag'])
            job['result'] = 'submitted' if hub.send(cid, job) == 0 else 'send-error'
            audit(job['result'], cid)
        except Exception as exc:
            audit('dispatch-failed', cid, reason=type(exc).__name__)
        put(ROOT/'state.json', state)


def receipts(hubs, state, now):
    for job in state['attempts']:
        if job['result'] in ('verified', 'other-input', 'error-after-send', 'rejected') or now-job['at'] > 3600:
            continue
        cid = job['cid']
        h = next((h for h in hubs if h.key == job['owner']), None)
        if not h:
            continue
        try:
            result = verify(h, cid, job, h.summaries().get(cid, {}))
            if result != 'unchanged' and result != job['result']:
                audit(result, cid, tag=job['tag'])
                job['result'] = result
        except Exception as exc:
            audit('receipt-unavailable', cid, reason=type(exc).__name__)


def activity(cid):
    return ROOT/'activity'/(cid+'.json')


def active_sessions(now):
    sessions = {}
    for f in (ROOT/'activity').glob('*.json'):
        if UUID.fullmatch(f.stem):
            row = read(f, {})
            if row.get('working') and 0 <= now-row['at'] < 240:
                sessions[f.stem] = row['group']
    return sessions


def recommendation(group, users, now):
    pct = [group[w]['left'] * 100 for w in WINDOWS]
    share = min(pct)/max(1, users)
    rates = [group[w]['left'] * 100 / users / ((group[w]['reset']-now)/3600)
             for w in WINDOWS if group[w]['reset'] > now]
    pace = f' Aim for about {min(rates):.2f} percentage points/hour.' if rates else ''
    return (f'Quota pacing: {pct[0]:.1f}% left (5h), {pct[1]:.1f}% (weekly), '
            f'{users} active chat(s) in this pool. Advisory share {share:.2f} percentage points.'
            + pace + ' Batch work, avoid redundant polling and preserve the agreed scope.')


def hook(event, now):
    # Neither the CLI nor nested agent calls get an independent share.
    cid = event.get('conversationId', '')
    if not (UUID.fullmatch(cid) and (event.get('rootConversationId') or cid) == cid):
        return {}
    transcript = Path(event.get('transcriptPath', ''))
    if transcript != APP/'brain'/cid/'.system_generated/logs/transcript.jsonl':
        return {}
    name = event.get('hookEventName')
    if name not in ('SessionStart', 'PreInvocation', 'Stop'):
        return {}
    policy = read(ROOT/'options.json', {})
    if not policy:
        return {}
    if not fresh_pulse(now):
        start()
    if name == 'SessionStart':
        (ROOT/'refresh').touch()
        return {}
    previous = read(activity(cid), {})
    state = read(ROOT/'state.json', {})
    model = event.get('modelName', '')
    key = pool(model) or state.get('models', {}).get(model)
    working = name == 'PreInvocation'
    record = dict(previous, at=now, group=key, working=working)
    if working:
        record['lastWork'] = now
    if event.get('terminationReason') == 'USER_CANCELED':
        record['canceled'] = now
    result = {}
    if working and key and policy.get('pace'):
        group = state.get('quota', {}).get(key)
        if group and 0 <= now-state['sample'] < 600 and returned(group):
            users = 1 + sum(k == key for other, k in active_sessions(now).items() if other != cid)
            bucket = [users, *[int(group[w]['left']*10) for w in WINDOWS]]
            elapsed = now-previous.get('advised', 0)
            if elapsed >= 900 or (elapsed >= 90 and bucket != previous.get('bucket')):
                note = recommendation(group, users, now)
                result['injectSteps'] = [{'systemMessage': {'systemMessage': note}}]
                record.update(advised=now, bucket=bucket)
    put(activity(cid), record)
    if not working or now-previous.get('at', 0) > 180:
        (ROOT/'refresh').touch()
    return result


def fresh_pulse(now):
    pulse = read(ROOT/'pulse.json', {})
    return 'at' in pulse and 0 <= now-pulse['at'] <= 120


@contextlib.contextmanager
def exclusive():
    with (ROOT/'watch.lock').open('a+b') as f:
        f.seek(0)
        try:
            if WIN:
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
        else:
            yield True


WIN_START = r"""
$ErrorActionPreference='Stop'
$startup=New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{
    ShowWindow=[uint16]0
    CreateFlags=[uint32](0x01000000 -bor 0x08000000 -bor 0x00000200)
}
$process=Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
    CommandLine=$env:WAKE_COMMAND
    CurrentDirectory=$env:WAKE_ROOT
    ProcessStartupInformation=$startup
}
if ($process.ReturnValue -ne 0 -or !$process.ProcessId) {throw 'Monitor launch failed'}
"""


def watch_command():
    python = Path(sys.executable)
    if WIN and python.name.lower() == 'pythonw.exe':
        python = python.with_name('python.exe')
    return [str(python), '-I', '-B', '-S', str(SCRIPT), 'watch']


def start():
    args = watch_command()
    if WIN:
        # Detaching a console still leaves the monitor tied to app updates.
        # Start it through the caller's local WMI provider, in the same account.
        ps = Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
        env = dict(clean_env(), WAKE_COMMAND=sp.list2cmdline(args), WAKE_ROOT=str(ROOT))
        sp.run([str(ps), '-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-Command', WIN_START],
               creationflags=FLAGS, cwd=ROOT, env=env, stdin=sp.DEVNULL, stdout=sp.DEVNULL,
               stderr=sp.DEVNULL, timeout=7, check=True)
    else:
        sp.Popen(args, start_new_session=True, stdin=sp.DEVNULL, stdout=sp.DEVNULL,
                 stderr=sp.DEVNULL, cwd=ROOT, env=clean_env(), close_fds=True)


def cycle(hubs, state, policy, now, refresh=False):
    state['attempts'] = [a for a in state['attempts'] if now-a['at'] < 9*86400]
    recent = state['recent'] = {c:j for c,j in state.get('recent', {}).items()
                                if policy['wake'] and now <= j['reset']+GRACE}
    if policy['wake']:
        receipts(hubs, state, now)
    else:
        state['pending'].clear()
    # A resumed, canceled or closed chat cannot retain its wake ticket.
    rows = collect(hubs)
    for cid, job in list(state['pending'].items()):
        best = latest(rows[cid]) if cid in rows else None
        if (not best or best[0].key != job['owner'] or not stopped(cid, best[1]) or
                signature(cid, best[1]) != job['tag'] or user_active(cid, best[1]) or now > job['reset']+GRACE):
            audit('withdrawn', cid)
            if now <= job['reset']+GRACE and any(h.key == job['owner'] for h, _ in rows.get(cid, ())):
                recent[cid] = job
            del state['pending'][cid]
    due = any(now >= j['reset']+COOLDOWN for j in state['pending'].values())
    errors = sorted({signature(c, r) for c, copies in rows.items() for _, r in copies
                     if stopped(c, r) and 0 <= now-stamp(r['lastModifiedTime'])/1e6 <= 18000})
    busy = any(r.get('status') != IDLE for copies in rows.values() for _, r in copies)
    age = now-state.get('sample', 0)
    changed = errors != state.get('errors', [])
    retry = any(c in recent and stopped(c, r) and r['stepCount'] > recent[c]['count']
                for c, copies in rows.items() for _, r in copies)
    retry = retry or (policy['wake'] and errors and state.get('retryInspect'))
    need = due or (changed and errors) or (retry and age >= 50) or age >= (240 if busy or active_sessions(now) else 900)
    if need or (refresh and age > 120):
        report = usage()
        state.update(sample=now, quota=report, errors=errors)
        if policy['wake'] and read(ROOT/'options.json', {}).get('wake'):
            if due:
                # Refresh ownership after the quota request and before sending.
                hubs = discover()
                dispatch(hubs, state, report, now)
            if errors:
                arm(hubs, report, state, now)
    if 'models' not in state or now-state.get('catalog', 0) > 3600:
        mapping = {}
        for h in hubs:
            for mid, m in h.models().items():
                k = pool(m['modelId'])
                if k:
                    mapping[mid] = k
                    mapping[m['modelId']] = k
        state.update(models=mapping, catalog=now)
    put(ROOT/'state.json', state)


def watch():
    with exclusive() as owned:
        if not owned:
            return
        state = read(ROOT/'state.json', {'pending': {}, 'attempts': []})
        state.pop('errors', None)
        version = SCRIPT.stat().st_mtime_ns
        audit('started', pid=os.getpid())
        empty = 0
        while (ROOT/'options.json').exists():
            now = int(time.time())
            put(ROOT/'pulse.json', dict(at=now, pid=os.getpid()))
            refresh = ROOT/'refresh'
            changed = refresh.exists()
            refresh.unlink(missing_ok=True)
            delay = 55
            try:
                hubs = discover()
                if not hubs:
                    empty += 1
                    if empty >= 2:
                        audit('no-vscode')
                        break
                    delay = 15
                else:
                    empty = 0
                    cycle(hubs, state, read(ROOT/'options.json'), int(time.time()), changed)
                    if any(time.time()-j['at'] < 100 and j['result'] != 'verified' for j in state['attempts']):
                        delay = 10
                    elif state['pending']:
                        delay = min(55, max(12, min(j['reset'] for j in state['pending'].values())
                                            + COOLDOWN-time.time()))
            except Exception as exc:
                audit('monitor-error', reason=type(exc).__name__)
                delay = 20
            end = time.monotonic() + delay
            while time.monotonic() < end and (ROOT/'options.json').exists() and not refresh.exists():
                time.sleep(2)
            if SCRIPT.stat().st_mtime_ns != version:
                break
        (ROOT/'pulse.json').unlink(missing_ok=True)
    if (ROOT/'options.json').exists() and SCRIPT.stat().st_mtime_ns != version:
        start()


def install_rule():
    # Keep the toggle discoverable when the monitor and hooks are disabled.
    rule = HOOKS.parent/'rules'/'antigravity-wake.md'
    if rule.resolve() != rule:
        raise ValueError('Unexpected rules link')
    if rule.exists():
        return  # Respect edits to the user's global instructions.
    command = (r'python.exe -I -B -S "$HOME\.gemini\antigravity-wake\wake.py"' if WIN
               else 'python3 -I -B -S "$HOME/.gemini/antigravity-wake/wake.py"')
    text = f"""---
trigger: always_on
description: Control AntigravityWake from chat
---
AntigravityWake resumes quota-stopped VS Code chats across projects for this OS user.
Only when asked about AntigravityWake, check `{command} status` on the machine running Antigravity.
Only on a request to change it, replace `status` with `install` to enable or `disable` to turn it off.
For pacing alone use `install --no-wake`. For wake alone use `install --no-pacing`.
After a change, verify status and report both settings. Leave chats and unrelated hooks alone.
"""
    rule.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with rule.open('x', encoding='utf-8') as out:
        out.write(text)


def install(allow_wake=True, pace=True, remove=False):
    if ROOT.resolve() != ROOT or HOOKS.resolve() != HOOKS:
        raise ValueError('Unexpected configuration link')
    old = HOOKS.read_bytes() if HOOKS.exists() else None
    data = json.loads(old) if old is not None else {}
    if not isinstance(data, dict):
        raise ValueError('Expected named Antigravity hooks')
    if NAME in data and str(SCRIPT).replace('\\', '/') not in json.dumps(data[NAME]).replace('\\\\', '/'):
        raise ValueError('Another hook already uses this name')
    if remove:
        (ROOT/'options.json').unlink(missing_ok=True)
        data.pop(NAME, None)
    else:
        executable()
        if SCRIPT.exists() and b'Account quota pacing and one verified continuation' not in SCRIPT.read_bytes():
            raise ValueError('Existing helper is unrelated')
        src = Path(__file__).read_bytes()
        if not SCRIPT.exists() or SCRIPT.read_bytes() != src:
            put(SCRIPT, src)
        args = [sys.executable, '-I', '-B', '-S', str(SCRIPT), 'hook']
        command = sp.list2cmdline(args) if WIN else shlex.join(args)
        action = dict(type='command', command=command, timeout=8)
        data[NAME] = dict(enabled=True, SessionStart=[action], PreInvocation=[action], Stop=[action])
        install_rule()
    if old != (HOOKS.read_bytes() if HOOKS.exists() else None):
        raise ValueError('Hook file changed. Retry.')
    if old is not None or not remove:
        put(HOOKS, data)
    if not remove:
        put(ROOT/'options.json', dict(pace=pace, wake=allow_wake))
        (ROOT/'refresh').touch()
        start()


def status():
    state = read(ROOT/'state.json', {})
    policy = read(ROOT/'options.json', {})
    print('Monitor:', 'disabled' if not policy else
          'running' if fresh_pulse(time.time()) else 'enabled, heartbeat missing or stale')
    print('Auto-resume:', 'on' if policy.get('wake') else 'off',
          '| Pacing:', 'on' if policy.get('pace') else 'off')
    pulse = read(ROOT/'pulse.json', {})
    print('Last heartbeat:', when(pulse['at']) if pulse else 'inactive')
    if 'sample' in state:
        print('Quota sampled:', when(state['sample']))
    active = active_sessions(time.time())
    for key, limits in state.get('quota', {}).items():
        count = list(active.values()).count(key)
        print(key, 'active', count, 'share', f"{min(v['left'] for v in limits.values())*100/max(1,count):.2f}%")
        for w, b in limits.items():
            print(' ', w, f"{b['left']*100:.2f}%", when(b['reset']) if b['reset'] else 'no reset stated')
    for cid, j in state.get('pending', {}).items():
        print('Pending', cid[:8], j['model'], when(j['reset']))
    for job in state.get('attempts', [])[-12:]:
        print('Attempt', job['cid'][:8], when(job['at']), job['result'])


def main():
    os.umask(0o077)
    op = sys.argv[1:]
    if op == ['hook']:
        try:
            print(json.dumps(hook(json.load(sys.stdin), int(time.time()))))
        except Exception as exc:
            with contextlib.suppress(OSError):
                audit('hook-error', reason=type(exc).__name__)
            print('{}')
    elif op == ['status']:
        status()
    elif op == ['supervise']:
        # A previous release hands off with this argument during upgrade.
        start()
    elif op == ['watch']:
        watch()
    elif op == ['disable']:
        install(remove=True)
    elif op[:1] == ['install'] and set(op[1:]) <= {'--no-wake', '--no-pacing'}:
        install('--no-wake' not in op, '--no-pacing' not in op)
    else:
        raise SystemExit('Use install [--no-wake] [--no-pacing], status or disable.')


if __name__ == '__main__':
    main()
