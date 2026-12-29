import { expect, type Page } from '@playwright/test'

const TOKEN = 'pending-list-e2e-token-not-a-real-secret-01'

type Flags = { routines: boolean; approval: boolean; supervisor: boolean }

type State = {
  flags: Flags
  failGoals: boolean
  approvals: { id: string; source: string; summary: string; created_at: string; kind: string }[]
  seen: string[]
}

function freshApprovals() {
  return [
    { id: 'ap1', source: 'chat', summary: '请确认删除旧日志', created_at: '2026-12-01T12:00:00Z', kind: 'job' },
    { id: 'ap2', source: 'job', summary: '要不要应用这次改动', created_at: '2026-12-01T08:30:00Z', kind: 'job' },
  ]
}

/** Drive the real 待处理 page against mocked copies of the four existing endpoints. */
export async function exercisePendingList(page: Page): Promise<void> {
  const state: State = {
    flags: { routines: true, approval: true, supervisor: true },
    failGoals: false,
    approvals: freshApprovals(),
    seen: [],
  }
  await page.addInitScript(token => {
    sessionStorage.setItem('conveyor-token', token)
  }, TOKEN)
  page.on('request', request => {
    state.seen.push(new URL(request.url()).pathname)
  })
  await page.route('**/api/**', async route => {
    const request = route.request()
    const path = decodeURIComponent(new URL(request.url()).pathname)
    const method = request.method()
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
    if (path === '/api/system/status') {
      return json({
        uptime_seconds: 10, load_average: [0, 0, 0], cpu_count: 1,
        memory: { total: 1, available: 1 }, disk: { total: 1, used: 0, free: 1 },
        queue: { depth: 0, paused: false, states: {} },
        channels: { telegram: { configured: false }, feishu: { configured: false } },
        nodes: [],
        features: {
          agents: false, routines: state.flags.routines, approval_inbox: state.flags.approval,
          agent_supervisor: state.flags.supervisor, long_term_memory: false, teammate: false,
        },
      })
    }
    if (path === '/api/agents') return json({ enabled: false, agents: [] })
    if (path === '/api/sessions') return json({ sessions: [] })
    if (path === '/api/jobs') return json({ jobs: [] })
    if (path === '/api/approvals' && method === 'GET') return json({ approvals: [] })
    if (path === '/api/nodes') return json({ nodes: [] })
    if (path === '/api/computer/status') return json({ armed: false, arm_remaining_seconds: 0, screenshots: [] })
    if (path === '/api/inbox') {
      return json({
        unread: 1,
        items: [
          { id: 11, routine_id: 1, routine_name: '每日巡检', status: 'ok', output: '磁盘还够用。', read_at: null, started_at: '2026-12-01T10:00:00Z', finished_at: '2026-12-01T10:00:00Z' },
          { id: 10, routine_id: 1, routine_name: '周报', status: 'ok', output: '上周没有异常。', read_at: '2026-12-01T06:30:00Z', started_at: '2026-12-01T06:00:00Z', finished_at: '2026-12-01T06:00:00Z' },
        ],
      })
    }
    if (path === '/api/approval-inbox' && method === 'GET') return json({ items: state.approvals, counts: { total: state.approvals.length } })
    const decision = /^\/api\/approval-inbox\/([^/]+)\/(approve|reject)$/.exec(path)
    if (decision && method === 'POST') {
      const id = decodeURIComponent(decision[1])
      state.approvals = state.approvals.filter(item => item.id !== id)
      return json({ ok: true, status: decision[2] === 'approve' ? 'accepted' : 'rejected' })
    }
    if (path === '/api/supervisor/goals') {
      if (state.failGoals) return json({ error: 'database is locked' }, 500)
      return json({
        goals: [{
          id: 'goal-1', state: 'waiting_user', title: '修好登录页', question: '改完了，要不要继续？',
          updated_at: '2026-12-01T11:00:00Z', repo_id: 'repo-1',
        }],
      })
    }
    if (path === '/api/browser/approvals') {
      return json({
        kill_switch: false,
        approvals: [
          { id: 'br-pending', host: 'example.com', path: '/login', status: 'pending', approval_id: 'ap-web', requested_at: '2026-12-01T09:00:00Z' },
          { id: 'br-grant', host: 'kyfw.12306.cn', path: '/otn/', kind: 'path', granted_at: '2026-12-01T05:00:00Z', expires_at: '2026-12-02T05:00:00Z' },
        ],
      })
    }
    return json({})
  })

  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto('/#pending')
  const openList = page.getByRole('list', { name: '待处理' })
  await expect(openList.locator('li')).toHaveCount(5)
  await expect(openList.locator('li').nth(0)).toHaveAttribute('data-source', 'approval')
  await expect(openList.locator('li').nth(1)).toHaveAttribute('data-source', 'goal')
  await expect(openList.locator('li').nth(2)).toHaveAttribute('data-source', 'inbox')
  await expect(openList.locator('li').nth(3)).toHaveAttribute('data-source', 'browser')
  await expect(openList.locator('li').nth(4)).toHaveAttribute('data-source', 'approval')
  await expect(openList.locator('li').nth(0)).toContainText('请确认删除旧日志')
  await expect(openList.locator('li').nth(1)).toContainText('修好登录页')
  await expect(openList.locator('li').nth(2)).toContainText('每日巡检')
  await expect(openList.locator('li').nth(3)).toContainText('example.com')
  await expect(page.locator('.shell-subnav')).toHaveCount(0)
  await expect(page.locator('.stream-header h1')).toHaveText('待处理')
  const badge = page.getByRole('navigation', { name: '主导航' }).getByRole('button', { name: /^待处理/ }).locator('.shell-nav-badge')
  await expect(badge).toHaveText('5')
  await expect(badge).toHaveAttribute('aria-label', '收件箱 1，审批 2，有 1 个目标在等你回复，网站授权 1')
  const history = page.locator('details.pending-history')
  await expect(history).not.toHaveJSProperty('open', true)
  await expect(history.locator('> summary')).toHaveText('历史（2）')

  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  const primary = openList.locator('.pending-button-primary')
  await expect(primary).toHaveCount(5)
  for (const box of await primary.evaluateAll(nodes => nodes.map(node => {
    const rect = node.getBoundingClientRect()
    return { width: rect.width, height: rect.height }
  }))) {
    expect(box.width).toBeGreaterThanOrEqual(40)
    expect(box.height).toBeGreaterThanOrEqual(40)
  }

  await openList.locator('#pwa-review-ap1').getByRole('button', { name: '批准', exact: true }).click()
  await expect(openList.locator('li')).toHaveCount(4)
  const phoneBadge = page.getByRole('navigation', { name: '底部导航' }).getByRole('button', { name: /^待处理/ }).locator('.mobile-badge-pill')
  await expect(phoneBadge).toHaveText('4')
  await history.locator('> summary').click()
  await expect(page.locator('#pwa-review-ap1')).toContainText('已批准')
  await expect(page.locator('#pwa-review-ap1')).toHaveAttribute('data-open', 'false')

  await page.setViewportSize({ width: 1440, height: 900 })
  state.failGoals = true
  state.approvals = state.approvals.filter(item => item.id !== 'ap1')
  await page.reload()
  const alert = page.locator('.pending-alert')
  await expect(alert.locator('p')).toHaveText('目标没加载出来，其他的还在。')
  await alert.getByText('技术细节', { exact: true }).click()
  await expect(alert.locator('pre')).toContainText('database is locked')
  await expect(openList.locator('li')).toHaveCount(3)
  await expect(openList).toContainText('每日巡检')
  await expect(openList).toContainText('example.com')
  await expect(openList).toContainText('要不要应用这次改动')
  await expect(openList).not.toContainText('修好登录页')

  state.flags = { routines: false, approval: false, supervisor: false }
  state.failGoals = false
  state.seen.length = 0
  await page.goto('/#pending')
  await expect.poll(() => state.seen.includes('/api/browser/approvals')).toBe(true)
  expect(state.seen).not.toContain('/api/inbox')
  expect(state.seen).not.toContain('/api/approval-inbox')
  expect(state.seen).not.toContain('/api/supervisor/goals')
  await expect(openList.locator('[data-source="inbox"]')).toHaveCount(0)
  await expect(openList.locator('[data-source="approval"]')).toHaveCount(0)
  await expect(openList.locator('[data-source="goal"]')).toHaveCount(0)
  await expect(openList.locator('[data-source="browser"]')).toHaveCount(1)

  state.flags = { routines: true, approval: true, supervisor: true }
  state.approvals = freshApprovals()
  await page.goto('/#inbox')
  await expect(page).toHaveURL(/#inbox$/)
  await expect(page.locator('.stream-header h1')).toHaveText('待处理')
  await expect(page.locator('#pending-inbox-11')).toHaveClass(/is-located/)
  await page.goto('/#approvals')
  await expect(page).toHaveURL(/#approvals$/)
  await expect(page.locator('#pwa-review-ap1')).toHaveClass(/is-located/)
  await page.goto('/?approval=ap2#approvals')
  await expect(page).toHaveURL(/\?approval=ap2#approvals$/)
  await expect(page.locator('#pwa-review-ap2')).toHaveClass(/is-located/)
  await expect(page.locator('#pwa-review-ap1')).not.toHaveClass(/is-located/)
}
