const reauthDialog = (() => {
 const dialog = $('modal')
 const actions = new Set(['reauthOpen', 'reauthRefresh', 'reauthImport', 'reauthAskClear', 'reauthKeep',
  'reauthClear', 'reauthPreview', 'reauthStart', 'reauthCancel', 'reauthDownload'])
 const maxBytes = 200000
 const phases = new Map(Object.entries({
  starting: '正在准备登录', browser: '正在打开浏览器', email: '正在处理邮箱', password: '正在处理密码',
  totp: '正在处理两步验证', manual: '请在浏览器中完成登录', challenge: '请在浏览器中完成验证',
  exchanging: '正在生成授权文件', completed: '登录已结束', cancelled: '登录已取消', failed: '登录未完成'
 }))
 const rowStates = new Map(Object.entries({
  queued: '等待中', running: '登录中', waiting: '等待人工处理', succeeded: '已生成授权',
  failed: '失败', cancelled: '已取消'
 }))
 const errors = new Map(Object.entries({
  invalid_input: '清单格式有误。请检查邮箱、分隔符和列数。',
  credential_conflict: '同一邮箱有多组不同的登录资料。请核对后重新导入。',
  empty_accounts: '请先导入账号清单。', busy: '另一项登录操作正在进行，请刷新状态。',
  preview_expired: '操作预览已过期，请重新预览。', selection_changed: '账号范围已变化，请重新预览。',
  port_busy: '登录回调端口已被占用。请结束占用的登录后重试。',
  browser_missing: '无法打开登录浏览器，请检查浏览器安装。',
  dependency_missing: '登录组件不可用，请检查评估台安装。',
  login_timeout: '等待浏览器登录超时。', oauth_failed: '未能生成授权，请重新登录。',
  identity_mismatch: '浏览器登录的账号与清单账号不一致。',
  vault_invalid: '无法读取本机加密资料，请清除后重新导入。',
  no_results: '当前没有可下载的授权文件。', cancelled: '登录已取消。',
  session_invalid: '本机会话已失效，请从桌面重新打开评估台。'
 }))
 const activity = new Map(Object.entries({
  reauthRefresh: '正在刷新本机状态…', reauthImport: '正在读取清单…', reauthClear: '正在清除账号资料…',
  reauthPreview: '正在生成操作预览…', reauthStart: '正在提交登录…', reauthCancel: '正在取消登录…',
  reauthDownload: '正在生成下载…'
 }))
 let current = null
 let pending = null

 function available() { return !offline && !d?.demo }
 function visible(session) { return session === current && dialog.open && session.root === $('reauthRoot') }
 function stopPoll(session) {
  clearTimeout(session.timer)
  session.revision++
 }
 function resetInputs() {
  $('reauthText').value = ''
  $('reauthFile').value = ''
 }
 function discard() {
  if (!current) return
  stopPoll(current)
  if (current.root === $('reauthRoot')) {
   resetInputs()
   $('reauthPersist').checked = false
   if (!dialog.open) dialog.replaceChildren()
  }
  current = null
 }
 function count(value) { return Number.isSafeInteger(value) && value > 0 ? value : 0 }
 function accountLabel(row, index) {
  if (/^[0-9A-F]{10}$/.test(row?.key)) return '账号 ' + row.key
  return '账号 ' + (index + 1)
 }
 function errorText(error, fallback) { return errors.get(error?.code) || fallback }

 function controls(session) {
  const locked = session.locked
  const busy = !!session.status?.busy
  const editable = session.loaded && !locked && !busy
  for (const id of ['reauthFile', 'reauthText', 'reauthPersist', 'reauthImport', 'reauthMode']) {
   $(id).disabled = !editable
  }
  $('reauthAskClear').disabled = locked || busy || (!session.vaultInvalid && (!session.loaded || (!session.saved && !session.count)))
  $('reauthClearConfirm').hidden = !session.clearing
  $('reauthClear').disabled = locked || busy
  $('reauthPreview').disabled = !editable || !session.count || !!$('reauthText').value || !!$('reauthFile').files?.length
  $('reauthConsent').disabled = !editable || !session.preview?.ready
  $('reauthStart').disabled = $('reauthConsent').disabled || !$('reauthConsent').checked
  $('reauthRefresh').disabled = locked
  $('reauthCancel').hidden = !busy
  $('reauthCancel').disabled = locked || session.cancelRequested
  $('reauthDownload').hidden = !session.status?.canDownload
  $('reauthDownload').disabled = locked
  $('reauthSaved').textContent = session.vaultInvalid
   ? '本机加密资料无法读取，可清除或导入新清单替换。'
   : session.loaded
    ? `当前运行 ${fmt(session.count)} 个账号 · 本机加密保存 ${fmt(session.saved)} 个`
    : '本机账号清单状态未知。'
 }
 function renderPreview(session, result = null) {
  const box = $('reauthPreviewResult')
  const ready = count(result?.ready)
  session.preview = result?.nonce && ready > 0 ? {nonce: result.nonce, ready, mode: $('reauthMode').value} : null
  $('reauthConsent').checked = false
  $('reauthConsentRow').hidden = !session.preview
  $('reauthStart').hidden = !session.preview
  box.hidden = !result
  if (!result) {
   box.textContent = ''
   return
  }
  const rows = (result.rows || []).map((row, i) => `<tr><td>${esc(accountLabel(row, i))}</td>
   <td>${row.hasPassword ? '已提供' : '手动输入'}</td><td>${row.hasTotp ? '已提供' : '需要时手动处理'}</td></tr>`).join('')
  box.innerHTML = `<h3>操作预览</h3><p>待处理 ${fmt(count(result.total))} 个 · 可登录 ${fmt(ready)} 个 · 缺密码 ${fmt(count(result.missingPassword))} 个 · 缺 2FA ${fmt(count(result.missingTotp))} 个 · 未匹配 ${fmt(count(result.unmatched))} 个</p>`
   + (rows ? `<div class="reauth-table">${grid(['账号编号', '密码', '两步验证'], rows)}</div>` : '')
   + (ready ? '' : '<p>当前选定范围内没有可登录的账号。</p>')
 }
 function renderStatus(session, status) {
  session.status = status
  if (!status.busy) session.cancelRequested = false
  const total = count(status.total)
  $('reauthJob').hidden = !status.busy && !total && !status.canDownload
  const currentLabel = /^账号 [0-9A-F]{10}$/.test(status.current) ? ` · ${status.current}` : ''
  const step = (phases.get(status.step) || (status.busy ? '登录进行中' : '登录已结束')) + currentLabel
  const summary = `${step}。已处理 ${fmt(count(status.completed))} / ${fmt(total)} 个，成功 ${fmt(count(status.succeeded))} 个，失败 ${fmt(count(status.failed))} 个。`
  if ($('reauthProgress').textContent !== summary) $('reauthProgress').textContent = summary
  $('reauthHuman').hidden = !status.busy || !status.needsHuman
  $('reauthNext').hidden = !status.canDownload
  const rows = (status.rows || []).map((row, i) => {
   const rowState = rowStates.get(row.status) || '状态未知'
   const message = errors.get(row.message) || ''
   return `<tr><td>${esc(accountLabel(row, i))}</td><td>${esc(rowState)}</td><td>${esc(message)}</td></tr>`
  }).join('')
  if (session.statusRows !== rows) {
   session.statusRows = rows
   $('reauthStatusRows').innerHTML = rows ? grid(['账号编号', '状态', '说明'], rows) : ''
  }
 }
 function catalog(session, result) {
  session.count = count(result.count)
  session.saved = result.saved === true ? session.count : count(result.saved)
  session.vaultInvalid = result.invalidSaved === true
 }
 async function refresh(session) {
  session.loaded = false
  session.vaultInvalid = false
  let result
  try {
   result = await api('reauthInfo')
  } catch (error) {
   if (error?.code === 'vault_invalid' && visible(session)) {
    const status = await api('reauthStatus')
    if (visible(session)) {
     session.vaultInvalid = true
     renderStatus(session, status)
    }
   }
   throw error
  }
  if (!visible(session)) return
  catalog(session, result)
  const status = result.status || await api('reauthStatus')
  if (!visible(session)) return
  renderStatus(session, status)
  session.loaded = true
 }
 function queuePoll(session) {
  if (!visible(session) || session.locked || !session.status?.busy) return
  const revision = session.revision
  session.timer = setTimeout(async () => {
   const active = () => visible(session) && session.revision === revision
   if (!active()) return
   try {
    const status = await api('reauthStatus')
    if (!active()) return
    renderStatus(session, status)
    if (session.pollFailed) message(session, '')
    session.pollFailed = false
   } catch {
    if (!active()) return
    session.pollFailed = true
    message(session, '暂时无法读取登录进度，正在重试。', true)
   } finally {
    if (active()) {
     controls(session)
     queuePoll(session)
    }
   }
  }, 1500)
 }
 function message(session, text, error = false) {
  if (!visible(session)) return
  const box = $('reauthMessage')
  box.textContent = text
  box.classList.toggle('reauth-error', error)
 }

 async function open() {
  if (!available() || dialog.open) return
  discard()
  const body = `<div id="reauthRoot">
   <p>在弹出的浏览器中处理需要人工完成的验证码或登录步骤。清单默认仅供本次运行使用，预览和进度只显示账号编号。</p>
   <div class="reauth-feedback"><p id="reauthMessage" role="status">正在读取本机账号清单和登录状态…</p>
    ${btn('reauthRefresh', '刷新状态', 'refresh', 'textbtn', 'id="reauthRefresh" disabled')}
   </div>
   <section id="reauthJob" class="reauth-section" hidden>
    <h3>登录进度</h3><p id="reauthProgress" role="status"></p>
    <p class="reauth-attention" id="reauthHuman" hidden>请切换到弹出的浏览器，完成登录或验证码。</p>
    <div class="reauth-table" id="reauthStatusRows"></div>
    <p id="reauthNext" hidden>下载授权 JSON 后，请手动导入 Cockpit，再回到评估台的「授权」页核验恢复。清理由「授权」页的操作确认。</p>
    <div class="inline">${btn('reauthCancel', '取消登录', '', 'btn tiny', 'id="reauthCancel" hidden')}
     ${btn('reauthDownload', '下载授权 JSON', 'down', 'btn primary tiny', 'id="reauthDownload" hidden')}</div>
   </section>
   <section class="reauth-section" aria-labelledby="reauthImportTitle">
    <h3 id="reauthImportTitle">账号清单</h3>
    <p id="reauthSaved"></p>
    <label for="reauthFile">选择 TXT 或 CSV 文件</label>
    <input type="file" id="reauthFile" accept=".txt,.csv" aria-describedby="reauthFormat" disabled>
    <label for="reauthText">或粘贴账号清单</label>
    <textarea id="reauthText" rows="3" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" aria-describedby="reauthFormat" disabled></textarea>
    <p class="sub" id="reauthFormat">每行填写邮箱、密码、2FA，支持逗号、<code>----</code>、<code>|</code> 或 Tab 分隔。只填邮箱可在浏览器手动登录。使用 UTF-8，最多 200 KB。</p>
    <label class="checkLine"><input type="checkbox" id="reauthPersist" aria-describedby="reauthPersistHelp" disabled>加密保存到本机</label>
    <p class="sub" id="reauthPersistHelp">导入将替换当前清单。未勾选时，导入也会清除旧的加密资料。</p>
    <div class="inline">${btn('reauthImport', '导入清单', '', 'btn tiny', 'id="reauthImport" disabled')}
     ${btn('reauthAskClear', '清除已存资料', '', 'textbtn', 'id="reauthAskClear" disabled')}</div>
    <div id="reauthClearConfirm" class="reauth-attention" hidden>
     <p>清除当前清单和本机加密保存的账号资料？</p>
     <div class="inline">${btn('reauthKeep', '保留', '', 'btn tiny')}${btn('reauthClear', '确认清除', '', 'btn danger tiny', 'id="reauthClear"')}</div>
    </div>
   </section>
   <section class="reauth-section" aria-labelledby="reauthScopeTitle">
    <h3 id="reauthScopeTitle">登录范围</h3>
    <label class="reauth-scope" for="reauthMode">选择登录模式 <select id="reauthMode" aria-describedby="reauthModeHelp" disabled>
     <option value="dropped">仅补授权</option><option value="all">清单内全部账号</option></select></label>
    <p id="reauthModeHelp" class="sub">仅补授权时，匹配评估台当前授权异常。清单内全部账号也支持首次登录。</p>
    ${btn('reauthPreview', '预览操作', 'next', 'btn tiny', 'id="reauthPreview" disabled')}
    <div id="reauthPreviewResult" hidden></div>
    <label id="reauthConsentRow" class="checkLine reauth-attention" hidden><input type="checkbox" id="reauthConsent">我确认打开浏览器登录并生成授权文件</label>
   </section>
  </div>`
  modal('登录与补授权', body, btn('close', '关闭') + btn('reauthStart', '开始登录', 'key', 'btn primary', 'id="reauthStart" hidden disabled'))
  const session = current = {root: $('reauthRoot'), loaded: false, locked: true, revision: 0, count: 0, saved: 0}
  const changed = () => {
   if (!visible(session)) return
   renderPreview(session)
   controls(session)
  }
  $('reauthMode').onchange = changed
  $('reauthFile').onchange = changed
  $('reauthText').oninput = changed
  $('reauthConsent').onchange = () => { if (visible(session)) controls(session) }
  try {
   await pending
   if (!visible(session)) return
   await refresh(session)
   message(session, '')
  } catch (error) {
   message(session, errorText(error, '无法读取本机登录状态，请刷新。'), true)
  } finally {
   if (visible(session)) finish(session)
  }
 }

 async function importList(session) {
  const file = $('reauthFile').files?.[0]
  let text = $('reauthText').value
  const persist = $('reauthPersist').checked
  if (file && text.trim()) return message(session, '请只选择文件或粘贴清单中的一种。', true)
  if (!file && !text.trim()) return message(session, '请选择清单文件或粘贴账号清单。', true)
  resetInputs()
  $('reauthPersist').checked = false
  renderPreview(session)
  if (file) {
   if (!/\.(txt|csv)$/i.test(file.name)) return message(session, '请选择 TXT 或 CSV 文件。', true)
   if (file.size > maxBytes) return message(session, '文件超过 200 KB，请缩小清单后重试。', true)
   try { text = await file.text() } catch { return message(session, '无法读取文件，请重新选择。', true) }
   if (!visible(session)) return
  }
  if (!text.trim()) return message(session, '账号清单为空。', true)
  if (text.length > maxBytes || new TextEncoder().encode(text).length > maxBytes) {
   return message(session, '清单超过 200 KB，请缩小清单后重试。', true)
  }
  const request = api('reauthImport', {text, persist, confirm: 'import-login-accounts'})
  text = ''
  const result = await request
  if (!visible(session)) return
  catalog(session, result)
  message(session, `已导入 ${fmt(session.count)} 个账号。请选择登录范围并预览。`)
 }
 async function downloadTokens(session) {
  const {blob, headers} = await api('reauthDownload', {confirm: 'download-login-tokens'}, 'download')
  if (!visible(session)) return
  if (!blob?.size) throw Object.assign(new Error(), {code: 'no_results'})
  const filename = /filename="(cockpit-reauth(?:-[0-9-]+)?\.json)"/i.exec(headers.get('Content-Disposition') || '')?.[1]
  const url = URL.createObjectURL(blob)
  const link = document.createElement('a')
  try {
   link.href = url
   link.download = filename || 'cockpit-reauth.json'
   document.body.append(link)
   link.click()
  } finally {
   link.remove()
   setTimeout(() => URL.revokeObjectURL(url), 1000)
  }
  message(session, '已开始下载。请在 Cockpit 导入授权 JSON，再回「授权」页核验恢复。')
 }

 async function execute(session, action) {
  message(session, activity.get(action))
  session.pollFailed = false
  try {
   switch (action) {
    case 'reauthRefresh':
     renderPreview(session)
     await refresh(session)
     message(session, '')
     break
    case 'reauthImport': await importList(session); break
    case 'reauthClear': {
     session.clearing = false
     renderPreview(session)
     resetInputs()
     await api('reauthClear', {confirm: 'clear-login-accounts'})
     if (visible(session)) {
      await refresh(session)
      message(session, '已清除账号资料。')
     }
     break
    }
    case 'reauthPreview': {
     renderPreview(session)
     const result = await api('reauthPreview', {mode: $('reauthMode').value})
     if (!visible(session)) return
     renderPreview(session, result)
     message(session, '')
     break
    }
    case 'reauthStart': {
     const {nonce, ready} = session.preview
     renderPreview(session)
     const status = await api('reauthStart', {nonce, confirm: 'start-account-login'})
     if (!visible(session)) return
     renderStatus(session, typeof status?.busy === 'boolean' ? status : {busy: true, total: ready, step: 'starting'})
     message(session, '登录已提交。关闭此窗口后，登录会在本机继续。')
     break
    }
    case 'reauthCancel': {
     session.cancelRequested = true
     const status = await api('reauthCancel', {confirm: 'cancel-account-login'})
     if (visible(session)) {
      if (typeof status?.busy === 'boolean') renderStatus(session, status)
      else await refresh(session)
      message(session, '已请求取消登录。已有成功记录时，可下载对应的授权。')
     }
     break
    }
    case 'reauthDownload': await downloadTokens(session); break
   }
  } catch (error) {
   if (!visible(session)) return
   if (['reauthImport', 'reauthClear', 'reauthStart', 'reauthCancel'].includes(action) || error?.code === 'busy') {
    session.cancelRequested = false
    session.loaded = false
    try { await refresh(session) } catch { /* Keep actions disabled until the state can be read. */ }
   }
   message(session, errorText(error, '操作未能完成，请核对状态后重试。'), true)
  }
 }
 function finish(session) {
  session.locked = false
  controls(session)
  queuePoll(session)
 }
 async function run(action) {
  if (action === 'reauthOpen') return open()
  const session = current
  if (!available() || !session || !visible(session) || session.locked || pending) return
  if (action === 'reauthAskClear' || action === 'reauthKeep') {
   if ($('reauthAskClear').disabled) return
   session.clearing = action === 'reauthAskClear'
   controls(session)
   $(session.clearing ? 'reauthClear' : 'reauthAskClear').focus()
   return
  }
  const button = $(action)
  if (!button || button.disabled || button.hidden) return
  if (action === 'reauthStart' && session.preview?.mode !== $('reauthMode').value) return
  if (action === 'reauthClear' && !session.clearing) return
  if (action !== 'reauthClear') session.clearing = false
  stopPoll(session)
  session.locked = true
  controls(session)
  const operation = pending = execute(session, action)
  try { await operation } finally {
   pending = null
   if (visible(session)) {
    finish(session)
    if (action === 'reauthPreview' && session.preview) $('reauthConsent').focus()
   }
  }
 }

 dialog.addEventListener('close', () => { if (!dialog.open) discard() })
 window.addEventListener('pagehide', () => {
  if (!current) return
  dialog.close()
  discard()
 })
 return {actions, run, discard}
})()
