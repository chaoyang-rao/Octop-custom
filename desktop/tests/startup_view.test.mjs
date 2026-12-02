import assert from 'node:assert/strict';
import fs from 'node:fs';
import {createRequire} from 'node:module';
import test from 'node:test';
const require = createRequire(new URL('../../dashboard/package.json', import.meta.url));
const {JSDOM} = require('jsdom');
const html = fs.readFileSync(new URL('../src/assets/index.html', import.meta.url), 'utf8');
const source = [...html.matchAll(/<script\s+type="module"[^>]*>([\s\S]*?)<\/script>/g)].at(-1)[1]
  .replace(/import\s*\{\s*Call,\s*Events\s*\}\s*from\s*"\/wails\/runtime.js";/, '');
function deferred() {let resolve; const promise = new Promise(r => resolve = r); return {promise, resolve};}
function view({settings = Promise.resolve({locale:'zh'}), snapshot = {message:'',failed:false}} = {}) {
  const dom = new JSDOM(html, {url:'http://desktop.test/',runScripts:'outside-only'});
  const listeners = new Map(), calls = [];
  dom.window.__bridge = {
    Call:{ByName(name) {
      calls.push(name);
      if (name.endsWith('.GetStartupStatus')) return Promise.resolve(snapshot);
      if (name.endsWith('.GetSettings') || name.endsWith('.GetSettingsStatus')) return settings;
      throw Error('Unexpected call: '+name);
    }},
    Events:{On:(name, fn)=>listeners.set(name,fn),Emit:()=>{}},
  };
  const ready = dom.window.eval('(async()=>{const {Call,Events}=window.__bridge;'+source+'})()');
  return {ready, calls, dom, emit:value=>listeners.get('desktop:status')?.({data:[value]}),
    text:()=>dom.window.document.getElementById('status').textContent,
    failed:()=>dom.window.document.getElementById('loading-panel').classList.contains('is-error')};
}
test('a startup failure before the page subscribes is recovered from the shell snapshot', async()=>{
  const message='检测到旧后台，请从系统托盘完全退出后重试。';
  const v=view({snapshot:{message,failed:true}});
  try {await v.ready;assert.equal(v.text(),message);assert.equal(v.failed(),true);}finally{v.dom.window.close();}
});
test('live failure during settings loading is retained and not overwritten by defaults', async()=>{
  const settings=deferred(),v=view({settings:settings.promise});
  try {
    v.emit({message:'Backend exited; startup log available',failed:true});
    settings.resolve({locale:'zh'});await v.ready;
    assert.equal(v.text(),'Backend exited; startup log available');assert.equal(v.failed(),true);
  }finally{v.dom.window.close();}
});
test('a late snapshot cannot overwrite a newer live startup status', async()=>{
  const snapshot=deferred(),v=view({snapshot:snapshot.promise});
  try {
    for(let i=0;i<20&&!v.calls.some(n=>n.endsWith('.GetStartupStatus'));i++) await new Promise(r=>setImmediate(r));
    assert.ok(v.calls.some(n=>n.endsWith('.GetStartupStatus')));
    v.emit({message:'Octop is ready',failed:false});
    snapshot.resolve({message:'Checking the runtime',failed:false});await v.ready;
    assert.equal(v.text(),'Octop is ready');assert.equal(v.failed(),false);
  }finally{snapshot.resolve({message:'',failed:false});v.dom.window.close();}
});
test('the launch page reads saved settings without querying operating-system autostart', async()=>{
  const v=view();try{await v.ready;assert.ok(v.calls.some(n=>n.endsWith('.GetSettings')));assert.ok(!v.calls.some(n=>n.endsWith('.GetSettingsStatus')));}finally{v.dom.window.close();}
});
