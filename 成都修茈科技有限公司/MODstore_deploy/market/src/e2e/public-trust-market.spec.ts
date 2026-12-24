import { expect, test } from '@playwright/test'

test.use({ channel: 'chrome' })

test('a guest can browse, filter and open a public product before signing in to buy', async ({ page }) => {
  test.setTimeout(120_000)

  const product = {
    artifact: 'employee_pack',
    material_category: 'ai_employee',
    store_collection: 'host_foundation',
    version: '1.0.0',
    author: '验收员工库',
    price: 12,
    purchased: false,
    is_installed: false,
  }
  const invoice = { ...product, id: 42, pkg_id: 'invoice-fixture-employee', name: '验收用对账员工', description: '公开验收用对账员工' }
  const inventory = { ...product, id: 43, pkg_id: 'inventory-fixture-employee', name: '验收用库存员工', description: '公开验收用库存员工' }
  const writes: Array<{ pathname: string; authorized: boolean }> = []
  const authorizedReads: string[] = []

  await page.route(url => url.pathname.startsWith('/api/'), async (route) => {
    const request = route.request()
    const { pathname, searchParams } = new URL(request.url())
    if (request.headers().authorization) authorizedReads.push(pathname)
    if (pathname === '/api/mod-store/install' || pathname === '/api/payment/checkout' || pathname.endsWith('/buy')) {
      writes.push({ pathname, authorized: Boolean(request.headers().authorization) })
      return route.fulfill({ status: 401, json: { detail: '登录后购买' } })
    }
    if (pathname === '/api/mod-store/catalog') {
      return route.fulfill({ json: { success: true, data: { available: [invoice, inventory] } } })
    }
    if (pathname === '/api/mod-store/market-catalog') {
      const query = (searchParams.get('q') || '').trim()
      const items = [invoice, inventory].filter(row => !query || row.name.includes(query))
      return route.fulfill({ json: { success: true, data: { items, total: items.length } } })
    }
    return route.fulfill({ status: 404, json: { detail: 'No fixture for this endpoint' } })
  })

  // Use the project base URL so deployed /market/ and a root-mounted development build are both covered.
  await page.goto('./')
  await expect(page.getByRole('heading', { name: 'AI 市场', exact: true })).toBeVisible({ timeout: 60_000 })
  await expect(page).toHaveURL(url => url.pathname.endsWith('/mod-store'))
  const categories = page.getByRole('navigation', { name: '员工分类', exact: true })
  await expect(page.getByRole('heading', { name: invoice.name })).toBeVisible()
  await expect(page.getByRole('button', { name: '详情', exact: true })).toHaveCount(2)

  await categories.getByRole('button', { name: '宿主基础员工' }).click()
  await expect(page).toHaveURL(url => url.searchParams.get('tab') === 'host_foundation')
  await page.reload()
  await expect(page.getByRole('heading', { name: invoice.name })).toBeVisible()

  await categories.getByRole('button', { name: 'AI 员工' }).click()
  await expect(page).toHaveURL(url => url.searchParams.get('tab') === 'ai_employee')
  await page.getByRole('searchbox').fill('对账')
  await page.getByRole('button', { name: '搜索', exact: true }).click()
  await expect(page.getByRole('heading', { name: inventory.name })).toHaveCount(0)
  const card = page.getByRole('article').filter({ has: page.getByRole('heading', { name: invoice.name }) })
  await card.getByRole('button', { name: '详情', exact: true }).click()
  await expect(page.getByRole('dialog', { name: invoice.name })).toBeVisible()

  await page.getByRole('dialog', { name: invoice.name }).getByRole('button', { name: /安装 MOD/ }).click()
  await expect.poll(() => writes.length).toBe(1)
  expect(writes[0].pathname).toBe('/api/mod-store/install')
  expect(writes[0].authorized).toBe(false)
  expect(authorizedReads).toEqual([])
})
