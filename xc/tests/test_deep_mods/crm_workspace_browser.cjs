const { createRequire } = require('node:module')
const { resolve } = require('node:path')
const frontend = createRequire(resolve(process.cwd(), 'package.json'))
const assert = require('node:assert/strict')
const { chromium } = frontend('playwright')
const hasText = (locator, text) => locator.filter({ hasText: text }).waitFor({ state: 'visible' })

async function run() {
  const [base, executablePath] = process.argv.slice(2)
  const browser = await chromium.launch({
    executablePath,
    args: ['--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu', '--num-raster-threads=1'],
  })
  try {
    const page = await browser.newPage()
    page.setDefaultTimeout(6000)
    page.on('pageerror', error => console.error(error))
    page.on('response', async response => {
      if (response.status() >= 400) console.error(response.status(), response.url(), await response.text())
    })
    await page.context().addCookies([{ name: 'session_id', value: 'mod-session-1', url: base }])
    await page.goto(base)
    const button = (name, parent = page) => parent.getByRole('button', { name, exact: true })
    const open = async name => button(name).click()
    const editor = page.locator('.editor')
    const save = async () => button('保存', editor).click()
    await open('新增线索')
    await editor.getByLabel('线索名称').fill('首批设备')
    await editor.getByLabel('公司').fill('飞雁食品厂')
    await editor.getByLabel('联系人').fill('赵经理')
    await save()
    await open('转化')
    await save()
    await hasText(page.locator('tbody'), '首批设备')
    // Keep the actual POST in flight while the previous list is still visible.
    let releaseFollowup
    const pendingFollowup = new Promise(resolve => { releaseFollowup = resolve })
    const followupPath = '**/api/mod/xcagi-crm/followups'
    await page.route(followupPath, async route => {
      await pendingFollowup
      await route.continue()
    }, { times: 1 })
    await open('记跟进')
    await editor.getByLabel('沟通内容').fill('已确认需求及交货时间')
    await editor.getByLabel('下一步行动').fill('回访采购')
    await editor.getByLabel('待办时间').fill('2020-07-01T10:00')
    const posting = page.waitForRequest(r => r.method() === 'POST' && r.url().endsWith('/followups'))
    await save()
    await posting
    try {
      assert.equal(await button('跟进记录', page.locator('tbody')).isDisabled(), true)
      assert.equal(await button('跟进记录', page.locator('nav')).isDisabled(), true)
      assert.equal(await button('客户档案').isEnabled(), true)
    } finally {
      releaseFollowup()
    }
    await button('跟进记录', page.locator('tbody')).click()
    await hasText(page.locator('tbody'), '已到期')
    await open('完成待办')
    await hasText(page.locator('tbody'), '已完成')
    await open('客户档案')
    await hasText(page.locator('tbody'), '飞雁食品厂')
    await open('编辑')
    await editor.getByLabel('联系电话').fill('02812345678')
    await save()
    await hasText(page.locator('tbody'), '02812345678')
    await button('联系人', page.locator('tbody')).click()
    await hasText(page.locator('tbody'), '赵经理')
    await open('销售商机')
    await open('创建报价')
    await editor.getByLabel('品名').fill('灌装机')
    await editor.getByLabel('数量').fill('3')
    await editor.getByLabel('单价').fill('100')
    // Force the first quote's background list refresh to arrive after a user
    // has already begun revising. All requests still go to the actual API.
    let releaseList
    const resume = new Promise(resolve => { releaseList = resolve })
    const listPath = /\/api\/mod\/xcagi-crm\/opportunities\?/
    await page.route(listPath, async route => { await resume; await route.continue() }, { times: 1 })
    await save()
    await hasText(editor, 'V1')
    await open('基于此版修订报价')
    const revision = page.getByRole('region', { name: '创建 ERP 报价' })
    const price = revision.getByRole('spinbutton', { name: '单价' })
    await price.waitFor()
    assert.equal(await price.inputValue(), '100')
    assert.equal(await price.isEditable(), true)
    await price.fill('90')
    releaseList()
    await hasText(page.locator('.records > .table-scroll tbody'), '方案报价')
    assert.equal(await price.inputValue(), '90')
    await hasText(revision, '270.00')
    await save()
    await hasText(editor, 'V2')
    await button('选择此版成交', editor.locator('tr').filter({ hasText: 'V1' })).click()
    await open('确认成交')
    await hasText(page.locator('.records > .table-scroll tbody'), '赢单')
    await page.reload()
    await open('销售商机')
    await open('报价版本')
    await hasText(editor.locator('tr').filter({ hasText: 'V1' }), '已确认')
    await hasText(editor.locator('tr').filter({ hasText: 'V2' }), '已取消')
    // Delay only the response. The server has already committed this follow-up.
    await open('记跟进')
    await editor.getByLabel('沟通内容').fill('请核对迟到回执')
    await page.clock.install()
    let releaseReceipt, committed
    const held = new Promise(resolve => { releaseReceipt = resolve })
    const written = new Promise(resolve => { committed = resolve })
    await page.route(followupPath, async route => {
      const response = await route.fetch({ timeout: 6000 }).catch(() => null)
      if (!response) { committed(false); return route.abort() }
      committed(response.ok())
      await held
      await route.fulfill({ response })
    }, { times: 1 })
    const late = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith('/followups'))
    await save()
    try {
      assert.equal(await written, true)
      await page.clock.fastForward(16000)
      await hasText(editor, '保存结果待核对')
      assert.equal(await button('保存', editor).isDisabled(), true)
      await button('跟进记录', page.locator('tbody')).click()
      await hasText(page.locator('tbody'), '请核对迟到回执')
    } finally {
      releaseReceipt()
    }
    await late
    assert.equal(await page.locator('tbody tr').filter({ hasText: '请核对迟到回执' }).count(), 1)
    await page.evaluate(() => window.dispose())
    assert.equal(await page.locator('#mount').innerHTML(), '')
  } finally { await browser.close() }
}
run().catch(error => { console.error(error); process.exitCode = 1 })
