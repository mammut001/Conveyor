import { expect, test, type Page, type Route } from '@playwright/test'
import type { SupervisorCapabilities, SupervisorRepo } from '../src/components/SupervisorWorkspace'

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
