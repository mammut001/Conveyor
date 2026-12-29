import { expect, test, type Page, type Route } from '@playwright/test'

// A 200 whose body never fully arrives (signal lost, server restarting) or is a proxy's own page
// is a failed read. Taken as {}, it replaced the whole console with the error page.

const TOKEN = 'cut-off-reply-e2e-token-not-a-secret'
const HALF = '{"sessions": [{"id": "web:web-cons'
const PROXY_PAGE = '<!doctype html><html><body>Sign in to continue</body></html>'

const STATUS = {
  uptime_seconds: 10, load_average: [0.1, 0.1, 0.1], cpu_count: 2,
  memory: { total: null, available: null }, disk: { total: 1024, used: 0, free: 1024 },
  queue: { depth: 0, paused: false, states: {} },
  channels: { telegram: { configured: false }, feishu: { configured: false } },
  nodes: [], features: { mobile_ui: false },
}

const session = (title: string) => ({
  id: 'web:web-console:cut-off', channel: 'web', operator_id: 'web-console', source_chat_id: 'cut-off', title,
  created_at: '2026-11-08T03:00:00.000Z', last_activity: '2026-11-08T03:00:00.000Z',
  job_count: 0, message_count: 2, latest_job: null, active_refinement: null,
})

async function install(page: Page) {
  // broken: path -> the text sent with status 200 in place of the JSON.
  const state = { title: '检查系统状态', version: 1, broken: {} as Record<string, string> }
  const seen: { path: string; ifNoneMatch?: string; status: number; broken: boolean }[] = []
  const crashes: string[] = []
  page.on('pageerror', error => crashes.push(error.message))
  await page.addInitScript((token: string) => localStorage.setItem('conveyor-token', token), TOKEN)
  await page.route('**/api/**', async (route: Route) => {
    const path = new URL(route.request().url()).pathname
    const etag = `"${path}-v${state.version}"`
    const ifNoneMatch = route.request().headers()['if-none-match']
    const broken = state.broken[path]
    const status = ifNoneMatch === etag ? 304 : 200
    seen.push({ path, ifNoneMatch, status, broken: broken !== undefined && status === 200 })
    if (status === 304) return route.fulfill({ status, headers: { etag } })
    if (broken !== undefined) return route.fulfill({ status, contentType: 'application/json', headers: { etag }, body: broken })
    const body = path === '/api/system/status' ? STATUS
      : path === '/api/sessions' ? { sessions: [session(state.title)] }
        : path === '/api/jobs' ? { jobs: [] }
          : path === '/api/agents' ? { enabled: false, agents: [] }
            : path === '/api/approvals' ? { approvals: [] }
              : path === '/api/nodes' ? { nodes: [] }
                : path === '/api/computer/status' ? { armed: false, arm_remaining_seconds: 0, screenshots: [], screen_preview_enabled: false }
                  : null
    if (path === '/api/events/stream') return route.fulfill({ status: 200, headers: { 'content-type': 'text/event-stream' }, body: '' })
    if (!body) return route.fulfill({ status: 404, contentType: 'application/json', body: '{"error":"not in this fixture"}' })
    const headers = path === '/api/sessions' ? { etag } : undefined
    return route.fulfill({ status: 200, contentType: 'application/json', headers, body: JSON.stringify(body) })
  })
  const pollNow = () => page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
  return { state, seen, crashes, pollNow }
}

for (const [name, reply] of [['cut off halfway', HALF], ['a proxy page', PROXY_PAGE], ['empty', '']] as const) {
  test(`the console stays up when a status poll is ${name}`, async ({ page }) => {
    const { state, seen, crashes, pollNow } = await install(page)
    await page.goto('/')
    const row = page.getByRole('button', { name: /检查系统状态/ })
    await expect(row).toBeVisible()

    state.broken['/api/system/status'] = reply
    await expect.poll(async () => { await pollNow(); return seen.filter(item => item.broken).length }).toBeGreaterThan(1)
    await expect(row).toBeVisible()
    await expect(page.locator('.top-status-queue')).toHaveText('队列 0')
    expect(crashes).toEqual([])
  })
}

test('the console opens when the very first status reply is cut off', async ({ page }) => {
  const { state, seen, crashes } = await install(page)
  state.broken['/api/system/status'] = HALF
  await page.goto('/')
  await expect.poll(() => seen.some(item => item.broken)).toBe(true)
  await expect(page.getByRole('button', { name: /检查系统状态/ })).toBeVisible()
  expect(crashes).toEqual([])
})

test('a cut-off list keeps the old rows and is asked for again in full', async ({ page }) => {
  const { state, seen, crashes, pollNow } = await install(page)
  await page.goto('/')
  await expect(page.getByRole('button', { name: /检查系统状态/ })).toBeVisible()

  // The new version arrives cut off. It carries an ETag, but nothing usable came with it.
  state.version = 2
  state.title = '新的标题'
  state.broken['/api/sessions'] = HALF
  await expect.poll(async () => { await pollNow(); return seen.some(item => item.path === '/api/sessions' && item.broken) }).toBe(true)
  await expect(page.getByRole('button', { name: /检查系统状态/ })).toBeVisible()

  seen.length = 0
  delete state.broken['/api/sessions']
  await expect.poll(async () => { await pollNow(); return seen.some(item => item.path === '/api/sessions') }).toBe(true)
  await expect(page.getByRole('button', { name: /新的标题/ })).toBeVisible()
  // The first request after the cut-off one must not claim to have version 2.
  expect(seen.find(item => item.path === '/api/sessions')?.ifNoneMatch).not.toBe('"/api/sessions-v2"')
  expect(crashes).toEqual([])
})
