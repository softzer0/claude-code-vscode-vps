"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { execFile } = require("node:child_process");
const { promisify } = require("node:util");
const { validLink, permitted, invocation, start, sample } = require("../src/session");
const safe =
  "https://claude.ai/oauth/authorize?client_id=mock&response_type=code&state=mock&code_challenge=test&code_challenge_method=S256&redirect_uri=http%3A%2F%2Flocalhost%2Fcallback";
test("only expected OAuth request origins and paths", () => {
  assert.ok(validLink(safe));
  assert.ok(validLink(safe.replace("claude.ai/oauth", "claude.com/cai/oauth")));
  for (const v of [
    safe.replace("S256", "plain"),
    safe.replace("claude.ai/oauth", "claude.com/oauth"),
    safe + "&client_id=duplicate",
    sample,
    safe.replace("https", "http"),
    safe.replace("claude.ai", "claude.ai.bad.test"),
    safe.replace("claude.ai", "foo@claude.ai"),
    safe.replace("claude.ai", "claude.ai:8080"),
    safe.replace("authorize", "callback"),
    safe + "#secret",
    safe + "\n",
    safe.replace("response_type", "x"),
  ])
    assert.equal(validLink(v), false);
});
test("requires SSH, Linux, trust and remote proxy storage", () => {
  const s = {
    trusted: true,
    remote: "ssh-remote",
    platform: "linux",
    proxy: true,
    storage: "workspace",
  };
  assert.ok(permitted(s));
  for (const x of [
    { trusted: false },
    { remote: undefined },
    { remote: "wsl" },
    { platform: "win32" },
    { proxy: false },
    { storage: "global" },
    { storage: "unknown" },
  ])
    assert.equal(permitted({ ...s, ...x }), false);
});
test("browser and CLI get an isolated environment and no shell", () => {
  const a = invocation({
    home: "/home/u",
    user: "u",
    cli: "/trusted/claude",
    node: "/node/bin/node",
    dir: "/private",
    socket: "/private/s",
  });
  assert.equal(a.shellPath, "/usr/bin/env");
  assert.equal(a.shellArgs[0], "-i");
  assert.ok(a.shellArgs.includes("BROWSER=/private/xdg-open"));
  assert.deepEqual(a.shellArgs.slice(-4), ["/trusted/claude", "auth", "login", "--claudeai"]);
  assert.doesNotMatch(a.shellArgs.join(" "), /VSCODE_IPC|DISPLAY|DBUS|TOKEN|openExternal/);
});
const linux = { skip: process.platform !== "linux" };
async function send({ dir, socket }, link) {
  const x = invocation({
    dir,
    socket,
    cli: "stub",
    home: "/tmp",
    user: "test",
    node: process.execPath,
  });
  return promisify(execFile)(x.shellPath, [
    ...x.shellArgs.slice(0, -4),
    path.join(dir, "xdg-open"),
    link,
  ]);
}
test(
  "one-time handoff, no access from wrong paths, no redirects followed in tests",
  linux,
  async (t) => {
    let count = 0;
    const sess = await start({
      test: false,
      allowed: () => true,
      launch: (p) => {
        count++;
        return send(p, safe);
      },
      onEnd: () => {},
    });
    t.after(sess.stop);
    assert.equal((await fetch(sess.url + "x")).status, 404);
    assert.equal(count, 0);
    const res = await fetch(sess.url, { redirect: "manual" });
    assert.equal(res.status, 303);
    assert.equal(res.headers.get("location"), safe);
    assert.equal(res.headers.get("referrer-policy"), "no-referrer");
    assert.equal(count, 1);
    await assert.rejects(fetch(sess.url));
  },
);
test("invalid link or lost proxy stops the handoff", linux, async (t) => {
  for (const url of [sample, safe]) {
    let allowed = true;
    const sess = await start({
      test: false,
      allowed: () => allowed,
      launch: (p) => {
        allowed = url !== safe;
        return send(p, url);
      },
      onEnd: () => {},
    });
    t.after(sess.stop);
    const res = await fetch(sess.url, { redirect: "manual" });
    assert.equal(res.status, 503);
    assert.equal(res.headers.get("location"), null);
  }
});
test("no reachable tab means no CLI and automatic timeout", linux, async () => {
  let runs = 0,
    resolve;
  const ended = new Promise((r) => {
    resolve = r;
  });
  await start({
    test: false,
    allowed: () => true,
    timeout: 40,
    launch: () => runs++,
    onEnd: resolve,
  });
  assert.equal(await ended, false);
  assert.equal(runs, 0);
});
test("diagnostic runs a real helper without accessing an external page", linux, async (t) => {
  const sess = await start({
    test: true,
    allowed: () => true,
    launch: (p) => send(p, sample),
    onEnd: () => {},
  });
  t.after(sess.stop);
  const res = await fetch(sess.url, { redirect: "manual" });
  assert.equal(res.status, 200);
  assert.match(await res.text(), /SSH browser test passed/);
});
