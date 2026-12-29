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
    jobsMode: 'ok' as 'ok' | 'fail' | 'cut',
    jobs: [RUNNING_JOB] as unknown[],
    sessions: [] as unknown[],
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
      if (isWorkList && state.jobsMode === 'cut') {
        return route.fulfill({ status: 200, contentType: 'application/json', headers: { etag: state.jobsEtag }, body: '{"jobs": [{"id": "job-ru' })
      }
      return json({ jobs: state.jobs }, 200, { etag: state.jobsEtag })
    }
    if (path === '/api/sessions') {
      const status = isWorkList && ifNoneMatch === state.sessionsEtag ? 304 : 200
      if (isWorkList) seen.push({ path, ifNoneMatch, status })
      if (status === 304) return route.fulfill({ status: 304, headers: { etag: state.sessionsEtag } })
      return json({ sessions: state.sessions }, 200, { etag: state.sessionsEtag })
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
    if (path === '/api/supervisor/capabilities') {
      if (state.supervisorStatus === 409) return json({ error: 'supervisor disabled', code: 'agent_supervisor_disabled' }, 409)
      return json({
        enabled: true,
        coordinator: { executor: 'stepfun', model: 'step-2-16k' },
        roles: {
          analyst: { executor: 'claude', model: 'claude-3-7-sonnet', available: true },
          implementer: { executor: 'codex', model: null, available: true },
          reviewer: { executor: 'codex', model: 'o3-mini', available: true },
        },
        executors: [
          { name: 'claude', label: 'Claude Code', available: true },
          { name: 'codex', label: 'Codex CLI', available: true },
        ],
        deployment: { configured: false, can_start: false, reason: '尚未配置' },
        source_machine: 'dev-workstation',
      }, 200)
    }
    if (path === '/api/supervisor/deployments') {
      if (state.supervisorStatus === 409) return json({ error: 'supervisor disabled', code: 'agent_supervisor_disabled' }, 409)
      return json({ deployments: [], count: 0 }, 200)
    }
    if (/^\/api\/supervisor\/repositories\/[^/]+\/validation$/.test(path)) {
      return json({ repo_id: path.split('/')[4], candidates: [], selected: [], source: 'repo', env_commands: [], effective: [] }, 200)
    }
    if (path === '/api/chat/history') {
      return json({ session_id: new URL(req.url()).searchParams.get('session_id'), messages: [] }, 200)
    }
    if (/^\/api\/supervisor\/goals\/[^/]+$/.test(path)) {
      const id = path.split('/').pop()
      const goal = (state.goals as Array<{ id?: string }>).find(g => g.id === id)
      return json(goal ?? { error: 'not found' }, goal ? 200 : 404)
    }
    if (/^\/api\/supervisor\/tasks\/[^/]+$/.test(path)) {
      const id = path.split('/').pop()
      const task = (state.tasks as Array<{ id?: string }>).find(t => t.id === id)
      return json(task ?? { error: 'not found' }, task ? 200 : 404)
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

test('a reply cut off halfway keeps the rows, and the next poll asks for the full list again', async ({ page }) => {
  await page.clock.install()
  const { state, seen } = await install(page)
  await page.goto('/#tasks')

  const list = page.locator('.work-list')
  await expect(list.locator('.work-item')).toHaveCount(1)

  state.jobsMode = 'cut'
  state.jobsEtag = '"jobs-v2"'
  seen.length = 0
  await page.clock.fastForward(5_100)
  await expect.poll(() => seen.some(item => item.path === '/api/jobs' && item.status === 200)).toBe(true)
  await expect(list.locator('.work-note')).toContainText('改代码没加载出来，其他的还在。')
  await expect(list.locator('.work-item')).toHaveCount(1)

  state.jobsMode = 'ok'
  seen.length = 0
  await page.clock.fastForward(5_100)
  await expect.poll(() => seen.find(item => item.path === '/api/jobs')?.ifNoneMatch).toBe('"jobs-v1"')
  await expect(list.locator('.work-note')).toHaveCount(0)
  await expect(list.locator('.work-item')).toHaveCount(1)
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

test('short work list keeps its natural height above a tall supervisor workspace', async ({ page }) => {
  const { state } = await install(page, { supervisor: true })
  state.jobs = []
  state.goalsStatus = 200
  state.supervisorStatus = 200
  state.repositories = [
    {
      id: 'repo-1',
      name: 'Conveyor',
      path: '/srv/repos/conveyor',
      source_machine: 'dev-workstation',
      validation_source: 'repo',
      archived_at: null,
      worktrees: [
        {
          id: 'wt-1-main',
          path: '/srv/repos/conveyor',
          branch: 'main',
          head: '8352f46a9c01',
          is_main: true,
          managed: false,
          locked: false,
          created_at: daysAgo(15),
        },
        {
          id: 'wt-1-work',
          path: '/srv/repos/conveyor-wt/feat-a',
          branch: 'feat/a',
          head: 'a1b2c3d4e5f6',
          is_main: false,
          managed: true,
          locked: false,
          created_at: daysAgo(1),
          chat_session_id: 'web:web-console:wt-1-work',
        },
      ],
    },
  ]
  const now = daysAgo(0)
  const tenDaysAgo = daysAgo(10)
  state.goals = [
    {
      id: 'goal-waiting-1',
      title: '等我确认的新目标',
      outcome: '确认方案后继续',
      state: 'waiting_user',
      repo_id: 'repo-1',
      worktree_id: 'wt-1-work',
      max_iterations: 6,
      role_overrides: {},
      question: '需要你确认：是否保留旧的兼容路径，还是直接删掉？\n请回复后继续下一步。',
      summary: Array.from({ length: 12 }, (_, i) => `第 ${i + 1} 条进展摘要：已完成相关模块排查并整理了改动范围。`).join('\n'),
      stop_reason: '',
      last_next_prompt: '',
      iterations_used: 3,
      created_at: now,
      updated_at: now,
      iterations: Array.from({ length: 6 }, (_, i) => ({
        n: i + 1,
        task_id: `task-iter-${i + 1}`,
        prompt: `第 ${i + 1} 轮：检查并修复对应边界情况`,
        decision: i === 5 ? 'ask_user' : 'continue',
        decision_reason: `第 ${i + 1} 轮记录：自动检查结果和下一步建议。`,
        started_at: daysAgo(0.5 - i * 0.05),
        finished_at: daysAgo(0.49 - i * 0.05),
        task_final_state: i === 5 ? 'waiting_user' : 'completed',
        task_state: i === 5 ? 'waiting_user' : 'completed',
        passed: i < 5,
        round_title: `第 ${i + 1} 轮验证`,
      })),
    },
  ]
  state.tasks = Array.from({ length: 26 }, (_, i) => ({
    id: `task-old-failed-${i}`,
    state: 'failed',
    goal: `十天前失败的任务 ${i + 1}`,
    created_at: tenDaysAgo,
    updated_at: tenDaysAgo,
    metadata: { repo_id: 'repo-1', worktree_id: 'wt-1-work' },
  }))

  await page.goto('/#code')
  const list = page.locator('.work-list')
  const workspace = page.locator('.sup-workspace')
  const toggle = list.getByRole('button', { name: '以前没做完的 26 个' })
  await expect(list.locator('.work-item')).toHaveCount(1)
  await expect(toggle).toBeVisible()
  await expect(workspace).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Conveyor / feat/a' })).toBeVisible()

  for (const viewport of [{ width: 1440, height: 900 }, { width: 390, height: 844 }]) {
    await page.setViewportSize(viewport)
    const [listBox, toggleBox, wsBox, scroll] = await Promise.all([
      list.boundingBox(),
      toggle.boundingBox(),
      workspace.boundingBox(),
      list.evaluate(el => ({
        scrollHeight: el.scrollHeight,
        clientHeight: el.clientHeight,
      })),
    ])
    expect(listBox).not.toBeNull()
    expect(toggleBox).not.toBeNull()
    expect(wsBox).not.toBeNull()
    expect(scroll.scrollHeight).toBeLessThanOrEqual(scroll.clientHeight + 1)
    expect(toggleBox!.y).toBeGreaterThanOrEqual(listBox!.y - 1)
    expect(toggleBox!.y + toggleBox!.height).toBeLessThanOrEqual(listBox!.y + listBox!.height + 1)
    expect(wsBox!.height).toBeGreaterThanOrEqual(200)
  }
})

test('old row can be folded back and stays closed after a refresh', async ({ page }) => {
  await page.clock.install()
  const { state, seen } = await install(page)
  const tenDaysAgo = daysAgo(10)
  const today = daysAgo(0)
  state.jobs = [
    {
      id: 'job-current-a',
      state: 'running',
      mode: 'fix',
      channel: 'web',
      chat_id: 'session-a',
      operator_id: 'web-console',
      prompt_preview: '当前会话的改动',
      created_at: today,
      updated_at: today,
      metadata: {},
    },
    {
      id: 'job-old-b',
      state: 'failed',
      mode: 'fix',
      channel: 'web',
      chat_id: 'session-b',
      operator_id: 'web-console',
      prompt_preview: '十天前失败的改动',
      created_at: tenDaysAgo,
      updated_at: tenDaysAgo,
      metadata: {},
    },
  ]
  state.sessions = [
    {
      id: 'session-a',
      channel: 'web',
      title: '当前会话的改动',
      created_at: today,
      last_activity: today,
      latest_job: { id: 'job-current-a' },
    },
    {
      id: 'session-b',
      channel: 'web',
      title: '十天前失败的改动',
      created_at: tenDaysAgo,
      last_activity: tenDaysAgo,
      latest_job: { id: 'job-old-b' },
    },
  ]

  await page.goto('/#tasks')
  const list = page.locator('.work-list')
  const toggle = list.getByRole('button', { name: '以前没做完的 1 个' })
  const oldRow = list.getByRole('button', { name: '打开：十天前失败的改动' })

  await expect(toggle).toHaveAttribute('aria-expanded', 'false')
  await toggle.click()
  await expect(oldRow).toBeVisible()

  await oldRow.click()
  await expect(oldRow).toHaveAttribute('aria-current', 'true')

  await toggle.click()
  await expect(toggle).toHaveAttribute('aria-expanded', 'false')
  await expect(oldRow).toHaveCount(0)

  seen.length = 0
  await page.clock.fastForward(5_100)
  await expect.poll(() => seen.some(item => item.path === '/api/jobs')).toBe(true)
  await expect(toggle).toHaveAttribute('aria-expanded', 'false')
  await expect(oldRow).toHaveCount(0)
})

test('reload with the open session job in old rows expands and marks that row current', async ({ page }) => {
  const { state } = await install(page)
  const tenDaysAgo = daysAgo(10)
  const today = daysAgo(0)
  state.jobs = [
    {
      id: 'job-current-a',
      state: 'running',
      mode: 'fix',
      channel: 'web',
      chat_id: 'session-a',
      operator_id: 'web-console',
      prompt_preview: '当前会话的改动',
      created_at: today,
      updated_at: today,
      metadata: {},
    },
    {
      id: 'job-old-b',
      state: 'failed',
      mode: 'fix',
      channel: 'web',
      chat_id: 'session-b',
      operator_id: 'web-console',
      prompt_preview: '十天前失败的改动',
      created_at: tenDaysAgo,
      updated_at: tenDaysAgo,
      metadata: {},
    },
  ]
  state.sessions = [
    {
      id: 'session-a',
      channel: 'web',
      title: '当前会话的改动',
      created_at: today,
      last_activity: today,
      latest_job: { id: 'job-current-a' },
    },
    {
      id: 'session-b',
      channel: 'web',
      title: '十天前失败的改动',
      created_at: tenDaysAgo,
      last_activity: tenDaysAgo,
      latest_job: { id: 'job-old-b' },
    },
  ]

  await page.goto('/#tasks')
  const list = page.locator('.work-list')
  await list.getByRole('button', { name: '以前没做完的 1 个' }).click()
  await list.getByRole('button', { name: '打开：十天前失败的改动' }).click()
  await expect.poll(() => page.evaluate(() => sessionStorage.getItem('conveyor-selected-session'))).toBe('session-b')

  await page.reload()
  const toggle = list.getByRole('button', { name: '以前没做完的 1 个' })
  const oldRow = list.getByRole('button', { name: '打开：十天前失败的改动' })
  const currentRow = list.getByRole('button', { name: '打开：当前会话的改动' })

  await expect(toggle).toHaveAttribute('aria-expanded', 'true')
  await expect(oldRow).toBeVisible()
  await expect(oldRow).toHaveAttribute('aria-current', 'true')
  await expect(currentRow).not.toHaveAttribute('aria-current', 'true')
})
