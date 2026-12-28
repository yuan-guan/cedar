import test from 'node:test';
import assert from 'node:assert/strict';
import { createApi, readEvents } from '../frontend/js/api.js';
import { beginDecision } from '../frontend/js/approval.js';
import { createSessions, createState } from '../frontend/js/sessions.js';
import { createKnowledgeBase } from '../frontend/js/kb.js';
import { createPreview } from '../frontend/js/preview.js';

test('SSE 支持跨字节中文、CRLF、心跳、多行 data 和无空行的最后一条消息', async () => {
  const bytes = new TextEncoder().encode(
    ': ping\r\n\r\ndata: {"type":"answer_delta",\r\ndata: "delta":"你好🌲"}\r\n\r\n' +
    'data: invalid\n\ndata: {"type":"done"}'
  );
  for (const size of [1, 7, bytes.length]) {
    const events = [];
    const stream = new ReadableStream({
      start(controller) {
        for (let i = 0; i < bytes.length; i += size) controller.enqueue(bytes.slice(i, i + size));
        controller.close();
      },
    });
    await readEvents(stream, (event) => events.push(event));
    assert.deepEqual(events, [{ type: 'answer_delta', delta: '你好🌲' }, { type: 'done' }]);
    assert.equal(stream.locked, false);
  }
});

test('旧账号的 401 不触发新账号退出，工作区请求携带编码路径', async () => {
  const state = { user: { id: 1 }, ws: '/项目 A' };
  let expired = 0;
  const api = createApi(state, () => 'token', () => expired++, async (_, options) => {
    assert.equal(options.headers.Authorization, 'Bearer token');
    assert.equal(options.headers['X-Cedar-Workspace'], encodeURIComponent('/项目 A'));
    state.user = { id: 2 };
    return Response.json({ detail: '登录已失效' }, { status: 401 });
  });
  await assert.rejects(api.req('/api/files'), /丢弃旧响应/);
  assert.equal(expired, 0);
});

test('同一批 SSE 事件处理期间切换工作区，剩余消息失效', async () => {
  const state = { ws: '/A' };
  const api = createApi(state, () => '', assert.fail, async () =>
    new Response('data: {"type":"status"}\n\ndata: {"type":"done"}\n\n'));
  const seen = [];
  await assert.rejects(api.streamChat({}, (event) => {
    seen.push(event.type);
    state.ws = '/B';
  }), /丢弃旧响应/);
  assert.deepEqual(seen, ['status']);
});

function message() {
  return {
    approval: { approvalId: 'batch', sid: 'original', done: false,
      items: [{ tool_call_id: 'a' }, { tool_call_id: 'b' }] },
    steps: [{ tcId: 'read', state: 'ok' }, { tcId: 'a', state: 'wait' }, { tcId: 'b', state: 'wait' }],
    traceClosed: false,
  };
}

const states = (m) => m.steps.map((step) => step.state);

test('逐项审批保留批次和会话，未选项拒绝，允许项等待真实结果', () => {
  const m = message();
  const decision = beginDecision(m, { a: true }, 'pick', 'other', '/A');
  assert.deepEqual(decision.body, { session_id: 'original', workspace: '/A', approval_id: 'batch',
    decisions: { a: true, b: false } });
  assert.deepEqual(states(m), ['ok', 'run', 'deny']);
  decision.finish([{ tcId: 'a', state: 'err' }]);
  assert.deepEqual(states(m), ['ok', 'err', 'deny']);
  assert.equal(m.approval.done, true);
});

test('审批提交失败恢复待确认，重新全部拒绝不触发写入', () => {
  const m = message();
  const decision = beginDecision(m, null, 'all', 's', '/A');
  assert.equal(decision.body.approve, true);
  assert.deepEqual(states(m), ['ok', 'run', 'run']);
  decision.rollback();
  assert.deepEqual(m, message());
  const deny = beginDecision(m, null, 'deny', 's', '/A');
  assert.equal(deny.body.deny, true);
  deny.finish();
  assert.deepEqual(states(m), ['ok', 'deny', 'deny']);
});

test('批准后按调用 ID 核对结果，缺失的结果不标成功', () => {
  const m = message();
  beginDecision(m, null, 'all', 's', '/A').finish([{ tcId: 'b', state: 'ok' }]);
  assert.deepEqual(states(m), ['ok', 'err', 'ok']);
});

test('会话仅为首个账号迁移旧存储，切换账号后独立恢复', () => {
  const data = new Map([['trail.store.v1', JSON.stringify({ sessions: [{ id: 'old', msgs: [] }] })]]);
  const storage = { getItem: (key) => data.get(key), setItem: (key, value) => data.set(key, value) };
  const state = createState(storage);
  const sessions = createSessions(state, assert.fail, storage);
  state.user = { id: 1 };
  sessions.loadStore();
  assert.equal(sessions.cur().id, 'old');
  sessions.cur().msgs.push(message());
  sessions.saveStore();
  sessions.cancelDiskSync();
  state.user = { id: 2 };
  sessions.loadStore();
  assert.deepEqual(sessions.cur().msgs, []);
  state.user = { id: 1 };
  sessions.loadStore();
  assert.deepEqual(sessions.cur().msgs, [message()]);
});

test('旧索引轮询不能覆盖新工作区，也不能重新启动定时器', async () => {
  let resolve;
  const old = new Promise((done) => { resolve = done; });
  const state = { ws: '/A' };
  const seen = [];
  const kb = createKnowledgeBase(state, () => state.ws === '/A' ? old : { status: 'done' }, (st) => seen.push(st));
  const pending = kb.pollKb(true);
  kb.stopKbPoll();
  state.ws = '/B';
  await kb.pollKb(true);
  resolve({ status: 'running' });
  await pending;
  assert.deepEqual(seen, [{ status: 'done' }]);
  assert.equal(state.kb.status, 'done');
});

test('预览清空后忽略仍在途的读取结果', async (t) => {
  const elements = {};
  globalThis.document = { querySelector: (key) => elements[key] ??= {} };
  t.after(() => { delete globalThis.document; });
  const state = {};
  const { preview, clearPreview } = createPreview(state, async () => ({ content: '旧文件' }));
  const pending = preview('old.txt');
  clearPreview();
  await pending;
  assert.equal(state.selContent, '');
  assert.equal(elements['#pv-name'].textContent, '未选择文件');
});

test('入口模块能在未登录时完成初始化', async (t) => {
  const elements = new Map();
  function element(id) {
    if (!elements.has(id)) elements.set(id, {
      dataset: {}, style: {}, value: '',
      classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
      setAttribute() {}, addEventListener() {}, focus() {},
    });
    return elements.get(id);
  }
  globalThis.document = {
    querySelector: element, querySelectorAll: () => [], getElementById: element,
    addEventListener() {}, documentElement: element('html'), body: element('body'),
  };
  globalThis.window = { addEventListener() {} };
  globalThis.localStorage = { getItem: () => null };
  t.after(() => {
    delete globalThis.document;
    delete globalThis.window;
    delete globalThis.localStorage;
  });
  await import('../frontend/js/app.js');
  assert.equal(window.__TRACE_UI__.state.user, null);
  const gate = element('#auth-gate');
  assert.equal(gate.hidden, false);
  gate.hidden = true;  // 避免延迟聚焦访问已清理的测试元素
});

test('计划展示状态及核验依据，转义来自工具和模型的内容', async () => {
  const { planItemHtml } = await import('../frontend/js/plan.js');
  const html = planItemHtml({ tool: 'write_file', target: '<x>', status: 'pending_verification',
    condition: '核对内容', decision: 'approved', attempts: 2, evidence: '<img src=x>' });
  assert.match(html, /待核验/);
  assert.match(html, /已批准/);
  assert.match(html, /执行 2 次/);
  assert.match(html, /&lt;img src=x&gt;/);
  assert.doesNotMatch(html, /<x>|<img/);
});

test('恢复会话后，仅在对应工作区就绪时显示可重试提示', async () => {
  const { planItemHtml, retryRequest } = await import('../frontend/js/plan.js');
  const item = { tool: 'write_file', target: 'a', status: 'failed', retryable: true, condition: '核对内容' };
  const session = { id: 's', projectPath: '/A', msgs: [{ retryId: 'snapshot', plan: { items: [item] } }] };
  const render = (ws) => planItemHtml(item, !!retryRequest(session.msgs[0], session, ws));
  assert.doesNotMatch(render(null), /可重试/);
  assert.match(render('/A'), /可重试/);
  assert.doesNotMatch(render('/B'), /可重试/);
});

test('仅最新会话结果允许重试，客户端不回传工具参数', async () => {
  const { retryRequest } = await import('../frontend/js/plan.js');
  const message = { retryId: 'snapshot', plan: { items: [{ retryable: true, content: '原文' }] } };
  const session = { id: 's', projectPath: '/A', msgs: [message] };
  assert.deepEqual(retryRequest(message, session, '/A'), { session_id: 's', workspace: '/A', retry_id: 'snapshot' });
  assert.equal(retryRequest(message, session, '/B'), null);
  session.msgs.push({ role: 'u' });
  assert.equal(retryRequest(message, session, '/A'), null);
  session.msgs.pop();
  message.plan.items[0].retryable = false;
  assert.equal(retryRequest(message, session, '/A'), null);
});

test('插件审批展示版本、文件权限、代码和参数并转义内容', async () => {
  const { approvalMetaText, approvalPreviewHtml } = await import('../frontend/js/approval.js');
  const item = { mode: 'custom', tool: 'sample', plugin_version: '1.0.0', entry: 'run', timeout: 4,
    permissions: { read: ['<target>'], network: false }, content: '{"name":"<input>"}', code: 'def run(): return "<script>"' };
  assert.match(approvalMetaText(item), /sample · v1.0.0 · 入口 run/);
  const html = approvalPreviewHtml(item);
  assert.match(html, /外部网络禁用/);
  assert.match(html, /&lt;target&gt;/);
  assert.match(html, /&lt;input&gt;/);
  assert.match(html, /&lt;script&gt;/);
  assert.doesNotMatch(html, /<target>|<input>|<script>/);
  const install = { ...item, mode: 'tool', parameters: { required: ['x'] }, proposal: { overwrite: true } };
  assert.match(approvalMetaText(install), /升级插件/);
  assert.match(approvalPreviewHtml(install), /参数定义[\s\S]*required/);
});
