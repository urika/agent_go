'use strict';
/**
 * agent_go MCP 客户端（Streamable HTTP，MCP 2025+ 标准传输）
 *
 * 零依赖：Node 18+ 内置 fetch。支持两种响应形态：
 *  - application/json          同步 JSON-RPC 响应
 *  - text/event-stream          SSE 流（取首条匹配 id 的 data 载荷，忽略通知/心跳）
 *
 * 规格见 integrations/vscode-agent-go/spec.md AC-1..AC-4。
 */

const DEFAULT_PROTOCOL_VERSION = '2025-06-18';
const JSONRPC_VERSION = '2.0';
let _nextId = 1;

class McpError extends Error {
  constructor(code, message, data) {
    super(message);
    this.name = 'McpError';
    this.code = code;
    this.data = data;
  }
}

function parseSseDataChunk(text) {
  // 取事件流里第一条能解析成 JSON 且带 id 的响应；通知（无 id）与心跳注释行跳过
  for (const line of String(text).split('\n')) {
    const trimmed = line.trim();
    if (!trimmed.startsWith('data:')) continue;
    const payload = trimmed.slice(5).trim();
    if (!payload || payload === '[DONE]') continue;
    try {
      const msg = JSON.parse(payload);
      if (msg && (msg.id !== undefined || msg.result !== undefined || msg.error)) return msg;
    } catch (_) { /* 心跳或分片，跳过 */ }
  }
  return null;
}

class AgentGoMcpClient {
  /**
   * @param {string} url  MCP 端点，如 http://127.0.0.1:8090/mcp
   * @param {object} [opts] { token, fetchImpl, protocolVersion }
   */
  constructor(url, opts = {}) {
    if (!url || typeof url !== 'string') throw new Error('mcpClient: url required');
    this.url = url;
    this.token = opts.token || '';
    this.fetchImpl = opts.fetchImpl || globalThis.fetch;
    this.protocolVersion = opts.protocolVersion || DEFAULT_PROTOCOL_VERSION;
    this.sessionId = '';
    this.serverInfo = null;
    this.tools = [];
  }

  _headers(extra) {
    const h = Object.assign({
      'Content-Type': 'application/json',
      'Accept': 'application/json, text/event-stream',
    }, extra || {});
    if (this.token) h['Authorization'] = `Bearer ${this.token}`;
    if (this.sessionId) h['Mcp-Session-Id'] = this.sessionId;
    return h;
  }

  async _post(body) {
    const resp = await this.fetchImpl(this.url, {
      method: 'POST',
      headers: this._headers(),
      body: JSON.stringify(body),
    });
    const sid = resp.headers.get('mcp-session-id');
    if (sid) this.sessionId = sid;
    const contentType = resp.headers.get('content-type') || '';
    if (contentType.includes('text/event-stream')) {
      const text = await resp.text();
      return parseSseDataChunk(text);
    }
    const text = await resp.text();
    if (!text) return null;
    return JSON.parse(text);
  }

  /** JSON-RPC 请求；error 响应抛 McpError。 */
  async request(method, params) {
    const id = _nextId++;
    const msg = await this._post({ jsonrpc: JSONRPC_VERSION, id, method, params });
    if (!msg) throw new McpError(-32000, `${method}: empty response`);
    if (msg.error) throw new McpError(msg.error.code, msg.error.message || 'rpc error', msg.error.data);
    if (msg.id !== id) throw new McpError(-32000, `${method}: response id mismatch (${msg.id} != ${id})`);
    return msg.result;
  }

  notify(method, params) {
    // 通知无响应；失败静默（状态栏场景不中断 UI）
    return this._post({ jsonrpc: JSONRPC_VERSION, method, params }).catch(() => null);
  }

  /** 握手；返回 serverInfo。 */
  async initialize(clientInfo) {
    const result = await this.request('initialize', {
      protocolVersion: this.protocolVersion,
      capabilities: {},
      clientInfo: clientInfo || { name: 'agent-go-vscode', version: '0.1.0' },
    });
    this.serverInfo = result && result.serverInfo ? result.serverInfo : null;
    await this.notify('notifications/initialized');
    return this.serverInfo;
  }

  async toolsList() {
    const result = await this.request('tools/list', {});
    this.tools = (result && result.tools) || [];
    return this.tools;
  }

  /** 调用工具；返回 content 数组与结构化结果（若有）。 */
  async callTool(name, args) {
    const result = await this.request('tools/call', { name, arguments: args || {} });
    if (result && result.isError) {
      const text = (result.content || []).map((c) => c.text || '').join('\n');
      throw new McpError('TOOL_ERROR', text || `tool ${name} failed`, result);
    }
    return result;
  }

  /** content 数组拼成纯文本（status bar / quick pick 场景用）。
   *  兼容三种形态：标准 content[] / structuredContent 包装 / agent_go 现网的
   *  "结构化载荷直接位于 result 顶层"（对 MCP 规范的偏差，issue 待提）。 */
  static contentText(result) {
    if (!result) return '';
    if (Array.isArray(result.content) && result.content.length) {
      return result.content.map((c) => (c && c.text) || '').join('\n');
    }
    if (result.structuredContent !== undefined) {
      return JSON.stringify(result.structuredContent);
    }
    return JSON.stringify(result);
  }

  // ---- agent_go 语义封装（对应 mcp_server.py TOOLS） ----

  listTasks(params) { return this.callTool('list_tasks', params || {}); }
  inspectTask(taskId, opts) {
    return this.callTool('inspect_task', Object.assign({ task_id: taskId }, opts || {}));
  }
  runTask(params) { return this.callTool('run_task', params); }
  reviewTask(taskId, action, extra) {
    return this.callTool('review_task', Object.assign({ task_id: taskId, action }, extra || {}));
  }
}

module.exports = { AgentGoMcpClient, McpError, parseSseDataChunk, DEFAULT_PROTOCOL_VERSION };
