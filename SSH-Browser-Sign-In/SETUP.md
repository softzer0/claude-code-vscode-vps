# SSH Browser Sign-In

Open Claude Code subscription sign-in in the integrated browser of a Linux Remote SSH window. This independent local extension adds two commands. It does not change Anthropic's extension, your default Windows browser, or the server's global environment.

**Automatic sign-in is enabled by default.** Every trusted Linux Remote SSH window checks [Claude authentication status](https://code.claude.com/docs/en/cli-reference) on startup. Only an explicit signed-out response for the default account starts sign-in. A signed-in account, alternative provider, disabled login prompt, unavailable proxy or unexpected response leaves the account alone. Simultaneous windows share a lock. Finish authorization in the integrated tab. Set `"sshBrowserSignin.autoLogin": false` in remote settings for manual sign-in. The official extension's own sign-in button still controls its browser behavior.

## On the prepared workspace

1. Check the SSH host in the VS Code status bar. Press **Ctrl+Shift+P** and run **SSH Browser Sign-In: Test Remote Browser**. Look for **SSH browser test passed** and confirm that the address bar shows the expected SSH host. The test uses a disposable local page on that VPS. It does not contact Anthropic.
2. If the tab opened automatically, continue there. Otherwise run **SSH Browser Sign-In: Sign In to Claude Code** and check the Linux user in the prompt. Only continue if this user should store your login. All windows for that remote user share it.
3. Check the SSH indicator and the official HTTPS address before signing in. If a separate Windows browser, third-party app or unexpected account appears, stop. If the site rejects the embedded browser, close the sign-in terminal. Do not bypass the site's checks.
4. Finish authorization in that tab. If Claude asks for a one-time code, paste it only into the **Claude Code SSH sign-in** terminal that requested it. The browser may complete the callback automatically. Keep the sign-in URL and code private.
5. Once the terminal confirms success, reopen **Claude Code: Open in New Tab**. Use the account menu to verify the account. If the panel has stale state, run **Developer: Reload Window** after saving work. The [extension and CLI share the saved login](https://code.claude.com/docs/en/vs-code#sign-in-and-check-usage) under the same Linux user and default configuration. Custom providers, API keys and alternate configuration directories may override that login.

## Install on another VPS

The [VPS installer](../VPS-Setup/README.md) schedules both extensions for the provisioned Linux account. Wait for the first Remote SSH connection to finish installing VS Code Server. If the extensions were installed after the window started, reload that window once. The manual steps below cover independently configured hosts.

Requirements include desktop VS Code 1.151 or newer, Microsoft's [Remote - SSH](https://code.visualstudio.com/docs/remote/ssh), a trusted Linux workspace, a working VS Code Server and the [official Claude Code extension](https://marketplace.visualstudio.com/items?itemName=anthropic.claude-code) installed on the SSH host. The helper uses the Linux CLI packaged with that extension. Windows needs neither WSL nor a VPN. The VPS needs no graphical desktop.

1. Connect with **Remote-SSH: Connect to Host...**, open your project and verify the SSH account. Prefer a dedicated unprivileged user. Anyone who can act as that user may be able to use its saved login. Separate folders and VS Code windows do not isolate credentials.
2. In the SSH window, install **Claude Code** by Anthropic on the SSH host. Run **Extensions: Install from VSIX...** and choose the supplied VSIX on your computer. Check the Extensions sidebar under **SSH** for **SSH Browser Sign-In**. If it appears only under Local, choose **Install in SSH** for the target. Reload the window if asked.
3. Run **Preferences: Open Workspace Settings (JSON)** and merge the following entries with the existing settings. In a .code-workspace file put them inside the settings object. In .vscode/settings.json use the entries directly. Keep unrelated settings intact.

```json
{
  "workbench.browser.enableRemoteProxy": true,
  "workbench.browser.dataStorage": "workspace"
}
```

4. Run the test above in each new window before signing in. Confirm the correct remote indicator. For an optional public egress check, compare the output of `curl -4fsS https://api.ipify.org` in the SSH terminal with the same URL opened in a fresh integrated tab. That service sees the request addresses. The test demonstrates the route to that endpoint at that time only.
5. Repeat the sign-in steps above. The helper contains no SSH keys, project names, host addresses or saved account details.

## Behavior and limits

- The helper uses VS Code's [experimental remote browser proxy](https://code.visualstudio.com/docs/debugtest/integrated-browser#_browse-over-remote-connections). It checks workspace trust, Linux SSH, remote proxy configuration and non-global storage before handoff. It opens only the integrated browser command. Missing support, a blocked executable, a rejected link or a timeout stops the handoff. Close a stalled terminal before retrying.
- A single-use loopback URL waits up to 45 seconds for the browser and handler. The CLI gets a temporary BROWSER and xdg-open helper, an isolated environment, and a private Unix socket. The helper checks the initial authorization URL in memory and redirects the connected tab. It never handles passwords, cookies, returned codes or OAuth tokens. Browser history, terminal output and credential storage remain under VS Code and Claude Code control. Never share a terminal transcript or a screenshot containing sign-in information.
- The helper does not enforce a system-wide network policy, verify every route or modify the built-in Claude sign-in button. Use a trusted host. Do not expose or forward the temporary loopback port. No firewall changes are needed.
- If the test fails, check the SSH connection, storage setting, browser policy and whether the server permits temporary executables under /tmp. If the test succeeds but sign-in fails, confirm the official extension version and its native binary, then check whether the provider supports the integrated browser. Do not disable host security controls.
- To remove the helper, uninstall **SSH Browser Sign-In** from the SSH host and undo only the browser settings you added. To sign out, use Claude Code's account controls separately. Uninstalling this helper leaves your Claude login intact.

## Build and test

With Node.js 22 or later on Linux, run `node --test test/session.test.js` from the source directory. Run `npx --yes @vscode/vsce@3.9.2 package --no-dependencies --allow-missing-repository` to build a local VSIX. Run the connection test again after updating VS Code or Claude Code.

## Prepare a development VPS

See the [development VPS guide](../VPS-Setup/README.md) for the dedicated user, resource limits, tools and optional plugins.
