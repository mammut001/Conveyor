import { expect, test, type Page, type Route } from '@playwright/test'
import type {
  SupervisorCapabilities,
  SupervisorRepo,
  SupervisorTaskDetail,
} from '../src/components/SupervisorWorkspace'
import type { GoalDetail } from '../src/components/SupervisorGoals'

// NOTE: Mocked API fixture verifying that returning to 项目 (view === 'code') does not
// replay an already-handled supervisor navigation request after SupervisorWorkspace remounts.

const TOKEN = 'ux-supervisor-nav-replay-token-0001'
const DESKTOP = { width: 1440, height: 900 }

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
    deployment: {
      configured: false,
      can_start: false,
      reason: '尚未配置生产部署运行器',
    },
    source_machine: 'dev-workstation',
  }
}

function createInitialRepos(): SupervisorRepo[] {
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
          chat_session_id: 'web:web-console:wt-fix-console',
        },
        {
          id: 'wt-no-chat',
          path: '/srv/repos/conveyor-wt/no-chat',
          branch: 'feat/no-chat-binding',
          head: '998877665544',
          is_main: false,
          managed: true,
          locked: false,
        },
      ],
    },
  ]
}

async function installMockFixture(
  page: Page,
  options: {
    repos?: SupervisorRepo[]
    goals?: GoalDetail[]
    tasks?: SupervisorTaskDetail[]
    chatMessages?: unknown[]
    savedContext?: { repoId: string; worktreeId: string }
  } = {},
) {
  const repos = options.repos || createInitialRepos()
  const goals = options.goals || []
  const tasks = options.tasks || []
  const chatMessages = options.chatMessages || []

  await page.addInitScript(
    ({ token, savedContext, chatSessionId }) => {
      sessionStorage.setItem('conveyor-token', token)
      if (savedContext && localStorage.getItem('conveyor-supervisor-context-v1') === null) {
        localStorage.setItem('conveyor-supervisor-context-v1', JSON.stringify(savedContext))
      }
      if (chatSessionId) {
        localStorage.setItem('conveyor-chat-session', chatSessionId)
      }
    },
    {
      token: TOKEN,
      savedContext: options.savedContext,
      chatSessionId: chatMessages.length > 0 ? 'web:web-console:default' : undefined,
    },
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
        queue: { depth: 0, paused: false, states: { running: 0, completed: 3 } },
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
      return json({ session_id: url.searchParams.get('session_id'), messages: chatMessages })
    }

    if (path === '/api/supervisor/capabilities' && method === 'GET') {
      return json(createMockCapabilities())
    }
    if (path === '/api/supervisor/repositories' && method === 'GET') {
      return json({ repositories: repos })
    }
    const validationMatch = path.match(/^\/api\/supervisor\/repositories\/([^/]+)\/validation$/)
    if (validationMatch && method === 'GET') {
      return json({
        repo_id: validationMatch[1],
        candidates: [],
        selected: [],
        source: 'none',
        env_commands: [],
        effective: [],
      })
    }
    if (path === '/api/supervisor/tasks' && method === 'GET') {
      const wtId = url.searchParams.get('worktree_id') || ''
      const list = wtId ? tasks.filter(t => t.metadata?.worktree_id === wtId) : tasks
      return json({ tasks: list, count: list.length })
    }
    if (path === '/api/supervisor/goals' && method === 'GET') {
      const repoId = url.searchParams.get('repo_id') || ''
      const wtId = url.searchParams.get('worktree_id') || ''
      const list = goals.filter(g => (!repoId || g.repo_id === repoId) && (!wtId || g.worktree_id === wtId))
      return json({ goals: list, count: list.length })
    }
    const goalDetailMatch = path.match(/^\/api\/supervisor\/goals\/([^/]+)$/)
    if (goalDetailMatch && method === 'GET') {
      const found = goals.find(g => g.id === goalDetailMatch[1])
      return found ? json(found) : json({ error: 'goal not found' }, 404)
    }
    if (path === '/api/supervisor/deployments' && method === 'GET') {
      return json({ deployments: [], count: 0 })
    }

    return json({ error: `unhandled ${method} ${path}` }, 404)
  })
}

test('returning to the project page does not replay the last worktree navigation request', async ({ page }) => {
  await page.setViewportSize(DESKTOP)
  const targetGoal: GoalDetail = {
    id: 'goal-wt-no-chat',
    repo_id: 'repo-conveyor',
    worktree_id: 'wt-no-chat',
    title: '给 no-chat 分支补齐测试',
    outcome: '给 no-chat 分支补齐测试并全部通过',
    max_iterations: 3,
    role_overrides: {},
    state: 'waiting_user',
    created_at: '2026-12-22T01:00:00+00:00',
    updated_at: '2026-12-22T01:05:00+00:00',
    question: '确认继续执行吗？',
    summary: '正在等待确认。',
    stop_reason: '',
    last_next_prompt: '',
    iterations_used: 1,
    iterations: [],
  }
  await installMockFixture(page, {
    goals: [targetGoal],
    savedContext: { repoId: 'repo-conveyor', worktreeId: 'wt-fix-console' },
  })

  // Start on #tasks so SupervisorWorkspace is not yet mounted when the jump request is issued.
  await page.goto('/#tasks')
  const workList = page.getByRole('region', { name: '工作' })
  await workList.getByRole('button', { name: '打开：给 no-chat 分支补齐测试' }).click()

  // The pending request must survive until repositories load and jump to worktree A (wt-no-chat).
  await expect(page.getByRole('heading', { name: 'Conveyor / feat/no-chat-binding' })).toBeVisible()
  await expect(page.getByRole('tab', { name: '目标' })).toHaveAttribute('aria-selected', 'true')

  // Pick worktree B (fix/console) by hand.
  await page.locator('.sup-worktree-item').filter({ hasText: 'fix/console' }).click()
  await expect(page.getByRole('heading', { name: 'Conveyor / fix/console' })).toBeVisible()
  await expect(page.getByRole('tab', { name: '任务与结果' })).toHaveAttribute('aria-selected', 'true')

  // Leave the project page (unmounts SupervisorWorkspace), then come back through the sidebar.
  const nav = page.getByRole('navigation', { name: '主导航' })
  await nav.getByRole('button', { name: '对话' }).click()
  await expect(page.locator('.sup-workspace')).toHaveCount(0)

  const reposLoaded = page.waitForResponse(
    res => res.url().includes('/api/supervisor/repositories') && res.status() === 200,
  )
  await nav.getByRole('button', { name: /工作/ }).click()
  await reposLoaded
  await expect(page.locator('.sup-workspace')).toBeVisible()

  // Worktree B and its tab must still be selected instead of replaying the jump to worktree A.
  await expect(page.getByRole('heading', { name: 'Conveyor / fix/console' })).toBeVisible()
  await expect(page.getByRole('tab', { name: '任务与结果' })).toHaveAttribute('aria-selected', 'true')
})

test('returning to the project page does not replay a navigation request without repoId', async ({ page }) => {
  await page.setViewportSize(DESKTOP)
  const goalWithoutRepo: GoalDetail = {
    id: 'goal-no-repo',
    repo_id: '',
    worktree_id: 'wt-fix-console',
    title: '没有绑定仓库的目标',
    outcome: '验证无 repoId 导航请求只执行一次',
    max_iterations: 3,
    role_overrides: {},
    state: 'waiting_user',
    created_at: '2026-12-22T01:00:00+00:00',
    updated_at: '2026-12-22T01:05:00+00:00',
    question: '确认继续吗？',
    summary: '等待确认。',
    stop_reason: '',
    last_next_prompt: '',
    iterations_used: 1,
    iterations: [],
  }
  await installMockFixture(page, { goals: [goalWithoutRepo] })

  await page.goto('/#tasks')
  const workList = page.getByRole('region', { name: '工作' })
  await workList.getByRole('button', { name: '打开：没有绑定仓库的目标' }).click()

  await expect(page.getByRole('heading', { name: 'Conveyor / fix/console' })).toBeVisible()
  await expect(page.getByRole('tab', { name: '目标' })).toHaveAttribute('aria-selected', 'true')

  // Switch tab back by hand, leave to 对话, then come back through the sidebar.
  await page.getByRole('tab', { name: '任务与结果' }).click()
  await expect(page.getByRole('tab', { name: '任务与结果' })).toHaveAttribute('aria-selected', 'true')

  const nav = page.getByRole('navigation', { name: '主导航' })
  await nav.getByRole('button', { name: '对话' }).click()
  await expect(page.locator('.sup-workspace')).toHaveCount(0)

  const reposLoaded = page.waitForResponse(
    res => res.url().includes('/api/supervisor/repositories') && res.status() === 200,
  )
  await nav.getByRole('button', { name: /工作/ }).click()
  await reposLoaded
  await expect(page.getByRole('heading', { name: 'Conveyor / fix/console' })).toBeVisible()

  await expect(page.getByRole('tab', { name: '任务与结果' })).toHaveAttribute('aria-selected', 'true')
})

test('returning to the project page keeps an archived project opened from a chat card', async ({ page }) => {
  await page.setViewportSize(DESKTOP)
  const archivedRepo: SupervisorRepo = {
    id: 'repo-archived',
    name: 'old-app',
    path: '/srv/repos/old-app',
    source_machine: 'dev-workstation',
    validation_source: 'none',
    archived_at: '2026-12-20T12:00:00+00:00',
    worktrees: [
      {
        id: 'wt-old-main',
        path: '/srv/repos/old-app',
        branch: 'main',
        head: '111111111111',
        is_main: true,
        managed: false,
        locked: false,
      },
      {
        id: 'wt-old-1',
        path: '/srv/repos/old-app/.worktrees/wt-1',
        branch: 'sup/wt-1',
        head: '222222222222',
        is_main: false,
        managed: true,
        locked: false,
        chat_session_id: 'web:web-console:supwt-old-1',
      },
    ],
  }
  await installMockFixture(page, {
    repos: [...createInitialRepos(), archivedRepo],
    chatMessages: [
      {
        role: 'assistant',
        text: '已创建项目 old-app。',
        kind: 'action_card',
        created_at: '2026-12-20T11:00:00+00:00',
        action_card: {
          id: 'card-old-app',
          title: '项目已创建',
          text: '已创建项目 old-app。',
          used: false,
          outcome: '',
          buttons: [
            {
              id: 'act-open-old-app',
              label: '打开项目',
              action: 'open_project',
              style: 'primary',
              payload: { view: 'code', repo_id: 'repo-archived', worktree_id: 'wt-old-1' },
            },
          ],
        },
      },
    ],
  })

  await page.goto('/#chat')
  await page.getByRole('button', { name: '打开项目', exact: true }).click()

  await expect(page.getByRole('heading', { name: 'old-app / sup/wt-1' })).toBeVisible()
  await expect(page.locator('.sup-context-archived')).toContainText('这个项目已归档')

  const nav = page.getByRole('navigation', { name: '主导航' })
  await nav.getByRole('button', { name: '对话' }).click()
  await expect(page.locator('.sup-workspace')).toHaveCount(0)

  const reposLoaded = page.waitForResponse(
    res => res.url().includes('/api/supervisor/repositories') && res.status() === 200,
  )
  await nav.getByRole('button', { name: /工作/ }).click()
  await reposLoaded
  await expect(page.locator('.sup-workspace')).toBeVisible()

  await expect(page.getByRole('heading', { name: 'old-app / sup/wt-1' })).toBeVisible()
  await expect(page.locator('.sup-context-archived')).toContainText('这个项目已归档')
})
