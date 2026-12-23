<script setup lang="ts">
import { onBeforeUnmount, onMounted } from 'vue'
import { reloadEmployeePacks, uploadModPackage } from '@/api/modStore'
import { useModsStore } from '@/stores/mods'
import { appAlert, appConfirm } from '@/utils/appDialog'
import { syncEnterpriseWorkflowRegistry } from '@/utils/syncEnterpriseWorkflowRegistry'

const PACK_EXTENSIONS = ['.xcemp', '.xcmod']
let installBusy = false

function isPackFile(file: File): boolean {
  const name = String(file?.name || '').trim().toLowerCase()
  return PACK_EXTENSIONS.some((ext) => name.endsWith(ext))
}

function dragHasFiles(event: DragEvent): boolean {
  const types = event.dataTransfer?.types
  return Boolean(types && Array.from(types).includes('Files'))
}

function onDragOver(event: DragEvent) {
  if (!dragHasFiles(event)) return
  event.preventDefault()
  if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy'
}

async function installPack(file: File) {
  const isEmployeePack = file.name.toLowerCase().endsWith('.xcemp')
  try {
    const result = await uploadModPackage(file, true)
    if (isEmployeePack) {
      try {
        await reloadEmployeePacks()
      } catch (e) {
        console.warn('[PackDropInstall] reloadEmployeePacks failed:', e)
      }
    }
    try {
      await useModsStore().refresh()
    } catch (e) {
      console.warn('[PackDropInstall] mods refresh failed:', e)
    }
    try {
      await syncEnterpriseWorkflowRegistry({ forceDirectory: true })
    } catch (e) {
      console.warn('[PackDropInstall] workflow registry refresh failed:', e)
    }
    await appAlert(result?.message || `本地包「${file.name}」安装成功`, { title: '安装成功' })
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error || '未知错误')
    await appAlert(`安装失败：${message}`, { title: '安装失败' })
  }
}

async function onDrop(event: DragEvent) {
  if (!dragHasFiles(event)) return
  const packs = Array.from(event.dataTransfer?.files || []).filter(isPackFile)
  if (!packs.length) return
  // 命中扩展包后由这里接管，避免聊天输入框等区域把它当普通附件处理。
  event.preventDefault()
  event.stopPropagation()
  if (installBusy) {
    void appAlert('正在安装本地包，请稍候。', { title: '安装中' })
    return
  }
  const message =
    packs.length === 1
      ? `检测到${packs[0].name.toLowerCase().endsWith('.xcemp') ? '员工包' : '扩展包'}「${packs[0].name}」\n\n是否立即安装到本机？`
      : `检测到 ${packs.length} 个本地包：\n${packs.map((file) => `· ${file.name}`).join('\n')}\n\n是否立即安装到本机？`
  const confirmed = await appConfirm(message, { title: '安装本地包', confirmText: '安装', cancelText: '取消' })
  if (!confirmed) return
  installBusy = true
  try {
    for (const pack of packs) await installPack(pack)
  } finally {
    installBusy = false
  }
}

onMounted(() => {
  window.addEventListener('dragover', onDragOver, true)
  window.addEventListener('drop', onDrop, true)
})

onBeforeUnmount(() => {
  window.removeEventListener('dragover', onDragOver, true)
  window.removeEventListener('drop', onDrop, true)
})
</script>

<template><span hidden aria-hidden="true" /></template>
