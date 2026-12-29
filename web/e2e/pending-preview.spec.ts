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
  extra?: {
    inbox?: Record<string, unknown>[]
    draftStatus?: string
    onPost?: (path: string, body: Record<string, unknown>, route: Route) => Promise<boolean> | boolean
    getItems?: () => Record<string, unknown>[]
  },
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
      const current = extra?.getItems ? extra.getItems() : items
      return json({ items: current, counts: { total: current.length } })
    }
    if (method === 'POST') {
      const body = JSON.parse(request.postData() || '{}')
      posted.push({ path, body })
      if (extra?.onPost && await extra.onPost(path, body, route)) return
      const fallbackStatus = path.endsWith('/draft') ? 'sent' : path.endsWith('/reject') ? 'rejected' : 'accepted'
      return json({ ok: true, status: extra?.draftStatus || fallbackStatus })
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
  await expect(row.locator('.pending-hash')).toHaveCSS('color', 'rgb(100, 107, 120)')
  await expect(row.locator('.pending-hash')).toHaveCSS('font-size', '12px')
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
  const blocked = missing.locator('.pending-blocked')
  await expect(blocked).toHaveText('预览数据缺失，不能批准；请拒绝后重新准备。')
  await expect(blocked).toHaveCSS('color', 'rgb(180, 35, 24)')
  await expect(blocked).toHaveCSS('font-size', '13px')
  await expect(blocked).toHaveCSS('margin-top', '6px')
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

test('an uncertain send keeps its warning on the card and is not filed as 已处理', async ({ page }) => {
  let items = [
    approval('other', { tool_name: 'calendar.create', summary: '建一个日程' }),
    approval('draft-uncertain', {
      summary: 'Outbound draft · human Send required',
      tool_name: 'email.send',
      draft: { to: 'boss@example.com', subject: '周报', body: '本周没有异常。' },
      draft_hash: 'draft-hash-2',
      draft_card: true,
      arg: '[outbound draft]',
      expires_at: '2026-12-31T00:00:00Z',
    }),
  ]
  const { posted } = await install(page, items, { draftStatus: 'needs_reconciliation', getItems: () => items })
  await page.goto('/#pending')

  const row = page.locator('#pwa-review-draft-uncertain')
  await row.getByRole('button', { name: '发送', exact: true }).click()

  // The warning must be readable, so the card stays on an open row instead of moving to 历史.
  await expect(row.getByRole('alert')).toContainText('无法确认是否已经发出')
  await expect(row).toHaveAttribute('data-open', 'true')
  await expect(page.getByRole('list', { name: '历史' })).toHaveCount(0)
  // Nothing may be sent twice while the outcome is unknown.
  await expect(row.getByRole('button', { name: '发送', exact: true })).toBeDisabled()
  expect(posted.filter(item => item.path === '/api/approval-inbox/draft-uncertain/draft')).toHaveLength(1)

  // Once the server no longer lists the draft, 历史 says that somebody has to look.
  items = []
  await page.locator('#pwa-review-other').getByRole('button', { name: '拒绝', exact: true }).click()
  await expect(row).toHaveAttribute('data-open', 'false')
  await page.locator('details.pending-history > summary').click()
  await expect(row.locator('.pending-outcome')).toHaveText('结果不确定，请到对方那里核对，不要重试')
  await expect(row.getByRole('button')).toHaveCount(0)
})

test('a long argument and a plain draft are shown whole instead of being dropped', async ({ page }) => {
  const body = '这是一封很长的邮件。'.repeat(60)
  await install(page, [
    approval('long-arg', {
      summary: '发送邮件',
      arg: body,
      draft: { to: 'boss@example.com', subject: '长邮件', body },
    }),
  ])
  await page.goto('/#pending')

  const row = page.locator('#pwa-review-long-arg')
  await expect(row.getByRole('button', { name: '批准', exact: true })).toBeEnabled()
  await row.getByText('查看详情', { exact: true }).click()

  const detail = row.locator('.pending-detail')
  await expect(detail).toContainText('收件人')
  await expect(detail).toContainText('boss@example.com')
  await expect(detail).toContainText('主题')
  // The 600-character body appears in full, in a block that scrolls rather than one clipped line.
  const values = detail.locator('pre.pending-value-long')
  await expect(values).toHaveCount(2)
  await expect(values.first()).toHaveText(body)
  await expect(values.first()).toHaveCSS('max-height', '220px')
  await expect(values.first()).toHaveCSS('overflow-y', 'auto')
})

test('a reconciliation incident is read-only: no 批准 / 拒绝 and no promise to submit', async ({ page }) => {
  await install(page, [
    approval('g3-reconcile-1', {
      kind: 'reconciliation',
      source: 'browser',
      tool_name: 'browser.g3_dispatch',
      summary: 'G3 needs_reconciliation — remote submission may have succeeded; check the site manually. NEVER retry this request.',
      arg: 'Read-only incident. No approve/retry action is available.',
      editable: false,
      g3_preview: g3Preview(),
      g3_hash: 'hash-reconcile',
      g3_screenshot: screenshot,
    }),
    approval('draft-reconcile', {
      kind: 'reconciliation',
      source: 'chat',
      tool_name: 'email.send',
      summary: 'Outbound status uncertain — inspect destination; do not retry',
      arg: 'Sending or outcome uncertain; no automatic retry',
      editable: false,
      draft: null,
    }),
  ])
  await page.goto('/#pending')

  const row = page.locator('#pwa-review-g3-reconcile-1')
  await expect(row).toContainText('结果不确定，请到对方那里核对，不要重试。')
  await expect(row.getByRole('button', { name: '批准', exact: true })).toHaveCount(0)
  await expect(row.getByRole('button', { name: '拒绝', exact: true })).toHaveCount(0)
  await expect(row.locator('.pending-preview')).toContainText('当时提交的字段')
  await expect(row.locator('.pending-preview')).not.toContainText('将原样提交的字段')
  await row.getByText('技术细节', { exact: true }).click()
  await expect(row.locator('.pending-tech pre')).toContainText('NEVER retry')

  const outbound = page.locator('#pwa-review-draft-reconcile')
  await expect(outbound).toContainText('结果不确定，请到对方那里核对，不要重试。')
  await expect(outbound.getByRole('button', { name: '批准', exact: true })).toHaveCount(0)
  await expect(outbound.getByRole('button', { name: '拒绝', exact: true })).toHaveCount(0)
})

test('a draft shows its real deadline and turns off 发送 when it expires on screen', async ({ page }) => {
  const now = Date.now()
  await page.clock.install({ time: new Date(now) })
  await install(page, [
    approval('draft-old', {
      summary: 'Outbound draft · human Send required', tool_name: 'email.send',
      draft: { to: 'boss@example.com', subject: '周报', body: '本周没有异常。' },
      draft_hash: 'draft-hash-old', draft_card: true, arg: '[outbound draft]',
      expires_at: Math.floor(now / 1000) - 60,
    }),
    approval('draft-soon', {
      summary: 'Outbound draft · human Send required', tool_name: 'email.send',
      draft: { to: 'boss@example.com', subject: '周报', body: '本周没有异常。' },
      draft_hash: 'draft-hash-soon', draft_card: true, arg: '[outbound draft]',
      expires_at: Math.floor(now / 1000) + 10,
    }),
  ])
  await page.goto('/#pending')

  const old = page.locator('#pwa-review-draft-old')
  await expect(old).toContainText('前有效')
  await expect(old).not.toContainText('58946')
  await expect(old).toContainText('草稿已过期，请重新生成。')
  await expect(old.getByRole('button', { name: '发送', exact: true })).toBeDisabled()

  const soon = page.locator('#pwa-review-draft-soon')
  await expect(soon).toContainText('前有效')
  await expect(soon).not.toContainText('草稿已过期')
  await expect(soon.getByRole('button', { name: '发送', exact: true })).toBeEnabled()

  // The deadline arrives between polls, and 发送 must go off without waiting for one.
  await page.clock.fastForward(11_000)
  await expect(soon).toContainText('草稿已过期，请重新生成。')
  await expect(soon.getByRole('button', { name: '发送', exact: true })).toBeDisabled()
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

test('HTTP 200 relay statuses and G3 results are not recorded as bare 已批准', async ({ page }) => {
  const responses: Record<string, Record<string, unknown>> = {
    'r-decided': { id: 'r-decided', kind: 'relay', status: 'already_decided', result: '' },
    'r-expired': { id: 'r-expired', kind: 'relay', status: 'expired', result: '' },
    'r-kill': { id: 'r-kill', kind: 'relay', status: 'kill_switch_on', result: '' },
    'r-unknown': { id: 'r-unknown', kind: 'relay', status: 'unknown', result: '' },
    'r-unrecognized': { id: 'r-unrecognized', kind: 'relay', status: 'mystery_state', result: '' },
    'g3-denied': { id: 'g3-denied', kind: 'tool', status: 'accepted', result: 'browser denied: g3_preview_mismatch' },
    'g3-uncertain': {
      id: 'g3-uncertain', kind: 'tool', status: 'accepted',
      result: 'browser submit uncertain: needs_reconciliation; do not retry',
    },
  }
  await install(page, [
    approval('r-decided', { kind: 'relay', source: 'telegram', summary: '中继审批一' }),
    approval('r-expired', { kind: 'relay', source: 'telegram', summary: '中继审批二' }),
    approval('r-kill', { kind: 'relay', source: 'telegram', summary: '中继审批三' }),
    approval('r-unknown', { kind: 'relay', source: 'telegram', summary: '中继审批四' }),
    approval('r-unrecognized', { kind: 'relay', source: 'telegram', summary: '中继审批五' }),
    approval('g3-denied', {
      tool_name: 'browser.g3_dispatch', summary: '提交表单一',
      g3_preview: g3Preview(), g3_hash: 'h1', g3_screenshot: screenshot,
    }),
    approval('g3-uncertain', {
      tool_name: 'browser.g3_dispatch', summary: '提交表单二',
      g3_preview: g3Preview(), g3_hash: 'h2', g3_screenshot: screenshot,
    }),
  ], {
    onPost: async (path, _body, route) => {
      const match = /^\/api\/approval-inbox\/([^/]+)\/approve$/.exec(path)
      if (!match) return false
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(responses[match[1]]),
      })
      return true
    },
  })
  await page.goto('/#pending')

  await page.locator('#pwa-review-r-kill').getByRole('button', { name: '批准', exact: true }).click()
  const killErr = page.locator('#pwa-review-r-kill .pending-row-error')
  await expect(killErr).toContainText('紧急开关已开启，未执行')
  await expect(killErr).toHaveCSS('color', 'rgb(180, 35, 24)')
  await expect(killErr).toHaveCSS('font-size', '13px')
  await expect(page.locator('#pwa-review-r-kill')).toHaveAttribute('data-open', 'true')

  await page.locator('#pwa-review-r-unknown').getByRole('button', { name: '批准', exact: true }).click()
  await expect(page.locator('#pwa-review-r-unknown .pending-row-error')).toContainText('审批状态未知，未执行')
  await expect(page.locator('#pwa-review-r-unknown')).toHaveAttribute('data-open', 'true')

  for (const id of ['r-decided', 'r-expired', 'r-unrecognized', 'g3-denied', 'g3-uncertain']) {
    const row = page.locator(`#pwa-review-${id}`)
    await row.getByRole('button', { name: '批准', exact: true }).click()
    await expect(row).toHaveAttribute('data-open', 'false')
  }
  await page.locator('details.pending-history > summary').click()

  await expect(page.locator('#pwa-review-r-decided .pending-outcome')).toHaveText('已在别处处理')
  await expect(page.locator('#pwa-review-r-expired .pending-outcome')).toHaveText('已过期')
  await expect(page.locator('#pwa-review-r-unrecognized .pending-outcome')).toHaveText('结果不确定')
  await expect(page.locator('#pwa-review-g3-denied .pending-outcome')).toHaveText('未提交：browser denied: g3_preview_mismatch')
  await expect(page.locator('#pwa-review-g3-uncertain .pending-outcome')).toHaveText('结果不确定，请勿重试：browser submit uncertain: needs_reconciliation; do not retry')
})

test('unreadable 200 draft responses stay uncertain, and live reconciliation overrides handled', async ({ page }) => {
  let items: Record<string, unknown>[] = [
    approval('draft-bad-send', {
      summary: 'Outbound draft', tool_name: 'email.send',
      draft: { to: 'boss@example.com', subject: 'A', body: 'B' },
      draft_hash: 'h-send', draft_card: true, arg: '[outbound draft]',
      expires_at: '2026-12-31T00:00:00Z',
    }),
    approval('draft-bad-deny', {
      summary: 'Outbound draft', tool_name: 'email.send',
      draft: { to: 'boss@example.com', subject: 'C', body: 'D' },
      draft_hash: 'h-deny', draft_card: true, arg: '[outbound draft]',
      expires_at: '2026-12-31T00:00:00Z',
    }),
    approval('draft-race', {
      summary: 'Outbound draft', tool_name: 'email.send',
      draft: { to: 'boss@example.com', subject: 'E', body: 'F' },
      draft_hash: 'h-race', draft_card: true, arg: '[outbound draft]',
      expires_at: '2026-12-31T00:00:00Z',
    }),
  ]
  await install(page, items, {
    getItems: () => items,
    onPost: async (path, _body, route) => {
      if (path === '/api/approval-inbox/draft-bad-send/draft' || path === '/api/approval-inbox/draft-bad-deny/draft') {
        await route.fulfill({ status: 200, contentType: 'text/html', body: '<html>truncated</html>' })
        return true
      }
      if (path === '/api/approval-inbox/draft-race/draft') {
        items = items.map(item => item.id === 'draft-race'
          ? approval('draft-race', {
            kind: 'reconciliation', source: 'chat', tool_name: 'email.send',
            summary: 'Outbound status uncertain — inspect destination; do not retry',
            arg: 'Sending or outcome uncertain; no automatic retry', editable: false, draft: null,
          })
          : item)
        await route.fulfill({
          status: 200, contentType: 'application/json',
          body: JSON.stringify({ status: 'sent', result: 'Email sent' }),
        })
        return true
      }
      return false
    },
  })
  await page.goto('/#pending')

  const badSend = page.locator('#pwa-review-draft-bad-send')
  await badSend.getByRole('button', { name: '发送', exact: true }).click()
  await expect(badSend.getByRole('alert')).toContainText('无法确认是否已经发出')
  await expect(badSend).toHaveAttribute('data-open', 'true')
  await expect(badSend.getByRole('button', { name: '发送', exact: true })).toBeDisabled()

  const badDeny = page.locator('#pwa-review-draft-bad-deny')
  await badDeny.getByRole('button', { name: '拒绝发送', exact: true }).click()
  await expect(badDeny.getByRole('alert')).toContainText('返回结果无法确认')
  await expect(badDeny).toHaveAttribute('data-open', 'true')
  await expect(badDeny).not.toContainText('已发送')
  await expect(badDeny).not.toContainText('已拒绝')

  const race = page.locator('#pwa-review-draft-race')
  await race.getByRole('button', { name: '发送', exact: true }).click()
  await expect(race).toHaveAttribute('data-open', 'true')
  await expect(race).toContainText('结果不确定，请到对方那里核对，不要重试。')
  await expect(race.locator('.pending-outcome')).toHaveCount(0)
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

test('blocked rejects and unexecuted approvals report what really happened', async ({ page }) => {
  const responses: Record<string, Record<string, unknown>> = {
    'rej-elsewhere': {
      id: 'rej-elsewhere', kind: 'tool', status: 'already_decided', executed: false,
      result: '该审批已在其他端处理（已批准），本次操作未执行。',
    },
    'rej-unavailable': {
      id: 'rej-unavailable', kind: 'tool', status: 'unavailable', executed: false,
      result: '审批状态暂时不可验证，操作已阻止。请稍后重试。',
    },
    'rej-ok': {
      id: 'rej-ok', kind: 'tool', status: 'rejected', executed: true,
      result: '已取消: notes.add (a)',
    },
    'job-dirty': {
      id: 'job-dirty', kind: 'job', status: 'accepted', executed: false,
      result: 'Main workspace has uncommitted changes. I will not apply over a dirty repo.',
    },
    'job-ok': {
      id: 'job-ok', kind: 'job', status: 'accepted', executed: true,
      result: 'Applied job-ok.',
    },
    'draft-missing': {
      id: 'draft-missing', kind: 'tool', status: 'unavailable', executed: false,
      result: 'Outbound draft unavailable; send blocked',
    },
    'old-rej-elsewhere': {
      id: 'old-rej-elsewhere', kind: 'tool', status: 'rejected',
      result: '该审批已在其他端处理（已批准），本次操作未执行。',
    },
    'old-rej-unavailable': {
      id: 'old-rej-unavailable', kind: 'tool', status: 'rejected',
      result: '审批状态暂时不可验证，操作已阻止。请稍后重试。',
    },
    'old-rej-missing': {
      id: 'old-rej-missing', kind: 'tool', status: 'rejected',
      result: '没有待确认的操作。',
    },
    'inbox-job-dirty': {
      id: 'inbox-job-dirty', kind: 'job', status: 'accepted', executed: false,
      result: 'Main workspace has uncommitted changes.',
    },
  }
  await install(page, [
    approval('rej-elsewhere', { summary: '拒绝竞态一' }),
    approval('rej-unavailable', { summary: '拒绝不可验证' }),
    approval('rej-ok', { summary: '正常拒绝' }),
    approval('job-dirty', { kind: 'job', source: 'job', action: 'apply', job_id: 'j1', summary: '应用脏仓库' }),
    approval('job-ok', { kind: 'job', source: 'job', action: 'apply', job_id: 'j2', summary: '应用成功' }),
    approval('draft-missing', { summary: '草稿缺失' }),
    approval('old-rej-elsewhere', { summary: '旧服务拒绝竞态' }),
    approval('old-rej-unavailable', { summary: '旧服务拒绝不可验证' }),
    approval('old-rej-missing', { summary: '旧服务无操作' }),
  ], {
    inbox: [
      {
        id: 77, routine_id: 1, routine_name: '脏仓库任务', status: 'approval_pending',
        approval: { id: 'inbox-job-dirty', status: 'pending' },
        started_at: '2026-12-01T06:00:00Z', finished_at: '2026-12-01T06:00:00Z',
      },
    ],
    onPost: async (path, _body, route) => {
      const match = /^\/api\/(?:approval-inbox|approvals)\/([^/]+)\/(?:approve|reject)$/.exec(path)
      if (!match) return false
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(responses[match[1]]),
      })
      return true
    },
  })
  await page.goto('/#pending')

  // Blocked rejects where the row stays pending must remain open with buttons and show the reason.
  for (const id of ['rej-unavailable', 'old-rej-unavailable']) {
    const row = page.locator(`#pwa-review-${id}`)
    await row.getByRole('button', { name: '拒绝', exact: true }).click()
    await expect(row.locator('.pending-row-error')).toContainText('审批状态暂时不可验证，操作已阻止。请稍后重试。')
    await expect(row).toHaveAttribute('data-open', 'true')
    await expect(row.getByRole('button', { name: '批准', exact: true })).toBeEnabled()
  }

  const draftMissing = page.locator('#pwa-review-draft-missing')
  await draftMissing.getByRole('button', { name: '批准', exact: true }).click()
  await expect(draftMissing.locator('.pending-row-error')).toContainText('Outbound draft unavailable; send blocked')
  await expect(draftMissing).toHaveAttribute('data-open', 'true')

  for (const id of ['rej-elsewhere', 'rej-ok', 'old-rej-elsewhere', 'old-rej-missing']) {
    const row = page.locator(`#pwa-review-${id}`)
    await row.getByRole('button', { name: '拒绝', exact: true }).click()
    await expect(row).toHaveAttribute('data-open', 'false')
  }
  for (const id of ['job-dirty', 'job-ok']) {
    const row = page.locator(`#pwa-review-${id}`)
    await row.getByRole('button', { name: '批准', exact: true }).click()
    await expect(row).toHaveAttribute('data-open', 'false')
  }
  const inboxRow = page.locator('#pending-inbox-77')
  await inboxRow.getByRole('button', { name: '批准', exact: true }).click()
  await expect(inboxRow).toHaveAttribute('data-open', 'false')

  await page.locator('details.pending-history > summary').click()
  await expect(page.locator('#pwa-review-rej-elsewhere .pending-outcome')).toHaveText('该审批已在其他端处理（已批准），本次操作未执行。')
  await expect(page.locator('#pwa-review-rej-ok .pending-outcome')).toHaveText('已拒绝')
  await expect(page.locator('#pwa-review-job-dirty .pending-outcome')).toHaveText('已批准，但没有执行：Main workspace has uncommitted changes. I will not apply over a dirty repo.')
  await expect(page.locator('#pwa-review-job-ok .pending-outcome')).toHaveText('已批准')
  await expect(page.locator('#pwa-review-old-rej-elsewhere .pending-outcome')).toHaveText('该审批已在其他端处理（已批准），本次操作未执行。')
  await expect(page.locator('#pwa-review-old-rej-missing .pending-outcome')).toHaveText('已过期')
  await expect(page.locator('#pending-inbox-77 .pending-outcome')).toHaveText('已批准，但没有执行：Main workspace has uncommitted changes.')
})
