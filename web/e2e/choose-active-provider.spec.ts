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

async function installApi(page: Page) {
  const activateBodies: Record<string, unknown>[] = []
  const rows: SavedRow[] = [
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
    if (path === '/api/config/provider/activate' && method === 'POST') {
      const body = request.postDataJSON() as { provider_id: string; model?: string }
      activateBodies.push(body)
      for (const row of rows) {
        row.active = row.provider_id === body.provider_id
        if (row.active && body.model) row.model = body.model
      }
      return json({ config: providerConfig(rows) })
    }
    return json({ items: [], approvals: [], sessions: [], jobs: [], skills: [], workflows: [], messages: [], nodes: [], approvals_count: 0 })
  })

  return { activateBodies }
}

async function openSettings(page: Page) {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto('/')
  await expect(page.locator('main.app-shell')).toBeVisible()
  await page.locator('header.topbar').getByRole('button', { name: '设置' }).click()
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
})
