import { execFile } from 'node:child_process'
import { promisify } from 'node:util'
import { setTimeout as wait } from 'node:timers/promises'

const execute = promisify(execFile)
const bundle = 'com.bytedance.webcastmate.mac'
type Status = { state: string; message: string; account?: string }

// One AX snapshot per invocation. Only the confirmed account may press the exact control.
export const mateScript = String.raw`
ObjC.import('AppKit')
ObjC.import('ApplicationServices')
function get(e,k) {
  const v = Ref()
  if (!$.AXUIElementCopyAttributeValue(e,$(k),v)) return ObjC.castRefToObject(v[0])
}
function val(e,k) { return ObjC.unwrap(get(e,k)) }
function children(e,k) {
  const a = get(e,k)
  return a ? Array.from({length:a.count},(_,i)=>a.objectAtIndex(i)) : []
}
function inspect(expected) {
  const apps = $.NSRunningApplication.runningApplicationsWithBundleIdentifier('com.bytedance.webcastmate.mac')
  if (!apps.count) return {state:'closed',message:'请先打开抖音直播伴侣'}
  if (!$.AXIsProcessTrusted()) return {state:'blocked',message:'请在系统设置的隐私与安全性中允许小X使用辅助功能'}
  const app = $.AXUIElementCreateApplication(apps.firstObject.processIdentifier)
  const windows = children(app,'AXWindows').filter(w=>val(w,'AXTitle')==='抖音直播伴侣')
  if (windows.length!==1) return {state:'blocked',message:'请登录直播伴侣并打开主窗口'}
  const starts = [], issues = []
  let account='', live=false, empty=false, volume=0, scene=false
  function visit(e,user) {
    const role=val(e,'AXRole'), label=val(e,'AXTitle')||val(e,'AXDescription')
    if (role==='AXPopUpButton' && label==='用户菜单') user=true
    if (role==='AXStaticText') {
      const text=val(e,'AXValue')
      if (user && text) account=text
      if (text==='暂无素材') empty=true
    }
    if (role==='AXButton') {
      if (label==='开始直播' && val(e,'AXEnabled')) starts.push(e)
      if (label==='结束直播' || label==='停止直播') live=true
      if (label==='添加素材') scene=true
    }
    if (role==='AXSlider' && ['麦克风音量','扬声器音量'].includes(label)) volume+=Number(val(e,'AXValue'))
    children(e,'AXChildren').forEach(c=>visit(c,user))
  }
  visit(windows[0],false)
  function result(state,message) {return {state,message,account}}
  if (live && !starts.length) return result('live','直播中，请在直播伴侣中结束直播')
  if (!account || starts.length!==1 || live) return result('blocked','请检查登录状态、开播权限和直播伴侣弹窗')
  if (!scene || empty) issues.push('请在当前场景添加素材')
  if (!(volume>0)) issues.push('请打开麦克风或扬声器音量')
  if (issues.length) return result('blocked',issues.join('，'))
  if (!expected) return result('ready','可申请开播，请先预览画面并试听声音')
  if (account!==expected) return result('blocked','账号已变化，请重新检查')
  if ($.AXUIElementPerformAction(starts[0],$('AXPress'))!==0) return result('unknown','未确认操作结果，请核对直播伴侣')
  return result('sent','已请求开播')
}
function run(args) { return JSON.stringify(inspect(args[0])) }
`

async function inspect(account?: string): Promise<Status> {
  const args = ['-l', 'JavaScript', '-e', mateScript]
  if (account) args.push('--', account)
  const { stdout } = await execute('/usr/bin/osascript', args, { timeout: 8000 })
  return JSON.parse(stdout)
}

let busy = false
export async function liveStudio(action: unknown, confirm: (account: string) => Promise<boolean>, read = inspect): Promise<Status> {
  if (process.platform !== 'darwin') return { state: 'blocked', message: '当前仅支持 macOS' }
  if (busy) return { state: 'busy', message: '正在处理，请稍后检查' }
  busy = true
  let submitting = false
  try {
    if (action === 'open') {
      await execute('/usr/bin/open', ['-b', bundle], { timeout: 8000 })
      await wait(800)
    }
    const before = await read()
    if (action !== 'start' || before.state !== 'ready' || !before.account) return before
    if (!await confirm(before.account)) return { ...before, message: '已取消开播' }
    submitting = true
    const result = await read(before.account)
    if (result.state !== 'sent') return result
    for (let i = 0; i < 4; i++) {
      await wait(750)
      const after = await read()
      if (after.state === 'live' && after.account === before.account) return after
    }
  } catch {
    if (!submitting) return { state: 'blocked', message: '无法连接直播伴侣，请检查安装和辅助功能权限' }
  } finally {
    busy = false
  }
  return { state: 'unknown', message: '尚未确认开播，请到直播伴侣核对弹窗和直播状态，勿重复提交' }
}
