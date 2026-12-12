import { computed, getCurrentInstance, shallowRef, type App, type ShallowRef } from 'vue'
import { getAuthSessionEpoch } from '../../utils/authSessionCache'
import { productReadAccountEpoch } from '../../utils/productReadAccountScope'

// Only the job reference survives a route remount. Results come from the original job API.
type Pending = { id: string; session: number; account: number }
const pending = new WeakMap<App, ShallowRef<Pending | null>>()

export function usePendingDeployJob() {
  const app = getCurrentInstance()!.appContext.app
  const entry = pending.get(app) ?? shallowRef<Pending | null>(null)
  pending.set(app, entry)
  return computed({
    get() {
      const value = entry.value
      return value && value.session === getAuthSessionEpoch() && value.account === productReadAccountEpoch.value
        ? value.id : ''
    },
    set(id: string) {
      entry.value = id ? { id, session: getAuthSessionEpoch(), account: productReadAccountEpoch.value } : null
    },
  })
}
