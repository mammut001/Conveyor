import { expect, test, type Page, type Route } from '@playwright/test'

const TOKEN = 'settings-lazy-e2e-token'
const SESSION_ID = 'web:web-console:agent-default'
const CONVEYOR_AGENT = {
  id: 'default',
  name: 'Conveyor',
  color: '#bd5c40',
  is_default: true,
  session_id: SESSION_ID,
  instructions: '负责日常运维和发布。',
  workspace_path: '',
  status: 'idle',
  last_message: '',
  message_count: 1,
}

type HistoryItem = {
  role: 'user' | 'assistant'
  text: string
  kind?: string
  origin_channel?: string
  created_at?: string
}

function holdChunk(page: Page) {
  let release!: () => void
  const gate = new Promise<void>(resolve => { release = resolve })
  let requests = 0
  const ready = page.route('**/assets/ProviderSettings-*.js', async (route: Route) => {
    requests += 1
    await gate
    await route.continue()
  })
  return {
    ready,
    release,
    count: () => requests,
  }
}

async function installApi(
  page: Page,
  options: { preauthenticated?: boolean; history?: HistoryItem[]; deciderUnhealthy?: boolean } = {},
) {
  if (options.preauthenticated) {
    await page.addInitScript((value: string) => {
      localStorage.setItem('conveyor-token', value)
    }, TOKEN)
  }

  await page.route('**/api/**', async (route: Route) => {
    const req = route.request()
    const url = new URL(req.url())
    const path = url.pathname
    const json = (value: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(value) })

    if (path === '/api/events/stream') {
      return route.fulfill({ status: 200, headers: { 'content-type': 'text/event-stream' }, body: '' })
    }
    if (path === '/api/system/status') {
      return json({
        uptime_seconds: 60,
        load_average: [0.1, 0.1, 0.1],
        cpu_count: 4,
        memory: { total: 8_000_000_000, available: 4_000_000_000 },
        disk: { total: 100_000_000_000, used: 20_000_000_000, free: 80_000_000_000 },
        queue: { depth: 0, paused: false, states: {} },
        channels: { telegram: { configured: false }, feishu: { configured: false } },
        nodes: [],
        features: {
          agents: true,
          long_term_memory: true,
          routines: true,
          teammate: true,
          agent_supervisor: true,
          chat_model_configured: true,
        },
      })
    }
    if (path === '/api/agents') return json({ enabled: true, agents: [CONVEYOR_AGENT] })
    if (path === '/api/agent-screens/config') return json({ enabled: false, inbox: false, tasks: false })
    if (path === '/api/agent-conversations') {
      return json({
        conversations: [{ id: 'default-web', title: '主会话', origin_channel: 'web', session_id: SESSION_ID }],
      })
    }
    if (path === '/api/chat/history') return json({ session_id: SESSION_ID, messages: options.history ?? [] })
    if (path === '/api/config/provider') {
      return json({
        provider_id: 'deepseek',
        provider_name: 'DeepSeek',
        model: 'deepseek-chat',
        reasoning_effort: 'minimal',
        base_url: 'https://api.deepseek.com/v1',
        wire_api: 'chat',
        env_key: 'DEEPSEEK_API_KEY',
        api_key_configured: true,
        api_key_hint: '••••1234',
        config_path: '/tmp/config.toml',
        chat_model_configured: true,
      })
    }
    if (path === '/api/config/intent-decider') {
      return json({
        provider: 'gemini',
        configured_provider: 'gemini',
        auto_selected: false,
        endpoint: '',
        model: '',
        secret_name: 'GEMINI_API_KEY',
        secret_configured: true,
        available_secrets: ['GEMINI_API_KEY'],
        ready: true,
        error: '',
        health: options.deciderUnhealthy
          ? {
              provider: 'gemini',
              consecutive_failures: 3,
              last_error_kind: 'auth',
              last_error_at: '2026-11-19T08:00:00Z',
              last_ok_at: null,
              last_error_message: '密钥被拒绝',
              unhealthy: true,
            }
          : {
              provider: 'gemini',
              consecutive_failures: 0,
              last_error_kind: null,
              last_error_at: null,
              last_ok_at: '2026-11-19T08:00:00Z',
              last_error_message: '',
              unhealthy: false,
            },
      })
    }
    if (path === '/api/sessions') return json({ sessions: [] })
    if (path === '/api/jobs') return json({ jobs: [] })
    if (path === '/api/approvals') return json({ approvals: [] })
    if (path === '/api/nodes') return json({ nodes: [] })
    if (path === '/api/computer/status') return json({ armed: false, arm_remaining_seconds: 0, screenshots: [] })
    if (path === '/api/inbox') return json({ unread: 0, items: [] })
    if (path === '/api/takeover/status') return json({ available: false })
    if (path === '/api/screen/status') return json({ enabled: false, available: false })
    return json({})
  })
}

test('unlock and chat stay usable while ProviderSettings chunk is held back; dialog shows loading then focuses and traps Tab', async ({ page }) => {
  const held = holdChunk(page)
  await held.ready
  await installApi(page)

  await page.goto('/')
  const tokenInput = page.locator('.unlock-card input[type="password"]')
  await expect(tokenInput).toBeVisible()
  await tokenInput.fill(TOKEN)
  await page.locator('.unlock-card button[type="submit"]').click()

  // Chat composer must be usable before the lazy chunk resolves.
  const composer = page.locator('textarea.chat-composer-input, .chat-composer textarea').first()
  await expect(composer).toBeVisible()
  await composer.fill('你好')
  await expect(composer).toHaveValue('你好')

  // Open settings while chunk is still held back.
  await page.locator('header.topbar').getByRole('button', { name: '设置' }).click()
  await page.locator('#shell-nav-menu').getByRole('button', { name: /^模型与理解指令/ }).click()

  const fallback = page.locator('.settings-backdrop .settings-loading[role="status"]')
  await expect(fallback).toHaveText('加载中…')
  await expect(page.getByRole('dialog', { name: '模型设置' })).toHaveCount(0)
  // The chat shell stays visible behind the backdrop.
  await expect(composer).toBeVisible()

  held.release()
  const dialog = page.getByRole('dialog', { name: '模型设置' })
  await expect(dialog).toBeVisible()
  await expect.poll(() => dialog.evaluate(el => el.contains(document.activeElement))).toBe(true)

  // Verify Tab trap stays inside the dialog.
  await page.keyboard.press('Shift+Tab')
  await expect.poll(() => dialog.evaluate(el => el.contains(document.activeElement))).toBe(true)
  await page.keyboard.press('Tab')
  await expect.poll(() => dialog.evaluate(el => el.contains(document.activeElement))).toBe(true)

  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
  expect(held.count()).toBeGreaterThanOrEqual(1)
})

test('intent link with chunk held back shows loading, then focuses intent heading and returns focus on Escape', async ({ page }) => {
  const held = holdChunk(page)
  await held.ready
  await installApi(page, {
    preauthenticated: true,
    deciderUnhealthy: true,
    history: [
      { role: 'user', text: '帮我看下现在的进度', origin_channel: 'web', created_at: '2026-11-19T08:00:00Z' },
      {
        role: 'assistant',
        kind: 'notice',
        text: '理解指令暂时用不了（密钥被拒绝），这次按普通聊天回答。可以到 设置 › 理解指令 看看。',
        created_at: '2026-11-19T08:00:01Z',
      },
    ],
  })

  await page.goto('/#chat')
  const openBtn = page.getByRole('button', { name: '打开理解指令设置' })
  await expect(openBtn).toBeVisible()
  await openBtn.click()

  await expect(page.locator('.settings-backdrop .settings-loading[role="status"]')).toHaveText('加载中…')
  await expect(page.getByRole('dialog', { name: '模型设置' })).toHaveCount(0)

  held.release()
  const dialog = page.getByRole('dialog', { name: '模型设置' })
  await expect(dialog).toBeVisible()
  const intentHeading = page.locator('#intent-decider-title')
  await expect(intentHeading).toBeVisible()
  await expect(intentHeading).toBeInViewport()
  await expect(intentHeading).toBeFocused()

  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
  await expect(openBtn).toBeFocused()
})
