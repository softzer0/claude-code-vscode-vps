// The container-side Docker CLI subset. All input is treated as untrusted by the worker.
'use strict';
const net = require('node:net');
const readline = require('node:readline');
const socket = '/tmp/worker-fixtures.sock';
const line = (out, obj) => out.write(JSON.stringify(obj) + '\n');
const read = (stream, cb) => readline.createInterface({input:stream}).on('line',s=>cb(JSON.parse(s)));
if (process.argv[2] === '--serve-worker') {
  const clients = new Map();
  let serial=0;
  const server=net.createServer({allowHalfOpen:true}, conn=>{
    const id=++serial;
    clients.set(id,conn);
    conn.on('error',()=>conn.destroy());
    conn.on('close',()=>clients.delete(id));
    read(conn,packet=>line(process.stdout,[id,...packet]));
  });
  server.listen(socket,()=>line(process.stdout,[0,'ready']));
  read(process.stdin,([id,op,data])=>{
    const conn=clients.get(id);
    if(!conn) return;
    line(conn,[op,data]);
    if(op==='exit') conn.end();
  });
  process.stdin.on('end',()=>process.exit(0));
} else {
  const args=process.argv.slice(2);
  const conn=net.connect(socket);
  process.exitCode=125;
  conn.on('error',()=>{process.stderr.write('Worker container bridge unavailable\n');});
  conn.on('connect',()=>{
    line(conn,['open',args]);
    if((args[0]==='exec' && args[1]==='-i') || (args[0]==='run' && (args.includes('-i') || args.includes('--interactive')))){
      process.stdin.on('data',data=>line(conn,['data',data.toString('base64')]));
      process.stdin.on('end',()=>line(conn,['end']));
    }
  });
  read(conn,([op,data])=>{
    if(op==='exit'){
      process.exitCode=data;
      process.stdin.destroy();
      conn.end();
    } else if(op==='stdout' || op==='stderr') process[op].write(Buffer.from(data,'base64'));
  });
}
