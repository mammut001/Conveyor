import { expect, test, type Page, type Route } from '@playwright/test'
import type { SupervisorCapabilities, SupervisorRepo } from '../src/components/SupervisorWorkspace'
import { mergeRepositories } from '../src/supervisor/mergeRepositories'

// Switching a worktree must not refetch bootstrap data. The task list for the new worktree is
// loaded once and capabilities stay put; the repository list is re-read once, because its
// badges (可以开始 / 执行中 · 已锁定) would otherwise stay stale on the worktree just left.

const TOKEN = 'ux-supervisor-switch-requests-token-0001'
const DESKTOP = { width: 1440, height: 900 }
const REPO_ID = 'repo-conveyor'
const FIRST_WORKTREE_ID = 'wt-fix-console'
const SECOND_WORKTREE_ID = 'wt-no-chat'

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
      id: REPO_ID,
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
          id: FIRST_WORKTREE_ID,
          path: '/srv/repos/conveyor-wt/fix-console',
          branch: 'fix/console',
          head: 'a1b2c3d4e5f6',
          is_main: false,
          managed: true,
          locked: false,
          chat_session_id: 'web:web-console:wt-fix-console',
        },
        {
          id: SECOND_WORKTREE_ID,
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

test('mergeRepositories keeps an unchanged repo and lets field changes through', () => {
  const [repo] = createRepos()
  const worktree = repo.worktrees[1]
  const previous: SupervisorRepo = {
    ...repo,
    validation_source: 'none',
    worktrees: [{ ...worktree, locked: false, active_task_id: '', missing: false }],
  }
  const prev = [previous]
  const same = JSON.parse(JSON.stringify(previous)) as SupervisorRepo
  const unchanged = mergeRepositories(prev, [same])
  expect(unchanged).toBe(prev)
  expect(unchanged[0]).toBe(previous)

  const changed: SupervisorRepo = {
    ...same,
    validation_source: 'repo',
    worktrees: [{ ...same.worktrees[0], locked: true, active_task_id: 'task-1', missing: true }],
  }
  const updated = mergeRepositories(prev, [changed])
  expect(updated).not.toBe(prev)
  expect(updated[0]).toBe(changed)
  expect(updated[0].validation_source).toBe('repo')
  expect(updated[0].worktrees[0].locked).toBe(true)
  expect(updated[0].worktrees[0].active_task_id).toBe('task-1')
  expect(updated[0].worktrees[0].missing).toBe(true)
  const order = [changed, previous]
  const reordered = mergeRepositories(order, [previous, changed])
  expect(reordered[0]).toBe(previous)
  expect(reordered[1]).toBe(changed)
  expect(reordered).not.toBe(order)
})

async function installMock(page: Page, seen: { armed: boolean; capabilities: number; repositories: number; tasks: string[] }) {
  await page.addInitScript(token => {
    sessionStorage.setItem('conveyor-token', token)
    localStorage.setItem('conveyor-supervisor-context-v1', JSON.stringify({
      repoId: 'repo-conveyor',
      worktreeId: 'wt-fix-console',
    }))
  }, TOKEN)

  await page.route('**/api/**', async (route: Route) => {
    const request = route.request()
    const url = new URL(request.url())
    const path = decodeURIComponent(url.pathname)
    const method = request.method()
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })

    if (seen.armed && method === 'GET' && path === '/api/supervisor/capabilities') seen.capabilities += 1
    if (
      seen.armed
      && method === 'GET'
      && path === '/api/supervisor/repositories'
      && url.searchParams.get('include_archived') === '1'
    ) {
      seen.repositories += 1
    }
    if (seen.armed && method === 'GET' && path === '/api/supervisor/tasks' && url.searchParams.get('repo_id') && url.searchParams.get('worktree_id')) {
      seen.tasks.push(`${url.pathname}${url.search}`)
    }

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
      return json({ repo_id: REPO_ID, candidates: [], selected: [], source: 'none', env_commands: [], effective: [] })
    }
    return json({ error: `unhandled ${method} ${path}` }, 404)
  })
}

test('switching worktree refetches the repository list once but not capabilities', async ({ page }) => {
  test.setTimeout(30_000)
  await page.setViewportSize(DESKTOP)
  const seen = { armed: false, capabilities: 0, repositories: 0, tasks: [] as string[] }
  await installMock(page, seen)

  const firstTasks = page.waitForResponse(response => {
    const url = new URL(response.url())
    return response.request().method() === 'GET'
      && url.pathname === '/api/supervisor/tasks'
      && url.searchParams.get('repo_id') === REPO_ID
      && url.searchParams.get('worktree_id') === FIRST_WORKTREE_ID
  })
  await page.goto('/#code')
  await firstTasks
  await expect(page.getByRole('heading', { name: 'Conveyor / fix/console' })).toBeVisible()

  seen.armed = true
  await page.locator('.sup-worktree-item').filter({ hasText: 'feat/no-chat-binding' }).click()
  await expect(page.getByRole('heading', { name: 'Conveyor / feat/no-chat-binding' })).toBeVisible()
  // The task poll is 4s. This window is long enough to catch a second immediate load.
  await page.waitForTimeout(1_500)

  expect(seen.capabilities).toBe(0)
  expect(seen.repositories).toBe(1)
  expect(seen.tasks).toHaveLength(1)
  const taskUrl = new URL(seen.tasks[0], 'http://127.0.0.1')
  expect(taskUrl.pathname).toBe('/api/supervisor/tasks')
  expect(taskUrl.searchParams.get('repo_id')).toBe(REPO_ID)
  expect(taskUrl.searchParams.get('worktree_id')).toBe(SECOND_WORKTREE_ID)
})
