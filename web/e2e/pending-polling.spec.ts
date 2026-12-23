import { expect, test, type Page, type Route } from '@playwright/test'
import { openPendingRoutines } from './helpers'

// 待处理: the folded 定时任务 block must not poll until it is opened, must pause while the
// tab is hidden, and must keep a half-typed routine. The page's own goals read stays one
// request per 15 s (the shell poll waits until the page is left).

const TOKEN = 'pending-polling-e2e-token'

type Counts = { inbox: number; routines: number; reminders: number; goals: number }

const systemStatus = {
  uptime_seconds: 10,
  load_average: [0, 0, 0],
  cpu_count: 1,
  memory: { total: 1, available: 1 },
  disk: { total: 1, used: 0, free: 1 },
  queue: { depth: 0, paused: false, states: {} },
  channels: { telegram: { configured: true }, feishu: { configured: false } },
  nodes: [],
  features: {
    agents: false,
    routines: true,
    approval_inbox: false,
    agent_supervisor: true,
    long_term_memory: false,
    teammate: false,
    webhooks: false,
  },
}

const waitingGoal = {
  id: 'goal-1',
  state: 'waiting_user',
  title: '修好登录页',
  question: '改完了，要不要继续？',
  updated_at: '2026-12-01T11:00:00Z',
  repo_id: 'repo-1',
}

async function install(page: Page, options?: { holdStatus?: boolean }) {
  const counts: Counts = { inbox: 0, routines: 0, reminders: 0, goals: 0 }
  let releaseStatus = () => {}
  const statusGate = options?.holdStatus
    ? new Promise<void>(resolve => { releaseStatus = resolve })
    : null

  await page.addInitScript(token => {
    localStorage.setItem('conveyor-token', token)
  }, TOKEN)

  await page.route('**/api/**', async (route: Route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    const method = request.method()
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })

    if (path === '/api/system/status') {
      if (statusGate) await statusGate
      return json(systemStatus)
    }
    if (path === '/api/events/stream') {
      return route.fulfill({ status: 200, headers: { 'content-type': 'text/event-stream' }, body: '' })
    }
    if (path === '/api/agents') return json({ enabled: false, agents: [] })
    if (path === '/api/sessions') return json({ sessions: [] })
    if (path === '/api/jobs') return json({ jobs: [] })
    if (path === '/api/approvals') return json({ approvals: [] })
    if (path === '/api/nodes') return json({ nodes: [] })
    if (path === '/api/computer/status') {
      return json({ armed: false, arm_remaining_seconds: 0, screenshots: [], screen_preview_enabled: false })
    }
    if (path === '/api/config/provider') {
      return json({
        provider_id: 'deepseek', provider_name: 'DeepSeek', model: 'deepseek-chat',
        api_key_configured: true, chat_model_configured: true,
      })
    }
    if (path === '/api/workers') return json({ enabled: false, workers: [], active: null })
    if (path === '/api/chat/history') return json({ messages: [] })
    if (path === '/api/inbox' && method === 'GET') {
      counts.inbox += 1
      return json({ unread: 0, items: [] })
    }
    if (path === '/api/routines' && method === 'GET') {
      counts.routines += 1
      return json({ routines: [], timezone: 'Asia/Shanghai' })
    }
    if (path === '/api/reminders' && method === 'GET') {
      counts.reminders += 1
      return json({ reminders: [] })
    }
    if (path === '/api/supervisor/goals' && method === 'GET') {
      counts.goals += 1
      return json({ goals: [waitingGoal], count: 1 })
    }
    if (path === '/api/browser/approvals') return json({ kill_switch: false, approvals: [] })
    if (path === '/api/approval-inbox') return json({ items: [], counts: { total: 0 } })
    return json({})
  })

  return { counts, releaseStatus }
}

async function setTabVisibility(page: Page, visibility: 'visible' | 'hidden') {
  await page.evaluate(value => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => value })
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => value === 'hidden' })
    document.dispatchEvent(new Event('visibilitychange'))
  }, visibility)
}

test('folded 定时任务 does not poll until opened, pauses while hidden, and refreshes once when shown', async ({ page }) => {
  test.setTimeout(30_000)
  await page.clock.install()
  const { counts } = await install(page)
  await page.goto('/#pending')

  // The list is up, so mount effects have already run. The folded block is still closed.
  await expect(page.getByRole('list', { name: '待处理' })).toContainText('修好登录页')
  await expect.poll(() => counts.goals).toBe(1)
  await expect.poll(() => counts.inbox).toBe(1)
  expect(counts.routines).toBe(0)
  expect(counts.reminders).toBe(0)
  await expect(page.locator('.kn-inbox')).toHaveCount(0)

  await page.clock.fastForward(16_000)
  await expect.poll(() => counts.goals).toBe(2)
  await expect.poll(() => counts.inbox).toBe(2)
  expect(counts.routines).toBe(0)
  expect(counts.reminders).toBe(0)

  await openPendingRoutines(page)
  await expect(page.locator('.kn-inbox')).toBeVisible()
  await expect.poll(() => counts.routines).toBe(1)
  await expect.poll(() => counts.reminders).toBe(1)
  await expect.poll(() => counts.inbox).toBe(3)
  expect(counts.goals).toBe(2)

  await setTabVisibility(page, 'hidden')
  await page.clock.fastForward(46_000)
  // Nothing may grow here, so let any stray request land before checking.
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => r(null))))
  expect(counts.inbox).toBe(3)
  expect(counts.routines).toBe(1)
  expect(counts.reminders).toBe(1)
  expect(counts.goals).toBe(2)

  await setTabVisibility(page, 'visible')
  await expect.poll(() => counts.routines).toBe(2)
  await expect.poll(() => counts.reminders).toBe(2)
  await expect.poll(() => counts.inbox).toBe(4)
  // The page list does not refresh on visibility, only on its own 15 s tick.
  expect(counts.goals).toBe(2)

  await page.getByRole('navigation', { name: '主导航' }).getByRole('button', { name: '对话', exact: true }).click()
  await expect(page.locator('.stream-header h1')).toHaveText('对话')
  // Leaving 待处理 restarts the shell goals poll at once.
  await expect.poll(() => counts.goals).toBe(3)
})

test('a half-typed routine survives folding and unfolding', async ({ page }) => {
  await page.clock.install()
  await install(page)
  await page.goto('/#pending')
  await openPendingRoutines(page)

  await page.getByRole('button', { name: '新建定时任务' }).click()
  const form = page.getByRole('form', { name: '新建定时任务' })
  await form.getByLabel('名称').fill('早报草稿')
  await form.getByLabel('要做的事').fill('汇总昨天的邮件')

  const routines = page.locator('details.pending-routines')
  await routines.locator('> summary').click()
  await expect(routines).not.toHaveJSProperty('open', true)
  await routines.locator('> summary').click()
  await expect(routines).toHaveJSProperty('open', true)
  await expect(form.getByLabel('名称')).toHaveValue('早报草稿')
  await expect(form.getByLabel('要做的事')).toHaveValue('汇总昨天的邮件')
})

test('reminders are fetched once when 定时任务 opens before system status arrives', async ({ page }) => {
  await page.clock.install()
  const { counts, releaseStatus } = await install(page, { holdStatus: true })
  await page.goto('/#pending')

  const summary = page.locator('details.pending-routines > summary')
  await expect(summary).toHaveText('定时任务')
  await expect(page.getByText('现在没有要处理的事。')).toBeVisible()
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => r(null))))
  expect(counts.reminders).toBe(0)
  expect(counts.routines).toBe(0)
  expect(counts.inbox).toBe(0)

  await summary.click()
  await expect.poll(() => counts.reminders).toBe(1)
  expect(counts.routines).toBe(0)

  releaseStatus()
  await expect.poll(() => `${counts.reminders}:${counts.routines}`).toBe('1:1')
})
