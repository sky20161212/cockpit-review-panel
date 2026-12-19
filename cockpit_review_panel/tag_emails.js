// The local roster and its real tag names live only in this dialog.
const tagEmailDialog = (() => {
 const actions = new Set(['tagEmails', 'emailTags', 'emailTxt', 'emailCleanupPreview', 'emailCleanupBack', 'emailCleanup'])
 const protectedLabels = new Set(['需要重新授权', '需要重新导入'])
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

 function onStartup() {
  if (startupHandled) return
  startupHandled = true
  if (env.openTagEmails === true) open()
 }

 function mayClean(item) {
  return env.writesEnabled && item?.cleanup === true && protectedLabels.has(item.label)
 }

 function controls(session) {
  const item = session.items.get($('emailTag').value)
  const busy = session.busy
  $('emailTag').disabled = busy || !session.items.size
  $('emailListButton').disabled = busy
  $('emailConsent').disabled = busy || !item?.emails || session.confirming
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
  const preview = $('emailPreview')
  preview.hidden = !item
  preview.textContent = ''
  $('emailCleanupScope').textContent = ''
  if (item) {
   preview.innerHTML = kv([
    ['标签内账号', fmt(item.members)], ['可导出邮箱（去重）', fmt(item.emails)],
    ['跳过 API Key', fmt(item.apiKeys)], ['缺少有效邮箱', fmt(item.invalid)],
    ['重复邮箱', fmt(item.duplicates)]
   ])
   if (!item.emails) preview.append('此标签没有可导出的邮箱。')
  }
  controls(session)
 }

 function open() {
  if (offline || d?.demo || $('modal').open) return
  if (cleanupPending) return notify('上一次授权核验仍在进行，请稍后再打开。')
  discard()
  const session = current = {items: new Map(), busy: false, confirming: false}
  const body = `
   <p>从本机当前名册选择一个标签，每行导出一个邮箱。自定义标签名可能包含姓名、邮箱或团队名。</p>
   <div id="emailTools">
    <div class="inline">${btn('emailTags','查看本机真实标签','eye','btn tiny','id="emailListButton"')}</div>
    <div id="emailPicker" hidden>
     <label for="emailTag">选择标签</label>
     <select id="emailTag"><option value="">请选择一个标签</option></select>
     <div id="emailPreview" hidden></div>
     <label class="radioRow identity"><input type="checkbox" id="emailConsent" disabled><span>我确认下载含完整邮箱的 TXT 文件（UTF-8）</span></label>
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
  $('emailTag').onchange = () => selectionChanged(session)
  $('emailConsent').onchange = () => controls(session)
  $('emailListButton').focus()
 }

 async function list(session, message = '') {
  const menu = $('emailTag')
  const previousKey = menu.value
  session.busy = true
  session.items.clear()
  menu.replaceChildren(new Option('请选择一个标签', ''))
  selectionChanged(session)
  $('emailStatus').textContent = message + '正在读取本机标签…'
  try {
   const result = await api('emailTags', {confirm: 'list-local-tags'})
   if (!visible(session)) return
   for (const item of result.items) {
    // Option sets its text as plain text, including any HTML in a custom name.
    menu.add(new Option(item.label, item.key))
    session.items.set(item.key, item)
   }
   if (session.items.has(previousKey)) menu.value = previousKey
   $('emailPicker').hidden = !session.items.size
   $('emailStatus').textContent = message + (session.items.size ? '' : '当前名册没有可选标签。')
  } catch {
   if (!visible(session)) return
   session.items.clear()
   menu.replaceChildren()
   $('emailPicker').hidden = true
   $('emailStatus').textContent = message + '无法读取标签。请确认 Cockpit 已启动，再刷新列表。'
  } finally {
   if (visible(session)) {
    session.busy = false
    $('emailListButton').textContent = '刷新标签列表'
    selectionChanged(session)
    if (!message && session.items.size) menu.focus()
   }
  }
 }

 async function downloadTxt(session) {
  const key = $('emailTag').value
  if (!session.items.get(key)?.emails || !$('emailConsent').checked || session.confirming) return
  session.busy = true
  controls(session)
  $('emailStatus').textContent = '正在生成 TXT…'
  try {
   const blob = await api('emailTxt', {key, confirm: 'export-real-emails'}, true)
   if (!visible(session)) return
   if (!blob.size) {
    await list(session, '当前已无可导出的邮箱。')
    return
   }
   const url = URL.createObjectURL(blob)
   const link = document.createElement('a')
   try {
    link.href = url
    link.download = 'cockpit-emails.txt'
    document.body.append(link)
    link.click()
   } finally {
    link.remove()
    setTimeout(() => URL.revokeObjectURL(url), 0)
   }
   $('modal').close()
   discard()
   notify('已开始下载邮箱 TXT。')
  } catch {
   if (visible(session)) {
    $('emailConsent').checked = false
    $('emailStatus').textContent = '导出失败。请刷新标签列表，核对数量后重试。'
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
  } catch {
   message = '未能确认清理结果。请核对当前列表，并重新运行只读评估。'
  } finally {
   cleanupPending = false
  }
  if (visible(session)) await list(session, message)
  else notify(message)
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
