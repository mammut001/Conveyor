import { expect, test, type Page, type Route } from '@playwright/test'

const main = { id: 'default', name: 'Main', color: '#0a8578', is_default: true,
  session_id: 'web:web-console:agent-default', instructions: '', workspace_path: '',
  status: 'idle', last_message: '', message_count: 0 }
const beta = { ...main, id: 'beta', name: 'Beta', is_default: false,
  session_id: 'web:web-console:agent-beta' }
const attack = '<img src=x onerror="document.body.dataset.agentXss=1"><script>alert(1)</script>'
let cancelCount = 0

async function fixture(page: Page, enabled = true, mobileUI = false) {
  cancelCount = 0
  await page.route('**/api/**', async (route: Route) => {
    const url = new URL(route.request().url())
    const path = url.pathname
    const json = (value: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json',
        body: JSON.stringify(value) })
    if (path === '/api/health') return json({ ok: true })
    if (path === '/api/sessions') return json({ sessions: [] })
    if (path === '/api/jobs') return json({ jobs: [] })
    if (path === '/api/approvals') return json({ approvals: [] })
    if (path === '/api/nodes') return json({ nodes: [] })
    if (path === '/api/agents') return json({ enabled: true, agents: [main, beta] })
    if (path === '/api/agent-screens/config' && url.searchParams.get('agent_id') === beta.id) return enabled
      ? json({ enabled: true, inbox: true, tasks: true }) : json({ error: 'not found' }, 404)
    if (path === '/api/agent-screens' && url.searchParams.get('view') === 'inbox') return json({
      agent_id: beta.id, items: [{
        id: 'malicious', from_agent: 'default', to_agent: beta.id,
        operator: 'web-console', kind: 'message', body: attack,
        status: 'queued', created_at: 0, untrusted: true,
      }],
    })
    if (path === '/api/agent-screens' && url.searchParams.get('view') === 'tasks') return json({
      agent_id: beta.id, items: [{
        id: 'a'.repeat(32), from_agent: 'default', to_agent: beta.id,
        status: cancelCount ? 'dead' : 'leased', attempts: 1,
        created_at: 0, deadline: 999999,
      }],
    })
    if (path === '/api/agent-screens/cancel' && route.request().method() === 'POST') {
      const body = route.request().postDataJSON() as { agent_id: string; task_id: string }
      expect(body.agent_id).toBe(beta.id)
      expect(body.task_id).toBe('a'.repeat(32))
      expect(route.request().headers()['x-requested-with']).toBe('XMLHttpRequest')
      cancelCount++
      return json({ cancelled: true })
    }
    if (path === '/api/chat/history') return json({
      session_id: url.searchParams.get('session_id'), messages: [],
    })
    if (path === '/api/system/status') return json({
      uptime_seconds: 10, load_average: [0, 0, 0], cpu_count: 1,
      memory: { total: null, available: null },
      disk: { total: 1000, used: 0, free: 1000 },
      queue: { depth: 0, paused: false, states: {} },
      channels: { telegram: { configured: false }, feishu: { configured: false } },
      nodes: [], features: { mobile_ui: mobileUI, agents: true },
    })
    if (path === '/api/computer/status') return json({
      armed: false, arm_remaining_seconds: 0, screenshots: [],
      screen_preview_enabled: false,
    })
    if (path === '/api/events/stream') return route.fulfill({
      status: 200, headers: { 'content-type': 'text/event-stream' }, body: '',
    })
    return json({ items: [], approvals: [], sessions: [], jobs: [] })
  })
  await page.goto('/')
  await page.getByLabel('访问令牌').fill('agent-screen-e2e-token')
  await page.getByRole('button', { name: '解锁', exact: true }).click()
  await page.locator('.agent-list button.agent-item').filter({ hasText: 'Beta' }).click()
}

test('delegation result is literal text and a stopped handoff is labelled', async ({ page }) => {
  await fixture(page)
  await page.route('**/api/chat/history?**', route => route.fulfill({
    status: 200, contentType: 'application/json', body: JSON.stringify({
      session_id: beta.session_id,
      messages: [
        { role: 'assistant', text: '', kind: 'delegation_card', delegation_card: {
          id: 'b'.repeat(32), agent_id: beta.id, cancellable: false,
          from_agent: 'default', to_agent: beta.id, from_name: 'Main', to_name: 'Beta',
          status: 'done', result: attack,
        } },
        { role: 'assistant', text: '', kind: 'delegation_card', delegation_card: {
          id: 'a'.repeat(32), agent_id: beta.id, cancellable: true,
          from_agent: 'default', to_agent: beta.id, from_name: 'Main', to_name: 'Beta',
          status: 'leased', result: '',
        } },
        { role: 'assistant', text: '', kind: 'delegation_card', delegation_card: {
          from_agent: 'default', to_agent: beta.id, from_name: 'Main', to_name: 'Beta', status: 'dead', result: '',
        } },
      ],
    }),
  }))
  await page.reload()
  await page.locator('.agent-list button.agent-item').filter({ hasText: 'Beta' }).click()
  const card = page.getByRole('region', { name: '委派' }).first()
  await expect(card).toContainText('Main 交给 Beta')
  await expect(card).toContainText('完成')
  await expect(card.getByRole('button', { name: '停止委派' })).toHaveCount(0)
  await card.getByText('查看结果').click()
  const body = card.locator('pre')
  await expect(body).toHaveText(attack)
  await expect(body.locator('img, script')).toHaveCount(0)
  expect(await page.locator('body').getAttribute('data-agent-xss')).toBeNull()
  const running = page.getByRole('region', { name: '委派' }).nth(1)
  await expect(running).toContainText('进行中')
  await running.getByRole('button', { name: '停止委派' }).click()
  await expect(running).toContainText('已停止')
  await expect(running.getByRole('button', { name: '停止委派' })).toHaveCount(0)
  expect(cancelCount).toBe(1)
  await expect(page.getByRole('region', { name: '委派' }).nth(2)).toContainText('已停止')
  await expect(page.getByRole('button', { name: '助手消息' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: '委派记录' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: '取消任务' })).toHaveCount(0)
})

test('feature off leaves the old agent chat without extra screen tabs', async ({ page }) => {
  await fixture(page, false)
  await expect(page.getByRole('group', { name: '其他记录' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: '助手消息' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: '委派记录' })).toHaveCount(0)
  await expect(page.getByText('Beta', { exact: true }).first()).toBeVisible()
})

test('agent chat retains a pending reply and the next draft', async ({ page }) => {
  await fixture(page, true, true)
  let reply: Route | undefined
  await page.route('**/api/chat', async route => { reply = route })
  const input = page.getByRole('textbox', { name: '给 Beta 发消息', exact: true })
  await input.fill('Please keep working while I inspect the thread')
  await input.press('Enter')
  await expect.poll(() => Boolean(reply)).toBe(true)
  await input.fill('My next draft')
  await reply!.fulfill({ status: 200, contentType: 'text/event-stream', body: [
    `event: session\ndata: ${JSON.stringify({ session_id: beta.session_id })}\n\n`,
    `event: message\ndata: ${JSON.stringify({ text: 'Reply completed while the draft stayed\n\n```text\n' + 'x'.repeat(200) + '\n```' })}\n\n`,
    'event: done\ndata: {"outcome":"answered"}\n\n',
  ].join('') })
  await expect(page.getByText('Reply completed while the draft stayed', { exact: true })).toBeVisible()
  await expect(input).toHaveValue('My next draft')
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(input).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
})

test('voice submission preserves a typed draft and displays the transcription', async ({ page }) => {
  await fixture(page)
  await page.evaluate(() => {
    Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: {
      getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }),
    } })
    Object.defineProperty(globalThis, 'MediaRecorder', { configurable: true, value: class {
      static isTypeSupported() { return true }
      state = 'inactive'
      ondataavailable?: (event: { data: Blob }) => void
      onstop?: () => void
      start() { this.state = 'recording' }
      stop() {
        this.state = 'inactive'
        this.ondataavailable?.({ data: new Blob(['fake test audio']) })
        this.onstop?.()
      }
    } })
  })
  await page.route('**/api/chat/voice**', async route => {
    expect(route.request().headers()['content-type']).toContain('audio/webm')
    await route.fulfill({ status: 200, contentType: 'text/event-stream', body: [
      `event: session\ndata: ${JSON.stringify({ session_id: beta.session_id })}\n\n`,
      'event: heard\ndata: {"text":"Voice request transcribed"}\n\n',
      'event: message\ndata: {"text":"Voice request answered"}\n\n',
      'event: done\ndata: {"outcome":"answered"}\n\n',
    ].join('') })
  })
  const input = page.getByRole('textbox', { name: '给 Beta 发消息', exact: true })
  await input.fill('Keep this typed draft')
  await page.getByRole('button', { name: '语音输入', exact: true }).click()
  await page.getByRole('button', { name: '停止录音', exact: true }).click()
  await expect(page.getByText('Voice request transcribed', { exact: true })).toBeVisible()
  await expect(page.getByText('Voice request answered', { exact: true })).toBeVisible()
  await expect(input).toHaveValue('Keep this typed draft')
})


test('agent conversation identifies message origins without guessing legacy history', async ({ page }) => {
  await fixture(page)
  await page.route('**/api/chat/history?**', route => route.fulfill({
    status: 200, contentType: 'application/json', body: JSON.stringify({
      session_id: beta.session_id,
      messages: [
        { role: 'user', text: 'Telegram question', origin_channel: 'telegram' },
        { role: 'assistant', text: 'Feishu answer', origin_channel: 'feishu' },
        { role: 'assistant', text: 'Legacy answer' },
      ],
    }),
  }))
  await page.reload()
  await expect(page.getByRole('textbox', { name: '给 Beta 发消息', exact: true })).toBeVisible()
  await expect(page.locator('.transcript-message.role-user .transcript-source')).toHaveText('Telegram')
  await expect(page.locator('.transcript-message.role-assistant .transcript-source')).toHaveText(['飞书'])
  await expect(page.locator('.transcript-message.role-assistant').filter({ hasText: 'Legacy answer' })
    .locator('.transcript-source')).toHaveCount(0)
  await page.screenshot({ path: test.info().outputPath('agent-history-origins.png') })
})

test('conversation list separates drafts and a new chat posts the chosen assistant', async ({ page }) => {
  await fixture(page)
  const phone = { id: 'a'.repeat(32), title: 'Telegram 独立会话', origin_channel: 'telegram',
    session_id: `web:web-console:topic-${'a'.repeat(32)}`, agent_id: beta.id, agent_name: 'Beta',
    agent_color: beta.color, preview: '', status: 'idle', last_activity: '2026-12-15T00:00:00Z' }
  const fresh = { id: 'b'.repeat(32), title: '新话题', origin_channel: 'web',
    session_id: `web:web-console:topic-${'b'.repeat(32)}`, created_at: '2026-12-15T00:01:00Z', last_activity: '2026-12-15T00:01:00Z' }
  const row = (agent: typeof main, extra: Record<string, unknown> = {}) => ({
    id: agent.id, title: '主会话', origin_channel: 'web', session_id: agent.session_id,
    agent_id: agent.id, agent_name: agent.name, agent_color: agent.color, preview: '', status: 'idle', ...extra,
  })
  let releaseReply!: () => void
  const waiting = new Promise<void>(resolve => { releaseReply = resolve })
  await page.route('**/api/conversations', route => route.fulfill({
    status: 200, contentType: 'application/json', body: JSON.stringify({
      conversations: [phone, row(beta), row(main)],
    }),
  }))
  await page.route('**/api/agent-conversations/new', route => {
    expect(route.request().postDataJSON()).toEqual({ agent_id: beta.id, title: '新话题' })
    expect(route.request().headers()['x-requested-with']).toBe('XMLHttpRequest')
    return route.fulfill({ status: 201, contentType: 'application/json', body: JSON.stringify({ conversation: fresh }) })
  })
  await page.route('**/api/chat', async route => {
    expect(route.request().postDataJSON().session_id).toBe(fresh.session_id)
    await waiting
    return route.fulfill({ status: 200, contentType: 'text/event-stream', body:
      `event: session\ndata: ${JSON.stringify({ session_id: fresh.session_id })}\n\n` +
      'event: delta\ndata: {"text":"New topic answer"}\n\nevent: message\ndata: {"text":"New topic answer"}\n\nevent: done\ndata: {"outcome":"answered"}\n\n' })
  })
  await page.reload()
  const item = (text: string) => page.locator('.conv-item').filter({ hasText: text })
  await item('TG').click()
  const input = page.getByRole('textbox', { name: '给 Beta 发消息', exact: true })
  await input.fill('Telegram topic draft')
  await item('Beta').filter({ hasNotText: 'TG' }).click()
  await expect(input).toHaveValue('')
  await item('TG').click()
  await expect(input).toHaveValue('Telegram topic draft')
  await item('Main').click()
  await expect(page.getByRole('textbox', { name: '给 Main 发消息', exact: true })).toBeVisible()
  await item('TG').click()
  await expect(input).toHaveValue('Telegram topic draft')
  await page.getByRole('button', { name: '新建对话' }).click()
  await page.getByRole('menu', { name: '选一个助手' }).getByRole('menuitem', { name: 'Beta' }).click()
  await expect(input).toHaveValue('')
  await input.fill('Plan this release')
  await page.getByRole('button', { name: '发送', exact: true }).click()
  await expect(page.getByRole('button', { name: '发送', exact: true })).toBeDisabled()
  releaseReply()
  await expect(page.getByText('New topic answer', { exact: true })).toBeVisible()
  await expect(page.getByText('回答中断 · 已保留收到的内容', { exact: true })).toHaveCount(0)
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
})

test('conversation list failure keeps the composer and says so in Chinese', async ({ page }) => {
  await fixture(page)
  await page.route('**/api/conversations', route => route.fulfill({
    status: 503, contentType: 'application/json', body: JSON.stringify({ error: 'offline' }),
  }))
  await page.reload()
  const note = page.locator('.conv-load-note')
  await expect(note).toContainText('对话列表没加载出来，先显示每个助手的主会话。')
  await expect(note.locator('code')).toBeHidden()
  await note.locator('summary').click()
  await expect(note.locator('code')).toContainText('offline')
  await expect(page.getByRole('textbox', { name: '给 Beta 发消息', exact: true })).toBeVisible()
  await expect(page.locator('.conv-item').filter({ hasText: 'Beta' })).toBeVisible()
  await expect(page.locator('.conv-item').filter({ hasText: 'Main' })).toBeVisible()
})
