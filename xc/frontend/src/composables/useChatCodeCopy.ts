import { onBeforeUnmount } from 'vue'

export async function writeChatClipboard(text: string): Promise<void> {
  const desktop = window.xcagiDesktop ?? (window.xcagiAdminControl as unknown as {
    clipboardWriteText?: (text: string) => Promise<{ ok?: boolean }>
  } | undefined)
  if (desktop?.clipboardWriteText) {
    const result = await desktop.clipboardWriteText(text)
    if (result && result.ok === false) throw new Error('Clipboard write failed')
    return
  }
  if (navigator.clipboard?.writeText) return navigator.clipboard.writeText(text)
  const area = document.createElement('textarea')
  area.value = text
  area.style.position = 'fixed'
  area.style.left = '-10000px'
  document.body.appendChild(area)
  area.select()
  const ok = document.execCommand('copy')
  area.remove()
  if (!ok) throw new Error('Clipboard write failed')
}

/** Delegate copy clicks from sanitized Markdown in either chat surface. */
export function useChatCodeCopy() {
  let disposed = false
  const timers = new Set<number>()
  onBeforeUnmount(() => {
    disposed = true
    timers.forEach(timer => clearTimeout(timer))
  })

  return async (event: MouseEvent): Promise<void> => {
    const { currentTarget: host, target } = event
    if (disposed || !(host instanceof HTMLElement) || !(target instanceof Element)) return
    const button = target.closest<HTMLButtonElement>('.md-code__copy, [data-copy-source]')
    if (!button || !host.contains(button)) return
    event.stopPropagation()
    const source = button.hasAttribute('data-copy-source')
    const value = source ? button.closest<HTMLElement>('.md-mermaid')?.dataset.source
      : button.closest('.md-code')?.querySelector('.md-code__body')?.textContent
    const initial = button.textContent
    let label = '已复制'
    try { await writeChatClipboard(value || '') } catch { label = '复制失败' }
    if (disposed || !host.contains(button)) return
    button.textContent = label
    const timer = window.setTimeout(() => {
      timers.delete(timer)
      if (!disposed && host.contains(button)) button.textContent = initial || (source ? '复制源码' : '复制')
    }, 1400)
    timers.add(timer)
  }
}
