"use strict";
const http = require("node:http");
const net = require("node:net");
const path = require("node:path").posix;
const fs = require("node:fs/promises");
const crypto = require("node:crypto");
const { once } = require("node:events");

const sample = "https://example.invalid/ssh-browser-test";
const endpoints = new Set([
  "https://claude.ai/oauth/authorize",
  "https://claude.com/cai/oauth/authorize",
]);
function validLink(value) {
  if (!value || value.length > 16384 || /[^\x21-\x7e]/.test(value) || value.includes("\\"))
    return false;
  try {
    const u = new URL(value);
    return (
      u.protocol === "https:" &&
      endpoints.has(u.origin + u.pathname) &&
      !u.port &&
      !u.username &&
      !u.password &&
      !u.hash &&
      ["client_id", "redirect_uri", "code_challenge", "state", "response_type"].every(
        (key) => u.searchParams.getAll(key).length === 1 && !!u.searchParams.get(key),
      ) &&
      u.searchParams.get("code_challenge_method") === "S256" &&
      u.searchParams.get("response_type") === "code"
    );
  } catch {
    return false;
  }
}

function permitted(s) {
  return (
    s.trusted &&
    s.remote === "ssh-remote" &&
    s.platform === "linux" &&
    s.proxy === true &&
    ["default", "workspace", "ephemeral"].includes(s.storage)
  );
}

// VS Code launches /usr/bin/env directly without an interactive shell. Use a
// second clean environment so terminal integration cannot supply its opener.
function invocation({ home, user, cli, node, dir, socket }) {
  return {
    shellPath: "/usr/bin/env",
    shellArgs: [
      "-i",
      "HOME=" + home,
      "USER=" + user,
      "LANG=C.UTF-8",
      "TERM=xterm-256color",
      "PATH=" + dir + ":" + path.dirname(node) + ":/usr/bin:/bin",
      "BROWSER=" + path.join(dir, "xdg-open"),
      "SSH_SIGNIN_SOCKET=" + socket,
      cli,
      "auth",
      "login",
      "--claudeai",
    ],
  };
}

async function start({ test, allowed, launch, onEnd, timeout = 45000 }) {
  if (!allowed()) throw Error("Remote browser unavailable");
  const dir = await fs.mkdtemp("/tmp/ssh-browser-");
  const socket = path.join(dir, "control");
  const route = "/" + crypto.randomBytes(32).toString("hex");
  let reply,
    timer,
    closed = false,
    started = false,
    address;
  const clients = new Set();
  const headers = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Content-Type": "text/html; charset=utf-8",
  };
  const local = http.createServer({ maxHeaderSize: 8192 }, (req, res) => {
    if (
      closed ||
      req.method !== "GET" ||
      req.headers.host !== address ||
      req.socket.remoteAddress !== "127.0.0.1" ||
      req.url !== route ||
      started
    ) {
      res.writeHead(404, headers).end();
      return;
    }
    started = true;
    reply = res;
    res.on("close", () => {
      if (!res.writableEnded) void finish(false);
    });
    if (!allowed()) {
      void finish(false);
      return;
    }
    Promise.resolve()
      .then(() => launch({ dir, socket }))
      .catch(() => finish(false));
  });
  const control = net.createServer((c) => {
    clients.add(c);
    c.on("close", () => clients.delete(c));
    c.setTimeout(3000, () => c.destroy());
    c.on("error", () => c.destroy());
    let value = "";
    c.setEncoding("utf8");
    c.on("data", (s) => {
      value += s;
      if (value.length > 16384) c.destroy();
    });
    c.on("end", () => {
      if (!reply || closed || c.destroyed) return;
      if (!allowed() || !(test ? value === sample : validLink(value))) {
        void finish(false);
        return;
      }
      if (test)
        reply
          .writeHead(200, headers)
          .end(
            "<!doctype html><title>SSH browser test passed</title><h1>SSH browser test passed</h1><p>This integrated tab reached the remote helper. No sign-in was started.</p><p>Check the SSH indicator in the address bar. Run <b>SSH Browser Sign-In: Sign In to Claude Code</b> from the Command Palette when ready.</p>",
          );
      else reply.writeHead(303, { ...headers, Location: value }).end();
      void finish(true);
    });
  });
  async function finish(ok = false) {
    if (closed) return;
    closed = true;
    clearTimeout(timer);
    if (reply && !reply.writableEnded)
      reply
        .writeHead(503, headers)
        .end(
          "Stopped. No external browser was requested. Close this tab and retry the browser test.",
        );
    local.close();
    local.closeIdleConnections();
    for (const c of clients) c.destroy();
    control.close();
    try {
      await fs.rm(dir, { recursive: true, force: true });
    } finally {
      onEnd(ok);
    }
  }
  try {
    await fs.chmod(dir, 0o700);
    const opener = path.join(dir, "xdg-open");
    await fs.copyFile(path.join(__dirname, "handler.js"), opener);
    await fs.chmod(opener, 0o700);
    control.listen(socket);
    await once(control, "listening");
    local.listen(0, "127.0.0.1");
    await once(local, "listening");
    local.on("error", () => void finish(false));
    control.on("error", () => void finish(false));
    address = "127.0.0.1:" + local.address().port;
    timer = setTimeout(() => void finish(false), timeout);
    return { url: "http://" + address + route, stop: () => finish(false) };
  } catch (err) {
    await finish(false);
    throw err;
  }
}
module.exports = { start, validLink, permitted, invocation, sample };
