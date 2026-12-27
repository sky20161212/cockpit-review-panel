const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../cockpit_review_panel/tag_emails.js'), 'utf8');
const customLabel = '<img src=x onerror=alert(1)>';
const syntheticDomain = '<svg onload=alert(1)>';

function counts(members, emails, apiKeys = 0, invalid = 0, duplicates = 0) {
  return {members, emails, apiKeys, invalid, duplicates};
}

const outlook = {domain: 'outlook.com', ...counts(3, 2, 0, 0, 1)};
const nested = {domain: 'mail.outlook.com', ...counts(1, 1)};
const hotmail = {domain: 'hotmail.com', ...counts(2, 1, 0, 0, 1)};

function items(version = 'old', withOutlook = true) {
  const domains = withOutlook ? [outlook, nested] : [nested];
  return [
    {key: version + '-protected', choiceId: 'first-tag', label: '需要重新授权',
      ...counts(8, 5, 1, 1, 1), cleanup: true, domains},
    {key: version + '-custom', choiceId: 'second-tag', label: customLabel,
      ...counts(4, 3), domains: [...domains, hotmail, {domain: syntheticDomain, ...counts(1, 1)}]},
    {key: version + '-untagged', choiceId: 'untagged', label: '无标签账号',
      ...counts(1, 1), domains: [{domain: 'example.com', ...counts(1, 1)}]}
  ];
}

function preview({keys, domains: selectedDomains}) {
  const domains = [outlook, hotmail, nested, {domain: 'example.com', ...counts(1, 1)}];
  return {
    key: 'verified:' + keys.join('+') + ':' + (selectedDomains?.join('+') ?? 'all'),
    selectedDomains, domains, tagCount: keys.length,
    ...(selectedDomains
      ? selectedDomains.length === 1
        ? domains.find(entry => entry.domain === selectedDomains[0])
        : counts(5, 3, 0, 0, 2)
      : keys.length === 1 ? counts(8, 5, 1, 1, 1) : counts(9, 6, 1, 1, 1))
  };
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
    append(...children) { this.children.push(...children); },
    focus() {},
    replaceChildren(...children) {
      this.children = children;
      this.value = children[0]?.value ?? '';
      this.textContent = '';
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
    emailPreview: preview,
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
    kv: rows => rows.map(([label, value]) => [label, value].join(':')).join('\n'),
    btn: (action, label, icon, cls, attrs) => '<button data-act="' + action + '" ' + (attrs || '') + '>' + label + '</button>',
    modal(title, body, buttons) {
      assert.equal(title, '按标签导出邮箱');
      for (const [, id, attrs] of (body + buttons).matchAll(/\bid="(email\w+)"([^>]*)/g)) {
        nodes.set(id, Object.assign(element(), {
          hidden: /\bhidden\b/.test(attrs), disabled: /\bdisabled\b/.test(attrs), checked: /\bchecked\b/.test(attrs)
        }));
      }
      nodes.get('emailFormat').value = 'emails';
      dialog.open = true;
    },
    api: async (action, args, mode) => {
      const copy = JSON.parse(JSON.stringify(args));
      calls.push({action, args: copy, mode});
      return (handlers[action] || defaults[action])(copy);
    },
    document: {body: {append() {}}, createElement: type => type !== 'a' ? element() : {
      click() { downloads.push(this.download); }, remove() {}
    }},
    window: {addEventListener(type, handler) { listeners.set(type, handler); }},
    URL: {createObjectURL: () => 'blob:synthetic', revokeObjectURL() {}},
    setTimeout: fn => fn(),
    notify() {}
  };
  const {run} = vm.runInNewContext(source + '\ntagEmailDialog', context);
  const tags = () => nodes.get('emailTag').children;
  const domainChoices = () => nodes.get('emailDomain').children;
  return {
    calls, dialog, downloads, tags, domainChoices, get: id => nodes.get(id), run,
    async openList() { await run('tagEmails'); await run('emailTags'); },
    async preview() { assert.equal(nodes.get('emailPreviewButton').disabled, false); await run('emailPreview'); },
    check(index, checked = true) {
      const [node] = tags()[index].children;
      assert.equal(node.disabled, false);
      node.checked = checked;
      node.onchange();
    },
    checked() { return tags().map(label => label.children[0].checked); },
    checkDomain(value, checked = true) {
      const [node] = domainChoices().find(label => label.children[0].value === value).children;
      assert.equal(node.disabled, false);
      node.checked = checked;
      node.onchange();
    },
    allDomains(checked = true) {
      const node = nodes.get('emailDomainAll');
      assert.equal(node.disabled, false);
      node.checked = checked;
      node.onchange();
    },
    checkedDomains() {
      return domainChoices().map(label => label.children[0]).filter(node => node.checked).map(node => node.value);
    },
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

test('checkbox labels are text, and multiple tags and suffixes use verified union counts', async () => {
  const ui = harness();
  await ui.openList();
  assert.deepEqual(ui.tags().map(label => label.children[1].textContent), ['需要重新授权', customLabel, '无标签账号']);
  assert.ok(ui.tags().every(label => label.children[1].innerHTML === ''));
  assert.equal(ui.get('emailDomain').hidden, true);
  assert.equal(ui.get('emailDomainGroup').hidden, true);
  ui.check(0);
  ui.check(1);
  assert.match(ui.get('emailSelectionCount').textContent, /已选 2 个标签/);
  assert.equal(ui.get('emailDomain').hidden, false);
  assert.equal(ui.get('emailDomainGroup').hidden, false);
  assert.equal(ui.get('emailDomainAll').checked, true);
  assert.deepEqual(ui.domainChoices().map(label => label.children[1].textContent),
    ['@' + syntheticDomain, '@hotmail.com', '@mail.outlook.com', '@outlook.com']);
  assert.ok(ui.domainChoices().every(label => label.children[1].innerHTML === ''));
  assert.equal(ui.get('emailPreview').hidden, true);
  assert.equal(ui.get('emailConsent').disabled, true);
  await ui.run('emailTxt');
  assert.equal(ui.calls.at(-1).action, 'emailTags');

  await ui.preview();
  assert.deepEqual(ui.calls.at(-1), {
    action: 'emailPreview', args: {keys: ['old-protected', 'old-custom'], domains: null, confirm: 'preview-tag-export'}, mode: undefined
  });
  assert.match(ui.get('emailPreview').innerHTML, /所选标签内账号（去重）:9\n可导出邮箱（去重）:6/);
  assert.doesNotMatch(ui.get('emailPreview').innerHTML, /<svg|<img|@/);
  assert.ok(ui.domainChoices().some(label => label.children[1].textContent === '@outlook.com（2）'));

  ui.consent();
  ui.checkDomain('outlook.com');
  assert.equal(ui.get('emailConsent').checked, false);
  assert.equal(ui.get('emailDownload').disabled, true);
  assert.equal(ui.get('emailPreview').hidden, true);
  await ui.preview();
  assert.deepEqual(ui.calls.at(-1).args.domains, ['outlook.com']);
  assert.match(ui.get('emailPreview').innerHTML, /所选域名内账号（去重）:3\n可导出邮箱（去重）:2/);
  ui.consent();
  ui.checkDomain('hotmail.com');
  assert.equal(ui.get('emailDomainAll').checked, false);
  assert.deepEqual(ui.checkedDomains(), ['hotmail.com', 'outlook.com']);
  assert.equal(ui.get('emailConsent').checked, false);
  assert.equal(ui.get('emailPreview').hidden, true);
  await ui.preview();
  assert.deepEqual(ui.calls.at(-1).args, {
    keys: ['old-protected', 'old-custom'], domains: ['hotmail.com', 'outlook.com'], confirm: 'preview-tag-export'
  });
  assert.match(ui.get('emailPreview').innerHTML, /所选域名内账号（去重）:5\n可导出邮箱（去重）:3/);
  assert.match(ui.get('emailPreview').innerHTML, /重复邮箱:2/);
  ui.consent();
  ui.choose('emailFormat', 'credentials');
  assert.equal(ui.get('emailConsent').checked, false);
  assert.equal(ui.get('emailDownload').disabled, true);
  assert.equal(ui.get('emailFormatHint').hidden, false);

  ui.consent();
  ui.check(1, false);
  assert.deepEqual(ui.checkedDomains(), ['outlook.com']);
  assert.match(ui.get('emailStatus').textContent, /原选中的 1 个邮箱后缀已不在所选标签中/);
  assert.equal(ui.get('emailConsent').checked, false);
  assert.equal(ui.get('emailConsent').disabled, true);
  assert.equal(ui.get('emailPreview').hidden, true);
});

test('refresh retains surviving suffixes and never widens an explicit scope when they all disappear', async () => {
  let catalog = items();
  const ui = harness({emailTags: () => ({items: catalog})});
  await ui.openList();
  ui.check(0);
  ui.check(1);
  ui.checkDomain('outlook.com');
  ui.checkDomain('mail.outlook.com');
  await ui.preview();
  ui.consent();
  catalog = items('fresh');
  await ui.run('emailTags');
  assert.deepEqual(ui.checked(), [true, true, false]);
  assert.deepEqual(ui.checkedDomains(), ['mail.outlook.com', 'outlook.com']);
  assert.equal(ui.get('emailConsent').checked, false);
  assert.equal(ui.get('emailStatus').textContent, '');
  await ui.run('emailTxt');
  assert.equal(ui.calls.at(-1).action, 'emailTags');
  await ui.preview();
  assert.deepEqual(ui.calls.at(-1).args.keys, ['fresh-protected', 'fresh-custom']);
  ui.consent();

  catalog = items('newest', false).filter(item => item.choiceId !== 'second-tag');
  await ui.run('emailTags');
  assert.deepEqual(ui.checked(), [true, false]);
  assert.deepEqual(ui.checkedDomains(), ['mail.outlook.com']);
  assert.equal(ui.get('emailDomainAll').checked, false);
  assert.equal(ui.get('emailConsent').checked, false);
  assert.match(ui.get('emailStatus').textContent, /原选中的 1 个标签已不在列表中/);
  assert.match(ui.get('emailStatus').textContent, /原选中的 1 个邮箱后缀已不在所选标签中/);
  await ui.run('emailTxt');
  assert.equal(ui.calls.at(-1).action, 'emailTags');
  await ui.preview();
  assert.deepEqual(ui.calls.at(-1).args.domains, ['mail.outlook.com']);
  ui.consent();

  catalog = items('latest').filter(item => item.choiceId !== 'second-tag').map(item => ({
    ...item, domains: item.domains.filter(entry => entry.domain !== 'mail.outlook.com')
  }));
  await ui.run('emailTags');
  assert.deepEqual(ui.checkedDomains(), []);
  assert.equal(ui.get('emailDomainAll').checked, false);
  assert.match(ui.get('emailStatus').textContent, /请重新选择邮箱后缀/);
  assert.equal(ui.get('emailPreviewButton').disabled, true);
  assert.equal(ui.get('emailDownload').disabled, true);
  await ui.run('emailPreview');
  await ui.run('emailTxt');
  assert.equal(ui.calls.at(-1).action, 'emailTags');
  ui.allDomains();
  await ui.preview();
  assert.equal(ui.calls.at(-1).args.domains, null);
  ui.consent();
  await ui.run('emailTxt');
  assert.equal(ui.calls.at(-1).args.key, 'verified:latest-protected:all');
});

test('select all includes untagged, clearing invalidates consent, and the 100-tag limit preserves manual choices', async () => {
  const ui = harness();
  await ui.openList();
  assert.equal(ui.get('emailClear').disabled, true);
  await ui.run('emailSelectAll');
  assert.deepEqual(ui.checked(), [true, true, true]);
  await ui.preview();
  assert.deepEqual(ui.calls.at(-1).args.keys, ['old-protected', 'old-custom', 'old-untagged']);
  ui.consent();
  await ui.run('emailClear');
  assert.deepEqual(ui.checked(), [false, false, false]);
  assert.equal(ui.get('emailDomain').hidden, true);
  assert.equal(ui.get('emailConsent').checked, false);
  assert.equal(ui.get('emailDownload').disabled, true);
  assert.equal(ui.get('emailPreviewButton').disabled, true);

  const many = harness({emailTags: () => ({items: Array.from({length: 101}, (_, index) => ({
    ...items()[0], label: String(index), key: 'key-' + index, choiceId: 'choice-' + index
  }))})});
  await many.openList();
  assert.equal(many.get('emailSelectionLimit').hidden, false);
  assert.equal(many.get('emailSelectAll').disabled, true);
  await many.run('emailSelectAll');
  assert.ok(many.checked().every(checked => !checked));
  for (let index = 0; index < 100; index++) many.check(index);
  assert.equal(many.tags()[100].children[0].disabled, true);
  many.check(0, false);
  assert.equal(many.tags()[100].children[0].disabled, false);
  many.check(100);
  await many.preview();
  assert.equal(many.calls.at(-1).args.keys.length, 100);
  assert.ok(many.calls.at(-1).args.keys.includes('key-100'));
});

test('cleanup is limited to a single complete protected tag and uses the original tag key', async () => {
  const ui = harness();
  await ui.openList();
  ui.check(0);
  assert.equal(ui.get('emailCleanupSection').hidden, false);
  await ui.run('emailCleanupPreview');
  assert.equal(ui.get('emailCleanupConfirm').hidden, false);
  ui.check(1);
  assert.equal(ui.get('emailCleanupSection').hidden, true);
  assert.equal(ui.get('emailCleanupConfirm').hidden, true);
  await ui.run('emailCleanup');

  ui.check(1, false);
  ui.checkDomain('outlook.com');
  await ui.run('emailCleanupPreview');
  await ui.run('emailCleanup');
  assert.equal(ui.get('emailCleanupSection').hidden, true);
  assert.equal(ui.get('emailCleanupConfirm').hidden, true);
  assert.equal(ui.calls.at(-1).action, 'emailTags');

  ui.checkDomain('mail.outlook.com');
  assert.equal(ui.get('emailCleanupSection').hidden, true);
  await ui.run('emailDomainClear');
  assert.equal(ui.get('emailCleanupSection').hidden, true);
  ui.allDomains();
  assert.equal(ui.get('emailCleanupSection').hidden, false);
  await ui.preview();
  await ui.run('emailCleanupPreview');
  await ui.run('emailCleanup');
  assert.deepEqual(ui.calls.at(-2), {action: 'emailCleanup', args: {key: 'old-protected', confirm: 'clean-recovered-tag'}, mode: undefined});
});

test('both download formats use the confirmed union key and retain download isolation', async () => {
  for (const [format, domains, action, confirm] of [
    ['emails', ['hotmail.com', 'outlook.com'], 'emailTxt', 'export-real-emails'],
    ['credentials', ['hotmail.com', 'mail.outlook.com'], 'emailCredentialsTxt', 'export-account-credentials'],
    ['emails', null, 'emailTxt', 'export-real-emails']
  ]) {
    const ui = harness();
    await ui.openList();
    ui.check(0);
    ui.check(1);
    for (const domain of domains ?? []) ui.checkDomain(domain);
    await ui.preview();
    ui.choose('emailFormat', format);
    ui.consent();
    await ui.run('emailTxt');
    assert.deepEqual(ui.calls.at(-1), {
      action, args: {key: 'verified:old-protected+old-custom:' + (domains?.join('+') ?? 'all'), confirm}, mode: 'download'
    });
    assert.equal(ui.downloads.length, 1);
    assert.equal(ui.dialog.open, false);
    assert.equal(ui.get('emailDomain'), undefined);
  }
});

test('clearing suffixes stays empty and explicitly opting into all domains resets consent', async () => {
  const ui = harness();
  await ui.openList();
  ui.check(0);
  await ui.preview();
  ui.consent();
  await ui.run('emailDomainClear');
  assert.deepEqual(ui.checkedDomains(), []);
  assert.equal(ui.get('emailDomainAll').checked, false);
  assert.equal(ui.get('emailConsent').checked, false);
  assert.equal(ui.get('emailPreviewButton').disabled, true);
  assert.equal(ui.get('emailDownload').disabled, true);
  const calls = ui.calls.length;
  await ui.run('emailPreview');
  await ui.run('emailTxt');
  assert.equal(ui.calls.length, calls);
  ui.checkDomain('outlook.com');
  await ui.preview();
  ui.consent();
  ui.checkDomain('outlook.com', false);
  assert.equal(ui.get('emailDomainAll').checked, false);
  assert.equal(ui.get('emailPreviewButton').disabled, true);
  ui.allDomains();
  assert.equal(ui.get('emailPreviewButton').disabled, false);
  assert.equal(ui.get('emailDownload').disabled, true);
  await ui.preview();
  assert.equal(ui.calls.at(-1).args.domains, null);
  ui.allDomains(false);
  assert.equal(ui.get('emailPreviewButton').disabled, true);
});

test('a preview for different suffixes cannot be confirmed', async () => {
  const ui = harness({emailPreview: args => ({...preview(args), selectedDomains: null})});
  await ui.openList();
  ui.check(0);
  ui.checkDomain('outlook.com');
  await ui.preview();
  assert.equal(ui.get('emailPreview').hidden, true);
  assert.equal(ui.get('emailConsent').disabled, true);
  assert.equal(ui.get('emailDownload').disabled, true);
  assert.match(ui.get('emailStatus').textContent, /当前选择已失效/);
});

test('an expired preview or download blocks consent and requires refreshed catalog keys', async () => {
  let failPreview = true;
  const stale = code => { throw Object.assign(new Error(), {code}); };
  const ui = harness({
    emailPreview: args => failPreview ? stale('preview_expired') : preview(args),
    emailTxt: () => stale('selection_stale')
  });
  await ui.openList();
  ui.check(0);
  await ui.preview();
  assert.equal(ui.get('emailConsent').disabled, true);
  assert.equal(ui.get('emailPreviewButton').disabled, true);
  assert.match(ui.get('emailStatus').textContent, /请刷新标签列表后重新核对/);
  await ui.run('emailTags');
  failPreview = false;
  await ui.preview();
  ui.consent();
  await ui.run('emailTxt');
  assert.equal(ui.get('emailConsent').checked, false);
  assert.equal(ui.get('emailConsent').disabled, true);
  assert.equal(ui.get('emailPreviewButton').disabled, true);
  assert.equal(ui.get('emailPreview').hidden, true);
  assert.match(ui.get('emailStatus').textContent, /所选账号范围已变化/);
  assert.deepEqual(ui.downloads, []);
});

test('a closed request cannot overwrite the reopened catalog, preview, or download', async () => {
  const list = deferred();
  const pendingPreview = deferred();
  const download = deferred();
  let listCount = 0;
  let previewCount = 0;
  const ui = harness({
    emailTags: () => ++listCount === 1 ? list.promise : {items: items('fresh')},
    emailPreview: args => ++previewCount === 1 ? pendingPreview.promise : preview(args),
    emailTxt: () => download.promise
  });
  await ui.run('tagEmails');
  const oldList = ui.run('emailTags');
  await Promise.resolve();
  ui.dialog.close();
  assert.equal(ui.get('emailDomain'), undefined);
  const newList = ui.openList();
  await Promise.resolve();
  assert.equal(listCount, 1);
  list.resolve({items: items('stale')});
  await Promise.all([oldList, newList]);
  ui.check(0);
  const oldPreview = ui.preview();
  await Promise.resolve();
  assert.equal(previewCount, 1);
  assert.deepEqual(ui.calls.at(-1).args.keys, ['fresh-protected']);
  assert.equal(ui.get('emailPreviewButton').disabled, true);
  await ui.run('emailPreview');
  assert.equal(previewCount, 1);
  ui.dialog.close();
  const postPreviewList = ui.openList();
  await Promise.resolve();
  assert.equal(listCount, 2);
  pendingPreview.resolve(preview({keys: ['fresh-protected'], domains: null}));
  await Promise.all([oldPreview, postPreviewList]);
  assert.equal(ui.get('emailPreview').hidden, true);
  assert.equal(ui.get('emailConsent').disabled, true);

  ui.check(0);
  ui.checkDomain('outlook.com');
  await ui.preview();
  ui.consent();
  const oldDownload = ui.run('emailTxt');
  ui.dialog.close();
  await ui.openList();
  ui.check(0);
  assert.deepEqual(ui.checkedDomains(), []);
  assert.equal(ui.get('emailDomainAll').checked, true);
  assert.equal(ui.get('emailConsent').checked, false);
  download.resolve({blob: {size: 1}, headers: {get: () => null}});
  await oldDownload;
  assert.equal(ui.dialog.open, true);
  assert.deepEqual(ui.checkedDomains(), []);
  assert.equal(ui.get('emailDomainAll').checked, true);
  assert.deepEqual(ui.downloads, []);
});
