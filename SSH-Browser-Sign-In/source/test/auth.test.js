"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { claim, signedOut, customAuth } = require("../src/auth");
const home = path.resolve("/home/demo");
const guest = { loggedIn: false, authMethod: "none", apiProvider: "firstParty",
                configDirectory: path.join(home, ".claude") };
const exit = (status, code = 1) => async (exe, args, opts) => {
  assert.equal(exe, "/trusted/claude");
  assert.deepEqual(args, ["auth","status"]);
  assert.equal(opts.cwd, home);
  assert.equal(opts.env.ANTHROPIC_API_KEY, undefined);
  throw Object.assign(new Error("status"), { code, stdout: JSON.stringify(status) });
};

test("only a confirmed signed-out subscription context starts login", async () => {
  assert.equal(await signedOut("/trusted/claude", home, exit(guest)), true);
  for (const changes of [{ loggedIn:true },{ authMethod:"api_key" },{ apiProvider:"bedrock" },
                         { configDirectory:"/another" },{ loggedIn:undefined }]) {
    assert.equal(await signedOut("/trusted/claude", home, exit({ ...guest, ...changes })), false);
  }
});

test("existing login, timeouts and unexpected CLI output leave the account alone", async () => {
  assert.equal(await signedOut("/trusted/claude", home, async () => ({ stdout: "{}" })), false);
  for (const probe of [exit(guest, 2), exit(guest, "ETIMEDOUT"),
                        async () => { throw { code: 1, stdout: "no status" }; }]) {
    assert.equal(await signedOut("/trusted/claude", home, probe), false);
  }
});

test("external authentication settings suppress automatic login", () => {
  assert.equal(customAuth({}), false);
  assert.equal(customAuth({ CLAUDE_CODE_USE_VERTEX:"1" }), true);
  assert.equal(customAuth({}, [{name:"ANTHROPIC_API_KEY"}]), true);
  assert.equal(customAuth({}, [{name:"CLAUDE_CODE_OAUTH_TOKEN"}]), true);
  assert.equal(customAuth({}, [{name:"EDITOR"}]), false);
});

test("one sign-in per Linux user across windows, released for a later session",
  {skip:process.platform !== "linux"}, async () => {
    const key = "test-" + process.pid;
    const close = await claim(key);
    assert.ok(close);
    assert.equal(await claim(key), null);
    close();
    const again = await claim(key);
    assert.ok(again);
    again();
  });

test("each trusted SSH startup checks once and opens a tab only for a signed-out user", async () => {
  const source = require("node:fs").readFileSync(path.join(__dirname, "../src/extension.js"), "utf8");
  async function openWindow({ out, enabled = true, remote = "ssh-remote" }) {
    const events = [];
    const registry = {};
    const noop = () => {};
    let installed = false;
    const values = {autoLogin:enabled, enableRemoteProxy:true, dataStorage:"workspace"};
    const vscode = {
      env: {remoteName:remote}, ExtensionKind:{Workspace:2},
      workspace: {isTrusted:false, getConfiguration:() => ({get:(k,d) => values[k] ?? d}),
        onDidChangeConfiguration:noop, onDidGrantWorkspaceTrust:fn => {registry.trust=fn;}},
      extensions: {getExtension:() => installed && {extensionKind:2,extensionPath:"/example"},
        onDidChange:fn => {registry.extension=fn;}},
      window: {onDidCloseTerminal:noop},
      commands: {registerCommand:noop, getCommands:async () => ["workbench.action.browser.open"],
        executeCommand:async (cmd,url) => {events.push([cmd,url]);}},
    };
    const deps = {
      vscode, "node:path":path.posix, "node:fs/promises":{access:async()=>{},constants:{X_OK:1}},
      "./auth": {customAuth,claim:async()=>noop,signedOut:async()=>{events.push("status");return out;}},
      "./session": {permitted:require("../src/session").permitted,
        start:async()=>({url:"http://127.0.0.1/example",stop:async()=>{}})},
    };
    const mod = {};
    require("node:vm").runInNewContext(source, {module:mod,process:{platform:"linux",env:{}},
      require:id=>deps[id] ?? require(id)});
    mod.exports.activate({subscriptions:[]});
    installed=true;
    registry.extension();
    assert.deepEqual(events,[]);
    vscode.workspace.isTrusted=true;
    registry.trust();
    registry.extension();
    await new Promise(resolve=>setImmediate(resolve));
    await mod.exports.deactivate();
    return events;
  }
  assert.deepEqual(await openWindow({out:true}),["status",["workbench.action.browser.open","http://127.0.0.1/example"]]);
  assert.deepEqual(await openWindow({out:false}),["status"]);
  assert.deepEqual(await openWindow({out:true,enabled:false}),[]);
  assert.deepEqual(await openWindow({out:true,remote:"wsl"}),[]);
});
