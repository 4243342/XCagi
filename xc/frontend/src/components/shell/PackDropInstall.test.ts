import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import PackDropInstall from './PackDropInstall.vue'

const mocks = vi.hoisted(() => ({
  upload: vi.fn(),
  reload: vi.fn(),
  refresh: vi.fn(),
  sync: vi.fn(),
  confirm: vi.fn(),
  alert: vi.fn(),
}))

vi.mock('@/api/modStore', () => ({
  uploadModPackage: mocks.upload,
  reloadEmployeePacks: mocks.reload,
}))
vi.mock('@/stores/mods', () => ({
  useModsStore: () => ({ refresh: mocks.refresh }),
}))
vi.mock('@/utils/syncEnterpriseWorkflowRegistry', () => ({
  syncEnterpriseWorkflowRegistry: mocks.sync,
}))
vi.mock('@/utils/appDialog', () => ({
  appConfirm: mocks.confirm,
  appAlert: mocks.alert,
}))

let wrapper: VueWrapper | null = null

function dispatchDrag(type: 'dragover' | 'drop', names: string[], types: string[] = ['Files']) {
  const files = names.map((name) => new File(['pack'], name))
  const event = new Event(type, { bubbles: true, cancelable: true })
  Object.defineProperty(event, 'dataTransfer', {
    value: { types, files, dropEffect: 'none' },
  })
  window.dispatchEvent(event)
  return event
}

describe('PackDropInstall', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.confirm.mockResolvedValue(true)
    mocks.alert.mockResolvedValue(undefined)
    mocks.upload.mockResolvedValue({ success: true, message: '员工包 demo 安装成功' })
    mocks.reload.mockResolvedValue({ success: true, message: 'ok' })
    mocks.refresh.mockResolvedValue(undefined)
    mocks.sync.mockResolvedValue({ stackLabel: '默认企业栈' })
    wrapper = mount(PackDropInstall)
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = null
  })

  it('marks file drag as copy and ignores non-file drags', () => {
    const fileOver = dispatchDrag('dragover', [])
    expect(fileOver.defaultPrevented).toBe(true)
    const textOver = dispatchDrag('dragover', [], ['text/plain'])
    expect(textOver.defaultPrevented).toBe(false)
  })

  it('ignores regular files dropped into the app', async () => {
    const event = dispatchDrag('drop', ['report.xlsx'])
    await flushPromises()
    expect(event.defaultPrevented).toBe(false)
    expect(mocks.confirm).not.toHaveBeenCalled()
    expect(mocks.upload).not.toHaveBeenCalled()
  })

  it('asks before installing a dropped employee pack and installs when confirmed', async () => {
    const event = dispatchDrag('drop', ['my-pack.xcemp'])
    await flushPromises()
    expect(event.defaultPrevented).toBe(true)
    expect(mocks.confirm).toHaveBeenCalledWith(
      expect.stringContaining('my-pack.xcemp'),
      expect.objectContaining({ title: '安装本地包', confirmText: '安装' }),
    )
    expect(mocks.upload).toHaveBeenCalledTimes(1)
    expect(mocks.upload.mock.calls[0][0].name).toBe('my-pack.xcemp')
    expect(mocks.upload.mock.calls[0][1]).toBe(true)
    expect(mocks.reload).toHaveBeenCalledTimes(1)
    expect(mocks.refresh).toHaveBeenCalledTimes(1)
    expect(mocks.sync).toHaveBeenCalledWith({ forceDirectory: true })
    expect(mocks.alert).toHaveBeenCalledWith('员工包 demo 安装成功', { title: '安装成功' })
  })

  it('does not install when the user cancels the prompt', async () => {
    mocks.confirm.mockResolvedValue(false)
    dispatchDrag('drop', ['my-pack.xcemp'])
    await flushPromises()
    expect(mocks.upload).not.toHaveBeenCalled()
    expect(mocks.alert).not.toHaveBeenCalled()
  })

  it('shows the backend error message when installation fails', async () => {
    mocks.upload.mockRejectedValue(new Error('签名验证失败'))
    dispatchDrag('drop', ['my-pack.xcemp'])
    await flushPromises()
    expect(mocks.alert).toHaveBeenCalledWith('安装失败：签名验证失败', { title: '安装失败' })
    expect(mocks.refresh).not.toHaveBeenCalled()
  })

  it('installs .xcmod packages without reloading employee packs', async () => {
    mocks.upload.mockResolvedValue({ success: true, message: '扩展包 biz 安装成功' })
    dispatchDrag('drop', ['biz.xcmod'])
    await flushPromises()
    expect(mocks.confirm).toHaveBeenCalledWith(
      expect.stringContaining('扩展包「biz.xcmod」'),
      expect.objectContaining({ title: '安装本地包' }),
    )
    expect(mocks.reload).not.toHaveBeenCalled()
    expect(mocks.refresh).toHaveBeenCalledTimes(1)
    expect(mocks.alert).toHaveBeenCalledWith('扩展包 biz 安装成功', { title: '安装成功' })
  })
})
