'use strict';
/**
 * mcpClient.js 单测 — 纯 Node（node:test），零依赖。
 * 覆盖 spec.md AC-1（协议握手）与 JSON-RPC 成帧/SSE 解析/错误传播。
 * 运行：node --test test/
 */
const test = require('node:test');
const assert = require('node:assert');
const http = require('node:http');
const { AgentGoMcpClient, McpError, parseSseDataChunk } = require('../mcpClient');

/** 起一次性 stub MCP server：按收到的 method 返回预置响应。 */
async function withStubServer(handler, fn) {
  const server = http.createServer((req, res) => {
    let body = '';
    req.on('data', (c) => (body += c));
    req.on('end', () => {
      let msg = {};
      try { msg = JSON.parse(body || '{}'); } catch (_) {}
      handler(req, res, msg);
    });
  });
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  const port = server.address().port;
  try {
    await fn(new AgentGoMcpClient(`http://127.0.0.1:${port}/mcp`));
  } finally {
    await new Promise((r) => server.close(r));
  }
}

const jsonResp = (res, obj, headers) => {
  res.writeHead(200, Object.assign({ 'Content-Type': 'application/json' }, headers));
  res.end(JSON.stringify(obj));
};

test('AC-1: initialize 握手协商 protocolVersion 并捕获 session id', async () => {
  await withStubServer((req, res, msg) => {
    assert.equal(req.headers['content-type'], 'application/json');
    if (msg.method === 'initialize') {
      assert.equal(msg.params.protocolVersion, '2025-06-18');
      assert.equal(msg.params.clientInfo.name, 'agent-go-vscode');
      jsonResp(res, {
        jsonrpc: '2.0', id: msg.id,
        result: { protocolVersion: '2025-06-18', serverInfo: { name: 'agent_go-mcp', version: '1.0.0' } },
      }, { 'Mcp-Session-Id': 'sess-42' });
    } else if (msg.method === 'notifications/initialized') {
      assert.equal(msg.id, undefined, '通知不得携带 id');
      assert.equal(req.headers['mcp-session-id'], 'sess-42', '后续请求须带 session id');
      res.writeHead(202).end();
    } else {
      jsonResp(res, { jsonrpc: '2.0', id: msg.id, result: {} });
    }
  }, async (client) => {
    const info = await client.initialize();
    assert.equal(info.name, 'agent_go-mcp');
    assert.equal(client.sessionId, 'sess-42');
  });
});

test('AC-1: tools/call 成帧与结构化结果解析', async () => {
  await withStubServer((req, res, msg) => {
    if (msg.method === 'initialize') return jsonResp(res, { jsonrpc: '2.0', id: msg.id, result: {} });
    if (msg.method === 'notifications/initialized') return res.writeHead(202).end();
    assert.equal(msg.method, 'tools/call');
    assert.deepEqual(msg.params.arguments, { status: 'all', limit: 20 });
    jsonResp(res, {
      jsonrpc: '2.0', id: msg.id,
      result: { content: [{ type: 'text', text: 'task-1 running\ntask-2 completed' }], isError: false },
    });
  }, async (client) => {
    await client.initialize();
    const r = await client.listTasks({ status: 'all', limit: 20 });
    assert.equal(AgentGoMcpClient.contentText(r).split('\n').length, 2);
  });
});

test('AC-1: SSE 流式响应解析（跳过通知取首条带 id 响应）', async () => {
  await withStubServer((req, res, msg) => {
    if (msg.method === 'initialize') return jsonResp(res, { jsonrpc: '2.0', id: msg.id, result: {} });
    if (msg.method === 'notifications/initialized') return res.writeHead(202).end();
    res.writeHead(200, { 'Content-Type': 'text/event-stream' });
    res.write(': heartbeat\n\n');
    res.write(`data: ${JSON.stringify({ jsonrpc: '2.0', method: 'notifications/progress' })}\n\n`);
    res.write(`data: ${JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { content: [{ type: 'text', text: 'ok-via-sse' }] } })}\n\n`);
    res.end();
  }, async (client) => {
    await client.initialize();
    const r = await client.listTasks({});
    assert.match(AgentGoMcpClient.contentText(r), /ok-via-sse/);
  });
});

test('AC-1: JSON-RPC error 传播为 McpError（含 code）', async () => {
  await withStubServer((req, res, msg) => {
    if (msg.method === 'initialize') return jsonResp(res, { jsonrpc: '2.0', id: msg.id, result: {} });
    if (msg.method === 'notifications/initialized') return res.writeHead(202).end();
    jsonResp(res, { jsonrpc: '2.0', id: msg.id, error: { code: -32602, message: '仓库不在 allowlist', data: { hint: 'AGENT_GO_MCP_ALLOWED_REPOS' } } });
  }, async (client) => {
    await client.initialize();
    await assert.rejects(
      () => client.runTask({ repo: '/tmp/x', task: 't' }),
      (err) => err instanceof McpError && err.code === -32602 && /allowlist/.test(err.message),
    );
  });
});

test('AC-1: 响应 id 不匹配判失败（防串线）', async () => {
  await withStubServer((req, res, msg) => {
    if (msg.method === 'initialize') return jsonResp(res, { jsonrpc: '2.0', id: msg.id, result: {} });
    if (msg.method === 'notifications/initialized') return res.writeHead(202).end();
    jsonResp(res, { jsonrpc: '2.0', id: 99999, result: {} });
  }, async (client) => {
    await client.initialize();
    await assert.rejects(() => client.listTasks({}), /id mismatch/);
  });
});

test('parseSseDataChunk 单元：心跳/通知跳过、done 终止符', () => {
  assert.equal(parseSseDataChunk(': ping\n\n'), null);
  assert.equal(parseSseDataChunk('data: [DONE]\n\n'), null);
  const msg = parseSseDataChunk('data: {"jsonrpc":"2.0","id":7,"result":{"a":1}}\n');
  assert.equal(msg.id, 7);
});

test('AC-1: structuredContent 回退（agent_go 结构化载荷形态）', async () => {
  await withStubServer((req, res, msg) => {
    if (msg.method === 'initialize') return jsonResp(res, { jsonrpc: '2.0', id: msg.id, result: {} });
    if (msg.method === 'notifications/initialized') return res.writeHead(202).end();
    jsonResp(res, {
      jsonrpc: '2.0', id: msg.id,
      result: { structuredContent: { total: 224, tasks: [{ task_id: 't1', status: 'EXECUTING' }] } },
    });
  }, async (client) => {
    await client.initialize();
    const r = await client.listTasks({});
    const text = AgentGoMcpClient.contentText(r);
    assert.match(text, /"total":224/);
    assert.match(text, /EXECUTING/);
  });
});

test('AC-1: agent_go 现网形态——结构化载荷直接位于 result 顶层', async () => {
  await withStubServer((req, res, msg) => {
    if (msg.method === 'initialize') return jsonResp(res, { jsonrpc: '2.0', id: msg.id, result: {} });
    if (msg.method === 'notifications/initialized') return res.writeHead(202).end();
    // 注意：非标准形态——无 content[]、无 structuredContent 包装
    jsonResp(res, { jsonrpc: '2.0', id: msg.id, result: { total: 1, tasks: [{ task_id: 't9', status: 'EXECUTING' }] } });
  }, async (client) => {
    await client.initialize();
    const r = await client.listTasks({});
    const sc = (r.structuredContent || r);
    assert.equal(sc.total, 1);
    assert.match(AgentGoMcpClient.contentText(r), /t9/);
  });
});
