import { expect, test, type Page, type Route } from '@playwright/test'

// 待处理: 批准 must show what it will submit (a browser form preview, or a draft's Send),
// and a push link must scroll to its row once instead of on every poll.

const TOKEN = 'pending-preview-e2e-token'

type Posted = { path: string; body: Record<string, unknown> }

const screenshot = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=='

function g3Preview() {
  return {
    url: 'https://example.com/form',
    target: 'https://example.com/apply',
    method: 'POST',
    fields: [['name', '张三'], ['id_card', '****'], ['note', '第一行\n第二行']],
    screenshot_sha256: 'x',
  }
}

function approval(id: string, extra: Record<string, unknown> = {}) {
  return {
    id,
    kind: 'tool',
    source: 'chat',
    tool_name: 'email.send',
    summary: '发送邮件',
    danger: 'write',
    arg: 'someone@example.com | 报告 | 正文',
    editable: true,
    draft: null,
    created_at: '2026-12-01T12:00:00Z',
    session_id: 'chat:session-7',
    ...extra,
  }
}

function systemStatus() {
  return {
    uptime_seconds: 10,
    load_average: [0, 0, 0],
    cpu_count: 1,
    memory: { total: 1, available: 1 },
    disk: { total: 1, used: 0, free: 1 },
    queue: { depth: 0, paused: false, states: {} },
    channels: { telegram: { configured: false }, feishu: { configured: false } },
    nodes: [],
    features: {
      agents: false, routines: true, approval_inbox: true, agent_supervisor: false,
      long_term_memory: false, teammate: false, webhooks: false,
    },
  }
}

async function install(
  page: Page,
  items: Record<string, unknown>[],
  extra?: { inbox?: Record<string, unknown>[] },
) {
  const posted: Posted[] = []
  let polls = 0
  await page.addInitScript(token => {
    localStorage.setItem('conveyor-token', token)
  }, TOKEN)
  await page.route('**/api/**', async (route: Route) => {
    const request = route.request()
    const path = decodeURIComponent(new URL(request.url()).pathname)
    const method = request.method()
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
    if (path === '/api/system/status') return json(systemStatus())
    if (path === '/api/events/stream') {
      return route.fulfill({ status: 200, headers: { 'content-type': 'text/event-stream' }, body: '' })
    }
    if (path === '/api/agents') return json({ enabled: false, agents: [] })
    if (path === '/api/sessions') return json({ sessions: [] })
    if (path === '/api/jobs') return json({ jobs: [] })
    if (path === '/api/approvals') return json({ approvals: [] })
    if (path === '/api/nodes') return json({ nodes: [] })
    if (path === '/api/computer/status') {
      return json({ armed: false, arm_remaining_seconds: 0, screenshots: [] })
    }
    if (path === '/api/workers') return json({ enabled: false, workers: [], active: null })
    if (path === '/api/chat/history') return json({ messages: [] })
    if (path === '/api/inbox' && method === 'GET') return json({ unread: 0, items: extra?.inbox || [] })
    if (path === '/api/supervisor/goals') return json({ goals: [] })
    if (path === '/api/browser/approvals') return json({ kill_switch: false, approvals: [] })
    if (path === '/api/approval-inbox' && method === 'GET') {
      polls += 1
      return json({ items, counts: { total: items.length } })
    }
    if (method === 'POST') {
      posted.push({ path, body: JSON.parse(request.postData() || '{}') })
      return json({ ok: true, status: 'accepted' })
    }
    return json({})
  })
  return { posted, polls: () => polls }
}

test('批准 shows the browser form it will submit, exactly as the server sent it', async ({ page }) => {
  const { posted } = await install(page, [
    approval('g3-1', {
      tool_name: 'browser.g3_dispatch',
      summary: 'G3 fresh human confirmation — POST https://example.com/apply',
      g3_preview: g3Preview(),
      g3_hash: 'hash-abc-123',
      g3_screenshot: screenshot,
    }),
    approval('g3-nopreview', {
      tool_name: 'browser.g3_dispatch',
      summary: 'G3 preview unavailable — do not approve',
    }),
  ])
  await page.goto('/#pending')

  const row = page.locator('#pwa-review-g3-1')
  await expect(row).toContainText('POST')
  await expect(row).toContainText('https://example.com/apply')
  await expect(row).toContainText('https://example.com/form')
  await expect(row.locator('.pending-fields')).toContainText('name')
  await expect(row.locator('.pending-fields')).toContainText('张三')
  // Masked by the server, so masked on screen.
  await expect(row.locator('.pending-fields')).toContainText('id_card')
  await expect(row.locator('.pending-fields')).toContainText('****')
  await expect(row.locator('.pending-fields dd').nth(2)).toHaveText('第一行\n第二行')
  await expect(row).toContainText('hash-abc-123')
  await expect(row.getByRole('img', { name: '批准前截取的页面截图' })).toHaveAttribute('src', screenshot)

  const approve = row.getByRole('button', { name: '批准', exact: true })
  await expect(approve).toBeEnabled()
  await approve.click()
  await expect.poll(() => posted.map(item => item.path)).toContain('/api/approval-inbox/g3-1/approve')
  const sent = posted.find(item => item.path === '/api/approval-inbox/g3-1/approve')
  expect(sent?.body.expected_hash).toBe('hash-abc-123')
  expect(sent?.body.expected_arg).toBe('someone@example.com | 报告 | 正文')

  // No preview: nothing to approve against, so the button is off and says why.
  const missing = page.locator('#pwa-review-g3-nopreview')
  await expect(missing.locator('.pending-blocked')).toHaveText('预览数据缺失，不能批准；请拒绝后重新准备。')
  await expect(missing.getByRole('button', { name: '批准', exact: true })).toBeDisabled()
})

test('a draft card sends and denies through the draft endpoint, and other approvals keep a 查看详情 fold', async ({ page }) => {
  const { posted } = await install(page, [
    approval('draft-1', {
      summary: 'Outbound draft · human Send required',
      tool_name: 'email.send',
      draft: { to: 'boss@example.com', subject: '周报', body: '本周没有异常。' },
      draft_hash: 'draft-hash-1',
      draft_card: true,
      arg: '[outbound draft]',
      expires_at: '2026-12-31T00:00:00Z',
    }),
    approval('plain-1', {
      summary: '要不要应用这次改动', kind: 'job', source: 'job',
      action: 'apply', job_id: 'job-9', tool_name: undefined, arg: undefined, draft: undefined, editable: false,
    }),
  ])
  await page.goto('/#pending')

  const draft = page.locator('#pwa-review-draft-1')
  await expect(draft.getByLabel('收件人')).toHaveValue('boss@example.com')
  await expect(draft.getByLabel('正文')).toHaveValue('本周没有异常。')
  await expect(draft.getByRole('button', { name: '批准', exact: true })).toHaveCount(0)
  await expect(draft.getByRole('button', { name: '拒绝', exact: true })).toHaveCount(0)

  await draft.getByRole('button', { name: '发送', exact: true }).click()
  await expect.poll(() => posted.map(item => item.path)).toContain('/api/approval-inbox/draft-1/draft')
  const sent = posted.find(item => item.path === '/api/approval-inbox/draft-1/draft')
  expect(sent?.body.expected_hash).toBe('draft-hash-1')
  expect(sent?.body.decision).toBe('send')
  expect(posted.some(item => item.path === '/api/approval-inbox/draft-1/approve')).toBe(false)

  // Other approvals keep the one-line row, and what the API said is one click away.
  const plain = page.locator('#pwa-review-plain-1')
  await expect(plain.getByRole('button', { name: '批准', exact: true })).toBeEnabled()
  await plain.getByText('查看详情', { exact: true }).click()
  await expect(plain.locator('.pending-detail')).toContainText('job-9')
  await expect(plain.locator('.pending-detail')).toContainText('应用改动')
})

test('a push link scrolls to its row once; polling does not drag the owner back', async ({ page }) => {
  test.setTimeout(45_000)
  const many = Array.from({ length: 30 }, (_, index) =>
    approval(`ap-${index}`, { summary: `第 ${index} 条审批`, created_at: `2026-12-01T${String(index % 24).padStart(2, '0')}:00:00Z` }))
  const { polls } = await install(page, many)
  await page.clock.install()
  await page.goto('/?approval=ap-29#approvals')

  const linked = page.locator('#pwa-review-ap-29')
  await expect(linked).toHaveClass(/is-located/)

  const last = page.locator('#pwa-review-ap-0')
  await last.evaluate(node => node.scrollIntoView({ block: 'center' }))
  const before = await last.evaluate(node => node.getBoundingClientRect().top)
  const linkedBefore = await linked.evaluate(node => node.getBoundingClientRect().top)
  expect(before).toBeGreaterThan(-200)
  expect(linkedBefore).toBeLessThan(-400)

  const pollsBefore = polls()
  await page.clock.fastForward(16_000)
  await expect.poll(() => polls()).toBeGreaterThan(pollsBefore)

  const after = await last.evaluate(node => node.getBoundingClientRect().top)
  expect(Math.abs(after - before)).toBeLessThan(4)

  // A new hash is a new target: the next render scrolls again, once.
  await page.evaluate(() => {
    window.history.pushState(window.history.state, '', '/?approval=ap-2#approvals')
    window.dispatchEvent(new HashChangeEvent('hashchange'))
  })
  const pollsNow = polls()
  await page.clock.fastForward(16_000)
  await expect.poll(() => polls()).toBeGreaterThan(pollsNow)
  const second = page.locator('#pwa-review-ap-2')
  await expect(second).toHaveClass(/is-located/)
  expect(await second.evaluate(node => node.getBoundingClientRect().top)).toBeGreaterThan(-200)

  const secondTop = await second.evaluate(node => node.getBoundingClientRect().top)
  const pollsLater = polls()
  await page.clock.fastForward(16_000)
  await expect.poll(() => polls()).toBeGreaterThan(pollsLater)
  expect(Math.abs(await second.evaluate(node => node.getBoundingClientRect().top) - secondTop)).toBeLessThan(4)
})

test('a link to a history row opens 历史 once, and closing it stays closed', async ({ page }) => {
  test.setTimeout(45_000)
  const { polls } = await install(page, [], {
    inbox: [
      { id: 21, routine_id: 1, routine_name: '周报', status: 'ok', output: '上周没有异常。', read_at: '2026-12-01T06:30:00Z', started_at: '2026-12-01T06:00:00Z', finished_at: '2026-12-01T06:00:00Z' },
    ],
  })
  await page.clock.install()
  await page.goto('/#inbox')

  const history = page.locator('details.pending-history')
  await expect(history).toHaveJSProperty('open', true)
  await expect(page.locator('#pending-inbox-21')).toHaveClass(/is-located/)

  await history.locator('> summary').click()
  await expect(history).not.toHaveJSProperty('open', true)
  const pollsBefore = polls()
  await page.clock.fastForward(16_000)
  await expect.poll(() => polls()).toBeGreaterThan(pollsBefore)
  await expect(history).not.toHaveJSProperty('open', true)
})
