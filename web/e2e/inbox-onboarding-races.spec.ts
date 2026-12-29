import { expect, test, type Page, type Route } from '@playwright/test'
import { openPendingRoutines } from './helpers'

// Two races:
//  1. A 收件箱 poll that started before 标为已读 must not paint the row unread again.
//     A failed mark still ends on the list the server has now, not that old poll.
//  2. 都准备好了 only follows steps that were open on the first loaded view.
//     A page that opens already finished stays quiet when a step opens and closes later.

const TOKEN = 'inbox-onboarding-races-token'
const OLD_OUTPUT = '旧的结果：今天有 3 封邮件需要回复'
const NEW_OUTPUT = '新的结果：服务器上这条仍是未读'
const READ_OUTPUT = '已记下：这封邮件看过了'
const READ_AT = '2026-11-03T01:05:00.000Z'

type Held = { release: () => void }

function deferred() {
  let release: () => void = () => {}
  const promise = new Promise<void>(resolve => { release = resolve })
  return { promise, release }
}

async function frames(page: Page) {
  await page.evaluate(() => new Promise<void>(resolve => {
    requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(() => resolve())))
  }))
}

async function setTabVisibility(page: Page, visibility: 'visible' | 'hidden') {
  await page.evaluate(value => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => value })
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => value === 'hidden' })
    document.dispatchEvent(new Event('visibilitychange'))
  }, visibility)
}

function inboxBody(output: string, readAt: string | null, stale = false) {
  return {
    stale,
    unread: readAt ? 0 : 1,
    items: [{
      id: 7,
      routine_id: 1,
      routine_name: '每日邮件摘要',
      started_at: '2026-11-03T01:00:00.000Z',
      finished_at: '2026-11-03T01:00:02.000Z',
      status: 'ok',
      output,
      read_at: readAt,
      trigger: 'schedule',
      approval: null,
      delivery: { web: 'ok' },
    }],
  }
}

async function installInbox(page: Page, options: { failRead?: boolean } = {}) {
  let output = OLD_OUTPUT
  let readAt: string | null = null
  let holdPolls = false
  const held: Held[] = []
  let markPollStarted: () => void = () => {}
  let pollStarted = new Promise<void>(resolve => { markPollStarted = resolve })

  await page.addInitScript(token => {
    localStorage.setItem('conveyor-token', token)
    sessionStorage.setItem('conveyor-token', token)
    localStorage.removeItem('conveyor-onboarding-dismissed')
  }, TOKEN)

  await page.route('**/api/**', async (route: Route) => {
    const request = route.request()
    const url = new URL(request.url())
    const path = decodeURIComponent(url.pathname)
    const method = request.method()
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })

    if (path === '/api/health') return json({ ok: true, service: 'conveyor-web', schema_version: 1 })
    if (path === '/api/events/stream') {
      return route.fulfill({ status: 200, headers: { 'content-type': 'text/event-stream' }, body: '' })
    }
    if (path === '/api/sessions' && method === 'GET') return json({ sessions: [] })
    if (path === '/api/jobs' && method === 'GET') return json({ jobs: [] })
    if (path === '/api/approvals') return json({ approvals: [] })
    if (path === '/api/nodes') return json({ nodes: [] })
    if (path === '/api/agents') return json({ enabled: false, agents: [] })
    if (path === '/api/computer/status') {
      return json({ armed: false, arm_remaining_seconds: 0, screenshots: [], screen_preview_enabled: false })
    }
    if (path === '/api/system/status') {
      return json({
        uptime_seconds: 60, load_average: [0.1, 0.1, 0.1], cpu_count: 4,
        memory: { total: null, available: null }, disk: { total: 1024, used: 128, free: 896 },
        queue: { depth: 0, paused: false, states: {} },
        channels: { telegram: { configured: false }, feishu: { configured: false } },
        nodes: [],
        features: {
          agents: false, routines: true, approval_inbox: false, agent_supervisor: false,
          long_term_memory: false, teammate: false, workers: false, webhooks: false,
        },
      })
    }
    if (path === '/api/config/provider' && method === 'GET') {
      return json({
        provider_id: 'pi-local', provider_name: 'Pi Local', model: 'fake-model',
        api_key_configured: true, chat_model_configured: true,
      })
    }
    if (path === '/api/workers' && method === 'GET') return json({ enabled: false, workers: [], active: null })
    if (path === '/api/chat/history') return json({ messages: [] })
    if (path === '/api/routines' && method === 'GET') return json({ routines: [], timezone: 'Asia/Shanghai' })
    if (path === '/api/reminders' && method === 'GET') return json({ reminders: [] })
    if (path === '/api/browser/approvals') return json({ kill_switch: false, approvals: [] })
    if (path === '/api/approval-inbox') return json({ items: [], counts: { total: 0 } })
    if (path === '/api/inbox' && method === 'GET') {
      const snap = inboxBody(output, readAt)
      if (holdPolls) {
        const gate = deferred()
        held.push(gate)
        markPollStarted()
        await gate.promise
        return json({ ...snap, stale: true })
      }
      return json(snap)
    }
    const read = /^\/api\/inbox\/(\d+)\/read$/.exec(path)
    if (read && method === 'POST') {
      if (options.failRead) {
        output = NEW_OUTPUT
        return json({ error: '没能标成已读' }, 500)
      }
      readAt = READ_AT
      output = READ_OUTPUT
      return json({ ok: true })
    }
    return json({ items: [], approvals: [], sessions: [], jobs: [] })
  })

  return {
    armPollHold() {
      holdPolls = true
      pollStarted = new Promise<void>(resolve => { markPollStarted = resolve })
    },
    pollStarted: () => pollStarted,
    stopHolding() { holdPolls = false },
    releasePolls() {
      const pending = held.splice(0)
      pending.forEach(gate => gate.release())
    },
  }
}

const inboxRow = (page: Page) => page.locator('.kn-inbox-item')

test('标为已读后，已经发出的收件箱轮询不能把这条又画成未读', async ({ page }) => {
  const api = await installInbox(page)
  await page.goto('/#pending')
  await openPendingRoutines(page)
  const row = inboxRow(page)
  await expect(row).toHaveClass(/is-unread/)
  await expect(row).toContainText(OLD_OUTPUT)

  api.armPollHold()
  await setTabVisibility(page, 'hidden')
  await setTabVisibility(page, 'visible')
  await api.pollStarted()
  api.stopHolding()

  await row.getByRole('button', { name: '标为已读' }).click()
  // The follow-up read has the server's new text. The poll still in flight does not.
  await expect(row).toContainText(READ_OUTPUT)
  await expect(row).not.toHaveClass(/is-unread/)

  const staleLanded = page.waitForResponse(async response => {
    if (new URL(response.url()).pathname !== '/api/inbox' || response.request().method() !== 'GET') return false
    const body = await response.json()
    return body.stale === true
  })
  api.releasePolls()
  await staleLanded
  await frames(page)

  await expect(row).toContainText(READ_OUTPUT)
  await expect(row).not.toContainText(OLD_OUTPUT)
  await expect(row).not.toHaveClass(/is-unread/)
  await expect(row.getByText('未读')).toHaveCount(0)
  await expect(page.getByRole('heading', { name: /^运行结果/ })).not.toContainText('未读')
})

test('标为已读失败后，列表停在服务器现在的状态，旧轮询改不回来', async ({ page }) => {
  const api = await installInbox(page, { failRead: true })
  await page.goto('/#pending')
  await openPendingRoutines(page)
  const row = inboxRow(page)
  await expect(row).toContainText(OLD_OUTPUT)

  api.armPollHold()
  await setTabVisibility(page, 'hidden')
  await setTabVisibility(page, 'visible')
  await api.pollStarted()
  api.stopHolding()

  await row.getByRole('button', { name: '标为已读' }).click()
  await expect(row).toContainText(NEW_OUTPUT)
  await expect(row).toHaveClass(/is-unread/)
  await expect(row.getByRole('button', { name: '标为已读' })).toBeVisible()

  const staleLanded = page.waitForResponse(async response => {
    if (new URL(response.url()).pathname !== '/api/inbox' || response.request().method() !== 'GET') return false
    const body = await response.json()
    return body.stale === true && body.items?.[0]?.output === OLD_OUTPUT
  })
  api.releasePolls()
  await staleLanded
  await frames(page)

  await expect(row).toContainText(NEW_OUTPUT)
  await expect(row).not.toContainText(OLD_OUTPUT)
  await expect(row).toHaveClass(/is-unread/)
})

function providerBody(modelOn: boolean) {
  return modelOn
    ? {
      provider_id: 'pi-local', provider_name: 'Pi Local', model: 'fake-model',
      reasoning_effort: 'minimal', base_url: 'http://127.0.0.1:18795/v1', wire_api: 'chat',
      env_key: 'PROVIDER_PI_LOCAL_API_KEY', api_key_configured: true, api_key_hint: '••••1234',
      config_path: '/tmp/config.toml', chat_model_configured: true,
    }
    : {
      provider_id: '', provider_name: '', model: '',
      reasoning_effort: 'minimal', base_url: '', wire_api: 'chat',
      env_key: 'PROVIDER_PI_LOCAL_API_KEY', api_key_configured: false, api_key_hint: '',
      config_path: '/tmp/config.toml', chat_model_configured: false,
    }
}

async function installReadyConsole(page: Page) {
  let modelOn = true
  let providerGets = 0
  const firstProvider = deferred()

  await page.addInitScript(token => {
    localStorage.setItem('conveyor-token', token)
    sessionStorage.setItem('conveyor-token', token)
    localStorage.removeItem('conveyor-onboarding-dismissed')
    localStorage.removeItem('conveyor-onboarding-healthy')
    localStorage.removeItem('conveyor-chat-session')
  }, TOKEN)

  await page.route('**/api/**', async (route: Route) => {
    const request = route.request()
    const path = decodeURIComponent(new URL(request.url()).pathname)
    const method = request.method()
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })

    if (path === '/api/health') return json({ ok: true, service: 'conveyor-web', schema_version: 1 })
    if (path === '/api/events/stream') {
      return route.fulfill({ status: 200, headers: { 'content-type': 'text/event-stream' }, body: '' })
    }
    if (path === '/api/sessions' && method === 'GET') {
      return json({
        sessions: [{
          id: 'web:web-console:webchat-ready', channel: 'web', operator_id: 'web-console',
          source_chat_id: 'webchat-ready', title: '你好', created_at: '2026-11-08T03:00:00.000Z',
          last_activity: '2026-11-08T03:02:00.000Z', job_count: 0, message_count: 2,
          latest_job: null, active_refinement: null,
        }],
      })
    }
    if (path.startsWith('/api/sessions/') && method === 'GET') {
      return json({
        id: 'web:web-console:webchat-ready', messages: [], runs: [], jobs: [],
      })
    }
    if (path === '/api/chat/history') return json({ session_id: 'web:web-console:webchat-ready', messages: [] })
    if (path === '/api/jobs' && method === 'GET') return json({ jobs: [] })
    if (path === '/api/approvals') return json({ approvals: [] })
    if (path === '/api/nodes') return json({ nodes: [] })
    if (path === '/api/agents') return json({ enabled: false, agents: [] })
    if (path === '/api/computer/status') {
      return json({ armed: false, arm_remaining_seconds: 0, screenshots: [], screen_preview_enabled: false })
    }
    if (path === '/api/system/status') {
      return json({
        uptime_seconds: 900, load_average: [0.1, 0.1, 0.1], cpu_count: 4,
        memory: { total: null, available: null }, disk: { total: 1024, used: 128, free: 896 },
        queue: { depth: 0, paused: false, states: {} },
        channels: { telegram: { configured: false }, feishu: { configured: false } },
        nodes: [],
        features: { workers: true, routines: false, agent_supervisor: false, mobile_ui: false },
      })
    }
    if (path === '/api/config/provider' && method === 'GET') {
      providerGets += 1
      if (providerGets === 1) await firstProvider.promise
      return json(providerBody(modelOn))
    }
    if (path === '/api/workers' && method === 'GET') {
      return json({
        enabled: true, install_enabled: true, active: 'pi',
        workers: [{
          id: 'pi', label: 'Pi（内置）', installed: true, version: '0.5.0', path: null,
          auth: 'ok', login_command: '', install_command: null, install_supported: false,
          runnable: true, enabled: true, priority: 0,
          quota: { state: 'available', reset_at: null, reason: null },
          last_check: {
            ok: true, worker_id: 'pi', provider: 'local', model: 'fake-model',
            latency_ms: 120, kind: 'chat', message: '可以用', checked_at: '2026-11-08T03:00:00.000Z',
          },
        }],
      })
    }
    return json({ items: [], approvals: [], sessions: [], jobs: [] })
  })

  return {
    releaseFirstProvider: () => firstProvider.release(),
    setModelOn(next: boolean) { modelOn = next },
  }
}

async function refreshFromServer(page: Page) {
  const provider = page.waitForResponse(response => {
    const url = new URL(response.url())
    return url.pathname === '/api/config/provider' && response.request().method() === 'GET'
  })
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
  await provider
  await frames(page)
}

test('打开时清单已经完成，之后一步再打开又修好，不会出现都准备好了', async ({ page }) => {
  const api = await installReadyConsole(page)
  await page.goto('/#chat')
  await expect(page.locator('main.app-shell')).toBeVisible()
  await frames(page)

  // Essentials are on screen; the model config (an extra) is still held, so the
  // first answer to "were the steps open?" has not been recorded yet.
  const firstProvider = page.waitForResponse(response => {
    const url = new URL(response.url())
    return url.pathname === '/api/config/provider' && response.request().method() === 'GET'
  })
  api.releaseFirstProvider()
  await firstProvider
  await frames(page)

  const checklist = page.locator('.setup-checklist-card')
  await expect(checklist).toHaveCount(0)

  api.setModelOn(false)
  await refreshFromServer(page)
  await expect(checklist).toBeVisible()
  await expect(checklist.locator('li[data-step="2"]')).not.toHaveClass(/is-done/)
  await expect(checklist.getByText('都准备好了，可以开始用。')).toHaveCount(0)

  api.setModelOn(true)
  await refreshFromServer(page)
  await expect(checklist).toHaveCount(0)
  await expect(page.getByText('都准备好了，可以开始用。')).toHaveCount(0)
})
