import { readChatComposerText } from './helpers'
import { expect, test, type Page } from '@playwright/test'
import fs from 'node:fs'
import nodePath from 'node:path'

const ADMIN_PAGES = [
  '/employee-workbench',
  '/market-overview',
  '/xcmax-admin',
  '/delivery-center',
  '/founder-autonomy',
  '/automation-policy',
  '/implementation-goals',
  '/duty-roster-graph',
  '/server-functions',
  '/autonomy-approval-hub',
  '/employee-autonomy',
  '/ai-ecosystem',
  '/persy/knowledge',
  '/im',
  '/workflow-employee-space',
  '/entitlements',
  '/data-sources',
  '/tools',
  '/settings',
] as const

const VIEWPORTS = [
  { name: 'desktop', width: 1440, height: 900 },
  { name: 'tablet', width: 1024, height: 768 },
  { name: 'mobile', width: 390, height: 844 },
] as const

async function installAdminDisplayMocks(page: Page) {
  await page.route('**/xcmax-dashboard/**', async (route) => {
    await route.fulfill({
      status: 200,
      contentType: 'text/html; charset=utf-8',
      body: '<!doctype html><html><body><main id="s-loops">XCMAX dashboard fixture</main></body></html>',
    })
  })
  await page.route('**/api/**', async (route) => {
    const path = new URL(route.request().url()).pathname
    if (!path.startsWith('/api/')) {
      await route.continue()
      return
    }
    if (path.endsWith('/api/auth/session/validate')) {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ success: true, valid: true, data: { valid: true, username: 'layout-admin' } }),
      })
      return
    }
    if (path.endsWith('/api/auth/me')) {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          success: true,
          data: {
            account_kind: 'admin',
            market_is_admin: true,
            market_is_enterprise: false,
            username: 'layout-admin',
            user: { id: 1, username: 'layout-admin', role: 'admin' },
            permissions: ['admin'],
          },
        }),
      })
      return
    }
    if (path === '/api/tutorial/v2/runs/current' || path === '/api/conversation/model-status' || path.startsWith('/api/conversations/')) {
      const sessions = [{ session_id: 'mobile-layout-history', title: '手机适配历史会话', message_count: 2, last_message_at: '2026-11-22T02:00:00Z' }]
      const body = path === '/api/tutorial/v2/runs/current' ? { success: true, data: null }
        : path === '/api/conversation/model-status' ? { ok: true }
          : path === '/api/conversations/sessions' ? { success: true, sessions }
            : { success: true, id: path.split('/').pop(), durable: true, revision: 1, messages: [
              { id: 1, role: 'user', content: '手机布局测试', time: '12:00' },
              { id: 2, role: 'assistant', time: '12:01', content: `手机布局测试：${'https://example.test/long-value-'.repeat(12)}\n\n\`\`\`javascript\nconst value = "${'x'.repeat(250)}"\n\`\`\`\n\n|项目|值|\n|---|---|\n|长内容|${'y'.repeat(200)}|` },
            ] }
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) })
      return
    }
    if (path.endsWith('/api/runtime/product-sku')) {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ success: true, data: { sku: 'generic' } }),
      })
      return
    }
    if (path.endsWith('/api/xcmax/admin/action-items')) {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ ok: true, day: '2026-11-17', items: Array.from({ length: 12 }, (_, index) => ({
          id: index + 1, text: `布局测试目标 ${index + 1}`, status: 'open', priority: 'P1', line: 'P-S', employee_label: '测试员工',
        })) }),
      })
      return
    }
    if (path === '/api/ops/autonomy/work-orders') {
      const items = Array.from({ length: 40 }, (_, index) => ({
        wo_id: `WO-${index + 1}`,
        status: 'verifying',
        reason: `布局测试工单 ${index + 1}`,
        history: [{ event: 'created', at: '2026-08-29T03:00:00Z', customer_ticket_id: index + 1 }],
      }))
      await route.fulfill({ json: { ok: true, count: items.length, items } })
      return
    }
    if (path === '/api/xcmax/admin/customer-service/tickets/1') {
      const audit_logs = Array.from({ length: 40 }, (_, index) => ({
        event_type: 'employee_progress',
        created_at: '2026-08-29T03:30:00Z',
        detail: { note: `回写审计 ${index + 1}` },
      }))
      await route.fulfill({ json: { ticket: { ticket_no: 'T-1' }, audit_logs } })
      return
    }
    if (path.endsWith('/api/xcmax/admin/market/users')) {
      const users = Array.from({ length: 39 }, (_, index) => ({
        id: index + 1,
        username: `delivery-enterprise-${String(index + 1).padStart(2, '0')}`,
        email: `delivery-${index + 1}@example.test`,
        is_enterprise: true,
      }))
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ success: true, users, total: users.length }),
      })
      return
    }
    if (path.endsWith('/api/xcmax/market-proxy/customer-service/custom-deliveries')) {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ success: true, items: [] }),
      })
      return
    }
    if (path.endsWith('/api/xcmax/ops/founder-autonomy')) {
      const dimensions = Array.from({ length: 7 }, (_, index) => ({
        id: `dimension-${index + 1}`,
        label: `自治维度 ${index + 1}`,
        progress: 70 + index,
        remaining: 30 - index,
        status: 'building',
        status_label: '闭环建设中',
        target: '保持真实运行、部署和客户价值证据持续闭环。',
        next_gap: '补齐下一项生产证据并完成回读验证。',
        passed_gate_count: 4,
        total_gate_count: 6,
        evidence: [],
        gaps: [],
      }))
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          success: true,
          data: {
            schema_version: 'founder_autonomy_status.v1',
            generated_at: '2026-08-29T10:00:00Z',
            overall_progress: 73,
            overall_remaining: 27,
            attention: {
              human_intervention_rare: false,
              total: 27,
              items: [
                { kind: 'approval', label: '战略/会议待决策', count: 2, route: 'founder-autonomy' },
                { kind: 'loop', label: '当前仍有开放 Loop', count: 1, route: 'duty-roster-graph' },
              ],
            },
            dimensions,
            truth_domains: {
              source: { label: '当前源码能力', available: true },
              runtime: { label: '本机实际运行', available: true },
              deployment: { label: '部署派发/验证', available: true },
              customer: { label: '真实客户付费与价值', available: false },
            },
            warnings: [],
            live_summary: {
              strategic_council_ready: true,
              strategic_council_roles: {
                persy: { status: 'grounded' },
                para: { status: 'linked' },
                retort: { status: 'aligned' },
              },
              strategic_council_latest: {
                goal_id: 'goal-layout-regression',
                loop_run_id: 'loop-layout-regression',
                para_task_id: 'task-layout-regression',
              },
              strategic_council_receipts: 3,
              retort_clarifications_healthy: true,
              runtime_fresh: true,
              latest_event_at: '2026-08-29T09:59:00Z',
              latest_complete_status: 'success',
              active_gates_ok: true,
              governance_ok: true,
              registered_employees: 52,
              planned_employees: 55,
              assigned_employees: 55,
              proven_employees: 54,
              burn_in_proven_employees: 47,
              production_proven_employees: 31,
              employee_production_workforce_ready: false,
              shell_employees: 0,
              platform_llm: { configured: true, provider: 'layout', model: 'regression' },
              autonomy_audit_authoritative: true,
              autonomy_audit_count: 171,
              veto_channel_available: true,
              deploy_verified: true,
            },
          },
        }),
      })
      return
    }
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ success: true, data: [], items: [], rows: [] }),
    })
  })
}

test.describe('admin page display regression', () => {
  test.setTimeout(180_000)

  for (const viewport of VIEWPORTS) {
    test(`${viewport.name}: every operator page fills its shell without viewport overflow`, async ({ page }) => {
      await installAdminDisplayMocks(page)
      await page.setViewportSize(viewport)
      const pageErrors: string[] = []
      page.on('pageerror', (error) => pageErrors.push(error.message))
      const evidenceDir = String(process.env.ADMIN_DISPLAY_EVIDENCE_DIR || '').trim()
      if (evidenceDir) fs.mkdirSync(evidenceDir, { recursive: true })

      for (const path of ADMIN_PAGES) {
        await test.step(path, async () => {
          await page.goto(`/admin${path}`, { waitUntil: 'domcontentloaded' })
          const appReady = page.locator('.app-shell.is-ready')
          const ready = await appReady.waitFor({ state: 'visible', timeout: 20_000 }).then(() => true).catch(() => false)
          if (!ready) {
            const body = (await page.locator('body').innerText().catch(() => '')).slice(0, 500)
            throw new Error(`admin shell unavailable: url=${page.url()} pageErrors=${pageErrors.join(' | ')} body=${body}`)
          }
          const shell = page.locator('.main-content')
          const view = page.locator('.route-view-shell')
          await expect(shell).toBeVisible()
          await expect(view).toBeVisible()
          await expect(page.locator('.route-fallback')).toHaveCount(0)
          await expect(page).toHaveURL(/\/admin\//)
          await page.evaluate(async () => {
            await document.fonts.ready
          })

          const metrics = await page.evaluate(() => {
            const shellNode = document.querySelector<HTMLElement>('.main-content')
            const viewNode = document.querySelector<HTMLElement>('.route-view-shell')
            const taskNode = document.querySelector<HTMLElement>('.task-center-trigger')
            const topBarNode = document.querySelector<HTMLElement>('.top-bar')
            if (!shellNode || !viewNode || !taskNode || !topBarNode) return null
            const shellRect = shellNode.getBoundingClientRect()
            const viewRect = viewNode.getBoundingClientRect()
            const taskRect = taskNode.getBoundingClientRect()
            const topBarRect = topBarNode.getBoundingClientRect()
            return {
              documentWidth: document.documentElement.scrollWidth,
              viewportWidth: window.innerWidth,
              shellWidth: shellRect.width,
              viewWidth: viewRect.width,
              viewLeft: viewRect.left,
              shellLeft: shellRect.left,
              taskInsideTopBar: taskRect.top >= topBarRect.top && taskRect.bottom <= topBarRect.bottom + 1,
              imPanelsFit: (() => {
                const body = document.querySelector<HTMLElement>('.im-body')
                const sidebar = document.querySelector<HTMLElement>('.im-sidebar')
                const chat = document.querySelector<HTMLElement>('.im-chat')
                if (!body || !sidebar || !chat) return true
                const bodyRect = body.getBoundingClientRect()
                const sidebarRect = sidebar.getBoundingClientRect()
                const chatRect = chat.getBoundingClientRect()
                return (
                  sidebarRect.width <= bodyRect.width + 1 &&
                  chatRect.width <= bodyRect.width + 1 &&
                  chat.scrollWidth <= chat.clientWidth + 1
                )
              })(),
            }
          })

          expect(metrics, `${path} should expose measurable layout`).not.toBeNull()
          expect(metrics!.documentWidth, `${path} must not overflow the viewport`).toBeLessThanOrEqual(metrics!.viewportWidth + 1)
          expect(metrics!.viewWidth, `${path} must fill the main content width`).toBeGreaterThanOrEqual(metrics!.shellWidth - 2)
          expect(Math.abs(metrics!.viewLeft - metrics!.shellLeft), `${path} must align with the main content`).toBeLessThanOrEqual(1)
          expect(metrics!.taskInsideTopBar, `${path} task center must stay in the top bar`).toBe(true)
          if (viewport.width <= 768) {
            expect(metrics!.shellWidth, `${path} mobile shell must fill the viewport`).toBeGreaterThanOrEqual(metrics!.viewportWidth - 2)
            expect(metrics!.shellLeft, `${path} mobile shell must start at the viewport edge`).toBeLessThanOrEqual(1)
            expect(metrics!.imPanelsFit, `${path} mobile messenger panels must fit their container`).toBe(true)
          }
          if (evidenceDir) {
            const slug = path.replace(/^\//, '').replaceAll('/', '-')
            await page.screenshot({ path: nodePath.join(evidenceDir, `${viewport.name}-${slug}.png`), fullPage: false })
          }
        })
      }
    })
  }
})

test('admin first paint shows a useful loading shell before JavaScript starts', async ({ browser }) => {
  const context = await browser.newContext({ javaScriptEnabled: false })
  const page = await context.newPage()
  try {
    await page.goto('/admin/autonomy-approval-hub', { waitUntil: 'domcontentloaded' })
    const bootstrap = page.locator('.admin-bootstrap')
    await expect(bootstrap).toBeVisible()
    await expect(bootstrap).toContainText('XCAGI 服务器后台')
    await expect(bootstrap).toContainText('正在加载管理页面')
    await expect(bootstrap).toHaveCSS('min-height', `${await page.evaluate(() => window.innerHeight)}px`)
  } finally {
    await context.close()
  }
})

// Wide screens scroll inside the content pane. Narrow screens scroll the full page.
async function expectScrollableContent(page: Page, view: string, lastItem: string) {
  const container = page.locator(view).locator(':scope > .admin-pane')
  const overflow = await container.evaluate(pane => {
    const scroller = getComputedStyle(pane).overflowY === 'visible' ? pane.parentElement! : pane
    return getComputedStyle(scroller).overflowY === 'auto' && scroller.scrollHeight > scroller.clientHeight
  })
  expect(overflow, `${view} must remain scrollable`).toBe(true)
  const end = page.locator(view).locator(lastItem).last()
  await end.scrollIntoViewIfNeeded()
  await expect(end).toBeInViewport()
}

test('approval center keeps its header and status summary above a long audit stream', async ({ page }) => {
  await installAdminDisplayMocks(page)

  for (const viewport of VIEWPORTS) {
    await test.step(viewport.name, async () => {
      await page.setViewportSize(viewport)
      await page.goto('/admin/autonomy-approval-hub', { waitUntil: 'domcontentloaded' })
      await page.locator('.app-shell.is-ready').waitFor({ state: 'visible', timeout: 20_000 })
      const orders = page.locator('.approval-hub-view .work-order')
      await expect(orders).toHaveCount(40)
      const first = orders.first()
      await expect(first.locator('.panel-head .risk')).toHaveText('验收中')
      await first.locator('.panel-head').click()
      await first.getByRole('button', { name: '查看客户工单 #1', exact: true }).click()
      await expect(first.locator('.timeline li').filter({ hasText: '回写审计' })).toHaveCount(40)

      const geometry = await page.evaluate(() => {
        const rect = (selector: string) => {
          const node = document.querySelector<HTMLElement>(selector)
          if (!node) throw new Error(`missing ${selector}`)
          return node.getBoundingClientRect()
        }
        const header = rect('.approval-hub-view .page-header')
        const headerContent = rect('.approval-hub-view .page-header > div:first-child')
        const status = rect('.approval-hub-view .panel-head')
        const statusCard = rect('.approval-hub-view .panel-head .risk')
        const hub = rect('.approval-hub-view .timeline')
        return {
          headerHeight: header.height,
          headerBottom: header.bottom,
          statusTop: status.top,
          headerContentHeight: headerContent.height,
          statusHeight: status.height,
          statusCardHeight: statusCard.height,
          statusBottom: status.bottom,
          hubTop: hub.top,
        }
      })

      expect(geometry.headerHeight, `${viewport.name}: header content must not be flex-shrunk`).toBeGreaterThanOrEqual(
        geometry.headerContentHeight - 1,
      )
      expect(geometry.statusTop).toBeGreaterThanOrEqual(geometry.headerBottom)
      expect(geometry.statusHeight, `${viewport.name}: order status must not be flex-shrunk`).toBeGreaterThanOrEqual(
        geometry.statusCardHeight - 1,
      )
      expect(geometry.hubTop, `${viewport.name}: lists must start after the status summary`).toBeGreaterThanOrEqual(
        geometry.statusBottom,
      )
      await expectScrollableContent(page, '.approval-hub-view', '.work-order .panel-head')
    })
  }
})

test('delivery center keeps every section in document flow with a long enterprise roster', async ({ page }) => {
  await installAdminDisplayMocks(page)

  for (const viewport of VIEWPORTS) {
    await test.step(viewport.name, async () => {
      await page.setViewportSize(viewport)
      await page.goto('/admin/delivery-center', { waitUntil: 'domcontentloaded' })
      await page.locator('.app-shell.is-ready').waitFor({ state: 'visible', timeout: 20_000 })
      const enterprise = page.getByRole('button', { name: '企业客户 39', exact: true })
      await enterprise.click()
      await expect(enterprise).toHaveAttribute('aria-pressed', 'true')
      const roster = page.locator('#delivery-enterprise-roster')
      await expect(roster).toBeVisible()
      await expect(roster.locator('article')).toHaveCount(39)

      const geometry = await page.evaluate(() => {
        const rect = (selector: string) => {
          const node = document.querySelector<HTMLElement>(selector)
          if (!node) throw new Error(`missing ${selector}`)
          return node.getBoundingClientRect()
        }
        const hero = rect('.delivery-hero')
        const stats = rect('.delivery-stats')
        const statCard = rect('.delivery-stats article')
        const tabs = rect('.delivery-tabs')
        const roster = rect('#delivery-enterprise-roster')
        const toolbar = rect('.enterprise-customer-roster__toolbar')
        const grid = rect('.enterprise-customer-roster__grid')
        return {
          statsHeight: stats.height,
          statCardHeight: statCard.height,
          heroBottom: hero.bottom,
          statsTop: stats.top,
          statsBottom: stats.bottom,
          tabsTop: tabs.top,
          tabsBottom: tabs.bottom,
          rosterTop: roster.top,
          toolbarTop: toolbar.top,
          toolbarBottom: toolbar.bottom,
          gridTop: grid.top,
        }
      })

      expect(geometry.statsTop, `${viewport.name}: statistics must start after the page header`).toBeGreaterThanOrEqual(
        geometry.heroBottom,
      )
      expect(geometry.statsHeight, `${viewport.name}: statistic cards must keep their natural height`).toBeGreaterThanOrEqual(
        geometry.statCardHeight - 1,
      )
      expect(geometry.tabsTop).toBeGreaterThanOrEqual(geometry.statsBottom)
      expect(geometry.rosterTop).toBeGreaterThanOrEqual(geometry.tabsBottom)
      expect(geometry.toolbarTop).toBeGreaterThanOrEqual(geometry.rosterTop)
      expect(geometry.gridTop).toBeGreaterThanOrEqual(geometry.toolbarBottom)
      await expectScrollableContent(page, '.delivery-center', '#delivery-enterprise-roster article')
      await roster.getByRole('searchbox').fill('not-a-customer')
      const empty = roster.locator('.enterprise-customer-roster__empty')
      await expect(empty).toHaveText('没有符合筛选条件的企业客户')
      expect(await empty.evaluate(el => el.getBoundingClientRect().top)).toBeGreaterThanOrEqual(
        await roster.locator('.enterprise-customer-roster__toolbar').evaluate(el => el.getBoundingClientRect().bottom),
      )
    })
  }
})

test('founder dashboard keeps every evidence section in document flow', async ({ page }) => {
  await installAdminDisplayMocks(page)

  for (const viewport of VIEWPORTS) {
    await test.step(viewport.name, async () => {
      await page.setViewportSize(viewport)
      await page.goto('/admin/founder-autonomy', { waitUntil: 'domcontentloaded' })
      await page.locator('.app-shell.is-ready').waitFor({ state: 'visible', timeout: 20_000 })
      const dimensions = page.locator('.dimension-row')
      await expect(dimensions).toHaveCount(7)
      await expect(page.locator('.metric-tile')).toHaveCount(4)
      await expect(page.locator('.quick-links a')).toHaveCount(4)

      const geometry = await page.evaluate(() => {
        const rect = (selector: string) => {
          const node = document.querySelector<HTMLElement>(selector)
          if (!node) throw new Error(`missing ${selector}`)
          return node.getBoundingClientRect()
        }
        const hero = rect('.founder-hero')
        const overview = rect('.metric-strip')
        const tabs = rect('.founder-view .admin-section-nav')
        const attention = rect('.attention-card')
        const quickLinks = rect('.quick-links')
        const score = rect('.score-section')
        const scoreHeading = rect('.score-section .section-heading')
        const dimensions = rect('.dimension-grid')
        return {
          heroBottom: hero.bottom,
          overviewTop: overview.top,
          overviewBottom: overview.bottom,
          tabsTop: tabs.top,
          tabsBottom: tabs.bottom,
          quickLinksTop: quickLinks.top,
          attentionBottom: attention.bottom,
          scoreTop: score.top,
          scoreHeight: score.height,
          scoreContentHeight: scoreHeading.height + dimensions.height,
        }
      })

      expect(geometry.overviewTop, `${viewport.name}: overview must start after the hero`).toBeGreaterThanOrEqual(
        geometry.heroBottom,
      )
      expect(geometry.tabsTop).toBeGreaterThanOrEqual(geometry.overviewBottom)
      expect(geometry.scoreTop).toBeGreaterThanOrEqual(geometry.tabsBottom)
      expect(geometry.quickLinksTop).toBeGreaterThanOrEqual(geometry.attentionBottom)
      expect(geometry.scoreHeight).toBeGreaterThanOrEqual(geometry.scoreContentHeight - 1)

      const nav = page.getByRole('navigation', { name: '创始人状态分区' })
      await nav.getByRole('button', { name: '战略协作' }).click()
      await expect(page.locator('.score-section')).toBeHidden()
      await expect(page.locator('.council-panel')).toBeVisible()
      expect(await page.locator('.council-panel').evaluate(el => el.getBoundingClientRect().top)).toBeGreaterThanOrEqual(
        await nav.evaluate(el => el.getBoundingClientRect().bottom),
      )
      await expect(page.locator('.council-grid article')).toHaveCount(3)
      await expect(page.locator('.council-links')).toContainText('goal-layout-regression')
      await nav.getByRole('button', { name: '运行证据' }).click()
      await expect(page.locator('.council-panel')).toBeHidden()
      await expect(page.locator('.evidence-section')).toBeVisible()
      expect(await page.locator('.evidence-section').evaluate(el => el.getBoundingClientRect().top)).toBeGreaterThanOrEqual(
        await nav.evaluate(el => el.getBoundingClientRect().bottom),
      )
      await expect(page.locator('.truth-list li')).toHaveCount(4)
      await expect(page.locator('.live-metrics')).toContainText('权威只追加 · 171 条')
      await nav.getByRole('button', { name: '状态总览' }).click()
      await expect(page.locator('.evidence-section')).toBeHidden()
      for (const row of await dimensions.all()) await row.locator('summary').click()
      await expect(page.locator('.dimension-row[open]')).toHaveCount(7)
      await expect(dimensions.first().locator('.dimension-detail')).toContainText('证据 4/6')
      await expectScrollableContent(page, '.founder-view', '.dimension-summary')
    })
  }
})

test.describe('admin mobile shell and chat', () => {

  async function openMobileChat(page: Page) {
    await installAdminDisplayMocks(page)
    await page.setViewportSize({ width: 390, height: 844 })
    // The authenticated admin landing page is the canonical chat home.
    await page.goto('/admin/', { waitUntil: 'domcontentloaded' })
    await expect(page.locator('.app-shell.is-ready')).toBeVisible({ timeout: 25_000 })
    await expect(page).toHaveURL(/\/admin\/$/)
    await expect(page.locator('#messageInput')).toBeVisible()
    await expect(page.locator('.mobile-sidebar-drawer')).not.toBeVisible()
  }

  test('navigation and chat drawers remain reachable through real controls', async ({ page }) => {
    test.setTimeout(120_000)
    await openMobileChat(page)
    const menu = page.getByRole('button', { name: '打开管理端导航', exact: true })
    const navigation = page.locator('.mobile-sidebar-drawer')
    await menu.click()
    await expect(navigation).toBeVisible()
    await expect(navigation.locator('.sidebar')).toBeVisible()
    await expect(page.locator('.sidebar')).toHaveCount(1)
    await page.keyboard.press('Escape')
    await expect(navigation).not.toBeVisible()
    await expect(menu).toBeFocused()
    await menu.click()
    await expect(navigation).toBeVisible()
    await page.mouse.click(388, 420)
    await expect(navigation).not.toBeVisible()
    await menu.click()
    const system = navigation.getByRole('button', { name: '系统', exact: true })
    if (await system.getAttribute('aria-expanded') !== 'true') await system.click()
    await navigation.getByRole('button', { name: '系统设置', exact: true }).click()
    await expect(page).toHaveURL(/\/settings$/)
    await expect(navigation).not.toBeVisible()
    await menu.click()
    await navigation.locator('[data-view="chat"]').click()
    await expect(page.locator('#messageInput')).toBeVisible()
    await expect(navigation).not.toBeVisible()
    await page.locator('#messageInput').fill('仅做布局验收，不发送')
    const chatToggle = page.locator('.chat-panel-toggle')
    const chatDrawer = page.locator('.chat-side-drawer')
    await chatToggle.click()
    await expect(chatDrawer).toBeVisible()
    await expect(page.locator('#chat-side-panel')).toHaveCount(1)
    await expect(chatDrawer.getByRole('tab')).toHaveCount(2)
    await chatDrawer.getByRole('tab', { name: '对话', exact: true }).click()
    const history = chatDrawer.locator('.conv-item-main').filter({ hasText: '手机适配历史会话' })
    await expect(history).toBeVisible()
    await page.keyboard.press('Escape')
    await expect(chatDrawer).not.toBeVisible()
    await expect.poll(() => readChatComposerText(page.locator('#messageInput'))).toBe('仅做布局验收，不发送')
    await chatToggle.click()
    await history.click()
    await expect(chatDrawer).not.toBeVisible()
    await menu.click()
    await expect(navigation).toBeVisible()
    await page.setViewportSize({ width: 1024, height: 768 })
    await expect(navigation).not.toBeVisible()
    await expect(page.locator('.sidebar-shell .sidebar')).toBeVisible()
    await expect(page.locator('.sidebar')).toHaveCount(1)
    await expect(chatToggle).not.toBeVisible()
    await expect(page.locator('#chat-side-panel')).toBeVisible()
    await page.setViewportSize({ width: 390, height: 844 })
    await expect(menu).toBeVisible()
    await expect(chatToggle).toBeVisible()
    await expect(navigation).not.toBeVisible()
    await expect(chatDrawer).not.toBeVisible()
  })

  test('messages and composer remain usable at mobile and desktop breakpoints', async ({ page }) => {
    test.setTimeout(120_000)
    await openMobileChat(page)
    await expect(page.locator('.chat-messages')).toContainText('手机布局测试')
    await page.locator('#messageInput').fill('只检查输入布局，不发送')
    for (const viewport of [
      { width: 320, height: 568 }, { width: 390, height: 844 }, { width: 430, height: 932 },
      { width: 768, height: 1024 }, { width: 769, height: 1024 }, { width: 1023, height: 768 },
      { width: 1024, height: 768 }, { width: 1440, height: 900 }, { width: 844, height: 390 },
      { width: 390, height: 420 },
    ]) {
      await test.step(`${viewport.width}x${viewport.height}`, async () => {
        await page.setViewportSize(viewport)
        await expect.poll(() => page.evaluate(() => {
          const input = document.querySelector<HTMLElement>('#messageInput')!
          const send = document.querySelector<HTMLElement>('.send-message-btn')!
          const messages = document.querySelector<HTMLElement>('.chat-messages-shell')!
          const inputBox = input.getBoundingClientRect(), sendBox = send.getBoundingClientRect(), messageBox = messages.getBoundingClientRect()
          const visible = (box: DOMRect) => box.y >= 0 && box.bottom <= window.innerHeight + 1 && box.x >= 0 && box.right <= window.innerWidth + 1
          return {
            pageFits: document.documentElement.scrollWidth <= window.innerWidth + 1,
            messagesReadable: messageBox.width >= 220 && messageBox.height >= 60,
            composerFits: visible(inputBox) && visible(sendBox) && inputBox.width >= 200,
            mobileInputFont: window.innerWidth > 768 || parseFloat(getComputedStyle(input).fontSize) >= 16,
          }
        })).toEqual({ pageFits: true, messagesReadable: true, composerFits: true, mobileInputFont: true })
        await expect.poll(() => readChatComposerText(page.locator('#messageInput'))).toBe('只检查输入布局，不发送')
        if (viewport.width <= 768) await expect(page.getByRole('button', { name: '打开管理端导航', exact: true })).toBeVisible()
        if (viewport.width <= 1023) await expect(page.locator('.chat-panel-toggle')).toBeVisible()
        else await expect(page.locator('#chat-side-panel')).toBeVisible()
      })
    }
  })

})

for (const viewport of VIEWPORTS) {
  test(`${viewport.name}: overview sub-tabs show only the selected cards without old snapshots`, async ({ page }) => {
    await installAdminDisplayMocks(page)
    // Keep the status stream open. A JSON fallback is a disconnect and clears the snapshot.
    await page.route('**/api/xcmax/sync/stream?view=status*', async route => {
      await page.waitForEvent('close', { timeout: 0 })
      await route.abort().catch(() => {})
    })
    await page.route('**/api/xcmax/sync/status*', route => route.fulfill({
      json: { success: true, data: { healthy: false, conflict_count: 1, outbox_count: 2 } },
    }))
    await page.route('**/api/xcmax/sync/conflicts*', route => route.fulfill({
      json: { success: true, data: [{ id: 1, entity_type: 'fixture', entity_id: '1', operation: 'update' }] },
    }))
    await page.setViewportSize(viewport)
    await page.goto('/admin/xcmax-admin', { waitUntil: 'domcontentloaded' })
    await expect(page.locator('.app-shell.is-ready')).toBeVisible({ timeout: 20_000 })

    const pane = page.getByLabel('总览内容区', { exact: true })
    const nav = page.getByRole('navigation', { name: '总览内容', exact: true })
    const releaseCard = pane.locator('.admin-card--release')
    const headings = pane.locator(':scope > .admin-card:visible h3')
    const sections = [
      ['服务健康', ['本地服务健康', '远端服务器', '自治健康']],
      ['版本发布', ['软件版本与更新包']],
      ['同步与冲突', ['双向同步', '同步冲突']],
      ['扩展注册', ['宿主与扩展注册清单']],
    ] as const

    await expect(pane.locator('.admin-card').filter({ hasText: '同步冲突' })).toHaveCount(1)
    await expect(pane).toHaveCSS('view-transition-name', 'none')
    // The release card must remain mounted: the parent refreshAll calls its exposed refresh.
    await releaseCard.evaluate(el => el.setAttribute('data-layout-test-instance', 'retained'))
    for (const index of [0, 1, 2, 3, 0, 3, 1, 2, 0]) {
      const [label, expected] = sections[index]
      await nav.getByRole('button', { name: label, exact: true }).click()
      await expect(nav.locator('button[aria-pressed="true"]')).toHaveText(label)
      await expect(headings).toHaveText([...expected])
      const hiddenCards = pane.locator(':scope > .admin-card[hidden]')
      await expect(hiddenCards).toHaveCount(7 - expected.length)
      for (const card of await hiddenCards.all()) {
        await expect(card).toHaveCSS('display', 'none')
      }
    }

    // Multiple clicks before the next paint: the last selected section must win.
    await nav.evaluate(async el => {
      const buttons = Array.from(el.querySelectorAll('button'))
      for (const index of [1, 2, 0, 3]) buttons[index].click()
      await new Promise<void>(resolve => requestAnimationFrame(() => resolve()))
    })
    await expect(nav.locator('button[aria-pressed="true"]')).toHaveText('扩展注册')
    await expect(headings).toHaveText(['宿主与扩展注册清单'])
    await expect(releaseCard).toHaveAttribute('data-layout-test-instance', 'retained')
    await expect(releaseCard).toBeHidden()
  })
}

test('admin sidebar can leave a stalled graph and reload the market at the committed URL', async ({ page }) => {
  await installAdminDisplayMocks(page)
  let release!: () => void
  const held = new Promise<void>(resolve => { release = resolve })
  await page.route(/\/DutyRosterGraphView(?:-[^/]+\.js|\.vue)(?:\?.*)?$/, async route => {
    await held
    await route.continue().catch(() => {})
  })
  try {
    await page.goto('/admin/employee-workbench', { waitUntil: 'domcontentloaded' })
    await expect(page.locator('.app-shell.is-ready')).toBeVisible()
    const sidebar = page.locator('.sidebar')
    await sidebar.locator('[data-view="workflow-employee-stitch-full"]').click()
    await expect(page).toHaveURL(/\/admin\/duty-roster-graph\?view=department$/)
    await expect(page.locator('.route-loading-feedback')).toBeVisible()
    await sidebar.getByRole('button', { name: '经营', exact: true }).click()
    await sidebar.locator('[data-view="market-overview"]').click()
    await expect(page).toHaveURL(/\/admin\/market-overview$/)
    await expect(page.locator('.route-content')).toContainText('市场')
    release()
    await page.reload({ waitUntil: 'domcontentloaded' })
    await expect(page.locator('.app-shell.is-ready')).toBeVisible()
    await expect(page).toHaveURL(/\/admin\/market-overview$/)
    await expect(page.locator('.route-content .route-view-shell')).toContainText('市场')
    await expect(page.locator('.route-fallback')).toHaveCount(0)
  } finally {
    release()
  }
})

test('admin opens engineering and reloads the ecosystem with stalled health and scorecard reads', async ({ page }) => {
  await installAdminDisplayMocks(page)
  let release!: () => void
  const held = new Promise<void>(resolve => { release = resolve })
  let validations = 0
  await page.route('**/api/auth/session/validate', async route => {
    if (++validations === 1) return route.fallback()
    await held
    await route.abort().catch(() => {})
  })
  await page.route(/\/api\/(?:health|xcmax\/market-proxy\/admin\/employee-autonomy\/scorecard)(?:\?.*)?$/, async route => {
    await held
    await route.abort().catch(() => {})
  })
  await page.route('**/api/xcmax/market-proxy/scheduler/runtime', route => route.fulfill({ json: {
    ok: false, status: 'degraded', jobs: [], summary: { actionable_failing: 2, actionable_stale: 1 },
  } }))
  try {
    await page.goto('/admin/', { waitUntil: 'domcontentloaded' })
    await expect(page.locator('.app-shell.is-ready')).toBeVisible()
    const sidebar = page.locator('.sidebar')
    await expect(sidebar).toContainText('服务可连接，状态待确认')
    await sidebar.getByRole('button', { name: '工程', exact: true }).click()
    await sidebar.locator('[data-view="employee-autonomy"]').click()
    await expect(page.locator('#view-employee-autonomy .metric-card').first()).toContainText('失败 2 · 停摆 1')
    await expect(page.locator('#view-employee-autonomy .page-header button').first()).toBeEnabled()
    await page.locator('#view-employee-autonomy .tabs').getByRole('button', { name: '成绩单' }).click()
    await expect(page.locator('#view-employee-autonomy .page-header')).toContainText('刷新中')
    await sidebar.locator('[data-view="ai-ecosystem"]').click()
    await expect(page.locator('#view-ai-ecosystem')).toContainText('智慧分析')
    await expect(page).toHaveURL(/\/admin\/ai-ecosystem$/)
    validations = 0
    await page.reload({ waitUntil: 'domcontentloaded' })
    await expect(page.locator('.app-shell.is-ready')).toBeVisible()
    await expect(page.locator('#view-ai-ecosystem')).toContainText('智慧分析')
    await expect(page.locator('[data-testid="startup-readiness"]')).toHaveCount(0)
  } finally {
    release()
  }
})

test('admin keeps the retry control on a failed initial profile and preserves the destination on recovery', async ({ page }) => {
  await installAdminDisplayMocks(page)
  let unavailable = true
  await page.route('**/api/auth/me', route => unavailable
    ? route.fulfill({ status: 503, json: { success: false } })
    : route.fallback())
  await page.goto('/admin/employee-autonomy', { waitUntil: 'domcontentloaded' })
  const reload = page.getByRole('button', { name: '重新加载' })
  await expect(reload).toBeVisible()
  await expect(page.locator('.app-shell')).toHaveCount(0)
  unavailable = false
  await reload.click()
  await expect(page).toHaveURL(/\/admin\/employee-autonomy$/)
  await expect(page.locator('.app-shell.is-ready')).toBeVisible()
  await expect(page.locator('#view-employee-autonomy')).toBeVisible()
})

test('admin offers an independent retry when the entry module cannot load', async ({ page }) => {
  await page.route(/\/admin\/(?:assets\/js\/index-[^/]+\.js|src\/main\.ts)$/, route => route.abort())
  await page.goto('/admin/employee-workbench?task=one', { waitUntil: 'domcontentloaded' })
  await expect(page.getByRole('button', { name: '重新加载' })).toBeVisible()
  await expect(page.locator('.admin-bootstrap')).toContainText('XCAGI 服务器后台')
  await expect(page.locator('.app-shell')).toHaveCount(0)
})

test('admin task and office panels work while runtime and a previous detail are stalled', async ({ page }) => {
  await installAdminDisplayMocks(page)
  const tasks = ['one', 'two'].map((id, index) => ({
    task_id: id, user_id: '1', status: 'completed', title: '工单核对 ' + (index + 1),
    source: 'agent', task_type: 'agent', attempt: 1, run_count: 0, metadata: { employee_id: 'inspector' },
  }))
  await page.route(/\/api\/agent\/tasks(?:\?.*)?$/, route => route.fulfill({ json: { success: true, data: tasks } }))
  await page.route('**/api/agent/tasks/two', route => route.fulfill({ json: { success: true, data: tasks[1] } }))
  await page.route('**/api/platform-shell/employee-directory', route => route.fulfill({ json: {
    success: true, data: { employees: [{ pack_id: 'inspector', label: '核对员', runtime_ok: true }] },
  } }))
  await page.route('**/api/system/duty-roster', route => route.fulfill({ json: {
    success: true, data: {
      all_planned_ids: ['inspector'],
      departments: { ops: { label: '运营部', subzones: { audit: { label: '工单核对', ids: ['inspector'] } } } },
    },
  } }))
  let release!: () => void
  const held = new Promise<void>(resolve => { release = resolve })
  await page.route(/\/api\/agent\/(task-runtime|tasks\/one)$/, async route => {
    await held
    await route.abort().catch(() => {})
  })
  try {
    await page.goto('/admin/employee-workbench?task=one', { waitUntil: 'domcontentloaded' })
    await expect(page.locator('.workspace-detail')).toContainText('正在读取任务详情')
    await expect(page.locator('.workspace-toolbar').getByRole('button', { name: '刷新' })).toBeEnabled()
    await page.locator('.workspace-task').filter({ hasText: '工单核对 2' }).click()
    await expect(page.locator('.workspace-task-heading h3')).toHaveText('工单核对 2')
    await expect(page).toHaveURL(/\/admin\/employee-workbench\?task=two$/)
    await page.locator('.workspace-toolbar').getByRole('button', { name: '员工空间' }).click()
    await expect(page.locator('.pixel-office-employee')).toContainText('核对员')
    await expect(page.locator('.pixel-office-world canvas')).toBeVisible()
    await expect.poll(() => page.locator('.pixel-office-world canvas').evaluate((canvas: HTMLCanvasElement) =>
      canvas.getContext('2d')!.getImageData(0, 0, canvas.width, canvas.height).data.some(value => value > 0)
    )).toBe(true)
  } finally {
    release()
  }
})

test('admin chat follows one original run when the task feed stalls and history lags behind completion', async ({ page }) => {
  await installAdminDisplayMocks(page)
  const runId = 'admin-health-run'
  let turnId = ''
  let submits = 0
  let receiptReads = 0
  let feedStalled = false
  let saved = false
  let release!: () => void
  const held = new Promise<void>(resolve => { release = resolve })
  await page.route(/\/api\/agent\/tasks(?:\?.*)?$/, async route => {
    if (!turnId || route.request().method() !== 'GET') return route.fallback()
    feedStalled = true
    await held
    await route.abort().catch(() => {})
  })
  await page.route('**/api/ai/chat/stream', async route => {
    submits++
    turnId = route.request().postDataJSON().context.turn_id
    const events = [
      { type: 'tool_progress', phase: 'accepted', turn_id: turnId, label: '已收到请求，正在准备对话' },
      { type: 'tool_progress', phase: 'queued', turn_id: turnId, run_id: runId, label: '任务已入队，等待执行' },
      { type: 'done', turn_id: turnId, result: {
        success: false, runtime: 'xiaox', run_id: runId, execution_state: 'queued', response: '任务已受理，正在等待后台执行。',
        history_persistence: { status: 'saved', turn_id: turnId, revision: 1, message_ids: [7, 8] },
      } },
    ]
    await route.fulfill({ contentType: 'text/event-stream', body: events.map(row => `data: ${JSON.stringify(row)}\n\n`).join('') })
  })
  await page.route(`**/api/agent/runs/${runId}`, route => route.fulfill({
    json: { success: true, data: { run_id: runId, status: 'queued', events: [] } },
  }))
  await page.route(`**/api/agent/runs/${runId}/events/stream*`, async route => {
    const tool = { tool_id: 'market', action: 'operations_health', node_id: 'health' }
    const events = [
      { event_type: 'runtime.xiaox.started', data: {} },
      { event_type: 'tool.started', data: tool },
      { event_type: 'tool.completed', data: tool },
      { event_type: 'run.state_changed', data: { to_status: 'completed' } },
    ]
    const body = events.map((row, index) => {
      const event = { ...row, run_id: runId, event_id: `event-${index}` }
      return `id: ${event.event_id}\nevent: ${event.event_type}\ndata: ${JSON.stringify(event)}\n\n`
    }).join('')
    await route.fulfill({ contentType: 'text/event-stream', body })
  })
  await page.route('**/api/conversations/**', async route => {
    const url = new URL(route.request().url())
    if (!turnId || url.searchParams.get('turn_id') !== turnId) return route.fallback()
    receiptReads++
    await route.fulfill({ json: {
      success: true, durable: true, id: url.pathname.split('/').pop(), revision: 1,
      turn_receipt: saved
        ? { turn_id: turnId, run_id: runId, message_id: 8, status: 'completed' }
        : { turn_id: turnId, run_id: '', receipt_kind: 'turn', status: 'running' },
      messages: saved ? [{ id: 8, role: 'assistant', content: '本轮已核实待审变更 3 项',
        metadata: { summary: { turn_id: turnId, status: 'completed' }, ui: { turnId } } }] : [],
    } })
  })
  try {
    await page.goto('/admin/', { waitUntil: 'domcontentloaded' })
    await expect(page.locator('.app-shell.is-ready')).toBeVisible()
    await page.locator('#messageInput').fill('请帮我检查当前服务器运行状态、自治健康和待审变更申请，并说明你能帮我执行哪些核心操作')
    await page.locator('.send-message-btn').click()
    const messages = page.locator('.chat-messages')
    await expect(messages).toContainText('检查服务器、自治健康和待审变更')
    await expect.poll(() => feedStalled).toBe(true)
    await expect.poll(() => receiptReads).toBeGreaterThan(0)
    await expect(messages).not.toContainText('本轮已核实待审变更 3 项')
    saved = true
    await expect(messages).toContainText('本轮已核实待审变更 3 项', { timeout: 10_000 })
    await expect(messages).not.toContainText('任务已受理，正在等待后台执行。')
    expect(submits).toBe(1)
  } finally {
    release()
  }
})

for (const viewport of VIEWPORTS) {
  test(`${viewport.name}: duty graph opens at a readable size and the minimap can pan`, async ({ page }) => {
    await installAdminDisplayMocks(page)
    await page.setViewportSize(viewport)
    await page.goto('/admin/duty-roster-graph', { waitUntil: 'domcontentloaded' })
    const graph = page.locator('.dg-flow')
    const name = graph.locator('.dg-node-label').first()
    const map = graph.locator('.vue-flow__minimap svg')
    const canvas = graph.locator('.vue-flow__transformationpane')
    await expect(name).toBeVisible()
    await expect(map).toBeVisible()
    await expect.poll(() => graph.locator('.dg-node-label').evaluateAll(labels => {
      if (labels.length < 2) return false
      const pane = labels[0].closest('.dg-flow')!
      const bounds = pane.getBoundingClientRect()
      const overlay = pane.querySelector('.vue-flow__minimap')!.getBoundingClientRect()
      return labels.slice(0, 2).every(el => {
        const r = el.getBoundingClientRect()
        const textSize = parseFloat(getComputedStyle(el).fontSize) * r.width / (el as HTMLElement).offsetWidth
        return textSize >= 12 && r.left >= bounds.left && r.right <= bounds.right &&
          r.top >= bounds.top && r.bottom <= bounds.bottom && (r.right <= overlay.left || r.top >= overlay.bottom)
      })
    })).toBe(true)
    await expect(graph.locator('.vue-flow__edge-text')).toHaveCount(0)
    const before = await canvas.evaluate(el => getComputedStyle(el).transform)
    const box = (await map.boundingBox())!
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
    await page.mouse.down()
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2 + 14, { steps: 6 })
    await page.mouse.up()
    await expect.poll(() => canvas.evaluate(el => getComputedStyle(el).transform)).not.toBe(before)
  })
}
