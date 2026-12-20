const $=id=>document.getElementById(id), offline=!!INITIAL
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))
const paths={
 refresh:"M20 11a8 8 0 0 0-14-4l-3 3m0-6v6h6m-5 3a8 8 0 0 0 14 4l3-3m0 6v-6h-6",down:"M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5",
 user:"M15 20v-2a4 4 0 0 0-4-4H7a4 4 0 0 0-4 4v2M9 3a4 4 0 1 0 0 8 4 4 0 1 0 0-8m7 1a4 4 0 0 1 0 7m2 3q3 1 3 5",
 ok:"M9 12l2.5 2.5L16 9m5 3a9 9 0 1 1-18 0 9 9 0 1 1 18 0",
 up:"M2 12h4l3-8 5 16 3-8h5",clock:"M12 7v5l3 2m6-2a9 9 0 1 1-18 0 9 9 0 1 1 18 0",
 key:"M14 3a6.5 6.5 0 1 1-2.4 12.5L9 18H6v3H3v-5l5-5A6.5 6.5 0 0 1 14 3m2 5h.1",
 tag:"M3 4h9l9 9-8 8-10-10V4m5 4h.1",next:"M9 6l6 6-6 6",back:"M15 6l-6 6 6 6",x:"M6 6l12 12M6 18 18 6",
 quota:"M3 18a10 10 0 1 1 18 0M12 15l5-6M5 10l1 1m6-5v2M9 18h6",info:"M12 11v5m0-9v.5M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0",
 eye:"M2 12q10-16 20 0Q12 28 2 12m13 0a3 3 0 1 1-6 0 3 3 0 1 1 6 0",hide:"M3 3l18 18M9 5q7-2 13 7l-3 4M6 7l-4 5q6 10 15 6m-7-8 4 4"
}
const ico=k=>`<svg viewBox="0 0 24 24" class="ico" aria-hidden="true"><path d="${paths[k]}"/></svg>`
const fmt=n=>n==null?'—':Number(n).toLocaleString('zh-CN'), pc=(a,b,n=2)=>b?(100*a/b).toFixed(n)+'%':'—',sum=(rs,k)=>rs.reduce((n,r)=>n+(r[k]||0),0)
const badge=(s,c='muted')=>`<span class="badge ${c}">${esc(s)}</span>`,tone=t=>({'正常使用':'green','观察使用':'blue','暂缓使用':'red','需要重新授权':'red','需要重新导入':'red','优先复测':'amber','待评估':'muted'}[t]||'muted')
const btn=(a,title,ic='',cls='btn',attr='')=>`<button data-act="${a}" class="${cls}" ${attr}>${ic?ico(ic):''}${esc(title)}</button>`
const indexNames={home:'总览',accounts:'账号',models:'模型诊断',auth:'授权',spaces:'空间',labels:'标签',route:'调度',history:'历史',settings:'设置'}
const names={home:'账号总览',accounts:'账号明细',models:'模型诊断',auth:'授权与恢复',spaces:'所属空间',labels:'标签复核',route:'调度策略',history:'评估历史',settings:'评估设置'}
const desc={available:'缓存有效',stale:'缓存过期',failed:'读取失败',unavailable:'无有效数据'}
const label=(t)=>badge(t,tone(t)),qtime=s=>s?s.slice(5,16):'—',sumText=(a,b)=>a+' / '+b
let key='',d=null,hs=[],rs=[],m=[],active='home',show=false,metric='n',page=1,filters={},order='',descend=true,working=false,dl='',timer=null
const requestedTagEmails=!offline&&new URLSearchParams(location.search).get('open')==='tag-emails'
if(!offline){key=location.hash.slice(1)||sessionStorage.getItem('panel');if(key){sessionStorage.setItem('panel',key);history.replaceState(null,'',location.pathname)}}
const mask=r=>r?.email||'未知账号'
const notify=(msg,err=false,persist=false,duration=err?9000:4500)=>{clearTimeout(timer);$('toast').className=err?'error':'';$('toast').hidden=false;$('toast').innerHTML=(working?'<i class="spin"></i>':'')+esc(msg);if(!persist)timer=setTimeout(()=>$('toast').hidden=true,duration)}
async function api(act,args={},blob=false){
 if(offline)throw Error('此文件是脱敏快照，请从桌面快捷方式打开本机面板。')
 const r=await fetch('/api',{method:'POST',cache:'no-store',headers:{'Content-Type':'application/json','X-Panel':key},body:JSON.stringify({act,...args})})
 if(blob&&r.ok){
  const data=await r.blob()
  return blob==='download'?{blob:data,headers:r.headers}:data
 }
 const o=await r.json()
 if(!r.ok)throw Object.assign(Error(o.error||'无法连接本机面板'),{code:o.code})
 return o
}
async function load(id){
 let p=INITIAL||await api('load',{id,identities:show?'local-view':'anonymous'});env=p;d=p.data;hs=p.history;rs=d?.rows||[];m=rs.filter(r=>r.member);augment();draw()
}
async function start(act,args={}){
 if(working||offline)return
 working=true
 try{
  notify('正在准备…',false,true);await api(act,args)
  for(;;){await new Promise(r=>setTimeout(r,540));let s=await api('status')
   if(s.busy){notify(s.step,false,true);continue}
   working=false
   if(s.error)throw Error(s.error)
   if(s.filename){dl=s.filename;await download();notify(s.result);break}
   resetScope();active=act==='pendingResolve'||act==='reviewSync'&&active==='auth'?'auth':['review','reviewSync'].includes(act)?'home':['schedule','criteria'].includes(act)?'settings':'labels';await load();notify(s.result);break
  }
 }catch(e){working=false;notify(e.message,true)}
}
async function download(){const b=await api('download',{name:dl},true),url=URL.createObjectURL(b),a=document.createElement('a');a.href=url;a.download=dl;document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),30000)}
const stat=(t,val,sub,ic,c='green')=>`<div class="stat"><div class="eyebrow">${t}</div><span class="marker ${c}">${ico(ic)}</span><div class="big">${val}</div><small>${sub}</small></div>`
const note=(s,kind='blue',a='')=>`<div class="notice ${kind}">${ico('info')}<span>${esc(s)}</span>${a}</div>`
const kv=items=>`<div class="kv">${items.map(([a,b])=>`<div><span>${esc(a)}</span><b>${esc(b??'—')}</b></div>`).join('')}</div>`
const card=(title,body,tools='',cls='')=>`<section class="card ${cls}"><div class="card-head"><h2>${title}</h2>${tools}</div>${body}</section>`
function head(){
 $('nav').innerHTML=Object.entries(indexNames).map(([k,t])=>btn('nav:'+k,t,'',active===k?'active':'',active===k?'aria-current="page"':'')).join('')
 $('local').innerHTML=`<span><i class="dot ${offline?'gray':''}"></i>${offline?(d?.demo?'合成数据演示':'脱敏快照'):env.writesEnabled?'允许标签写入':'本机只读'}</span>`+(offline||!d?'':btn('eye',show?'隐藏身份':'显示身份',show?'hide':'eye',''))
 let sub=!d?'评估仅使用本机保存的额度、订阅和请求元数据。':`${offline?'离线报告':hs[0]?.id===d.id?'最近评估':'历史评估'}　${esc(d.at)}　·　北京时间`
 const login=btn('reauthOpen','登录与补授权','key','btn',offline||d?.demo?'disabled title="仅可从本机评估台使用"':'')
 let tools=offline?login:btn('runtimeStatus','检查环境','info')+(d?btn('export','导出 Excel','down'):'')+(d?.demo?'':btn('tagEmails','按标签导出邮箱','tag'))+login+btn('review','只读评估','refresh','btn primary')+(env.writesEnabled?btn('reviewSync','评估并同步标签','tag','btn'):btn('enableWrite','开启标签写入','key','btn'))
 return `<div class="bar"><div><h1>${names[active]}</h1><div class="sub">${sub}</div></div><div class="actions">${tools}</div></div>`
}
const soon=r=>['24 小时内','1–3 天','3–7 天'].includes(r.expiry),low=r=>r.member&&r.status==='available'&&r.w!=null&&r.w<=10
const task=(ic,t,sub,num,a,c)=>`<button class="item" data-act="${a}"><span class="marker ${c}">${ico(ic)}</span><div><strong>${t}</strong><small>${sub}</small></div><b>${fmt(num)}</b>${ico('next')}</button>`
function home(){
 const n=sum(rs,'n'),ok=sum(rs,'ok'),fail=sum(rs,'fail'),cn=sum(rs,'cancel'),auth=rs.filter(r=>r.auth),q=m.filter(r=>r.eligible).length
 const changes=rs.filter(r=>r.change).length
 const stats=stat('订阅账号',fmt(rs.length),'Plus '+rs.filter(r=>r.plan==='Plus').length+'　·　Team '+rs.filter(r=>r.plan==='Team').length,'user','blue')
 +stat('通过初筛',fmt(q)+'<i>/ '+m.length+'</i>',d.models?'近 5 小时有请求 '+m.filter(r=>r.all5>0).length+' 个 · 满额未用 '+m.filter(r=>r.eligible&&r.h===100&&r.all5===0).length+' 个':'服务池内 · 额度与授权检查','ok')
 +stat('24 小时请求',fmt(n),'成功 '+fmt(ok)+'　·　取消 '+fmt(cn),'up','violet')
 +stat('完成请求成功率',pc(ok,ok+fail),'排除取消　·　失败 '+fmt(fail),'quota','green')
 const tasks=task('key','需要重新授权','池内 '+auth.filter(r=>r.member).length+' 个 · 标签未同步 '+auth.filter(r=>!r.tag.includes('需要重新授权')).length+' 个',auth.length,'filter:auth','red')
 +task('clock','7 天内到期','其中 24 小时内 '+rs.filter(r=>r.expiry==='24 小时内').length+' 个',rs.filter(soon).length,'filter:soon','amber')
 +task('quota','周额度预警','池内有效缓存 · 剩余不高于 10%',rs.filter(low).length,'filter:low','blue')
 +task('tag','建议更新标签',d.locked?'诊断不完整，提交已锁定':'查看建议和判断依据',changes,'nav:labels','green')
 const chart=card('请求走势'+rangeSelect(),`<div class="legend" id="legend"></div><div class="plot" id="plot"></div>`,`<div class="tabset">${Object.entries({n:'请求量',hits:'满载尝试',fail:'失败'}).map(([k,v])=>btn('metric:'+k,v,'',k===metric?'sel':'')).join('')}</div>`)
 return `<section class="stats">${stats}</section>`+syncSummary()+focusBanner()+`<div class="split">${chart}${card('需要关注','<div class="tasks">'+tasks+'</div>',badge('当前快照','muted'))}</div>`+samplePanel()+listCard('账号速览',true)
}
function hourlyPlot(){
 const box=$('plot');if(!box||!d)return
 const w=box.clientWidth,h=box.clientHeight||170,n=d.trend.length,v=d.trend.map(b=>b[metric]),mx=Math.max(...v,1),pow=10**Math.floor(Math.log10(mx)),top=Math.max(4,Math.ceil(mx/pow*2)*pow/2),base=h-25,left=36,range=w-left-16
 const cap=Math.ceil(top/4)*4
 const color=metric==='n'?'#0b9581':metric==='hits'?'#c17b25':'#c4584e'
 const x=i=>left+range*(i+.5)/n, y=a=>base-(base-11)*a/cap
 const line=v.map((a,i)=>(i?'L':'M')+x(i)+','+y(a)).join(' ')
 let grid='';for(let i=0;i<=4;i++){let a=cap*i/4;grid+=`<path d="M${left} ${y(a)}H${w-8}" stroke="#e3ebee" stroke-dasharray="3 4"/><text x="${left-7}" y="${y(a)+4}" text-anchor="end">${fmt(a)}</text>`}
 for(let i=0;i<=24;i+=w<490?8:4)grid+=`<text x="${left+range*i/24}" y="${h-4}" text-anchor="${i===0?'start':i===24?'end':'middle'}">${i===24?d.at.slice(11,16):d.trend[i].t}</text>`
 $('legend').innerHTML=`<span>近 24 小时 <strong>${fmt(sum(rs,metric))} 次</strong></span><span>每小时峰值 <strong>${fmt(Math.max(...v))}</strong></span>`
 box.innerHTML=`<svg role="img" aria-label="最近24小时分时趋势"><defs><linearGradient id="shade" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="${color}" stop-opacity=".22"/><stop offset="1" stop-color="${color}" stop-opacity=".015"/></linearGradient></defs>${grid}<path d="${line} L${x(n-1)} ${base}H${x(0)}Z" fill="url(#shade)"/><path d="${line}" stroke="${color}" stroke-width="2.5" fill="none" stroke-linejoin="round"/><circle cx="${x(n-1)}" cy="${y(v[n-1])}" r="4" fill="${color}" stroke="white" stroke-width="1.5"/><g id="pointer"></g></svg><div class="imgtip" hidden id="tip"></div>`
 box.onpointermove=e=>{let i=Math.max(0,Math.min(n-1,Math.floor((e.clientX-box.getBoundingClientRect().left-left)*n/range))),a=d.trend[i];$('pointer').innerHTML=`<path d="M${x(i)} 4V${base}" stroke="${color}" stroke-dasharray="4 3"/><circle cx="${x(i)}" cy="${y(v[i])}" r="4" fill="${color}"/>`;$('tip').hidden=false;$('tip').style.left=Math.min(w-174,Math.max(0,x(i)-73))+'px';$('tip').innerHTML=`${a.t} – ${d.trend[i+1]?.t||d.at.slice(11,16)}<br>请求 ${fmt(a.n)} · 失败 ${a.fail}<br>取消 ${a.cancel} · 满载 ${a.hits}`}
 box.onpointerleave=()=>{$('pointer').innerHTML='';$('tip').hidden=true}
}

const groups={auth:'需要重新授权',soon:'7 天内到期',expired:'已到期',low:'周额度 ≤ 10%',stale:'缓存过期',failed:'读取失败',unavailable:'无有效数据',member:'服务池内',out:'服务池外',ready:'通过初筛',check:'池内未通过初筛',over:'累计满载 > 100',change:'建议更新',unsynced:'授权标签未同步'}
function matches(r,g){
 switch(g){case 'probeChange':return !!r.probeChange;case 'cleared':return !!r.lastCleared;case 'newAuth':return !!r.lastAdded;case 'checkAuth':return ['恢复待清标','恢复待核实'].includes(r.authState);case 'lowFloor':return r.member&&r.floor<20;case 'idle5':return r.eligible&&r.h===100&&r.all5===0;case 'traffic5':return r.member&&r.all5>0;case 'unused5':return r.member&&r.all5===0;case 'idleSafe':return fairCandidate(r);case 'models':return !!r.modelAlerts?.length;case 'auth':return r.auth;case 'recentZero':return !r.first;case 'recoverable':return r.authState==='恢复待清标';case 'no24':return !r.n;case 'soon':return soon(r);case 'expired':return r.expiry==='已到期';case 'low':return low(r);case 'ready':return r.eligible;case 'member':return r.member;case 'out':return !r.member;case 'check':return r.member&&!r.eligible;case 'over':return r.lifetime>100;case 'change':return r.change;case 'unsynced':return r.auth&&!r.tag.includes('需要重新授权');default:return !g||r.status===g}
}
const select=(key,title,pairs)=>`<select aria-label="${title}" data-select="${key}"><option value="">${title}</option>${pairs.map(([k,v])=>`<option value="${esc(k)}" ${filters[key]===k?'selected':''}>${esc(v)}</option>`).join('')}</select>`
const choices=k=>[...new Set(rs.map(r=>r[k]))].sort().map(s=>[s,s])
function listCard(title,mini=false){
 let controls=`<div class="filters"><input type="search" aria-label="搜索账号" id="search" value="${esc(filters.q||'')}" placeholder="${offline?'搜索编号、空间':'搜索邮箱、空间或编号'}">${select('plan','全部套餐',choices('plan'))}${select('space','全部空间',choices('space'))}${select('g','全部状态',Object.entries(active==='auth'&&rs.some(r=>r.probeChange)?{probeChange:'本机授权状态变化',...groups}:groups))}${select('tag','当前标签',choices('tag'))}${mini?'':select('expiry','到期时间',choices('expiry'))+select('confidence','近期样本',choices('confidence'))+select('suggest','建议标签',choices('suggest'))+select('authState','授权状态',choices('authState'))}${btn('reset','重置','','textbtn')}</div>`
 return card(`${title}<span id="total" class="count"></span>`,controls+'<div id="selection"></div><div id="list"></div>',mini?btn('nav:accounts','查看全部','next','textbtn'):btn('readme','评估口径','info','textbtn'))
}
function filterRows(){
 let q=(filters.q||'').trim().toLowerCase()
 let a=rs.filter(r=>(active!=='auth'||needsAttention(r))&&(!q||[r.email,r.space,r.plan,r.key].join(' ').toLowerCase().includes(q))&&matches(r,filters.g)&&['space','plan','tag','expiry','confidence','authState','suggest'].every(k=>!filters[k]||filters[k]===r[k]))
 if(order){a.sort((r,s)=>{let v=r[order],w=s[order];if(v==null)return w==null?0:1;if(w==null)return -1;return (descend?-1:1)*(typeof v==='string'?v.localeCompare(w):v-w)})}
 else if(active==='labels')a.sort((r,s)=>Number(s.change)-Number(r.change)||Number(s.auth)-Number(r.auth)||s.fail-r.fail)
 else if(filters.g==='soon')a.sort((r,s)=>r.expires.localeCompare(s.expires))
 else a.sort((r,s)=>Number(s.member)-Number(r.member)||Number(s.auth)-Number(r.auth)||s.n-r.n)
 return a
}
function meter(r,k){
 const n=r[k];if(r.status!=='available'||n==null)return `<span title="${esc(r.updated||'')} · 上次 ${n==null?'未知':n+'%'}" class="dim">${desc[r.status]||'待核实'}</span>`
 return `<span class="meter ${n<=(k==='w'?10:Math.max(20,r.floor||0))?'low':''}"><i style="width:${n}%"></i></span>${n}%`
}
function who(r){return `<button class="account" data-act="row:${r.key}" title="${esc(mask(r))}">${esc(mask(r))}</button><small>${esc(r.plan)} · ${esc(r.space)}</small>`}
function table(){
 if(!$('list'))return
 const a=filterRows(),size=active==='home'?8:15, pages=Math.max(1,Math.ceil(a.length/size));page=Math.min(Math.max(1,page),pages)
 $('total').textContent=a.length
 const labels=active==='labels',mini=active==='home',authView=active==='auth',col=authView?[['','账号 / 空间'],['member','范围'],['authState','授权状态'],['tag','当前标签'],['status','额度缓存'],['updated','最近采集'],['expires','订阅到期']]:labels?[['','账号 / 空间'],['member','范围'],['tag','现有标签'],['suggest','建议标签'],['fixed','同档请求'],['fixedFail','同档失败'],['first','5h 首发'],['','判断依据']]:
 [['','账号 / 空间'],['member','服务状态'],['tag','当前标签'],['confidence','5h 样本'],['h','5h 剩余'],['w','周剩余'],['balance','有效余额'],['all5','5h 请求'],['n','24h 请求'],['fail','失败'],['hits','满载尝试'],['expires','订阅到期'],...(!mini?[['lifetime','累计满载'],['first','5h 首发'],['hit','首次满载'],['recover','重试成功'],['median','耗时中位']]:[])]
 selectionBar(a);let html='<div class="scroll"><table><thead><tr>'+selectHead(a)+col.map(([k,t])=>`<th>${k?btn('sort:'+k,t+(order===k?(descend?' ↓':' ↑'):''),'',''):t}</th>`).join('')+'<th></th></tr></thead><tbody>'
 const start=(page-1)*size
 for(let r of a.slice(start,start+size)){
  const state=!r.member?badge('池外'):r.paused?badge('已暂停','amber'):r.auth?badge('授权异常','red'):r.eligible?badge('通过初筛','green'):badge('待核实','amber')
  const x=authView?[who(r),r.member?'池内':'池外',authBadge(r),label(r.tag),esc(desc[r.status]||'待核实'),qtime(r.updated),qtime(r.expires)]:labels?[who(r),r.member?'池内':'池外',label(r.tag),r.change?label(r.suggest):'<span class="dim">保留</span>',fmt(r.fixed),fmt(r.fixedFail),fmt(r.first),`<span style="white-space:normal;display:block;min-width:170px;max-width:280px">${esc(r.reason)}</span>`]:
  [who(r),state,label(r.tag),confidenceBadge(r),meter(r,'h'),meter(r,'w'),r.balance==null?'—':r.balance+'%',fmt(r.all5),fmt(r.n),fmt(r.fail),fmt(r.hits),`<span class="${soon(r)||r.expiry==='已到期'?'warn':''}">${r.expires?.slice(0,10)||'未知'}</span>`,...(!mini?[fmt(r.lifetime),fmt(r.first),fmt(r.hit),fmt(r.recover),r.median==null?'—':r.median+' s']:[])]
  html+=`<tr data-row="${r.key}">${selectBox(r)}${x.map(v=>'<td>'+v+'</td>').join('')}<td>${btn('row:'+r.key,'','next','textbtn','aria-label="查看详情"')}</td></tr>`
 }
 html+='</tbody></table></div>'
 if(!a.length)html+='<div class="empty">没有匹配的账号，请调整筛选条件。</div>'
 html+=`<div class="pagination"><span>${a.length?start+1:0}–${Math.min(start+size,a.length)} / ${a.length} 个账号</span><div class="inline">${btn('prev','','back','',`aria-label="上一页" ${page<=1?'disabled':''}`)}${page} / ${pages}${btn('next','','next','',`aria-label="下一页" ${page>=pages?'disabled':''}`)}</div></div>`
 $('list').innerHTML=html;syncChecks(a)
}
function spaces(){
 let sets=new Map()
 for(let r of rs){let k=r.plan==='Plus'?'p':r.spaceKey;if(!sets.has(k))sets.set(k,[]);sets.get(k).push(r)}
 let a=[...sets.values()].sort((a,b)=>b.length-a.length)
 let rows=a.map(g=>{let r=g[0],over=g.filter(v=>v.lifetime>100)
 return `<tr><td>${btn('space:'+rs.indexOf(r),r.space,'','textbtn')}<small>${r.plan==='Plus'?g.length+' 个独立空间':g.every(v=>v.spaceKnown)?'唯一日志标识':'含按名称归类'}</small></td><td>${esc(r.plan)}</td><td>${g.length}</td><td>${g.filter(v=>v.member).length}</td><td>${g.filter(v=>v.auth).length}</td><td>${g.filter(soon).length}</td><td>${fmt(sum(g,'n'))}</td><td>${fmt(sum(g,'fail'))}</td><td>${fmt(sum(g,'hits'))}</td><td>${over.length}</td><td>${fmt(sum(over,'lifetime'))}</td></tr>`}).join('')
 return card('套餐与空间',grid(['空间','套餐','账号','在池','需授权','7 天内到期','24h 请求','失败','24h 满载','累计超百账号','超百账号累计满载'],rows)+`<div class="pad sub">Plus 每个账号均为个人空间，合并展示。Team 优先按近 30 天内唯一的工作区日志标识分组，无唯一标识时按名称归类。累计满载按本机现存日志中每个账号严格大于 100 次筛选，起始于 ${esc(d.lifetimeStart||'暂无记录')}。</div>`,btn('filter:over','查看累计超百账号','next','textbtn'),'section')+reliability()
}
function grid(headers,body){return `<div class="scroll"><table><thead><tr>${headers.map(t=>'<th>'+esc(t)+'</th>').join('')}</tr></thead><tbody>${body}</tbody></table></div>`}
function reliability(){
 const o=d.observed,t=d.service,first=sum(rs,'first'),hit=sum(rs,'hit'),f=d.diag
 return `<div class="split">${card('24 小时服务日志',`<div class="body">${kv([['全部请求',fmt(t.n)],['最终成功',fmt(t.ok)],['客户端取消',fmt(t.cancel)],['最终失败',fmt(t.fail)],['满载尝试',fmt(t.hits)],['重试后成功',fmt(t.outcomes.recovered||0)],['未恢复尝试',fmt(t.outcomes.failed||0)],['取消尝试',fmt(t.outcomes.cancelled||0)]])}<p>全服务包含已移出或未分配账号的记录。当前订阅账号涉及 ${fmt(d.unique)} 个遇到满载的请求。同一请求可能多次尝试。</p></div>`)}
 ${card('5 小时首发诊断',`<div class="body">${kv([['同档首发覆盖',sumText(f.fixedObserved,f.fixedTotal)],['首次满载率',pc(hit,first)],['满载后成功',sumText(sum(rs,'recover'),hit)],['最终失败',fmt(sum(rs,'recentFail'))],['返回模型差异',sumText(o.differentResponse,o.modelCovered)],['推理档位差异',sumText(o.effortChanged,o.effortCovered)]])}<p>前四项仅含 ${esc(d.model)} / ${esc(d.effort)}。后两项对照全部可比诊断，无法据此判断回答质量。</p></div>`)}</div>`
}
function labels(){
 const ch=rs.filter(r=>r.change),auth=rs.filter(r=>r.auth)
 let body=`<section class="stats">${stat('建议更新',ch.length,'不改动成员和额度设置','tag')+stat('授权标签待同步',rs.filter(r=>matches(r,'unsynced')).length,'依据本机明确授权标记','key','red')+stat('建议优先复测',rs.filter(r=>r.suggest==='优先复测').length,'需关注近期失败与恢复','up','amber')+stat('建议暂缓使用',rs.filter(r=>r.suggest==='暂缓使用').length,'不会自动移出服务','clock','blue')}</section>`
 let txt=d.needsCheck?'上次操作未完整核验，请重新评估后核对。':d.written?'该批次已经写入。请查看最新快照。':d.locked?'已锁定提交。'+d.locked:!ch.length?'当前管理标签与建议一致。':offline?'本报告只展示预览。更新标签请进入桌面本机面板。':!env.writesEnabled?'只读模式下可核对建议。需要更新标签时，请以 --allow-write 启动面板。':!d.canApply?'历史记录或过期预览仅供核对。请重新评估后再提交。':'仅提交勾选的建议。保留自定义标签，复核清单并确认后才会写入。'
 return body+note(txt,d.locked?'amber':'blue',offline?'':btn('journal','变更记录与回滚','clock','btn tiny'))+listCard('标签建议')
}

function routing(){
 const avail=m.filter(r=>r.status==='available'),eq=m.filter(r=>r.floor>=20),count=t=>m.filter(r=>r.eligible&&r.h>t&&r.w>10).length
 const bands=[['24 小时内','24 小时内'],['1–3 天','1–3 天'],['3–7 天','3–7 天'],['7 天以上','7 天以上'],['已到期','已到期'],['未知','未知']]
 const times=bands.map(([k,t])=>{let a=rs.filter(r=>r.expiry===k);return `<tr><td>${btn('expiry:'+k,t,'','textbtn')}</td><td>${a.length}</td><td>${a.filter(r=>r.member).length}</td><td>${a.filter(r=>r.eligible).length}</td><td>${a.filter(r=>r.auth).length}</td></tr>`}).join('')
 const dist=['available','stale','failed','unavailable'].map(k=>[desc[k],m.filter(r=>r.status===k).length])
 return `<div class="split">${card('当前调度设置',`<div class="body">${kv([['API 服务',d.enabled?'已启用':'已停用'],['路由策略',d.route==='auto'?'自动（推荐）':d.route],['会话保持',d.affinity?'开启':'关闭'],['已暂停',m.filter(r=>r.paused).length],['五小时下限 ≥ 20%',sumText(eq.length,m.length)],['自定义规则',d.rules],[d.coveragePatch||d.idleGap===15?'新会话优先顺序':'同分排序',d.coveragePatch&&d.route==='auto'?'满额未用 → 最久未用 → 临期':d.idleGap===15?'15 个百分点内 · 近期未用 → 临期':d.fairPatch?'近期未用 → 临期':d.patch?'临期优先':'未核实'],['API Key 配置',d.apiKeys]])}<p>${d.coveragePatch&&d.route==='auto'?'同优先级、同档订阅中，先找近 5 小时未使用的账号，优先五小时余额 100% 的账号，再按最久未用、临期和余额排序。保留指定账号和会话绑定。五小时余额须高于 20%，周余额须高于 10%，并满足逐户下限。历史不可用时回到原生调度。':d.idleGap===15&&d.route==='auto'?'在相同优先级的 Plus 和 Team 等同档订阅中，以最高有效余额为基准。相差不超过 15 个百分点时，优先近 5 小时未用的账号，再选临期号。没有符合条件的闲置账号时按原自动规则选择。保留已有会话绑定和指定账号。':d.patch&&d.route==='auto'?'仅当原生自动评分、账号优先级和实际套餐相同时，'+(d.fairPatch?'先选近 5 小时未使用的账号，再选订阅到期更早的账号。':'优先选择订阅到期更早的账号。')+'仍相同时沿用轮转。原会话保留既有绑定。':'未核实自动调度的同分排序。'} 这里只显示本机配置。实际分配还受会话绑定、暂停和额度等条件影响。</p></div>`,badge('只读检查','green'))}
 ${card('服务池额度缓存',`<div class="body">${kv(dist)}<p>有效缓存要求剩余额度窗口为 300 / 10,080 分钟，采集距评估不超过 15 分钟，且重置时间有效。日志不代替实时授权检查。</p><p>周额度不高于 10% 的池内账号有 ${m.filter(low).length} 个。当前有效记录中另有 ${avail.filter(r=>r.credits>0).length} 个账号有重置次数。</p></div>`)}</div>
 <div class="split">${card('订阅到期分布',grid(['到期区间','订阅账号','在池','通过初筛','需授权'],times)+'<div class="pad sub">按评估时点起算，到期时间取本机订阅摘要。额度重置时间请在账号详情中查看。</div>')}
 ${card('五小时下限模拟',`<div class="body"><div class="summarylist">${[20,30,45].map(t=>`<div><div class="flex"><span>剩余高于 ${t}%</span><b>${count(t)} 个</b></div><div class="stack"><span style="background:#269b8a;width:${100*count(t)/Math.max(m.length,1)}%"></span></div></div>`).join('')}</div><p>在通过初筛且周余额高于 10% 的账号中测算。保留已有更高下限，不修改实际配置。</p></div>`)}</div>`
}
function past(){
 const idx=hs.findIndex(h=>h.id===d.id),cur=hs[idx],prev=hs[idx+1],items=[['账号','size'],['池内','member'],['通过初筛','eligible'],['需授权','auth'],['请求','n'],['失败','fail'],['取消','cancel'],['满载','hits'],['建议变更','changes']]
 let delta=''
 if(prev){
  const diff=k=>prev[k]==null||cur[k]==null?'—':(cur[k]>prev[k]?'+':'')+fmt(cur[k]-prev[k])
  delta='<section class="stats">'+[['在池账号变化','member','user','blue'],['需授权变化','auth','key','amber'],['24h 失败变化','fail','up','violet'],['24h 满载变化','hits','quota','green']].map(([t,k,ic,c])=>stat(t,diff(k),'上次 '+fmt(prev[k])+' · 本次 '+fmt(cur[k]),ic,c)).join('')+'</section>'
 }
 return delta+card('评估记录',grid(['北京时间',...items.map(a=>a[0]),'完成成功率',''],hs.map(o=>`<tr><td>${esc(o.at)} ${o.id===d.id?badge('正在查看','green'):''}</td>${items.map(([t,k])=>'<td>'+fmt(o[k])+'</td>').join('')}<td>${pc(o.ok,o.ok+o.fail)}</td><td>${o.id==='prior'?'早期摘要':offline?'快照':btn('history:'+o.id,'打开','','textbtn')}</td></tr>`).join(''))+'<div class="pad sub">每行使用该次评估时的导入订阅名单，均为向前滚动 24 小时，窗口可能重叠。空白项代表当时未采集。历史快照只读，新的复核不会覆盖旧记录。</div>')
}
function draw(){
 let h=head()
 if(!d){$('main').innerHTML=h+'<div class="card empty">先启动 Cockpit 的 Codex API 服务，再点击「只读评估」。<br>评估只查看本机记录，不会发起模型请求或更改账号标签。</div>';return}
 if(hs[0]?.id!==d.id&&!offline)h+=note('正在查看历史记录。','amber',btn('latest','回到最新','','textbtn'))
 if(!offline&&Date.now()/1000-d.epoch>900)h+=note('这份快照已超过 15 分钟。点击「只读评估」读取最新本机记录。','amber')
 h+=d.notes.map(s=>note(s,'amber')).join('')
 const body={home,accounts:()=>listCard('全部订阅账号')+`<div style="height:18px"></div>`+reliability(),labels,spaces,models:modelPage,auth:authPage,route:()=>coveragePanel()+routing(),history:historyPage,settings:settingsPage}[active]()
 $('main').innerHTML=h+body+`<div class="foot flex"><span>${esc(d.start)} 至 ${esc(d.at)}　·　${rs.length} 个订阅账号，另有 ${d.apiKeys} 条 API Key 配置未纳入评级。</span>${btn('readme','查看口径','info','textbtn')}</div>`
 table();plot();if(active==='settings'&&!offline)showSchedule();if(active==='auth'&&!offline)showDetectionStatus()
}
function modal(title,body,buttons=''){
 let el=$('modal')
 el.innerHTML=`<div class="card-head"><h2>${esc(title)}</h2>${btn('close','','x','close','aria-label="关闭"')}</div><div class="body">${body}</div><div class="actions">${buttons||btn('close','关闭')}</div>`;el.setAttribute('aria-label',title);el.showModal()
}
const runtimeCliStates=new Map([
 ['connected',['已连接']],
 ['disconnected',['未连接','请在当前 Windows 用户下启动 Cockpit，再刷新状态。']],
 ['missing',['未找到','请在 Cockpit 设置中安装 CLI，再刷新状态。']],
 ['timeout',['检查超时','请稍候，再刷新 CLI 状态。']],
 ['invalid',['状态响应格式异常','请在 Cockpit 设置中更新 CLI，再刷新状态。']],
 ['unavailable',['无法检查','请重启 Cockpit，再刷新 CLI 状态。']]
])
const runtimeAdapterStates=new Map([
 ['ready',['可用']],
 ['missing',['未找到','请重新打开发布版 Windows 单 EXE，或重新构建源码版原生适配器。']],
 ['timeout',['检查超时','请稍候，再刷新适配器状态。']],
 ['incompatible',['版本不兼容','请从发布页下载最新版 Windows 单 EXE。']],
 ['unavailable',['无法检查','请重新打开面板，再刷新适配器状态。']]
])
const runtimeVersionPattern=/^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)$/
async function checkRuntime(){
 if(offline||$('modal').open)return
 modal('检查环境','<div id="runtimeStatus" role="status"></div>',btn('close','关闭')+btn('runtimeRefresh','刷新状态','refresh','btn primary','id="runtimeRefresh"'))
 await refreshRuntime()
}
async function refreshRuntime(){
 const status=$('runtimeStatus'), refresh=$('runtimeRefresh')
 if(!status||!refresh||refresh.disabled)return
 const visible=()=>$('modal').open&&status===$('runtimeStatus')
 refresh.disabled=true
 status.textContent='正在检查 Cockpit CLI 和原生适配器…'
 try{
  const result=await api('runtimeStatus')
  if(!visible())return
  const version=$('appVersion').textContent
  const [cli,cliHelp]=runtimeCliStates.get(result?.cli?.state)||['状态不可用','请刷新 CLI 状态。']
  const [adapter,adapterHelp]=runtimeAdapterStates.get(result?.adapter?.state)||['状态不可用','请刷新适配器状态。']
  const adapterVersion=result?.adapter?.version
  const validVersion=typeof adapterVersion==='string'&&adapterVersion.length<=23&&runtimeVersionPattern.test(adapterVersion)
  status.innerHTML=kv([['面板版本',version],['Cockpit CLI',cli],['原生适配器',validVersion?`${adapter} · v${adapterVersion}`:adapter]])
   +[cliHelp,adapterHelp].filter(Boolean).map(help=>`<p>${esc(help)}</p>`).join('')
 }catch{
  if(visible())status.textContent='无法获取环境状态，请刷新状态。'
 }finally{
  if(visible())refresh.disabled=false
 }
}
function detail(r){
 let p=r.status==='available'?'':'上次记录 · '
 const unit=a=>a==null?'—':a+'%'
 modal(mask(r),`${statusStrip(r)}<div class="inline">${label(r.tag)}${badge(r.plan,'blue')}${badge(r.member?'池内':'池外')}${r.auth?badge('需重新授权','red'):''}</div><p>${esc(r.space)} · ${r.eligible?'通过初筛':'未纳入初筛通过数'} · 订阅到期 ${esc(r.expires||'未知')}</p><h3>管理标签建议　${label(r.suggest)}</h3><p>${esc(r.reason)}</p><h3>本机额度</h3>${kv([['账号编号',r.key],['授权标记',r.auth?'需重新授权':'未标记异常'],['额度检查',r.quotaCheck],[p+'5h 剩余',unit(r.h)],[p+'周剩余',unit(r.w)],['5h 重置',qtime(r.hr)],['周重置',qtime(r.wr)],['5h / 周下限',unit(r.floor)+' / '+unit(r.wfloor)],['可用重置次数',r.credits],['上次采集',qtime(r.updated)],['最近请求',qtime(r.last)]])}<h3>24 小时全模型</h3>${kv([['请求 / 成功',sumText(r.n,r.ok)],['失败 / 取消',sumText(r.fail,r.cancel)],['满载尝试',r.hits],['成功耗时中位数',r.median==null?'—':r.median+' 秒'],['完成请求成功率',pc(r.ok,r.ok+r.fail)],['留存日志累计满载',r.lifetime]])}<h3>${esc(d.model)} / ${esc(d.effort)}</h3>${kv([['24h 同档请求',r.fixed],['24h 同档失败率',pc(r.fixedFail,r.fixed)],['5h 首发 / 满载',sumText(r.first,r.hit)],['首次满载率',pc(r.hit,r.first)],['满载后成功',r.recover],['最终失败',r.recentFail]])}${rowAnalytics(r)}`)
}
function readme(){
 modal('评估口径',explain())
}
function confirmSync(){
 if(offline||!env.writesEnabled)return
 modal('确认同步全部管理标签','<p>将重新评估全部订阅账号，不限于已勾选的行。若本机证据不足，可能通过 Cockpit 刷新额度，以核对授权恢复。</p><p>确认恢复后会清除“需要重新授权”，再同步六类评级。保留自定义标签及“需要重新导入”。部分变更无法回滚，额度下限、路由和成员不变。</p>',btn('close','取消')+btn('confirmSync','确认同步全部标签','','btn danger'))
}
function confirmLabels(){
 const changes=filterRows().filter(r=>r.change&&selected.has(r.key))
 checkedPlan=changes.map(r=>r.key)
 if(!d.canApply||!changes.length||offline)return
 modal('核对 '+changes.length+' 个标签变更',note('只更新下面勾选的管理标签。授权保护标签不能通过普通回滚清除，服务配置保持不变。','amber')+grid(['账号','原标签','拟写入'],changes.map(r=>`<tr><td>${esc(mask(r))}<small>${esc(r.space)}</small></td><td>${label(r.tag)}</td><td>${label(r.suggest)}</td></tr>`).join(''))+`<p><label><input type="checkbox" id="consent"> 我已核对以上 ${changes.length} 项，确认更新管理标签</label></p>`,btn('close','取消')+btn('apply','确认更新','','btn danger','disabled id="approve"'))
 $('consent').onchange=()=>$('approve').disabled=!$('consent').checked
}
function go(k,f={}){resetScope();active=k;filters=f;draw();window.scrollTo(0,0)}
document.addEventListener('click',async e=>{
 if(e.target.closest('input,select,.pick'))return
 const t=e.target.closest('[data-act]'),tr=e.target.closest('tr[data-row]')
 const a=t?.dataset.act||(tr?'row:'+tr.dataset.row:'')
 if(!a)return
 const [act,v]=a.split(':')
 try{
  if(working&&!['close','readme'].includes(act))return
  if(reauthDialog.actions.has(act)){await reauthDialog.run(act);return}
  if(tagEmailDialog.actions.has(act)){await tagEmailDialog.run(act);return}
  if(await extraAction(act,v,t))return
  switch(act){
   case 'nav':go(v,v==='labels'&&rs.some(r=>r.change)?{g:'change'}:{});break
   case 'runtimeStatus':await checkRuntime();break
   case 'runtimeRefresh':if($('modal').open)await refreshRuntime();break
   case 'enableWrite':modal('开启标签写入','<p>将打开允许写入的面板。手动同步和清理仍需确认；定时同步沿用已保存的设置。</p>',btn('close','取消')+btn('confirmWrite','打开允许写入的面板','','btn primary'));break
   case 'confirmWrite':$('modal').close();await api('enableWrite',{confirm:'open-write-session'});notify('已请求打开允许写入的面板，请使用新打开的页面。');break
   case 'review':await start('review');break
   case 'reviewSync':confirmSync();break
   case 'confirmSync':if(!offline&&env.writesEnabled){$('modal').close();await start('reviewSync',{confirm:'sync-all-reviewed-labels'})}break
   case 'export':exportDialog();break
   case 'doExport':await doExport();break
   case 'eye':await togglePrivacy();break
   case 'metric':metric=v;document.querySelectorAll('[data-act^="metric:"]').forEach(b=>b.classList.toggle('sel',b===t));plot();break
   case 'prev':page--;table();break
   case 'next':page++;table();break
   case 'sort':descend=order===v?!descend:v!=='expires';order=v;page=1;table();break
   case 'row':detail(rs.find(r=>r.key===v));break
   case 'reset':resetScope();draw();break
   case 'filter':go('accounts',{g:v});break
   case 'space':go('accounts',{space:rs[+v].space});break
   case 'expiry':go('accounts',{expiry:v});break
   case 'latest':case 'history':resetScope();active='home';await load(v);window.scrollTo(0,0);break
   case 'confirm':confirmLabels();break
   case 'apply':if($('consent')?.checked&&d.canApply){$('modal').close();await start('apply',{id:d.id,sha:d.planSha,count:checkedPlan.length,keys:checkedPlan,confirm:'apply-reviewed-labels'})}break
   case 'close':$('modal').close();reauthDialog.discard();break
   case 'readme':readme();break
  }
 }catch(e){notify(e.message,true)}
})
document.addEventListener('input',e=>{if(e.target.id==='search'){selected.clear();filters.q=e.target.value;page=1;table()}})
document.addEventListener('change',e=>{if(e.target.dataset.select){selected.clear();filters[e.target.dataset.select]=e.target.value;page=1;table()}})
window.addEventListener('resize',plot)
function boot(){load().then(()=>tagEmailDialog.onStartup()).catch(e=>{$('main').innerHTML='<div class="empty">无法连接本机评估服务。请从桌面重新打开「Cockpit 账号评估」。</div>'})}
