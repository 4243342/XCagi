import type { BrowserWindow } from 'electron'
import { createHmac, timingSafeEqual } from 'node:crypto'
import { desktopWorkspaceToken } from './backend-env'

type Data = Record<string, string>
type Command = { issued:number; id:string; scope:string; tool:string; kind:'profile'|'number'|'name'|'fan'|'contacts'; target:string; check:boolean }
const origin = 'https://www.douyin.com'
const sign = (s:string, result=false) => createHmac('sha256',desktopWorkspaceToken)
  .update((result ? 'xcagi-follow-result-v1:' : 'xcagi-follow-v1:')+s).digest('hex')

// This function is serialized into the same sandboxed isolated world as reception.
// Locate the profile header only. A feed card, following count or menu is not an action.
export function inspectFollow(kind:string, target:string, submit:boolean, expected:string): Data {
  if (location.origin !== 'https://www.douyin.com') return {state:'changed'}
  const text = (el:HTMLElement) => el.innerText?.replace(/[\u200b\ufeff]/g,'').trim() || ''
  const visible = (el:HTMLElement) => el.getClientRects().length && getComputedStyle(el).visibility === 'visible'
  const numberOf = (el:HTMLElement) => text(el).match(/抖音号\s*[：:]\s*([\w.-]+)/)?.[1] || ''
  if (/请完成验证|安全验证|使用原设备扫码|请进行验证|拖动滑块完成/.test(text(document.body))) return {state:'verify'}
  if (kind !== 'profile') {
    if (!location.pathname.startsWith('/search/')) return {state:'changed'}
    const matches = new Map<string,string>()
    for (const link of document.querySelectorAll<HTMLAnchorElement>('a[href*="/user/"]')) {
      const slug = link.pathname.match(/^\/user\/([\w-]{16,128})\/?$/)?.[1]
      if (!slug || !visible(link) || link.origin!==location.origin) continue
      let row: HTMLElement|null = link
      while (row && row!==document.body && !numberOf(row)) row = row.parentElement
      if (!row || row===document.body || (text(row).match(/抖音号\s*[：:]/g)||[]).length!==1) continue
      if (Array.from(row.querySelectorAll<HTMLAnchorElement>('a[href*="/user/"]')).some(a=>a.pathname!==link.pathname)) continue
      const number = numberOf(row)
      if (kind==='number' ? number===target : text(link)===target || text(row).split('\n').some(line=>line.trim()===target))
        matches.set(slug,number)
    }
    if (matches.size>1) return {state:'ambiguous'}
    const [found] = matches
    if (found) return {state:'candidate',slug:found[0],number:found[1]}
    return {state:/暂无搜索结果|没有找到相关/.test(text(document.body))?'ambiguous':'loading'}
  }
  if (location.pathname!=='/user/'+target) return {state:'changed'}
  const heading = document.querySelector<HTMLElement>('h1')
  if (!heading || !visible(heading)) return {state:'loading'}
  let detail='header'
  for (let root=heading.parentElement; root && root!==document.body; root=root.parentElement) {
    const number = numberOf(root)
    if (!number) continue
    if (expected && expected!==number) return {state:'changed'}
    if (root.querySelector('a[href*="/video/"]') || (text(root).match(/抖音号\s*[：:]/g)||[]).length!==1) break
    // In the web profile, the relationship can be a styled label beside 私信.
    // Never treat the 关注 counter or bio as an action.
    const label = (el:HTMLElement) => {
      const value = text(el).replace(/\s+/g,'')
      if (value) return value
      const hint = (el.getAttribute('aria-label') || el.title || '').trim()
      return /^(已关注|互相关注|已互关|已申请|已请求|等待通过)$/.test(hint) ? hint : ''
    }
    const controls = Array.from(root.querySelectorAll<HTMLElement>('button,[role="button"],span,div'))
      .filter(el=>visible(el) && /^(?:[+＋]?关注|回关|已关注|互相关注|已互关|已申请|已请求|等待通过|私信)$/.test(label(el)))
    detail = [...new Set(controls.map(label))].join(',') || 'controls'
    const message = controls.find(el=>label(el)==='私信')
    // Some profiles expose relationship state only in the action beside 私信.
    // Only read an explicit relationship, never infer it from an icon or friend count.
    for (let bar=message?.parentElement; bar && bar!==root && !numberOf(bar); bar=bar.parentElement) {
      if (/粉丝|获赞|作品|\d/.test(text(bar)) || bar.querySelector('h1,a[href]')) break
      const labels = Array.from(bar.querySelectorAll<HTMLElement>('[aria-label],[title]')).filter(visible)
      if (labels.some(el=>[el.title,el.getAttribute('aria-label')].some(hint=>
        hint && /^(已关注|互相关注|已互关|取消关注)$/.test(hint.trim())))) return {state:'already',number}
    }
    let area = message?.parentElement
    while (area && area!==root && !controls.some(el=>area!.contains(el) && label(el)!=='私信'))
      area = area.parentElement
    const group = area && area!==root && !numberOf(area) && !area.querySelector('h1,a[href]') &&
      !/粉丝|获赞|作品|\d/.test(text(area)) ? area : null
    const buttons = new Set<HTMLElement>()
    for (const el of controls) {
      if (label(el)==='私信' || (group && !group.contains(el))) continue
      const button = el.closest<HTMLElement>('button,[role="button"]')
      if (button) {
        if (label(button)===label(el)) buttons.add(button)
      } else if (group && !controls.some(other=>el!==other && el.contains(other)) &&
        (getComputedStyle(el).cursor==='pointer' || /^(已|互相|等待)/.test(label(el)))) buttons.add(el)
    }
    if (!buttons.size) continue
    if (buttons.size!==1) return {state:'ambiguous'}
    const [button] = buttons
    if (['已关注','互相关注','已互关'].includes(label(button))) return {state:'already',number}
    if (['已申请','已请求','等待通过'].includes(label(button))) return {state:'pending',number}
    if (button.matches(':disabled,[aria-disabled="true"]')) return {state:'unavailable',number}
    if (!submit) return {state:'available',number}
    if (!expected || !button.isConnected || button.closest('a[href]')) return {state:'changed'}
    button.click()
    return {state:'clicked',number}
  }
  return {state:'loading',detail}
}

// Serialized only into a separate read-only copy of the connected account's own profile.
export function following(names:string[], service:string, opened:boolean):Data {
  if (location.origin!=='https://www.douyin.com' || location.pathname!=='/user/self') return {state:'changed'}
  const text=(e:HTMLElement)=>e.innerText?.replace(/[\u200b\ufeff]/g,'').trim() || ''
  const visible=(e:HTMLElement)=>e.getClientRects().length && getComputedStyle(e).visibility!=='hidden'
  const number=text(document.body).match(/抖音号\s*[：:]\s*([\w.-]+)/)?.[1]
  if (!number) return {state:'loading'}
  if (number!==service) return {state:'changed'}
  const search=Array.from(document.querySelectorAll<HTMLInputElement>('input[placeholder*="搜索用户名字"]')).find(visible)
  if (!search) {
    if (!opened) {
      const label=Array.from(document.querySelectorAll<HTMLElement>('span,div')).reverse()
        .find(e=>visible(e) && /^关注\s*\d+$/.test(text(e)) && !e.closest('a,button,[role=button]'))
      if (label) { label.click(); return {state:'opened'} }
    }
    return {state:'loading'}
  }
  if (search.value) return {state:'changed'}
  for (let root=search.parentElement;root && root!==document.body;root=root.parentElement) {
    const tab=root.querySelector<HTMLElement>('[role=tab][aria-selected=true]')
    if (!tab) continue
    const count=text(tab).match(/^关注\s*[（(](\d+)[)）]$/)?.[1]
    if (!count || root.querySelector('h1')) return {state:'changed'}
    const users=new Map<string,Set<string>>()
    for (const a of root.querySelectorAll<HTMLAnchorElement>('a[href*="/user/"]')) {
      const id=a.pathname.match(/^\/user\/([\w-]{16,128})\/?$/)?.[1]
      if (!id || a.origin!==location.origin || !visible(a) || !text(a)) continue
      if (!users.has(id)) users.set(id,new Set())
      users.get(id)!.add(text(a))
    }
    if (users.size!==Number(count)) continue
    if (names.some(name=>[...users.values()].filter(labels=>labels.has(name)).length>1)) return {state:'ambiguous'}
    const ids=names.map(name=>{
      const hits=[...users].filter(([,labels])=>labels.has(name))
      return hits.length===1?hits[0][0]:''
    })
    return {state:'contacts',slug:JSON.stringify(ids)}
  }
  return {state:'loading'}
}

export async function follow(data:Data, scope:string, service:string, open:(url:string)=>BrowserWindow,
  live:()=>boolean, account:()=>Promise<Data>, used:Set<string>, fan:(name:string)=>Promise<Data>):Promise<Data> {
  const raw=data.payload || '', actual=Buffer.from(data.signature || ''), expected=Buffer.from(sign(raw))
  if (!scope || !live() || actual.length!==expected.length || !timingSafeEqual(actual,expected)) return {error:'关注指令无效'}
  const cmd:Command=JSON.parse(raw)
  if (cmd.scope!==scope || cmd.tool!=='douyin_follow' || !/^[a-f0-9]{32}$/.test(cmd.id)
      || !Number.isSafeInteger(cmd.issued) || Date.now()-cmd.issued>30000 || cmd.issued>Date.now()+1000
      || !['profile','name','number','fan','contacts'].includes(cmd.kind) || used.has(cmd.id)) return {error:'重复或过期的关注请求'}
  used.add(cmd.id)
  const finish = (state:string,number='',slug='') => {
    const result=JSON.stringify({id:cmd.id,state,number,slug})
    return {action:'follow_result',result,signature:sign(result,true)}
  }
  if (cmd.kind==='fan') {
    if (cmd.check!==true) return finish('changed')
    try {
      const found=await fan(cmd.target)
      const me=await account()
      if (!live() || me.role!=='self' || me.number!==service) return finish('changed')
      return finish(found.state || 'fan_missing','',found.slug)
    } catch {
      return finish('unavailable')
    }
  }
  if (cmd.kind==='contacts') {
    if (cmd.check!==true) return finish('changed')
    const roster=open(origin+'/user/self')
    roster.webContents.setAudioMuted(true)
    let opened=false
    try {
      const names=JSON.parse(cmd.target)
      for (let i=0; i<40 && live() && !roster.isDestroyed(); i++) {
        if (!roster.webContents.isLoadingMainFrame() && roster.webContents.getURL().startsWith(origin+'/user/self')) {
          const args=[names,service,opened].map(v=>JSON.stringify(v)).join(',')
          const result:Data=await roster.webContents.executeJavaScriptInIsolatedWorld(1001,[{code:'('+following.toString()+')('+args+')'}])
          if (result.state==='opened') opened=true
          else if (result.state!=='loading') {
            const me=await account()
            if (!live() || me.number!==service || me.role!=='self') return finish('changed')
            console.info('[小X接待] 关注列表匹配',result.state)
            return finish(result.state,'',result.slug)
          }
        }
        await new Promise(resolve=>setTimeout(resolve,150))
      }
      return finish('incomplete')
    } catch {
      return finish('unavailable')
    } finally {
      if (!roster.isDestroyed()) roster.destroy()
    }
  }
  const url = (slug:string) => origin+'/user/'+slug
  let slug = cmd.kind==='profile' ? cmd.target : '', number='', attempted=false
  const win = open(slug ? url(slug) : origin+'/search/'+encodeURIComponent(cmd.target)+'?type=user')
  win.webContents.setAudioMuted(true)
  const active=()=> live() && !win.isDestroyed()
  const inspect=async (kind:string,submit=false):Promise<Data>=>{
    if (!active()) return {state:'changed'}
    if (win.webContents.isLoadingMainFrame() || win.webContents.getURL()==='about:blank') return {state:'loading'}
    const args=[kind,slug || cmd.target,submit,number].map(v=>JSON.stringify(v)).join(',')
    return win.webContents.executeJavaScriptInIsolatedWorld(1001,[{code:'('+inspectFollow.toString()+')('+args+')'}])
  }
  const read=async(kind:string,after=false)=>{
    for(let i=0;i<40 && active();i++) {
      const result=await inspect(kind)
      if (result.state!=='loading' && !(after && result.state==='available')) return result
      await new Promise(resolve=>setTimeout(resolve,150))
    }
    return {state:after?'unknown':'unavailable'} as Data
  }
  try {
    if (!slug) {
      const found=await read(cmd.kind)
      if (found.state!=='candidate') return finish(found.state)
      if (cmd.kind==='name') return finish('candidate',found.number)
      if (cmd.target!==found.number) return finish('changed')
      slug=found.slug
      number=found.number
      if (!active()) return finish('changed')
      await win.loadURL(url(slug))
    }
    const before=await read('profile')
    const me=await account()
    if (!active() || me.role!=='self' || me.number!==service || before.number===service) return finish('changed')
    if (before.state!=='available' || cmd.check) return finish(before.state,before.number)
    if (data.chat_approval_mode!=='full' || Date.now()-cmd.issued>30000) return finish('manual')
    number=before.number
    if (!number) return finish('unavailable')
    attempted=true
    const click=await inspect('profile',true)
    if (click.state!=='clicked') return finish(click.state==='loading'?'unavailable':click.state,number)
    const changed=await read('profile',true)
    if (changed.state==='verify') return finish('verify')
    if (!active() || !['already','pending'].includes(changed.state)) return finish('unknown')
    // Never accept an optimistic client-side label as a completed follow.
    await win.loadURL(url(slug))
    const final=await read('profile')
    const current=await account()
    if (!active() || current.number!==service || current.role!=='self' || final.number!==number) return finish('unknown')
    return finish(final.state==='already'?'followed':final.state==='pending'?'pending':'unknown',number)
  } catch {
    return finish(attempted?'unknown':'unavailable')
  } finally {
    if (!win.isDestroyed()) win.destroy()
  }
}
