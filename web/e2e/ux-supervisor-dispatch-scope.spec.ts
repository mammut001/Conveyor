import { expect, test, type Page, type Route } from '@playwright/test'
import type { SupervisorCapabilities, SupervisorRepo, SupervisorTask } from '../src/components/SupervisorWorkspace'
import { taskStateLocksWorktree } from '../src/supervisor/taskState'

// NOTE: Mocked API fixture. 派发未完成 / 正在派发 belong to the worktree the request was sent
// for: switching to another worktree while A's POST is still in flight must not show A's error
// or the disabled form there, and coming back to A must show them again.

const TOKEN = 'ux-supervisor-dispatch-scope-token-0001'
const DESKTOP = { width: 1440, height: 900 }

const CAPABILITIES: SupervisorCapabilities = {
  enabled: true,
  coordinator: { executor: 'stepfun', model: 'step-2-16k' },
  roles: {
    analyst: { executor: 'claude', model: 'claude-3-7-sonnet', available: true },
    implementer: { executor: 'antigravity', model: null, available: true },
    reviewer: { executor: 'codex', model: 'o3-mini', available: true },
  },
  executors: [
    { name: 'claude', label: 'Claude Code', available: true },
    { name: 'antigravity', label: 'Antigravity', available: true },
    { name: 'codex', label: 'Codex CLI', available: true },
  ],
  deployment: { configured: false, can_start: false, reason: '尚未配置生产部署运行器' },
  source_machine: 'dev-workstation',
}

function createRepos(): SupervisorRepo[] {
  return [
    {
      id: 'repo-conveyor',
      name: 'Conveyor',
      path: '/srv/repos/conveyor',
      source_machine: 'dev-workstation',
      validation_source: 'none',
      worktrees: [
        {
          id: 'wt-a',
          path: '/srv/repos/conveyor-wt/a',
          branch: 'feat/worktree-a',
          head: 'a1b2c3d4e5f6',
          is_main: false,
          managed: true,
          locked: false,
          chat_session_id: 'web:web-console:wt-a',
        },
        {
          id: 'wt-b',
          path: '/srv/repos/conveyor-wt/b',
          branch: 'feat/worktree-b',
          head: '998877665544',
          is_main: false,
          managed: true,
          locked: false,
          chat_session_id: 'web:web-console:wt-b',
        },
      ],
    },
  ]
}

async function installMockFixture(page: Page) {
  // The dispatch POST is held open until the test releases it, so the switch happens mid-request.
  let heldCreate: Route | null = null

  await page.addInitScript(
    ({ token, savedContext }) => {
      sessionStorage.setItem('conveyor-token', token)
      localStorage.setItem('conveyor-supervisor-context-v1', JSON.stringify(savedContext))
    },
    { token: TOKEN, savedContext: { repoId: 'repo-conveyor', worktreeId: 'wt-a' } },
  )

  await page.route('**/api/**', async (route: Route) => {
    const request = route.request()
    const url = new URL(request.url())
    const path = decodeURIComponent(url.pathname)
    const method = request.method()
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })

    if (path === '/api/system/status') {
      return json({
        uptime_seconds: 3600,
        load_average: [0.2, 0.2, 0.2],
        cpu_count: 4,
        memory: { total: 8_000_000_000, available: 4_000_000_000 },
        disk: { total: 100_000_000_000, used: 40_000_000_000, free: 60_000_000_000 },
        queue: { depth: 0, paused: false, states: { running: 0, completed: 0 } },
        channels: { telegram: { configured: true }, feishu: { configured: false } },
        nodes: [],
        features: {
          agents: true,
          long_term_memory: true,
          routines: true,
          teammate: true,
          agent_supervisor: true,
        },
      })
    }
    if (path === '/api/agents') return json({ enabled: false, agents: [] })
    if (path === '/api/sessions') return json({ sessions: [] })
    if (path === '/api/jobs') return json({ jobs: [] })
    if (path === '/api/approvals') return json({ approvals: [] })
    if (path === '/api/nodes') return json({ nodes: [] })
    if (path === '/api/computer/status') return json({ armed: false, arm_remaining_seconds: 0, screenshots: [] })
    if (path === '/api/inbox') return json({ unread: 0, items: [] })
    if (path === '/api/takeover/status') return json({ available: false })
    if (path === '/api/screen/status') return json({ enabled: false, available: false })
    if (path === '/api/chat/history' && method === 'GET') {
      return json({ session_id: url.searchParams.get('session_id'), messages: [] })
    }

    if (path === '/api/supervisor/capabilities' && method === 'GET') return json(CAPABILITIES)
    if (path === '/api/supervisor/repositories' && method === 'GET') return json({ repositories: createRepos() })
    if (path === '/api/supervisor/goals' && method === 'GET') return json({ goals: [] })
    if (path === '/api/supervisor/tasks' && method === 'GET') return json({ tasks: [], count: 0 })
    if (path === '/api/supervisor/deployments' && method === 'GET') return json({ deployments: [] })
    if (/^\/api\/supervisor\/repositories\/[^/]+\/validation$/.test(path) && method === 'GET') {
      return json({ repo_id: 'repo-conveyor', candidates: [], selected: [], source: 'none', env_commands: [], effective: [] })
    }

    if (path === '/api/supervisor/tasks' && method === 'POST') {
      heldCreate = route
      return
    }

    return json({ error: `unhandled ${method} ${path}` }, 404)
  })

  return {
    failHeldCreate() {
      const route = heldCreate
      heldCreate = null
      if (!route) throw new Error('no dispatch request is in flight')
      return route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: JSON.stringify({ error: '构建队列繁忙，请稍后重试派发' }),
      })
    },
  }
}

test('派发未完成 and 正在派发 stay on the worktree the request was sent for', async ({ page }) => {
  test.setTimeout(30_000)
  await page.setViewportSize(DESKTOP)
  const fixture = await installMockFixture(page)

  await page.goto('/#code')
  await expect(page.getByRole('heading', { name: 'Conveyor / feat/worktree-a' })).toBeVisible()

  const goalBox = page.getByRole('textbox', { name: '任务目标' })
  const startButton = page.getByRole('button', { name: '开始执行' })

  // Give B its own draft, so its 开始执行 is enabled for a reason other than A's request.
  await page.locator('.sup-worktree-item').filter({ hasText: 'feat/worktree-b' }).click()
  await expect(page.getByRole('heading', { name: 'Conveyor / feat/worktree-b' })).toBeVisible()
  await goalBox.fill('工作目录 B 的目标')

  await page.locator('.sup-worktree-item').filter({ hasText: 'feat/worktree-a' }).click()
  await expect(page.getByRole('heading', { name: 'Conveyor / feat/worktree-a' })).toBeVisible()
  await goalBox.fill('工作目录 A 的目标')
  await startButton.click()
  await expect(page.getByRole('button', { name: '正在派发…' })).toBeDisabled()

  // Switch to B while A's POST is still open: B's form must be usable, with no trace of A's request.
  await page.locator('.sup-worktree-item').filter({ hasText: 'feat/worktree-b' }).click()
  await expect(page.getByRole('heading', { name: 'Conveyor / feat/worktree-b' })).toBeVisible()
  await expect(page.getByRole('button', { name: '正在派发…' })).toHaveCount(0)
  await expect(startButton).toBeEnabled()
  await expect(page.getByText('派发未完成')).toHaveCount(0)

  // A's request fails while B is selected.
  await fixture.failHeldCreate()

  // A keeps the error…
  await page.locator('.sup-worktree-item').filter({ hasText: 'feat/worktree-a' }).click()
  await expect(page.getByRole('heading', { name: 'Conveyor / feat/worktree-a' })).toBeVisible()
  await expect(page.getByText('派发未完成')).toBeVisible()
  await expect(page.getByText('构建队列繁忙，请稍后重试派发')).toBeVisible()
  await expect(page.getByRole('button', { name: '重试派发' })).toBeEnabled()

  // …and B still shows neither the error nor a disabled form.
  await page.locator('.sup-worktree-item').filter({ hasText: 'feat/worktree-b' }).click()
  await expect(page.getByRole('heading', { name: 'Conveyor / feat/worktree-b' })).toBeVisible()
  await expect(page.getByText('派发未完成')).toHaveCount(0)
  await expect(startButton).toBeEnabled()
  await expect(goalBox).toHaveValue('工作目录 B 的目标')
})

// ---------------------------------------------------------------------------
// Sidebar badges and the load of the worktree the owner switches to. Two repos, so a list
// refresh for A cannot rebuild B's repo object and mask a wrongly aborted B load.
// ---------------------------------------------------------------------------

type Gate = { promise: Promise<void>; release: () => void }

function makeGate(): Gate {
  let release = () => {}
  const promise = new Promise<void>(resolve => {
    release = resolve
  })
  return { promise, release }
}

/** A request the test holds open: `arrived` resolves when it reaches the server. */
type Hold = { key: string; used: boolean; arrived: Gate; gate: Gate }

function makeHold(key: string): Hold {
  return { key, used: false, arrived: makeGate(), gate: makeGate() }
}

type LiveFixture = {
  tasksByWt: Record<string, SupervisorTask[]>
  holdTasksFor: (worktreeId: string) => void
  waitForHeldTasks: () => Promise<void>
  releaseHeldTasks: () => void
  holdDispatchFor: (taskId: string) => void
  waitForHeldDispatch: () => Promise<void>
  releaseHeldDispatch: () => void
  holdCancelFor: (taskId: string) => void
  waitForHeldCancel: () => Promise<void>
  releaseHeldCancel: () => void
  holdNextRepositories: () => void
  waitForHeldRepositories: () => Promise<void>
  releaseHeldRepositories: () => void
  repositoryRequests: () => number
  cancelCalls: string[]
}

const LIVE_REPOS: SupervisorRepo[] = [
  {
    id: 'repo-a',
    name: 'Conveyor',
    path: '/srv/repos/conveyor',
    source_machine: 'dev-workstation',
    validation_source: 'none',
    worktrees: [
      {
        id: 'wt-a',
        path: '/srv/repos/conveyor-wt/a',
        branch: 'feat/worktree-a',
        head: 'a1b2c3d4e5f6',
        is_main: false,
        managed: true,
        locked: false,
        chat_session_id: 'web:web-console:wt-a',
      },
    ],
  },
  {
    id: 'repo-b',
    name: 'Ops',
    path: '/srv/repos/ops',
    source_machine: 'dev-workstation',
    validation_source: 'none',
    worktrees: [
      {
        id: 'wt-b',
        path: '/srv/repos/ops-wt/b',
        branch: 'feat/worktree-b',
        head: '998877665544',
        is_main: false,
        managed: true,
        locked: false,
        chat_session_id: 'web:web-console:wt-b',
      },
    ],
  },
]

const WORKTREE_REPO: Record<string, string> = { 'wt-a': 'repo-a', 'wt-b': 'repo-b' }

function liveTask(id: string, worktreeId: string, state: string): SupervisorTask {
  const repoId = WORKTREE_REPO[worktreeId]
  const repo = LIVE_REPOS.find(r => r.id === repoId)!
  return {
    id,
    goal: `${worktreeId} 的目标`,
    repo_path: repo.path,
    worktree_path: repo.worktrees[0].path,
    branch: repo.worktrees[0].branch,
    state,
    stage: 'implementation',
    repair_round: 0,
    max_repair_rounds: 2,
    metadata: { repo_id: repoId, worktree_id: worktreeId },
  }
}

/** Lock flags follow the tasks, the way the server derives them from the active task. */
function lockedLiveRepos(
  tasksByWt: Record<string, SupervisorTask[]>,
  extraWorktreesByRepo: Record<string, SupervisorRepo['worktrees']> = {},
): SupervisorRepo[] {
  return LIVE_REPOS.map(repo => ({
    ...repo,
    worktrees: [...repo.worktrees, ...(extraWorktreesByRepo[repo.id] || [])].map(wt => {
      const locking = (tasksByWt[wt.id] || []).find(t => taskStateLocksWorktree(t.state))
      return {
        ...wt,
        locked: Boolean(locking),
        active_task_id: locking?.id || '',
        active_task_state: locking?.state || null,
      }
    }),
  }))
}

async function installLiveFixture(page: Page): Promise<LiveFixture> {
  const tasksByWt: Record<string, SupervisorTask[]> = { 'wt-a': [], 'wt-b': [] }
  const extraWorktreesByRepo: Record<string, SupervisorRepo['worktrees']> = {}
  let heldTasks: Hold | null = null
  let heldDispatch: Hold | null = null
  let heldCancel: Hold | null = null
  let heldRepos: Hold | null = null
  let repositoryRequests = 0
  const cancelCalls: string[] = []

  await page.addInitScript(
    ({ token, savedContext }) => {
      sessionStorage.setItem('conveyor-token', token)
      localStorage.setItem('conveyor-supervisor-context-v1', JSON.stringify(savedContext))
    },
    { token: TOKEN, savedContext: { repoId: 'repo-a', worktreeId: 'wt-a' } },
  )

  await page.route('**/api/**', async (route: Route) => {
    const request = route.request()
    const url = new URL(request.url())
    const path = decodeURIComponent(url.pathname)
    const method = request.method()
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })

    if (path === '/api/system/status') {
      return json({
        uptime_seconds: 3600,
        load_average: [0.2, 0.2, 0.2],
        cpu_count: 4,
        memory: { total: 8_000_000_000, available: 4_000_000_000 },
        disk: { total: 100_000_000_000, used: 40_000_000_000, free: 60_000_000_000 },
        queue: { depth: 0, paused: false, states: { running: 0, completed: 0 } },
        channels: { telegram: { configured: true }, feishu: { configured: false } },
        nodes: [],
        features: { agents: true, long_term_memory: true, routines: true, teammate: true, agent_supervisor: true },
      })
    }
    if (path === '/api/agents') return json({ enabled: false, agents: [] })
    if (path === '/api/sessions') return json({ sessions: [] })
    if (path === '/api/jobs') return json({ jobs: [] })
    if (path === '/api/approvals') return json({ approvals: [] })
    if (path === '/api/nodes') return json({ nodes: [] })
    if (path === '/api/computer/status') return json({ armed: false, arm_remaining_seconds: 0, screenshots: [] })
    if (path === '/api/inbox') return json({ unread: 0, items: [] })
    if (path === '/api/takeover/status') return json({ available: false })
    if (path === '/api/screen/status') return json({ enabled: false, available: false })
    if (path === '/api/chat/history' && method === 'GET') {
      return json({ session_id: url.searchParams.get('session_id'), messages: [] })
    }

    if (path === '/api/supervisor/capabilities' && method === 'GET') return json(CAPABILITIES)
    if (path === '/api/supervisor/repositories' && method === 'GET') {
      repositoryRequests += 1
      const seq = repositoryRequests
      const snapshot = lockedLiveRepos(tasksByWt, extraWorktreesByRepo)
      const hold = heldRepos
      if (hold && !hold.used) {
        hold.used = true
        hold.arrived.release()
        await hold.gate.promise
      }
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        headers: { 'x-repo-seq': String(seq) },
        body: JSON.stringify({ repositories: snapshot }),
      })
    }
    const createWtMatch = path.match(/^\/api\/supervisor\/repositories\/([^/]+)\/worktrees$/)
    if (createWtMatch && method === 'POST') {
      const repoId = createWtMatch[1]
      const body = (request.postDataJSON() || {}) as { branch?: string }
      const branch = String(body.branch || 'feat/new-wt')
      const wtId = `wt-created-${(extraWorktreesByRepo[repoId]?.length || 0) + 1}`
      const createdWt = {
        id: wtId,
        path: `/srv/repos/${repoId}-wt/${wtId}`,
        branch,
        head: 'deadbeef0001',
        is_main: false,
        managed: true,
        locked: false,
        chat_session_id: `web:web-console:${wtId}`,
      }
      extraWorktreesByRepo[repoId] = [...(extraWorktreesByRepo[repoId] || []), createdWt]
      tasksByWt[wtId] = []
      return json(createdWt, 201)
    }
    if (path === '/api/supervisor/goals' && method === 'GET') return json({ goals: [] })
    if (path === '/api/supervisor/deployments' && method === 'GET') return json({ deployments: [] })
    if (/^\/api\/supervisor\/repositories\/[^/]+\/validation$/.test(path) && method === 'GET') {
      return json({ repo_id: 'repo-a', candidates: [], selected: [], source: 'none', env_commands: [], effective: [] })
    }

    if (path === '/api/supervisor/tasks' && method === 'GET') {
      const wtId = url.searchParams.get('worktree_id') || ''
      const hold = heldTasks
      if (hold && !hold.used && hold.key === wtId) {
        hold.used = true
        hold.arrived.release()
        await hold.gate.promise
      }
      const tasks = tasksByWt[wtId] || []
      return json({ tasks, count: tasks.length })
    }

    if (path === '/api/supervisor/tasks' && method === 'POST') {
      const body = request.postDataJSON() as { worktree_id?: string }
      const wtId = String(body.worktree_id || 'wt-a')
      const created = liveTask(`task-${wtId}-1`, wtId, 'created')
      tasksByWt[wtId] = [created, ...(tasksByWt[wtId] || [])]
      return json(created, 201)
    }

    const actionMatch = path.match(/^\/api\/supervisor\/tasks\/([^/]+)\/(dispatch|cancel)$/)
    if (actionMatch && method === 'POST') {
      const [, taskId, action] = actionMatch
      const task = Object.values(tasksByWt).flat().find(t => t.id === taskId)
      if (!task) return json({ error: 'task not found' }, 404)
      if (action === 'cancel') cancelCalls.push(taskId)
      const hold = action === 'dispatch' ? heldDispatch : heldCancel
      if (hold && !hold.used && hold.key === taskId) {
        hold.used = true
        hold.arrived.release()
        await hold.gate.promise
      }
      task.state = action === 'dispatch' ? 'running' : 'cancelled'
      return json(task, action === 'dispatch' ? 202 : 200)
    }

    return json({ error: `unhandled ${method} ${path}` }, 404)
  })

  return {
    tasksByWt,
    holdTasksFor(worktreeId: string) {
      heldTasks = makeHold(worktreeId)
    },
    waitForHeldTasks: () => heldTasks?.arrived.promise ?? Promise.resolve(),
    releaseHeldTasks() {
      heldTasks?.gate.release()
    },
    holdDispatchFor(taskId: string) {
      heldDispatch = makeHold(taskId)
    },
    waitForHeldDispatch: () => heldDispatch?.arrived.promise ?? Promise.resolve(),
    releaseHeldDispatch() {
      heldDispatch?.gate.release()
    },
    holdCancelFor(taskId: string) {
      heldCancel = makeHold(taskId)
    },
    waitForHeldCancel: () => heldCancel?.arrived.promise ?? Promise.resolve(),
    releaseHeldCancel() {
      heldCancel?.gate.release()
    },
    holdNextRepositories() {
      heldRepos = makeHold('repositories')
    },
    waitForHeldRepositories: () => heldRepos?.arrived.promise ?? Promise.resolve(),
    releaseHeldRepositories() {
      heldRepos?.gate.release()
    },
    repositoryRequests: () => repositoryRequests,
    cancelCalls,
  }
}

test('a task started on A leaves A locked in the list after switching to B, and 可以开始 once it finishes', async ({ page }) => {
  test.setTimeout(30_000)
  await page.setViewportSize(DESKTOP)
  const fixture = await installLiveFixture(page)
  await page.goto('/#code')
  await expect(page.getByRole('heading', { name: 'Conveyor / feat/worktree-a' })).toBeVisible()

  const badgeOf = (branch: string) =>
    page.locator('.sup-worktree-item').filter({ hasText: branch }).locator('.sup-wt-badge')
  await expect(badgeOf('feat/worktree-a')).toHaveText('可以开始')

  const requestsBeforeStart = fixture.repositoryRequests()
  await page.getByRole('textbox', { name: '任务目标' }).fill('工作目录 A 的目标')
  await page.getByRole('button', { name: '开始执行' }).click()
  await expect(page.getByRole('region', { name: '当前任务进度与结果' })).toContainText('执行中')
  // A successful start re-reads the list itself, not only when the owner switches away.
  await expect.poll(() => fixture.repositoryRequests()).toBeGreaterThan(requestsBeforeStart)

  await page.locator('.sup-worktree-item').filter({ hasText: 'feat/worktree-b' }).click()
  await expect(page.getByRole('heading', { name: 'Ops / feat/worktree-b' })).toBeVisible()
  await expect(badgeOf('feat/worktree-a')).toHaveText('执行中 · 已锁定')

  // The reverse: A finishes while B is selected, and A must not keep claiming it is locked.
  fixture.tasksByWt['wt-a'][0].state = 'completed'
  await page.locator('.sup-worktree-item').filter({ hasText: 'feat/worktree-a' }).click()
  await expect(page.getByRole('heading', { name: 'Conveyor / feat/worktree-a' })).toBeVisible()
  await expect(badgeOf('feat/worktree-a')).toHaveText('可以开始')
})

test('a start that succeeds on A while B is loading leaves B showing its task', async ({ page }) => {
  test.setTimeout(30_000)
  await page.setViewportSize(DESKTOP)
  const fixture = await installLiveFixture(page)
  fixture.tasksByWt['wt-b'] = [liveTask('task-wt-b-1', 'wt-b', 'running')]
  await page.goto('/#code')
  await expect(page.getByRole('heading', { name: 'Conveyor / feat/worktree-a' })).toBeVisible()

  // Hold A's dispatch and B's first task load, so A's handler runs while B is still loading.
  fixture.holdDispatchFor('task-wt-a-1')
  await page.getByRole('textbox', { name: '任务目标' }).fill('工作目录 A 的目标')
  await page.getByRole('button', { name: '开始执行' }).click()
  await fixture.waitForHeldDispatch()

  fixture.holdTasksFor('wt-b')
  await page.locator('.sup-worktree-item').filter({ hasText: 'feat/worktree-b' }).click()
  await expect(page.getByRole('heading', { name: 'Ops / feat/worktree-b' })).toBeVisible()
  await fixture.waitForHeldTasks()

  // A's dispatch succeeds now. Its own follow-up load must not abort B's pending one.
  fixture.releaseHeldDispatch()
  await expect.poll(() => fixture.tasksByWt['wt-a'][0].state).toBe('running')
  fixture.releaseHeldTasks()

  await expect(page.getByRole('region', { name: '当前任务进度与结果' })).toContainText('执行中', { timeout: 1_500 })
  await expect(page.getByText('当前工作目录已锁定（任务执行中）')).toBeVisible({ timeout: 1_500 })
})

test('取消任务 on B still sends its request while A’s cancel is pending', async ({ page }) => {
  test.setTimeout(30_000)
  await page.setViewportSize(DESKTOP)
  const fixture = await installLiveFixture(page)
  fixture.tasksByWt['wt-a'] = [liveTask('task-wt-a-1', 'wt-a', 'running')]
  fixture.tasksByWt['wt-b'] = [liveTask('task-wt-b-1', 'wt-b', 'running')]
  await page.goto('/#code')
  await expect(page.getByRole('heading', { name: 'Conveyor / feat/worktree-a' })).toBeVisible()

  const activeCard = page.getByRole('region', { name: '当前任务进度与结果' })
  fixture.holdCancelFor('task-wt-a-1')
  await activeCard.getByRole('button', { name: '取消任务' }).click()
  await expect(activeCard.getByRole('button', { name: '正在请求取消…' })).toBeDisabled()
  await fixture.waitForHeldCancel()

  // A's request is still open; B's own 取消任务 must not be swallowed by it.
  await page.locator('.sup-worktree-item').filter({ hasText: 'feat/worktree-b' }).click()
  await expect(page.getByRole('heading', { name: 'Ops / feat/worktree-b' })).toBeVisible()
  await activeCard.getByRole('button', { name: '取消任务' }).click()
  await expect.poll(() => fixture.cancelCalls).toContain('task-wt-b-1')

  fixture.releaseHeldCancel()
})

test('an older repository list arriving after creating a worktree keeps it selected and coalesces the follow-up refresh', async ({ page }) => {
  test.setTimeout(30_000)
  await page.setViewportSize(DESKTOP)
  const fixture = await installLiveFixture(page)
  await page.goto('/#code')
  await expect(page.getByRole('heading', { name: 'Conveyor / feat/worktree-a' })).toBeVisible()

  // Start refresh 1 while switching to B; its snapshot predates the new worktree.
  fixture.holdNextRepositories()
  await page.locator('.sup-worktree-item').filter({ hasText: 'feat/worktree-b' }).click()
  await fixture.waitForHeldRepositories()
  const refresh1Seq = String(fixture.repositoryRequests())
  const staleRefresh = page.waitForResponse(res =>
    res.request().method() === 'GET'
    && new URL(res.url()).pathname === '/api/supervisor/repositories'
    && res.headers()['x-repo-seq'] === refresh1Seq,
  )

  // Create a new worktree on repo-a while refresh 1 is still open.
  const requestsAtRefresh1 = fixture.repositoryRequests()
  const freshRefresh = page.waitForResponse(res =>
    res.request().method() === 'GET'
    && new URL(res.url()).pathname === '/api/supervisor/repositories'
    && res.headers()['x-repo-seq'] === String(requestsAtRefresh1 + 1),
  )
  await page.locator('.sup-repo-node').filter({ hasText: 'Conveyor' }).getByRole('button', { name: '+ 新建工作目录' }).click()
  await page.getByLabel('分支名称（可选）').fill('feat/new-wt')
  await page.getByRole('button', { name: '创建工作目录' }).click()
  await expect(page.getByRole('heading', { name: 'Conveyor / feat/new-wt' })).toBeVisible()
  await freshRefresh

  // Refresh 1 resolves late without feat/new-wt; it must be ignored.
  fixture.releaseHeldRepositories()
  await (await staleRefresh).finished()
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))))

  await expect(page.getByRole('heading', { name: 'Conveyor / feat/new-wt' })).toBeVisible()
  await expect(page.locator('.sup-worktree-item').filter({ hasText: 'feat/new-wt' })).toBeVisible()
  // selectWorktreeContext and handleCreateWorktree should share one post-create refresh.
  expect(fixture.repositoryRequests()).toBe(requestsAtRefresh1 + 1)
})

test('an older repository list arriving after starting a task leaves the badge locked', async ({ page }) => {
  test.setTimeout(30_000)
  await page.setViewportSize(DESKTOP)
  const fixture = await installLiveFixture(page)
  await page.goto('/#code')
  await expect(page.getByRole('heading', { name: 'Conveyor / feat/worktree-a' })).toBeVisible()

  const badgeOf = (branch: string) =>
    page.locator('.sup-worktree-item').filter({ hasText: branch }).locator('.sup-wt-badge')
  await expect(badgeOf('feat/worktree-a')).toHaveText('可以开始')

  // Hold refresh 1 (snapshot has wt-a unlocked) while switching away and back.
  fixture.holdNextRepositories()
  await page.locator('.sup-worktree-item').filter({ hasText: 'feat/worktree-b' }).click()
  await fixture.waitForHeldRepositories()
  const requestsAtRefresh1 = fixture.repositoryRequests()
  const staleRefresh = page.waitForResponse(res =>
    res.request().method() === 'GET'
    && new URL(res.url()).pathname === '/api/supervisor/repositories'
    && res.headers()['x-repo-seq'] === String(requestsAtRefresh1),
  )
  await page.locator('.sup-worktree-item').filter({ hasText: 'feat/worktree-a' }).click()
  await expect(page.getByRole('heading', { name: 'Conveyor / feat/worktree-a' })).toBeVisible()

  // Start a task on A while refresh 1 is still open; dispatch must start a fresh refresh.
  const freshRefresh = page.waitForResponse(res =>
    res.request().method() === 'GET'
    && new URL(res.url()).pathname === '/api/supervisor/repositories'
    && res.headers()['x-repo-seq'] === String(requestsAtRefresh1 + 1),
  )
  await page.getByRole('textbox', { name: '任务目标' }).fill('工作目录 A 的目标')
  await page.getByRole('button', { name: '开始执行' }).click()
  await freshRefresh
  expect(fixture.repositoryRequests()).toBe(requestsAtRefresh1 + 1)
  await expect(badgeOf('feat/worktree-a')).toHaveText('执行中 · 已锁定')

  // Refresh 1 resolves late with wt-a still unlocked; it must not revert the badge.
  fixture.releaseHeldRepositories()
  await (await staleRefresh).finished()
  await page.evaluate(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))))

  await expect(badgeOf('feat/worktree-a')).toHaveText('执行中 · 已锁定')
})
