/** Runs in the isolated Douyin world, with no access to the administrator or Node. */
export function comments(profile: string, action: string, original: string, reply: string): Record<string,string> {
  const origin = 'https://www.douyin.com'
  if (location.origin !== origin || location.pathname !== '/user/self') return {error:'请保留接待号主页'}
  const visible = (root: HTMLElement, selector: string) => Array.from(root.querySelectorAll<HTMLElement>(selector))
    .filter(e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== 'hidden')
  const text = (e: HTMLElement) => (e.innerText || '').replace(/[\u200b\ufeff]/g,'').trim()
  const label = (root: HTMLElement, s: string) => visible(root,'button,span,div').filter(e=>text(e)===s).at(-1)
  const linked = (el: HTMLElement) => {
    const target = new URL((el as HTMLAnchorElement).href)
    return target.origin === origin && target.pathname === '/user/' + profile
  }
  const anchors = visible(document.body,'a[href]').filter(e=>linked(e) && text(e))
  const collapse = (t: string) => t.replace(/\s+/g,'')
  if (action === 'read' || action === 'locate') {
    if (!label(document.body,'互动消息')) {
      const bell = label(document.body,'通知')?.getBoundingClientRect()
      return bell ? { x:String(Math.round(bell.left+bell.width/2)),y:String(Math.round(bell.top+bell.height/2)),
        status:'等待互动通知' } : {status:'未找到通知入口'}
    }
    const list: {id:string,message:string}[] = []
    for (const author of anchors) {
      let row = author.parentElement
      for (let i=0; row && i<7; i++, row=row.parentElement) {
        const value = text(row)
        const type = value.match(/评论了你的作品|在评论中提到了你|回复了你的评论/)
        if (!type) continue
        if (visible(row,'a[href]').filter(a=>linked(a) && text(a)).length!==1) break
        const meta = value.slice(type.index)
        if (!/刚刚|\d+分钟前|\d+小时前|\d{1,2}:\d{2}/.test(meta) || /\d{1,2}-\d{1,2}/.test(meta)) break
        const body = value.slice(0,type.index).trim().replace(text(author),'').replace(/^\s*在线/,'').trim()
        const message = body || visible(row,'img[alt]').map(e=>e.getAttribute('alt')).filter(t=>t?.startsWith('[')).join('')
        if (!message || message.length>500) break
        const thumb = visible(row,'img').filter(e=>!e.closest('a')).at(-1) as HTMLImageElement|undefined
        const work = thumb?.src ? new URL(thumb.src).pathname.split('~')[0] : ''
        const id = JSON.stringify([profile,type[0],message,work])
        if (action==='locate' && id===original) {
          if (text(row).includes('已回复')) return {error:'此条已回复'}
          const node = visible(row,'div,span').filter(e=>text(e).includes(type[0])).at(-1)
          if (!node) break
          node.click()
          return {state:'opened'}
        }
        list.push({id,message})
        break
      }
    }
    return {list:JSON.stringify(list),status:'已监听互动通知'}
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
  if (matches.length!==1) return {status:'等待唯一匹配的原评论'}
  const {row,name}=matches[0]
  if (action==='target') {
    if (/展开.*回复|已回复/.test(text(row.parentElement || row))) return {error:'原评论已有回复，请人工核对'}
    const button = label(row,'回复')
    if (button) {button.click();return {state:'targeted'}}
    return {error:'找不到原评论的回复按钮'}
  }
  if (action==='verify') {
    const parent = row.parentElement
    const ok = parent && !/发送失败|重试|发布中/.test(text(parent)) &&
      visible(parent,'span,p,div').some(e=>!row.contains(e) && text(e)===reply &&
        !e.closest('[contenteditable="true"]'))
    return {visible:String(Boolean(ok))}
  }
  if (action!=='submit' || !label(row,'回复中')) return {error:'未选中目标评论'}
  const fields = visible(row,'[contenteditable="true"],textarea')
  if (fields.length!==1 || !collapse(text(row)).includes('回复@'+name)) return {error:'无法确认评论收件人或专属输入框'}
  const field = fields[0]
  if (text(field) || (field as HTMLTextAreaElement).value) return {error:'评论有未发送草稿'}
  field.focus()
  if (document.activeElement!==field || !document.execCommand('insertText',false,reply)
      || ((field as HTMLTextAreaElement).value || text(field))!==reply) return {error:'未确认评论输入'}
  return {state:'enter'}
}
