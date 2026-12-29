import { expect, test, type Page, type Route } from '@playwright/test'
import { fromWorkList, markWorkListRequests, openPage } from './helpers'

// The console polls /api/sessions, /api/jobs and /api/agents. The server sends an ETag on them and
// answers 304 (no body) to a matching If-None-Match; the page must keep showing the stored list.

const TOKEN_A = 'poll-not-modified-token-a-not-a-secret'
const TOKEN_B = 'poll-not-modified-token-b-not-a-secret'
const CONDITIONAL = ['/api/sessions', '/api/jobs', '/api/agents']

function chatSession(title: string) {
  return {
    id: 'web:web-console:status-chat', channel: 'web', operator_id: 'web-console', source_chat_id: 'status-chat',
    title, created_at: '2026-11-08T03:00:00.000Z', last_activity: '2026-11-08T03:00:00.000Z',
    job_count: 0, message_count: 2, latest_job: null, active_refinement: null,
  }
}

async function install(page: Page) {
  const state = { title: '请检查系统状态', version: 1 }
  // Every GET of a conditional path: the If-None-Match it carried and the token it used.
  const seen: { path: string; ifNoneMatch: string | undefined; auth: string | undefined; status: number }[] = []
  const json = (route: Route, body: unknown, status = 200) =>
    route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })

  await page.route('**/api/**', async (route: Route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (request.method() === 'GET' && CONDITIONAL.includes(path)) {
      const etag = `"${path}-v${state.version}"`
      const ifNoneMatch = request.headers()['if-none-match']
      const notModified = ifNoneMatch === etag
      seen.push({ path, ifNoneMatch, auth: request.headers().authorization, status: notModified ? 304 : 200 })
      if (notModified) return route.fulfill({ status: 304, headers: { etag } })
      const body = path === '/api/sessions' ? { sessions: [chatSession(state.title)] }
        : path === '/api/jobs' ? { jobs: [] } : { enabled: false, agents: [] }
      return route.fulfill({ status: 200, contentType: 'application/json', headers: { etag }, body: JSON.stringify(body) })
    }
    if (path === '/api/approvals') return json(route, { approvals: [] })
    if (path === '/api/nodes') return json(route, { nodes: [] })
    if (path === '/api/system/status') return json(route, {
      uptime_seconds: 10, load_average: [0.1, 0.1, 0.1], cpu_count: 2,
      memory: { total: null, available: null }, disk: { total: 1024, used: 0, free: 1024 },
      queue: { depth: 0, paused: false, states: {} },
      channels: { telegram: { configured: false }, feishu: { configured: false } },
      nodes: [], features: { mobile_ui: false },
    })
    if (path === '/api/computer/status') return json(route, { armed: false, arm_remaining_seconds: 0, screenshots: [], screen_preview_enabled: false })
    if (path === '/api/events/stream') return route.fulfill({ status: 200, headers: { 'content-type': 'text/event-stream' }, body: '' })
    return json(route, { error: `unhandled fixture request: ${request.method()} ${path}` }, 404)
  })
  return { state, seen }
}

// The poll timer is 3 s; the same handler runs when the tab becomes visible again.
async function pollNow(page: Page) {
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
}

function deferred() {
  let resolve!: () => void
  const promise = new Promise<void>(r => { resolve = r })
  return { promise, resolve }
}

async function unlock(page: Page, token: string, title: string) {
  await page.getByLabel('访问令牌').fill(token)
  await page.getByRole('button', { name: '解锁', exact: true }).click()
  await expect(page.getByRole('button', { name: new RegExp(title) })).toBeVisible()
}

test('a repeat poll sends If-None-Match, keeps the list on 304 and shows changed data', async ({ page }) => {
  const { state, seen } = await install(page)
  await page.goto('/')
  await unlock(page, TOKEN_A, '请检查系统状态')

  // The first round carries no validator.
  for (const path of CONDITIONAL) {
    expect(seen.find(item => item.path === path)?.ifNoneMatch).toBeUndefined()
  }

  seen.length = 0
  await pollNow(page)
  // A request from the unlock round may still land first, so look for the validated one.
  await expect.poll(() => new Set(seen.filter(item => item.status === 304).map(item => item.path)).size).toBe(3)
  for (const hit of seen.filter(item => item.ifNoneMatch)) {
    expect(hit.ifNoneMatch).toBe(`"${hit.path}-v1"`)
    expect(hit.status).toBe(304)
  }
  // The 304s carried no body, yet the list is still there and no error was raised.
  await expect(page.getByRole('button', { name: /请检查系统状态/ })).toBeVisible()
  await expect(page.locator('main.unlock-shell')).toHaveCount(0)

  // A changed ETag brings the new body.
  state.version = 2
  state.title = '新的会话标题'
  seen.length = 0
  await pollNow(page)
  await expect(page.getByRole('button', { name: /新的会话标题/ })).toBeVisible()
  // Other list pollers hit the same paths without a validator, so look for the validated hit.
  await expect.poll(() => seen.some(item =>
    item.path === '/api/sessions' && item.ifNoneMatch === '"/api/sessions-v1"' && item.status === 200)).toBe(true)

  // And the next poll validates against the new tag.
  seen.length = 0
  await expect.poll(async () => {
    await pollNow(page)
    return seen.some(item => item.path === '/api/sessions' && item.ifNoneMatch === '"/api/sessions-v2"')
  }).toBe(true)
  await expect(page.getByRole('button', { name: /新的会话标题/ })).toBeVisible()
})

test('after locking and unlocking with another token no If-None-Match is sent', async ({ page }) => {
  const { seen } = await install(page)
  await page.goto('/')
  await unlock(page, TOKEN_A, '请检查系统状态')
  await pollNow(page)
  await expect.poll(() => seen.some(item => item.ifNoneMatch)).toBe(true)

  await page.locator('.shell-lock-button').click()
  await page.locator('.shell-confirm .shell-button--danger').click()
  await expect(page.locator('main.unlock-shell')).toBeVisible()

  seen.length = 0
  await unlock(page, TOKEN_B, '请检查系统状态')
  const afterUnlock = seen.filter(item => item.auth === `Bearer ${TOKEN_B}`)
  expect(new Set(afterUnlock.map(item => item.path)).size).toBe(3)
  expect(afterUnlock.filter(item => item.ifNoneMatch)).toEqual([])
  expect(afterUnlock.every(item => item.status === 200)).toBe(true)
})

test('a 304 returns the body of its own ETag, not one an older overlapping poll stored meanwhile', async ({ page }) => {
  await install(page)
  await markWorkListRequests(page)
  const tags = { queued: '"jobs-e0"', running: '"jobs-e1"', completed: '"jobs-e2"' }
  type JobState = keyof typeof tags
  const jobsBody = (state: JobState) => ({ jobs: [{
    id: 'job-1', state, mode: 'run', channel: 'web', chat_id: 'status-chat', operator_id: 'web-console',
    created_at: '2026-11-08T03:00:00.000Z', metadata: {},
  }] })
  const reply = (route: Route, state: JobState) => route.fulfill({
    status: 200, contentType: 'application/json', headers: { etag: tags[state] }, body: JSON.stringify(jobsBody(state)),
  })
  // The 任务 view shows the job of the session's latest_job.
  await page.route('**/api/sessions', route => route.fulfill({
    status: 200, contentType: 'application/json',
    body: JSON.stringify({ sessions: [{ ...chatSession('请检查系统状态'), job_count: 1, latest_job: jobsBody('queued').jobs[0] }] }),
  }))
  // Answers for the next /api/jobs requests, in the order they are sent; later ones get 'queued'.
  const plans: ((route: Route, ifNoneMatch: string | undefined) => Promise<unknown>)[] = []
  await page.route('**/api/jobs', route => {
    // Only the console's own polls take part: not the 工作 list, and not the chat's resume check,
    // which never names a version.
    const ifNoneMatch = route.request().headers()['if-none-match']
    const plan = ifNoneMatch && !fromWorkList(route.request()) ? plans.shift() : undefined
    return plan ? plan(route, ifNoneMatch) : reply(route, 'queued')
  })

  await page.goto('/')
  await unlock(page, TOKEN_A, '请检查系统状态')
  await openPage(page, '任务')
  const badge = page.locator('.job-summary .status-badge')
  await expect(badge).toHaveText('排队中')

  const olderHeld = deferred()
  const releaseOlder = deferred()
  const nextSent = deferred()
  const releaseNext = deferred()
  let nextIfNoneMatch: string | undefined
  plans.push(
    async route => { olderHeld.resolve(); await releaseOlder.promise; await reply(route, 'running') },
    route => reply(route, 'completed'),
    async (route, ifNoneMatch) => {
      nextIfNoneMatch = ifNoneMatch
      nextSent.resolve()
      await releaseNext.promise
      await route.fulfill({ status: 304, headers: { etag: tags.completed } })
    },
  )

  await pollNow(page)
  await olderHeld.promise
  await pollNow(page)
  await expect(badge).toHaveText('已完成')
  await pollNow(page)
  await nextSent.promise
  expect(nextIfNoneMatch).toBe(tags.completed)

  const olderBody = page.waitForResponse(response => response.headers().etag === tags.running)
  releaseOlder.resolve()
  await olderBody
  // Let the page store the older body before the 304 arrives.
  await page.waitForTimeout(100)
  const notModified = page.waitForResponse(response => response.status() === 304)
  releaseNext.resolve()
  await notModified
  await page.waitForTimeout(100)
  await expect(badge).toHaveText('已完成')
})
