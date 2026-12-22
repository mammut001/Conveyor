import { expect, test, type Page, type Route } from '@playwright/test'
import type {
  SupervisorCapabilities,
  SupervisorRepo,
  SupervisorTaskDetail,
} from '../src/components/SupervisorWorkspace'
import type { Goal, GoalDetail } from '../src/components/SupervisorGoals'
import type { SupervisorDiff } from '../src/components/SupervisorDiff'
import type { SupervisorChecksCandidate } from '../src/components/SupervisorChecks'

// Characterization tests pinning down today's project-page and goals-page behaviour
// before refactoring. All API calls are mocked (frontend contract evidence only).

const TOKEN = 'ux-supervisor-guard-mock-token-0001'
const DESKTOP = { width: 1440, height: 900 }
const MAIN_CHAT_SESSION = 'web:web-console:default'
const WT_CHAT_SESSION = 'web:web-console:wt-fix-console'

const CHECKS_CANDIDATES: SupervisorChecksCandidate[] = [
  {
    id: 'npm-test',
    label: '运行测试（npm test）',
    argv: ['npm', 'test', '--silent'],
    reason: 'package.json 的 scripts.test',
    available: true,
    unavailable_reason: '',
  },
  {
    id: 'npm-build',
    label: '构建项目（npm run build）',
    argv: ['npm', 'run', 'build'],
    reason: 'package.json 的 scripts.build',
    available: true,
    unavailable_reason: '',
  },
]

function createMockCapabilities(): SupervisorCapabilities {
  return {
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
}

function createRepos(extraWorktrees: SupervisorRepo['worktrees'] = []): SupervisorRepo[] {
  return [
    {
      id: 'repo-conveyor',
      name: 'Conveyor',
      path: '/srv/repos/conveyor',
      source_machine: 'dev-workstation',
      validation_source: 'none',
      worktrees: [
        {
          id: 'wt-main',
          path: '/srv/repos/conveyor',
          branch: 'main',
          head: '8352f46a9c01',
          is_main: true,
          managed: false,
          locked: false,
        },
        {
          id: 'wt-fix-console',
          path: '/srv/repos/conveyor-wt/fix-console',
          branch: 'fix/console',
          head: 'a1b2c3d4e5f6',
          is_main: false,
          managed: true,
          locked: false,
          chat_session_id: WT_CHAT_SESSION,
        },
        ...extraWorktrees,
      ],
    },
  ]
}

const NEWER_FINISHED_GOAL: GoalDetail = {
  id: 'goal-newer-finished',
  repo_id: 'repo-conveyor',
  worktree_id: 'wt-fix-console',
  title: '优化设置页布局间距',
  outcome: '优化设置页布局间距并保持手机端无溢出',
  max_iterations: 4,
  role_overrides: {},
  state: 'achieved',
  created_at: '2026-12-02T09:00:00+00:00',
  updated_at: '2026-12-02T09:30:00+00:00',
  question: '',
  summary: '设置页间距优化已完成，所有检查通过。',
  stop_reason: '评估器判断目标已达成',
  last_next_prompt: '',
  iterations_used: 1,
  iterations: [
    {
      n: 1,
      task_id: 'task-newer-1',
      prompt: '调整设置页卡片间距',
      decision: 'achieved',
      decision_reason: '验证通过',
      started_at: '2026-12-02T09:00:30+00:00',
      finished_at: '2026-12-02T09:29:00+00:00',
      task_final_state: 'completed',
      task_state: 'completed',
    },
  ],
}

const OLDER_FINISHED_GOAL: GoalDetail = {
  id: 'goal-older-finished',
  repo_id: 'repo-conveyor',
  worktree_id: 'wt-fix-console',
  title: '首页加载时间降到 1 秒以内',
  outcome: '首页加载时间降到 1 秒以内，并且所有测试通过',
  max_iterations: 5,
  role_overrides: {},
  state: 'achieved',
  created_at: '2026-12-01T09:00:00+00:00',
  updated_at: '2026-12-01T09:40:00+00:00',
  question: '',
  summary: '首页加载时间已降到 0.8 秒，所有测试通过。',
  stop_reason: '评估器判断目标已达成',
  last_next_prompt: '',
  iterations_used: 1,
  iterations: [
    {
      n: 1,
      task_id: 'task-older-1',
      prompt: '压缩首页资源并合并请求',
      decision: 'achieved',
      decision_reason: '加载时间已达标',
      started_at: '2026-12-01T09:00:30+00:00',
      finished_at: '2026-12-01T09:39:00+00:00',
      task_final_state: 'completed',
      task_state: 'completed',
    },
  ],
}

const NEWER_DIFF: SupervisorDiff = {
  goal_id: NEWER_FINISHED_GOAL.id,
  base_sha: '8352f46a9c01',
  head_sha: 'bbbbbbbbbbbb',
  files: [{ path: 'web/src/styles/settings-newer.css', status: 'M', additions: 6, deletions: 2 }],
  diff: [
    'diff --git a/web/src/styles/settings-newer.css b/web/src/styles/settings-newer.css',
    '--- a/web/src/styles/settings-newer.css',
    '+++ b/web/src/styles/settings-newer.css',
    '@@ -1,2 +1,2 @@',
    '-gap: 8px;',
    '+gap: 12px;',
  ].join('\n'),
  truncated: false,
  untracked: [],
}

const OLDER_DIFF: SupervisorDiff = {
  goal_id: OLDER_FINISHED_GOAL.id,
  base_sha: '8352f46a9c01',
  head_sha: 'aaaaaaaaaaaa',
  files: [{ path: 'web/src/home/older-loader.ts', status: 'M', additions: 14, deletions: 3 }],
  diff: [
    'diff --git a/web/src/home/older-loader.ts b/web/src/home/older-loader.ts',
    '--- a/web/src/home/older-loader.ts',
    '+++ b/web/src/home/older-loader.ts',
    '@@ -1,2 +1,2 @@',
    '-await fetchSerial()',
    '+await fetchParallel()',
  ].join('\n'),
  truncated: false,
  untracked: [],
}

async function installGuardFixture(
  page: Page,
  options: {
    goals?: GoalDetail[]
    tasks?: SupervisorTaskDetail[]
    diffsByGoal?: Record<string, SupervisorDiff>
    chatHistory?: Array<Record<string, unknown>>
    mainChatSession?: string
    extraWorktrees?: SupervisorRepo['worktrees']
  } = {},
) {
  const clone = <T,>(value: T): T => JSON.parse(JSON.stringify(value)) as T
  const goals: GoalDetail[] = (options.goals || []).map(clone)
  const tasks: SupervisorTaskDetail[] = (options.tasks || []).map(clone)
  const diffsByGoal = options.diffsByGoal || {}
  const chatHistory = options.chatHistory || []

  const goalCreateCalls: Array<Record<string, unknown>> = []
  const taskCreateCalls: Array<Record<string, unknown>> = []
  const taskDispatchCalls: Array<{ taskId: string; body: Record<string, unknown> }> = []
  const diffRequests: string[] = []

  await page.addInitScript(
    ({ token, mainSession }) => {
      sessionStorage.setItem('conveyor-token', token)
      if (mainSession) localStorage.setItem('conveyor-chat-session', mainSession)
    },
    { token: TOKEN, mainSession: options.mainChatSession || '' },
  )

  await page.route('**/api/**', async (route: Route) => {
    const request = route.request()
    const url = new URL(request.url())
    const path = decodeURIComponent(url.pathname)
    const method = request.method()
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
    const now = () => new Date().toISOString()

    if (path === '/api/system/status') {
      return json({
        uptime_seconds: 3600,
        load_average: [0.2, 0.2, 0.2],
        cpu_count: 4,
        memory: { total: 8_000_000_000, available: 4_000_000_000 },
        disk: { total: 100_000_000_000, used: 40_000_000_000, free: 60_000_000_000 },
        queue: { depth: 0, paused: false, states: { running: 0, completed: 3 } },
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
    if (path === '/api/events/stream') {
      return route.fulfill({ status: 200, headers: { 'content-type': 'text/event-stream' }, body: '' })
    }
    if (path === '/api/chat/history' && method === 'GET') {
      return json({ session_id: url.searchParams.get('session_id'), messages: chatHistory })
    }

    if (path === '/api/supervisor/capabilities' && method === 'GET') {
      return json(createMockCapabilities())
    }
    if (path === '/api/supervisor/repositories' && method === 'GET') {
      return json({ repositories: createRepos(options.extraWorktrees) })
    }
    const validationMatch = path.match(/^\/api\/supervisor\/repositories\/([^/]+)\/validation$/)
    if (validationMatch && method === 'GET') {
      return json({
        repo_id: validationMatch[1],
        candidates: CHECKS_CANDIDATES,
        selected: [],
        source: 'none',
        env_commands: [],
        effective: [],
      })
    }

    if (path === '/api/supervisor/tasks' && method === 'GET') {
      const wtId = url.searchParams.get('worktree_id') || ''
      const list = wtId
        ? tasks.filter(t => !t.metadata?.worktree_id || t.metadata.worktree_id === wtId)
        : tasks
      return json({ tasks: list, count: list.length })
    }
    if (path === '/api/supervisor/tasks' && method === 'POST') {
      const body = request.postDataJSON() as Record<string, unknown>
      taskCreateCalls.push(body)
      return json({ error: 'unexpected task creation' }, 500)
    }
    const taskDetailMatch = path.match(/^\/api\/supervisor\/tasks\/([^/]+)$/)
    if (taskDetailMatch && method === 'GET') {
      const found = tasks.find(t => t.id === taskDetailMatch[1])
      return found ? json(found) : json({ error: 'task not found' }, 404)
    }
    const taskDispatchMatch = path.match(/^\/api\/supervisor\/tasks\/([^/]+)\/dispatch$/)
    if (taskDispatchMatch && method === 'POST') {
      const taskId = taskDispatchMatch[1]
      const body = request.postDataJSON() as Record<string, unknown>
      taskDispatchCalls.push({ taskId, body })
      const found = tasks.find(t => t.id === taskId)
      if (!found) return json({ error: 'task not found' }, 404)
      found.state = 'running'
      found.stage = 'verification'
      found.updated_at = now()
      return json(found, 202)
    }

    if (path === '/api/supervisor/deployments' && method === 'GET') {
      return json({ deployments: [], count: 0 })
    }

    if (path === '/api/supervisor/goals' && method === 'GET') {
      const list: Goal[] = goals.map(g => ({ ...g, iterations_used: g.iterations.length }))
      return json({ goals: list, count: list.length })
    }
    if (path === '/api/supervisor/goals' && method === 'POST') {
      const body = request.postDataJSON() as Record<string, unknown>
      goalCreateCalls.push(body)
      const outcome = String(body.outcome || '')
      const durationMinutes = typeof body.duration_minutes === 'number' ? body.duration_minutes : null
      const deadlineAt = durationMinutes
        ? new Date(Date.now() + durationMinutes * 60_000).toISOString()
        : null
      const created: GoalDetail = {
        id: `goal-created-${goalCreateCalls.length}`,
        repo_id: String(body.repo_id || 'repo-conveyor'),
        worktree_id: String(body.worktree_id || 'wt-fix-console'),
        title: outcome.length > 40 ? `${outcome.slice(0, 40)}…` : outcome || '新目标',
        outcome,
        max_iterations: Number(body.max_iterations || 5),
        role_overrides: (body.role_overrides as Record<string, unknown>) || {},
        state: 'running',
        mode: body.mode === 'continuous' ? 'continuous' : 'outcome',
        deadline_at: deadlineAt,
        remaining_seconds: durationMinutes ? durationMinutes * 60 : null,
        created_at: now(),
        updated_at: now(),
        question: '',
        summary: '第 1 轮已派发：正在实现并自测。',
        stop_reason: '',
        last_next_prompt: '',
        iterations_used: 1,
        iterations: [
          {
            n: 1,
            task_id: 'goal-task-1',
            prompt: outcome,
            decision: '',
            decision_reason: '',
            started_at: now(),
            finished_at: '',
            task_final_state: 'running',
            task_state: 'running',
          },
        ],
      }
      goals.unshift(created)
      return json(created, 201)
    }
    const goalDetailMatch = path.match(/^\/api\/supervisor\/goals\/([^/]+)$/)
    if (goalDetailMatch && method === 'GET') {
      const found = goals.find(g => g.id === goalDetailMatch[1])
      return found ? json({ ...found, iterations_used: found.iterations.length }) : json({ error: '目标不存在' }, 404)
    }
    const goalDiffMatch = path.match(/^\/api\/supervisor\/goals\/([^/]+)\/diff$/)
    if (goalDiffMatch && method === 'GET') {
      const goalId = goalDiffMatch[1]
      diffRequests.push(goalId)
      const diff = diffsByGoal[goalId]
      return diff ? json(diff) : json({ error: 'goal not found' }, 404)
    }

    return json({ error: `unhandled ${method} ${path}` }, 404)
  })

  return {
    goals,
    goalCreateCalls,
    taskCreateCalls,
    taskDispatchCalls,
    diffRequests,
  }
}

test('guard 1: chat card with show_changes:true for the OLDER finished goal opens that goal and its diff', async ({
  page,
}) => {
  await page.setViewportSize(DESKTOP)
  const routingWorktreeId = 'wt-fix-routing'
  const routingGoals: GoalDetail[] = [
    { ...NEWER_FINISHED_GOAL, worktree_id: routingWorktreeId },
    { ...OLDER_FINISHED_GOAL, worktree_id: routingWorktreeId },
  ]
  const fixture = await installGuardFixture(page, {
    mainChatSession: MAIN_CHAT_SESSION,
    extraWorktrees: [
      {
        id: routingWorktreeId,
        path: '/srv/repos/conveyor-wt/fix-routing',
        branch: 'fix/routing',
        head: 'c2d3e4f5a6b7',
        is_main: false,
        managed: true,
        locked: false,
        chat_session_id: 'web:web-console:wt-fix-routing',
      },
    ],
    goals: routingGoals,
    diffsByGoal: {
      [NEWER_FINISHED_GOAL.id]: NEWER_DIFF,
      [OLDER_FINISHED_GOAL.id]: OLDER_DIFF,
    },
    chatHistory: [
      {
        role: 'assistant',
        text: '旧目标已完成，可以查看当时的改动。',
        kind: 'action_card',
        created_at: '2026-12-01T09:41:00+00:00',
        action_card: {
          id: 'card-older-goal-changes',
          title: '目标已结束',
          text: '首页加载时间降到 1 秒以内已完成。',
          used: false,
          outcome: '',
          buttons: [
            {
              id: 'btn-view-older-changes',
              label: '查看改动',
              action: 'open_project',
              style: 'secondary',
              payload: {
                view: 'code',
                tab: 'goals',
                repo_id: 'repo-conveyor',
                worktree_id: routingWorktreeId,
                goal_id: OLDER_FINISHED_GOAL.id,
                show_changes: true,
              },
            },
          ],
        },
      },
    ],
  })

  await page.goto('/#chat')
  await expect(page.getByText('首页加载时间降到 1 秒以内已完成。')).toBeVisible()
  await page.getByRole('button', { name: '查看改动', exact: true }).click()

  await expect(page.getByRole('heading', { name: 'Conveyor / fix/routing' })).toBeVisible()
  await expect(page.getByRole('tab', { name: '目标' })).toHaveAttribute('aria-selected', 'true')

  const card = page.getByRole('region', { name: '目标进度' })
  await expect(card).toContainText(OLDER_FINISHED_GOAL.title)
  await expect(card).toContainText(OLDER_FINISHED_GOAL.summary)
  await expect(card).not.toContainText(NEWER_FINISHED_GOAL.title)

  const changesPanel = card.locator('.sup-goal-changes-panel')
  await expect(changesPanel).toBeVisible()
  await expect(changesPanel).toContainText('older-loader.ts')
  await expect(changesPanel).not.toContainText('settings-newer.css')

  expect(fixture.diffRequests).toContain(OLDER_FINISHED_GOAL.id)
  expect(fixture.diffRequests).not.toContain(NEWER_FINISHED_GOAL.id)
})

test('guard 2: new-goal form keeps time-boxed custom 45m and continuous mode after start -> finish -> 开始新目标', async ({
  page,
}) => {
  await page.setViewportSize(DESKTOP)
  await page.clock.install()
  const fixture = await installGuardFixture(page)

  await page.goto('/#code')
  await expect(page.getByRole('heading', { name: 'Conveyor / fix/console' })).toBeVisible()
  await page.getByRole('tab', { name: '目标' }).click()

  const form = page.getByRole('region', { name: '描述你想要的结果' })
  await form.getByRole('textbox', { name: '描述你想要的结果' }).fill('持续优化首页首屏渲染和打包体积')
  await form.getByRole('radio', { name: '按时间' }).click()
  await form.getByRole('button', { name: '自定义（分钟）' }).click()
  await form.getByLabel('自定义时长（分钟）').fill('45')
  await form.getByRole('checkbox', { name: /持续改进/ }).check()

  await form.getByRole('button', { name: '开始', exact: true }).click()

  const card = page.getByRole('region', { name: '目标进度' })
  await expect(card).toBeVisible()
  await expect(card).toContainText('进行中')
  expect(fixture.goalCreateCalls).toHaveLength(1)
  expect(fixture.goalCreateCalls[0]).toMatchObject({
    duration_minutes: 45,
    mode: 'continuous',
    repo_id: 'repo-conveyor',
    worktree_id: 'wt-fix-console',
  })

  // Finish the created goal on the next poll
  fixture.goals[0].state = 'exhausted'
  fixture.goals[0].stop_reason = 'deadline'
  fixture.goals[0].summary = '时间到了：一共跑了 1 轮，其中 1 轮通过检查。'
  await page.clock.fastForward(3_200)

  await expect(card).toContainText('时间到')
  await card.getByRole('button', { name: '开始新目标' }).click()

  const reopenedForm = page.getByRole('region', { name: '描述你想要的结果' })
  await expect(reopenedForm).toBeVisible()
  await expect(reopenedForm.getByRole('radio', { name: '按时间' })).toHaveAttribute('aria-checked', 'true')
  await expect(reopenedForm.getByRole('button', { name: '自定义（分钟）' })).toHaveAttribute('aria-pressed', 'true')
  await expect(reopenedForm.getByLabel('自定义时长（分钟）')).toHaveValue('45')
  await expect(reopenedForm.getByRole('checkbox', { name: /持续改进/ })).toBeChecked()
})

test('guard 3: latest round with task_state missing shows 正在判断下一步…', async ({ page }) => {
  await page.setViewportSize(DESKTOP)
  const missingTaskGoal: GoalDetail = {
    id: 'goal-round-missing',
    repo_id: 'repo-conveyor',
    worktree_id: 'wt-fix-console',
    title: '排查缺失任务的轮次显示',
    outcome: '排查缺失任务的轮次显示并保持轮次状态诚实',
    max_iterations: 3,
    role_overrides: {},
    state: 'running',
    created_at: '2026-12-03T09:00:00+00:00',
    updated_at: '2026-12-03T09:15:00+00:00',
    question: '',
    summary: '第 2 轮的任务记录已丢失，等待评估下一步。',
    stop_reason: '',
    last_next_prompt: '',
    iterations_used: 2,
    iterations: [
      {
        n: 2,
        task_id: 'goal-task-missing-2',
        prompt: '复验修复并确认无回归',
        decision: '',
        decision_reason: '',
        started_at: '2026-12-03T09:10:00+00:00',
        finished_at: '',
        task_final_state: '',
        task_state: 'missing',
      },
      {
        n: 1,
        task_id: 'goal-task-1',
        prompt: '先修复主要报错',
        decision: 'continue',
        decision_reason: '还要复验',
        started_at: '2026-12-03T09:00:30+00:00',
        finished_at: '2026-12-03T09:09:00+00:00',
        task_final_state: 'completed',
        task_state: 'completed',
      },
    ],
  }

  await installGuardFixture(page, { goals: [missingTaskGoal] })
  await page.goto('/#code')

  const card = page.getByRole('region', { name: '目标进度' })
  await expect(card).toContainText('第 2 / 3 轮')
  const latestRound = card.locator('.sup-goal-iteration').first()
  await expect(latestRound).toContainText('第 2 轮')
  await expect(latestRound).toContainText('正在判断下一步…')
  await expect(latestRound.locator('.sup-goal-iteration-task-state')).toHaveText('missing')
  await expect(latestRound).not.toContainText('继续下一轮')
  await expect(latestRound).not.toContainText('已达成')
})

test('guard 4a: 重新准备 on a failed task fills the dispatch form and shows retry note without dispatching', async ({
  page,
}) => {
  await page.setViewportSize(DESKTOP)
  const failedTask: SupervisorTaskDetail = {
    id: 'task-failed-retry',
    goal: '修复项目页空状态文案对齐问题',
    state: 'failed',
    stage: 'verification',
    error: 'npm test exited 1',
    created_at: '2026-12-04T09:00:00+00:00',
    updated_at: '2026-12-04T09:10:00+00:00',
    metadata: {
      repo_id: 'repo-conveyor',
      worktree_id: 'wt-fix-console',
      acceptance_criteria: '桌面端与手机端文案均居中且测试通过',
    },
    handoffs: [],
    executions: [],
    acceptance: null,
    summary: '',
  }

  const fixture = await installGuardFixture(page, { tasks: [failedTask] })
  await page.goto('/#code')

  const taskCard = page.getByRole('region', { name: '当前任务进度与结果' })
  await expect(taskCard).toContainText('失败')

  await taskCard.getByRole('button', { name: '重新准备' }).click()

  const goalBox = page.getByRole('textbox', { name: '任务目标' })
  const criteriaBox = page.getByRole('textbox', { name: '验收标准' })
  await expect(goalBox).toHaveValue('修复项目页空状态文案对齐问题')
  await expect(criteriaBox).toHaveValue('桌面端与手机端文案均居中且测试通过')
  await expect(goalBox).toBeFocused()
  await expect(taskCard).toContainText('已用原来的目标和验收标准填好草稿。这只是重新准备，不会开始执行。')
  expect(fixture.taskCreateCalls).toHaveLength(0)
  expect(fixture.taskDispatchCalls).toHaveLength(0)
})

test('guard 4b: 继续跑验收 on a waiting task needing validation posts dispatch for the same task id without creating a new task', async ({
  page,
}) => {
  await page.setViewportSize(DESKTOP)
  const waitingTask: SupervisorTaskDetail = {
    id: 'task-waiting-validation-1',
    goal: '补齐仓库自动检查配置提示',
    state: 'waiting_user',
    stage: 'needs_validation',
    created_at: '2026-12-04T10:00:00+00:00',
    updated_at: '2026-12-04T10:10:00+00:00',
    metadata: {
      repo_id: 'repo-conveyor',
      worktree_id: 'wt-fix-console',
      acceptance_criteria: '自动检查全部通过',
      validation_status: 'needs_validation',
    },
    handoffs: [],
    executions: [],
    acceptance: null,
    summary: '',
  }

  const fixture = await installGuardFixture(page, { tasks: [waitingTask] })
  await page.goto('/#code')

  const taskCard = page.getByRole('region', { name: '当前任务进度与结果' })
  await expect(taskCard).toContainText('代码已改完，还缺自动验收')

  await taskCard.getByRole('button', { name: '继续跑验收' }).click()

  await expect(taskCard).toContainText('执行中')
  expect(fixture.taskCreateCalls).toHaveLength(0)
  expect(fixture.taskDispatchCalls).toHaveLength(1)
  expect(fixture.taskDispatchCalls[0].taskId).toBe('task-waiting-validation-1')
  expect(fixture.taskDispatchCalls[0].body).toMatchObject({
    acceptance_criteria: '自动检查全部通过',
  })
})

test('guard 4c: 去配置自动检查 opens and shows the 自动检查 card', async ({ page }) => {
  await page.setViewportSize(DESKTOP)
  const waitingTask: SupervisorTaskDetail = {
    id: 'task-waiting-validation-2',
    goal: '补齐仓库自动检查配置提示',
    state: 'waiting_user',
    stage: 'needs_validation',
    created_at: '2026-12-04T10:00:00+00:00',
    updated_at: '2026-12-04T10:10:00+00:00',
    metadata: {
      repo_id: 'repo-conveyor',
      worktree_id: 'wt-fix-console',
      validation_status: 'needs_validation',
    },
    handoffs: [],
    executions: [],
    acceptance: null,
    summary: '',
  }

  await installGuardFixture(page, { tasks: [waitingTask] })
  await page.goto('/#code')

  const checksCard = page.locator('#sup-auto-checks')
  await expect(checksCard).not.toHaveAttribute('open', '')

  const taskCard = page.getByRole('region', { name: '当前任务进度与结果' })
  await taskCard.getByRole('button', { name: '去配置自动检查' }).click()

  await expect(checksCard).toHaveAttribute('open', '')
  await expect(checksCard).toBeInViewport()
  await expect(checksCard).toContainText('运行测试（npm test）')
})
