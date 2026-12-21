#!/usr/bin/env node
// Claude development guard. One-shot GitHub watcher for a Linux SSH login.
import { execFile, spawn } from 'node:child_process';
import { createHash, createHmac, randomBytes, timingSafeEqual } from 'node:crypto';
import { lstatSync, mkdirSync, readFileSync, renameSync, watch, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { createServer as createLock } from 'node:net';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { setTimeout as delay } from 'node:timers/promises';
import { pathToFileURL } from 'node:url';
import { parseArgs, promisify } from 'node:util';

const run = promisify(execFile);
const events = ['issues', 'issue_comment', 'pull_request', 'pull_request_review', 'pull_request_review_comment'];
const transitions = new Set(['reopened', 'closed', 'ready_for_review', 'review_requested']);
const digest = value => createHash('sha256').update(value).digest('hex');
const second = () => Math.floor(Date.now() / 1000) * 1000;
const clean = text => String(text ?? '').replace(/[\x00-\x1f\x7f-\x9f]/g, ' ').slice(0, 160);
const pollDelay = 300_000;

export function options(args) {
  const { values: v } = parseArgs({ args, options: Object.fromEntries(
    ['repo', 'title', 'wake-on', 'except', 'since'].map(k => [k, { type: 'string' }])) });
  if (!/^[\w-]+\/[\w.-]+$/.test(v.repo ?? '') || /^\.{1,2}$/.test(v.repo.split('/')[1]) ||
      !!v.except === !!v['wake-on'] || !/^[\w-]+$/.test(v.except || v['wake-on']) ||
      (v.since !== undefined && !(Date.parse(v.since) <= Date.now()))) {
    throw Error('Invalid options');
  }
  const repo = v.repo.toLowerCase();
  const actor = (v.except || v['wake-on']).toLowerCase();
  const title = v.title || '';
  return {
    repo, scope: digest(JSON.stringify([repo, actor, !!v.except, title])),
    // A live update resumes the saved cursor. Never replay the initial handoff time.
    resume: ['--repo', repo, v.except ? '--except' : '--wake-on', actor, ...(title ? ['--title=' + title] : [])],
    start: v.since ? Math.floor(Date.parse(v.since) / 1000) * 1000 : second(),
    matches(login, subject) {
      return !!login && !login.endsWith('[bot]') && (login.toLowerCase() === actor) !== !!v.except &&
        (subject || '').includes(title);
    },
  };
}

// Only acknowledge our own reservation after obtaining the exclusive repository
// lock. The guard still counts a running process. Nonces isolate consecutive starts.
export function acknowledgeStart(dir, repo, proc = '/proc') {
  try {
    const target = digest(repo).slice(0, 32);
    const rows = JSON.parse(readFileSync(join(dir, 'starting.json'), 'utf8'));
    let pid = process.pid;
    for (let depth = 0; depth < 20 && pid > 1; depth++) {
      const stat = readFileSync(join(proc, String(pid), 'stat'), 'utf8');
      const fields = stat.slice(stat.lastIndexOf(')') + 2).split(' ');
      const owner = pid + '-' + fields[19];
      const row = rows.find(r => r[0] === owner && r[1] === target);
      if (row && /^[a-f0-9]{32}$/.test(row[4])) {
        const path = join(dir, 'started-' + target);
        const tmp = path + '.' + randomBytes(6).toString('hex');
        writeFileSync(tmp, row[4], { mode: 0o600, flag: 'wx' });
        renameSync(tmp, path);
        return true;
      }
      pid = Number(fields[1]);
    }
  } catch { /* No guard for manual launches. The original timeout remains safe. */ }
  return false;
}

// Never persist titles, bodies, webhook secrets, URLs or account names.
function checkpoint(dir, config) {
  mkdirSync(dir, { mode: 0o700, recursive: true });
  const stat = lstatSync(dir);
  if (!stat.isDirectory() || stat.uid !== process.getuid() || stat.mode & 0o077) throw Error('State directory');
  const path = join(dir, config.scope + '.json');
  let state = { since: config.start, seen: [] };
  try {
    const previous = JSON.parse(readFileSync(path, 'utf8'));
    if (!Number.isSafeInteger(previous.since) || !Array.isArray(previous.seen)) throw Error('State');
    state = { since: Math.min(config.start, previous.since), seen: previous.seen };
  } catch (e) {
    if (e.code !== 'ENOENT') throw e;
  }
  function save() {
    const tmp = path + '.' + randomBytes(6).toString('hex');
    writeFileSync(tmp, JSON.stringify(state), { mode: 0o600, flag: 'wx' });
    renameSync(tmp, path);
  }
  save();
  return { state, save };
}

// A single serialized scan for a connected generation, even if reconnect races a slow poll.
// Only a down connection has a recurring timer. Failed reads keep the previous checkpoint.
export function recovery(scan, report, clock = globalThis) {
  let connected = false, stopped = false, timer, pending = Promise.resolve();
  function enqueue() {
    pending = pending.then(() => {
      if (!stopped) return scan();
    }).catch(report);
    return pending;
  }
  function arm() {
    if (stopped || connected || timer !== undefined) return;
    timer = clock.setTimeout(async () => {
      timer = undefined;
      if (!connected && !stopped) await enqueue();
      arm();
    }, pollDelay);
  }
  function down() { connected = false; arm(); }
  function clear() { clock.clearTimeout(timer); timer = undefined; }
  arm();
  return {
    down,
    ready() {
      if (connected || stopped) return pending;
      connected = true;
      clear();
      return enqueue();
    },
    stop() { stopped = true; clear(); },
  };
}

export function candidate(item, login, kind, id, at) {
  return {
    number: item.number, title: item.title, login, kind, at: Date.parse(at),
    key: digest(JSON.stringify([item.number, kind, id])),
  };
}

export function delivery(config, type, raw, signature, secret) {
  if (!events.includes(type) || !/^sha256=[a-f0-9]{64}$/.test(signature || '')) return;
  const mac = createHmac('sha256', secret).update(raw).digest();
  if (!timingSafeEqual(mac, Buffer.from(signature.slice(7), 'hex'))) return;
  let data;
  try { data = JSON.parse(raw); } catch { return; }
  const item = data?.issue ?? data?.pull_request;
  const login = data?.sender?.login;
  if (!item?.number || data?.repository?.full_name?.toLowerCase() !== config.repo ||
      !config.matches(login, item.title)) return;
  if (type === 'issue_comment' || type === 'pull_request_review_comment') {
    if (data.action === 'created' && data.comment) {
      return candidate(item, login, type, data.comment.id, data.comment.created_at);
    }
    return;
  }
  if (type === 'pull_request_review') {
    if (data.action === 'submitted' && data.review) {
      return candidate(item, login, type, data.review.id, data.review.submitted_at);
    }
    return;
  }
  if (data.action === 'opened') return candidate(item, login, 'opened', item.id, item.created_at);
  if (!transitions.has(data.action)) return;
  const at = data.action === 'closed' ? item.closed_at ?? item.updated_at : item.updated_at;
  return candidate(item, login, data.action, at, at);
}

// Read by update time, including old issues with new comments. Bound catch-up on busy repos.
// A partial read must never look like a complete one to the session.
export async function changes(config, since, api) {
  const query = 'since=' + encodeURIComponent(new Date(since - 1000).toISOString());
  const found = [];
  let budget = 20;
  async function list(route) {
    const rows = [];
    for (let page = 1; ; page++) {
      if (--budget < 0) throw Error('Catch-up limit');
      const data = await api(route + (route.includes('?') ? '&' : '?') + 'per_page=100&page=' + page);
      if (!Array.isArray(data)) throw Error('Incomplete response');
      rows.push(...data);
      if (data.length < 100) return rows;
    }
  }
  const items = new Map();
  for (const item of await list('issues?state=all&sort=updated&direction=desc&' + query)) {
    items.set(item.number, item);
    found.push(candidate(item, item.user?.login, 'opened', item.id, item.created_at));
    if (!item.pull_request) {
      if (item.closed_at) found.push(candidate(item, item.closed_by?.login ?? item.user?.login,
        'closed', item.closed_at, item.closed_at));
      continue;
    }
    // updated_at locates active threads but also changes on every push. Recover
    // only explicit activity, using one timeline in place of the reviews list.
    for (const row of await list('issues/' + item.number + '/timeline?exclude=committed')) {
      if (row.event === 'reviewed') {
        found.push(candidate(item, row.user?.login, 'pull_request_review', row.id, row.submitted_at));
      } else if (transitions.has(row.event)) {
        found.push(candidate(item, row.actor?.login, row.event, row.created_at, row.created_at));
      }
    }
  }
  for (const [path, kind] of [['issues', 'issue_comment'], ['pulls', 'pull_request_review_comment']]) {
    for (const comment of await list(path + '/comments?' + query)) {
      if (Date.parse(comment.created_at) < since) continue;
      const n = Number((comment.issue_url || comment.pull_request_url)?.split('/').pop());
      if (!Number.isSafeInteger(n) || n < 1) continue;
      if (!items.has(n)) {
        if (--budget < 0) throw Error('Catch-up limit');
        items.set(n, await api('issues/' + n));
      }
      found.push(candidate(items.get(n), comment.user?.login, kind, comment.id, comment.created_at));
    }
  }
  return found.filter(x => x.at >= since && config.matches(x.login, x.title));
}

export function record(state, entries, through, observed = through) {
  // Previous checkpoints stored bare fingerprints. Give them one full overlap on upgrade.
  const seen = new Map(state.seen.map(row => typeof row === 'string' ? [row, observed] : row));
  const fresh = [];
  for (const x of entries) {
    if (seen.has(x.key)) continue;
    fresh.push(x);
    seen.set(x.key, Number.isFinite(x.at) ? Math.max(observed, x.at) : observed);
  }
  // Compare the entire gap before pruning. Only a successful scan moves the cursor.
  // Keep the inclusive boundary and one extra poll interval for late deliveries.
  state.since = Math.max(state.since, through);
  state.seen = Array.from(seen).filter(([, at]) => at >= state.since - pollDelay);
  return fresh;
}

// Only the managed installation can request a reload. A signal, a file edit or
// a stale marker cannot authorize one. Observe the directory across atomic renames.
function updates(log, reload) {
  const dir = join(homedir(), '.local/bin');
  const script = join(dir, 'watch-github.mjs');
  const marker = 'watch-github.mjs.reload';
  if (process.argv[1] !== script) return;
  if (typeof process.execve !== 'function') {
    log('In-place updates unavailable. The next normal launch will use the installed version.');
    return;
  }
  function owned(path, directory = false) {
    const stat = lstatSync(path);
    return stat.uid === process.getuid() && !(stat.mode & 0o022) &&
      (directory ? stat.isDirectory() : stat.isFile());
  }
  function version() {
    if (!owned(dir, true) || !owned(script)) throw Error('Unsafe installation');
    return digest(readFileSync(script));
  }
  function requested() {
    const path = join(dir, marker);
    if (!owned(path) || lstatSync(path).size !== 65) return;
    const next = readFileSync(path, 'utf8').trim();
    if (next !== running && next === version()) return next;
  }
  let running;
  try {
    running = version();
    const listener = watch(dir, { persistent: false }, (event, file) => {
      if (event !== 'rename' || file !== marker) return;
      try {
        const next = requested();
        if (next) reload(() => requested() === next);
      } catch { log('Ignored an unreadable update marker.'); }
    });
    listener.on('error', () => log('Update monitor failed. Continue watching GitHub until the next launch.'));
    return listener;
  } catch { log('Update monitor unavailable. Continue watching GitHub until the next launch.'); }
}

async function main(config) {
  process.umask(0o077);
  // One subscription per login and repository. Linux abstract sockets vanish on exit.
  const lock = createLock();
  await new Promise((resolve, reject) => {
    lock.once('error', reject);
    lock.listen('\0claude-watch-' + process.getuid() + '-' + digest(config.repo), resolve);
  });
  const dir = join(homedir(), '.local/state/claude-watches');
  const { state, save } = checkpoint(join(dir, 'github'), config);
  acknowledgeStart(dir, config.repo);
  const secret = randomBytes(32).toString('hex');
  const env = { ...process.env, GH_PROMPT_DISABLED: '1', GH_NO_UPDATE_NOTIFIER: '1',
    GH_NO_EXTENSION_UPDATE_NOTIFIER: '1' };
  delete env.GH_DEBUG;
  const api = async (path, ...flags) => {
    const { stdout } = await run('gh', ['api', 'repos/' + config.repo + '/' + path, ...flags],
      { timeout: 15000, maxBuffer: 8 * 1024 * 1024, env });
    return stdout ? JSON.parse(stdout) : null;
  };
  let child, owned, stopped = false, connected = false, epoch = 0, failures = 0;
  let retry, activationTimeout, pendingEvent, cleaning, monitor;
  let cancelled = false;
  function log(text) { console.error(config.repo + ': ' + text); }
  function accept(entries, through) {
    if (stopped) return;
    const fresh = record(state, entries, through, second());
    save();
    if (fresh.length) {
      const x = fresh[0];
      console.log('Woken: ' + config.repo + ' #' + x.number + ' ' + x.kind + ' by ' +
        clean(x.login) + ' ' + clean(x.title) + (fresh.length > 1 ? ' (+' + (fresh.length - 1) + ' more, check activity)' : ''));
      void finish(0);
    }
  }
  const recover = recovery(async () => {
    const through = second();
    const entries = await changes(config, state.since, api);
    accept(entries, through);
    if (!stopped && connected) log('Catch-up complete. Periodic polling off.');
  }, () => {
    if (!stopped) log('Catch-up incomplete since ' + new Date(state.since).toISOString() +
      '. Check activity directly. Checkpoint retained.');
  });

  const server = createServer((req, res) => {
    if (req.method !== 'POST' || req.url !== '/') return res.writeHead(404).end();
    const chunks = [];
    let bytes = 0;
    req.on('error', () => {});
    req.on('data', data => {
      bytes += data.length;
      if (bytes > 2 * 1024 * 1024) { req.destroy(); return; }
      chunks.push(data);
    });
    req.on('end', () => {
      res.writeHead(204).end();
      const event = delivery(config, req.headers['x-github-event'], Buffer.concat(chunks),
        req.headers['x-hub-signature-256'], secret);
      if (!event) return;
      // A delivery can race the initial activation query. Learn our hook ID before exiting.
      if (!owned) pendingEvent ??= event;
      else accept([event], state.since);
    });
  });
  server.requestTimeout = 15000;
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  const destination = 'http://127.0.0.1:' + server.address().port + '/';

  async function cleanup() {
    // Never claim a pre-existing registration, or infer ownership from an unsuccessful start.
    const id = owned;
    owned = undefined;
    if (id) {
      try { await api('hooks/' + id, '--method', 'DELETE'); }
      catch {
        // GitHub can remove the temporary hook as soon as the socket closes.
        try { if (!(await hooks()).some(hook => hook.id === id)) return; }
        catch { /* Confirmed neither deletion nor absence. */ }
        log('Could not confirm removal of this forwarder. Check before restarting.');
      }
    }
  }
  function terminate(proc) {
    if (proc?.pid && proc.exitCode === null && proc.signalCode === null) {
      try { process.kill(-proc.pid, 'SIGTERM'); } catch { /* already exited */ }
    }
  }
  async function finish(code, update) {
    if (stopped) return;
    stopped = true;
    monitor?.close();
    epoch++;
    recover.stop();
    clearTimeout(retry);
    clearTimeout(activationTimeout);
    server.close();
    if (update) log('Planned update. Reloading this task in place.');
    const closed = update && child ? new Promise(resolve => {
      const timer = setTimeout(() => resolve(false), 8000);
      child.once('close', () => { clearTimeout(timer); resolve(true); });
    }) : true;
    terminate(child);
    await (cleaning ?? cleanup());
    const ready = await closed;
    lock.close();
    if (update && !cancelled) {
      try {
        if (!ready || !update()) throw Error('Update interrupted');
        // Keep Claude's original background task, stdio and resource limits.
        process.execve(process.execPath, [process.execPath, process.argv[1], ...config.resume]);
      } catch {
        log('Update failed. Check the installation before rearming.');
        process.exit(1);
      }
    }
    process.exit(code);
  }
  for (const sig of ['SIGTERM', 'SIGINT', 'SIGHUP']) process.once(sig, () => {
    cancelled = true;
    log('Stop requested by ' + sig + '.');
    void finish(0);
  });
  function down() {
    if (connected) log('Forwarding interrupted. Fallback armed.');
    connected = false;
    recover.down();
  }
  function schedule() {
    if (stopped) return;
    const seconds = Math.min(300, 5 * 2 ** Math.min(failures++, 6));
    if (failures === 1) log('Forwarder unavailable. Retrying with backoff, polling every five minutes while offline.');
    retry = setTimeout(start, seconds * 1000);
  }
  const hooks = () => api('hooks?per_page=100', '--jq',
    '[.[] | select(.name == "cli") | {id,active}]');
  async function confirm(generation, proc) {
    // The CLI announces the WebSocket before GitHub activates the hook. Verify both.
    for (const wait of [400, 1200, 3000]) {
      await delay(wait);
      if (generation !== epoch || stopped) return;
      let current;
      try { current = await hooks(); } catch { continue; }
      if (generation !== epoch || stopped) return;
      if (current.length !== 1 || !Number.isSafeInteger(current[0].id)) continue;
      const hook = current[0];
      if (owned && owned !== hook.id) break;
      owned = hook.id;
      if (pendingEvent) {
        accept([pendingEvent], state.since);
        pendingEvent = undefined;
        if (stopped) return;
      }
      if (!hook.active) continue;
      clearTimeout(activationTimeout);
      connected = true;
      log('Webhook active. Checking the gap.');
      await recover.ready();
      return;
    }
    if (generation === epoch && !stopped) terminate(proc);
  }
  async function start() {
    if (stopped) return;
    try {
      if ((await hooks()).length) { schedule(); return; }
    } catch { schedule(); return; }
    if (stopped) return;
    const started = Date.now();
    const proc = spawn('gh', ['webhook', 'forward', '--repo=' + config.repo, '--events=' + events.join(','),
      '--url=' + destination, '--secret=' + secret], { env, detached: true, stdio: ['ignore', 'ignore', 'pipe'] });
    child = proc;
    activationTimeout = setTimeout(() => terminate(proc), 45000);
    createInterface({ input: proc.stderr }).on('line', line => {
      if (stopped || proc !== child) return;
      if (line.trim() === 'Forwarding Webhook events from GitHub...') {
        // A second banner means the extension reconnected without exiting.
        down();
        void confirm(++epoch, proc);
      } else if (line.includes('error forwarding event:')) {
        down();
        terminate(proc);
      }
    });
    const ended = async () => {
      if (proc !== child || stopped) return;
      child = undefined;
      epoch++;
      clearTimeout(activationTimeout);
      if (connected && Date.now() - started >= 600000) failures = 0;
      down();
      cleaning = cleanup();
      await cleaning;
      cleaning = undefined;
      if (stopped) return;
      if (pendingEvent) {
        accept([pendingEvent], state.since);
        pendingEvent = undefined;
      }
      schedule();
    };
    proc.once('error', ended);
    proc.once('close', ended);
  }
  monitor = updates(log, check => void finish(0, check));
  log('Starting webhook watcher.');
  await start();
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  let config;
  try { config = options(process.argv.slice(2)); }
  catch {
    console.error('Usage: watch-github.mjs --repo OWNER/REPO (--except LOGIN | --wake-on LOGIN) [--title TEXT] [--since ISO_TIME]');
    process.exit(2);
  }
  main(config).catch(() => {
    console.error('Could not start watcher. Check for a duplicate, private state directory or unsupported runtime.');
    process.exit(1);
  });
}
