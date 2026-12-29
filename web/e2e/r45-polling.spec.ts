import { expect, test, type Page, type Route } from '@playwright/test'

const TOKEN = 'r45-polling-e2e-token'
const SESSION_ID = 'web:web-console:agent-default'
const CONVEYOR_AGENT = {
  id: 'default',
  name: 'Conveyor',
  color: '#bd5c40',
  is_default: true,
  session_id: SESSION_ID,
  instructions: '负责日常运维和发布。',
  workspace_path: '',
  status: 'idle',
  last_message: '',
  message_count: 2,
}

type Trackers = {
  jobsRequests: number
  sessionDetailRequests: number
  takeoverRequests: number
}

async function install(
  page: Page,
  options: { takeoverStatus?: Record<string, unknown> } = {},
): Promise<Trackers> {
  const trackers: Trackers = { jobsRequests: 0, sessionDetailRequests: 0, takeoverRequests: 0 }

  await page.addInitScript((tokenValue: string) => {
    localStorage.setItem('conveyor-token', tokenValue)
  }, TOKEN)

  await page.route('**/api/**', async (route: Route) => {
    const req = route.request()
    const url = new URL(req.url())
    const path = url.pathname
    const method = req.method()
    const json = (value: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(value) })

    if (/^\/api\/sessions\/[^/]+$/.test(path)) trackers.sessionDetailRequests += 1
    if (path === '/api/events/stream') {
      return route.fulfill({ status: 200, headers: { 'content-type': 'text/event-stream' }, body: '' })
    }
    if (path === '/api/system/status') {
      return json({
        uptime_seconds: 60,
        load_average: [0.1, 0.1, 0.1],
        cpu_count: 4,
        memory: { total: 8_000_000_000, available: 4_000_000_000 },
        disk: { total: 100_000_000_000, used: 20_000_000_000, free: 80_000_000_000 },
        queue: { depth: 0, paused: false, states: {} },
        channels: { telegram: { configured: false }, feishu: { configured: false } },
        nodes: [],
        features: {
          agents: true,
          long_term_memory: true,
          routines: true,
          teammate: true,
          agent_supervisor: true,
          chat_model_configured: true,
          mobile_ui: false,
        },
      })
    }
    if (path === '/api/agents') {
      return json({ enabled: true, agents: [CONVEYOR_AGENT] })
    }
    if (path === '/api/agent-screens/config') {
      return json({ enabled: false, inbox: false, tasks: false })
    }
    if (path === '/api/agent-conversations') {
      return json({
        conversations: [
          { id: 'default-web', title: '主会话', origin_channel: 'web', session_id: SESSION_ID },
        ],
      })
    }
    if (path === '/api/chat/history' && method === 'GET') {
      return json({ session_id: SESSION_ID, messages: [] })
    }
    if (path === '/api/config/provider' && method === 'GET') {
      return json({
        provider_id: 'deepseek',
        provider_name: 'DeepSeek',
        model: 'deepseek-chat',
        reasoning_effort: 'minimal',
        base_url: 'https://api.deepseek.com/v1',
        wire_api: 'chat',
        env_key: 'DEEPSEEK_API_KEY',
        api_key_configured: true,
        api_key_hint: '••••1234',
        config_path: '/tmp/config.toml',
        chat_model_configured: true,
      })
    }
    if (path === '/api/workers' && method === 'GET') {
      return json({ enabled: true, workers: [], active: null })
    }
    if (path === '/api/sessions') return json({ sessions: [] })
    if (path.startsWith('/api/sessions/')) {
      return json({
        id: SESSION_ID,
        channel: 'web',
        created_at: '',
        last_activity: '',
        job_count: 0,
        messages: [],
        runs: [],
        jobs: [],
      })
    }
    if (path === '/api/jobs') {
      trackers.jobsRequests += 1
      return json({ jobs: [] })
    }
    if (path === '/api/approvals') return json({ approvals: [] })
    if (path === '/api/nodes') return json({ nodes: [] })
    if (path === '/api/computer/status') {
      return json({ armed: false, arm_remaining_seconds: 0, screenshots: [], screen_preview_enabled: false })
    }
    if (path === '/api/inbox') return json({ unread: 0, items: [] })
    if (path === '/api/approval-inbox') return json({ counts: { total: 0 }, items: [] })
    if (path === '/api/supervisor/goals') return json({ goals: [], count: 0 })
    if (path === '/api/supervisor/repositories') return json({ repositories: [] })
    if (path === '/api/takeover/status') {
      trackers.takeoverRequests += 1
      return json(options.takeoverStatus ?? { available: false })
    }
    if (path === '/api/screen/status') return json({ enabled: false, available: false })
    return json({})
  })

  return trackers
}

test('startup does not burst /api/jobs, pauses while hidden, and refreshes on visible', async ({ page }) => {
  test.setTimeout(30_000)
  const trackers = await install(page)

  await page.clock.install()
  await page.goto('/')
  await expect(page.locator('main.app-shell')).toBeVisible()

  await page.clock.runFor(2000)
  expect(trackers.jobsRequests).toBeGreaterThanOrEqual(1)
  // No hash opens 任务. The work list reads /api/jobs once, on top of the existing poll.
  expect(trackers.jobsRequests).toBeLessThanOrEqual(3)

  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' })
    document.dispatchEvent(new Event('visibilitychange'))
  })
  trackers.jobsRequests = 0
  for (let i = 0; i < 7; i += 1) {
    await page.clock.runFor(1000)
  }
  expect(trackers.jobsRequests).toBe(0)

  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' })
    document.dispatchEvent(new Event('visibilitychange'))
  })
  await expect.poll(() => trackers.jobsRequests, { timeout: 1500 }).toBeGreaterThan(0)
})

test('对话 refreshes the session transcript every 15 s, not every 3 s (R79)', async ({ page }) => {
  test.setTimeout(40_000)
  const trackers = await install(page)
  await page.clock.install()
  await page.goto('/')
  await expect(page.locator('main.app-shell')).toBeVisible()
  await page.clock.runFor(2000)
  trackers.sessionDetailRequests = 0
  trackers.jobsRequests = 0
  // Step 1 s at a time so mocked responses settle between ticks (otherwise in-flight dedup hides polls).
  for (let i = 0; i < 9; i += 1) {
    await page.clock.runFor(1000)
  }
  await page.clock.runFor(500)
  // ~3 ticks: jobs keeps its 3 s poll, the transcript waits for the 5th tick.
  expect(trackers.jobsRequests).toBeGreaterThanOrEqual(2)
  expect(trackers.sessionDetailRequests).toBeLessThanOrEqual(1)
})

test('takeover polling stops while hidden and refreshes at once when visible', async ({ page }) => {
  test.setTimeout(40_000)
  const trackers = await install(page, {
    takeoverStatus: {
      enabled: true,
      takeover: null,
      privacy_mode: false,
      closing: null,
      transport: null,
    },
  })

  await page.clock.install()
  const firstTakeover = page.waitForResponse('**/api/takeover/status')
  await page.goto('/')
  await expect(page.locator('main.app-shell')).toBeVisible()
  await firstTakeover
  await page.clock.runFor(2000)
  expect(trackers.takeoverRequests).toBeGreaterThanOrEqual(1)

  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' })
    document.dispatchEvent(new Event('visibilitychange'))
  })
  trackers.takeoverRequests = 0
  for (let i = 0; i < 30; i += 1) {
    await page.clock.runFor(1000)
  }
  expect(trackers.takeoverRequests).toBe(0)

  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' })
    document.dispatchEvent(new Event('visibilitychange'))
  })
  await expect.poll(() => trackers.takeoverRequests, { timeout: 1500 }).toBe(1)
})

