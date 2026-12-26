"use strict";
const fs = require("node:fs/promises");
const path = require("node:path");
const os = require("node:os");
const execFile = require("node:util").promisify(require("node:child_process").execFile);

const unit = "claude-check-worker.service";
const safeAlias = /^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,80}$/;
const safeHome = /^\/(?:[A-Za-z0-9_-][A-Za-z0-9_.-]*\/)*[A-Za-z0-9_-][A-Za-z0-9_.-]*$/;

function aliasFor(uri) {
  if (uri?.scheme !== "vscode-remote" || !uri.authority.startsWith("ssh-remote+")) return;
  let key = uri.authority.slice("ssh-remote+".length);
  // Some Remote SSH versions encode a host object. Do not accept overrides
  // such as a different port or user for an otherwise registered alias.
  if (/^7b(?:[a-f0-9]{2})+7d$/i.test(key) && key.length <= 512) {
    try {
      const data = JSON.parse(Buffer.from(key, "hex").toString("utf8"));
      if (Object.keys(data).length !== 1 || typeof data.hostName !== "string") return;
      key = data.hostName;
    } catch { return; }
  }
  if (safeAlias.test(key) && key !== "local") return key;
}

async function json(file) {
  return JSON.parse(await fs.readFile(file, "utf8"));
}

async function registration(alias, platform, home) {
  const base = path.join(home, ".local", "share", "claude-worker");
  const config = await json(path.join(base, "ssh-wake.json"));
  const remoteHome = Object.hasOwn(config.hosts, alias) && config.hosts[alias];
  if (typeof remoteHome !== "string" || !safeHome.test(remoteHome)) return;
  if (platform === "win32") {
    if (!path.isAbsolute(config.worker) || !path.isAbsolute(config.python)) return;
    const { hosts } = await json(path.join(config.worker, "hosts.json"));
    if (Array.isArray(hosts) && hosts.includes(alias)) {
      return { remoteHome, worker: config.worker, python: config.python };
    }
  } else if (platform === "linux") {
    const projects = await json(path.join(base, "projects.json"));
    if (Object.values(projects).some(p => Array.isArray(p.workerHosts) && p.workerHosts.includes(alias))) {
      return { remoteHome, worker: base };
    }
  }
}

// All executable paths and arguments come from the local installation.
// Never forward remote filenames, queue data or workspace settings.
async function wake(platform, config, run = execFile) {
  const opts = { cwd: config.worker, windowsHide: true, timeout: 60000, maxBuffer: 16384 };
  if (platform === "win32") {
    const args = ["-I", "-B", "-S", path.join(config.worker, "local_slots.py"), "wake"];
    return (await run(config.python, args, opts)).stdout.trim();
  }
  if (platform !== "linux") return;
  const ctl = "/usr/bin/systemctl";
  const { stdout } = await run(ctl, ["--user", "show", unit, "-p", "ActiveState", "-p", "UnitFileState"], opts);
  const state = new Set(stdout.trim().split(/\r?\n/));
  // systemd already retries crashes. Never undo a deliberate stop or disable.
  if (state.has("ActiveState=failed") && state.has("UnitFileState=enabled")) {
    await run(ctl, ["--user", "start", "--no-block", unit], opts);
    return "started";
  }
}

function watch(vscode, report, options = {}) {
  const platform = options.platform ?? process.platform;
  const home = options.home ?? os.homedir();
  const lookup = options.lookup ?? registration;
  const launch = options.launch ?? wake;
  let watcher, generation = 0, busy = false, retryAfter = 0;
  const allowed = () => vscode.workspace.isTrusted && vscode.env.remoteName === "ssh-remote"
    && (platform === "win32" || platform === "linux");

  async function attach() {
    const version = ++generation;
    watcher?.dispose();
    watcher = undefined;
    if (!allowed()) return;
    const root = vscode.workspace.workspaceFolders?.[0]?.uri;
    const alias = aliasFor(root);
    if (!alias) return;
    let config;
    try { config = await lookup(alias, platform, home); }
    catch (err) {
      if (err.code !== "ENOENT") report("Cannot load the local worker registration.");
      return;
    }
    if (!config || version !== generation || !allowed()) return;
    const dir = root.with({ path: config.remoteHome + "/.local/state/claude-checks", query: "", fragment: "" });
    const pending = new Set();
    async function signal(uri) {
      if (version !== generation || !allowed() || uri.scheme !== dir.scheme ||
          uri.authority !== dir.authority || path.posix.dirname(uri.path) !== dir.path) return;
      const file = path.posix.basename(uri.path);
      if (!/^[a-f0-9]{16}\.json$/.test(file) || uri.query || uri.fragment ||
          pending.has(file) || pending.size >= 32 || busy || Date.now() < retryAfter) return;
      pending.add(file);
      try {
        const meta = await vscode.workspace.fs.stat(uri);
        if (meta.type !== vscode.FileType.File || meta.size > 16384) return;
        const bytes = await vscode.workspace.fs.readFile(uri);
        if (bytes.length > 16384) return;
        const job = JSON.parse(Buffer.from(bytes).toString("utf8"));
        if (job?.id + ".json" !== file || job.status !== "queued" || job.route !== "windows") return;
        // Recheck enrollment at delivery time. The SSH workspace cannot
        // register its own alias, including after a window was left open.
        const current = await lookup(alias, platform, home);
        if (!current || current.remoteHome !== config.remoteHome || version !== generation ||
            !allowed() || busy || Date.now() < retryAfter) return;
        busy = true;
        try {
          const result = await launch(platform, current);
          if (result === "started") report("Requested listener recovery.");
          if (result === "stopped") report("Worker deliberately stopped. No restart requested.");
        } catch {
          retryAfter = Date.now() + 60000;
          report("Could not verify or start the local listener. Check worker status.");
        } finally { busy = false; }
      } catch (err) {
        // An atomic replacement can disappear between the event and stat.
        if (!["FileNotFound", "ENOENT"].includes(err.code)) report("Could not read a queue notification.");
      } finally { pending.delete(file); }
    }
    watcher = vscode.workspace.createFileSystemWatcher(new vscode.RelativePattern(dir, "*.json"), false, false, true);
    watcher.onDidCreate(signal);
    watcher.onDidChange(signal);
    report("Watching the registered SSH queue.");
  }

  const refresh = () => attach().catch(() => report("Cannot watch the remote queue."));
  const folders = vscode.workspace.onDidChangeWorkspaceFolders(refresh);
  const trust = vscode.workspace.onDidGrantWorkspaceTrust(refresh);
  return {
    ready: refresh(),
    dispose() { generation++; watcher?.dispose(); folders.dispose(); trust.dispose(); }
  };
}

function activate(context) {
  const vscode = require("vscode");
  if (vscode.env.remoteName !== "ssh-remote" || context.extension.extensionKind !== vscode.ExtensionKind.UI) return;
  const out = vscode.window.createOutputChannel("SSH Queue Wake", { log: true });
  context.subscriptions.push(out, watch(vscode, message => out.info(message)));
}
module.exports = { activate, aliasFor, registration, wake, watch };
