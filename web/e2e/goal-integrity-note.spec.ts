import { expect, test, type Page, type Route } from '@playwright/test'
import type {
  SupervisorCapabilities,
  SupervisorRepo,
} from '../src/components/SupervisorWorkspace'
import type { GoalDetail } from '../src/components/SupervisorGoals'

const TOKEN = 'ux-goal-integrity-note-mock-token-0001'
const DESKTOP = { width: 1440, height: 900 }
const PHONE = { width: 390, height: 844 }

const WARNING_LINE = '检查脚本被改动：scripts/check.sh'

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
      ],
    },
  ]
}

function achievedGoal(integrityWarnings: string[] | undefined): GoalDetail {
  return {
    id: 'goal-mock-integrity-1',
    repo_id: 'repo-conveyor',
    worktree_id: 'wt-fix-console',
    title: '修复金额计算的舍入问题',
    outcome: '修复金额计算的舍入问题，并通过全部测试',
    max_iterations: 3,
    role_overrides: {},
    state: 'achieved',
    created_at: '2026-12-01T09:00:00+00:00',
    updated_at: '2026-12-01T09:30:00+00:00',
    question: '',
    summary: '第 1 轮已达成目标。',
    stop_reason: '评估器判断目标已达成',
    last_next_prompt: '',
    iterations_used: 1,
    ...(integrityWarnings === undefined ? {} : { integrity_warnings: integrityWarnings }),
    iterations: [
      {
        n: 1,
        task_id: 'goal-task-1',
        prompt: '修复金额计算的舍入问题，并通过全部测试',
        decision: 'achieved',
        decision_reason: '已达成',
        started_at: '2026-12-01T09:00:30+00:00',
        finished_at: '2026-12-01T09:29:00+00:00',
        task_final_state: 'completed',
        task_state: 'completed',
      },
    ],
  }
}

async function installIntegrityMockFixture(page: Page, goal: GoalDetail) {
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
    if (path === '/api/chat/history' && method === 'GET') {
      return json({ session_id: url.searchParams.get('session_id'), messages: [] })
    }

    if (path === '/api/supervisor/capabilities' && method === 'GET') {
      return json(createMockCapabilities())
    }
    if (path === '/api/supervisor/repositories' && method === 'GET') {
      return json({ repositories: createInitialRepos() })
    }
    if (path === '/api/supervisor/tasks' && method === 'GET') {
      return json({ tasks: [], count: 0 })
    }
    if (path === '/api/supervisor/deployments' && method === 'GET') {
      return json({ deployments: [], count: 0 })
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
    if (path === '/api/supervisor/goals' && method === 'GET') {
      return json({ goals: [{ ...goal, iterations_used: goal.iterations.length }], count: 1 })
    }
    const goalDetailMatch = path.match(/^\/api\/supervisor\/goals\/([^/]+)$/)
    if (goalDetailMatch && method === 'GET') {
      if (goalDetailMatch[1] !== goal.id) return json({ error: '目标不存在' }, 404)
      return json({ ...goal, iterations_used: goal.iterations.length }, 200)
    }

    return json({ error: `unhandled ${method} ${path}` }, 404)
  })
}

test('achieved goal with integrity_warnings shows the 请复核 note above 合并到主分支', async ({ page }) => {
  await page.setViewportSize(DESKTOP)
  await installIntegrityMockFixture(page, achievedGoal([WARNING_LINE]))
  await page.goto('/#code')
  await page.getByRole('tab', { name: '目标' }).click()

  const card = page.getByRole('region', { name: '目标进度' })
  await expect(card).toContainText('已达成')

  const note = card.getByRole('note')
  await expect(note).toContainText('请复核：这个目标改动了验证相关文件')
  await expect(note).toContainText('检查结果可能不可靠。合并前先点「查看改动」看一下这些文件改了什么。')
  await expect(note.locator('li')).toHaveCount(1)
  await expect(note.locator('li')).toHaveText(WARNING_LINE)

  const mergeButton = card.getByRole('button', { name: '合并到主分支…' })
  await expect(mergeButton).toBeVisible()
  const noteBox = await note.boundingBox()
  const mergeBox = await mergeButton.boundingBox()
  expect(noteBox).not.toBeNull()
  expect(mergeBox).not.toBeNull()
  expect(noteBox!.y + noteBox!.height).toBeLessThanOrEqual(mergeBox!.y)
})

test('achieved goal with empty integrity_warnings shows no note', async ({ page }) => {
  await page.setViewportSize(DESKTOP)
  await installIntegrityMockFixture(page, achievedGoal([]))
  await page.goto('/#code')
  await page.getByRole('tab', { name: '目标' }).click()

  const card = page.getByRole('region', { name: '目标进度' })
  await expect(card).toContainText('已达成')
  await expect(card.getByRole('button', { name: '合并到主分支…' })).toBeVisible()
  await expect(card.getByRole('note')).toHaveCount(0)
  await expect(card).not.toContainText('请复核')
})

test('integrity note fits inside a 390px phone viewport', async ({ page }) => {
  await page.setViewportSize(PHONE)
  await installIntegrityMockFixture(
    page,
    achievedGoal(['已有测试被修改：tests/test_money.py_with_a_very_long_file_name_that_must_wrap_cleanly.py']),
  )
  await page.goto('/#code')
  await page.getByRole('tab', { name: '目标' }).click()

  const card = page.getByRole('region', { name: '目标进度' })
  const note = card.getByRole('note')
  await expect(note).toBeVisible()
  const overflow = await page.evaluate(() => ({
    scroll: document.documentElement.scrollWidth,
    client: document.documentElement.clientWidth,
  }))
  expect(overflow.scroll).toBeLessThanOrEqual(overflow.client)
})
