// Installed beside private, integrity-pinned dependencies. Never load project JS or plugins.
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const {pathToFileURL} = require('node:url');
const pkg = name => path.join(__dirname, 'node_modules', name);
const prettier = require(pkg('prettier'));
const [root, file, config, astroPin] = process.argv.slice(2);
function refuse(message) {
  const error = new Error();
  error.publicMessage = message;
  throw error;
}
function read(p) {
  const stat = fs.lstatSync(p, {throwIfNoEntry:false});
  if (!stat) return undefined;
  if (!stat.isFile() || stat.nlink !== 1 || stat.size > 524288 ||
      fs.realpathSync(p) !== p || (process.getuid && stat.uid !== process.getuid())) {
    refuse('Unsafe or oversized formatter metadata.');
  }
  return fs.readFileSync(p,'utf8').replace(/^\uFEFF/,'');
}
function plain(obj) {
  return obj && typeof obj === 'object' && !Array.isArray(obj);
}
function settings() {
  if (!config) return {};
  const text = read(config);
  if (text === undefined) refuse('Prettier settings disappeared.');
  const name = path.basename(config);
  let opts;
  if (name === 'package.json') opts = JSON.parse(text).prettier;
  else if (name === '.prettierrc.json') opts = JSON.parse(text);
  else opts = require(pkg('yaml')).parse(text, {maxAliasCount:0, schema:'core', logLevel:'error'});
  if (!plain(opts)) refuse('Use a static object for Prettier settings.');
  return opts;
}
async function format() {
  const relative = path.relative(root,file);
  if (relative.startsWith('..') || path.isAbsolute(relative)) refuse('File outside repository.');
  // Only feed validated JSON to resolveConfig. The mirror preserves per-directory overrides.
  const mirror = fs.mkdtempSync(path.join(os.tmpdir(),'local-format-'));
  try {
    const shadow = path.join(mirror,relative);
    const configDir = config ? path.dirname(config) : root;
    const target = path.join(mirror,path.relative(root,configDir),'.prettierrc.json');
    const ignores = [];
    for (let dir=path.dirname(file); ; dir=path.dirname(dir)) {
      const dest = path.join(mirror,path.relative(root,dir));
      fs.mkdirSync(dest,{recursive:true,mode:0o700});
      const editor = read(path.join(dir,'.editorconfig'));
      if (editor !== undefined || dir === root) {
        fs.writeFileSync(path.join(dest,'.editorconfig'),(dir===root?'root = true\n':'')+(editor||''));
      }
      if (dir===root || dir===configDir) {
        for (const name of ['.gitignore','.prettierignore']) {
          const p = path.join(dir,name);
          const text = read(p);
          if (text !== undefined) {
            const destFile = path.join(dest,name);
            fs.writeFileSync(destFile,text);
            ignores.push(destFile);
          }
        }
      }
      if (dir === root) break;
      if (dir === path.dirname(dir)) refuse('Invalid metadata path.');
    }
    const options = settings();
    fs.writeFileSync(target, JSON.stringify(options), {mode:0o600});
    const opts = await prettier.resolveConfig(shadow, {config:target,editorconfig:true,useCache:false});
    if (!plain(opts)) refuse('Invalid Prettier settings.');
    const plugins = [];
    if (opts.plugins !== undefined) {
      if (!Array.isArray(opts.plugins)) refuse('Invalid Prettier plugin settings.');
      for (const name of opts.plugins) {
        if (name !== 'prettier-plugin-astro' || !astroPin ||
            read(path.join(pkg(name),'package.json')) === undefined ||
            JSON.parse(read(path.join(pkg(name),'package.json'))).version !== astroPin) {
          refuse('Unsupported Prettier plugin or version. No project plugins were loaded.');
        }
        const mod = await import(pathToFileURL(require.resolve(pkg(name))).href);
        plugins.push(mod.default || mod);
      }
    }
    const info = await prettier.getFileInfo(shadow,{ignorePath:ignores,resolveConfig:false,plugins});
    if (info.ignored) refuse('Prettier ignores this file. No edit applied.');
    const input = fs.readFileSync(0,'utf8');
    const result = await prettier.format(input,{...opts, filepath:shadow,plugins});
    process.stdout.write(result);
  } finally {
    fs.rmSync(mirror,{recursive:true,force:true});
  }
}
format().catch(err=>{
  console.error(err.publicMessage || 'Prettier could not parse this file or its static configuration.');
  process.exitCode=2;
});
