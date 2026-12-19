"use strict";
const net = require("node:net");
const path = require("node:path");
const { execFile } = require("node:child_process");
const { promisify } = require("node:util");

function customAuth(env, configured = []) {
  const keys = /^(ANTHROPIC_(?:API_KEY|AUTH_TOKEN|BASE_URL)|CLAUDE_CONFIG_DIR|CLAUDE_CODE_(?:OAUTH_TOKEN|USE_(?:BEDROCK|VERTEX|FOUNDRY|GATEWAY)))$/;
  return Object.keys(env).some((key) => keys.test(key) && env[key]) ||
    !Array.isArray(configured) || configured.some((item) => keys.test(item?.name));
}

async function signedOut(cli, home, execute = promisify(execFile)) {
  try {
    // Exit 0 means signed in. Never print the response, which may include identity data.
    await execute(cli, ["auth", "status"], {
      cwd: home,
      env: { HOME: home, PATH: "/usr/local/bin:/usr/bin:/bin", LANG: "C.UTF-8",
             CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: "1" },
      timeout: 15000,
      maxBuffer: 65536,
    });
    return false;
  } catch (e) {
    if (e.code !== 1 || e.killed || e.signal) return false;
    try {
      const status = JSON.parse(e.stdout);
      return status.loggedIn === false && status.authMethod === "none" &&
        status.apiProvider === "firstParty" &&
        path.resolve(status.configDirectory) === path.join(home, ".claude");
    } catch {
      return false;
    }
  }
}

// A Linux abstract socket is owned by the process and released even on a crash.
// It has no filesystem path and accepts no data.
async function claim(uid = process.getuid()) {
  const server = net.createServer((socket) => socket.destroy());
  return new Promise((resolve) => {
    server.once("error", () => resolve(null));
    server.listen("\0ssh-browser-signin-" + uid, () => {
      server.unref();
      resolve(() => server.close());
    });
  });
}

module.exports = { signedOut, customAuth, claim };
