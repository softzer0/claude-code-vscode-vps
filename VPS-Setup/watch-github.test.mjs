import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash, createHmac } from 'node:crypto';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { setTimeout as wait } from 'node:timers/promises';
import { acknowledgeStart, options, recovery, record, changes, delivery } from './watch-github.mjs';

const args = ['--repo', 'demo/project', '--wake-on', 'Alice', '--title', 'fix'];
const cfg = options(args);
const now = '2026-05-03T10:03:00Z';
const issue = { id: 456, number: 3, title: 'fix it', user: { login: 'bob' },
  created_at: '2020-01-01T10:00:00Z', updated_at: now };

test('only the expected session, start time and repository can acknowledge admission', t => {
  const dir = mkdtempSync(join(tmpdir(), 'watcher-start-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const target = createHash('sha256').update(cfg.repo).digest('hex').slice(0, 32);
  const pid = process.pid + 10;
  for (const [id, parent] of [[process.pid, pid], [pid, 1]]) {
    const path = join(dir, String(id));
    mkdirSync(path);
    writeFileSync(join(path, 'stat'), id + ' (test) S ' + parent + ' ' + '0 '.repeat(17) + '999 0');
  }
  const nonce = 'a'.repeat(32);
  const reserve = start => writeFileSync(join(dir, 'starting.json'),
    JSON.stringify([[pid + '-' + start, target, 0, null, nonce]]));
  reserve(998);
  assert.equal(acknowledgeStart(dir, cfg.repo, dir), false);
  reserve(999);
  assert.equal(acknowledgeStart(dir, 'demo/other', dir), false);
  assert.equal(acknowledgeStart(dir, cfg.repo, dir), true);
  assert.equal(readFileSync(join(dir, 'started-' + target), 'utf8'), nonce);
});

function timer() {
  let seq = 0;
  const jobs = new Map();
  return {
    setTimeout(fn, duration) { assert.equal(duration, 300000); jobs.set(++seq, fn); return seq; },
    clearTimeout(id) { jobs.delete(id); },
    size: () => jobs.size,
    async tick() {
      for (const [id, fn] of [...jobs]) { jobs.delete(id); await fn(); }
    }
  };
}

test('poll only offline, one catch-up per connection, no timer when healthy', async () => {
  const clock = timer();
  let scans = 0;
  const watch = recovery(() => scans++, assert.fail, clock);
  await watch.ready();
  await watch.ready();
  assert.equal(clock.size(), 0);
  for (let i = 0; i < 100; i++) await clock.tick();
  assert.equal(scans, 1);
  watch.down();
  watch.down();
  assert.equal(clock.size(), 1);
  await clock.tick();
  await clock.tick();
  assert.equal(scans, 3);
  await watch.ready();
  assert.equal(scans, 4);
  assert.equal(clock.size(), 0);
  watch.down();
  watch.stop();
  await clock.tick();
  assert.equal(scans, 4);
});

test('recovery during a pending poll serializes reads and cancels rearming', async () => {
  const clock = timer();
  let calls = 0, release;
  const slow = new Promise(resolve => { release = resolve; });
  const watch = recovery(() => { if (++calls === 1) return slow; }, assert.fail, clock);
  const tick = clock.tick();
  await Promise.resolve();
  const caught = watch.ready();
  assert.equal(calls, 1);
  release();
  await Promise.all([tick, caught]);
  assert.equal(calls, 2);
  assert.equal(clock.size(), 0);
});

test('failed offline query is retried, healthy catch-up failure starts no poll', async () => {
  const clock = timer();
  let failures = 0;
  const watch = recovery(async () => { throw Error('unavailable'); }, () => failures++, clock);
  await clock.tick();
  assert.equal(clock.size(), 1);
  await watch.ready();
  assert.equal(failures, 2);
  assert.equal(clock.size(), 0);
});

test('filters and signatures apply to live events, cursor and dedup survive a restart', async () => {
  const msg = { action: 'created', sender: { login: 'alice' }, repository: { full_name: 'Demo/Project' },
    issue, comment: { id: 1, created_at: now } };
  const raw = Buffer.from(JSON.stringify(msg));
  const mac = 'sha256=' + createHmac('sha256', 'test').update(raw).digest('hex');
  const event = delivery(cfg, 'issue_comment', raw, mac, 'test');
  assert.equal(event.number, 3);
  assert.equal(delivery(cfg, 'issue_comment', raw, mac, 'wrong'), undefined);
  assert.equal(delivery({ ...cfg, repo: 'x/y' }, 'issue_comment', raw, mac, 'test'), undefined);
  assert.equal(cfg.matches('alice', 'mismatch'), false);
  assert.equal(cfg.matches('other', 'fix'), false);
  const other = options(['--repo', cfg.repo, '--except', 'alice']);
  assert.equal(other.matches('alice', ''), false);
  assert.equal(other.matches('bot[bot]', ''), false);
  assert.equal(other.matches('bob', ''), true);
  assert.throws(() => options(['--repo', '../x', '--except', 'foo']));
  assert.throws(() => options([...args, '--except', 'foo']));
  const saved = { since: Date.parse(now), seen: [] };
  assert.equal(record(saved, [event], saved.since).length, 1);
  const found = await changes(cfg, saved.since, async path => {
    if (path.startsWith('issues?')) return [{ ...issue, user: msg.sender, pull_request: {} }];
    if (path.startsWith('issues/comments?')) return [{ ...msg.comment, issue_url: 'issues/3', user: msg.sender }];
    return [];
  });
  assert.equal(found.length, 2);
  assert.deepEqual(record(JSON.parse(JSON.stringify(saved)), found, saved.since + 1000), []);
});

test('bounded catch-up finds old threads on later pages, reviews and inline comments', async () => {
  const results = await changes(cfg, Date.parse(now), async path => {
    if (path.startsWith('issues?')) {
      assert.match(path, /since=/);
      return path.endsWith('page=1') ? Array(100).fill(issue) : [{ ...issue, pull_request: {} }];
    }
    if (path.startsWith('pulls/comments?')) return [{ id: 37, user: { login: 'alice' },
      created_at: now, pull_request_url: 'pulls/3' }];
    if (path.startsWith('pulls/3/reviews?')) return [{ id: 38, user: { login: 'alice' }, submitted_at: now }];
    return [];
  });
  assert.deepEqual(results.map(x => x.kind), ['pull_request_review', 'pull_request_review_comment']);
  await assert.rejects(changes(cfg, Date.parse(now), async () => Array(100).fill(issue)), /limit/);
});

// Exercise the real subprocess, state, activation and local listener with no GitHub credentials.
test('Linux CLI checks activation, reconnects, receives signed deliveries and cleans up', {
  skip: process.platform !== 'linux', timeout: 30000,
}, async t => {
  const home = mkdtempSync(join(tmpdir(), 'watcher-test-'));
  const fake = join(home, 'gh');
  const trace = join(home, 'trace');
  const read = () => existsSync(trace) ? readFileSync(trace, 'utf8') : '';
  writeFileSync(fake, '#!/usr/bin/env node\n' + String.raw`
const fs = require('node:fs');
const crypto = require('node:crypto');
const [cmd, route, ...flags] = process.argv.slice(2);
const log = msg => fs.appendFileSync('trace', msg + '\n');
if (cmd === 'api') {
  if (flags.includes('DELETE')) {
    log('deleted ' + route);
    fs.unlinkSync('active');
    process.exit(1); // GitHub has already removed this hook when we confirm absence.
  }
  else if (route.includes('/hooks?')) {
    const state = fs.existsSync('active') ? fs.readFileSync('active', 'utf8') : '';
    log('hooks ' + state);
    console.log(JSON.stringify(state ? [{ id: 321, active: state === 'yes' }] : []));
  } else {
    if (fs.readFileSync('active','utf8') !== 'yes') log('early');
    log('read ' + route.split('?')[0]);
    console.log('[]');
  }
} else {
  const flag = k => flags.find(s => s.startsWith('--' + k + '=')).slice(k.length + 3);
  const banner = () => console.error('Forwarding Webhook events from GitHub...');
  fs.writeFileSync('active', 'no');
  banner();
  const timer = setInterval(async () => {
    if (fs.existsSync('disconnect')) {
      fs.unlinkSync('disconnect');
      process.exit(1);
    }
    if (fs.existsSync('reconnect')) {
      fs.unlinkSync('reconnect');
      banner();
    }
    if (!fs.existsSync('send')) return;
    clearInterval(timer);
    const raw = JSON.stringify({ repository: { full_name: 'demo/project' }, action: 'created',
      sender: { login: 'Alice' }, issue: { number: 88, title: 'fix a bug' }, comment: { id: 919 } });
    const signature = crypto.createHmac('sha256', flag('secret')).update(raw).digest('hex');
    await fetch(flag('url'), { method: 'POST', body: raw, headers: { 'x-github-event': 'issue_comment',
      'x-hub-signature-256': 'sha256=' + signature } });
  }, 40);
}
`, { mode: 0o700 });
  const cmd = fileURLToPath(new URL('./watch-github.mjs', import.meta.url));
  const p = spawn(process.execPath, [cmd, ...args], {
    cwd: home, env: { HOME: home, PATH: home + ':' + process.env.PATH },
  });
  let output = '';
  for (const input of [p.stdout, p.stderr]) input.on('data', data => { output += data; });
  t.after(() => { if (p.exitCode === null) p.kill(); rmSync(home, { recursive: true, force: true }); });
  const done = once(p, 'close');
  const until = async condition => {
    for (let tries = 0; tries < 130; tries++) {
      if (condition()) return;
      if (p.exitCode !== null) break;
      await wait(60);
    }
    assert.fail(output + read());
  };
  await until(() => read().includes('hooks no'));
  assert.doesNotMatch(read(), /read /);
  writeFileSync(join(home, 'active'), 'yes');
  await until(() => output.includes('Catch-up complete'));
  writeFileSync(join(home, 'reconnect'), 'yes');
  await until(() => output.split('Catch-up complete').length === 3);
  assert.equal(read().match(/read /g)?.length, 6);
  writeFileSync(join(home, 'disconnect'), 'yes');
  await until(() => read().includes('deleted '));
  await until(() => read().split('hooks no').length === 3);
  writeFileSync(join(home, 'active'), 'yes');
  await until(() => output.split('Catch-up complete').length === 4);
  assert.equal(read().match(/read /g)?.length, 9);
  assert.doesNotMatch(read(), /early/);
  writeFileSync(join(home, 'send'), 'yes');
  assert.deepEqual(await done, [0, null]);
  assert.match(output, /#88 issue_comment by Alice/);
  assert.match(read(), /deleted repos\/demo\/project\/hooks\/321/);
  assert.equal(read().match(/deleted /g)?.length, 2);
  assert.doesNotMatch(output, /secret|sha256=|Could not confirm removal/);
});
