import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import { useBreakpoint } from '../composables/useBreakpoint'

export interface GearScene {
  key: string
  num: string
  label: string
}

export const useWorkbenchNavStore = defineStore('workbenchNav', () => {
  const { isMobile } = useBreakpoint()
  // 工作台已收敛为单一「智能对话」场景，不再区分聊 / 做 / 说三档
  const activeGear = ref<string>('direct')
  const gearScenes = ref<GearScene[]>([
    { key: 'direct', num: '1', label: '智能对话' },
  ])
  const sidebarCollapsed = ref(false)
  const sidebarMobileOpen = ref(false)
  const gearNavHardLocked = ref(false)

  const gearIndex = computed(() => gearScenes.value.findIndex((g) => g.key === activeGear.value))
  const activeGearScene = computed(() => gearScenes.value.find((g) => g.key === activeGear.value) ?? gearScenes.value[0])

  function setGear(key: string) {
    if (gearNavHardLocked.value) return
    if (!gearScenes.value.some((g) => g.key === key)) return
    activeGear.value = key
  }

  function toggleSidebar() {
    sidebarCollapsed.value = !sidebarCollapsed.value
  }

  function setSidebarCollapsed(val: boolean) {
    sidebarCollapsed.value = val
  }

  function toggleMobileSidebar() {
    sidebarMobileOpen.value = !sidebarMobileOpen.value
  }

  function lockGearNav() {
    gearNavHardLocked.value = true
  }

  function unlockGearNav() {
    gearNavHardLocked.value = false
  }

  return {
    isMobile,
    activeGear,
    gearScenes,
    sidebarCollapsed,
    sidebarMobileOpen,
    gearNavHardLocked,
    gearIndex,
    activeGearScene,
    setGear,
    toggleSidebar,
    setSidebarCollapsed,
    toggleMobileSidebar,
    lockGearNav,
    unlockGearNav,
  }
})
