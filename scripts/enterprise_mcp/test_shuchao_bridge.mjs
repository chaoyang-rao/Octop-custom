import assert from 'node:assert/strict';
import { EventEmitter, once } from 'node:events';
import { PassThrough } from 'node:stream';
import test from 'node:test';
import { createBridge, SharedProxy } from './shuchao_bridge.mjs';

const token = 'synthetic-bridge-token-with-enough-length';

function fixture() {
  const calls = [];
  let launches = 0;
  const proxy = new SharedProxy(() => {
    launches++;
    const child = new EventEmitter();
    child.stdin = new PassThrough();
    child.stdout = new PassThrough();
    child.stderr = new PassThrough();
    child.kill = () => child.emit('exit', 0);
    child.stdin.on('data', chunk => {
      const request = JSON.parse(chunk.toString());
      calls.push(request);
      if (request.id === undefined) return;
      const result = request.method === 'initialize' ? { protocolVersion: '2025-03-26' }
        : request.method === 'tools/list' ? { tools: [
          { name: 'table.search' }, { name: 'table.describe' }, { name: 'table.query' }, { name: 'login' },
        ] }
          : { content: [{ type: 'text', text: JSON.stringify(request.params.arguments) }] };
      setTimeout(() => child.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: request.id, result }) + '\n'), 2);
    });
    return child;
  });
  return { proxy, calls, launches: () => launches };
}

async function serving(t, proxy) {
  const server = createBridge({ token, proxy });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => { server.closeAllConnections(); server.close(); });
  return async (body, authorization = 'Bearer ' + token, method = 'POST') => {
    const response = await fetch(`http://127.0.0.1:${server.address().port}/mcp`, {
      method, headers: { authorization, 'Content-Type': 'application/json' },
      ...(method === 'POST' ? { body: JSON.stringify(body) } : {}),
    });
    const text = await response.text();
    return { status: response.status, headers: response.headers, body: text ? JSON.parse(text) : null };
  };
}

test('anonymous requests and local protocol operations never start a remote login or proxy', async t => {
  const f = fixture();
  const request = await serving(t, f.proxy);
  assert.equal((await request({ method: 'tools/list' }, '')).status, 401);
  assert.equal((await request({}, 'Bearer wrong')).status, 401);
  const initialized = await request({ jsonrpc: '2.0', id: 'init', method: 'initialize', params: { protocolVersion: '2025-11-25' } });
  assert.equal(initialized.body.result.protocolVersion, '2025-11-25');
  assert.equal(initialized.headers.get('cache-control'), 'no-store');
  assert.equal((await request({ jsonrpc: '2.0', id: 1, method: 'ping' })).status, 200);
  assert.equal((await request({ jsonrpc: '2.0', method: 'notifications/initialized' })).status, 202);
  assert.equal((await request({}, undefined, 'GET')).status, 405);
  assert.equal((await request({}, undefined, 'DELETE')).status, 405);
  assert.equal(f.launches(), 0);
});

test('concurrent members share one guarded proxy and cannot collide through their request ids', async t => {
  const f = fixture();
  const request = await serving(t, f.proxy);
  const replies = await Promise.all(['alice', 'bob', 'carol'].map(member => request({
    jsonrpc: '2.0', id: 7, method: 'tools/call', params: { name: 'table.query', arguments: { fixture: member } },
  })));
  assert.equal(f.launches(), 1);
  replies.forEach((reply, i) => {
    assert.equal(reply.body.id, 7);
    assert.deepEqual(JSON.parse(reply.body.result.content[0].text), { fixture: ['alice', 'bob', 'carol'][i] });
  });
  assert.equal(new Set(f.calls.filter(call => call.id !== undefined).map(call => call.id)).size, 4);
  assert.deepEqual(f.calls.map(call => call.method), ['initialize', 'notifications/initialized', 'tools/call', 'tools/call', 'tools/call']);
  const tools = await request({ jsonrpc: '2.0', id: 8, method: 'tools/list' });
  assert.deepEqual(tools.body.result.tools.map(tool => tool.name), ['table.search', 'table.describe', 'table.query']);
});

test('login, commands, writes, invalid arguments and notifications cannot execute remote tools', async t => {
  const f = fixture();
  const request = await serving(t, f.proxy);
  for (const method of ['login', 'authenticate', 'resources/read', 'exec']) {
    const reply = await request({ jsonrpc: '2.0', id: 1, method });
    assert.equal(reply.body.error.code, -32601);
  }
  for (const params of [{ name: 'login', arguments: {} }, { name: 'table.delete', arguments: {} },
    { name: 'table.query', arguments: [] }, { name: 'table.query', arguments: 'bad' }]) {
    assert.equal((await request({ jsonrpc: '2.0', id: 1, method: 'tools/call', params })).body.error.code, -32602);
  }
  assert.equal((await request({ jsonrpc: '2.0', method: 'tools/call', params: { name: 'table.query', arguments: {} } })).status, 202);
  assert.equal((await request([])).status, 400);
  assert.equal(f.launches(), 0);
});

test('authentication expiry is reported without any interactive login or token handling', async t => {
  let calls = 0;
  const proxy = { stop() {}, async call() {
    calls++;
    return { jsonrpc: '2.0', id: 99, error: { code: -32603, message: 'manual_login_required' } };
  } };
  const request = await serving(t, proxy);
  const reply = await request({ jsonrpc: '2.0', id: 'original', method: 'tools/list' });
  assert.deepEqual(reply.body, { jsonrpc: '2.0', id: 'original', error: { code: -32603, message: 'manual_login_required' } });
  assert.equal(calls, 1);
});

test('transport failures do not leak SSH diagnostics or retry a call', async t => {
  let calls = 0;
  const proxy = { stop() {}, async call() { calls++; throw new Error('sensitive ssh fixture'); } };
  const request = await serving(t, proxy);
  const reply = await request({ jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'table.query', arguments: {} } });
  assert.equal(reply.body.error.message, 'shuchao_unavailable');
  assert.equal(calls, 1);
});
