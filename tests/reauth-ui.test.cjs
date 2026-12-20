const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../cockpit_review_panel/reauth.js'), 'utf8');
const appSource = fs.readFileSync(path.join(__dirname, '../cockpit_review_panel/app.js'), 'utf8');
const account = 'nobody@example.invalid';
const key = '012345ABCD';
const idle = {busy: false, total: 0, step: 'idle', rows: []};
const busy = {busy: true, total: 2, completed: 1, succeeded: 1, failed: 0, step: 'challenge', needsHuman: true,
  canDownload: true, current: '账号 ' + key, rows: [{key, status: 'succeeded'}]};
const preview = {nonce: 'test-nonce', mode: 'dropped', total: 1, ready: 1, missingPassword: 1, missingTotp: 1,
  unmatched: 0, rows: [{key, label: 'ignored label', hasPassword: false, hasTotp: false, reason: 'requires_reauth'}]};

function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return {promise, resolve};
}

function element() {
  let value = '';
  const classes = new Set();
  return {checked: false, disabled: false, hidden: false, files: [], textContent: '', innerHTML: '',
    get value() { return value; }, set value(next) { value = next; if (!next) this.files = []; },
    focus() { this.focused = true; }, classList: {toggle(name, on) { on ? classes.add(name) : classes.delete(name); }}};
}

function harness({offline = false, demo = false, count = 0, saved = 0, status = idle, handlers = {}} = {}) {
  const nodes = new Map();
  const listeners = new Map();
  const timers = new Map();
  const calls = [];
  const downloads = [];
  let nextTimer = 0;
  const dialog = {
    open: false,
    addEventListener(type, handler) { listeners.set(type, handler); },
    close() { dialog.open = false; listeners.get('close')(); },
    replaceChildren() { nodes.clear(); }
  };
  function modal(title, body, buttons) {
    assert.equal(title, '登录与补授权');
    nodes.clear();
    for (const [, id, attrs] of (body + buttons).matchAll(/\bid="(reauth\w+)"([^>]*)/g)) {
      nodes.set(id, Object.assign(element(), {hidden: /\bhidden\b/.test(attrs), disabled: /\bdisabled\b/.test(attrs)}));
    }
    nodes.get('reauthMode').value = 'dropped';
    dialog.open = true;
  }
  const defaults = {
    reauthInfo: () => ({count, saved, status}), reauthStatus: () => status, reauthPreview: () => preview,
    reauthImport: ({persist}) => ({count: 1, saved: persist ? 1 : 0}), reauthStart: () => busy,
    reauthCancel: () => (status = {...busy, busy: false, step: 'cancelled', needsHuman: false}),
    reauthClear: () => ({count: (count = 0), saved: (saved = 0)})
  };
  const context = {
    offline, d: {demo}, $: id => id === 'modal' ? dialog : nodes.get(id), fmt: String,
    esc: v => String(v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'),
    grid: (headers, rows) => `<table>${headers.join(' ')}${rows}</table>`, modal,
    btn: (action, label, icon, cls, attrs) => `<button data-act="${action}" ${attrs || ''}>${label}</button>`,
    api: async (act, args, mode) => {
      calls.push({act, args: args ? {...args} : undefined, mode});
      return (handlers[act] || defaults[act])(args, mode);
    },
    document: {body: {append() {}}, createElement: () => ({click() { downloads.push(this.download); }, remove() {}})},
    window: {addEventListener: (type, handler) => listeners.set(type, handler)},
    setTimeout(fn, delay) { timers.set(++nextTimer, {fn, delay}); return nextTimer; },
    clearTimeout: id => timers.delete(id), URL: {createObjectURL: () => 'blob:synthetic', revokeObjectURL() {}},
    TextEncoder
  };
  const controller = vm.runInNewContext(source + '\nreauthDialog', context);
  return {calls, dialog, downloads, nodes, timers, run: controller.run, close: dialog.close,
    get: id => nodes.get(id), setStatus: next => { status = next; },
    poll() {
      const [id, timer] = [...timers].find(([, t]) => t.delay === 1500);
      timers.delete(id);
      return timer.fn();
    }};
}

test('toolbar route exists and demo or offline dialogs make no requests', async () => {
  assert.match(appSource, /btn\('reauthOpen','登录与补授权','key','btn',offline\|\|d\?\.demo\?'disabled/);
  assert.match(appSource, /reauthDialog\.actions\.has\(act\)/);
  for (const opt of [{offline: true}, {demo: true}]) {
    const ui = harness(opt);
    await ui.run('reauthOpen');
    await ui.run('reauthStatus');
    assert.equal(ui.dialog.open, false);
    assert.deepEqual(ui.calls, []);
  }
});

test('clears pasted inputs immediately, sends selected persistence, and serializes double clicks', async () => {
  const request = deferred();
  const ui = harness({handlers: {reauthImport: () => request.promise}});
  await ui.run('reauthOpen');
  const text = ui.get('reauthText');
  const paste = `${account}\tpretend-password\tpretend-2fa`;
  text.value = paste;
  ui.get('reauthPersist').checked = true;
  const submitting = ui.run('reauthImport');
  assert.equal(text.value, '');
  assert.equal(ui.get('reauthPersist').checked, false);
  await ui.run('reauthImport');
  assert.equal(ui.get('reauthImport').disabled, true);
  assert.deepEqual(ui.calls.at(-1), {act: 'reauthImport', args: {text: paste, persist: true, confirm: 'import-login-accounts'}, mode: undefined});
  assert.equal(ui.calls.filter(x => x.act === 'reauthImport').length, 1);
  request.resolve({count: 1, saved: true});
  await submitting;
  assert.match(ui.get('reauthSaved').textContent, /当前运行 1 个账号 · 本机加密保存 1 个/);
  assert.equal(ui.get('reauthPreview').disabled, false);
});

test('imports TXT and CSV without changing delimiters and rejects oversized input before API', async () => {
  const ui = harness();
  await ui.run('reauthOpen');
  const file = ui.get('reauthFile');
  for (const [name, payload] of [['accounts.txt', account + '----fake----test'], ['accounts.CSV', account + ',fake,test']]) {
    file.files = [{name, size: payload.length, text: async () => payload}];
    const operation = ui.run('reauthImport');
    assert.deepEqual(file.files, []);
    await operation;
    assert.deepEqual(ui.calls.at(-1).args, {text: payload, persist: false, confirm: 'import-login-accounts'});
  }
  const callCount = ui.calls.length;
  file.files = [{name: 'huge.txt', size: 200001, text: assert.fail}];
  await ui.run('reauthImport');
  ui.get('reauthText').value = '字'.repeat(66667);
  await ui.run('reauthImport');
  assert.equal(ui.calls.length, callCount);
  assert.match(ui.get('reauthMessage').textContent, /超过 200 KB/);
  file.files = [{name: 'wrong.json', size: 12, text: assert.fail}];
  await ui.run('reauthImport');
  assert.equal(ui.calls.length, callCount);
  assert.match(ui.get('reauthMessage').textContent, /TXT 或 CSV/);
});

test('honors scope and explicit confirmation, supports manual-only login, cancellation, and partial download', async () => {
  const ui = harness({count: 1, handlers: {
    reauthDownload: () => ({blob: {size: 10}, headers: new Headers({'Content-Disposition': 'attachment; filename="cockpit-reauth-2026-12-20.json"'})})
  }});
  await ui.run('reauthOpen');
  await ui.run('reauthPreview');
  assert.equal(ui.calls.at(-1).args.mode, 'dropped');
  assert.match(ui.get('reauthPreviewResult').innerHTML, /账号 012345ABCD/);
  assert.match(ui.get('reauthPreviewResult').innerHTML, /手动输入/);
  await ui.run('reauthStart');
  assert.equal(ui.calls.at(-1).act, 'reauthPreview');

  ui.get('reauthMode').value = 'all';
  ui.get('reauthMode').onchange();
  assert.equal(ui.get('reauthStart').hidden, true);
  await ui.run('reauthPreview');
  assert.equal(ui.calls.at(-1).args.mode, 'all');
  ui.get('reauthConsent').checked = true;
  ui.get('reauthConsent').onchange();
  const start = ui.run('reauthStart');
  await ui.run('reauthStart');
  await start;
  const starts = ui.calls.filter(x => x.act === 'reauthStart');
  assert.equal(starts.length, 1);
  assert.deepEqual(starts[0].args, {nonce: 'test-nonce', confirm: 'start-account-login'});
  assert.equal(ui.get('reauthHuman').hidden, false);
  for (const id of ['reauthImport', 'reauthAskClear', 'reauthPreview', 'reauthStart']) assert.equal(ui.get(id).disabled, true);
  assert.equal(ui.get('reauthDownload').hidden, false);
  await ui.run('reauthDownload');
  assert.deepEqual(ui.downloads, ['cockpit-reauth-2026-12-20.json']);
  assert.deepEqual(ui.calls.at(-1), {act: 'reauthDownload', args: {confirm: 'download-login-tokens'}, mode: 'download'});
  await ui.run('reauthCancel');
  assert.deepEqual(ui.calls.find(x => x.act === 'reauthCancel').args, {confirm: 'cancel-account-login'});
  assert.equal(ui.get('reauthCancel').hidden, true);
  assert.equal(ui.get('reauthDownload').hidden, false);
  assert.equal(ui.get('reauthImport').disabled, false);
});

test('closing halts polling and stale in-flight status cannot overwrite a reopened dialog', async () => {
  const oldStatus = deferred();
  const ui = harness({count: 1, status: busy, handlers: {reauthStatus: () => oldStatus.promise}});
  await ui.run('reauthOpen');
  const firstPoll = ui.poll();
  ui.close();
  assert.equal(ui.timers.size, 0);
  ui.setStatus({...busy, step: 'exchanging', current: null, needsHuman: false});
  await ui.run('reauthOpen');
  assert.match(ui.get('reauthProgress').textContent, /生成授权文件/);
  oldStatus.resolve({...busy, step: 'password'});
  await firstPoll;
  assert.match(ui.get('reauthProgress').textContent, /生成授权文件/);
  assert.equal(ui.get('reauthHuman').hidden, true);
  assert.equal(ui.timers.size, 1);
  ui.close();
  assert.equal(ui.timers.size, 0);
});

test('a start receipt turns on polling and a temporarily failed poll can recover', async () => {
  let failNextPoll = true;
  const ui = harness({count: 1, handlers: {
    reauthStart: () => ({accepted: true}),
    reauthStatus: () => {
      if (failNextPoll) { failNextPoll = false; throw new Error('synthetic outage'); }
      return busy;
    }
  }});
  await ui.run('reauthOpen');
  await ui.run('reauthPreview');
  ui.get('reauthConsent').checked = true;
  ui.get('reauthConsent').onchange();
  await ui.run('reauthStart');
  assert.match(ui.get('reauthProgress').textContent, /准备登录/);
  assert.equal(ui.get('reauthImport').disabled, true);
  await ui.poll();
  assert.match(ui.get('reauthMessage').textContent, /正在重试/);
  await ui.poll();
  assert.equal(ui.get('reauthMessage').textContent, '');
  assert.equal(ui.get('reauthHuman').hidden, false);
});

test('reopening during an in-flight import reads its updated catalog once the mutation settles', async () => {
  const request = deferred();
  let count = 0;
  const ui = harness({handlers: {
    reauthInfo: () => ({count, saved: 0, status: idle}),
    reauthImport: async () => { await request.promise; return {count: ++count, saved: 0}; }
  }});
  await ui.run('reauthOpen');
  ui.get('reauthText').value = account;
  const submitting = ui.run('reauthImport');
  ui.close();
  const reopening = ui.run('reauthOpen');
  assert.equal(ui.get('reauthImport').disabled, true);
  assert.equal(ui.calls.filter(x => x.act === 'reauthInfo').length, 1);
  request.resolve();
  await Promise.all([submitting, reopening]);
  assert.match(ui.get('reauthSaved').textContent, /当前运行 1 个/);
  assert.equal(ui.get('reauthMessage').textContent, '');
  assert.equal(ui.get('reauthText').value, '');
});

test('renders fixed progress and errors, and only clears after the extra confirmation', async () => {
  const ui = harness({count: 1, saved: 1, status: {...busy, busy: false, step: account, current: account,
    rows: [{key: account, label: account, status: '<img src=x>', message: account}]},
    handlers: {reauthPreview: () => { throw new Error(`<img src="${account}">`); }}});
  await ui.run('reauthOpen');
  assert.doesNotMatch(ui.get('reauthStatusRows').innerHTML, /example\.invalid|<img/);
  assert.doesNotMatch(ui.get('reauthProgress').textContent, /example\.invalid/);
  await ui.run('reauthPreview');
  assert.match(ui.get('reauthMessage').textContent, /操作未能完成/);
  assert.doesNotMatch(ui.get('reauthMessage').textContent, /example\.invalid|<img/);
  await ui.run('reauthClear');
  assert.equal(ui.calls.at(-1).act, 'reauthPreview');
  await ui.run('reauthAskClear');
  await ui.run('reauthClear');
  assert.deepEqual(ui.calls.find(x => x.act === 'reauthClear').args, {confirm: 'clear-login-accounts'});
  assert.match(ui.get('reauthSaved').textContent, /本机加密保存 0 个/);
});

test('an unreadable saved list can be replaced or cleared after an idle status is known', async () => {
  const ui = harness({handlers: {
    reauthInfo: () => ({count: 0, saved: true, invalidSaved: true, busy: false})
  }});
  await ui.run('reauthOpen');
  assert.equal(ui.calls.at(-1).act, 'reauthStatus');
  assert.match(ui.get('reauthSaved').textContent, /本机加密资料无法读取/);
  assert.equal(ui.get('reauthAskClear').disabled, false);
  assert.equal(ui.get('reauthImport').disabled, false);
  assert.equal(ui.get('reauthPreview').disabled, true);
});
