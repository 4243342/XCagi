/** Runs in the isolated Douyin world, with no access to the administrator or Node. */
export function comments(profile: string, action: string, original: string, reply: string, watch: (root:HTMLElement,profile:string)=>void): Record<string,string> {
  const origin = 'https://www.douyin.com'
  if (location.origin !== origin || location.pathname !== '/user/self') return {error:'请保留接待号主页'}
  const visible = (root: HTMLElement, selector: string) => Array.from(root.querySelectorAll<HTMLElement>(selector))
    .filter(e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden')
  const text = (e: HTMLElement) => (e.innerText || '').replace(/[\u200b\ufeff]/g,'').trim()
  const label = (root: HTMLElement, s: string) => Array.from(root.querySelectorAll<HTMLElement>('button,span,div'))
    .reverse().find(e=>e.textContent?.includes(s) && e.getClientRects().length && getComputedStyle(e).visibility!=='hidden' && text(e)===s)
  if (action==='challenge') {
    const needed = /使用原设备扫码|为确保是本人操作抖音账号|扫码验证，以确保为本人操作/.test(text(document.body)) ||
      visible(document.body,'iframe').some(el=>/验证码|安全验证|captcha|verify/i.test(el.title+' '+el.id))
    return {state:needed?'waiting':'clear'}
  }
  if (action==='fan') {
    if (!label(document.body,'互动消息')) return {state:'fan_missing'}
    const links = (root:HTMLElement) => visible(root,'a[href*="/user/"]') as HTMLAnchorElement[]
    const matches = new Map<string,string>()
    for (const link of links(document.body)) {
      const slug = link.pathname.match(/^\/user\/([\w-]{16,128})\/?$/)?.[1]
      if (link.origin!==origin || !slug || text(link)!==original) continue
      for (let row=link.parentElement; row && row!==document.body; row=row.parentElement) {
        const value=text(row)
        if (links(row).some(a=>a.origin!==origin || a.pathname!==link.pathname) || /评论了|提到了|赞了/.test(value)) break
        if (!value.includes('关注了你')) continue
        if (value.split('关注了你').length!==2) break
        const buttons=visible(row,'button,[role="button"]').map(text)
        const state=buttons.includes('回关')?'fan_available':buttons.some(t=>/^(互相关注|已互关|已关注)$/.test(t))?'fan_already':''
        if (state || !matches.has(slug)) matches.set(slug,state || 'fan_candidate')
        if (state) break
      }
    }
    if (matches.size!==1) return {state:matches.size?'ambiguous':'fan_missing'}
    const [[slug,state]]=matches
    return {state,slug}
  }
  const linked = (el: HTMLElement) => {
    const target = new URL((el as HTMLAnchorElement).href)
    return target.origin === origin && target.pathname === '/user/' + profile
  }
  const anchors = visible(document.body,'a[href*="/user/'+profile+'"]').filter(e=>linked(e) && text(e))
  const collapse = (t: string) => t.replace(/\s+/g,'')
  if (['read','locate','reopen'].includes(action)) {
    if (!label(document.body,'互动消息')) {
      const bell = label(document.body,'通知')?.getBoundingClientRect()
      return bell ? { x:String(Math.round(bell.left+bell.width/2)),y:String(Math.round(bell.top+bell.height/2)),
        status:'等待互动通知' } : {status:'未找到通知入口'}
    }
    const list: {id:string,message:string,at:number}[] = []
    // The same @mention can occur more than once, even without a thumbnail. Keep
    // the oldest key byte-for-byte compatible and never use the changing relative time.
    const occurrences = new Map<string,number>()
    for (const author of anchors.reverse()) {
      let row = author.parentElement
      for (let i=0; row && i<7; i++, row=row.parentElement) {
        const value = text(row)
        const type = value.match(/评论了你的作品|在评论中提到了你|回复了你的评论/)
        if (!type) continue
        if (visible(row,'a[href]').filter(a=>linked(a) && text(a)).length!==1) break
        const meta = value.slice(type.index)
        const time = meta.match(/刚刚|(\d+)(分钟|小时)前|(\d{1,2}):(\d{2})/)
        if (!time || /昨天|前天|\d{1,2}-\d{1,2}/.test(meta)) break
        const at = time[3] ? new Date().setHours(+time[3],+time[4],0,0)
          : Date.now() - Number(time[1] || 0)*(time[2]==='小时'?3600000:60000)
        // Exclude the rendered author line, including changing presence and relationship badges.
        // Keep the exact comment text even if its first word happens to be a badge label.
        const line = author.getBoundingClientRect()
        let body = value.slice(0,type.index).trim().replace(text(author),'').trim()
        for (const node of visible(row,'span,div,p')) {
          if (!body || node.contains(author) || !(author.compareDocumentPosition(node) & Node.DOCUMENT_POSITION_FOLLOWING)) continue
          const box = node.getBoundingClientRect(), middle = (box.top + box.bottom)/2
          if (middle < line.top || middle > line.bottom) continue
          const badge = text(node)
          if (badge && body.startsWith(badge) && body !== badge) body = body.slice(badge.length).trim()
        }
        const message = body || visible(row,'img[alt]').map(e=>e.getAttribute('alt')).filter(t=>t?.startsWith('[')).join('')
        if (!message || message.length>500) break
        const thumb = visible(row,'img').filter(e=>!e.closest('a')).at(-1) as HTMLImageElement|undefined
        const work = thumb?.src ? new URL(thumb.src).pathname.split('~')[0] : ''
        const parts = [profile,type[0],message,work]
        const base = JSON.stringify(parts)
        const earlier = occurrences.get(base) || 0
        occurrences.set(base, earlier+1)
        const id = earlier ? JSON.stringify([...parts,earlier]) : base
        if (action!=='read' && id===original) {
          if (action==='locate' && text(row).includes('已回复')) return {error:'此条已回复'}
          const node = visible(row,'div,span').filter(e=>text(e).includes(type[0])).at(-1)
          if (!node) break
          node.click()
          return {state:'opened'}
        }
        list.push({id,message,at})
        break
      }
    }
    if (action==='read') watch(document.body,profile)
    return {list:JSON.stringify(list.reverse()),status:'已监听互动通知'}
  }
  const [, , message] = JSON.parse(original)
  const matches: { row: HTMLElement; name:string }[] = []
  for (const a of anchors) {
    if (text(a).startsWith('@')) continue
    let row = a.parentElement
    for (let i=0; row && i<10; i++, row=row.parentElement) {
      if (!label(row,'回复') && !label(row,'回复中')) continue
      if (visible(row,'a[href]').filter(e=>linked(e)&&text(e)).length!==1) break
      const emoji = visible(row,'img[alt]').map(e=>e.getAttribute('alt')).filter(t=>t?.startsWith('[')).join('')
      if (emoji===message || visible(row,'a,span,p,div').some(e=>collapse(text(e))===collapse(message))) {
        matches.push({row,name:text(a)})
      }
      break
    }
  }
  if (matches.length!==1) return {status:'等待唯一匹配的原评论',state:'matches-'+matches.length}
  const {row,name}=matches[0]
  if (action==='target') {
    if (reply && visible(document.body,'span,p,div').some(e=>text(e)===reply && !e.closest('[contenteditable="true"]')))
      return {error:'当前作品已有相同回复，未重复发送'}
    if (/展开.*回复|已回复/.test(text(row.parentElement || row))) return {error:'原评论已有回复，请人工核对'}
    const button = label(row,'回复')
    if (button) {button.click();return {state:'targeted'}}
    return {error:'找不到原评论的回复按钮'}
  }
  if (action==='published') {
    // The author badge and image-backed emoji are rendered separately from text.
    const selfName = collapse(document.querySelector('h1')?.innerText || '')
    if (!selfName) return {state:'no-profile'}
    const after = (a:HTMLElement,b:HTMLElement) => Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_PRECEDING)
    const body = (el:HTMLElement) => {
      const copy = el.cloneNode(true) as HTMLElement
      copy.querySelectorAll('img[alt]').forEach(img=>img.replaceWith(img.getAttribute('alt') || ''))
      return (copy.textContent || '').trim()
    }
    let state = 'no-thread'
    for (let parent = row.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
      if (visible(parent,'a[href]').filter(a=>linked(a) && text(a) && !text(a).startsWith('@')).length !== 1) break
      if (/发送失败|重试|发布中/.test(text(parent))) break
      const expand = visible(parent,'button,span,div').filter(e=>after(e,row) && /^展开\s*\d+\s*条回复$/.test(text(e))).at(-1)
      if (expand) { expand.click(); return {state:'expanded'} }
      const authors = visible(parent,'a[href]').filter(a=>after(a,row) && !row.contains(a) && text(a) && !text(a).startsWith('@'))
      if (!authors.length) continue
      state = 'author-mismatch'
      for (const [i,author] of authors.entries()) {
        if (![selfName,selfName+'作者'].includes(collapse(text(author)))) continue
        state='reply-mismatch'
        const next = authors[i+1]
        if (visible(parent,'span,p,div').some(e=>after(e,author) && !e.contains(author) && (!next || after(next,e)) &&
            !e.closest('[contenteditable="true"]') && !e.querySelector('textarea,[contenteditable="true"]') &&
            (text(e)===reply || body(e)===reply))) return {visible:'true'}
      }
      // Only match inside the original thread, not following top-level comments.
      break
    }
    return {state}
  }
  if (!['submit','confirm'].includes(action) || !label(row,'回复中')) return {error:'未选中目标评论'}
  // Douyin places its reply editor below the list, outside the selected row.
  const fields = visible(document.body,'[contenteditable="true"],textarea').filter(e=>document.activeElement===e)
  if (fields.length !== 1) return {error:'原评论没有唯一聚焦的编辑器'}
  const field = fields[0]
  let box = field.parentElement
  while (box && !box.contains(row) && !collapse(text(box)).includes('回复@'+name+':')) box=box.parentElement
  if (!box || box.contains(row) || !(field.compareDocumentPosition(row) & Node.DOCUMENT_POSITION_PRECEDING))
    return {error:'回复栏与原评论作者不符'}
  const quote = visible(box,'img[alt]').map(e=>e.getAttribute('alt')).filter(t=>t?.startsWith('[')).join('')
  const excerpt = collapse(text(box)).split('回复@'+name+':')[1] || ''
  if (quote!==message && !excerpt.startsWith(collapse(message))) return {error:'回复栏引用内容不符'}
  const draft = (field as HTMLTextAreaElement).value || text(field)
  if (action==='confirm') return draft===reply ? {state:'ready'} :
    {error:'评论输入发生变化，未提交',state:'changed-'+draft.length+'-'+reply.length}
  if (draft===reply) return {state:'enter'}
  if (draft) return {error:'评论有未发送草稿'}
  return {state:'insert'}
}
