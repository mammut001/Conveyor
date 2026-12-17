import { expect, test, type Page, type Route } from '@playwright/test'
import { openModelSettings, openPage } from './helpers'

const TOKEN = 'b1-calm-shell-e2e-token-not-a-secret-01'
const DESKTOP = { width: 1400, height: 900 }
const PHONE = { width: 390, height: 844 }

type FixtureOptions = {
  mobileUI?: boolean
  approvalCount?: number
}

async function installCalmShellApi(page: Page, options: FixtureOptions = {}) {
  const approvalCount = options.approvalCount ?? 0
  await page.addInitScript(token => {
    sessionStorage.setItem('conveyor-token', token)
  }, TOKEN)

  await page.route('**/api/**', async (route: Route) => {
    const url = new URL(route.request().url())
    const path = decodeURIComponent(url.pathname)
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })

    if (path === '/api/system/status') {
      return json({
        uptime_seconds: 86_400,
        load_average: [0.42, 0.37, 0.31],
        cpu_count: 4,
        memory: { total: 8_589_934_592, available: 4_294_967_296 },
        disk: { total: 107_374_182_400, used: 64_424_509_440, free: 42_949_672_960 },
        queue: { depth: 0, paused: false, states: { running: 0, queued: 0, completed: 12, failed: 0 } },
        channels: { telegram: { configured: true }, feishu: { configured: false } },
        nodes: [],
        features: {
          agents: true,
          agent_supervisor: true,
          long_term_memory: true,
          routines: true,
          teammate: true,
          workers: true,
          live_screen: true,
          mobile_ui: Boolean(options.mobileUI),
          approval_inbox: approvalCount > 0,
          skills: false,
          workflows: false,
          mcp: false,
        },
      })
    }
    if (path === '/api/agents') {
      return json({
        enabled: true,
        agents: [
          {
            id: 'default',
            name: 'Conveyor',
            color: '#bd5c40',
            is_default: true,
            session_id: 'web:web-console:agent-default',
            instructions: '默认助手',
            workspace_path: '',
            status: 'idle',
            last_message: '你好！',
            last_message_role: 'assistant',
            last_activity: new Date().toISOString(),
            message_count: 2,
          },
        ],
      })
    }
    if (path === '/api/nodes') return json({ nodes: [] })
    if (path === '/api/approvals') return json({ approvals: [] })
    if (path === '/api/computer/status') return json({ armed: false, arm_remaining_seconds: 0, active_task: null, screenshots: [] })
    if (path === '/api/agent-screens/config') return json({ error: 'not found' }, 404)
    if (path === '/api/agent-conversations') return json({ conversations: [{ id: 'default', title: '默认会话', origin_channel: 'web', session_id: 'web:web-console:agent-default' }] })
    if (/^\/api\/agents\/[^/]+\/library$/.test(path)) return json({ jobs: [], routines: [], memory: { profile: 0, log: 0 }, screenshots: [] })
    if (path === '/api/inbox') return json({ unread: 3, items: [] })
    if (path === '/api/supervisor/goals') return json({ goals: [] })
    if (path === '/api/supervisor/repositories') return json({ repositories: [] })
    if (path === '/api/supervisor/workers/summary') return json({ workers: [] })
    if (path === '/api/approval-inbox') return json({ items: [], counts: { total: approvalCount } })
    if (path === '/api/workers') return json({ enabled: true, active: 'codex', install_enabled: false, workers: [], switch_log: [] })
    if (path === '/api/sessions') return json({ sessions: [] })
    if (path === '/api/jobs') return json({ jobs: [] })
    if (path === '/api/memory') return json({ items: [], counts: { profile: 0, facts: 0, log: 0 }, shared: false, profile_cap: 20 })
    if (path === '/api/routines') return json({ routines: [] })
    if (path === '/api/teammate/status') {
      return json({
        enabled: true, is_paused: false, paused_until: null, muted_sources: [],
        interval_seconds: 300, cooldown_seconds: 1800, last_patrol_at: null,
        total_alerts_count: 0, recent_alerts: [], monitored_services: [],
        thresholds: { disk_pct: 85, disk_gb: 5, load_ratio: 1.5, error_burst: 20 },
        status_text: '值守中',
      })
    }
    if (path === '/api/secrets') return json({ items: [] })
    if (path === '/api/browser/approvals') return json({ kill_switch: false, approvals: [] })
    if (path === '/api/browser/egress') return json({ requests: [] })
    if (path === '/api/screen/status') return json({ enabled: false, available: false })
    if (path === '/api/takeover/status') return json({ available: false })
    if (path === '/api/chat/history') return json({ session_id: url.searchParams.get('session_id'), messages: [] })
    if (path === '/api/config/provider') {
      return json({
        config: {
          provider_id: 'deepseek',
          provider_name: 'DeepSeek',
          model: 'deepseek-chat',
          reasoning_effort: 'minimal',
          base_url: 'https://api.deepseek.com/v1',
          wire_api: 'chat',
          env_key: 'DEEPSEEK_API_KEY',
          api_key_configured: true,
          api_key_hint: '…1234',
        },
      })
    }
    return json({})
  })
}

// Configuration pages inside 设置, in menu order (grouped 助手 / 能力 / 安全).
const EXPECTED_SETTINGS = [
  { label: '记忆', desc: '助手长期记住你的偏好和背景', hash: '#memory' },
  { label: '值守', desc: '全天候值守，发现问题及时提醒', hash: '#teammate' },
  { label: '执行者', desc: '写代码的 AI 工具，以及它们能不能用', hash: '#workers' },
  { label: '网站授权', desc: '允许助手访问和登录的网站', hash: '#browser' },
  { label: '密钥', desc: '只供助手使用的私密凭据', hash: '#secrets' },
] as const

test('desktop top bar shows 对话/工作/待处理 (+设置, 锁定); 设置 lists 模型与理解指令 and the configuration pages', async ({ page }) => {
  await page.setViewportSize(DESKTOP)
  await installCalmShellApi(page)
  await page.goto('/')

  const nav = page.getByRole('navigation', { name: '主导航' })
  await expect(nav.getByRole('button')).toHaveText(['对话', '工作', /^待处理\s*3$/])
  const topbar = page.locator('header.topbar')
  const settingsBtn = topbar.getByRole('button', { name: '设置' })
  await expect(settingsBtn).toBeVisible()
  await expect(topbar.getByRole('button', { name: '锁定' })).toBeVisible()

  // 设置 opens a menu: 模型与理解指令 first, then the pages with one-line Chinese descriptions.
  await settingsBtn.click()
  const menu = page.locator('#shell-nav-menu')
  await expect(menu).toBeVisible()
  await expect(menu.locator('.shell-nav-menu-title')).toHaveText(['模型与理解指令', ...EXPECTED_SETTINGS.map(item => item.label)])
  await expect(menu.locator('.shell-nav-menu-desc').nth(1)).toHaveText(EXPECTED_SETTINGS[0].desc)

  // Clicking a page navigates there and marks 设置 as active.
  await menu.getByRole('button', { name: '执行者', exact: true }).click()
  await expect(page).toHaveURL(/#workers$/)
  await expect(menu).toBeHidden()
  await expect(settingsBtn).toHaveClass(/active/)

  // 工作 is one list. 项目 and 任务 are rows and hashes, not tabs.
  await nav.getByRole('button', { name: '工作' }).click()
  await expect(page).toHaveURL(/#code$/)
  await expect(page.locator('.shell-subnav')).toHaveCount(0)
  await expect(page.getByRole('region', { name: '工作' })).toBeVisible()
  await openPage(page, '任务')
  await expect(page).toHaveURL(/#tasks$/)
  await expect(nav.getByRole('button', { name: '工作' })).toHaveAttribute('aria-current', 'page')

  // Helper navigates cleanly to another configuration page.
  await openPage(page, '网站授权')
  await expect(page).toHaveURL(/#browser$/)
})

test('phone 更多 sheet lists the configuration pages in the same order, and 待处理 adds up its badges', async ({ page }) => {
  await page.setViewportSize(PHONE)
  await installCalmShellApi(page, { mobileUI: true, approvalCount: 4 })
  await page.goto('/')

  const bottom = page.getByRole('navigation', { name: '底部导航' })
  // 待处理 = 收件箱 3 + 审批 4.
  await expect(bottom.getByRole('button')).toHaveText(['对话', '工作', '7待处理', '更多'])
  await bottom.getByRole('button', { name: /更多/ }).click()

  const sheet = page.getByRole('dialog', { name: '更多' })
  await expect(sheet).toBeVisible()
  await expect(sheet.locator('.mobile-sheet-items').first().locator('.mobile-sheet-title')).toHaveText(EXPECTED_SETTINGS.map(item => item.label))
  await expect(sheet.locator('.mobile-sheet-desc')).toHaveText(EXPECTED_SETTINGS.map(item => item.desc))

  await page.setViewportSize(DESKTOP)
  await expect(page.getByRole('navigation', { name: '主导航' }).getByRole('button', { name: /待处理/ }).locator('.shell-nav-badge')).toHaveText('7')
})

test('#memory deep link marks 设置 active', async ({ page }) => {
  await page.setViewportSize(DESKTOP)
  await installCalmShellApi(page)
  await page.goto('/#memory')

  const settingsBtn = page.locator('header.topbar').getByRole('button', { name: '设置' })
  await expect(settingsBtn).toHaveClass(/active/)
  await expect(settingsBtn).toHaveAttribute('aria-current', 'page')
  await expect(page.locator('.kn-memory')).toBeVisible()
})

test('对话 right rail is collapsed by default, remembers choice, and moves 系统 box to 设置「这台服务器」', async ({ page }) => {
  await page.setViewportSize(DESKTOP)
  await installCalmShellApi(page)
  await page.goto('/#chat')

  const panel = page.locator('aside.context-panel')
  const toggle = page.getByRole('button', { name: '详情' })
  await expect(panel).toBeHidden()
  await expect(toggle).toHaveAttribute('aria-expanded', 'false')

  // Expanding 对话 rail persists per browser and contains no 系统 / 负载 box.
  await toggle.click()
  await expect(panel).toBeVisible()
  await expect(toggle).toHaveAttribute('aria-expanded', 'true')
  await expect(panel).not.toContainText('负载')
  await expect(panel).not.toContainText('可用内存')
  await expect(panel.locator('.context-section--system')).toHaveCount(0)
  expect(await page.evaluate(() => localStorage.getItem('conveyor-chat-context-panel'))).toBe('open')

  await page.reload()
  await expect(panel).toBeVisible()
  await toggle.click()
  await expect(panel).toBeHidden()
  expect(await page.evaluate(() => localStorage.getItem('conveyor-chat-context-panel'))).toBe('closed')

  // 系统 information lives inside 设置 under 「这台服务器」.
  await openModelSettings(page)
  const serverSection = page.getByRole('dialog').locator('.server-status-section')
  await expect(serverSection).toBeVisible()
  await expect(serverSection.getByRole('heading', { name: '这台服务器' })).toBeVisible()
  await expect(serverSection).toContainText('负载')
  await expect(serverSection).toContainText('0.42')
  await expect(serverSection).toContainText('可用内存')
  await expect(serverSection).toContainText('可用磁盘')
  await expect(serverSection).toContainText('Telegram 已配置')
  await expect(serverSection).toContainText('飞书 未配置')
})
