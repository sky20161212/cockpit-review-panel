// The local roster and its real tag names live only in this dialog.
const tagEmailDialog = (() => {
 const actions = new Set(['tagEmails', 'emailTags', 'emailSelectAll', 'emailClear', 'emailPreview', 'emailTxt',
  'emailDomainClear', 'emailCleanupPreview', 'emailCleanupBack', 'emailCleanup'])
 const maxTags = 100
 const maxDomains = 100
 const protectedLabels = new Set(['需要重新授权', '需要重新导入'])
 const errors = new Map([
  ['cli_missing', '未找到 Cockpit CLI。请在「检查环境」中查看状态。'],
  ['cli_timeout', 'Cockpit CLI 响应超时。'],
  ['cli_unavailable', '无法连接 Cockpit CLI。请确认 Cockpit 已启动。'],
  ['roster_invalid', '本机名册格式异常。请在 Cockpit 中检查名册。'],
  ['adapter_missing', '未找到原生适配器。请检查面板安装。'],
  ['adapter_timeout', '原生适配器响应超时。'],
  ['adapter_unavailable', '原生适配器暂不可用。请在「检查环境」中查看状态。'],
  ['adapter_incompatible', '原生适配器版本不兼容。请检查面板安装。'],
  ['credential_invalid', '本机账号资料格式异常。请在 Cockpit 中检查资料。'],
  ['credential_conflict', '同一邮箱存在相互冲突的账号资料。请先在 Cockpit 中核对。'],
  ['format_unsupported', '所选字段无法写入三列 TXT。请检查换行、分隔符和字段末尾的短横线。'],
  ['selection_stale', '所选账号范围已变化。'],
  ['preview_expired', '标签预览已过期。'],
  ['selection_invalid', '当前选择已失效。'],
  ['empty_selection', '当前选择没有可导出的邮箱。'],
  ['write_failed', '未能确认标签清理结果。请核对列表，并重新运行只读评估。'],
  ['export_failed', '未能生成 TXT。'],
  ['unsupported_account', '所选标签含不支持此操作的账号。'],
  ['confirmation_required', '此操作需要重新确认。'],
  ['busy', '另一项本机操作正在进行，请稍候。'],
  ['session_invalid', '本机会话已失效。请从桌面重新打开面板。']
 ])
 let current = null
 let cleanupPending = false
 let startupHandled = false
 let scopeRequest = Promise.resolve()

 function discard() {
  if (current) {
   current.items.clear()
   current.inputs.clear()
   current.selected.clear()
   current.preview = null
   current.domainCounts.clear()
   current.domainInputs.clear()
   current.domainSelection?.clear()
  }
  current = null
  if ($('emailStatus')) $('modal').replaceChildren()
 }

 function visible(session) {
  return session === current && $('modal').open && !!$('emailStatus')
 }

 function errorText(error, fallback) {
  return errors.get(error?.code) || fallback
 }

 function onStartup() {
  if (startupHandled) return
  startupHandled = true
  if (env.openTagEmails === true || requestedTagEmails) open()
 }

 function cleanableItem(session) {
  if (session.selected.size !== 1 || session.domainSelection !== null || !env.writesEnabled || session.needsRefresh) return
  const item = session.items.get(session.selected.values().next().value)
  if (item?.cleanup === true && protectedLabels.has(item.label)) return item
 }

 function scopeApi(session, action, args) {
  // Keep catalog and preview keys in order even if the dialog closes mid-request.
  const request = scopeRequest.then(() => visible(session) ? api(action, args) : null)
  scopeRequest = request.then(() => {}, () => {})
  return request
 }

 function updateDomains(session) {
  const available = new Set()
  for (const key of session.selected) {
   for (const {domain} of session.items.get(key).domains ?? []) available.add(domain)
  }
  const selection = session.domainSelection
  const before = selection?.size ?? 0
  for (const domain of selection ?? []) {
   if (!available.has(domain)) selection.delete(domain)
  }
  const list = $('emailDomain')
  list.replaceChildren()
  session.domainInputs.clear()
  for (const domain of [...available].sort()) {
   const label = document.createElement('label')
   label.className = 'emailDomainChoice'
   const name = document.createElement('span')
   const count = session.domainCounts.get(domain)
   name.textContent = count === undefined ? `@${domain}` : `@${domain}（${fmt(count)}）`
   const input = document.createElement('input')
   input.type = 'checkbox'
   input.value = domain
   input.onchange = () => {
    session.domainSelection ??= new Set()
    if (input.checked) session.domainSelection.add(domain)
    else session.domainSelection.delete(domain)
    selectionChanged(session)
   }
   label.append(input, name)
   list.append(label)
   session.domainInputs.set(domain, input)
  }
  return before - (selection?.size ?? 0)
 }

 function missingDomainsMessage(session, missing) {
  if (!missing) return ''
  return `原选中的 ${fmt(missing)} 个邮箱后缀已不在所选标签中。`
   + (session.domainSelection.size ? '请重新核对。' : '请重新选择邮箱后缀。')
 }

 function controls(session) {
  const {busy, confirming, needsRefresh, selected, preview} = session
  const atLimit = selected.size >= maxTags
  for (const [key, input] of session.inputs) {
   input.checked = selected.has(key)
   input.disabled = busy || (atLimit && !input.checked)
  }
  $('emailSelectAll').disabled = busy || session.items.size > maxTags || selected.size === session.items.size
  $('emailClear').disabled = busy || !selected.size
  $('emailSelectionCount').textContent = `已选 ${fmt(selected.size)} 个标签`
  $('emailSelectionLimit').hidden = session.items.size <= maxTags
  const {domainSelection, domainInputs} = session
  const allDomains = domainSelection === null
  const domainsAtLimit = domainSelection?.size >= maxDomains
  $('emailDomainGroup').hidden = !selected.size
  $('emailDomain').hidden = !domainInputs.size
  $('emailDomainAll').checked = allDomains
  $('emailDomainAll').disabled = busy
  $('emailDomainClear').disabled = busy || domainSelection?.size === 0
  $('emailDomainCount').textContent = allDomains ? '' : `已选 ${fmt(domainSelection.size)} 个邮箱后缀`
  $('emailDomainLimit').hidden = domainInputs.size <= maxDomains
  for (const [domain, input] of domainInputs) {
   input.checked = domainSelection?.has(domain) ?? false
   input.disabled = busy || (domainsAtLimit && !input.checked)
  }
  const hasDomainScope = allDomains || domainSelection.size > 0
  $('emailPreviewButton').disabled = busy || confirming || needsRefresh || !selected.size || !hasDomainScope
  $('emailListButton').disabled = busy
  $('emailConsent').disabled = busy || needsRefresh || !preview?.emails || confirming
  $('emailFormat').disabled = $('emailConsent').disabled
  $('emailDownload').disabled = $('emailConsent').disabled || !$('emailConsent').checked
  $('emailCleanupSection').hidden = !cleanableItem(session)
  $('emailCleanupStart').hidden = session.confirming
  $('emailCleanupStart').disabled = busy
  $('emailCleanupConfirm').hidden = !session.confirming
  $('emailCleanupApply').disabled = busy
  $('emailCleanupBack').disabled = busy
 }

 function resetPreview(session) {
  session.preview = null
  session.confirming = false
  $('emailPreview').replaceChildren()
  $('emailPreview').hidden = true
  $('emailConsent').checked = false
  $('emailCleanupScope').textContent = ''
 }

 function resetDomainCounts(session) {
  session.domainCounts.clear()
  return updateDomains(session)
 }

 function selectionChanged(session, tagsChanged = false) {
  resetPreview(session)
  const status = $('emailStatus')
  status.textContent = tagsChanged ? missingDomainsMessage(session, resetDomainCounts(session)) : ''
  if (session.needsRefresh) status.textContent += '请刷新标签列表后重新核对。'
  controls(session)
 }

 function renderTags(session) {
  const list = $('emailTag')
  list.replaceChildren()
  session.inputs.clear()
  for (const item of session.items.values()) {
   const label = document.createElement('label')
   label.className = 'emailTagChoice'
   const name = document.createElement('span')
   name.textContent = item.label
   const input = document.createElement('input')
   input.type = 'checkbox'
   input.onchange = () => {
    if (input.checked) session.selected.add(item.key)
    else session.selected.delete(item.key)
    selectionChanged(session, true)
   }
   label.append(input, name)
   list.append(label)
   session.inputs.set(item.key, input)
  }
 }

 async function previewSelection(session) {
  const keys = [...session.selected]
  const domains = session.domainSelection === null ? null : [...session.domainSelection].sort()
  if (!keys.length || domains?.length === 0 || session.needsRefresh || session.confirming) return
  resetPreview(session)
  session.busy = true
  controls(session)
  $('emailStatus').textContent = '正在核对所选范围…'
  try {
   const scope = await scopeApi(session, 'emailPreview', {keys, domains, confirm: 'preview-tag-export'})
   if (!visible(session)) return
   const actual = scope?.selectedDomains
   const matchingDomains = domains === null ? actual === null
    : Array.isArray(actual) && domains.length === actual.length && domains.every((domain, index) => domain === actual[index])
   if (!scope?.key || !matchingDomains || scope.tagCount !== keys.length) {
    throw Object.assign(new Error(), {code: 'selection_invalid'})
   }
   session.preview = scope
   session.domainCounts = new Map(scope.domains.map(entry => [entry.domain, entry.emails]))
   updateDomains(session)
   const preview = $('emailPreview')
   preview.innerHTML = kv([
    [domains ? '所选域名内账号（去重）' : '所选标签内账号（去重）', fmt(scope.members)],
    ['可导出邮箱（去重）', fmt(scope.emails)], ['跳过 API Key', fmt(scope.apiKeys)],
    ['缺少有效邮箱', fmt(scope.invalid)], ['重复邮箱', fmt(scope.duplicates)]
   ])
   preview.hidden = false
   $('emailStatus').textContent = scope.emails ? '所选范围已核对。' : '当前选择没有可导出的邮箱。'
  } catch (error) {
   if (!visible(session)) return
   resetPreview(session)
   session.needsRefresh = ['selection_stale', 'selection_invalid', 'preview_expired'].includes(error?.code)
   if (session.needsRefresh) resetDomainCounts(session)
   $('emailStatus').textContent = errorText(error, '无法核对所选范围。')
    + (session.needsRefresh ? '请刷新标签列表后重新核对。' : '请重试。')
  } finally {
   if (visible(session)) {
    session.busy = false
    controls(session)
   }
  }
 }

 function formatChanged(session) {
  const credentials = $('emailFormat').value === 'credentials'
  $('emailConsent').checked = false
  $('emailFormatHint').hidden = !credentials
  $('emailConsentText').textContent = credentials
   ? '我确认下载含登录密码和 2FA 密钥的明文 TXT 文件（UTF-8）'
   : '我确认下载含完整邮箱的 TXT 文件（UTF-8）'
  controls(session)
 }

 function open() {
  if (offline || d?.demo || $('modal').open) return
  if (cleanupPending) return notify('上一次授权核验仍在进行，请稍后再打开。')
  discard()
  const session = current = {
   items: new Map(), inputs: new Map(), selected: new Set(), preview: null,
   domainSelection: null, domainCounts: new Map(), domainInputs: new Map(),
   busy: false, confirming: false, needsRefresh: false
  }
  const body = `
   <p>从本机名册勾选标签，合并账号并按邮箱去重后导出 TXT。自定义标签名可能包含姓名、邮箱或团队名。</p>
   <div id="emailTools">
    <div class="inline">${btn('emailTags','查看本机真实标签','eye','btn tiny','id="emailListButton"')}</div>
    <div id="emailPicker" hidden>
     <fieldset id="emailTagGroup">
      <legend>选择标签</legend>
      <div class="inline emailTagToolbar">
       ${btn('emailSelectAll','全选','','btn tiny','id="emailSelectAll"')}
       ${btn('emailClear','清空','','btn tiny','id="emailClear"')}
       <span id="emailSelectionCount" aria-live="polite"></span>
      </div>
      <p id="emailSelectionLimit" hidden>每次最多选择 ${maxTags} 个标签，请逐项勾选。</p>
      <div id="emailTag"></div>
     </fieldset>
     <fieldset id="emailDomainGroup" hidden>
      <legend>邮箱后缀</legend>
      <div class="inline emailTagToolbar">
       <label class="emailDomainAll"><input type="checkbox" id="emailDomainAll" checked> 全部邮箱域名</label>
       ${btn('emailDomainClear','清空后缀','','btn tiny','id="emailDomainClear"')}
       <span id="emailDomainCount" aria-live="polite"></span>
      </div>
      <p id="emailDomainLimit" hidden>每次最多指定 ${maxDomains} 个邮箱后缀。</p>
      <div id="emailDomain" hidden></div>
     </fieldset>
     <div class="inline emailPreviewActions">${btn('emailPreview','核对所选范围','ok','btn tiny','id="emailPreviewButton" disabled')}</div>
     <div id="emailPreview" hidden></div>
     <label for="emailFormat">导出格式</label>
     <select id="emailFormat" disabled>
      <option value="emails">仅邮箱</option>
      <option value="credentials">邮箱----密码----2FA密钥</option>
     </select>
     <p id="emailFormatHint" hidden>缺失字段留空。同一邮箱的资料冲突、字段含换行或 <code>----</code>、邮箱或密码以 <code>-</code> 结尾时会停止导出，避免错位。预览仅显示数量，密码和 2FA 密钥仅写入下载文件。</p>
     <label class="radioRow identity"><input type="checkbox" id="emailConsent" disabled><span id="emailConsentText">我确认下载含完整邮箱的 TXT 文件（UTF-8）</span></label>
    </div>
    <section id="emailCleanupSection" hidden>
     <h3>核验授权恢复</h3>
     <p>如有需要，Cockpit 会刷新额度。确认恢复后仅移除所选标签，证据不足的账号保留该标签。</p>
     ${btn('emailCleanupPreview','核验并清理此标签','tag','btn tiny','id="emailCleanupStart"')}
     <div id="emailCleanupConfirm" hidden>
      <p id="emailCleanupScope"></p>
      <div class="inline">${btn('emailCleanupBack','取消清理','','btn tiny','id="emailCleanupBack"')}
      ${btn('emailCleanup','确认核验并清理','','btn danger tiny','id="emailCleanupApply"')}</div>
     </div>
    </section>
    <p id="emailStatus" role="status"></p>
   </div>`
  modal('按标签导出邮箱', body, btn('close','关闭') + btn('emailTxt','下载 TXT','down','btn primary','id="emailDownload" disabled'))
  $('emailDomainAll').onchange = () => {
   session.domainSelection = $('emailDomainAll').checked ? null : new Set()
   selectionChanged(session)
  }
  $('emailFormat').onchange = () => formatChanged(session)
  $('emailConsent').onchange = () => controls(session)
  $('emailListButton').focus()
 }

 async function list(session, message = '') {
  const previousChoices = new Set([...session.selected].map(key => session.items.get(key).choiceId))
  session.busy = true
  resetPreview(session)
  resetDomainCounts(session)
  controls(session)
  $('emailStatus').textContent = message + '正在读取本机标签…'
  try {
   const result = await scopeApi(session, 'emailTags', {confirm: 'list-local-tags'})
   if (!visible(session)) return
   session.items = new Map(result.items.map(item => [item.key, item]))
   session.selected = new Set(result.items.filter(item => previousChoices.has(item.choiceId)).map(item => item.key))
   session.needsRefresh = false
   renderTags(session)
   const droppedDomains = updateDomains(session)
   const missing = previousChoices.size - session.selected.size
   $('emailPicker').hidden = !session.items.size
   const status = $('emailStatus')
   status.textContent = message + (session.items.size ? '' : '当前名册没有可选标签。')
   if (missing) status.textContent += `原选中的 ${fmt(missing)} 个标签已不在列表中，请重新核对。`
   status.textContent += missingDomainsMessage(session, droppedDomains)
  } catch (error) {
   if (!visible(session)) return
   session.needsRefresh = true
   $('emailStatus').textContent = message + errorText(error, '无法读取本机标签。') + '请刷新标签列表。'
  } finally {
   if (visible(session)) {
    session.busy = false
    $('emailListButton').textContent = '刷新标签列表'
    controls(session)
    if (!message) session.inputs.values().next().value?.focus()
   }
  }
 }

 function downloadName(headers, credentials) {
  const kind = credentials ? 'accounts' : 'emails'
  const name = /^attachment; filename="(cockpit-(?:emails|accounts)-\d{8}-\d{6}-\d{6}\.txt)"$/.exec(headers.get('Content-Disposition') || '')?.[1]
  if (name?.startsWith(`cockpit-${kind}-`)) return name
  const now = new Date()
  const pad = (n, width = 2) => String(n).padStart(width, '0')
  const date = `${pad(now.getFullYear(), 4)}${pad(now.getMonth() + 1)}${pad(now.getDate())}`
  const time = `${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`
  return `cockpit-${kind}-${date}-${time}-${pad(now.getMilliseconds() * 1000, 6)}.txt`
 }

 function downloadCount(headers, name) {
  const value = headers.get(name)
  const count = Number(value)
  return value && /^\d+$/.test(value) && Number.isSafeInteger(count) ? fmt(count) : '—'
 }

 async function downloadTxt(session) {
  const scope = session.preview
  if (!scope?.emails || !$('emailConsent').checked || session.confirming || session.needsRefresh) return
  const credentials = $('emailFormat').value === 'credentials'
  const action = credentials ? 'emailCredentialsTxt' : 'emailTxt'
  const confirm = credentials ? 'export-account-credentials' : 'export-real-emails'
  session.busy = true
  controls(session)
  $('emailStatus').textContent = '正在生成 TXT…'
  try {
   const {blob, headers} = await api(action, {key: scope.key, confirm}, 'download')
   if (!visible(session)) return
   if (!blob.size) throw Object.assign(new Error(), {code: 'empty_selection'})
   const url = URL.createObjectURL(blob)
   const link = document.createElement('a')
   try {
    link.href = url
    link.download = downloadName(headers, credentials)
    document.body.append(link)
    link.click()
   } finally {
    link.remove()
    setTimeout(() => URL.revokeObjectURL(url), 0)
   }
   $('modal').close()
   discard()
   const rows = downloadCount(headers, 'X-Cockpit-Export-Count')
   const missing = credentials
    ? `缺密码 ${downloadCount(headers, 'X-Cockpit-Missing-Password')} 行，缺 2FA 密钥 ${downloadCount(headers, 'X-Cockpit-Missing-2FA')} 行。`
    : ''
   notify(`已开始下载${credentials ? '账号资料' : '邮箱'} TXT，共 ${rows} 行。${missing}`, false, false, 10000)
  } catch (error) {
   if (visible(session)) {
    session.needsRefresh = true
    resetPreview(session)
    resetDomainCounts(session)
    $('emailStatus').textContent = errorText(error, '导出失败。') + '请刷新标签列表，核对数量后重新确认。'
   }
  } finally {
   if (visible(session)) {
    session.busy = false
    controls(session)
   }
  }
 }

 async function cleanup(session) {
  const item = cleanableItem(session)
  if (!session.confirming || !item || cleanupPending) return
  session.busy = cleanupPending = true
  controls(session)
  $('emailStatus').textContent = '正在核验授权并清理已恢复账号的所选标签…'
  let message
  try {
   const r = await api('emailCleanup', {key: item.key, confirm: 'clean-recovered-tag'})
   message = `已核验 ${fmt(r.checked)} 个，已清理 ${fmt(r.cleared)} 个，仍需处理 ${fmt(r.stillRequired)} 个，证据不足 ${fmt(r.unverified)} 个，待处理 ${fmt(r.pending)} 个。请重新运行只读评估以更新快照。`
  } catch (error) {
   message = errorText(error, '未能确认清理结果。请核对当前列表，并重新运行只读评估。')
  } finally {
   cleanupPending = false
  }
  if (visible(session)) await list(session, message)
 }

 async function run(action) {
  if (action === 'tagEmails') return open()
  const session = current
  if (!session || !visible(session) || session.busy || offline || d?.demo) return
  switch (action) {
   case 'emailTags': return list(session)
   case 'emailSelectAll':
    if (session.items.size > maxTags || session.selected.size === session.items.size) return
    session.selected = new Set(session.items.keys())
    return selectionChanged(session, true)
   case 'emailClear':
    if (!session.selected.size) return
    session.selected.clear()
    return selectionChanged(session, true)
   case 'emailDomainClear':
    if (!session.selected.size || session.domainSelection?.size === 0) return
    session.domainSelection = new Set()
    return selectionChanged(session)
   case 'emailPreview': return previewSelection(session)
   case 'emailTxt': return downloadTxt(session)
   case 'emailCleanup': return cleanup(session)
   case 'emailCleanupPreview': {
    const item = cleanableItem(session)
    if (!item) return
    session.confirming = true
    $('emailConsent').checked = false
    $('emailCleanupScope').textContent = `确认核验带有「${item.label}」的账号，并从已恢复账号移除这个标签？`
    controls(session)
    $('emailCleanupBack').focus()
    break
   }
   case 'emailCleanupBack':
    session.confirming = false
    controls(session)
    $('emailCleanupStart').focus()
    break
  }
 }

 $('modal').addEventListener('close', () => { if (!$('modal').open) discard() })
 window.addEventListener('pagehide', () => {
  if (current && $('modal').open) $('modal').close()
  discard()
 })
 return {actions, run, onStartup}
})()
