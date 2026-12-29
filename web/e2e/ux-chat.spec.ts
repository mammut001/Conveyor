import { expect, test, type Page, type Route } from '@playwright/test'

// Visual + behaviour check for the conversation screen (对话) with realistic Chinese data.
// Screenshots: web/test-results/ux-chat/<view>-<width>.png

const now = Date.now()
const iso = (minutesAgo: number) => new Date(now - minutesAgo * 60_000).toISOString()
const epoch = (minutesAgo: number) => Math.floor((now - minutesAgo * 60_000) / 1000)
const agentBase = { instructions: '负责日常运维和发布。', workspace_path: '', status: 'idle', last_message: '', message_count: 4 }
const conveyor = { ...agentBase, id: 'default', name: 'Conveyor', color: '#bd5c40', is_default: true, session_id: 'web:web-console:agent-default' }
const finance = { ...agentBase, id: '7c1d2e3f4a', name: 'Finance', color: '#10b981', is_default: false, session_id: 'web:web-console:agent-7c1d2e3f4a' }
const researcher = { ...agentBase, id: '3f2a9c1b0d', name: 'Researcher', color: '#8b5cf6', is_default: false, session_id: 'web:web-console:agent-3f2a9c1b0d' }
const coder = { ...agentBase, id: '9e8d7c6b5a', name: 'Coder', color: '#2f7df6', is_default: false, session_id: 'web:web-console:agent-9e8d7c6b5a' }
const telegramTopic = `web:web-console:topic-${'a'.repeat(32)}`
const planTopic = `web:web-console:topic-${'b'.repeat(32)}`

const markdownReply = [
  '## 本周服务器开销', '',
  '整体比上周下降 **12%**，主要来自对象存储的清理。', '',
  '| 项目 | 本周 | 上周 | 变化 | 说明 | 责任人 | 状态 |', '| :--- | ---: | ---: | ---: | --- | --- | --- |',
  '| 计算实例 | ¥1,284.00 | ¥1,350.20 | -4.9% | 夜间自动缩容生效 | @ops | 稳定 |',
  '| 对象存储 | ¥312.40 | ¥498.75 | -37.4% | 清理了 2023 年的旧备份 | @data | 已完成 |',
  '| 带宽 | ¥205.10 | ¥188.30 | +8.9% | 周三有一次大文件分发 | @network | 观察中 |',
  '| 数据库 | ¥640.00 | ¥640.00 | 0% | 包年包月 | @db | 稳定 |', '',
  '查询脚本（按天汇总）：', '',
  '```python',
  'import sqlite3',
  '',
  'def daily_cost(db_path: str, days: int = 7) -> list[tuple[str, float]]:',
  '    with sqlite3.connect(db_path) as db:',
  '        rows = db.execute(',
  '            "SELECT date(created_at), SUM(amount) FROM billing WHERE created_at >= date(\'now\', ?) GROUP BY 1 ORDER BY 1",',
  '            (f"-{days} days",),',
  '        ).fetchall()',
  '    return [(day, round(total, 2)) for day, total in rows]',
  '```', '',
  '> 提示：带宽按 95 计费，突发流量会被平滑。', '',
  '- 下周建议把冷数据迁到归档存储',
  '- 继续观察周三的分发任务',
].join('\n')

const history = [
  { role: 'user', text: '帮我看看昨晚的部署有没有问题', origin_channel: 'telegram', created_at: iso(60 * 26) },
  { role: 'assistant', text: '昨晚 23:40 的部署已经完成，所有健康检查都通过了。', origin_channel: 'telegram', created_at: iso(60 * 26 - 1) },
  { role: 'assistant', text: '（较早的记录，没有保存来自哪个入口）' },
  { role: 'user', text: '把这周的服务器开销整理成表格，再给一段查询脚本', origin_channel: 'web', created_at: iso(12) },
  { role: 'assistant', text: markdownReply, origin_channel: 'web', created_at: iso(11) },
]

const inbox = [
  { id: 'm1', from_agent: researcher.id, to_agent: conveyor.id, operator: 'web-console', kind: 'message',
    body: '我整理好了三家云厂商的价格对比，放在共享资料里了。\n需要的话我可以继续细化到每个套餐。', status: 'done', created_at: epoch(35), untrusted: true },
  { id: 'm2', from_agent: finance.id, to_agent: conveyor.id, operator: 'web-console', kind: 'task_result',
    body: '十月账单核对完成：共 3 笔异常扣费，已在表格里标红。', status: 'queued', created_at: epoch(60 * 5), untrusted: true },
]
const tasks = [
  { id: 'c'.repeat(32), from_agent: conveyor.id, to_agent: coder.id, status: 'leased', attempts: 1, created_at: epoch(8), deadline: epoch(-60) },
  { id: 'd'.repeat(32), from_agent: conveyor.id, to_agent: researcher.id, status: 'done', attempts: 1, created_at: epoch(60 * 3), deadline: epoch(0) },
  { id: 'e'.repeat(32), from_agent: finance.id, to_agent: conveyor.id, status: 'dead', attempts: 3, created_at: epoch(60 * 30), deadline: epoch(60 * 20) },
]

type Options = { chat?: (route: Route) => Promise<void> | void; jobs?: (route: Route) => Promise<void> | void; history?: (route: Route) => Promise<void> | void; emptyHistory?: boolean; agentsOff?: boolean; extraConversations?: Record<string, unknown>[] }

async function fixture(page: Page, options: Options = {}) {
  // Skip the unlock form (its labels differ between branches): a remembered token unlocks on load.
  await page.addInitScript(() => { localStorage.setItem('conveyor-token', 'ux-chat-e2e-token') })
  await page.route('**/api/**', async (route: Route) => {
    const url = new URL(route.request().url())
    const path = url.pathname
    const json = (value: unknown, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(value) })
    if (path === '/api/chat' && options.chat) return options.chat(route)
    if (path === '/api/jobs' && options.jobs) return options.jobs(route)
    if (path === '/api/agents') return json(options.agentsOff ? { enabled: false, agents: [] } : { enabled: true, agents: [conveyor, finance, researcher, coder] })
    if (path === '/api/agent-screens/config') return json({ enabled: true, inbox: true, tasks: true })
    if (path === '/api/agent-screens') return json({ agent_id: url.searchParams.get('agent_id'), items: url.searchParams.get('view') === 'inbox' ? inbox : tasks })
    if (path === '/api/conversations') return json({ conversations: [
      { id: 'c-tg', title: 'Telegram 独立会话', origin_channel: 'telegram', session_id: telegramTopic, agent_id: conveyor.id, agent_name: conveyor.name, agent_color: conveyor.color, preview: '昨晚的部署已经完成', status: 'idle', is_root: false, last_activity: iso(1), last_failed: false },
      { id: 'c-plan', title: '发布计划', origin_channel: 'web', session_id: planTopic, agent_id: conveyor.id, agent_name: conveyor.name, agent_color: conveyor.color, preview: '等你确认发布时间', status: 'waiting', is_root: false, last_activity: iso(5), last_failed: false },
      { id: 'c-web', title: 'Web 会话（原有记录）', origin_channel: 'web', session_id: conveyor.session_id, agent_id: conveyor.id, agent_name: conveyor.name, agent_color: conveyor.color, preview: '本周服务器开销', status: 'idle', is_root: true, last_activity: iso(11), last_failed: false },
      { id: 'c-fin', title: '主会话', origin_channel: 'web', session_id: finance.session_id, agent_id: finance.id, agent_name: finance.name, agent_color: finance.color, preview: '本月账单', status: 'working', is_root: true, last_activity: iso(20), last_failed: false },
      { id: 'c-res', title: '主会话', origin_channel: 'web', session_id: researcher.session_id, agent_id: researcher.id, agent_name: researcher.name, agent_color: researcher.color, preview: '论文还在读', status: 'idle', is_root: true, last_activity: iso(40), last_failed: true },
      { id: 'c-code', title: '主会话', origin_channel: 'feishu', session_id: coder.session_id, agent_id: coder.id, agent_name: coder.name, agent_color: coder.color, preview: '', status: 'idle', is_root: true, last_activity: iso(80), last_failed: false },
      ...(options.extraConversations ?? []),
    ] })
    if (path === '/api/agent-conversations') {
      const agentId = url.searchParams.get('agent_id')
      const agent = [conveyor, finance, researcher, coder].find(item => item.id === agentId) || conveyor
      return json({ conversations: [
        { id: `${agent.id}-web`, title: 'Web 会话（原有记录）', origin_channel: 'web', session_id: agent.session_id },
        ...(agent === conveyor ? [
          { id: 'c-tg', title: 'Telegram 独立会话', origin_channel: 'telegram', session_id: telegramTopic },
          { id: 'c-plan', title: '发布计划', origin_channel: 'web', session_id: planTopic },
        ] : []),
      ] })
    }
    if (path === '/api/chat/history') {
      if (options.history) return options.history(route);
      return json({ session_id: url.searchParams.get('session_id'),
        messages: !options.emptyHistory && url.searchParams.get('session_id') === conveyor.session_id ? history : [] })
    }
    if (path === '/api/system/status') return json({
      uptime_seconds: 10, load_average: [0, 0, 0], cpu_count: 1,
      memory: { total: null, available: null }, disk: { total: 1000, used: 0, free: 1000 },
      queue: { depth: 0, paused: false, states: {} },
      channels: { telegram: { configured: true }, feishu: { configured: false } }, nodes: [],
      features: { agents: true, long_term_memory: true, routines: true, teammate: true, live_screen: true,
        mobile_ui: false, pwa: false, approval_inbox: false, skills: false, workflows: false, mcp: false, webhooks: false, subagents: false },
    })
    if (path === '/api/computer/status') return json({ armed: false, arm_remaining_seconds: 0, screenshots: [], screen_preview_enabled: false })
    if (path === '/api/events/stream') return route.fulfill({ status: 200, headers: { 'content-type': 'text/event-stream' }, body: '' })
    return json({ items: [], approvals: [], sessions: [], jobs: [], nodes: [] })
  })
}

const shot = (page: Page, view: string, width: number) =>
  page.screenshot({ path: `test-results/ux-chat/${view}-${width}.png`, fullPage: true })

async function noHorizontalScroll(page: Page) {
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
}

async function openChat(page: Page, width: number, options: Options = {}) {
  await page.setViewportSize({ width, height: width > 600 ? 900 : 844 })
  await fixture(page, options)
  await page.goto('/')
  const composer = page.getByRole('textbox', { name: '给 Conveyor 发消息', exact: true })
  await expect(composer).toBeVisible()
  // Markdown renders from a lazily loaded chunk; wait so screenshots show the final look.
  if (!options.emptyHistory) await expect(page.getByRole('heading', { name: '本周服务器开销' })).toBeVisible()
  return composer
}

// The agent list is a column on desktop but may live in a drawer on phones:
// click it when it is on screen, otherwise select the agent the way a reload would.
async function switchAgent(page: Page, agent: { id: string; name: string }) {
  await showConversations(page)
  const item = page.locator('.conv-item').filter({ hasText: agent.name }).filter({ hasNotText: '发布计划' }).filter({ hasNot: page.locator('.conv-source') }).first()
  if (await item.isVisible()) return item.click()
  await page.evaluate(id => localStorage.setItem('conveyor-agent', id), agent.id)
  await page.reload()
}

// Primary navigation label differs between branches (Chat / 对话) and element types.
async function openChatView(page: Page) {
  const name = /^(💬\s*)?(Chat|对话)$/
  const nav = page.getByRole('button', { name }).or(page.getByRole('tab', { name })).or(page.getByRole('link', { name }))
  if (!(await page.locator('.chat-panel-container textarea').first().isVisible())) await nav.first().click()
}

// On a phone the conversation list lives in the 助手 drawer.
async function showConversations(page: Page) {
  const opener = page.getByRole('button', { name: /^切换助手/ })
  if (await opener.isVisible() && (await opener.getAttribute('aria-expanded')) !== 'true') {
    await opener.click()
    await expect(page.getByRole('dialog', { name: '助手' })).toBeVisible()
  }
  await expect(page.getByRole('heading', { name: '对话', exact: true })).toBeVisible()
}

// Leftover English that used to be in this screen.
const ENGLISH = /\b(Send|Message Conveyor|Inbox|Tasks|Memory|Copy|Streaming|Untrusted|Delegated|Refresh|Approve|Deny|Enter to send|Token rejected|CONVEYOR_)\b/

for (const width of [1440, 390]) {
  test.describe(`chat at ${width}px`, () => {
    test('long markdown reply with table and code block', async ({ page }) => {
      const composer = await openChat(page, width)
      await expect(composer).toHaveAttribute('placeholder', '给 Conveyor 发消息…')
      await expect(page.locator('.stream-panel .composer textarea').first()).toHaveAttribute('aria-label', '给 Conveyor 发消息')
      await expect(page.getByRole('heading', { name: '本周服务器开销' })).toBeVisible()
      await expect(page.getByRole('table')).toBeVisible()
      await expect(page.locator('.code-block-pre')).toBeVisible()
      await expect(page.locator('.code-lang-tag')).toHaveText('python')
      // Origins: only messages from another entry (Telegram) are labelled; web and unknown legacy origins carry no tag.
      await expect(page.locator('.transcript-message.role-user .transcript-source')).toHaveText(['Telegram'])
      await expect(page.locator('.chat-panel-container')).not.toContainText('来源未记录')
      await expect(page.locator('.chat-panel-container time').first()).toHaveText(/^(昨天 )?\d{2}:\d{2}$|月/)
      // One compact bar: no agent-level tab row, no explanation rows.
      await expect(page.locator('.agent-screen-tabs')).toHaveCount(0)
      await expect(page.getByText('各入口的历史独立')).toHaveCount(0)
      await expect(page.locator('.chat-context-strip')).toHaveCount(0)
      await expect(page.getByRole('button', { name: '助手消息' })).toHaveCount(0)
      await expect(page.getByRole('button', { name: '委派记录' })).toHaveCount(0)
      await expect(page.getByRole('navigation', { name: '话题栏' })).toHaveCount(0)
      await expect(page.locator('.chat-topic-rail')).toHaveCount(0)
      await expect(page.getByText('Enter 发送 · Shift + Enter 换行')).toBeVisible()
      // The hint is never clipped by the chat column (the column's own height comes from the shell layout).
      const hint = await page.getByText('Enter 发送 · Shift + Enter 换行').boundingBox()
      const column = await page.locator('.chat-panel-container').boundingBox()
      expect(hint!.y + hint!.height).toBeLessThanOrEqual(column!.y + column!.height)
      expect(await page.locator('.agent-screen').innerText()).not.toMatch(ENGLISH)
      // Copy on replies and on code.
      await expect(page.locator('.chat-copy-button').last()).toHaveText('复制')
      await expect(page.locator('.code-copy-btn')).toHaveText('复制')
      await page.context().grantPermissions(['clipboard-read', 'clipboard-write'])
      await page.locator('.code-copy-btn').click()
      await expect(page.locator('.code-copy-btn')).toHaveText('已复制')
      // Wide table and code scroll inside the bubble; the page itself never scrolls sideways.
      if (width < 600) {
        expect(await page.locator('.formatted-table-scroll').evaluate(node => node.scrollWidth > node.clientWidth)).toBe(true)
        expect(await page.locator('.code-block-pre').evaluate(node => node.scrollWidth > node.clientWidth)).toBe(true)
      }
      await noHorizontalScroll(page)
      await shot(page, 'chat-markdown', width)
    })

    if (width === 390) {
      test('short tables fit a phone without sideways scroll (R34)', async ({ page }) => {
        const shortTable = [
          '目录大小：', '',
          '| 排名 | 目录 | 大小 | 占比 |',
          '|---|---|---|---|',
          '| 1 | .venv | 294M | ~43% |',
          '| 2 | vendor | 158M | ~23% |',
        ].join('\n')
        await page.setViewportSize({ width, height: 844 })
        await fixture(page, {
          history: route => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({
            session_id: conveyor.session_id,
            messages: [
              { role: 'user', text: '找出最大的子目录', origin_channel: 'web', created_at: iso(2) },
              { role: 'assistant', text: shortTable, origin_channel: 'web', created_at: iso(1) },
            ],
          }) }),
        })
        await page.goto('/')
        const header = page.getByRole('columnheader', { name: '占比' })
        await expect(header).toBeVisible()
        const tableScroll = page.locator('.formatted-table-scroll')
        expect(await tableScroll.evaluate(node => node.scrollWidth <= node.clientWidth + 1)).toBe(true)
        const boxRect = (await tableScroll.boundingBox())!
        const headerRect = (await header.boundingBox())!
        expect(headerRect.x + headerRect.width).toBeLessThanOrEqual(boxRect.x + boxRect.width + 1)
        await noHorizontalScroll(page)
      })
    }

    test('conversation list shows every recent chat without picking an assistant first', async ({ page }) => {
      await openChat(page, width)
      await showConversations(page)
      const list = page.locator('.conv-list')
      await expect(list.locator('.conv-item')).toHaveCount(6)
      const telegram = list.locator('.conv-item').filter({ hasText: 'TG' })
      await expect(telegram).toBeVisible()
      await expect(telegram.locator('.conv-source')).toHaveText('TG')
      const plan = list.locator('.conv-item').filter({ hasText: '发布计划' })
      await expect(plan).toBeVisible()
      await expect(plan.locator('.agent-item-state')).toHaveText('等你')
      await expect(list.locator('.conv-item').filter({ hasText: 'Finance' }).locator('.agent-item-state')).toHaveText('运行中')
      await expect(list.locator('.conv-item').filter({ hasText: 'Researcher' }).locator('.agent-item-state')).toHaveText('出错')
      await expect(list.locator('.conv-source').filter({ hasText: '飞' })).toBeVisible()
      const current = list.locator('.conv-item').filter({ hasText: 'Conveyor' }).filter({ hasNotText: '发布计划' }).filter({ hasNotText: 'TG' })
      await expect(current).toHaveAttribute('aria-pressed', 'true')
      await expect(page.getByRole('navigation', { name: '话题栏' })).toHaveCount(0)
      await noHorizontalScroll(page)
      await shot(page, 'conversation-list', width)
      await telegram.click()
      await expect(page.getByRole('heading', { name: '和 Conveyor 聊点什么？' })).toBeVisible()
      await showConversations(page)
      await current.click()
      await expect(page.getByRole('heading', { name: '本周服务器开销' })).toBeVisible()
    })

    test('draft in the composer survives switching agent and conversation', async ({ page }) => {
      const composer = await openChat(page, width)
      await composer.click()
      await composer.pressSequentially('明天上午十点发布 v2.3：')
      await composer.press('Shift+Enter')
      await composer.pressSequentially('1. 先在预览环境跑一遍冒烟测试')
      await composer.press('Shift+Enter')
      await composer.pressSequentially('2. 通过后再切流量，失败就回滚')
      const height = await composer.evaluate(node => node.getBoundingClientRect().height)
      expect(height).toBeGreaterThan(60)
      // Growing the box keeps the latest message in view (no stray "回到最新").
      await expect(page.locator('.chat-jump-latest')).toHaveCount(0)
      const stream = page.locator('.chat-panel-container .event-stream')
      expect(await stream.evaluate(node => node.scrollHeight - node.scrollTop - node.clientHeight)).toBeLessThan(4)
      await noHorizontalScroll(page)
      await shot(page, 'composer-draft', width)
      // Switch to another agent and back: the draft is still there.
      await switchAgent(page, finance)
      const financeBox = page.getByRole('textbox', { name: '给 Finance 发消息', exact: true })
      await expect(financeBox).toHaveValue('')
      await switchAgent(page, conveyor)
      await expect(composer).toHaveValue(/先在预览环境跑一遍冒烟测试/)
      // Another conversation has its own draft.
      await showConversations(page)
      await page.locator('.conv-item').filter({ hasText: '发布计划' }).click()
      await expect(page.getByRole('textbox', { name: '给 Conveyor 发消息', exact: true })).toHaveValue('')
      await showConversations(page)
      await page.locator('.conv-item').filter({ hasText: 'Conveyor' }).filter({ hasNotText: '发布计划' }).filter({ hasNotText: 'TG' }).click()
      await expect(page.getByRole('textbox', { name: '给 Conveyor 发消息', exact: true })).toHaveValue(/失败就回滚/)
    })

    test('new-message pill while reading history', async ({ page }) => {
      let reply: Route | undefined
      const composer = await openChat(page, width, { chat: route => { reply = route } })
      await composer.fill('顺便查一下今天的告警')
      await composer.press('Enter')
      await expect(page.getByRole('status').filter({ hasText: '正在思考…' })).toBeVisible()
      await expect.poll(() => Boolean(reply)).toBe(true)
      const stream = page.locator('.chat-panel-container .event-stream')
      await stream.evaluate(node => { node.scrollTo({ top: 0, behavior: 'instant' }); node.dispatchEvent(new Event('scroll')) })
      await expect(page.getByRole('button', { name: '回到最新' })).toBeVisible()
      await reply!.fulfill({ status: 200, contentType: 'text/event-stream', body: [
        `event: session\ndata: ${JSON.stringify({ session_id: conveyor.session_id })}\n\n`,
        `event: message\ndata: ${JSON.stringify({ text: '今天有 2 条告警，都已自动恢复：\n\n- 09:12 磁盘使用率 91%\n- 13:40 接口延迟升高' })}\n\n`,
        'event: done\ndata: {"outcome":"answered"}\n\n',
      ].join('') })
      const pill = page.getByRole('button', { name: '有新消息' })
      await expect(pill).toBeVisible()
      expect(await stream.evaluate(node => node.scrollTop)).toBe(0)
      await noHorizontalScroll(page)
      await shot(page, 'new-message-pill', width)
      await pill.click()
      await expect(page.getByText('今天有 2 条告警，都已自动恢复：')).toBeInViewport()
      await expect(pill).toBeHidden()
    })

    test('error state is short Chinese with retry and the draft kept', async ({ page }) => {
      let attempts = 0
      const composer = await openChat(page, width, { chat: async route => {
        attempts++
        // Hold the retry open so the in-flight state (one bubble) is observable
        // deterministically instead of racing the failure that removes it.
        if (attempts === 2) await new Promise(resolve => setTimeout(resolve, 1500))
        return route.fulfill({ status: 409, contentType: 'application/json',
          body: JSON.stringify({ error: 'chat tier is disabled (set CONVEYOR_CHAT_MODE and CONVEYOR_CHAT_*)' }) })
      } })
      await composer.fill('帮我总结一下本周的进展')
      await composer.press('Enter')
      const alert = page.getByRole('alert')
      await expect(alert).toContainText('对话模型还没有配置好，暂时无法回复。请在「设置」里检查模型配置。')
      await expect(alert.getByRole('button', { name: '重试' })).toBeVisible()
      await expect(alert.getByRole('button', { name: '关闭' })).toBeVisible()
      await expect(alert.locator('summary')).toHaveText('详情')
      await expect(alert.locator('details code')).toBeHidden()
      await expect(composer).toHaveValue('帮我总结一下本周的进展')
      expect(await page.locator('.agent-screen').innerText()).not.toMatch(ENGLISH)
      await noHorizontalScroll(page)
      await shot(page, 'error', width)
      // Retry resends the same words once, without duplicating the bubble.
      await alert.getByRole('button', { name: '重试' }).click()
      await expect.poll(() => attempts).toBe(2)
      await expect(page.locator('.transcript-message.role-user').filter({ hasText: '帮我总结一下本周的进展' })).toHaveCount(1)
      await expect(composer).toHaveValue('帮我总结一下本周的进展')
      await page.getByRole('alert').getByRole('button', { name: '关闭' }).click()
      await expect(page.getByRole('alert')).toHaveCount(0)
    })

    test('change card sits in the thread and apply goes through approval', async ({ page }) => {
      await page.setViewportSize({ width, height: width > 600 ? 900 : 844 })
      await fixture(page, { history: route => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({
        session_id: conveyor.session_id,
        messages: [
          ...history,
          { role: 'assistant', text: '', kind: 'change_card', created_at: iso(10), change_card: { job_id: 'job-9', files: 3, additions: 12, deletions: 4, state: 'done', outcome: '' } },
        ],
      }) }) })
      await page.route('**/api/jobs/job-9/apply', route => route.fulfill({
        status: 202, contentType: 'application/json',
        body: JSON.stringify({ approval: { id: 'ap-9', action: 'apply', status: 'pending' } }),
      }))
      await page.goto('/')
      const card = page.getByRole('region', { name: '改动' })
      await expect(card).toContainText('改了 3 个文件')
      await expect(card).toContainText('+12')
      await expect(card.getByRole('button', { name: '看差异' })).toBeVisible()
      await expect(card.getByRole('button', { name: '应用' })).toBeVisible()
      await expect(card.getByRole('button', { name: '丢弃' })).toBeVisible()
      await expect(card.getByRole('button', { name: '继续改' })).toBeVisible()
      await expect(page.getByRole('button', { name: '助手消息' })).toHaveCount(0)
      await expect(page.getByRole('button', { name: '委派记录' })).toHaveCount(0)
      if (width < 600) {
        for (const name of ['看差异', '应用', '丢弃', '继续改']) {
          const box = await card.getByRole('button', { name }).boundingBox()
          expect(box!.width).toBeGreaterThanOrEqual(40)
          expect(box!.height).toBeGreaterThanOrEqual(40)
        }
      }
      await card.getByRole('button', { name: '应用' }).click()
      await expect(card).toContainText('等你确认：在待处理里批准后才会写进项目。')
      // Asked once: no second 应用 while the approval waits.
      await expect(card.getByRole('button', { name: '应用' })).toHaveCount(0)
      await expect(card.getByRole('button', { name: '丢弃' })).toHaveCount(0)
      await noHorizontalScroll(page)
      await shot(page, 'change-card', width)
    })

    test('an applied change keeps its card and shows the result', async ({ page }) => {
      await page.setViewportSize({ width, height: width > 600 ? 900 : 844 })
      await fixture(page, { history: route => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({
        session_id: conveyor.session_id,
        messages: [
          ...history,
          { role: 'assistant', text: '', kind: 'change_card', created_at: iso(10), change_card: {
            job_id: 'job-8', files: 0, additions: 0, deletions: 0, state: 'completed',
            decision: 'applied', outcome: '已经应用到项目里。', detail: 'Applied 3 files to main',
          } },
        ],
      }) }) })
      await page.goto('/')
      const card = page.getByRole('region', { name: '改动' })
      await expect(card).toContainText('代码改动')
      await expect(card).toContainText('已经应用到项目里。')
      await expect(card.getByRole('button', { name: '应用' })).toHaveCount(0)
      await expect(card.getByRole('button', { name: '丢弃' })).toHaveCount(0)
      await expect(card.locator('summary')).toHaveText('技术细节')
      await expect(card.locator('details code')).toBeHidden()
      await noHorizontalScroll(page)
    })

    test('delegation card names who handed work to whom', async ({ page }) => {
      await page.setViewportSize({ width, height: width > 600 ? 900 : 844 })
      await fixture(page, { history: route => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({
        session_id: conveyor.session_id,
        messages: [
          ...history,
          { role: 'assistant', text: '', kind: 'delegation_card', created_at: iso(9), delegation_card: {
            from_agent: conveyor.id, to_agent: coder.id, from_name: 'Conveyor', to_name: 'Coder', status: 'leased',
            result: '三家云厂商的价格对比已经整理好',
          } },
          { role: 'assistant', text: '', kind: 'delegation_card', created_at: iso(8), delegation_card: {
            from_agent: conveyor.id, to_agent: researcher.id, from_name: 'Conveyor', to_name: 'Researcher', status: 'dead', result: '',
          } },
        ],
      }) }) })
      await page.goto('/')
      const running = page.getByRole('region', { name: '委派' }).first()
      await expect(running).toContainText('Conveyor 交给 Coder')
      await expect(running).toContainText('进行中')
      await running.getByText('查看结果').click()
      await expect(running.locator('pre')).toHaveText('三家云厂商的价格对比已经整理好')
      await expect(page.getByRole('region', { name: '委派' }).nth(1)).toContainText('已停止')
      await expect(page.getByRole('button', { name: '取消任务' })).toHaveCount(0)
      expect(await page.locator('.agent-screen').innerText()).not.toMatch(ENGLISH)
      await noHorizontalScroll(page)
      await shot(page, 'delegation-card', width)
    })

    test('free chat (Agents off) keeps 新会话 in the composer', async ({ page }) => {
      await page.setViewportSize({ width, height: width > 600 ? 900 : 844 })
      await fixture(page, { agentsOff: true })
      await page.goto('/')
      await openChatView(page)
      const composer = page.getByRole('textbox', { name: '给 Conveyor 发消息', exact: true })
      await expect(composer).toBeVisible()
      await expect(page.getByRole('heading', { name: '想聊点什么？' })).toBeVisible()
      const newChat = page.locator('.chat-composer').getByRole('button', { name: '新会话', exact: true })
      await expect(newChat).toBeVisible()
      await composer.fill('先记下来，稍后再发')
      await noHorizontalScroll(page)
      await shot(page, 'free-chat', width)
      await newChat.click()
      await expect(composer).toHaveValue('')
      await expect(composer).toBeFocused()
    })

    test('welcome state of a fresh conversation', async ({ page }) => {
      await openChat(page, width, { emptyHistory: true })
      await expect(page.getByRole('heading', { name: '和 Conveyor 聊点什么？' })).toBeVisible()
      await expect(page.getByText('高级：夜间任务（不用也能正常使用）')).toBeVisible()
      await noHorizontalScroll(page)
      await shot(page, 'welcome', width)
    })

    test('@助手名 addresses that assistant from the composer', async ({ page }) => {
      const composer = await openChat(page, width)
      await composer.fill('@')
      const mentions = page.getByRole('listbox', { name: '选择助手' })
      await expect(mentions.getByRole('option', { name: '@Finance' })).toBeVisible()
      await composer.fill('@Finance 看看这月的账单')
      await composer.press('Enter')
      const financeBox = page.getByRole('textbox', { name: '给 Finance 发消息', exact: true })
      await expect(financeBox).toBeVisible()
      await expect(financeBox).toHaveValue('看看这月的账单')
      await expect(page.getByRole('button', { name: '发送' })).toBeEnabled()
    })
  })
}

// The owner's phone (375px): record buttons and the topic rail are gone; the drawer lists conversations.
test('phone (375px): conversation list opens from the header and keeps tap targets', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 })
  await fixture(page)
  await page.goto('/')
  await expect(page.getByRole('textbox', { name: '给 Conveyor 发消息', exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: '本周服务器开销' })).toBeVisible()
  await expect(page.getByRole('button', { name: '助手消息' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: '委派记录' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: '其他记录' })).toHaveCount(0)
  await expect(page.locator('.chat-topic-rail')).toHaveCount(0)
  await showConversations(page)
  const created = page.getByRole('button', { name: '新建对话' })
  await expect(created).toBeVisible()
  const box = (await created.boundingBox())!
  expect(box.width).toBeGreaterThanOrEqual(40)
  expect(box.height).toBeGreaterThanOrEqual(40)
  await expect(page.locator('.conv-source').filter({ hasText: 'TG' })).toBeVisible()
  await noHorizontalScroll(page)
  await shot(page, 'conversation-list', 375)
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog', { name: '助手' })).toBeHidden()
  await expect(page.getByRole('textbox', { name: '给 Conveyor 发消息', exact: true })).toBeVisible()
})

test('phone (375px): select mode archives two conversations and keeps the main session', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 })
  const notesTopic = `web:web-console:topic-${'f'.repeat(32)}`
  await fixture(page, { extraConversations: [
    { id: 'c-notes', title: '会议纪要', origin_channel: 'web', session_id: notesTopic, agent_id: conveyor.id, agent_name: conveyor.name, agent_color: conveyor.color, preview: '纪要已经整理好', status: 'idle', is_root: false, last_activity: iso(30), last_failed: false },
  ] })
  await page.route('**/api/agent-conversations/archive', async route => {
    const body = route.request().postDataJSON() as { items: { agent_id: string; id: string }[] }
    expect(route.request().headers()['x-requested-with']).toBe('XMLHttpRequest')
    expect(body.items.map(item => item.id).sort()).toEqual(['c-notes', 'c-tg'])
    await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ archived: ['c-tg', 'c-notes'], skipped: [] }) })
  })
  await page.goto('/')
  await expect(page.getByRole('textbox', { name: '给 Conveyor 发消息', exact: true })).toBeVisible()
  await showConversations(page)
  const before = await page.locator('.conv-item').count()
  await page.getByRole('button', { name: '选择', exact: true }).click()
  const root = page.getByRole('checkbox', { name: '选择 Conveyor · 主会话', disabled: true })
  await expect(root).toBeDisabled()
  await expect(root.locator('..')).toHaveAttribute('title', '主会话不能归档')
  const plan = page.getByRole('checkbox', { name: '选择 Conveyor · 发布计划' })
  await expect(plan).toBeDisabled()
  await expect(plan.locator('..')).toHaveAttribute('title', '正在运行，不能归档')
  const topic = page.getByRole('checkbox', { name: '选择 Conveyor · 主会话', disabled: false })
  const notes = page.getByRole('checkbox', { name: '选择 Conveyor · 会议纪要' })
  const box = (await topic.boundingBox())!
  expect(box.width).toBeGreaterThanOrEqual(40)
  expect(box.height).toBeGreaterThanOrEqual(40)
  await topic.click()
  await notes.click()
  await expect(topic).toBeChecked()
  await expect(notes).toBeChecked()
  await expect(page.getByText('已选 2 个')).toBeVisible()
  await expect(page.locator('.agent-edit-btn')).toHaveCount(0)
  await page.getByRole('button', { name: '归档', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: '归档对话' })
  await expect(dialog).toContainText('2')
  await expect(dialog).toContainText('记录会保留，只是从列表里移除')
  await dialog.getByRole('button', { name: '确认归档' }).click()
  await expect(page.locator('.conv-item')).toHaveCount(before - 2)
  await expect(page.locator('.conv-source').filter({ hasText: 'TG' })).toHaveCount(0)
  await expect(page.locator('.conv-item').filter({ hasText: '会议纪要' })).toHaveCount(0)
  await expect(page.locator('.conv-item').filter({ hasText: '发布计划' })).toHaveCount(1)
  await expect(root).toBeDisabled()
})

test.describe('resume long-running jobs', () => {
    test('shows status row and disappears after completion', async ({ page }) => {
        const userText = '找出 /opt/conveyor 里最大的 5 个子目录，各多大'
        const historyWithUser = [
            ...history.slice(0, -1),
            { role: 'user', text: userText, origin_channel: 'web', created_at: iso(1) },
        ]
        const historyWithAssistant = [
            ...historyWithUser,
            { role: 'assistant', text: '5 个子目录分别是...', origin_channel: 'web', created_at: iso(0) },
        ]

        let requestCount = 0
        await fixture(page, {
            jobs: route => route.fulfill({ status: 200, contentType: 'application/json',
                body: JSON.stringify({ jobs: [{ id: 'j1', channel: 'web', state: 'running', metadata: { original_text: userText } }] })
            }),
            history: route => {
                requestCount++
                if (requestCount === 1) {
                    return route.fulfill({ status: 200, contentType: 'application/json',
                        body: JSON.stringify({ session_id: conveyor.session_id, messages: historyWithUser })
                    })
                }
                return route.fulfill({ status: 200, contentType: 'application/json',
                    body: JSON.stringify({ session_id: conveyor.session_id, messages: historyWithAssistant })
                })
            }
        })
        await page.goto('/')
        
        await expect(page.getByText('还在回复，好了会自动显示…')).toBeVisible()
        await expect(page.getByText('5 个子目录分别是...')).toBeVisible({ timeout: 10000 })
        await expect(page.getByText('还在回复，好了会自动显示…')).toBeHidden()
    })

    test('no row if no running job', async ({ page }) => {
        const userText = '找出 /opt/conveyor 里最大的 5 个子目录，各多大'
        const historyWithUser = [
            ...history.slice(0, -1),
            { role: 'user', text: userText, origin_channel: 'web', created_at: iso(1) },
        ]

        await page.clock.install()
        await fixture(page, {
            jobs: route => route.fulfill({ status: 200, contentType: 'application/json',
                body: JSON.stringify({ jobs: [] })
            }),
            history: route => route.fulfill({ status: 200, contentType: 'application/json',
                body: JSON.stringify({ session_id: conveyor.session_id, messages: historyWithUser })
            })
        })
        await page.goto('/')
        await expect(page.getByText(userText)).toBeVisible()
        const pollResponse = page.waitForResponse(res => new URL(res.url()).pathname === '/api/jobs')
        await page.clock.runFor(3500)
        await pollResponse
        await expect(page.getByText('还在回复，好了会自动显示…')).toHaveCount(0)
    })

    test('no row if last message is assistant', async ({ page }) => {
        await page.clock.install()
        await fixture(page, {
            jobs: route => route.fulfill({ status: 200, contentType: 'application/json',
                body: JSON.stringify({ jobs: [{ id: 'j1', channel: 'web', state: 'running' }] })
            })
        })
        await page.goto('/')
        await expect(page.getByRole('textbox', { name: '给 Conveyor 发消息', exact: true })).toBeVisible()
        const pollResponse = page.waitForResponse(res => new URL(res.url()).pathname === '/api/jobs')
        await page.clock.runFor(3500)
        await pollResponse
        await expect(page.getByText('还在回复，好了会自动显示…')).toHaveCount(0)
    })
})

test('footnote in a long conversation does not create hidden overflow or move the composer', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 800 })
  const sessionId = 'web:web-console:webchat-footnote'
  const filler = '这是一段很长的回复内容，用来把对话撑出滚动条。'.repeat(8)
  const messages = [
    ...Array.from({ length: 12 }, (_, i) => [
      { role: 'user', text: `第 ${i + 1} 轮问题：请概述一下最近的变更和风险点。`, origin_channel: 'web', created_at: iso(120 - i * 4) },
      { role: 'assistant', text: filler, origin_channel: 'web', created_at: iso(119 - i * 4) },
    ]).flat(),
    { role: 'user', text: '给个出处', origin_channel: 'web', created_at: iso(2) },
    { role: 'assistant', text: '结论在这里[^1]。\n\n[^1]: 出处说明。', origin_channel: 'web', created_at: iso(1) },
  ]
  await fixture(page, {
    agentsOff: true,
    history: route => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({
      session_id: sessionId,
      messages,
    }) }),
  })
  await page.route('**/api/sessions', route => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify({ sessions: [{
      id: sessionId,
      channel: 'web',
      title: '出处',
      operator_id: 'web-console',
      created_at: iso(120),
      last_activity: iso(1),
      message_count: messages.length,
      job_count: 0,
    }] }),
  }))
  await page.goto('/#chat')
  await page.getByText('出处', { exact: true }).first().click()
  const composerBox = page.locator('.chat-composer-box, .composer').first()
  await expect(composerBox).toBeVisible()
  await expect(page.locator('#footnote-label')).toBeAttached()
  const ref = page.locator('a[data-footnote-ref], sup a').last()
  const stream = page.locator('.chat-panel-container .event-stream')
  expect(await stream.evaluate(el => el.scrollHeight - el.clientHeight)).toBeGreaterThan(0)
  const column = page.locator('.stream-chat-column')
  expect(await column.evaluate(el => el.scrollHeight - el.clientHeight)).toBe(0)
  const composerTopBefore = await composerBox.evaluate(el => el.getBoundingClientRect().top)
  await ref.click()
  expect(await column.evaluate(el => el.scrollTop)).toBe(0)
  expect(await composerBox.evaluate(el => el.getBoundingClientRect().top)).toBe(composerTopBefore)
})

async function installControlledChatStream(page: Page) {
  await page.addInitScript(() => {
    const nativeFetch = window.fetch.bind(window)
    const enc = new TextEncoder()
    let controller: ReadableStreamDefaultController<Uint8Array> | null = null
    const win = window as unknown as {
      __chatStream: { push: (chunk: string) => void; close: () => void; ready: () => boolean }
    }
    win.__chatStream = {
      push: (chunk: string) => { controller?.enqueue(enc.encode(chunk)) },
      close: () => { try { controller?.close() } catch { /* already closed */ } },
      ready: () => controller !== null,
    }
    window.fetch = (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
      const method = (init?.method || (input instanceof Request ? input.method : 'GET')).toUpperCase()
      if (new URL(url, location.origin).pathname === '/api/chat' && method === 'POST') {
        const stream = new ReadableStream<Uint8Array>({ start: c => { controller = c } })
        return Promise.resolve(new Response(stream, { status: 200, headers: { 'content-type': 'text/event-stream' } }))
      }
      return nativeFetch(input, init)
    }
  })
}

const pushSse = (page: Page, event: string, data: unknown) =>
  page.evaluate(([name, payload]) => {
    const win = window as unknown as { __chatStream: { push: (chunk: string) => void } }
    win.__chatStream.push(`event: ${name}\ndata: ${JSON.stringify(payload)}\n\n`)
  }, [event, data] as const)

const closeSse = (page: Page) =>
  page.evaluate(() => {
    const win = window as unknown as { __chatStream: { close: () => void } }
    win.__chatStream.close()
  })

test.describe('stop running chat job', () => {
  test('shows 停止 after job event, posts cancel once, shows calm notice after reload', async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 })
    await installControlledChatStream(page)
    const cancelCalls: string[] = []
    let releaseCancel!: () => void
    const cancelGate = new Promise<void>(resolve => { releaseCancel = resolve })
    let cancelled = false

    await fixture(page, {
      history: route => route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          session_id: conveyor.session_id,
          messages: cancelled
            ? [...history, { role: 'user', text: '跑一个长命令', origin_channel: 'web', created_at: iso(1) }, { role: 'assistant', text: '已停止。', kind: 'notice', created_at: iso(0) }]
            : history,
        }),
      }),
    })
    await page.route('**/api/jobs/*/cancel', async route => {
      cancelCalls.push(new URL(route.request().url()).pathname)
      await cancelGate
      cancelled = true
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ok: true, message: 'Cancellation requested' }) })
    })

    await page.goto('/')
    const composer = page.getByRole('textbox', { name: '给 Conveyor 发消息', exact: true })
    await composer.fill('跑一个长命令')
    await composer.press('Enter')

    await expect.poll(() => page.evaluate(() => (window as unknown as { __chatStream: { ready: () => boolean } }).__chatStream.ready())).toBe(true)
    await expect(page.getByRole('status').filter({ hasText: '正在思考…' })).toBeVisible()
    await expect(page.getByRole('button', { name: '停止' })).toHaveCount(0)

    await pushSse(page, 'session', { session_id: conveyor.session_id })
    await pushSse(page, 'job', { job_id: 'q-stop-1' })

    const stopBtn = page.getByRole('button', { name: '停止' })
    await expect(stopBtn).toBeVisible()
    const box = (await stopBtn.boundingBox())!
    expect(box.height).toBeGreaterThanOrEqual(40)
    await expect(stopBtn).toHaveClass(/shell-button/)

    // Streaming answer also keeps the 停止 button beside the status label.
    await pushSse(page, 'delta', { text: '正在执行步骤 1…' })
    await expect(page.locator('.live-streaming').getByRole('button', { name: '停止' })).toBeVisible()

    // Clicking twice posts cancel only once.
    await stopBtn.click()
    const stoppingBtn = page.getByRole('button', { name: '正在停止…' })
    await expect(stoppingBtn).toBeDisabled()
    await stoppingBtn.click({ force: true })
    await expect.poll(() => cancelCalls).toEqual(['/api/jobs/q-stop-1/cancel'])

    releaseCancel()
    await pushSse(page, 'message', { text: '已停止。', kind: 'notice' })
    await pushSse(page, 'done', { outcome: 'answered' })
    await closeSse(page)

    await expect(page.getByRole('button', { name: /停止/ })).toHaveCount(0)
    await expect(page.getByRole('alert')).toHaveCount(0)
    await expect(page.locator('.chat-system-notice').filter({ hasText: '已停止。' })).toBeVisible()

    await page.reload()
    await expect(page.locator('.chat-system-notice').filter({ hasText: '已停止。' })).toBeVisible()
    await expect(page.getByRole('alert')).toHaveCount(0)
  })

  test('refused cancel (409) shows Chinese inline error and keeps the run going', async ({ page }) => {
    await installControlledChatStream(page)
    await fixture(page)
    await page.route('**/api/jobs/q-refuse/cancel', route => route.fulfill({
      status: 409,
      contentType: 'application/json',
      body: JSON.stringify({ ok: false, message: 'Running job has no live execution owner yet.' }),
    }))

    await page.goto('/')
    const composer = page.getByRole('textbox', { name: '给 Conveyor 发消息', exact: true })
    await composer.fill('再跑一个任务')
    await composer.press('Enter')

    await expect.poll(() => page.evaluate(() => (window as unknown as { __chatStream: { ready: () => boolean } }).__chatStream.ready())).toBe(true)
    await pushSse(page, 'session', { session_id: conveyor.session_id })
    await pushSse(page, 'job', { job_id: 'q-refuse' })

    const stopBtn = page.getByRole('button', { name: '停止' })
    await stopBtn.click()

    const alert = page.getByRole('alert')
    await expect(alert).toContainText('暂时无法停止这个任务，请稍后再试')
    await expect(alert.getByRole('button', { name: '重试' })).toHaveCount(0)
    // Run goes on: status row and enabled 停止 button stay visible.
    await expect(page.getByRole('status').filter({ hasText: '正在思考…' })).toBeVisible()
    await expect(page.getByRole('button', { name: '停止' })).toBeEnabled()

    await pushSse(page, 'message', { text: '已经完成了' })
    await pushSse(page, 'done', { outcome: 'answered' })
    await closeSse(page)
    await expect(page.getByText('已经完成了')).toBeVisible()
    await expect(page.getByRole('button', { name: /停止/ })).toHaveCount(0)
  })

  test('no 停止 button when no job event came', async ({ page }) => {
    await installControlledChatStream(page)
    await fixture(page)

    await page.goto('/')
    const composer = page.getByRole('textbox', { name: '给 Conveyor 发消息', exact: true })
    await composer.fill('普通聊天')
    await composer.press('Enter')

    await expect.poll(() => page.evaluate(() => (window as unknown as { __chatStream: { ready: () => boolean } }).__chatStream.ready())).toBe(true)
    await pushSse(page, 'session', { session_id: conveyor.session_id })
    await pushSse(page, 'delta', { text: '你好！' })

    await expect(page.locator('.live-streaming').getByText('你好！')).toBeVisible()
    await expect(page.getByRole('button', { name: /停止/ })).toHaveCount(0)

    await pushSse(page, 'message', { text: '你好！' })
    await pushSse(page, 'done', { outcome: 'answered' })
    await closeSse(page)
  })

  test('done{outcome:"background"} keeps a working 停止 button and clears when the job ends', async ({ page }) => {
    await page.clock.install({ time: new Date(now) })
    await installControlledChatStream(page)
    let jobRunning = true
    const cancelCalls: string[] = []
    await fixture(page, {
      jobs: route => route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          jobs: jobRunning ? [{
            id: 'q-bg-1',
            channel: 'web',
            operator_id: 'web-console',
            chat_id: 'agent-default',
            state: 'running',
            metadata: { session_id: conveyor.session_id, original_text: '跑很久的任务' },
          }] : [],
        }),
      }),
      history: route => route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          session_id: conveyor.session_id,
          messages: jobRunning
            ? [...history, { role: 'user', text: '跑很久的任务', origin_channel: 'web', created_at: iso(0) }]
            : [
              ...history,
              { role: 'user', text: '跑很久的任务', origin_channel: 'web', created_at: iso(0) },
              { role: 'assistant', text: '已停止。', kind: 'notice', created_at: iso(0) },
            ],
        }),
      }),
    })
    await page.route('**/api/jobs/*/cancel', route => {
      cancelCalls.push(new URL(route.request().url()).pathname)
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ok: true, message: 'Cancellation requested' }) })
    })

    await page.goto('/')
    const composer = page.getByRole('textbox', { name: '给 Conveyor 发消息', exact: true })
    await composer.fill('跑很久的任务')
    await composer.press('Enter')

    await expect.poll(() => page.evaluate(() => (window as unknown as { __chatStream: { ready: () => boolean } }).__chatStream.ready())).toBe(true)
    await pushSse(page, 'session', { session_id: conveyor.session_id })
    await pushSse(page, 'job', { job_id: 'q-bg-1' })
    await pushSse(page, 'message', { text: '任务还在后台执行，完成后结果会出现在这段对话里（刷新即可看到），不用重发。' })
    await pushSse(page, 'done', { outcome: 'background' })
    await closeSse(page)

    const statusRow = page.getByRole('status').filter({ hasText: '还在回复，好了会自动显示…' })
    await expect(statusRow).toBeVisible()
    await expect(composer).toBeEnabled()

    // Even after a poll tick while the last non-notice message is the background note, 停止 stays.
    await page.clock.fastForward(3_100)
    const stopBtn = statusRow.getByRole('button', { name: '停止' })
    await expect(stopBtn).toBeVisible()
    await stopBtn.click()
    await expect.poll(() => cancelCalls).toEqual(['/api/jobs/q-bg-1/cancel'])
    await expect(statusRow.getByRole('button', { name: '正在停止…' })).toBeDisabled()

    jobRunning = false
    await page.clock.fastForward(3_100)
    await expect(statusRow).toHaveCount(0)
    await expect(page.getByRole('button', { name: /停止/ })).toHaveCount(0)
    await expect(page.locator('.chat-system-notice').filter({ hasText: '已停止。' })).toBeVisible()
  })

  test('done{outcome:"queued"} keeps a working 停止 button and clears when the job ends', async ({ page }) => {
    await page.clock.install({ time: new Date(now) })
    await installControlledChatStream(page)
    let jobActive = true
    const cancelCalls: string[] = []
    await fixture(page, {
      jobs: route => route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          jobs: jobActive ? [{
            id: 'q-queued-1',
            channel: 'web',
            operator_id: 'web-console',
            chat_id: 'agent-default',
            state: 'queued',
            metadata: { session_id: conveyor.session_id, original_text: '排队的任务' },
          }] : [],
        }),
      }),
      history: route => route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          session_id: conveyor.session_id,
          messages: jobActive
            ? [...history, { role: 'user', text: '排队的任务', origin_channel: 'web', created_at: iso(0) }]
            : [
              ...history,
              { role: 'user', text: '排队的任务', origin_channel: 'web', created_at: iso(0) },
              { role: 'assistant', text: '已停止。', kind: 'notice', created_at: iso(0) },
            ],
        }),
      }),
    })
    await page.route('**/api/jobs/*/cancel', route => {
      cancelCalls.push(new URL(route.request().url()).pathname)
      jobActive = false
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ok: true, message: 'Cancelled' }) })
    })

    await page.goto('/')
    const composer = page.getByRole('textbox', { name: '给 Conveyor 发消息', exact: true })
    await composer.fill('排队的任务')
    await composer.press('Enter')

    await expect.poll(() => page.evaluate(() => (window as unknown as { __chatStream: { ready: () => boolean } }).__chatStream.ready())).toBe(true)
    await pushSse(page, 'session', { session_id: conveyor.session_id })
    await pushSse(page, 'job', { job_id: 'q-queued-1' })
    await pushSse(page, 'message', { text: '⏳ 任务已排队\n队列位置: 1/1\n队列 ID: q-queued-1' })
    await pushSse(page, 'done', { outcome: 'queued' })
    await closeSse(page)

    const statusRow = page.getByRole('status').filter({ hasText: '还在回复，好了会自动显示…' })
    await expect(statusRow).toBeVisible()
    await statusRow.getByRole('button', { name: '停止' }).click()
    await expect.poll(() => cancelCalls).toEqual(['/api/jobs/q-queued-1/cancel'])

    await page.clock.fastForward(3_100)
    await expect(statusRow).toHaveCount(0)
    await expect(page.locator('.chat-system-notice').filter({ hasText: '已停止。' })).toBeVisible()
  })

  test('reload with a running job of this conversation shows 停止 and clears when it ends', async ({ page }) => {
    await page.clock.install({ time: new Date(now) })
    let jobRunning = true
    const cancelCalls: string[] = []
    await fixture(page, {
      jobs: route => route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          jobs: jobRunning ? [
            {
              id: 'q-other-chat',
              channel: 'web',
              operator_id: 'web-console',
              chat_id: 'agent-7c1d2e3f4a',
              state: 'running',
              metadata: { session_id: finance.session_id, original_text: '跑很久的任务' },
            },
            {
              id: 'q-mine-reload',
              channel: 'web',
              operator_id: 'web-console',
              chat_id: 'agent-default',
              state: 'running',
              metadata: { session_id: conveyor.session_id, original_text: '跑很久的任务' },
            },
          ] : [],
        }),
      }),
      history: route => route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          session_id: conveyor.session_id,
          messages: jobRunning
            ? [
              ...history,
              { role: 'user', text: '跑很久的任务', origin_channel: 'web', created_at: iso(1) },
              { role: 'assistant', text: '⏳ 任务已排队\n队列 ID: q-mine-reload', kind: 'status', created_at: iso(1) },
            ]
            : [
              ...history,
              { role: 'user', text: '跑很久的任务', origin_channel: 'web', created_at: iso(1) },
              { role: 'assistant', text: '后台任务已完成。', created_at: iso(0) },
            ],
        }),
      }),
    })
    await page.route('**/api/jobs/*/cancel', route => {
      cancelCalls.push(new URL(route.request().url()).pathname)
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ok: true, message: 'Cancellation requested' }) })
    })

    await page.goto('/')
    const statusRow = page.getByRole('status').filter({ hasText: '还在回复，好了会自动显示…' })
    await expect(statusRow).toBeVisible()
    await statusRow.getByRole('button', { name: '停止' }).click()
    await expect.poll(() => cancelCalls).toEqual(['/api/jobs/q-mine-reload/cancel'])

    jobRunning = false
    await page.clock.fastForward(3_100)
    await expect(statusRow).toHaveCount(0)
    await expect(page.getByText('后台任务已完成。')).toBeVisible()
  })

  test('another conversation running job shows no 停止 button', async ({ page }) => {
    await fixture(page, {
      jobs: route => route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          jobs: [{
            id: 'q-other-only',
            channel: 'web',
            operator_id: 'web-console',
            chat_id: 'agent-7c1d2e3f4a',
            state: 'running',
            metadata: { session_id: finance.session_id, original_text: '跑很久的任务' },
          }],
        }),
      }),
      history: route => route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          session_id: conveyor.session_id,
          messages: [
            ...history,
            { role: 'user', text: '跑很久的任务', origin_channel: 'web', created_at: iso(1) },
          ],
        }),
      }),
    })

    await page.goto('/')
    await expect(page.getByText('跑很久的任务')).toBeVisible()
    await expect(page.getByRole('status').filter({ hasText: '还在回复，好了会自动显示…' })).toHaveCount(0)
    await expect(page.getByRole('button', { name: /停止/ })).toHaveCount(0)
  })
})
