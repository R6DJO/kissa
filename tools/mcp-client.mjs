import { spawn } from 'node:child_process';

const serverArgs = process.argv.slice(2);
const proc = spawn(serverArgs[0], serverArgs.slice(1), {
  stdio: ['pipe', 'pipe', 'pipe'],
});

let buffer = '';
const pending = new Map();
let nextId = 1;

function send(obj) {
  proc.stdin.write(JSON.stringify(obj) + '\n');
}

function request(method, params) {
  const id = nextId++;
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('timeout waiting for ' + method)), 15000);
    pending.set(id, { resolve: (v) => { clearTimeout(timer); resolve(v); }, reject });
    send({ jsonrpc: '2.0', id, method, params });
  });
}

function notify(method, params) {
  send({ jsonrpc: '2.0', method, params });
}

proc.stdout.on('data', (d) => {
  buffer += d.toString();
  let idx;
  while ((idx = buffer.indexOf('\n')) !== -1) {
    const line = buffer.slice(0, idx).trim();
    buffer = buffer.slice(idx + 1);
    if (!line) continue;
    let msg;
    try { msg = JSON.parse(line); } catch { continue; }
    if (msg.id !== undefined && pending.has(msg.id)) {
      const p = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) p.reject(new Error(JSON.stringify(msg.error)));
      else p.resolve(msg.result);
    }
  }
});
proc.stderr.on('data', (d) => process.stderr.write('[server] ' + d.toString()));
proc.on('close', (code) => { console.error('server closed code=' + code); process.exit(0); });

try {
  const init = await request('initialize', {
    protocolVersion: '2024-11-05',
    capabilities: {},
    clientInfo: { name: 'minimal-agent', version: '1.0.0' },
  });
  console.log('SERVER NAME :', init.serverInfo && init.serverInfo.name);
  console.log('PROTOCOL    :', init.protocolVersion);
  notify('notifications/initialized');

  const tools = await request('tools/list', {});
  console.log('TOOLS (' + (tools.tools ? tools.tools.length : 0) + '):');
  for (const t of tools.tools || []) {
    console.log('  - ' + t.name + (t.description ? '  :: ' + t.description : ''));
  }
} catch (e) {
  console.error('ERROR:', e.message);
}
setTimeout(() => process.exit(0), 500);
