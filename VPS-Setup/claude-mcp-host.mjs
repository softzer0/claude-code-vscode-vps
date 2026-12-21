// Claude development guard. One transport and factory invocation per client.
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import { createServer } from 'node:net';
import { pathToFileURL } from 'node:url';

const [path, entry, digest, version, factory, footer] = process.argv.slice(2);
process.umask(0o077);
let bytes = readFileSync(entry);
if (createHash('sha256').update(bytes).digest('hex') !== digest) {
  throw new Error('MCP module changed');
}
// A reviewed bundled CLI may have a private factory. Expose it in memory
// only for an exact pinned entry and exact final line. Never run its main().
let source = bytes.toString('utf8').trimEnd();
bytes = null;
const url = pathToFileURL(entry).href;
if (footer && (!/^[a-zA-Z_$][\w$]*$/.test(factory) || !source.endsWith('\n' + footer))) {
  throw new Error('Unexpected CLI entry');
}
const hook = registerHooks({
  load(specifier, context, next) {
    if (specifier !== url) return next(specifier, context);
    return { format: 'module', shortCircuit: true, source: footer
      ? source.slice(0, -footer.length) + 'export { ' + factory + ' };\n' : source };
  },
});
const start = (await import(url))[factory];
hook.deregister();
source = null;
if (typeof start !== 'function') throw new Error('Missing MCP factory');

let idle;
let live = 0;
function retire(delay) {
  clearTimeout(idle);
  idle = setTimeout(() => {
    if (!live) listener.close(() => process.exit(0));
  }, delay);
}
const listener = createServer((stream) => {
  clearTimeout(idle);
  live++;
  const opening = Promise.resolve().then(() => start({
    stdin: stream, stdout: stream, cwd: process.cwd(), env: { ...process.env }, version,
  }));
  stream.on('error', () => stream.destroy());
  opening.catch(() => stream.destroy());
  stream.once('close', () => {
    opening.then(instance => instance.close()).catch(() => {});
    if (--live === 0) retire(3000);
  });
});
listener.listen(path, () => retire(10000));
