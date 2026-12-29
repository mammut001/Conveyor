import { expect, test, type Page, type Route } from '@playwright/test'

const DEFAULT_AGENT = {
  id: 'default', name: 'Conveyor', color: '#bd5c40', is_default: true,
  session_id: 'web:web-console:agent-default', instructions: '', workspace_path: '',
  status: 'idle', last_message: '', last_activity: null, message_count: 0,
}

const FALLBACK_HTML = '<!doctype html><html><body>stale chunk fallback</body></html>'

function trackMainNavigations(page: Page) {
  let count = 0
  page.on('request', req => {
    if (req.isNavigationRequest() && req.frame() === page.mainFrame()) count += 1
  })
  return () => count
}

async function installApi(
  page: Page,
  options: {
    agents?: () => unknown
    messages?: Array<{ role: string; text: string; origin_channel: string; created_at: string }>
  } = {},
) {
  await page.addInitScript(() => { localStorage.setItem('conveyor-token', 'stale-chunk-token') })
  await page.route('**/api/**', async (route: Route) => {
    const url = new URL(route.request().url())
    const path = url.pathname
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
    if (path === '/api/system/status') return json({
      uptime_seconds: 10, load_average: [0, 0, 0], cpu_count: 1,
      memory: { total: null, available: null }, disk: { total: 1000, used: 0, free: 1000 },
      queue: { depth: 0, paused: false, states: {} },
      channels: { telegram: { configured: false }, feishu: { configured: false } }, nodes: [],
      features: { agents: true, skills: true, long_term_memory: true, routines: true, approval_inbox: true },
    })
    if (path === '/api/agents') return json(options.agents ? options.agents() : { enabled: true, agents: [DEFAULT_AGENT] })
    if (path === '/api/agent-conversations') return json({
      conversations: [{ id: 'default-web', title: 'Web 会话', origin_channel: 'web', session_id: DEFAULT_AGENT.session_id }],
    })
    if (path === '/api/chat/history') return json({
      session_id: url.searchParams.get('session_id'),
      messages: options.messages ?? [],
    })
    if (path === '/api/events/stream') return route.fulfill({
      status: 200, headers: { 'content-type': 'text/event-stream' }, body: '',
    })
    if (path === '/api/computer/status') return json({ armed: false, arm_remaining_seconds: 0, screenshots: [] })
    if (path === '/api/skills') return json({ items: [], count: 0 })
    return json({ items: [], approvals: [], sessions: [], jobs: [], nodes: [], conversations: [] })
  })
}

test('stale SkillsPanel chunk reloads once and lands on #skills', async ({ page }) => {
  const navCount = trackMainNavigations(page)
  await installApi(page)
  let chunkCalls = 0
  await page.route('**/assets/SkillsPanel-*.js', async route => {
    chunkCalls += 1
    if (chunkCalls === 1) {
      return route.fulfill({ status: 200, contentType: 'text/html; charset=utf-8', body: FALLBACK_HTML })
    }
    return route.fallback()
  })

  await page.goto('/#chat')
  await expect(page.locator('main.app-shell')).toBeVisible()
  expect(navCount()).toBe(1)

  await page.evaluate(() => { location.hash = '#skills' })
  await expect(page.getByRole('heading', { name: /技能库/ })).toBeVisible()
  await expect(page).toHaveURL(/#skills$/)
  expect(chunkCalls).toBeGreaterThanOrEqual(2)
  expect(navCount()).toBe(2)
  const storedAt = await page.evaluate(() => Number(sessionStorage.getItem('conveyor-chunk-reload-at') || 0))
  expect(storedAt).toBeGreaterThan(0)
})

test('permanently broken SkillsPanel chunk reloads only once and stays on the error card', async ({ page }) => {
  const navCount = trackMainNavigations(page)
  await installApi(page)
  let chunkCalls = 0
  await page.route('**/assets/SkillsPanel-*.js', async route => {
    chunkCalls += 1
    return route.fulfill({ status: 200, contentType: 'text/html; charset=utf-8', body: FALLBACK_HTML })
  })

  await page.goto('/#chat')
  await expect(page.locator('main.app-shell')).toBeVisible()

  await page.evaluate(() => { location.hash = '#skills' })
  const alert = page.getByRole('alert').filter({ hasText: '新版本' })
  await expect(alert).toBeVisible()
  await expect(alert.getByRole('button', { name: '重试' })).toBeVisible()
  await page.waitForTimeout(200)
  expect(navCount()).toBe(2)
  expect(chunkCalls).toBe(2)
  await expect(page).toHaveURL(/#skills$/)
})

test('broken MarkdownContent chunk falls back to plain text without reloading', async ({ page }) => {
  const navCount = trackMainNavigations(page)
  await installApi(page, {
    messages: [{
      role: 'assistant',
      text: '这是一条 **纯文本** 回复',
      origin_channel: 'web',
      created_at: new Date().toISOString(),
    }],
  })
  await page.route('**/assets/MarkdownContent-*.js', route =>
    route.fulfill({ status: 200, contentType: 'text/html; charset=utf-8', body: FALLBACK_HTML }))

  await page.goto('/#chat')
  const plain = page.locator('[data-render-mode="plain-text"]')
  await expect(plain).toBeVisible()
  await expect(plain).toContainText('这是一条 **纯文本** 回复')
  await page.waitForTimeout(200)
  expect(navCount()).toBe(1)
})

test('ordinary render error keeps the existing crash card without reloading', async ({ page }) => {
  const navCount = trackMainNavigations(page)
  let broken = true
  await installApi(page, {
    agents: () => ({ enabled: true, agents: broken ? [DEFAULT_AGENT, null] : [DEFAULT_AGENT] }),
  })

  await page.goto('/#chat')
  const alert = page.getByRole('alert').filter({ hasText: '页面出了点问题' })
  await expect(alert).toBeVisible()
  await expect(alert).toContainText('别担心，你的数据没有丢')
  await page.waitForTimeout(200)
  expect(navCount()).toBe(1)

  broken = false
  await alert.getByRole('button', { name: '重试' }).click()
  await expect(page.locator('main.app-shell')).toBeVisible()
  expect(navCount()).toBe(1)
})
