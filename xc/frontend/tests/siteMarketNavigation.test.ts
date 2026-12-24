import { readFileSync } from 'node:fs'
import { execFileSync } from 'node:child_process'
import { join } from 'node:path'
import { runInNewContext, runInThisContext } from 'node:vm'
import { expect, it } from 'vitest'

const site = join(process.cwd(), '../../成都修茈科技有限公司')
const html = readFileSync(join(site, 'index.html'), 'utf8')
const sharedHeader = readFileSync(join(site, 'partials/header.html'), 'utf8')
const loader = readFileSync(join(site, 'partials/loader.js'), 'utf8')
const parse = (source: string) => new DOMParser().parseFromString(source, 'text/html')
const market = parse(sharedHeader).querySelector<HTMLAnchorElement>('#main-nav [data-nav="market"]')!
const selectors = ['#main-nav [data-nav="market"]', '#mobile-menu [data-nav="market"]', '.footer-links [data-nav="market"]']

it('all official pages are exact static projections of the one canonical navigation', () => {
  expect(() => execFileSync(process.execPath, [join(site, 'partials/sync-navigation.mjs'), '--check'])).not.toThrow()
  const page = parse(sharedHeader)
  const navLinks = (selector: string) => Array.from(page.querySelectorAll<HTMLAnchorElement>(selector)).map((link) => [link.dataset.nav, link.getAttribute('href'), link.textContent?.trim()])
  expect(navLinks('#main-nav [data-nav]')).toEqual(navLinks('#mobile-menu [data-nav]'))
  expect(page.querySelector('#main-nav [data-nav="download-breakpoints"]')).toBeNull()
  expect(page.querySelector('#mobile-menu [data-nav="download-goals"]')).toBeNull()
  expect(navLinks('#main-nav [data-nav]').map(([key]) => key)).toEqual(['product','solutions','cases','pricing','download','evolution','market','verify','developer','world-will'])
})

it('the consolidated solutions entry preserves legacy contact destinations and forms', () => {
  const nav = parse(sharedHeader)
  for (const selector of ['#main-nav', '#mobile-menu']) {
    expect(nav.querySelectorAll(selector + ' [data-nav="contact"]')).toHaveLength(0)
    expect(nav.querySelector(selector + ' [data-nav="solutions"]')?.getAttribute('href')).toBe('/solutions.html')
  }

  const solutions = parse(readFileSync(join(site, 'solutions.html'), 'utf8'))
  const chatHash = solutions.querySelector('#consultation-tab-chat')?.getAttribute('href')
  expect(chatHash).toBe('#online-consultation')
  const chatUrl = '/solutions.html' + chatHash
  for (const [name, label] of [
    ['index.html', '快速咨询'],
    ['index.html', '咨询定制'],
    ['pricing.html', '咨询定制'],
  ]) {
    const page = parse(readFileSync(join(site, name), 'utf8'))
    const entries = Array.from(page.querySelectorAll('a')).filter((a) => a.textContent?.trim().startsWith(label))
    expect(entries.length).toBeGreaterThan(0)
    for (const entry of entries) expect(entry.getAttribute('href')).toBe(chatUrl)
  }

  const legacy = parse(readFileSync(join(site, 'contact.html'), 'utf8'))
  expect(legacy.querySelector('main a')?.getAttribute('href')).toBe(chatUrl)
  const script = legacy.querySelector('head script')?.textContent ?? ''
  expect(script.trim()).not.toBe('')
  for (const [search, hash, target] of [
    ['', '', chatUrl],
    ['', '#quick-inquiry', chatUrl],
    ['?source=legacy', '#quick-inquiry', '/solutions.html?source=legacy#online-consultation'],
    ['?source=legacy', '', '/solutions.html?source=legacy#online-consultation'],
    ['?cs_uid=example&cs_t=test', '', '/solutions.html?cs_uid=example&cs_t=test#full-inquiry'],
    ['?cs_uid=example&cs_t=test', '#quick-inquiry', '/solutions.html?cs_uid=example&cs_t=test#online-consultation'],
    ['', '#human-consultation', '/solutions.html#human-consultation'],
    ['?cs_uid=example&cs_t=test', '#contact-channels', '/solutions.html?cs_uid=example&cs_t=test#contact-channels'],
    ['?cs_uid=example', '', '/solutions.html?cs_uid=example#online-consultation'],
  ]) {
    const destinations: string[] = []
    runInNewContext(script, {
      URLSearchParams,
      location: { search, hash, replace: (destination: string) => destinations.push(destination) },
    })
    expect(destinations).toEqual([target])
  }

  for (const id of ['online-consultation', 'quick-inquiry', 'full-inquiry', 'contact-channels']) {
    expect(solutions.querySelectorAll('#' + id)).toHaveLength(1)
  }
  for (const id of ['quick-contact-form', 'contact-form']) {
    expect(solutions.querySelectorAll('form#' + id)).toHaveLength(1)
  }
})

it('official storefront links open the public catalog including the legacy shop landing', () => {
  const store = '/market/ai-store'
  expect(market.getAttribute('href')).toBe(store)
  for (const [page, selector] of [
    ['download.html', '.web-row a'],
    ['services.html', 'a.card-link'],
    ['developer.html', 'main article a'],
  ]) {
    const links = Array.from(parse(readFileSync(join(site, page), 'utf8')).querySelectorAll(selector))
    const entry = links.find((link) => page === 'download.html' || link.textContent?.includes('AI 市场'))
    expect(entry?.getAttribute('href')).toBe(store)
  }
  const legacy = parse(readFileSync(join(site, 'app.html'), 'utf8'))
  expect(legacy.querySelector('meta[http-equiv="refresh"]')?.getAttribute('content')).toBe('0;url=' + store)
  expect(legacy.querySelector('a')?.getAttribute('href')).toBe(store)
})

it('native homepage destinations match the shared header and expose a no-script footer fallback', () => {
  const page = parse(html)
  for (const selector of selectors) {
    const links = page.querySelectorAll<HTMLAnchorElement>(selector)
    expect(links).toHaveLength(1)
    expect(links[0].getAttribute('href')).toBe(market.getAttribute('href'))
    expect(links[0].textContent).toBe(market.textContent)
    expect(links[0].closest('[hidden], .nav-secondary, .mobile-secondary')).toBeNull()
  }
  expect(page.querySelector('.footer-links [data-nav="market"]')!.closest('[inert], [hidden], [aria-hidden="true"]')).toBeNull()
})

it('mobile market stays reachable through repeated open, Escape, overlay and link close flows', () => {
  const page = parse(html)
  document.body.replaceChildren(...Array.from(page.body.childNodes, (node) => document.importNode(node, true)))
  runInThisContext(loader)
  document.dispatchEvent(new Event('DOMContentLoaded'))
  const toggle = document.getElementById('mobile-menu-toggle')!
  const menu = document.getElementById('mobile-menu')!
  const overlay = document.getElementById('mobile-menu-overlay')!
  const link = menu.querySelector<HTMLAnchorElement>('[data-nav="market"]')!
  link.addEventListener('click', (event) => event.preventDefault())
  for (const close of [() => document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' })), () => overlay.click(), () => link.click()]) {
    toggle.click()
    expect(toggle.getAttribute('aria-expanded')).toBe('true')
    expect(menu.getAttribute('aria-hidden')).toBe('false')
    expect(menu.hasAttribute('inert')).toBe(false)
    expect(menu.classList.contains('active')).toBe(true)
    expect(link.getAttribute('href')).toBe(market.getAttribute('href'))
    close()
    expect(toggle.getAttribute('aria-expanded')).toBe('false')
    expect(menu.getAttribute('aria-hidden')).toBe('true')
    expect(menu.hasAttribute('inert')).toBe(true)
    expect(document.body.classList.contains('nav-open')).toBe(false)
  }
})

it('version evolution is reachable in desktop, mobile and the homepage footer', () => {
  const page = parse(html)
  for (const selector of ['#main-nav', '#mobile-menu', '.footer-links']) {
    const links = page.querySelectorAll(selector + ' [data-nav="evolution"]')
    expect(links).toHaveLength(1)
    expect(links[0].getAttribute('href')).toBe('/download/releases')
  }
})

it('developer center exposes real market routes and runnable examples without scripts', () => {
  const page = parse(readFileSync(join(site, 'developer.html'), 'utf8'))
  const main = page.querySelector('main')!
  const hrefs = Array.from(main.querySelectorAll('a'), (link) => link.getAttribute('href'))
  for (const target of [
    '/market/workbench/unified',
    '/market/workbench/repository',
    '/market/workbench/employee',
    '/market/dev?tab=tokens',
    '/market/dev?tab=webhooks',
    '#api-docs',
    '/market/dev?tab=docs',
  ]) expect(hrefs).toContain(target)
  const router = readFileSync(join(site, 'MODstore_deploy/market/src/main.ts'), 'utf8')
  expect(router).toContain("path: '/dev'")
  expect(router).toContain("path: '/workbench/repository'")
  expect(router).toContain("path: '/workbench/employee'")
  expect(router).toContain("path: '/workbench/unified'")
  for (const target of ['quickstart', 'open-api', 'xcauto', 'api-docs']) expect(page.getElementById(target)).not.toBeNull()
  const examples = Array.from(main.querySelectorAll('#open-api pre code'), (code) => code.textContent ?? '')
  expect(examples).toHaveLength(3)
  expect(examples.every((example) => example.trim().startsWith('curl --fail-with-body'))).toBe(true)
  expect(examples.join('\n')).toContain('/v1/mod-sync/mods')
  expect(main.textContent).toContain('通用员工、工作流与管理接口不接受 PAT')
  expect(main.textContent).toContain('仅在专用计费服务明确启用时可用')
  expect(main.textContent).not.toContain('写操作走 PAT')
})

it('public API documentation stays in the static site and console links clearly require login', () => {
  const page = parse(readFileSync(join(site, 'developer.html'), 'utf8'))
  const publicLinks = Array.from(page.querySelectorAll('main a[href="#api-docs"]'))
  expect(publicLinks).toHaveLength(2)
  expect(publicLinks.every(link => link.textContent?.includes('免登录'))).toBe(true)
  const docs = page.querySelector('#api-docs')!
  expect(docs.textContent).toContain('无需注册或登录即可阅读')
  for (const endpoint of ['/api/market/catalog', '/v1/mod-sync/mods', '/v1/mod-sync/export-zip/{mod_id}', '/v1/models', '/v1/chat/completions']) {
    expect(docs.textContent).toContain(endpoint)
  }
  expect(docs.textContent).toContain('Python / TypeScript')
  expect(docs.textContent).toContain('错误码、限流与重试')
  expect(docs.querySelectorAll('pre code')).toHaveLength(2)
  const protectedLinks = Array.from(page.querySelectorAll('main a[href^="/market/dev?tab="]'))
  expect(protectedLinks.length).toBeGreaterThan(0)
  expect(protectedLinks.every(link => link.textContent?.includes('需登录'))).toBe(true)
  const router = readFileSync(join(site, 'MODstore_deploy/market/src/main.ts'), 'utf8')
  const developerRoute = router.match(/hostRouter\.addRoute\(\{\s*path: '\/dev'[\s\S]*?\n\}\)/)![0]
  expect(developerRoute).toContain('DeveloperPortalView.vue')
  expect(developerRoute).not.toContain('publicAccess: true')
})

it('desktop and website mount the same market presentation rather than maintaining two market pages', () => {
  const desktop = readFileSync(join(process.cwd(), 'src/views/ModStore.vue'), 'utf8')
  const web = readFileSync(join(site, 'MODstore_deploy/market/src/views/AiStoreView.vue'), 'utf8')
  const surface = readFileSync(join(process.cwd(), 'src/views/mod-store/MarketStoreSurface.vue'), 'utf8')
  for (const source of [desktop, web]) {
    expect(source).toContain('MarketStoreSurface.vue')
    expect(source).toContain('<MarketStoreSurface')
    expect(source).not.toContain('class="store-grid"')
    expect(source).not.toContain('class="store-card"')
  }
  for (const cls of ['store-search--hero', 'store-tabs', 'store-featured', 'store-grid', 'store-card']) expect(surface).toContain(cls)
  expect(surface).toContain('style src="./mod-store.css"')
  expect(web).toContain('AiStoreCardActions')
  expect(web).not.toContain('AiStoreSidebar')
  expect(web).not.toContain('AiStoreResults')
  expect(web).not.toContain('ai-store.css')
})

it('the desktop and signed-in market retain their host category and share one toolbar', () => {
  const desktop = readFileSync(join(process.cwd(), 'src/views/ModStore.vue'), 'utf8')
  const web = readFileSync(join(site, 'MODstore_deploy/market/src/views/AiStoreView.vue'), 'utf8')
  const webCatalog = readFileSync(join(site, 'MODstore_deploy/market/src/views/ai-store/useAiStoreCatalog.ts'), 'utf8')
  expect(desktop).toContain('MARKET_DEFAULT_EMPLOYEE_TAB')
  expect(webCatalog).toContain("useAuthStore().hasToken() ? MARKET_DEFAULT_EMPLOYEE_TAB : 'all'")
  expect(webCatalog).toContain("hint === 'all' || attachModId.value")
  expect(web).toMatch(/class="store-toolbar">\s*<AiStoreFilters/)
})

it('market deployment rebuilds from current Git sources including shared desktop changes', () => {
  const updater = readFileSync(join(site, 'MODstore_deploy/scripts/xcmax-site-auto-update.sh'), 'utf8')
  const index = readFileSync(join(site, 'MODstore_deploy/market/index.html'), 'utf8')
  const title = index.match(/<title>[^<]+<\/title>/)?.[0]
  expect(title).toBeTruthy()
  expect(updater).toContain(title)
  expect(updater).toContain('local market_source="${XCMAX_ROOT}/${MODSTORE_PREFIX}/market"')
  expect(updater).toContain('xc/frontend/src/(views/mod-store/|constants/')
  const build = updater.slice(updater.indexOf('build_market() {'), updater.indexOf('paths_changed_since() {'))
  expect(build.indexOf('npm run build')).toBeLessThan(build.indexOf('cp -a "$built/assets/."'))
  expect(build.indexOf('cp -a "$built/assets/."')).toBeLessThan(build.indexOf('publish_public_file "$built/index.html"'))
  expect(updater).toContain('market build/publish 失败，保留旧 SHA 并等待重试')
})

it('customer-first navigation retains original technical records through the developer center', () => {
  const developer = parse(readFileSync(join(site, 'developer.html'), 'utf8'))
  expect(developer.querySelector('main a[href="/download/breakpoints"]')).not.toBeNull()
  expect(developer.querySelector('main a[href="/download/goals"]')).not.toBeNull()
  const hall = parse(readFileSync(join(site, 'world-will.html'), 'utf8'))
  const details = hall.querySelector('details#technical-records')!
  expect(details.hasAttribute('open')).toBe(false)
  expect(details.querySelector('#hall-goals')).not.toBeNull()
  expect(details.querySelector('#hall-ai-driver')).not.toBeNull()
  expect(hall.querySelector('#hall-customer-progress')?.closest('details')).toBeNull()
  expect(hall.querySelector('#hall-customer-team')?.closest('details')).toBeNull()
})


it('customer case page separates product evidence and scenarios from authorized customer outcomes', () => {
  const page = parse(readFileSync(join(site, 'cases.html'), 'utf8'))
  const scenarios = page.querySelector('#scenarios')!
  expect(scenarios.textContent).toContain('并非客户实绩')
  expect(scenarios.querySelectorAll('[data-industry]')).toHaveLength(4)
  const evidence = page.querySelector('section[aria-labelledby="product-evidence-title"]')!
  expect(evidence.textContent).toContain('不代表客户签收')
  expect(Array.from(evidence.querySelectorAll('a'), a => a.getAttribute('href'))).toEqual(['/verify.html', '/download', '/download/releases', '/market/ai-store', '/solutions.html#online-consultation'])
  const authorized = page.querySelector('section[aria-labelledby="verified-title"]')!
  expect(authorized.textContent).toContain('暂无获准公开的客户案例')
  expect(authorized.querySelectorAll('.case-card')).toHaveLength(0)
})

it('the shared market distinguishes pending and failed counts from a verified empty display', () => {
  const surface = readFileSync(join(process.cwd(), 'src/views/mod-store/MarketStoreSurface.vue'), 'utf8')
  const marketView = readFileSync(join(site, 'MODstore_deploy/market/src/views/AiStoreView.vue'), 'utf8')
  expect(surface.match(/v-if="loading && !items.length">正在读取目录/g)).toHaveLength(2)
  expect(surface.match(/v-else-if="loadError && !items.length">结果数量待确认/g)).toHaveLength(2)
  expect(surface).toContain('v-else-if="items.length === 0" class="state-msg muted"><slot name="empty">')
  expect(marketView).toContain('!appliedQ && !advancedFilterCount && !filterPurchased" #empty')
  expect(marketView).toContain('/solutions.html#online-consultation')
})
