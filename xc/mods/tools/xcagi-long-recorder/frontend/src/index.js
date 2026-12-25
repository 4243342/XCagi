import { createApp } from 'vue'
import LongRecorderView from '../views/LongRecorderView.vue'
import '../views/long-recorder.css'

export function mount(element, sdk) {
  const style = document.createElement('link')
  style.rel = 'stylesheet'
  style.href = new URL('./index.css', import.meta.url).href
  document.head.append(style)
  const app = createApp(LongRecorderView, { sdk })
  app.mount(element)
  return () => {
    app.unmount()
    style.remove()
  }
}
