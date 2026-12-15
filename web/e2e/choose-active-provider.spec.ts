import { expect, test, type Page, type Route } from '@playwright/test'

/** 已添加的服务商: pick which saved provider chat uses (POST /api/config/provider/activate). */

type SavedRow = {
  provider_id: string; provider_name: string; base_url: string; wire_api: 'responses' | 'chat'; env_key: string
  api_key_configured: boolean; api_key_hint: string; model: string; active: boolean
}

function providerConfig(rows: SavedRow[]) {
  const active = rows.find(row => row.active) ?? rows[0]
  return {
    provider_id: active.provider_id, provider_name: active.provider_name, model: active.model, reasoning_effort: 'minimal',
    base_url: active.base_url, wire_api: active.wire_api, env_key: active.env_key,
    api_key_configured: active.api_key_configured, api_key_hint: active.api_key_hint, config_path: '/srv/conveyor/.env',
    saved_providers: rows,
  }
}

type InstallOptions = {
  /** Replaces the default saved rows. */
  rows?: SavedRow[]
  /** Makes POST /api/config/provider/activate fail with this status and server error text. */
  activateFailure?: { status: number; error: string }
}

async function installApi(page: Page, options: InstallOptions = {}) {
  const activateBodies: Record<string, unknown>[] = []
  const saveBodies: Record<string, unknown>[] = []
  const rows: SavedRow[] = options.rows ?? [
    {
      provider_id: 'deepseek', provider_name: 'DeepSeek', base_url: 'https://api.deepseek.com/v1', wire_api: 'chat',
      env_key: 'DEEPSEEK_API_KEY', api_key_configured: true, api_key_hint: '••••8a34', model: 'deepseek-chat', active: true,
    },
    {
      provider_id: 'openai', provider_name: 'OpenAI', base_url: 'https://api.openai.com/v1', wire_api: 'chat',
      env_key: 'OPENAI_API_KEY', api_key_configured: true, api_key_hint: '••••ab12', model: 'gpt-4.1', active: false,
    },
  ]

  await page.addInitScript(() => {
    localStorage.setItem('conveyor-token', 't')
    sessionStorage.setItem('conveyor-token', 't')
  })

  await page.route('**/api/**', async (route: Route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    const method = request.method()
    const json = (value: unknown, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(value) })

    if (path === '/api/system/status') return json({
      uptime_seconds: 10, load_average: [0.1, 0.1, 0.1], cpu_count: 2, memory: { total: null, available: null },
      disk: { total: 1000, used: 0, free: 1000 }, queue: { depth: 0, paused: false, states: {} },
      channels: { telegram: { configured: true }, feishu: { configured: false } }, nodes: [],
      features: { workers: true, mobile_ui: false },
    })
    if (path === '/api/agents') return json({ enabled: true, agents: [] })
    if (path === '/api/events/stream') return route.fulfill({ status: 200, headers: { 'content-type': 'text/event-stream' }, body: '' })
    if (path === '/api/computer/status') return json({ armed: false, arm_remaining_seconds: 0, screenshots: [], screen_preview_enabled: false })
    if (path === '/api/config/provider' && method === 'GET') return json({ config: providerConfig(rows) })
    if (path === '/api/config/provider' && method === 'POST') {
      saveBodies.push(request.postDataJSON() as Record<string, unknown>)
      return json({ config: providerConfig(rows) })
    }
    if (path === '/api/config/provider/activate' && method === 'POST') {
      const body = request.postDataJSON() as { provider_id: string; model?: string }
      activateBodies.push(body)
      if (options.activateFailure) return json({ error: options.activateFailure.error }, options.activateFailure.status)
      for (const row of rows) {
        row.active = row.provider_id === body.provider_id
        if (row.active && body.model) row.model = body.model
      }
      return json({ config: providerConfig(rows) })
    }
    return json({ items: [], approvals: [], sessions: [], jobs: [], skills: [], workflows: [], messages: [], nodes: [], approvals_count: 0 })
  })

  return { activateBodies, saveBodies }
}

async function openSettings(page: Page) {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto('/')
  await expect(page.locator('main.app-shell')).toBeVisible()
  await page.locator('header.topbar').getByRole('button', { name: '设置' }).click()
  await page.locator('#shell-nav-menu').getByRole('button', { name: /^模型与理解指令/ }).click()
  const dialog = page.getByRole('dialog', { name: '模型设置' })
  await expect(dialog).toBeVisible()
  return dialog
}

test.describe('已添加的服务商 (choose the active provider)', () => {
  test('启用 switches the active provider and posts to /api/config/provider/activate', async ({ page }) => {
    const { activateBodies } = await installApi(page)
    const dialog = await openSettings(page)

    const section = dialog.getByRole('region', { name: '已添加的服务商' })
    await expect(section).toBeVisible()
    await expect(section.getByText('聊天、任务和理解指令之外的聊天回复都会用当前使用的服务商。')).toBeVisible()

    // DeepSeek is active: it carries the badge and has no 启用 button.
    const deepseekRow = section.locator('.saved-provider-row', { hasText: 'DeepSeek' })
    const openaiRow = section.locator('.saved-provider-row', { hasText: 'OpenAI' })
    await expect(deepseekRow.getByText('当前使用')).toBeVisible()
    await expect(deepseekRow.getByRole('button', { name: /启用/ })).toHaveCount(0)
    await expect(openaiRow.getByText('当前使用')).toHaveCount(0)

    // Activate OpenAI.
    await section.getByRole('button', { name: '启用 OpenAI' }).click()
    await expect.poll(() => activateBodies.length).toBe(1)
    expect(activateBodies[0]).toEqual({ provider_id: 'openai', model: 'gpt-4.1' })

    // The badge moves to the OpenAI row once the mocked response is in.
    await expect(openaiRow.getByText('当前使用')).toBeVisible()
    await expect(deepseekRow.getByText('当前使用')).toHaveCount(0)
    await expect(deepseekRow.getByRole('button', { name: '启用 DeepSeek' })).toBeVisible()
    await expect(section.getByRole('status')).toHaveText('已切换到 OpenAI，从下一条消息开始生效')
  })

  test('a saved row with no model borrows the preset model when 启用 is pressed', async ({ page }) => {
    const { activateBodies } = await installApi(page, {
      rows: [
        {
          provider_id: 'deepseek', provider_name: 'DeepSeek', base_url: 'https://api.deepseek.com/v1', wire_api: 'chat',
          env_key: 'DEEPSEEK_API_KEY', api_key_configured: true, api_key_hint: '••••8a34', model: 'deepseek-chat', active: true,
        },
        {
          provider_id: 'openai', provider_name: 'OpenAI', base_url: 'https://api.openai.com/v1', wire_api: 'responses',
          env_key: 'OPENAI_API_KEY', api_key_configured: true, api_key_hint: '••••ab12', model: '', active: false,
        },
      ],
    })
    const dialog = await openSettings(page)
    const section = dialog.getByRole('region', { name: '已添加的服务商' })
    const openaiRow = section.locator('.saved-provider-row', { hasText: 'OpenAI' })
    await expect(openaiRow.getByText('未选择模型')).toBeVisible()

    await section.getByRole('button', { name: '启用 OpenAI' }).click()
    await expect.poll(() => activateBodies.length).toBe(1)
    // The first model of the OpenAI preset, not an empty model.
    expect(activateBodies[0]).toEqual({ provider_id: 'openai', model: 'gpt-6.1-sol' })
    await expect(openaiRow.getByText('当前使用')).toBeVisible()
  })

  test('a server 400 with a Chinese sentence is shown as is, without 请稍后再试', async ({ page }) => {
    const { activateBodies } = await installApi(page, {
      activateFailure: { status: 400, error: '这个服务商还没有添加密钥' },
    })
    const dialog = await openSettings(page)
    const section = dialog.getByRole('region', { name: '已添加的服务商' })

    await section.getByRole('button', { name: '启用 OpenAI' }).click()
    await expect.poll(() => activateBodies.length).toBe(1)
    const alert = section.getByRole('alert')
    await expect(alert).toHaveText('这个服务商还没有添加密钥')
    await expect(alert).not.toContainText('请稍后再试')
  })

  test('a row with no model and no preset shows the hint and sends no request', async ({ page }) => {
    const { activateBodies } = await installApi(page, {
      rows: [
        {
          provider_id: 'deepseek', provider_name: 'DeepSeek', base_url: 'https://api.deepseek.com/v1', wire_api: 'chat',
          env_key: 'DEEPSEEK_API_KEY', api_key_configured: true, api_key_hint: '••••8a34', model: 'deepseek-chat', active: true,
        },
        {
          provider_id: 'my-local', provider_name: '本地模型', base_url: 'http://127.0.0.1:9000/v1', wire_api: 'chat',
          env_key: 'MY_LOCAL_API_KEY', api_key_configured: true, api_key_hint: '••••0001', model: '', active: false,
        },
      ],
    })
    const dialog = await openSettings(page)
    const section = dialog.getByRole('region', { name: '已添加的服务商' })

    await section.getByRole('button', { name: '启用 本地模型' }).click()
    await expect(section.getByRole('alert')).toHaveText('这个服务商还没有选模型：点它的名字，在下面选好模型后保存。')
    expect(activateBodies).toHaveLength(0)
  })

  test('a saved provider loaded from the list saves without retyping its key', async ({ page }) => {
    const { saveBodies } = await installApi(page)
    const dialog = await openSettings(page)
    const section = dialog.getByRole('region', { name: '已添加的服务商' })

    // OpenAI's key is already stored (api_key_configured), so loading it and saving with an empty key is fine.
    await section.locator('.saved-provider-row', { hasText: 'OpenAI' }).locator('.saved-provider-info').click()
    await dialog.getByRole('button', { name: '保存', exact: true }).click()
    await expect.poll(() => saveBodies.length).toBe(1)
    expect(saveBodies[0].provider_id).toBe('openai')
    expect(saveBodies[0].env_key).toBe('OPENAI_API_KEY')
    expect(saveBodies[0].api_key).toBe('')
    await expect(dialog.getByText('换了服务商，需要填写它的 API 密钥')).toHaveCount(0)
    await expect(dialog.getByText('还没有配置密钥，请填写')).toHaveCount(0)
  })

  test('a loaded provider with no stored key still asks for its API key', async ({ page }) => {
    const { saveBodies } = await installApi(page, {
      rows: [
        {
          provider_id: 'deepseek', provider_name: 'DeepSeek', base_url: 'https://api.deepseek.com/v1', wire_api: 'chat',
          env_key: 'DEEPSEEK_API_KEY', api_key_configured: true, api_key_hint: '••••8a34', model: 'deepseek-chat', active: true,
        },
        {
          provider_id: 'openai', provider_name: 'OpenAI', base_url: 'https://api.openai.com/v1', wire_api: 'chat',
          env_key: 'OPENAI_API_KEY', api_key_configured: false, api_key_hint: '', model: 'gpt-4.1', active: false,
        },
      ],
    })
    const dialog = await openSettings(page)
    const section = dialog.getByRole('region', { name: '已添加的服务商' })

    await section.locator('.saved-provider-row', { hasText: 'OpenAI' }).locator('.saved-provider-info').click()
    await dialog.getByRole('button', { name: '保存', exact: true }).click()
    await expect(dialog.getByText('换了服务商，需要填写它的 API 密钥（OPENAI_API_KEY）')).toBeVisible()
    expect(saveBodies).toHaveLength(0)
  })
})
