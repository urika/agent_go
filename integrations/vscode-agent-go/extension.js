'use strict';
/**
 * agent_go VSCode 薄扩展 — 状态栏任务队列 + 选区一键提交工单
 *
 * 全部能力经 MCP 到 agent_go（协议面见 docs/user-guide-vscode-mcp.md）；
 * 本扩展零 npm 依赖，逻辑层（mcpClient.js）带 node:test 单测。
 * 规格：spec.md（AC-1..AC-6）。
 */
const vscode = require('vscode');
const { AgentGoMcpClient } = require('./mcpClient');

const POLL_DEFAULT_SEC = 0; // 默认不轮询（用户显式开启，避免对共享 MCP 服务施压）

function activate(context) {
  const cfg = () => vscode.workspace.getConfiguration('agentGo');
  let client = null;
  let statusItem = null;
  let pollTimer = null;

  const newClient = () => {
    const c = cfg();
    const url = c.get('mcpUrl', 'http://127.0.0.1:8090/mcp');
    return new AgentGoMcpClient(url, { token: c.get('token', '') });
  };

  const ensureClient = async () => {
    if (!client) client = newClient();
    try {
      await client.initialize();
    } catch (err) {
      client = null;
      throw err;
    }
    return client;
  };

  const ensureStatusBar = () => {
    if (!statusItem) {
      statusItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 90);
      context.subscriptions.push(statusItem);
    }
    statusItem.show();
    return statusItem;
  };

  const setStatus = (text, tooltip) => {
    const item = ensureStatusBar();
    item.text = text;
    item.tooltip = tooltip || 'agent_go';
    item.command = 'agent-go.showQueue';
  };

  // ---- AC-2: 状态栏任务队列计数 ----
  async function refreshQueueStatus() {
    try {
      const c = await ensureClient();
      const result = await c.listTasks({ status: 'running', limit: 50 });
      const text = require('./mcpClient').AgentGoMcpClient.contentText(result);
      const running = (String(text).match(/running/gi) || []).length;
      setStatus(`$(sync) AGo ${running}`, `agent_go 运行中任务 ${running} 个（点击查看队列）`);
    } catch (err) {
      setStatus('$(circle-slash) AGo', `agent_go 不可达：${err.message}`);
    }
  }

  // ---- AC-1: 选区一键提交工单 ----
  async function submitSelection() {
    const editor = vscode.window.activeTextEditor;
    if (!editor) {
      vscode.window.showErrorMessage('agent_go：没有活动编辑器');
      return;
    }
    const selection = editor.document.getText(editor.selection);
    const wsFolder = vscode.workspace.workspaceFolders && vscode.workspace.workspaceFolders[0];
    if (!wsFolder) {
      vscode.window.showErrorMessage('agent_go：请先打开工作区（run_task 的 repo 取工作区根目录）');
      return;
    }
    const desc = await vscode.window.showInputBox({
      prompt: 'agent_go 工单描述（选区将作为上下文附带）',
      placeHolder: '例如：为该函数补充边界条件测试，先红后绿',
      ignoreFocusOut: true,
    });
    if (!desc) return;

    const c = cfg();
    const fullTask = selection ? `${desc}\n\n相关代码（${editor.document.uri.fsPath}）:\n\`\`\`\n${selection}\n\`\`\`` : desc;
    try {
      await ensureClient();
      const result = await c.runTask({
        repo: wsFolder.uri.fsPath,
        task: fullTask,
        accept_tests: c.get('acceptTests', true),
        wait: false,
      });
      const taskId = extractTaskId(result);
      vscode.window.showInformationMessage(
        `agent_go 工单已受理：${taskId || '(见 MCP 响应)'} —— 可在状态栏跟踪进度`);
      refreshQueueStatus();
    } catch (err) {
      vscode.window.showErrorMessage(`agent_go 提交失败：${err.message}`);
    }
  }

  function extractTaskId(result) {
    const text = require('./mcpClient').AgentGoMcpClient.contentText(result);
    const m = String(text).match(/task[-_]?20\d{6}[-\d]*[0-9a-f]*/i);
    return m ? m[0] : '';
  }

  // ---- AC-3: 队列 QuickPick ----
  async function showQueue() {
    try {
      const c = await ensureClient();
      const result = await c.listTasks({ status: 'all', limit: 20 });
      const text = AgentGoMcpClient.contentText(result);
      const lines = String(text).split('\n').filter((l) => l.trim());
      const picks = lines.slice(0, 20).map((l) => ({ label: l.slice(0, 120) }));
      const chosen = await vscode.window.showQuickPick(picks, {
        placeHolder: 'agent_go 任务队列（选择一行查看详情）',
      });
      if (chosen) {
        const idMatch = chosen.label.match(/task[-_]?20\S*/i);
        if (idMatch) await showTaskDetail(idMatch[0]);
      }
    } catch (err) {
      vscode.window.showErrorMessage(`agent_go 队列获取失败：${err.message}`);
    }
  }

  // ---- AC-4: 任务详情 ----
  async function showTaskDetail(taskId) {
    try {
      const c = await ensureClient();
      const result = await c.inspectTask(taskId, { include_log_tail: true, log_lines: 30 });
      const doc = await vscode.workspace.openTextDocument({
        content: AgentGoMcpClient.contentText(result),
        language: 'plaintext',
      });
      await vscode.window.showTextDocument(doc);
    } catch (err) {
      vscode.window.showErrorMessage(`agent_go 详情获取失败：${err.message}`);
    }
  }

  // ---- AC-5: 轮询开关 ----
  function startPolling() {
    const sec = cfg().get('pollIntervalSec', POLL_DEFAULT_SEC);
    stopPolling();
    if (sec > 0) {
      pollTimer = setInterval(refreshQueueStatus, sec * 1000);
      context.subscriptions.push({ dispose: stopPolling });
      refreshQueueStatus();
    }
  }
  function stopPolling() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  }

  context.subscriptions.push(
    vscode.commands.registerCommand('agent-go.submitSelection', submitSelection),
    vscode.commands.registerCommand('agent-go.showQueue', showQueue),
    vscode.commands.registerCommand('agent-go.refreshStatus', refreshQueueStatus),
    vscode.commands.registerCommand('agent-go.togglePolling', () => {
      if (pollTimer) { stopPolling(); setStatus('$(sync) AGo ⏸', 'agent_go 轮询已暂停'); }
      else startPolling();
    }),
  );

  setStatus('$(sync) AGo', 'agent_go 就绪（点击查看队列）');
  startPolling();
}

function deactivate() {}

module.exports = { activate, deactivate };
