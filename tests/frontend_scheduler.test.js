'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const staticDir = path.resolve(__dirname, '..', 'zero_agent', 'frontends', 'desktop', 'static');
const app = fs.readFileSync(path.join(staticDir, 'app.js'), 'utf8');
const adapter = fs.readFileSync(path.join(staticDir, 'za-web.js'), 'utf8');

// Exercise slash dispatch through the browser adapter, capturing the text a
// user sees. Only supply the HTTP responses, not a second command dispatcher.
function renderer(respond) {
  const messages = [];
  const location = { protocol: 'http:', host: 'localhost:14168', hash: '' };
  const context = vm.createContext({
    window: { location }, location, URLSearchParams, navigator: { platform: 'test' },
    localStorage: { getItem: () => null },
    document: { createElement: () => ({}) },
    container: {
      classList: { contains: () => false, remove() {} }, scrollTo() {},
      appendChild(node) { messages.push(node.textContent); },
    },
    fetch: async (url, options) => {
      const data = respond(new URL(url).pathname, options.body && JSON.parse(options.body));
      return { ok: data.ok, text: async () => JSON.stringify(data) };
    },
  });
  vm.runInContext(adapter, context);
  vm.runInContext(app.slice(0, app.indexOf('// ─── Bridge events')), context);
  vm.runInContext('messagesEl = container;', context);
  return async (command) => {
    messages.length = 0;
    await context.handleSlash(command);
    return messages.join('\n');
  };
}

test('scheduler status separates delivery from execution and explains manual handling', async () => {
  const run = renderer((route) => {
    assert.equal(route, '/scheduler');
    return {
      ok: true, running: true, pid: 42,
      tasks: [
        { name: 'daily', enabled: true, schedule: '09:00', run_id: 'run A  report', status: 'success',
          verification: 'verified', delivery_status: 'unknown', delivery_attempts: 1, target: 'owner' },
        { name: 'weekly', enabled: true, run_id: 'run-B', status: 'success', verification: 'verified',
          delivery_status: 'retry', delivery_attempts: 2, next_delivery_at: 1735689600 },
        { name: 'manual', run_id: 'run-C', status: 'success', verification: 'failed',
          delivery_status: 'blocked', delivery_attempts: 0, delivery_error: 'report changed' },
        { name: 'unused', enabled: false },
      ],
      waiting: [{ name: 'approval', run_id: 'run-D', wait_id: 'w4', kind: 'approval', question: 'Proceed?' }],
    };
  });
  const status = await run('/scheduler');
  assert.match(status, /running \(pid 42\)/);
  assert.match(status, /daily: enabled, 09:00/);
  assert.match(status, /run=run A  report.*execution=success.*verification=verified.*delivery=unknown.*attempts=1.*target=owner/);
  assert.match(status, /check.*destination/i);
  assert.match(status, /\/scheduler resolve 1 run A  report sent\|unsent/);
  assert.match(status, /delivery=retry.*attempts=2.*2025-01-01/);
  assert.match(status, /verification=failed.*delivery=blocked.*attempts=0.*report changed/);
  assert.doesNotMatch(status, /resolve \d+ run-[BC]|undefined/);
  assert.match(status, /unused: disabled/);
  assert.match(status, /wait=w4.*Proceed\?/);
  assert.match(status, /\/scheduler runs \[task\]/);
});

test('history and decisions are shown as local system messages, not agent prompts', async () => {
  const run = renderer((route, body) => {
    assert.equal(route, '/slash/resolve');
    assert.equal(body.command, '/scheduler');
    switch (body.args) {
      case 'runs morning':
        return { ok: true, message: 'morning run=run-A delivery=unknown' };
      case 'resolve 1 run A  report sent':
        return { ok: true, message: 'Delivery decision queued for the scheduler.' };
      case 'resolve 2 run-B unsent':
        return { ok: false, error: 'No unknown delivery for this run.' };
      default:
        throw new Error('Unexpected command: ' + body.args);
    }
  });
  assert.match(await run('/scheduler runs morning'), /run=run-A delivery=unknown/);
  assert.match(await run('/scheduler resolve 1 run A  report sent'), /decision queued/);
  assert.match(await run('/scheduler resolve 2 run-B unsent'), /No unknown delivery/);
  assert.match(await run('/scheduler help'), /resolve <attempt> <run_id> sent\|unsent/);
});
