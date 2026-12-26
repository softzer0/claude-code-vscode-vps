"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const { aliasFor, registration, wake, watch } = require("./extension");
const config = { remoteHome: "/home/test", worker: "/worker", python: "/bin/python" };
const dir = "/home/test/.local/state/claude-checks";
const job = { id: "abcdef1234567890", status: "queued", route: "windows" };
const uri = {
  scheme: "vscode-remote", authority: "ssh-remote+dev", path: "/home/test/work",
  with(patch) { return { ...this, ...patch }; }
};
const ticket = uri.with({ path: dir + "/" + job.id + ".json" });

function fixture() {
  const state = { calls: [], stats: 0, record: job, meta: { size: 512, type: 1 }, config };
  const disposable = () => ({ dispose() {} });
  const api = {
    FileType: { File: 1 }, env: { remoteName: "ssh-remote" },
    RelativePattern: class { constructor(base, pattern) { this.base = base; this.pattern = pattern; } },
    workspace: {
      workspaceFolders: [{ uri }], isTrusted: true,
      fs: {
        async stat() { state.stats++; return state.meta; },
        async readFile() { return Buffer.from(JSON.stringify(state.record)); }
      },
      onDidChangeWorkspaceFolders: disposable, onDidGrantWorkspaceTrust: disposable,
      createFileSystemWatcher(pattern, create, change, remove) {
        assert.equal(pattern.base.path, dir);
        assert.equal(pattern.base.authority, uri.authority);
        assert.equal(pattern.pattern, "*.json");
        assert.deepEqual([create, change, remove], [false, false, true]);
        return {
          dispose: disposable().dispose,
          onDidCreate(fn) { state.create = fn; },
          onDidChange(fn) { state.change = fn; }
        };
      }
    }
  };
  state.api = api;
  state.start = async (platform = "win32") => {
    const watcher = watch(api, () => {}, {
      platform, lookup: async alias => alias === "dev" && state.config,
      launch: async (...args) => { state.calls.push(args); return "running"; }
    });
    await watcher.ready;
    state.stop = () => watcher.dispose();
  };
  return state;
}

test("local folders, other transports and untrusted windows never register a watcher", async () => {
  for (const change of [
    s => s.api.workspace.isTrusted = false,
    s => s.api.env.remoteName = "tunnel",
    s => s.api.workspace.workspaceFolders[0].uri = uri.with({ scheme: "file" }),
    s => s.config = undefined
  ]) {
    const s = fixture();
    change(s);
    await s.start();
    assert.equal(s.create, undefined);
    s.stop();
  }
});

test("SSH aliases with optional host encoding, no user or port override", () => {
  const encoded = data => uri.with({ authority: "ssh-remote+" + Buffer.from(JSON.stringify(data)).toString("hex") });
  assert.equal(aliasFor(uri), "dev");
  assert.equal(aliasFor(encoded({ hostName: "dev" })), "dev");
  assert.equal(aliasFor(encoded({ hostName: "dev", user: "someone" })), undefined);
  assert.equal(aliasFor(uri.with({ authority: "ssh-remote+../dev" })), undefined);
});

test("only a queued off-host check is delivered, without its data", async () => {
  for (const platform of ["win32", "linux"]) {
    const s = fixture();
    await s.start(platform);
    for (const bad of [{ authority: "ssh-remote+other" }, { scheme: "file" },
      { path: dir + "/other.json" }, { path: dir + "/sub/" + job.id + ".json" }]) {
      await s.create(ticket.with(bad));
    }
    assert.equal(s.stats, 0);
    for (const record of [{ ...job, id: "other" }, { ...job, route: "vps" }, { ...job, status: "running" }]) {
      s.record = record;
      await s.create(ticket);
    }
    s.record = { ...job, command: "untrusted input" };
    s.meta.type = 65;
    await s.create(ticket);
    s.meta.type = 1;
    s.meta.size = 100000;
    await s.change(ticket);
    assert.equal(s.calls.length, 0);
    s.meta.size = 512;
    await Promise.all([s.create(ticket), s.change(ticket)]);
    assert.deepEqual(s.calls, [[platform, config]]);
    s.config = undefined;
    await s.change(ticket);
    assert.equal(s.calls.length, 1);
    s.stop();
  }
});

test("revoking trust or closing a window while reading prevents a wake", async () => {
  for (const close of [true, false]) {
    const s = fixture();
    await s.start();
    const delivery = s.create(ticket);
    if (close) s.stop();
    else s.api.workspace.isTrusted = false;
    await delivery;
    assert.equal(s.calls.length, 0);
  }
});

test("Windows issues only the fixed wake request", async () => {
  const result = await wake("win32", config, async (command, args, options) => {
    assert.equal(command, config.python);
    assert.deepEqual(args, ["-I", "-B", "-S", path.join(config.worker, "local_slots.py"), "wake"]);
    assert.equal(options.shell, undefined);
    return { stdout: "running\n" };
  });
  assert.equal(result, "running");
});

test("Linux starts only a failed enabled worker", async () => {
  for (const [state, enabled] of [["active", true], ["failed", false], ["failed", true],
    ["inactive", true], ["activating", true], ["deactivating", true]]) {
    let starts = 0;
    await wake("linux", config, async (command, args) => {
      assert.equal(command, "/usr/bin/systemctl");
      assert.equal(args[0], "--user");
      if (args[1] === "start") {
        assert.deepEqual(args.slice(2), ["--no-block", "claude-check-worker.service"]);
        starts++;
      }
      return { stdout: "ActiveState=" + state + "\nUnitFileState=" + (enabled ? "enabled" : "disabled") + "\n" };
    });
    assert.equal(starts, Number(state === "failed" && enabled));
  }
});

test("local enrollment and current worker registration are both required", async () => {
  const home = await fs.mkdtemp(path.join(os.tmpdir(), "test-wake-"));
  try {
    const base = path.join(home, ".local/share/claude-worker");
    const data = { ...config, worker: base, python: process.execPath, hosts: { dev: config.remoteHome } };
    await fs.mkdir(base, { recursive: true });
    await fs.writeFile(path.join(base, "ssh-wake.json"), JSON.stringify(data));
    for (const platform of ["win32", "linux"]) {
      const win = platform === "win32";
      const file = path.join(base, win ? "hosts.json" : "projects.json");
      await fs.writeFile(file, JSON.stringify(win ? { hosts: ["dev"] } : { app: { workerHosts: ["dev"] } }));
      assert.equal((await registration("dev", platform, home)).worker, base);
      assert.equal(await registration("other", platform, home), undefined);
      await fs.writeFile(file, "{}");
      assert.equal(await registration("dev", platform, home), undefined);
    }
  } finally { await fs.rm(home, { recursive: true, force: true }); }
});
