// Runs inside the small Node containers on the preview network.
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const net = require('node:net');
const port = Number(process.env.PORT);
const mode = process.argv[2];

if (mode === 'gate') {
  net.createServer(client => {
    const upstream = net.connect(port, 'app');
    client.on('error', () => upstream.destroy());
    upstream.on('error', () => client.destroy());
    client.on('close', () => upstream.destroy());
    upstream.on('close', () => client.destroy());
    client.pipe(upstream).pipe(client);
  }).listen(port, '0.0.0.0');
} else if (mode === 'fixtures') {
  const routes = JSON.parse(process.env.FIXTURES);
  http.createServer((req, res) => {
    const key = req.method + ' ' + req.url.split('?')[0];
    const route = routes[key];
    req.resume();
    res.writeHead(route?.status || 404, {'Content-Type': 'application/json'});
    res.end(JSON.stringify(route ? route.body ?? null : {error:'No fixture'}));
  }).listen(port,'0.0.0.0');
} else if (mode === 'static') {
  const root = fs.realpathSync(process.argv[3]);
  if (!root.startsWith('/tmp/app/')) throw new Error('Invalid static directory');
  const mime = {'.html':'text/html; charset=utf-8','.js':'text/javascript','.mjs':'text/javascript',
    '.css':'text/css','.svg':'image/svg+xml','.png':'image/png','.jpg':'image/jpeg',
    '.json':'application/json','.woff2':'font/woff2','.ico':'image/x-icon','.webp':'image/webp'};
  http.createServer((req,res) => {
    try {
      const relative = decodeURIComponent(req.url.split('?')[0]).replace(/^\/+/, '');
      if (!['GET','HEAD'].includes(req.method) || relative.split('/').some(p=>p.startsWith('.')))
        throw new Error();
      let file = path.resolve(root,relative);
      if (fs.statSync(file).isDirectory()) file = path.join(file,'index.html');
      file = fs.realpathSync(file);
      if (!file.startsWith(root+'/') || !fs.statSync(file).isFile()) throw new Error();
      res.setHeader('Content-Type',mime[path.extname(file)] || 'application/octet-stream');
      fs.createReadStream(file).on('error',()=>res.destroy()).pipe(res);
    } catch {
      res.writeHead(404);
      res.end();
    }
  }).listen(port,'0.0.0.0');
} else throw new Error('Unknown service');
