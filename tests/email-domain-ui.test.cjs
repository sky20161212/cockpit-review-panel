const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../cockpit_review_panel/tag_emails.js'), 'utf8');
const customLabel = '<img src=x onerror=alert(1)>';
const syntheticDomain = '<svg onload=alert(1)>';

function items(version = 'old', withOutlook = true) {
  const outlook = {key: version + '-outlook', domain: 'outlook.com', members: 3, emails: 2,
    apiKeys: 0, invalid: 0, duplicates: 1};
  const nested = {key: version + '-sub', domain: 'mail.outlook.com', members: 1, emails: 1,
    apiKeys: 0, invalid: 0, duplicates: 0};
  return [
    {key: version + '-all', choiceId: 'first-tag', label: '需要重新授权', members: 8, emails: 5,
      apiKeys: 1, invalid: 1, duplicates: 1, cleanup: true, domains: withOutlook ? [outlook, nested] : [nested]},
    {key: version + '-custom', choiceId: 'second-tag', label: customLabel, members: 1, emails: 1,
      apiKeys: 0, invalid: 0, duplicates: 0, domains: [{...nested, key: version + '-custom-sub', domain: syntheticDomain}]},
  ];
}

function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return {promise, resolve};
}

function element() {
  let content = '';
  let html = '';
  return {
    checked: false, disabled: false, hidden: false, value: '', children: [],
    get textContent() { return content; },
    set textContent(text) { content = text; html = ''; },
    get innerHTML() { return html; },
    set innerHTML(value) { html = value; content = ''; },
    append(text) { content += text; },
    focus() {},
    add(option) { this.children.push(option); },
    replaceChildren(...children) {
      this.children = children;
      this.value = children[0]?.value ?? '';
    }
  };
}

function harness(handlers = {}) {
  const nodes = new Map();
  const listeners = new Map();
  const calls = [];
  const downloads = [];
  const download = () => ({
    blob: {size: 10}, headers: {get: key => key === 'X-Cockpit-Export-Count' ? '2' : null},
  });
  const defaults = {
    emailTags: () => ({items: items()}),
    emailTxt: download,
    emailCredentialsTxt: download,
    emailCleanup: () => ({checked: 1, cleared: 0, stillRequired: 1, unverified: 0, pending: 0})
  };
  const dialog = {
    open: false,
    addEventListener(type, handler) { listeners.set(type, handler); },
    close() { this.open = false; listeners.get('close')(); },
    replaceChildren() { nodes.clear(); }
  };
  const context = {
    offline: false, d: {}, env: {writesEnabled: true}, requestedTagEmails: false,
    $: id => id === 'modal' ? dialog : nodes.get(id), fmt: String,
    kv: rows => rows.map(([label, value]) => `${label}:${value}`).join('\n'),
    btn: (action, label, icon, cls, attrs) => `<button data-act="${action}" ${attrs || ''}>${label}</button>`,
    modal(title, body, buttons) {
      assert.equal(title, '按标签导出邮箱');
      for (const [, id, attrs] of (body + buttons).matchAll(/\bid="(email\w+)"([^>]*)/g)) {
        nodes.set(id, Object.assign(element(), {hidden: /\bhidden\b/.test(attrs), disabled: /\bdisabled\b/.test(attrs)}));
      }
      nodes.get('emailFormat').value = 'emails';
      dialog.open = true;
    },
    Option: function (text, value) { Object.assign(this, {text, value}); },
    api: async (action, args, mode) => {
      calls.push({action, args: {...args}, mode});
      return (handlers[action] || defaults[action])();
    },
    document: {body: {append() {}}, createElement: () => ({click() { downloads.push(this.download); }, remove() {}})},
    window: {addEventListener(type, handler) { listeners.set(type, handler); }},
    URL: {createObjectURL: () => 'blob:synthetic', revokeObjectURL() {}},
    setTimeout: fn => fn(),
    notify() {}
  };
  const {run} = vm.runInNewContext(source + '\ntagEmailDialog', context);
  return {
    calls, dialog, downloads, get: id => nodes.get(id), run,
    async openList() { await run('tagEmails'); await run('emailTags'); },
    choose(id, value) {
      const node = nodes.get(id);
      assert.equal(node.disabled, false);
      node.value = value;
      node.onchange();
    },
    consent() {
      const node = nodes.get('emailConsent');
      assert.equal(node.disabled, false);
      node.checked = true;
      node.onchange();
    }
  };
}

test('domain options and label options are plain text, with counts for the selected scope', async () => {
  const ui = harness();
  await ui.openList();
  const tag = ui.get('emailTag');
  assert.deepEqual(tag.children.map(child => child.text), ['请选择一个标签', '需要重新授权', customLabel]);
  assert.equal(ui.get('emailDomain').hidden, true);
  assert.equal(ui.get('emailDomainLabel').hidden, true);
  ui.choose('emailTag', 'old-all');
  const domains = ui.get('emailDomain');
  assert.equal(domains.hidden, false);
  assert.equal(ui.get('emailDomainLabel').hidden, false);
  assert.equal(domains.value, '');
  assert.deepEqual(domains.children.map(child => child.text), ['全部邮箱域名', '@outlook.com（2）', '@mail.outlook.com（1）']);
  assert.match(ui.get('emailPreview').innerHTML, /标签内账号:8\n可导出邮箱（去重）:5/);

  ui.consent();
  ui.choose('emailDomain', 'old-outlook');
  assert.equal(ui.get('emailConsent').checked, false);
  assert.equal(ui.get('emailDownload').disabled, true);
  assert.match(ui.get('emailPreview').innerHTML, /域名内账号:3\n可导出邮箱（去重）:2/);
  ui.consent();
  ui.choose('emailFormat', 'credentials');
  assert.equal(ui.get('emailConsent').checked, false);
  assert.equal(ui.get('emailDownload').disabled, true);
  assert.equal(ui.get('emailFormatHint').hidden, false);

  ui.consent();
  ui.choose('emailTag', 'old-custom');
  assert.equal(domains.value, '');
  assert.equal(ui.get('emailConsent').checked, false);
  assert.deepEqual(domains.children.map(child => child.text), ['全部邮箱域名', '@' + syntheticDomain + '（1）']);
  ui.choose('emailDomain', 'old-custom-sub');
  assert.match(ui.get('emailPreview').innerHTML, /域名内账号:1/);
  assert.doesNotMatch(ui.get('emailPreview').innerHTML, /<svg|<img|@/);
  ui.choose('emailTag', 'old-all');
  assert.equal(domains.value, '');
});

test('refresh restores a surviving domain with its new key and clears consent', async () => {
  let catalog = items();
  const ui = harness({emailTags: () => ({items: catalog})});
  await ui.openList();
  ui.choose('emailTag', 'old-all');
  ui.choose('emailDomain', 'old-outlook');
  ui.consent();
  catalog = items('fresh');
  await ui.run('emailTags');
  assert.equal(ui.get('emailTag').value, 'fresh-all');
  assert.equal(ui.get('emailDomain').value, 'fresh-outlook');
  assert.equal(ui.get('emailConsent').checked, false);
  assert.equal(ui.get('emailStatus').textContent, '');
  await ui.run('emailTxt');
  assert.equal(ui.calls.at(-1).action, 'emailTags');
});

test('refresh warns when a domain disappears and requires consent before exporting the entire tag', async () => {
  let catalog = items();
  const ui = harness({emailTags: () => ({items: catalog})});
  await ui.openList();
  ui.choose('emailTag', 'old-all');
  ui.choose('emailDomain', 'old-outlook');
  ui.consent();
  catalog = items('newest', false);
  await ui.run('emailTags');
  assert.equal(ui.get('emailTag').value, 'newest-all');
  assert.equal(ui.get('emailDomain').value, '');
  assert.equal(ui.get('emailConsent').checked, false);
  assert.match(ui.get('emailPreview').innerHTML, /标签内账号:8/);
  assert.match(ui.get('emailStatus').textContent, /原邮箱域名已不在此标签中，已改为全部域名，请重新核对。/);
  await ui.run('emailTxt');
  assert.equal(ui.calls.at(-1).action, 'emailTags');
  ui.consent();
  await ui.run('emailTxt');
  assert.equal(ui.calls.at(-1).args.key, 'newest-all');
});

test('cleanup is limited to the complete tag selection', async () => {
  const ui = harness();
  await ui.openList();
  ui.choose('emailTag', 'old-all');
  assert.equal(ui.get('emailCleanupSection').hidden, false);
  await ui.run('emailCleanupPreview');
  assert.equal(ui.get('emailCleanupConfirm').hidden, false);
  ui.choose('emailDomain', 'old-outlook');
  await ui.run('emailCleanupPreview');
  await ui.run('emailCleanup');
  assert.equal(ui.get('emailCleanupSection').hidden, true);
  assert.equal(ui.get('emailCleanupConfirm').hidden, true);
  assert.equal(ui.calls.at(-1).action, 'emailTags');

  ui.choose('emailDomain', '');
  assert.equal(ui.get('emailCleanupSection').hidden, false);
  await ui.run('emailCleanupPreview');
  await ui.run('emailCleanup');
  assert.deepEqual(ui.calls.at(-2), {action: 'emailCleanup', args: {key: 'old-all', confirm: 'clean-recovered-tag'}, mode: undefined});
});

test('both download formats use the selected domain key, and the default uses the whole-tag key', async () => {
  for (const [format, key, action, confirm] of [
    ['emails', 'old-outlook', 'emailTxt', 'export-real-emails'],
    ['credentials', 'old-sub', 'emailCredentialsTxt', 'export-account-credentials'],
    ['emails', '', 'emailTxt', 'export-real-emails']
  ]) {
    const ui = harness();
    await ui.openList();
    ui.choose('emailTag', 'old-all');
    if (key) ui.choose('emailDomain', key);
    ui.choose('emailFormat', format);
    ui.consent();
    await ui.run('emailTxt');
    assert.deepEqual(ui.calls.at(-1), {action, args: {key: key || 'old-all', confirm}, mode: 'download'});
    assert.equal(ui.downloads.length, 1);
    assert.equal(ui.dialog.open, false);
    assert.equal(ui.get('emailDomain'), undefined);
  }
});

test('late list and download responses cannot restore a closed selection or affect a reopened dialog', async () => {
  const list = deferred();
  const download = deferred();
  let requests = 0;
  const ui = harness({
    emailTags: () => ++requests === 1 ? list.promise : {items: items('fresh')},
    emailTxt: () => download.promise
  });
  await ui.run('tagEmails');
  const oldList = ui.run('emailTags');
  ui.dialog.close();
  assert.equal(ui.get('emailDomain'), undefined);
  await ui.openList();
  ui.choose('emailTag', 'fresh-all');
  list.resolve({items: items('stale')});
  await oldList;
  assert.equal(ui.get('emailTag').value, 'fresh-all');

  ui.choose('emailDomain', 'fresh-outlook');
  ui.consent();
  const oldDownload = ui.run('emailTxt');
  ui.dialog.close();
  await ui.openList();
  ui.choose('emailTag', 'fresh-all');
  assert.equal(ui.get('emailDomain').value, '');
  assert.equal(ui.get('emailConsent').checked, false);
  download.resolve({blob: {size: 1}, headers: {get: () => null}});
  await oldDownload;
  assert.equal(ui.dialog.open, true);
  assert.equal(ui.get('emailDomain').value, '');
  assert.deepEqual(ui.downloads, []);
});
