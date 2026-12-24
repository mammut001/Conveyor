import { expect, test, type Page, type Route } from '@playwright/test'

const TOKEN = 'work-list-e2e-token-not-a-secret'

const DAY_MS = 24 * 60 * 60 * 1000
const daysAgo = (days: number) => new Date(Date.now() - days * DAY_MS).toISOString()

const RUNNING_JOB = {
  id: 'job-running-1',
  state: 'running',
  mode: 'fix',
  channel: 'web',
  chat_id: 'work-chat',
  operator_id: 'web-console',
  prompt_preview: '一次改代码',
  created_at: '2026-11-08T03:00:00.000Z',
  updated_at: '2026-11-08T03:00:00.000Z',
  metadata: {},
}

type Seen = {
  path: string
  ifNoneMatch: string | undefined
  status: number
}

type Options = {
  supervisor?: boolean
  workflows?: boolean
}

async function install(page: Page, options: Options = {}) {
  const supervisor = options.supervisor ?? false
  const workflows = options.workflows ?? false
  const seen: Seen[] = []
  const state = {
    jobsMode: 'ok' as 'ok' | 'fail',
    jobs: [RUNNING_JOB] as unknown[],
    jobsEtag: '"jobs-v1"',
    sessionsEtag: '"sessions-v1"',
    workflowsStatus: 409,
    goalsStatus: 409,
    supervisorStatus: 409,
    goals: [] as unknown[],
    tasks: [] as unknown[],
    repositories: [] as unknown[],
  }

  await page.addInitScript((tokenValue: string) => {
    localStorage.setItem('conveyor-token', tokenValue)
  }, TOKEN)

  await page.route('**/api/**', async (route: Route) => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    const ifNoneMatch = req.headers()['if-none-match']
    // WorkList fetches without Content-Type; App.tsx api() always sends Content-Type: application/json.
    const isWorkList = !req.headers()['content-type']
    const json = (body: unknown, status = 200, headers?: Record<string, string>) =>
      route.fulfill({ status, contentType: 'application/json', headers, body: JSON.stringify(body) })

    if (path === '/api/events/stream') {
      return route.fulfill({ status: 200, headers: { 'content-type': 'text/event-stream' }, body: '' })
    }
    if (path === '/api/system/status') {
      return json({
        uptime_seconds: 10, load_average: [0.1, 0.1, 0.1], cpu_count: 2,
        memory: { total: null, available: null }, disk: { total: 1024, used: 0, free: 1024 },
        queue: { depth: 0, paused: false, states: {} },
        channels: { telegram: { configured: false }, feishu: { configured: false } },
        nodes: [],
        features: { mobile_ui: false, agent_supervisor: supervisor, workflows },
      })
    }
    if (path === '/api/agents') return json({ enabled: false, agents: [] })
    if (path === '/api/approvals') return json({ approvals: [] })
    if (path === '/api/nodes') return json({ nodes: [] })
    if (path === '/api/computer/status') {
      return json({ armed: false, arm_remaining_seconds: 0, screenshots: [], screen_preview_enabled: false })
    }
    if (path === '/api/jobs') {
      if (isWorkList && state.jobsMode === 'fail') {
        seen.push({ path, ifNoneMatch, status: 500 })
        return json({ error: 'jobs boom' }, 500)
      }
      const status = isWorkList && ifNoneMatch === state.jobsEtag ? 304 : 200
      if (isWorkList) seen.push({ path, ifNoneMatch, status })
      if (status === 304) return route.fulfill({ status: 304, headers: { etag: state.jobsEtag } })
      return json({ jobs: state.jobs }, 200, { etag: state.jobsEtag })
    }
    if (path === '/api/sessions') {
      const status = isWorkList && ifNoneMatch === state.sessionsEtag ? 304 : 200
      if (isWorkList) seen.push({ path, ifNoneMatch, status })
      if (status === 304) return route.fulfill({ status: 304, headers: { etag: state.sessionsEtag } })
      return json({ sessions: [] }, 200, { etag: state.sessionsEtag })
    }
    if (path === '/api/workflows') {
      if (isWorkList) seen.push({ path, ifNoneMatch, status: state.workflowsStatus })
      if (state.workflowsStatus === 409) return json({ error: 'workflows disabled', code: 'workflows_disabled' }, 409)
      return json({ items: [] }, 200)
    }
    if (path === '/api/supervisor/goals') {
      if (isWorkList) seen.push({ path, ifNoneMatch, status: state.goalsStatus })
      if (state.goalsStatus === 409) return json({ error: 'supervisor disabled', code: 'agent_supervisor_disabled' }, 409)
      return json({ goals: state.goals, count: state.goals.length }, 200)
    }
    if (path === '/api/supervisor/tasks') {
      if (state.supervisorStatus === 409) return json({ error: 'supervisor disabled', code: 'agent_supervisor_disabled' }, 409)
      return json({ tasks: state.tasks }, 200)
    }
    if (path === '/api/supervisor/repositories') {
      if (state.supervisorStatus === 409) return json({ error: 'supervisor disabled', code: 'agent_supervisor_disabled' }, 409)
      return json({ repositories: state.repositories }, 200)
    }
    return json({ error: `unhandled: ${req.method()} ${path}` }, 404)
  })

  return { state, seen }
}

test('keeps rows on failed poll, clears note on recovery, and reuses rows on 304', async ({ page }) => {
  await page.clock.install()
  const { state, seen } = await install(page)
  await page.goto('/#tasks')

  const list = page.locator('.work-list')
  await expect(list.locator('.work-item')).toHaveCount(1)
  await expect(list).toContainText('改代码')
  await expect(list).toContainText('一次改代码')
  await expect(list).toContainText('运行中')
  await expect(list.locator('.work-note')).toHaveCount(0)
  await expect(list.locator('.work-empty')).toHaveCount(0)

  // First round carries no validator.
  expect(seen.find(item => item.path === '/api/jobs')?.ifNoneMatch).toBeUndefined()
  expect(seen.find(item => item.path === '/api/sessions')?.ifNoneMatch).toBeUndefined()

  // Second round sends If-None-Match and keeps the rows on 304.
  seen.length = 0
  await page.clock.fastForward(5_100)
  await expect.poll(() =>
    seen.some(item => item.path === '/api/jobs' && item.ifNoneMatch === '"jobs-v1"' && item.status === 304)
    && seen.some(item => item.path === '/api/sessions' && item.ifNoneMatch === '"sessions-v1"' && item.status === 304)
  ).toBe(true)
  await expect(list.locator('.work-item')).toHaveCount(1)
  await expect(list.locator('.work-note')).toHaveCount(0)

  // A 500 on /api/jobs keeps the running row and shows the note without the empty message.
  state.jobsMode = 'fail'
  seen.length = 0
  await page.clock.fastForward(5_100)
  await expect.poll(() => seen.some(item => item.path === '/api/jobs' && item.status === 500)).toBe(true)
  await expect(list.locator('.work-note')).toContainText('改代码没加载出来，其他的还在。')
  await expect(list.locator('.work-item')).toHaveCount(1)
  await expect(list).toContainText('一次改代码')
  await expect(list.locator('.work-empty')).toHaveCount(0)

  // Recovery clears the note and keeps the row via 304.
  state.jobsMode = 'ok'
  seen.length = 0
  await page.clock.fastForward(5_100)
  await expect.poll(() => seen.some(item => item.path === '/api/jobs' && item.status === 304)).toBe(true)
  await expect(list.locator('.work-note')).toHaveCount(0)
  await expect(list.locator('.work-item')).toHaveCount(1)
  await expect(list).toContainText('一次改代码')
})

test('initial failure shows the note without the empty message', async ({ page }) => {
  await page.clock.install()
  const { state, seen } = await install(page)
  state.jobsMode = 'fail'
  await page.goto('/#tasks')

  const list = page.locator('.work-list')
  await expect.poll(() => seen.some(item => item.path === '/api/jobs' && item.status === 500)).toBe(true)
  await expect(list.locator('.work-note')).toContainText('改代码没加载出来，其他的还在。')
  await expect(list.locator('.work-empty')).toHaveCount(0)

  state.jobsMode = 'ok'
  state.jobs = []
  seen.length = 0
  await page.clock.fastForward(5_100)
  await expect.poll(() => seen.some(item => item.path === '/api/jobs' && item.status === 200)).toBe(true)
  await expect(list.locator('.work-note')).toHaveCount(0)
  await expect(list.locator('.work-empty')).toHaveText('现在没有在跑的工作')
})

test('a source returning 409 shows no rows and no note', async ({ page }) => {
  await page.clock.install()
  const { state, seen } = await install(page, { supervisor: true, workflows: true })
  state.jobs = []
  await page.goto('/#tasks')

  const list = page.locator('.work-list')
  await expect.poll(() => seen.some(item => item.path === '/api/supervisor/goals' && item.status === 409)).toBe(true)
  await expect.poll(() => seen.some(item => item.path === '/api/workflows' && item.status === 409)).toBe(true)
  await expect(list.locator('.work-item')).toHaveCount(0)
  await expect(list.locator('.work-note')).toHaveCount(0)
  await expect(list.locator('.work-empty')).toHaveText('现在没有在跑的工作')
})

test('hides redundant next text but keeps it when it adds detail', async ({ page }) => {
  await page.clock.install()
  const { state } = await install(page)
  state.jobs = [
    {
      id: 'job-failed-1',
      state: 'failed',
      mode: 'fix',
      channel: 'web',
      chat_id: 'work-chat',
      operator_id: 'web-console',
      prompt_preview: '失败的改动',
      created_at: daysAgo(0),
      updated_at: daysAgo(0),
      metadata: {},
    },
    {
      id: 'job-done-1',
      state: 'completed',
      mode: 'fix',
      channel: 'web',
      chat_id: 'work-chat',
      operator_id: 'web-console',
      prompt_preview: '等看的改动',
      changed_files: ['web/src/App.tsx'],
      created_at: daysAgo(0.1),
      updated_at: daysAgo(0.1),
      metadata: {},
    },
  ]
  await page.goto('/#tasks')

  const failedRow = page.getByRole('button', { name: '打开：失败的改动' })
  await expect(failedRow.locator('.work-row-status')).toHaveText('失败')
  await expect(failedRow.locator('.work-row-next')).toHaveCount(0)
  await expect(failedRow).not.toContainText('失败了')

  const doneRow = page.getByRole('button', { name: '打开：等看的改动' })
  await expect(doneRow.locator('.work-row-status')).toHaveText('已完成')
  await expect(doneRow.locator('.work-row-next')).toHaveText('等你看差异')
})

test('40 today failed tasks cap the work list at 40% and keep supervisor workspace reachable', async ({ page }) => {
  const { state } = await install(page, { supervisor: true })
  state.jobs = []
  state.goalsStatus = 200
  state.supervisorStatus = 200
  state.repositories = [{ id: 'repo-1', name: 'demo-repo', worktrees: [] }]
  const now = daysAgo(0)
  state.tasks = Array.from({ length: 40 }, (_, i) => ({
    id: `task-failed-${i}`,
    state: 'failed',
    goal: `今天失败的任务 ${i + 1}`,
    created_at: now,
    updated_at: now,
    metadata: { repo_id: 'repo-1' },
  }))

  await page.goto('/#code')
  const workPage = page.locator('.work-page')
  const list = page.locator('.work-list')
  const workspace = page.locator('.sup-workspace')
  await expect(list.locator('.work-item')).toHaveCount(40)
  await expect(workspace).toBeVisible()

  for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
    await page.setViewportSize(viewport)
    const [pageBox, listBox, wsBox, scroll] = await Promise.all([
      workPage.boundingBox(),
      list.boundingBox(),
      workspace.boundingBox(),
      list.evaluate(el => ({
        scrollHeight: el.scrollHeight,
        clientHeight: el.clientHeight,
        overflowY: getComputedStyle(el).overflowY,
      })),
    ])
    expect(pageBox).not.toBeNull()
    expect(listBox).not.toBeNull()
    expect(wsBox).not.toBeNull()
    expect(listBox!.height).toBeLessThanOrEqual(pageBox!.height * 0.4 + 2)
    expect(scroll.overflowY).toBe('auto')
    expect(scroll.scrollHeight).toBeGreaterThan(scroll.clientHeight)
    expect(wsBox!.height).toBeGreaterThanOrEqual(200)
    expect(wsBox!.y).toBeGreaterThanOrEqual(0)
    expect(wsBox!.y + wsBox!.height).toBeLessThanOrEqual(viewport.height + 1)
  }
})

test('folds old failed rows behind a button while keeping today failed and old running rows visible', async ({ page }) => {
  await page.clock.install()
  const { state } = await install(page)
  const tenDaysAgo = daysAgo(10)
  const today = daysAgo(0)
  state.jobs = [
    {
      id: 'job-old-failed',
      state: 'failed',
      mode: 'fix',
      channel: 'web',
      chat_id: 'work-chat',
      operator_id: 'web-console',
      prompt_preview: '十天前失败的改动',
      created_at: tenDaysAgo,
      updated_at: tenDaysAgo,
      metadata: {},
    },
    {
      id: 'job-today-failed',
      state: 'failed',
      mode: 'fix',
      channel: 'web',
      chat_id: 'work-chat',
      operator_id: 'web-console',
      prompt_preview: '今天失败的改动',
      created_at: today,
      updated_at: today,
      metadata: {},
    },
    {
      id: 'job-old-running',
      state: 'running',
      mode: 'fix',
      channel: 'web',
      chat_id: 'work-chat',
      operator_id: 'web-console',
      prompt_preview: '十天前还在跑的改动',
      created_at: tenDaysAgo,
      updated_at: tenDaysAgo,
      metadata: {},
    },
  ]
  await page.goto('/#tasks')

  const list = page.locator('.work-list')
  await expect(list.getByRole('button', { name: '打开：今天失败的改动' })).toBeVisible()
  await expect(list.getByRole('button', { name: '打开：十天前还在跑的改动' })).toBeVisible()
  await expect(list.getByRole('button', { name: '打开：十天前失败的改动' })).toHaveCount(0)

  const toggle = list.getByRole('button', { name: '以前没做完的 1 个' })
  await expect(toggle).toHaveAttribute('aria-expanded', 'false')
  await toggle.click()
  await expect(toggle).toHaveAttribute('aria-expanded', 'true')
  await expect(list.getByRole('button', { name: '打开：十天前失败的改动' })).toBeVisible()
})
