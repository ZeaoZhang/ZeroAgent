'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const read = name => fs.readFileSync(path.resolve(__dirname, '../zero_agent/frontends/desktop/static', name), 'utf8');
const adapter = read('za-web.js');
const app = read('app.js');

// Drive the toolbar and rendered buttons through the real authenticated adapter.
// The DOM double treats text literally, and deliberately provides no HTML parser.
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.events = {}; }
  set textContent(text) { this.replaceChildren(String(text)); }
  get textContent() { return this.children.map(c => typeof c === 'string' ? c : c.textContent).join(''); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(name, value) { this[name] = String(value); }
  addEventListener(name, fn) { this.events[name] = fn; }
  click() { if (!this.disabled) return this.events.click(); }
  focus() {}
  showModal() { this.open = true; }
  close() { this.open = false; this.events.close?.(); }
  buttons() {
    if (this.tag === 'button') return [this];
    return this.children.flatMap(child => child.buttons?.() || []);
  }
}

function workbench(snapshot, act) {
  const calls = [];
  const ids = new Map(Array.from(read('index.html').matchAll(/<(\w+)[^>]*\bid="([^"]+)"/g),
    ([, tag, id]) => [id, new Element(tag)]));
  const get = id => ids.get(id);
  const location = { protocol: 'http:', host: '127.0.0.1:19001', hash: '' };
  const context = vm.createContext({
    window: { location, sessionStorage: { getItem: () => 'test-only' } }, location,
    document: { getElementById: get, createElement: tag => new Element(tag) },
    navigator: { platform: 'test' }, localStorage: { getItem: () => null },
    WebSocket: class { addEventListener() {} }, URLSearchParams,
    async fetch(url, init) {
      const body = init.body && JSON.parse(init.body);
      const route = new URL(url).pathname;
      if (route !== '/status') calls.push([url, init.method || 'GET', init.headers.Authorization, body]);
      const data = route === '/status' ? { ok: true } : route === '/workbench/action' ? await act(body)
        : { ok: true, runs: [], memory: [], mcp: [], skills: [], diagnostics: [], ...await snapshot() };
      return { ok: data.ok, status: data.ok ? 200 : 409, text: async () => JSON.stringify(data) };
    },
  });
  vm.runInContext(adapter, context);
  vm.runInContext(app.slice(0, app.indexOf('// ─── Bridge events')), context);
  context.initWorkbench();
  const buttons = label => [get('workbench-nav'), get('workbench-content')]
    .flatMap(el => el.buttons()).filter(el => el.textContent === label && !el.disabled);
  return { get, calls, buttons, click: label => buttons(label)[0].click(),
    text: () => get('workbench-content').textContent, open: () => get('workbench-btn').click() };
}

test('only uncertain deliveries offer resolution; allowing a retry requires explicit confirmation', async () => {
  let delivery = 'unknown';
  const ui = workbench(() => ({ runs: [
    { name: '<img src=x>', run_id: 'run/A', status: 'success', verification: 'verified', delivery_status: delivery,
      target: 'owner', delivery_attempts: 1, _report: 'private-path' },
    { name: 'draft', run_id: 'run/B', status: 'success', verification: 'failed', delivery_status: 'blocked' },
  ] }), () => { delivery = 'sent'; return { ok: true, message: 'Queued', result: {} }; });
  await ui.open();
  assert.deepEqual(ui.calls[0], ['http://127.0.0.1:19001/workbench', 'GET', 'Bearer test-only', undefined]);
  assert.match(ui.text(), /<img src=x>.*执行.*success.*验证.*verified.*投递.*unknown.*owner/s);
  assert.doesNotMatch(ui.text(), /private-path/);
  assert.equal(ui.buttons('标记已送达').length, 1);
  ui.click('标记未送达');
  assert.match(ui.get('workbench-warning').textContent, /重复/);
  ui.get('workbench-cancel').click();
  assert.equal(ui.calls.length, 1);
  ui.click('标记未送达');
  await ui.get('workbench-accept').click();
  assert.deepEqual(ui.calls[1], ['http://127.0.0.1:19001/workbench/action', 'POST', 'Bearer test-only',
    { action: 'resolve', run_id: 'run/A', decision: 'unsent', expected_attempt: 1 }]);
  assert.match(ui.text(), /投递.*sent/);
  assert.equal(ui.buttons('标记未送达').length, 0);
});

test('only the current uncertain attempt can be shown as queued', async () => {
  let delivery = 'unknown';
  let pending = false;
  const ui = workbench(() => ({ runs: [{ name: 'report', run_id: 'R', status: 'success', is_current: true,
    delivery_status: delivery, delivery_attempts: 1, pending_decision: pending }] }), body => {
    pending = body.expected_attempt === 1;
    return { ok: pending };
  });
  await ui.open();
  ui.click('标记已送达');
  await ui.get('workbench-accept').click();
  assert.equal(ui.buttons('标记已送达').length, 0);
  assert.match(ui.text(), /等待调度器/);
  delivery = 'blocked';
  pending = false;
  await ui.get('workbench-refresh').click();
  assert.match(ui.text(), /待处理 · 1.*投递 blocked/s);
  assert.doesNotMatch(ui.text(), /等待调度器/);
});

test('undo explains deletion, suppresses duplicate submissions and reloads conflicts without leaking errors', async () => {
  let conflict;
  const change = { id: 'C1', path: 'memo.md', before: null, after: '<script>text</script>', source: 'write', task_id: 'T1' };
  const ui = workbench(() => ({ memory: [change] }), () => new Promise(resolve => { conflict = resolve; }));
  await ui.open();
  ui.click('记忆历史');
  assert.match(ui.text(), /memo\.md.*write.*T1.*<script>text<\/script>/s);
  ui.click('撤销');
  assert.match(ui.get('workbench-warning').textContent, /删除/);
  const pending = ui.get('workbench-accept').click();
  ui.get('workbench-accept').click();
  assert.deepEqual(ui.calls.slice(1).map(call => call[3]), [{ action: 'undo', id: 'C1' }]);
  change.after = 'updated';
  change.undoable = false;
  conflict({ ok: false, error: 'private detail' });
  await pending;
  assert.match(ui.get('workbench-status').textContent, /冲突/);
  assert.doesNotMatch(ui.get('workbench-status').textContent, /private detail/);
  assert.match(ui.text(), /updated/);
  assert.equal(ui.buttons('撤销').length, 0);
});

test('organize previews changes without writing and discards the preview on refresh', async () => {
  const ui = workbench(() => ({}), body => ({ ok: true, result: { dry_run: !body.apply,
    changes: [{ path: 'note.md', removed: 2, reason: 'duplicate' }], skipped: [], extra: 'private' } }));
  await ui.open();
  ui.click('记忆历史');
  await ui.click('预览整理');
  assert.deepEqual(ui.calls[1][3], { action: 'organize', apply: false });
  assert.match(ui.text(), /note\.md.*2.*duplicate/);
  assert.doesNotMatch(ui.text(), /private/);
  await ui.get('workbench-refresh').click();
  assert.equal(ui.buttons('应用整理').length, 0);
  await ui.click('预览整理');
  ui.click('应用整理');
  await ui.get('workbench-accept').click();
  assert.deepEqual(ui.calls.filter(call => call[3]).at(-1)[3], { action: 'organize', apply: true });
  assert.equal(ui.buttons('应用整理').length, 0);
});

test('skills require compatibility to enable; MCP and diagnostics display public fields only', async () => {
  let enabled = false;
  const ui = workbench(() => ({
    skills: [{ name: 'new', enabled, version: '2', compatible: true },
      { name: 'old', enabled: false, version: '1', compatible: false }],
    mcp: [{ name: 'docs', enabled: true, transport: 'http', authorized: false, url: 'private' }],
    diagnostics: [{ name: 'config', status: 'warn', detail: 'missing model', debug: 'private' }],
  }), () => { enabled = true; return { ok: true }; });
  await ui.open();
  ui.click('技能');
  assert.equal(ui.buttons('启用').length, 1);
  ui.click('启用');
  await ui.get('workbench-accept').click();
  assert.deepEqual(ui.calls[1][3], { action: 'skill', name: 'new', enabled: true });
  assert.equal(ui.buttons('停用').length, 1);
  ui.click('MCP');
  assert.match(ui.text(), /docs.*http.*未授权/);
  assert.doesNotMatch(ui.text(), /private/);
  ui.click('设置与诊断');
  assert.match(ui.text(), /config.*warn.*missing model/);
  assert.doesNotMatch(ui.text(), /private/);
});

test('a closed panel cannot overwrite a newer snapshot when its HTTP request resolves late', async () => {
  let finish;
  const ui = workbench(() => finish ? { runs: [{ name: 'current' }] } : new Promise(resolve => { finish = resolve; }));
  const first = ui.open();
  ui.get('workbench-close').click();
  await ui.open();
  finish({ runs: [{ name: 'stale' }] });
  await first;
  assert.match(ui.text(), /current/);
  assert.doesNotMatch(ui.text(), /stale/);
});

test('pending questions appear before history and send the exact waiting occurrence', async () => {
  let sent = false;
  const ui = workbench(() => ({
    waiting: [{ name: '周报', run_id: 'r2', wait_id: 'w2', question: '选择格式',
      candidates: ['CSV'], pending_reply: sent }],
    runs: [
      { name: '周报', run_id: 'r2', status: 'waiting', is_current: true },
      { name: '周报', run_id: 'r1', status: 'failed', is_current: false },
    ],
  }), () => { sent = true; return { ok: true }; });
  await ui.open();
  assert.match(ui.text(), /待处理 · 1.*选择格式.*运行历史.*执行 failed/s);
  ui.click('CSV');
  ui.get('workbench-cancel').click();
  assert.equal(ui.calls.length, 1);
  ui.click('CSV');
  await ui.get('workbench-accept').click();
  assert.deepEqual(ui.calls[1][3], { action: 'reply', wait_id: 'w2', answer: 'CSV' });
  assert.match(ui.text(), /答复已排队/);
  assert.equal(ui.buttons('CSV').length, 0);
});

test('failed delivery shows next steps and completed reports stay in history', async () => {
  const ui = workbench(() => ({ runs: [
    { name: '已完成的报告', status: 'success', delivery_status: 'sent' },
    { name: '目标不可用', status: 'success', delivery_status: 'blocked',
      delivery_error: 'destination_changed', is_current: true },
  ] }));
  await ui.open();
  assert.match(ui.text(), /待处理 · 1.*目标不可用.*配置.*运行历史.*已完成的报告/s);
  assert.equal(ui.buttons('标记未送达').length, 0);
});

test('a scheduler read error is visible in the inbox instead of an empty-state message', async () => {
  const ui = workbench(() => ({ diagnostics: [{ name: 'runs', status: 'error', detail: '读取失败' }] }));
  await ui.open();
  assert.match(ui.text(), /运行记录.*读取失败/);
  assert.doesNotMatch(ui.text(), /暂无需要处理的任务/);
});
