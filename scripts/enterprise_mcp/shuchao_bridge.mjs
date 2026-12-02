#!/usr/bin/env node
// HTTP transport only. The fixed remote guarded proxy owns all 数巢 authentication.
import { spawn } from 'node:child_process';
import { timingSafeEqual } from 'node:crypto';
import { createServer } from 'node:http';
import { createInterface } from 'node:readline';
import { pathToFileURL } from 'node:url';

const TOOLS = new Set(['table.search', 'table.describe', 'table.query']);
const PROTOCOLS = new Set(['2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25']);
const unavailable = () => new Error('shuchao_unavailable');

function launchProxy() {
  return spawn('/usr/bin/ssh', [
    '-T', '-i', '/etc/octop-shuchao-bridge/id_ed25519',
    '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes',
    '-o', 'UserKnownHostsFile=/etc/octop-shuchao-bridge/known_hosts',
    '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=8',
    '-o', 'ServerAliveInterval=20', '-o', 'ServerAliveCountMax=2',
    'ubuntu@101.33.215.112', '/opt/aihuishoubi-mcp/run-mcp',
  ], { stdio: ['pipe', 'pipe', 'pipe'] });
}

export class SharedProxy {
  constructor(launch = launchProxy) {
    this.launch = launch;
    this.child = null;
    this.ready = null;
    this.pending = new Map();
    this.nextId = 0;
    this.queued = 0;
    this.tail = Promise.resolve();
  }

  stop(child = this.child) {
    if (!child || child !== this.child) return;
    this.child = null;
    this.ready = null;
    for (const pending of this.pending.values()) {
      clearTimeout(pending.timer);
      pending.reject(unavailable());
    }
    this.pending.clear();
    child.kill('SIGTERM');
  }

  request(method, params) {
    const child = this.child;
    if (!child) return Promise.reject(unavailable());
    const id = ++this.nextId;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => this.stop(child), 110_000);
      this.pending.set(id, { resolve, reject, timer });
      child.stdin.write(JSON.stringify({ jsonrpc: '2.0', id, method, params }) + '\n');
    });
  }

  async start() {
    if (!this.ready) {
      this.ready = (async () => {
        const child = this.launch();
        this.child = child;
        child.stderr.resume();
        child.on('error', () => this.stop(child));
        child.on('exit', () => this.stop(child));
        child.stdin.on('error', () => this.stop(child));
        createInterface({ input: child.stdout }).on('line', line => {
          if (Buffer.byteLength(line) > 70 * 1024 * 1024) return this.stop(child);
          let value;
          try { value = JSON.parse(line); } catch { return this.stop(child); }
          const pending = this.pending.get(value.id);
          if (!pending) return;
          this.pending.delete(value.id);
          clearTimeout(pending.timer);
          pending.resolve(value);
        });
        const reply = await this.request('initialize', {
          protocolVersion: '2025-03-26', capabilities: {},
          clientInfo: { name: 'octop-shuchao-bridge', version: '1.0.0' },
        });
        if (!reply.result) { this.stop(child); throw unavailable(); }
        child.stdin.write(JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' }) + '\n');
      })();
    }
    await this.ready;
  }

  async call(method, params) {
    if (this.queued >= 16) throw unavailable();
    this.queued++;
    const previous = this.tail;
    let release;
    this.tail = new Promise(resolve => { release = resolve; });
    try {
      await previous;
      await this.start();
      const reply = await this.request(method, params);
      if (method === 'tools/list' && reply.result) {
        reply.result.tools = (reply.result.tools ?? []).filter(tool => TOOLS.has(tool.name));
      }
      return reply;
    } finally {
      this.queued--;
      release();
    }
  }
}

function authorized(value, token) {
  const actual = Buffer.from(value ?? '');
  const expected = Buffer.from('Bearer ' + token);
  return actual.length === expected.length && timingSafeEqual(actual, expected);
}

export function createBridge({ token, proxy = new SharedProxy() }) {
  if (typeof token !== 'string' || token.length < 32) throw new Error('bridge_token_required');
  const server = createServer((request, response) => {
    const send = (status, value) => {
      response.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
      response.end(value === undefined ? undefined : JSON.stringify(value));
    };
    (async () => {
      if (!authorized(request.headers.authorization, token)) {
        response.setHeader('WWW-Authenticate', 'Bearer realm="octop-shuchao-bridge"');
        return send(401, { error: 'unauthorized' });
      }
      if (request.url !== '/mcp') return send(404, { error: 'not_found' });
      if (request.method !== 'POST') { response.setHeader('Allow', 'POST'); return send(405); }
      if (request.headers['content-type']?.split(';')[0].trim() !== 'application/json') return send(415);
      const chunks = [];
      let size = 0;
      for await (const chunk of request) {
        size += chunk.length;
        if (size > 1024 * 1024) return send(413);
        chunks.push(chunk);
      }
      let body;
      try { body = JSON.parse(Buffer.concat(chunks)); } catch { return send(400, { error: 'invalid_request' }); }
      if (!body || Array.isArray(body) || body.jsonrpc !== '2.0' || typeof body.method !== 'string'
        || (body.id !== undefined && body.id !== null && !['number', 'string'].includes(typeof body.id))) {
        return send(400, { error: 'invalid_request' });
      }
      // No notifications execute tools or start/replace a login session.
      if (body.id === undefined) return send(202);
      const ok = result => send(200, { jsonrpc: '2.0', id: body.id, result });
      const error = (code, message) => send(200, { jsonrpc: '2.0', id: body.id, error: { code, message } });
      if (body.method === 'initialize') return ok({
        protocolVersion: PROTOCOLS.has(body.params?.protocolVersion) ? body.params.protocolVersion : '2025-03-26',
        capabilities: { tools: {} }, serverInfo: { name: 'octop-shuchao-shared', version: '1.0.0' },
      });
      if (body.method === 'ping') return ok({});
      if (!['tools/list', 'tools/call'].includes(body.method)) return error(-32601, 'method_not_found');
      if (body.method === 'tools/call' && (!TOOLS.has(body.params?.name)
        || !body.params.arguments || typeof body.params.arguments !== 'object' || Array.isArray(body.params.arguments))) {
        return error(-32602, 'invalid_tool');
      }
      try {
        const reply = await proxy.call(body.method, body.params ?? {});
        return send(200, { ...reply, id: body.id });
      } catch { return error(-32603, 'shuchao_unavailable'); }
    })().catch(() => { if (!response.headersSent) send(503, { error: 'shuchao_unavailable' }); else response.destroy(); });
  });
  server.on('close', () => proxy.stop());
  server.requestTimeout = 120_000;
  return server;
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  const server = createBridge({ token: process.env.OCTOP_SHUCHAO_BRIDGE_TOKEN });
  server.listen(18123, '127.0.0.1');
  for (const signal of ['SIGTERM', 'SIGINT']) process.once(signal, () => server.close(() => process.exit()));
}
