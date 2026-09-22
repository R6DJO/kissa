// запуск из корня репо: node tools/mcp-call.mjs
import { spawn } from 'node:child_process';
const proc = spawn('python3', ['examples/mcp-server-test.py'], { stdio: ['pipe','pipe','pipe'] });
let buf=''; const pend=new Map(); let id=1;
const send=o=>proc.stdin.write(JSON.stringify(o)+'\n');
const req=(m,p)=>new Promise((res,rej)=>{const i=id++;const t=setTimeout(()=>rej(new Error('timeout')),10000);pend.set(i,{res:v=>{clearTimeout(t);res(v)},rej});send({jsonrpc:'2.0',id:i,method:m,params:p});});
proc.stdout.on('data',d=>{buf+=d;let i;while((i=buf.indexOf('\n'))!==-1){const l=buf.slice(0,i).trim();buf=buf.slice(i+1);if(!l)continue;let m;try{m=JSON.parse(l)}catch{continue}if(m.id!=null&&pend.has(m.id)){const p=pend.get(m.id);pend.delete(m.id);m.error?p.rej(new Error(JSON.stringify(m.error))):p.res(m.result);}}});
const init = await req('initialize',{protocolVersion:'2024-11-05',capabilities:{},clientInfo:{name:'minimal-agent',version:'1.0.0'}});
send({jsonrpc:'2.0',method:'notifications/initialized'});
const r1 = await req('tools/call',{name:'add',arguments:{a:2,b:40}});
console.log('add(2,40)      =', r1.content[0].text);
const r2 = await req('tools/call',{name:'echo',arguments:{text:'MCP работает'}});
console.log('echo(...)      =', r2.content[0].text);
process.exit(0);
