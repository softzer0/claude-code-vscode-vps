#!/usr/bin/env node
"use strict";
// Invoked by the CLI as BROWSER or xdg-open. Do not print links or retry with
// another opener. A zero exit also prevents callers from attempting fallback.
const net = require("node:net");
const url = process.argv[2];
const socket = process.env.SSH_SIGNIN_SOCKET;
if (socket && url && process.argv.length === 3 && url.length <= 16384) {
  const client = net.createConnection(socket);
  client.on("error", () => client.destroy());
  client.setTimeout(3000, () => client.destroy());
  client.on("connect", () => client.end(url));
}
