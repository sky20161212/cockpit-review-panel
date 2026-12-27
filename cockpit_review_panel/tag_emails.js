// The local roster and its real tag names live only in this dialog.
const tagEmailDialog = (() => {
 const actions = new Set(['tagEmails', 'emailTags', 'emailTxt', 'emailCleanupPreview', 'emailCleanupBack', 'emailCleanup'])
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

 function discard() {
  if (current) current.items.clear()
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

 function mayClean(item) {
  return !$('emailDomain').value && env.writesEnabled && item?.cleanup === true && protectedLabels.has(item.label)
 }

 function selectedScope(item) {
  const key = $('emailDomain').value
  return key ? item?.domains?.find(domain => domain.key === key) : item
 }

 function updateDomains(session, previousDomain) {
  const item = session.items.get($('emailTag').value)
  const menu = $('emailDomain')
  menu.replaceChildren(new Option('全部邮箱域名', ''))
  for (const domain of item?.domains ?? []) {
   menu.add(new Option(`@${domain.domain}（${fmt(domain.emails)}）`, domain.key))
   if (domain.domain === previousDomain) menu.value = domain.key
  }
  $('emailDomainLabel').hidden = menu.hidden = !item
  selectionChanged(session)
 }

 function controls(session) {
  const item = session.items.get($('emailTag').value)
  const scope = selectedScope(item)
  const busy = session.busy
  $('emailTag').disabled = busy || !session.items.size
  $('emailDomain').disabled = busy || !item?.domains?.length
  $('emailFormat').disabled = busy || session.confirming || !scope?.emails
  $('emailListButton').disabled = busy
  $('emailConsent').disabled = busy || session.needsRefresh || !scope?.emails || session.confirming
  $('emailDownload').disabled = $('emailConsent').disabled || !$('emailConsent').checked
  $('emailCleanupSection').hidden = !mayClean(item)
  $('emailCleanupStart').hidden = session.confirming
  $('emailCleanupStart').disabled = busy
  $('emailCleanupConfirm').hidden = !session.confirming
  $('emailCleanupApply').disabled = busy
  $('emailCleanupBack').disabled = busy
 }

 function selectionChanged(session) {
  session.confirming = false
  $('emailConsent').checked = false
  const item = session.items.get($('emailTag').value)
  const scope = selectedScope(item)
  const preview = $('emailPreview')
  preview.hidden = !scope
  preview.textContent = ''
  $('emailCleanupScope').textContent = ''
  if (scope) {
   preview.innerHTML = kv([
    [$('emailDomain').value ? '域名内账号' : '标签内账号', fmt(scope.members)],
    ['可导出邮箱（去重）', fmt(scope.emails)], ['跳过 API Key', fmt(scope.apiKeys)],
    ['缺少有效邮箱', fmt(scope.invalid)], ['重复邮箱', fmt(scope.duplicates)]
   ])
   if (!scope.emails) preview.append('当前选择没有可导出的邮箱。')
  }
  controls(session)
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
  const session = current = {items: new Map(), busy: false, confirming: false, needsRefresh: false}
  const body = `
   <p>从本机当前名册选择标签和邮箱域名，按邮箱去重后导出 TXT。自定义标签名可能包含姓名、邮箱或团队名。</p>
   <div id="emailTools">
    <div class="inline">${btn('emailTags','查看本机真实标签','eye','btn tiny','id="emailListButton"')}</div>
    <div id="emailPicker" hidden>
     <label for="emailTag">选择标签</label>
     <select id="emailTag"><option value="">请选择一个标签</option></select>
     <label id="emailDomainLabel" for="emailDomain" hidden>邮箱域名</label>
     <select id="emailDomain" hidden disabled><option value="">全部邮箱域名</option></select>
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
  $('emailTag').onchange = () => updateDomains(session)
  $('emailDomain').onchange = () => selectionChanged(session)
  $('emailFormat').onchange = () => formatChanged(session)
  $('emailConsent').onchange = () => controls(session)
  $('emailListButton').focus()
 }

 async function list(session, message = '') {
  const menu = $('emailTag')
  const item = session.items.get(menu.value)
  const previousChoice = item?.choiceId
  const previousDomain = selectedScope(item)?.domain
  session.busy = true
  session.items.clear()
  menu.replaceChildren(new Option('请选择一个标签', ''))
  updateDomains(session)
  $('emailStatus').textContent = message + '正在读取本机标签…'
  try {
   const result = await api('emailTags', {confirm: 'list-local-tags'})
   if (!visible(session)) return
   for (const item of result.items) {
    // Option sets its text as plain text, including any HTML in a custom name.
    menu.add(new Option(item.label, item.key))
    session.items.set(item.key, item)
    if (previousChoice && item.choiceId === previousChoice) menu.value = item.key
   }
   session.needsRefresh = false
   $('emailPicker').hidden = !session.items.size
   $('emailStatus').textContent = message + (session.items.size ? '' : '当前名册没有可选标签。')
  } catch (error) {
   if (!visible(session)) return
   session.items.clear()
   menu.replaceChildren()
   $('emailPicker').hidden = true
   $('emailStatus').textContent = message + errorText(error, '无法读取本机标签。') + '请刷新标签列表。'
  } finally {
   if (visible(session)) {
    session.busy = false
    $('emailListButton').textContent = '刷新标签列表'
    updateDomains(session, previousDomain)
    if (previousDomain && menu.value && !$('emailDomain').value) {
     $('emailStatus').textContent += '原邮箱域名已不在此标签中，已改为全部域名，请重新核对。'
    }
    if (!message && session.items.size) menu.focus()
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
  const scope = selectedScope(session.items.get($('emailTag').value))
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
    $('emailConsent').checked = false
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
  const key = $('emailTag').value
  if (!session.confirming || !mayClean(session.items.get(key)) || cleanupPending) return
  session.busy = cleanupPending = true
  controls(session)
  $('emailStatus').textContent = '正在核验授权并清理已恢复账号的所选标签…'
  let message
  try {
   const r = await api('emailCleanup', {key, confirm: 'clean-recovered-tag'})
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
   case 'emailTxt': return downloadTxt(session)
   case 'emailCleanup': return cleanup(session)
   case 'emailCleanupPreview': {
    const item = session.items.get($('emailTag').value)
    if (!mayClean(item)) return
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
