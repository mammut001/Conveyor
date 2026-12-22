import { expect, test, type Page, type Route } from '@playwright/test'
import type {
  SupervisorCapabilities,
  SupervisorRepo,
  SupervisorTask,
  SupervisorTaskDetail,
} from '../src/components/SupervisorWorkspace'

// NOTE: Mocked API test for frontend polling / selection / error-banner behaviour.

const TOKEN = 'ux-supervisor-task-poll-token-0001'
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
  deployment: {
    configured: false,
    can_start: false,
    reason: '尚未配置生产部署运行器',
  },
  source_machine: 'dev-workstation',
}

const REPOS: SupervisorRepo[] = [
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
    ],
  },
]

const NEW_TASK_ID = 'sup-task-newest'
const OLD_TASK_ID = 'sup-task-older'

const NEW_TASK_SUMMARY: SupervisorTask = {
  id: NEW_TASK_ID,
  goal: '最新完成的任务：补充日志提示',
  repo_path: '/srv/repos/conveyor',
  worktree_path: '/srv/repos/conveyor-wt/fix-console',
  branch: 'fix/console',
  state: 'completed',
  stage: 'completed',
  repair_round: 0,
  max_repair_rounds: 2,
  created_at: '2026-12-20T10:00:00Z',
  updated_at: '2026-12-20T10:05:00Z',
  metadata: { repo_id: 'repo-conveyor', worktree_id: 'wt-fix-console' },
}

const OLD_TASK_SUMMARY: SupervisorTask = {
  id: OLD_TASK_ID,
  goal: '更早完成的任务：修复列表排序',
  repo_path: '/srv/repos/conveyor',
  worktree_path: '/srv/repos/conveyor-wt/fix-console',
  branch: 'fix/console',
  state: 'completed',
  stage: 'completed',
  repair_round: 1,
  max_repair_rounds: 2,
  created_at: '2026-12-19T09:00:00Z',
  updated_at: '2026-12-19T09:10:00Z',
  metadata: { repo_id: 'repo-conveyor', worktree_id: 'wt-fix-console' },
}

const NEW_TASK_DETAIL: SupervisorTaskDetail = {
  ...NEW_TASK_SUMMARY,
  handoffs: [],
  executions: [],
  acceptance: { passed: true, summary: '最新任务详情：日志提示验收通过' },
  summary: 'newest task raw summary',
}

const OLD_TASK_DETAIL: SupervisorTaskDetail = {
  ...OLD_TASK_SUMMARY,
  handoffs: [],
  executions: [],
  acceptance: { passed: true, summary: '旧任务详情：列表排序验收通过' },
  summary: 'older task raw summary',
}

async function openRunHistory(page: Page) {
  const bar = page.locator('.sup-run-history-bar')
  if ((await bar.getAttribute('aria-expanded')) !== 'true') await bar.click()
  await expect(bar).toHaveAttribute('aria-expanded', 'true')
}

test('older task selection and details survive task-list polling and a failed 500 poll', async ({ page }) => {
  test.setTimeout(30_000)
  await page.setViewportSize(DESKTOP)

  const listSummaries = [NEW_TASK_SUMMARY, OLD_TASK_SUMMARY]
  const detailsById: Record<string, SupervisorTaskDetail> = {
    [NEW_TASK_ID]: NEW_TASK_DETAIL,
    [OLD_TASK_ID]: OLD_TASK_DETAIL,
  }

  let wtTaskPollCount = 0
  let failNextWtPoll = false
  let detailRequestedAfterFailure = false
  const detailRequests: string[] = []
  let pollErrorReturned = false

  await page.addInitScript(token => {
    sessionStorage.setItem('conveyor-token', token)
  }, TOKEN)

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
        queue: { depth: 0, paused: false, states: { running: 0, completed: 2 } },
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
    if (path === '/api/supervisor/repositories' && method === 'GET') return json({ repositories: REPOS })
    if (path === '/api/supervisor/goals' && method === 'GET') return json({ goals: [] })
    if (/^\/api\/supervisor\/repositories\/[^/]+\/validation$/.test(path) && method === 'GET') {
      return json({ repo_id: 'repo-conveyor', candidates: [], selected: [], source: 'none', env_commands: [], effective: [] })
    }

    if (path === '/api/supervisor/tasks' && method === 'GET') {
      const wtId = url.searchParams.get('worktree_id') || ''
      if (wtId === 'wt-fix-console') {
        wtTaskPollCount += 1
        if (failNextWtPoll) {
          failNextWtPoll = false
          pollErrorReturned = true
          return json({ error: '数据库暂时不可用' }, 500)
        }
      }
      return json({ tasks: listSummaries, count: listSummaries.length })
    }

    const taskDetailMatch = path.match(/^\/api\/supervisor\/tasks\/([^/]+)$/)
    if (taskDetailMatch && method === 'GET') {
      const taskId = taskDetailMatch[1]
      detailRequests.push(taskId)
      if (pollErrorReturned && !detailRequestedAfterFailure) {
        detailRequestedAfterFailure = true
      }
      const found = detailsById[taskId]
      return found ? json(found) : json({ error: 'task not found' }, 404)
    }

    const taskDiffMatch = path.match(/^\/api\/supervisor\/tasks\/([^/]+)\/diff$/)
    if (taskDiffMatch && method === 'GET') {
      return json({
        task_id: taskDiffMatch[1],
        base_sha: '8352f46a9c01',
        head_sha: 'a1b2c3d4e5f6',
        files: [],
        diff: '',
        truncated: false,
        untracked: [],
      })
    }

    if (path === '/api/supervisor/deployments' && method === 'GET') {
      return json({ deployments: [], count: 0 })
    }

    return json({ error: `unhandled ${method} ${path}` }, 404)
  })

  await page.goto('/#code')
  await expect(page.getByRole('heading', { name: 'Conveyor / fix/console' })).toBeVisible()
  await expect(page.getByText(NEW_TASK_DETAIL.acceptance!.summary!)).toBeVisible()

  // Pick the OLDER task from 运行记录.
  await openRunHistory(page)
  const oldTaskRow = page.locator('.sup-run-row-button', { hasText: OLD_TASK_ID })
  await oldTaskRow.click()
  await expect(oldTaskRow).toHaveAttribute('aria-pressed', 'true')
  await expect(page.getByText(OLD_TASK_DETAIL.acceptance!.summary!)).toBeVisible()

  // Wait for at least one further worktree task-list poll AND its follow-up detail request.
  const pollsAfterSelect = wtTaskPollCount
  const detailCountAfterSelect = detailRequests.length
  await expect.poll(() => wtTaskPollCount, { timeout: 10_000 }).toBeGreaterThan(pollsAfterSelect)
  await expect.poll(() => detailRequests.length, { timeout: 5_000 }).toBeGreaterThan(detailCountAfterSelect)

  // Older task and its details must still be shown; the poll must not have fetched the newest task.
  expect(detailRequests[detailRequests.length - 1]).toBe(OLD_TASK_ID)
  await expect(oldTaskRow).toHaveAttribute('aria-pressed', 'true')
  await expect(page.getByText(OLD_TASK_DETAIL.acceptance!.summary!)).toBeVisible()

  // Fail one task-list poll with HTTP 500; error banner must appear while keeping selection & details.
  failNextWtPoll = true
  const pollsBeforeError = wtTaskPollCount
  await expect.poll(() => wtTaskPollCount, { timeout: 10_000 }).toBeGreaterThan(pollsBeforeError)
  const errorBanner = page.locator('.sup-banner.sup-banner--error[role="alert"]', {
    hasText: '读取这个工作目录的任务失败：数据库暂时不可用',
  })
  await expect(errorBanner).toBeVisible()
  await expect(oldTaskRow).toHaveAttribute('aria-pressed', 'true')
  await expect(page.getByText(OLD_TASK_DETAIL.acceptance!.summary!)).toBeVisible()

  // Wait for the next successful poll and its follow-up detail fetch.
  const pollsAfterError = wtTaskPollCount
  await expect.poll(() => wtTaskPollCount, { timeout: 10_000 }).toBeGreaterThan(pollsAfterError)
  await expect.poll(() => detailRequestedAfterFailure, { timeout: 5_000 }).toBe(true)

  // Banner disappears; older task is still selected with its details visible.
  await expect(errorBanner).toHaveCount(0)
  await expect(oldTaskRow).toHaveAttribute('aria-pressed', 'true')
  await expect(page.getByText(OLD_TASK_DETAIL.acceptance!.summary!)).toBeVisible()
})
