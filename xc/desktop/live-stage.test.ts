import { expect, it, vi } from 'vitest'
import { liveStage } from './live-stage'

const mock = vi.hoisted(() => ({
  exec: vi.fn(), load: vi.fn(), show: vi.fn(), close: vi.fn(), speak: vi.fn(),
}))
vi.mock('electron', () => ({
  BrowserWindow: class {
    webContents = { setWindowOpenHandler: vi.fn(), on: vi.fn(), executeJavaScript: mock.speak }
    loadFile = mock.load
    show = mock.show
    close = mock.close
    isDestroyed = () => false
    setAspectRatio = vi.fn()
    once = vi.fn()
  },
}))
vi.mock('node:child_process', () => ({ execFile: mock.exec }))
vi.mock('node:fs/promises', () => ({
  mkdtemp: async () => '/mock/voice', readFile: async () => 'YQ==', rm: vi.fn(),
}))

it('uses one stage, bounds speech and only reports playback after the renderer ends', async () => {
  expect(await liveStage('speak', '你好')).toContain('请先打开')
  await liveStage('show')
  await liveStage('show')
  expect(mock.load).toHaveBeenCalledTimes(1)
  expect(mock.load).toHaveBeenCalledWith(expect.stringContaining('live-stage.html'))
  expect(await liveStage('speak', '好'.repeat(241))).toContain('240')
  expect(mock.exec).not.toHaveBeenCalled()
  mock.exec.mockImplementation((_cmd, _args, _opts, cb) => cb(null))
  mock.speak.mockResolvedValueOnce('error')
  expect(await liveStage('speak', '测试')).toContain('失败')
  mock.speak.mockResolvedValue('ended')
  expect(await liveStage('speak', '小C"欢迎你')).toContain('播放完毕')
  expect(mock.exec.mock.calls.at(-1)?.[1].slice(-2)).toEqual(['--', '小C"欢迎你'])
  expect(mock.speak).toHaveBeenLastCalledWith('window.narrate(' + JSON.stringify('小C"欢迎你') + ',"YQ==")')
  const pending = liveStage('speak', '中止')
  expect(await liveStage('speak', '重复')).toContain('进行中')
  await liveStage('stop')
  expect(await pending).toContain('已停止')
  expect(mock.speak).toHaveBeenLastCalledWith('window.silence()')
  await liveStage('close')
  expect(mock.close).toHaveBeenCalledOnce()
})
