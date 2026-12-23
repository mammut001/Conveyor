import { expect, test, type Page, type Route } from '@playwright/test'

const TOKEN = 'chat-resume-wait-e2e-token'
const S1 = 'web:web-console:webchat-one'
const S2 = 'web:web-console:webchat-two'
const NOW = Date.parse('2026-12-22T12:00:00.000Z')
const iso = (minutesAgo: number) => new Date(NOW - minutesAgo * 60_000).toISOString()

const RUNNING_USER_TEXT = '正在跑的问题：检查昨晚构建日志'
const S1_STALE_REPLY = '旧会话的过期回复'
const S2_MESSAGE = '新会话的消息'

type Deferred = {
  promise: Promise<void>
  resolve: () => void
}

function deferred(): Deferred {
  let resolve!: () => void
  const promise = new Promise<void>(r => { resolve = r })
  return { promise, resolve }
}

type MockControl = {
  s1HistoryRequests: number
  s1PollRequests: number
  onJobs?: (route: Route) => Promise<void> | void
  onS1History?: (route: Route, count: number) => Promise<void> | void
}

function json(route: Route, value: unknown, status = 200) {
  return route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(value) })
}

async function installMocks(page: Page, control: MockControl) {
  await page.clock.install({ time: new Date(NOW) })
  await page.addInitScript(({ token, sid }) => {
    localStorage.setItem('conveyor-token', token)
    localStorage.setItem('conveyor-chat-session', sid)
  }, { token: TOKEN, sid: S1 })

  await page.route('**/api/**', async (route: Route) => {
    const url = new URL(route.request().url())
    const path = url.pathname

    if (path === '/api/events/stream') {
      return route.fulfill({ status: 200, headers: { 'content-type': 'text/event-stream' }, body: '' })
    }
    if (path === '/api/system/status') {
      return json(route, {
        uptime_seconds: 60,
        load_average: [0.1, 0.1, 0.1],
        cpu_count: 4,
        memory: { total: 8_000_000_000, available: 4_000_000_000 },
        disk: { total: 100_000_000_000, used: 20_000_000_000, free: 80_000_000_000 },
        queue: { depth: 1, paused: false, states: { running: 1 } },
        channels: { telegram: { configured: false }, feishu: { configured: false } },
        nodes: [],
        features: {
          agents: false,
          long_term_memory: true,
          routines: true,
          teammate: false,
          agent_supervisor: false,
          chat_model_configured: true,
          mobile_ui: false,
        },
      })
    }
    if (path === '/api/agents') {
      return json(route, { enabled: false, agents: [] })
    }
    if (path === '/api/sessions') {
      return json(route, {
        sessions: [
          { id: S1, title: '旧会话', channel: 'web', created_at: iso(10), last_activity: iso(1), job_count: 0, message_count: 1 },
          { id: S2, title: '新会话', channel: 'web', created_at: iso(5), last_activity: iso(2), job_count: 0, message_count: 1 },
        ],
      })
    }
    if (path.startsWith('/api/sessions/')) {
      const sid = path.slice('/api/sessions/'.length)
      return json(route, {
        id: sid,
        channel: 'web',
        created_at: iso(10),
        last_activity: iso(1),
        job_count: 0,
        messages: [],
        runs: [],
        jobs: [],
      })
    }
    if (path === '/api/chat/history') {
      const sid = url.searchParams.get('session_id')
      if (sid === S1) {
        control.s1HistoryRequests += 1
        if (control.s1HistoryRequests > 1) control.s1PollRequests += 1
        if (control.onS1History) return control.onS1History(route, control.s1HistoryRequests)
        return json(route, {
          session_id: S1,
          messages: [{ role: 'user', text: RUNNING_USER_TEXT, origin_channel: 'web', created_at: iso(1) }],
        })
      }
      if (sid === S2) {
        return json(route, {
          session_id: S2,
          messages: [{ role: 'assistant', text: S2_MESSAGE, origin_channel: 'web', created_at: iso(2) }],
        })
      }
      return json(route, { session_id: sid, messages: [] })
    }
    if (path === '/api/jobs') {
      if (control.onJobs) return control.onJobs(route)
      return json(route, {
        jobs: [{ id: 'j1', channel: 'web', state: 'running', metadata: { original_text: RUNNING_USER_TEXT } }],
      })
    }
    if (path === '/api/approvals') return json(route, { approvals: [] })
    if (path === '/api/nodes') return json(route, { nodes: [] })
    if (path === '/api/inbox') return json(route, { unread: 0, items: [] })
    if (path === '/api/approval-inbox') return json(route, { counts: { total: 0 }, items: [] })
    if (path === '/api/computer/status') {
      return json(route, { armed: false, arm_remaining_seconds: 0, screenshots: [], screen_preview_enabled: false })
    }
    if (path === '/api/workers') return json(route, { enabled: false, workers: [], active: null })
    return json(route, {})
  })
}

test('a resume tick still waiting when opening another conversation never shows old messages', async ({ page }) => {
  let holdJobs = false
  let switchedToS2 = false
  let s1RequestsAfterSwitch = 0
  const jobsHeld = deferred()
  const releaseJobs = deferred()
  let heldJobsCount = 0

  const control: MockControl = {
    s1HistoryRequests: 0,
    s1PollRequests: 0,
    onS1History: async (route, count) => {
      if (switchedToS2) s1RequestsAfterSwitch += 1
      if (count === 1) {
        return json(route, {
          session_id: S1,
          messages: [{ role: 'user', text: RUNNING_USER_TEXT, origin_channel: 'web', created_at: iso(1) }],
        })
      }
      if (switchedToS2) {
        return json(route, {
          session_id: S1,
          messages: [
            { role: 'user', text: RUNNING_USER_TEXT, origin_channel: 'web', created_at: iso(1) },
            { role: 'assistant', text: S1_STALE_REPLY, origin_channel: 'web', created_at: iso(0) },
          ],
        })
      }
      // Once the poll reads S1 history, hold the follow-up /api/jobs check.
      holdJobs = true
      return json(route, {
        session_id: S1,
        messages: [{ role: 'user', text: RUNNING_USER_TEXT, origin_channel: 'web', created_at: iso(1) }],
      })
    },
    onJobs: async route => {
      if (holdJobs) {
        heldJobsCount += 1
        jobsHeld.resolve()
        await releaseJobs.promise
        return json(route, { jobs: [] })
      }
      return json(route, {
        jobs: [{ id: 'j1', channel: 'web', state: 'running', metadata: { original_text: RUNNING_USER_TEXT } }],
      })
    },
  }

  await installMocks(page, control)
  await page.goto('/#chat')
  await expect(page.getByText('还在回复，好了会自动显示…')).toBeVisible()

  await page.clock.fastForward(3_100)
  await jobsHeld.promise
  expect(heldJobsCount).toBeGreaterThanOrEqual(1)

  const newSessionBtn = page.locator('.session-item').filter({ hasText: '新会话' })
  await expect(newSessionBtn).toBeVisible()
  await newSessionBtn.click()
  await expect(page.getByText(S2_MESSAGE)).toBeVisible()
  switchedToS2 = true

  const releasedResponse = page.waitForResponse(r => new URL(r.url()).pathname === '/api/jobs')
  releaseJobs.resolve()
  await releasedResponse
  await page.waitForTimeout(100)

  expect(s1RequestsAfterSwitch).toBe(0)
  await expect(page.getByText(S2_MESSAGE)).toBeVisible()
  await expect(page.getByText(S1_STALE_REPLY)).toHaveCount(0)
  await expect(page.getByText(RUNNING_USER_TEXT)).toHaveCount(0)
})

test('a late jobs answer does not raise the resume wait in a new empty conversation', async ({ page }) => {
  let holdJobs = false
  const jobsHeld = deferred()
  const releaseJobs = deferred()

  const control: MockControl = {
    s1HistoryRequests: 0,
    s1PollRequests: 0,
    onS1History: route => {
      // The jobs check that follows the history load is the one to hold.
      holdJobs = true
      return json(route, {
        session_id: S1,
        messages: [{ role: 'user', text: RUNNING_USER_TEXT, origin_channel: 'web', created_at: iso(1) }],
      })
    },
    onJobs: async route => {
      if (holdJobs) {
        jobsHeld.resolve()
        await releaseJobs.promise
      }
      return json(route, {
        jobs: [{ id: 'j1', channel: 'web', state: 'running', metadata: { original_text: RUNNING_USER_TEXT } }],
      })
    },
  }

  await installMocks(page, control)
  await page.goto('/#chat')
  await expect(page.getByText(RUNNING_USER_TEXT)).toBeVisible()
  await jobsHeld.promise

  await page.getByRole('button', { name: '新会话', exact: true }).click()
  await expect(page.getByText(RUNNING_USER_TEXT)).toHaveCount(0)

  const releasedResponse = page.waitForResponse(r => new URL(r.url()).pathname === '/api/jobs')
  releaseJobs.resolve()
  await releasedResponse
  await page.waitForTimeout(100)

  await expect(page.getByText('还在回复，好了会自动显示…')).toHaveCount(0)
})

test('no second resume-wait request starts while one is in flight (and background sync waits)', async ({ page }) => {
  const firstPollStarted = deferred()
  const releaseFirstPoll = deferred()

  const control: MockControl = {
    s1HistoryRequests: 0,
    s1PollRequests: 0,
    onS1History: async (route, count) => {
      if (count === 1) {
        return json(route, {
          session_id: S1,
          messages: [{ role: 'user', text: RUNNING_USER_TEXT, origin_channel: 'web', created_at: iso(1) }],
        })
      }
      if (count === 2) {
        firstPollStarted.resolve()
        await releaseFirstPoll.promise
      }
      return json(route, {
        session_id: S1,
        messages: [
          { role: 'user', text: RUNNING_USER_TEXT, origin_channel: 'web', created_at: iso(1) },
          { role: 'assistant', text: '终于回复了', origin_channel: 'web', created_at: iso(0) },
        ],
      })
    },
  }

  await installMocks(page, control)
  await page.goto('/#chat')
  await expect(page.getByText('还在回复，好了会自动显示…')).toBeVisible()

  await page.clock.fastForward(3_100)
  await firstPollStarted.promise
  expect(control.s1PollRequests).toBe(1)

  // Two more resume ticks plus past the 15 s background sync interval.
  await page.clock.fastForward(3_100)
  await page.clock.fastForward(3_100)
  await page.clock.fastForward(6_500)
  await page.waitForTimeout(100)
  expect(control.s1PollRequests).toBe(1)

  releaseFirstPoll.resolve()
  await expect(page.getByText('终于回复了')).toBeVisible()
  await expect(page.getByText('还在回复，好了会自动显示…')).toBeHidden()
})

test('resume-wait skips ticks while hidden and runs one when visible', async ({ page }) => {
  const control: MockControl = {
    s1HistoryRequests: 0,
    s1PollRequests: 0,
    onS1History: async (route, count) => {
      if (count === 1) {
        return json(route, {
          session_id: S1,
          messages: [{ role: 'user', text: RUNNING_USER_TEXT, origin_channel: 'web', created_at: iso(1) }],
        })
      }
      return json(route, {
        session_id: S1,
        messages: [
          { role: 'user', text: RUNNING_USER_TEXT, origin_channel: 'web', created_at: iso(1) },
          { role: 'assistant', text: '切回页面后的回复', origin_channel: 'web', created_at: iso(0) },
        ],
      })
    },
  }

  await installMocks(page, control)
  await page.goto('/#chat')
  await expect(page.getByText('还在回复，好了会自动显示…')).toBeVisible()

  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' })
    document.dispatchEvent(new Event('visibilitychange'))
  })
  await page.clock.fastForward(9_500)
  await page.waitForTimeout(100)
  expect(control.s1PollRequests).toBe(0)

  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' })
    document.dispatchEvent(new Event('visibilitychange'))
  })
  await expect(page.getByText('切回页面后的回复')).toBeVisible()
  await expect(page.getByText('还在回复，好了会自动显示…')).toBeHidden()
})

test('a hung resume-wait poll aborts after 15 s and polling continues', async ({ page }) => {
  const firstPollStarted = deferred()
  const never = deferred()
  const failedUrls: string[] = []

  page.on('requestfailed', req => {
    failedUrls.push(new URL(req.url()).pathname)
  })

  const control: MockControl = {
    s1HistoryRequests: 0,
    s1PollRequests: 0,
    onS1History: async (route, count) => {
      if (count === 1) {
        return json(route, {
          session_id: S1,
          messages: [{ role: 'user', text: RUNNING_USER_TEXT, origin_channel: 'web', created_at: iso(1) }],
        })
      }
      if (count === 2) {
        firstPollStarted.resolve()
        await never.promise
        return
      }
      return json(route, {
        session_id: S1,
        messages: [
          { role: 'user', text: RUNNING_USER_TEXT, origin_channel: 'web', created_at: iso(1) },
          { role: 'assistant', text: '超时后重试拿到的回复', origin_channel: 'web', created_at: iso(0) },
        ],
      })
    },
  }

  await installMocks(page, control)
  await page.goto('/#chat')
  await expect(page.getByText('还在回复，好了会自动显示…')).toBeVisible()

  await page.clock.fastForward(3_100)
  await firstPollStarted.promise
  expect(control.s1PollRequests).toBe(1)

  // Past the 15 s per-tick timeout: the hung request is aborted so the next tick can run.
  await page.clock.fastForward(15_100)
  await expect.poll(() => failedUrls).toContain('/api/chat/history')

  await page.clock.fastForward(3_100)
  await expect(page.getByText('超时后重试拿到的回复')).toBeVisible()
  await expect(page.getByText('还在回复，好了会自动显示…')).toBeHidden()
  expect(control.s1PollRequests).toBe(2)

  // Release the held handler so route teardown does not dangle.
  never.resolve()
})

test('hidden time does not count towards the 10-minute resume-wait limit and becoming visible polls at once', async ({ page }) => {
  const control: MockControl = {
    s1HistoryRequests: 0,
    s1PollRequests: 0,
    onS1History: async (route, count) => {
      if (count === 1) {
        return json(route, {
          session_id: S1,
          messages: [{ role: 'user', text: RUNNING_USER_TEXT, origin_channel: 'web', created_at: iso(1) }],
        })
      }
      return json(route, {
        session_id: S1,
        messages: [
          { role: 'user', text: RUNNING_USER_TEXT, origin_channel: 'web', created_at: iso(1) },
          { role: 'assistant', text: '隐藏超过十分钟后的回复', origin_channel: 'web', created_at: iso(0) },
        ],
      })
    },
  }

  await installMocks(page, control)
  await page.goto('/#chat')
  await expect(page.getByText('还在回复，好了会自动显示…')).toBeVisible()

  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' })
    document.dispatchEvent(new Event('visibilitychange'))
  })
  await page.clock.fastForward(11 * 60 * 1000)
  await page.waitForTimeout(100)
  expect(control.s1PollRequests).toBe(0)
  await expect(page.getByText('还在回复，好了会自动显示…')).toBeVisible()

  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' })
    document.dispatchEvent(new Event('visibilitychange'))
  })
  await expect(page.getByText('隐藏超过十分钟后的回复')).toBeVisible()
  await expect(page.getByText('还在回复，好了会自动显示…')).toBeHidden()
  expect(control.s1PollRequests).toBe(1)
})

test('reaching the 10-minute limit ends the wait and reads history once more even with a hung request', async ({ page }) => {
  const firstPollStarted = deferred()
  const never = deferred()
  let replyReady = false

  const control: MockControl = {
    s1HistoryRequests: 0,
    s1PollRequests: 0,
    onS1History: async (route, count) => {
      if (count === 1) {
        return json(route, {
          session_id: S1,
          messages: [{ role: 'user', text: RUNNING_USER_TEXT, origin_channel: 'web', created_at: iso(1) }],
        })
      }
      if (!replyReady) {
        firstPollStarted.resolve()
        await never.promise
        return
      }
      return json(route, {
        session_id: S1,
        messages: [
          { role: 'user', text: RUNNING_USER_TEXT, origin_channel: 'web', created_at: iso(1) },
          { role: 'assistant', text: '超时前最后一次拉到的回复', origin_channel: 'web', created_at: iso(0) },
        ],
      })
    },
  }

  await installMocks(page, control)
  await page.goto('/#chat')
  await expect(page.getByText('还在回复，好了会自动显示…')).toBeVisible()

  await page.clock.fastForward(3_100)
  await firstPollStarted.promise
  expect(control.s1PollRequests).toBe(1)

  replyReady = true
  await page.clock.fastForward(10 * 60 * 1000)

  await expect(page.getByText('超时前最后一次拉到的回复')).toBeVisible()
  await expect(page.getByText('还在回复，好了会自动显示…')).toBeHidden()
  expect(control.s1PollRequests).toBe(2)

  never.resolve()
})
