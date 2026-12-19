"use strict";
const vscode = require("vscode");
const path = require("node:path");
const os = require("node:os");
const fs = require("node:fs/promises");
const { execFile } = require("node:child_process");
const { promisify } = require("node:util");
const { permitted, invocation, start, sample } = require("./session");
const browser = "workbench.action.browser.open";
let pending,
  terminal,
  busy = false;

function allowed() {
  const config = vscode.workspace.getConfiguration("workbench.browser");
  return permitted({
    trusted: vscode.workspace.isTrusted,
    remote: vscode.env.remoteName,
    platform: process.platform,
    proxy: config.get("enableRemoteProxy"),
    storage: config.get("dataStorage", "default"),
  });
}
async function run(test) {
  const ui = vscode.window;
  if (busy || pending || terminal)
    return ui.showInformationMessage("Finish or close the existing SSH browser sign-in first.");
  busy = true;
  try {
    if (!allowed() || !(await vscode.commands.getCommands(true)).includes(browser)) {
      return ui.showErrorMessage(
        "Use a trusted Linux Remote SSH window with remote browser proxying enabled and workspace or default browser storage.",
      );
    }
    let cli;
    if (!test) {
      const ext = vscode.extensions.getExtension("anthropic.claude-code");
      if (
        ext?.extensionKind !== vscode.ExtensionKind.Workspace ||
        !path.isAbsolute(ext.extensionPath)
      )
        return ui.showErrorMessage(
          "Install and enable the official Claude Code extension on this SSH host.",
        );
      cli = path.join(ext.extensionPath, "resources", "native-binary", "claude");
      try {
        await fs.access(cli, fs.constants.X_OK);
      } catch {
        return ui.showErrorMessage(
          "The remote Claude Code extension has no supported executable. Check its installation.",
        );
      }
      const yes = await ui.showInformationMessage(
        "Start Claude Code sign-in on this SSH host?",
        {
          modal: true,
          detail:
            "Check the SSH host in the status bar. Claude Code will save the login for the remote Linux user " +
            os.userInfo().username +
            " and can replace that user’s existing login. Use only an account you control. Other sessions under this user share that login.",
        },
        "Start sign-in",
      );
      if (yes !== "Start sign-in") return;
    }
    const session = await start({
      test,
      allowed,
      async launch({ dir, socket }) {
        if (!allowed()) throw Error();
        const args = invocation({
          home: os.homedir(),
          user: os.userInfo().username,
          cli: cli || "/bin/false",
          node: process.execPath,
          dir,
          socket,
        });
        if (test) {
          // Exercise the same isolated environment and executable as sign-in.
          const opener = args.shellArgs.find((a) => a.startsWith("BROWSER=")).slice(8);
          await promisify(execFile)(
            args.shellPath,
            [...args.shellArgs.slice(0, -4), opener, sample],
            { timeout: 5000 },
          );
          return;
        }
        terminal = ui.createTerminal({
          ...args,
          name: "Claude Code SSH sign-in",
          isTransient: true,
          strictEnv: true,
          env: {},
          cwd: os.homedir(),
        });
        terminal.show(true);
      },
      onEnd(ok) {
        pending = undefined;
        if (!ok) {
          terminal?.dispose();
          void ui.showWarningMessage(
            "SSH browser handoff stopped. No Windows browser fallback was requested. Test the remote browser and check your CLI version.",
          );
        } else if (test)
          void ui.showInformationMessage(
            "SSH browser test passed. Confirm the remote indicator in the tab.",
          );
      },
    });
    pending = session;
    if (!allowed()) return await session.stop();
    await vscode.commands.executeCommand(browser, session.url);
  } catch {
    if (pending) await pending.stop();
    else
      void ui.showErrorMessage(
        "Could not start the SSH browser. Check remote access, browser support and the setup guide.",
      );
  } finally {
    busy = false;
  }
}
function activate(context) {
  context.subscriptions.push(
    vscode.commands.registerCommand("sshBrowserSignin.check", () => run(true)),
    vscode.commands.registerCommand("sshBrowserSignin.login", () => run(false)),
    vscode.workspace.onDidChangeConfiguration(() => {
      if (pending && !allowed()) void pending.stop();
    }),
    vscode.window.onDidCloseTerminal((t) => {
      if (t === terminal) {
        terminal = undefined;
        if (pending) void pending.stop();
      }
    }),
  );
}
async function deactivate() {
  await pending?.stop();
}
module.exports = { activate, deactivate };
