// V2 view state. Never persist the identity toggle, the selection or a confirmed export.
let env={},selected=new Set(),checkedPlan=[],rangeDays=1,modelMode='recent',modelSearch='',effortFilter='',modelFocus=-1,showIssues=false
let lastRules=null,currentSchedule=null,exportSets={},batches=[],journalItem=null,pendingRecoveryNonce=null
Object.assign(groups,{lowFloor:"池内五小时下限不足 20%",cleared:'上次已恢复清标',newAuth:'本轮新增授权标签',checkAuth:'恢复待核验',unused5:'池内近 5h 无请求',idle5:'满额且近 5h 未用',traffic5:'近 5h 有请求',idleSafe:'可关注的闲置账号',models:'分档异常',recentZero:'近 5h 无首发',no24:'近 24h 无请求',recoverable:'恢复待清标'})
const baseCriteria={shortMin:20,sampleMin:50,normalMax:2,allMax:3,hitMax:5,retestAt:5,holdAt:10,holdHit:20}
const confTone={'无样本':'muted','不足':'amber','一般':'blue','充足':'green'}
const confidenceBadge=r=>`<span title="5 小时同档首发 ${r.first} 次">${badge(r.confidence,confTone[r.confidence])}</span>`
const authBadge=r=>badge(r.authState,r.auth?'red':r.authState==='恢复待清标'?'green':r.authState==='未标记异常'?'muted':'amber')+(r.lastCleared?'<small>上次已清标</small>':r.lastAdded?'<small>本轮新补标</small>':'')+(r.probeChange?'<small>本机状态有变化</small>':'')
const needsAttention=r=>r.authState!=='未标记异常'||r.status!=='available'||!!r.lastCleared||!!r.lastAdded
const modName=g=>(g?.model||'未记录模型')+' / '+(g?.effort||'未记录档位')
const defaults=()=>env.defaults||baseCriteria
const policy=()=>d?.criteria||baseCriteria
const selectAllowed=r=>active!=='labels'||r.change
const activeRows=()=>['home','accounts','labels','auth'].includes(active)?filterRows():rs
function resetScope(){selected.clear();filters={};page=1;order='';modelFocus=-1;modelSearch='';effortFilter='';showIssues=false}
function augment(){
 selected.clear();checkedPlan=[];if(!d)return
 if(!d.days)rangeDays=1
 const all5=new Map();for(const g of d.models||[])for(const v of g.accounts)all5.set(v.key,(all5.get(v.key)||0)+v.recent.n)
 for(const r of rs){
  r.all5=d.models?(all5.get(r.key)||0):null
  r.balance=r.status==='available'&&r.h!=null&&r.w!=null?Math.min(r.h,r.w):null
  r.authState??=r.auth?'需要重新授权':r.tag.includes('需要重新')?'恢复待核实':'未标记异常'
  r.confidence??=r.first>=policy().sampleMin?'充足':r.first>=policy().shortMin?'一般':r.first?'不足':'无样本'
  r.quotaState??=r.quotaCheck;r.reliability??=r.auth?'待核实':r.suggest;r.modelAlerts??=[]
 }
}
async function togglePrivacy(){
 if(offline||!d)return
 const id=d.id,prev=show;show=!show;resetScope()
 $('main').innerHTML='<div class="empty">正在切换身份显示…</div>'
 try{await load(id);notify(show?'仅在当前本机页面显示邮箱和空间。':'已隐藏邮箱和团队名称，使用匿名编号。')}
 catch(e){show=prev;$('main').innerHTML='<div class="empty">切换失败，请从桌面重新打开。</div>';throw e}
}
function selectionBar(a){
 if(!$('selection')||offline)return
 const opts=a.filter(selectAllowed),n=opts.filter(r=>selected.has(r.key)).length
 const action=active==='labels'&&d.canApply?btn('confirm','核对并更新 '+n+' 项','tag','btn tiny primary',n?'':'disabled'):''
 $('selection').innerHTML=`<div class="bulk"><div class="inline">${btn('selectAll','全选匹配项','','textbtn',opts.length?'':'disabled')}<span>已选 <b>${n}</b> / ${opts.length}</span>${n?btn('clearSel','清空','','textbtn'):''}</div><div class="inline">${btn('subset',n?'导出所选':'导出筛选结果','down','btn tiny',a.length?'':'disabled')}${action}</div></div>`
}
const selectHead=a=>offline?'':'<th class="pick"><input type="checkbox" id="pickAll" aria-label="全选当前全部匹配项"></th>'
const selectBox=r=>offline?'':`<td class="pick"><input type="checkbox" data-key="${r.key}" aria-label="选择账号 ${r.key}" ${selected.has(r.key)?'checked':''} ${selectAllowed(r)?'':'disabled'}></td>`
function syncChecks(a){
 const el=$('pickAll');if(!el)return
 let valid=a.filter(selectAllowed),n=valid.filter(r=>selected.has(r.key)).length
 el.disabled=!valid.length;el.indeterminate=n>0&&n<valid.length;el.checked=!!n&&n===valid.length
}
function bulkSelect(on){selected.clear();if(on)for(const r of filterRows().filter(selectAllowed))selected.add(r.key);table()}
function exportDialog(preferred=''){
 const a=activeRows(),picked=a.filter(r=>selected.has(r.key))
 exportSets={all:rs,filtered:a,selected:picked}
 let scope=preferred||(picked.length?'selected':a.length&&a.length!==rs.length?'filtered':'all')
 const text={all:'全部订阅账号',filtered:'当前筛选结果',selected:'仅勾选账号'}
 const list=Object.entries(exportSets).map(([k,v])=>`<label class="radioRow"><input type="radio" name="scope" value="${k}" ${scope===k?'checked':''} ${!v.length?'disabled':''}><span>${text[k]}</span><b>${v.length} 个</b></label>`).join('')
 modal('导出 Excel',`<p>${esc(d.at)} · 仅汇总导出范围内的账号。</p><div class="radioList">${list}</div><label class="radioRow identity"><input type="checkbox" id="privateExport"><span>本机自用，包含完整邮箱与空间名称</span></label><p>默认使用匿名编号。勾选后将生成含账号身份的文件，请妥善保管。两种文件都不会包含登录凭据或请求正文。</p>`,btn('close','取消')+btn('doExport','确认导出','down','btn primary'))
}
async function doExport(){
 const scope=document.querySelector('input[name="scope"]:checked')?.value,local=$('privateExport').checked
 if(!scope||!exportSets[scope].length)return notify('请选择有效的账号范围。',true)
 const args={scope,id:d.id,identities:local?'local-confirmed':'anonymous'}
 if(scope!=='all')args.keys=exportSets[scope].map(r=>r.key)
 $('modal').close();await start('export',args)
}
function focusBanner(){
 let flagged=rs.filter(r=>r.modelAlerts.length)
 if(!flagged.length)return ''
 const top=flagged.flatMap(r=>r.modelAlerts.map(x=>({r,x}))).sort((a,b)=>b.x.fail-a.x.fail)[0]
 return `<aside class="focus"><span class="marker amber">${ico('up')}</span><div><b>${flagged.length} 个账号出现分档异常</b><span class="focusInfo">${esc(mask(top.r))}　·　${esc(top.x.text)}</span></div>${btn('diagnose:'+top.x.index,'同档对比','next','textbtn')}</aside>`
}
function fairCandidate(r){
 return r.eligible&&r.h===100&&r.all5===0&&r.w>10&&!r.modelAlerts?.length&&!['优先复测','暂缓使用'].includes(r.suggest)&&!['优先复测','暂缓使用'].includes(r.tag)
}
function candidateTable(eligible,idle){
 const comparable=eligible.filter(r=>r.balance!=null)
 if(!comparable.length||!d.models)return ''
 const best=Math.max(...comparable.map(r=>r.balance))
 const rows=[0,5,15].map(gap=>{
  const cutoff=Math.max(0,best-gap),batch=idle.filter(r=>r.balance!=null&&r.balance>=cutoff&&r.h>20&&r.w>10)
  const p=batch.filter(r=>r.plan==='Plus').length,t=batch.filter(r=>r.plan==='Team').length
  return `<tr><td>${gap?'低 '+gap+' 个百分点以内':'与最高值相同'}</td><td>≥ ${cutoff}%${d.idleGap===gap&&gap===15&&d.route==='auto'?badge('已启用','green'):''}</td><td>${p}</td><td>${t}</td><td><strong>${batch.length}</strong></td></tr>`
 }).join('')
 return card('满额闲置账号的可选范围',grid(['与最高有效余额相差','有效余额','Plus','Team','合计'],rows)+'<div class="body"><p>按通过初筛、五小时满额、周余额高于 10% 且近 5 小时无请求的账号测算。范围越宽，可供新会话选择的账号越多。实际调度还受套餐、优先级、会话绑定和服务状态影响。各行包含上方各行，不可相加。</p></div>',badge('只读模拟','blue'),'section')
}
function demandSummary(eligible,idle){
 const sample=d.sessionUsage,ranked=eligible.filter(r=>r.balance!=null)
 const work=m.map(r=>r.all5||0).sort((a,b)=>b-a),n=work.reduce((x,y)=>x+y,0),firstFive=work.slice(0,5).reduce((x,y)=>x+y,0)
 const load=n?`近 5 小时共 ${fmt(n)} 条请求，前 5 个账号承接 ${fmt(firstFive)} 条（${pc(firstFive,n,1)}）。`:'近 5 小时未记录到池内请求。'
 const note=sample&&sample.total===n&&sample.identified>0?`其中 ${fmt(sample.identified)} 条可识别会话，涉及 ${fmt(sample.sessions)} 个会话。${fmt(sample.recent)} 条在此前 ${fmt(sample.windowMinutes)} 分钟内已有相同调用方、会话及模型的请求。该数值仅反映重复请求，无法证明实际沿用了哪个账号。`:''
 const best=ranked.length?Math.max(...ranked.map(r=>r.balance)):null
 const distribution=best==null?'':`<p>通过初筛的账号中，最高有效余额为 ${best}%。${idle.length} 个满额未用账号里，有 ${idle.filter(r=>r.balance===best).length} 个达到最高值。${d.coveragePatch?'满足周余额保护的满额闲置账号可以跨越原来的 15 点差距。':'其他账号可能因周余额较低而排在后面。'}</p>`
 return `<p><strong>请求分布</strong>　${load}${note}</p>${distribution}`
}
function coveragePanel(){
 if(!d.models)return ''
 const eligible=m.filter(r=>r.eligible),idle=eligible.filter(r=>r.all5===0&&r.h===100),seen=m.filter(r=>r.all5>0)
 const items=[['有最终归属请求',seen.length,'traffic5','green'],['通过初筛且满额未用',idle.length,'idle5','blue'],['池内无请求',m.length-seen.length,'unused5','violet'],['池内未通过初筛',m.length-eligible.length,'check','amber']]
 const counts=items.map(([title,k,g,c])=>`<button class="cv" data-act="filter:${g}"><span>${title}</span><b>${k} ${ico('next')}</b></button>`).join('')
 const evidence=m.filter(r=>r.status==='available'&&r.h!=null)
 const plans=['Plus','Team'].map(plan=>{
  const members=m.filter(r=>r.plan===plan),ready=members.filter(r=>r.eligible&&r.balance!=null),untouched=ready.filter(r=>r.all5===0&&r.h===100)
  const top=ready.length?Math.max(...ready.map(r=>r.balance))+'%':'—'
  return `<tr><td>${btn('poolPlan:'+plan,plan,'','textbtn')}</td><td>${members.length}</td><td>${members.filter(r=>r.all5>0).length}</td><td>${members.filter(r=>r.all5===0).length}</td><td>${ready.length}</td><td>${btn('idlePlan:'+plan,untouched.length+' 个','next','textbtn')}</td><td>${top}</td></tr>`
 }).join('')
 const byPlan=grid(['套餐','在池','有请求','无请求','通过初筛','满额未用','初筛最高有效余额'],plans)
 const below=m.filter(r=>r.floor<20).length
 const details=d.coveragePatch&&d.route==='auto'?'满额未用优先已启用。新会话优先分给五小时满额且近 5 小时无请求的合格账号，再按最久未用和临期排序。':'此快照未检测到新版满额优先调度。'
 const audit=note(details+' 五小时下限达到 20% 或更高的账号有 '+fmt(m.length-below)+' / '+fmt(m.length)+' 个。'+(below?'本面板只提示差额，请在 Cockpit 中设置。':''),below?'amber':'blue',below?btn('filter:lowFloor','查看待补 '+fmt(below)+' 个','next','textbtn'):'')
 return audit+card('五小时使用覆盖',`<div class="coverageGrid">${counts}</div>${byPlan}<div class="body"><div class="stack"><span style="width:${100*seen.length/Math.max(m.length,1)}%;background:#13917e"></span></div>${demandSummary(eligible,idle)}<p>池内有 ${seen.length} / ${m.length} 个账号在近 5 小时承接过最终归属请求。${evidence.length} 个有效额度记录中，${evidence.filter(r=>r.h===100).length} 个显示 100%，${evidence.filter(r=>r.h<100).length} 个低于 100%。每个账号的额度重置时间不同。</p><p>两个窗口均有记录时，有效余额通常取五小时与周余额中较低的值。例如五小时 100%、周余额 70%，原生有效余额为 70%。表中数值仅供参考，仍需满足当次请求的优先级、绑定及其他限制。</p><p>满额未用同时要求本机初筛通过、当前五小时余额 100%、近 5 小时全模型没有最终归属请求。进一步排除周余额不高于 10%、复测、暂缓及分档异常后，${btn('filter:idleSafe','可关注 '+rs.filter(fairCandidate).length+' 个闲置账号','next','textbtn')}。实际能否参与分配取决于当次请求。记录可能包含失败或取消，无法据此确定扣费。</p></div>`,badge('近 5 小时 · 全模型','blue'),'section')+candidateTable(eligible,idle)
}
function samplePanel(){
 const r=policy(),n=rs.filter(v=>v.suggest==='正常使用'&&v.first===0).length
 let cells=['充足','一般','不足','无样本'].map((c,j)=>{const v=rs.filter(x=>x.confidence===c).length;return `<button data-act="conf:${c}" class="sampleCell"><i class="dot c${j}"></i>${c} <strong>${v}</strong></button>`}).join('')
 return `<section class="card sample"><div><h2>近期样本 <small>5h 同档首发</small></h2><p>${n} 个建议正常使用的账号近期没有同档首发记录</p></div><div class="sampleCells">${cells}</div></section>`
}
function rangeSelect(){return !d.days?'':`<span class="range">${[1,3,7].map(n=>btn('range:'+n,n===1?'24h':n+' 天','',rangeDays===n?'sel':'')).join('')}</span>`}
function plot(){
 if(!$('plot')||!d)return
 if(rangeDays===1||!d.days){hourlyPlot();return}
 const days=d.days.slice(-rangeDays),sumV=sum(days,metric),max=Math.max(1,...days.map(x=>x[metric]))
 $('legend').innerHTML=`<span>近 ${rangeDays} 天 <strong>${fmt(sumV)} 次</strong></span><span>每列 24 小时，按截止日标注${days.some(x=>!x.complete)?' · * 覆盖不完整':''}</span>`
 $('plot').innerHTML='<div class="barChart">'+days.map(v=>`<button data-act="day:${d.days.indexOf(v)}" title="${v.start} 至 ${v.end}"><b>${fmt(v[metric])}</b><i class="barFill ${v.complete?'':'partial'}" style="height:${Math.max(v[metric]?3:1,108*v[metric]/max)}px"></i><small>${v.end.slice(5,10)}${v.complete?'':'*'}</small></button>`).join('')+'</div>'
 $('plot').onpointermove=null;$('plot').onpointerleave=null
}
function dayGrid(days){
 if(!days?.length)return ''
 return grid(['区间截止','请求','成功','失败','取消','满载','成功率'],days.map(v=>`<tr><td>${qtime(v.end)}${v.complete?'':' *'}</td><td>${fmt(v.n)}</td><td>${fmt(v.ok)}</td><td>${fmt(v.fail)}</td><td>${fmt(v.cancel)}</td><td>${fmt(v.hits)}</td><td>${pc(v.ok,v.ok+v.fail)}</td></tr>`).join(''))
}
function trendNote(){return `<p class="foot">按评估截止时间向前划分连续 24 小时区间，仅含本次在册订阅。星号表示日志覆盖不完整。成功率排除客户端取消。</p>`}
function historyPage(){return (d.days?card('近 7 天请求与满载',dayGrid(d.days)+'<div class="body">'+trendNote()+'</div>',offline?'':btn('journal','标签变更记录','clock','btn tiny'),'section'):'')+past()}
function authPage(){
 const a=rs.filter(r=>r.auth),sync=a.filter(r=>!r.tag.includes('需要重新授权')),unverified=rs.filter(r=>r.authState==='恢复待核实').length
 const rec=d.recovery,added=d.syncResult?.reauthAdded,latest=hs[0]?.id===d.id
 const pending=rs.filter(r=>matches(r,'checkAuth')).length
 const counters='<section class="stats">'+stat('当前需重新授权',a.length,'池内 '+a.filter(r=>r.member).length+' · 池外 '+a.filter(r=>!r.member).length,'key','red')+stat('已恢复并清标',fmt(rec?.cleared),rec?'上次核验 '+fmt(rec.checked)+' 个带标签账号':'暂无检测记录','ok')+stat('恢复待核实',pending,'其中 '+unverified+' 个尚缺恢复证据','clock','amber')+stat('授权标签待补',sync.length,'已检测到异常，尚未标记','tag','blue')+'</section>'
 const meta=rec?(rec.source==='scheduled'?'定时':'手动')+'检测于 '+rec.at+'　·　原有 '+fmt(rec.checked)+' 个，清除 '+fmt(rec.cleared)+' 个，仍需授权 '+fmt(rec.stillRequired)+' 个，证据不足 '+fmt(rec.unverified)+' 个'+(rec.pending?'，写入待核实 '+fmt(rec.pending)+' 个':'')+(added!=null?'。本轮另补标 '+fmt(added)+' 个。':'。'):'这份快照没有授权恢复检测记录。'
 const common='确认恢复后移除“需要重新授权”，按现有规则重新评级。证据不足时保留标签。自定义标签和“需要重新导入”不变。'
 const controls=offline?'':!env.writesEnabled?badge('仅检测，不清标'):latest?btn('checkRecovery','立即检测并同步全部标签','refresh','btn primary tiny')+btn('pendingPreview','核对未完成清标','info','btn tiny'):btn('latest','回到最新评估','next','textbtn')
 const nav=[['auth','需授权',a.length],['cleared','已清标',rs.filter(r=>r.lastCleared).length],['newAuth','新补标',rs.filter(r=>r.lastAdded).length],['checkAuth','待核实',pending]].map(([g,title,n])=>btn('authFilter:'+g,title+' '+n,'','btn tiny'+(filters.g===g?' primary':''),n?'':'disabled')).join('')
 const status=offline?badge('离线快照'):!latest?badge('历史快照'):'<span id="detectionStatus">'+badge('核对定时计划中')+'</span>'
 const body='<div class="body"><div id="recoveryResult">'+esc(meta)+'</div><p>'+esc(common)+'</p><div class="actions" style="flex-wrap:wrap;justify-content:flex-start">'+nav+btn('reset','全部记录','','textbtn')+'</div>'+(!offline&&latest&&env.recoveryEnabled?'<div id="liveRecovery" aria-live="polite" class="sub" style="margin-top:12px">正在读取本机授权状态…</div>':'')+'</div>'
 return counters+card('授权恢复检测',body,'<div class="actions" style="flex-wrap:wrap">'+status+controls+'</div>','section')+(rec?.pending?note('上次清标结果仍待核实。点击“核对未完成清标”，按最新状态预览并确认后继续。','amber'):'')+listCard('授权与额度核验记录')
}
let probeRunning=false,probeLast=0
async function probeRecovery(){
 const box=$('liveRecovery')
 if(!box||active!=='auth'||offline||document.hidden||working||probeRunning||!env.recoveryEnabled)return
 const id=d.id
 probeRunning=true;probeLast=Date.now()
 try{
  const v=await api('recoveryProbe',{id})
  if(box!==$('liveRecovery')||id!==d.id||working)return
  if(v.newer){box.innerHTML='有更新的评估结果。'+btn('latest','查看最新结果','next','textbtn');return}
  if(!v.available)throw Error()
  const keys=new Set(v.changed)
  for(const r of rs)r.probeChange=keys.has(r.key)
  const time=new Date().toLocaleTimeString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false})
  box.innerHTML=esc(time+' 本机检查 · '+fmt(v.checked)+' 个带标签账号，'+fmt(keys.size)+' 个状态变化，'+fmt(v.candidates.length)+' 个可进一步核验。')+(keys.size?btn('probeChanges','查看变化','next','textbtn'):'')+' 状态变化仅作提示，请在复核后再决定是否同步。'
  if(!$('modal').open&&!selected.size)table()
 }catch{if(box===$('liveRecovery'))box.textContent='本机状态暂时无法读取。已保留上次结果，未更改标签。'}
 finally{probeRunning=false}
}
if(!offline){
 document.addEventListener('visibilitychange',()=>{if(!document.hidden)probeRecovery()})
 window.addEventListener('focus',()=>{if(Date.now()-probeLast>3000)probeRecovery()})
 setInterval(()=>{if(Date.now()-probeLast>=55000)probeRecovery()},60000)
}
async function showDetectionStatus(){
 probeRecovery()
 const el=$('detectionStatus')
 if(!el)return
 try{
  const s=await api('scheduleStatus')
  el.innerHTML=!env.recoveryEnabled||!s.available||s.error?badge('自动检测待核实','amber'):s.enabled&&s.syncLabels?badge(s.recoveryMinutes?'每 '+fmt(s.recoveryMinutes)+' 分钟核验授权':'每 '+fmt(s.hours)+' 小时自动检测','green'):badge('自动清标已关闭')
 }catch{el.innerHTML=badge('计划状态待核实','amber')}
}
function statusStrip(r){
 return `<div class="detailStack">${label(r.reliability)}${confidenceBadge(r)}${authBadge(r)}${badge(r.quotaState,r.quotaState==='余额高于下限'?'green':'amber')}${badge(r.expiry,soon(r)?'amber':'muted')}</div>`+(r.modelAlerts||[]).map(v=>note(v.text,'amber')).join('')
}
function rowAnalytics(r){
 const groups=(d.models||[]).map(v=>[v,v.accounts.find(x=>x.key===r.key)]).filter(v=>v[1])
 return (groups.length?'<h3>本账号各档位表现</h3>'+grid(['模型 / 档位','5h 失败 / 请求','24h 失败 / 请求','24h 503'],groups.map(([v,a])=>`<tr><td>${esc(modName(v))}</td><td>${a.recent.fail} / ${a.recent.n}</td><td>${a.day.fail} / ${a.day.n}</td><td>${a.day.e503}</td></tr>`).join('')):'')+(r.days?'<h3>近 7 天变化</h3>'+dayGrid(r.days)+trendNote():'')
}

function modelPage(){
 if(!d.models)return note('该历史快照尚未采集模型分档。请查看新版本评估。')
 const arr=d.models.map((g,i)=>({...g,i})).filter(g=>(!effortFilter||(g.effort||'未记录')===effortFilter)&&(!showIssues||g[modelMode].fail>0)&&g[modelMode].n>0)
 arr.sort((a,b)=>b[modelMode].fail-a[modelMode].fail||b[modelMode].n-a[modelMode].n)
 const sums=arr.map(g=>g[modelMode]),n=sum(sums,'n'),ok=sum(sums,'ok'),f=sum(sums,'fail'),cancel=sum(sums,'cancel')
 let bar=`<section class="stats">${stat('模型与档位',arr.length,'按最终请求模型和档位区分','up','blue')+stat('请求量',fmt(n),'成功 '+fmt(ok)+' · 取消 '+fmt(cancel),'user')+stat('最终失败',fmt(f),'其中 HTTP 503 为 '+fmt(sum(sums,'e503'))+' 次','quota',f?'amber':'green')+stat('完成请求成功率',pc(ok,ok+f),'成功 ÷（成功 + 失败）','ok')}</section>`
 const focus=arr.find(g=>g.i===modelFocus)||arr[0]
 let controls=`<div class="inline"><select id="effort" aria-label="推理档位"><option value="">全部档位</option>${[...new Set(d.models.map(g=>g.effort||'未记录'))].map(k=>`<option ${effortFilter===k?'selected':''}>${esc(k)}</option>`).join('')}</select><label class="checkLine"><input type="checkbox" id="issues" ${showIssues?'checked':''}>仅有失败</label><div class="tabset">${btn('period:recent','近 5 小时','',modelMode==='recent'?'sel':'')+btn('period:day','近 24 小时','',modelMode==='day'?'sel':'')}</div></div>`
 const list=arr.map(g=>{
  const z=g[modelMode],flag=rs.some(r=>r.modelAlerts.some(a=>a.index===g.i&&a.period===(modelMode==='recent'?'5h':'24h')))
  return `<tr class="${g===focus?'chosen':''}"><td>${btn('model:'+g.i,g.model||'未记录模型','','textbtn')} ${flag?badge('集中失败','amber'):''}</td><td>${badge(g.effort||'未记录','muted')}</td><td>${fmt(z.n)}</td><td>${fmt(z.ok)}</td><td class="${z.fail?'warn':''}">${z.fail}</td><td>${z.cancel}</td><td>${z.e503}</td><td>${pc(z.fail,z.n)}</td><td>${btn('model:'+g.i,'对比账号','next','textbtn')}</td></tr>`
 }).join('')
 let tableHtml=arr.length?grid(['模型','档位','请求','成功','失败','取消','503','失败率',''],list):'<div class="empty">当前筛选没有请求记录。</div>'
 const split=card('分档统计',tableHtml+'<div class="pad sub">按最终账号归属，失败率为失败数除以全部请求，取消单列。分档异常只用于排查，不直接变更管理标签。</div>',controls,'section')
 return bar+split+(focus?modelCompare(focus):'')
}
function modelCompare(g){
 const all=g[modelMode],list=g.accounts.filter(v=>v[modelMode].n).sort((a,b)=>b[modelMode].fail-a[modelMode].fail||b[modelMode].n-a[modelMode].n)
 const top=list[0]?.[modelMode]
 const rows=list.map(v=>{
  const r=rs.find(r=>r.key===v.key),z=v[modelMode],o=all.n-z.n,of=all.fail-z.fail
  return `<tr data-row="${r.key}"><td>${who(r)}</td><td>${z.n}</td><td>${z.fail}</td><td>${z.cancel}</td><td>${z.e503}</td><td>${pc(z.fail,z.n)}</td><td>${pc(of,o)} <small>${of} / ${o}</small></td><td>${z.n<policy().shortMin?badge('样本少','muted'):z.fail>=2&&z.fail*100>=z.n*policy().retestAt?badge('建议核查','amber'):badge('未触线','green')}</td></tr>`
 }).join('')
 return `<div id="modelCompare">${card(esc(modName(g)),(top?.fail?`<div class="pad compact">${note('失败最多的账号占本档 '+top.fail+' / '+all.fail+' 次失败。请结合其他账号和样本量判断，不能单凭集中性确定根因。','amber')}</div>`:'')+grid(['账号 / 空间','请求','失败','取消','503','失败率','其他账号失败率','提示'],rows),badge((modelMode==='recent'?'5h':'24h')+' · '+list.length+' 个账号','blue'))}</div>`
}
const ruleLabels={shortMin:'短期样本门槛（次）',sampleMin:'充分样本门槛（次）',normalMax:'同档正常失败率上限（%）',allMax:'全模型正常失败率上限（%）',hitMax:'正常首次满载率上限（%）',retestAt:'优先复测失败率（%）',holdAt:'暂缓使用失败率（%）',holdHit:'暂缓首次满载率（%）'}
function explain(){
 const v=policy()
 return `<h3>授权与初筛</h3><p>初筛要求在池、未暂停、没有待处理的授权保护、未显示订阅过期且有效缓存余额高于预留线。五小时取配置值与 20% 中较高者，周余额不高于 10% 会单独提示。初筛不保证每次请求成功。</p><h3>样本与可靠性</h3><p>分母取近 5 小时 ${esc(d.model)} / ${esc(d.effort)} 首发次数。0 为无样本，低于 ${v.shortMin} 次为不足，${v.shortMin} 至 ${v.sampleMin-1} 次为一般，至少 ${v.sampleMin} 次为充足。样本等级是证据量提示，不能直接证明模型质量。</p><p>近 24 小时按最终账号统计，近 5 小时同档标签按首发账号统计。失败率分母含取消，完成请求成功率排除取消。一次请求可能多次满载。模型诊断单独按最终账号计算。</p><h3>本轮评级规则</h3><p>同档 24 小时请求至少 ${v.shortMin} 次且失败至少 3 次、失败率达到 ${v.holdAt}%，或近 5 小时同档首发至少 ${v.shortMin} 次、首次满载率达到 ${v.holdHit}% 且失败至少 3 次，建议暂缓。</p><p>同档 24 小时或 5 小时至少 ${v.shortMin} 次且失败至少 2 次、失败率达到 ${v.retestAt}%，或全模型至少 ${v.sampleMin} 次且失败率达到 ${v.retestAt}%，建议优先复测。</p><p>无风险触发时，24 小时同档不足 ${v.sampleMin} 次或全部取消为待评估。同档失败率不超过 ${v.normalMax}%，全模型不超过 ${v.allMax}%，近 5 小时首发达到 ${v.shortMin} 次时首次满载率不超过 ${v.hitMax}% 且最终失败率不超过 ${v.normalMax}%，建议正常。其他情况建议观察。上轮风险无新增成功证据时保留复测。</p><h3>六类标签同步</h3><p>“评估并同步标签”按最新数据更新全部订阅账号，不受筛选或勾选影响。每个账号按规则选择正常使用、观察使用、优先复测、暂缓使用、待评估、需要重新授权中的一类。池内订阅账号的五小时下限低于 20% 时仅作提示，评估和同步均不修改额度下限配置。授权恢复只核验带“需要重新授权”的账号。优先使用本机恢复证据，必要时用官方额度查询核实，不发送模型请求。确认恢复才清除该标签，证据不足保留。自定义标签和“需要重新导入”不变。仅更新部分账号时，请先只读评估，再到标签页勾选。定时评估的同步开关在设置页。</p><h3>隐私</h3><p>明细只在本机显示。Excel 默认匿名，可单次确认包含完整邮箱和空间名。${tagExportHelp}离线报告与系统提醒均不展示账号身份。</p>`
}
const tagExportHelp='按标签导出 TXT 时可选择仅邮箱，或选择「邮箱----密码----2FA 密钥」三列。两种格式均需单独确认，三列文件以明文保存，缺失字段留空。'
function syncSummary(){
 const s=d?.syncResult
 if(!s)return ''
 const via=s.source==='scheduled'?'定时评估':'本次评估'
 return note(via+'。'+(s.floorPending?'五小时下限低于 20% 的账号有 '+fmt(s.floorPending)+' 个，仅提示，不修改配置。':'')+(s.reauthChecked==null?'':'已核验 '+fmt(s.reauthChecked)+' 个授权标签，恢复并清除 '+fmt(s.reauthCleared)+' 个。')+'六类管理标签更新 '+fmt(s.changed)+' 个账号。'+(s.remaining?'复核后还有 '+fmt(s.remaining)+' 项新建议。':'当前无待更新标签。'),s.remaining||s.floorPending?'amber':'blue',s.reauthChecked==null?(offline?'':btn('journal','变更记录','clock','textbtn')):btn('nav:auth','查看授权明细','next','textbtn'))
}
function settingsPage(){
 const settings=offline?policy():env.criteria||defaults()
 const fields=Object.entries(ruleLabels).map(([k,t])=>`<label class="settingRow"><span>${t}</span><input type="number" id="rule-${k}" value="${settings[k]}" step="1" min="0" max="${k.endsWith('Min')?1000:100}" ${offline?'disabled':''}></label>`).join('')
 const ruleBody=`<div class="body"><p>模型基准为 GPT-6.3 Astra / xhigh。保存后执行只读评估。同步标签需显式开启写入并另行确认，不会修改调度或额度下限。</p><div class="ruleGrid">${fields}</div>${offline?'':`<div class="right">${btn('defaults','填入默认值','','btn tiny')}${btn('rulePreview','预览并保存','','btn primary tiny')}</div>`}</div>`
 let info=card('本机隐私',`<div class="body"><p>${offline?'当前为匿名离线报告，没有本机身份信息。':`默认只显示匿名编号。需要查看邮箱和团队名时，点击右上角「显示身份」。Excel 默认匿名。${tagExportHelp}`}</p><p>新生成的评估明细与标签计划由 Windows 当前用户加密保护。旧文件保持原样。不会对外发送报告或请求正文。</p></div>`)
 return `<div class="split">${card('评估规则',ruleBody,btn('readme','如何判断','info','textbtn'))}<div>${offline?'':card('定时评估与标签同步','<div id="schedule" class="body"><p>正在核对本机计划…</p></div>','','section')}${info}</div></div>`
}
async function showSchedule(){
 try{
  const s=currentSchedule=await api('scheduleStatus')
  if(!$('schedule'))return
  const txt=s.last?`<p>最近执行　${esc(s.last.at)} · ${esc({completed:'已完成',failed:'失败',busy:'跳过占用'}[s.last.status]||'待检查')}<br>需授权 ${fmt(s.last.auth)}，分档异常 ${fmt(s.last.modelAlerts)}，24 小时内到期 ${fmt(s.last.expiring)}。${s.last.synced==null?'':'同步标签 '+fmt(s.last.synced)+' 个。'}${s.last.floorPending?'五小时下限低于 20% 的账号有 '+fmt(s.last.floorPending)+' 个，仅提示，不修改配置。':''}${s.last.reauthChecked==null?'':'核验授权 '+fmt(s.last.reauthChecked)+' 个，清标 '+fmt(s.last.reauthCleared)+' 个，证据不足 '+fmt(s.last.reauthUnverified)+' 个。'}</p>`:'<p>暂无后台评估记录。</p>'
  const stageNames={authorization:'授权核验',assessment:'评估采集',labels:'标签写入',readback:'写后复核',receipt:'保存回执',recovery:'授权恢复',quota:'额度核验'}
  const detail=r=>r&&r.status==='failed'?note('失败阶段：'+(stageNames[r.stage]||'旧版任务回执')+' · '+(r.code||'operation_failed')+(r.fixedObserved!=null&&r.fixedTotal!=null?'；首发诊断覆盖 '+fmt(r.fixedObserved)+' / '+fmt(r.fixedTotal):'')+(r.reauthCleared?'；已确认清标 '+r.reauthCleared+' 个':'')+(r.synced?'；已回读评级 '+r.synced+' 个':'')+(r.labelsPending?'；标签写入待核实 '+r.labelsPending+' 个':'')+(r.reauthPending?'；清标待核实 '+r.reauthPending+' 个':''),'amber'):''
  const timing=`<p>下次完整评估　${esc(s.nextRunAt||'未安排')}<br>最近成功　${esc(s.lastSuccessAt||'暂无')}</p>`+(s.syncLabels?`<p>授权轻量核验　${s.recoveryMinutes?'每 '+fmt(s.recoveryMinutes)+' 分钟':'保存设置后启用'}<br>下次核验　${esc(s.nextRecoveryAt||'待安排')}</p>`:'')
  const quick=s.quick?`<p>最近授权核验　${esc(s.quick.at)} · ${esc({completed:'已完成',failed:'失败',busy:'跳过占用'}[s.quick.status]||'待检查')}<br>核验 ${fmt(s.quick.reauthChecked)}，清标 ${fmt(s.quick.reauthCleared)}，待核实 ${fmt(s.quick.reauthPending)}。</p>`:''
  $('schedule').innerHTML=`<div class="flex"><span>执行间隔</span>${badge(!s.available?'状态待核实':s.enabled?'已开启':'已关闭',s.enabled?'green':'muted')}</div>
   <select id="hours" aria-label="评估间隔" ${s.available?'':'disabled'}>${[0,1,3,6,12,24].map(k=>`<option value="${k}" ${k===(s.enabled?s.hours:0)?'selected':''}>${k?'每 '+k+' 小时':'关闭定时评估'}</option>`).join('')}</select>
   <label class="checkLine"><input id="notify" type="checkbox" ${s.notify?'checked':''} ${s.enabled?'':'disabled'}>有异常时发送本机匿名提醒</label>
   <label class="checkLine"><input id="syncScheduled" type="checkbox" ${s.syncLabels?'checked':''} ${s.enabled&&env.writesEnabled?'':'disabled'}>每次定时评估同步六类标签（需开启写入）</label>
   <p>当前用户登录时由 Windows 运行。错过定时点后恢复运行时补一轮，不唤醒电脑。开启同步后，每 5 分钟轻量核验授权；完整评估仍按所选间隔执行。确认恢复才清标并重新评级，证据不足保留。只读窗口调整间隔或提醒会保留原有同步状态。</p>${timing}${txt}${detail(s.last)}${quick}${detail(s.quick)}${s.error?note(s.error,'amber'):''}<div class="right">${btn('schedulePreview','确认设置','','btn tiny',s.available?'':'disabled')}</div>`
 }catch(e){if($('schedule'))$('schedule').textContent='计划状态暂时不可用，请稍后重试。'}
}
function rulePreview(){
 const original=env.criteria||defaults(),v={},changes=[]
 for(const k of Object.keys(ruleLabels)){
  const el=$('rule-'+k),x=el.valueAsNumber
  if(!el.value||!Number.isInteger(x)||!el.checkValidity())return notify('各项都需要填写有效整数。',true)
  v[k]=x;if(x!==original[k])changes.push([ruleLabels[k],original[k]+' → '+x])
 }
 if(!(v.shortMin>=5&&v.shortMin<v.sampleMin&&v.normalMax<=v.allMax&&v.allMax<v.retestAt&&v.retestAt<v.holdAt&&v.hitMax<v.holdHit))return notify('短期门槛至少 5 且低于充分门槛。同档正常上限 ≤ 全模型正常上限 < 复测线 < 暂缓线，正常满载率须低于暂缓满载率。',true)
 if(!changes.length)return notify('规则没有变化。')
 lastRules=v;modal('确认新的评估规则',kv(changes)+'<p>保存后立即按新规则生成只读快照。原有标签和服务配置保持不变。</p>',btn('close','取消')+btn('saveRules','保存并重新评估','','btn primary'))
}
function schedulePreview(){
 const hours=Number($('hours').value),notifyFlag=hours>0&&$('notify').checked,sync=hours===0?false:env.writesEnabled?$('syncScheduled').checked:null
 const effectiveSync=sync===null?!!currentSchedule.syncLabels:sync
 if(hours===(currentSchedule.enabled?currentSchedule.hours:0)&&notifyFlag===!!currentSchedule.notify&&effectiveSync===!!currentSchedule.syncLabels&&(!hours||currentSchedule.managedCadence))return notify('评估计划没有变化。')
 currentSchedule.pending={hours,notify:notifyFlag,syncLabels:sync,confirm:'set-reviewed-schedule',confirmLabels:sync?'sync-all-reviewed-labels':''}
 modal('确认本机定时评估',`<p>${hours?'每 '+hours+' 小时执行一次'+(effectiveSync?'评估并同步全部订阅账号的六类管理标签，另每 5 分钟核验授权恢复。':'只读评估。')+(notifyFlag?'异常时仅显示匿名计数。':'不发送系统提醒。'):'停用并移除本面板创建的定时评估任务。'}</p><p>${sync===null?'保留已保存的标签同步状态。':''}${effectiveSync?'仅在确认恢复时清除“需要重新授权”，保留自定义标签和“需要重新导入”。部分变更不能自动回滚。':'不会写入标签。'}五小时与周下限、路由和成员保持不变。</p>`,btn('close','取消')+btn('saveSchedule','确认设置','','btn primary'))
}

async function previewPendingRecovery(){
 pendingRecoveryNonce=null
 const s=await api('pendingPreview')
 if(!s.pending)return notify('没有未完成的授权清标记录。')
 pendingRecoveryNonce=s.nonce
 modal('核对未完成清标',kv([['待核实记录',s.pending],['仍带目标标签',s.tagged],['标签已消失',s.absent],['当前名册缺失',s.missing]])+'<p>确认后重新读取当前标签和授权证据，只对确认恢复的账号生成新计划。证据不足或名册缺失者继续保留待核实状态。</p>',btn('close','取消')+btn('pendingResolve','确认重新核验','','btn primary'))
}

async function journal(){
 batches=(await api('journal')).entries
 modal('标签变更记录',batches.length?grid(['时间','更新方式','账号数','状态','操作'],batches.map((v,i)=>`<tr><td>${esc(v.at)}</td><td>${esc(v.origin||'历史记录')}</td><td>${fmt(v.count)}</td><td>${esc(v.status)}</td><td>${btn('batch:'+i,'查看','','textbtn')}</td></tr>`).join('')):'<div class="empty">还没有通过面板写入的标签记录。</div>')
}
function batchInfo(i){
 const v=journalItem=batches[i]
 const changes=v.rows.map(r=>`<tr><td>${esc(rs.find(a=>a.key===r.key)?.email||'账号 '+r.key)}</td><td>${esc(r.before.join('、')||'无')}</td><td>${esc(r.after.join('、'))}</td><td>${esc(r.rollbackStatus)}</td></tr>`).join('')
 modal('标签变更 · '+v.at,note(v.message,'blue')+grid(['账号','原标签','新标签','回滚检查'],changes)+(v.canRollback?`<p>仅尝试恢复本批次可核验的 ${v.rollbackCount} 项。授权保护、原标签无法还原或当前标签已变化的账号会跳过。整批回滚只执行一次。</p><label class="checkLine"><input type="checkbox" id="undoCheck"> 我已核对本批次的恢复范围</label>`:''),btn('journal','返回记录')+(v.canRollback?btn('undo','确认回滚','','btn danger','disabled id="undo"'):''))
}
async function extraAction(act,v,t){
 switch(act){
 case 'selectAll':bulkSelect(true);break
 case 'clearSel':bulkSelect(false);break
 case 'subset':exportDialog(selected.size?'selected':'filtered');break
 case 'conf':go('accounts',{confidence:v});break
 case 'poolPlan':go('accounts',{plan:v,g:'member'});break
 case 'idlePlan':go('accounts',{plan:v,g:'idle5'});break
 case 'range':rangeDays=+v;draw();break
 case 'day':{const a=d.days[+v];modal('区间明细',`<p>${a.start} 至 ${a.end}</p>`+dayGrid([a])+trendNote());break}
 case 'period':modelMode=v;modelFocus=-1;draw();break
 case 'diagnose':go('models');modelMode=rs.some(r=>r.modelAlerts.some(x=>x.index===+v&&x.period==='5h'))?'recent':'day';modelFocus=+v;draw();$('modelCompare')?.scrollIntoView({block:'start'});break
 case 'model':modelFocus=+v;draw();$('modelCompare')?.scrollIntoView({block:'start',behavior:'smooth'});break
 case 'probeChanges':go('auth',{g:'probeChange'});break
 case 'authFilter':go('auth',{g:v});break
 case 'checkRecovery':if(hs[0]?.id===d.id)confirmSync();break
 case 'pendingPreview':await previewPendingRecovery();break
 case 'pendingResolve':{const nonce=pendingRecoveryNonce;pendingRecoveryNonce=null;$('modal').close();if(nonce)await start('pendingResolve',{nonce,confirm:'recheck-pending-recovery'});break}
 case 'syncLabels':go('labels',{g:'unsynced'});break
 case 'journal':await journal();break
 case 'batch':batchInfo(+v);break
 case 'undo':if($('undoCheck')?.checked&&journalItem?.canRollback){$('modal').close();await start('rollback',{id:journalItem.id,count:journalItem.rollbackCount,sha:journalItem.sha,confirm:'rollback-reviewed-labels'})}break
 case 'defaults':for(const [k,t] of Object.entries(defaults()))$('rule-'+k).value=t;break
 case 'rulePreview':rulePreview();break
 case 'saveRules':$('modal').close();await start('criteria',{values:lastRules,previous:env.criteriaHash,confirm:'save-review-rules'});break
 case 'schedulePreview':schedulePreview();break
 case 'saveSchedule':$('modal').close();await start('schedule',currentSchedule.pending);break
 default:return false
 }
 return true
}
document.addEventListener('change',e=>{
 const t=e.target
 if(t.id==='pickAll')bulkSelect(t.checked)
 if(t.dataset.key){if(t.checked)selected.add(t.dataset.key);else selected.delete(t.dataset.key);const a=filterRows();selectionBar(a);syncChecks(a)}
 if(t.id==='undoCheck')$('undo').disabled=!t.checked
 if(t.id==='hours')for(const id of ['notify','syncScheduled']){$(id).disabled=t.value==='0'||(id==='syncScheduled'&&!env.writesEnabled);if(t.value==='0')$(id).checked=false;else if(id==='syncScheduled'&&!env.writesEnabled)$(id).checked=!!currentSchedule.syncLabels}
 if(t.id==='effort'){effortFilter=t.value;modelFocus=-1;draw()}
 if(t.id==='issues'){showIssues=t.checked;modelFocus=-1;draw()}
})
window.addEventListener('pagehide',()=>{if(!offline){$('main').replaceChildren();$('modal').replaceChildren()}})
window.addEventListener('pageshow',ev=>{if(ev.persisted&&!offline){show=false;boot()}})
boot()
