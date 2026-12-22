import { expect, test, type Page, type Route } from '@playwright/test'

const createdAt = '2026-12-22T03:00:00.000Z'
const finishedAt = '2026-12-22T03:01:00.000Z'
const token = 'job-event-stream-e2e-token'
const sessionAId = 'web:web-console:stream-a'
const sessionBId = 'web:web-console:stream-b'
const sessionATitle = '会话甲任务'
const sessionBTitle = '会话乙任务'
const jobId = 'q-stream-1'

type Deferred<T = void> = {
  promise: Promise<T>
  resolve: (value: T) => void
}

function deferred<T = void>(): Deferred<T> {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(r => { resolve = r })
  return { promise, resolve }
}

function makeJob(chatId = 'stream-a') {
  return {
    id: jobId,
    state: 'completed',
    mode: 'fix',
    channel: 'web',
    chat_id: chatId,
    operator_id: 'web-console',
    created_at: createdAt,
    started_at: createdAt,
    updated_at: finishedAt,
    finished_at: finishedAt,
    prompt_preview: sessionATitle,
    refinement_intent: false,
    metadata: { refinement_turn: 1 },
    changed_files: [],
  }
}

function makeEvent(sequence: number, text: string, kind = 'assistant.completed') {
  return {
    schema_version: 1,
    event_id: `ev-${sequence}`,
    sequence,
    timestamp: finishedAt,
    kind,
    job_id: jobId,
    payload: { text },
  }
}

function makeSessions(sharedJob = false) {
  const job = makeJob('stream-a')
  return [
    {
      id: sessionAId,
      channel: 'web',
      operator_id: 'web-console',
      source_chat_id: 'stream-a',
      title: sessionATitle,
      created_at: createdAt,
      last_activity: finishedAt,
      job_count: 1,
      message_count: 1,
      latest_job: job,
      active_refinement: null,
    },
    {
      id: sessionBId,
      channel: 'web',
      operator_id: 'web-console',
      source_chat_id: 'stream-b',
      title: sessionBTitle,
      created_at: createdAt,
      last_activity: createdAt,
      job_count: sharedJob ? 1 : 0,
      message_count: 1,
      latest_job: sharedJob ? job : null,
      active_refinement: null,
    },
  ]
}

type FixtureOptions = {
  sharedJob?: boolean
  initialEvents?: () => Promise<{ status?: number; body: unknown }>
  streamResponses?: Array<{ body: string; after?: (url: URL) => void }>
  onSessionDetail?: (id: string) => void
}

async function installApi(page: Page, options: FixtureOptions = {}) {
  const initialGetUrls: string[] = []
  const streamUrls: string[] = []
  const sessionDetailIds: string[] = []
  const sessions = makeSessions(Boolean(options.sharedJob))
  const job = makeJob('stream-a')

  await page.addInitScript((value: string) => {
    localStorage.setItem('conveyor-token', value)
  }, token)

  await page.route('**/api/**', async (route: Route) => {
    const req = route.request()
    const url = new URL(req.url())
    const path = decodeURIComponent(url.pathname)
    const json = (body: unknown, status = 200) =>
      route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })

    if (path === '/api/health') return json({ ok: true, service: 'conveyor-web', schema_version: 1 })
    if (path === '/api/system/status') {
      return json({
        uptime_seconds: 10, load_average: [0.1, 0.1, 0.1], cpu_count: 2,
        memory: { total: null, available: null }, disk: { total: 1024, used: 0, free: 1024 },
        queue: { depth: 0, paused: false, states: {} },
        channels: { telegram: { configured: false }, feishu: { configured: false } },
        nodes: [], features: { mobile_ui: false },
      })
    }
    if (path === '/api/agents') return json({ enabled: false, agents: [] })
    if (path === '/api/sessions') return json({ sessions })
    if (path.startsWith('/api/sessions/')) {
      const id = path.slice('/api/sessions/'.length)
      sessionDetailIds.push(id)
      options.onSessionDetail?.(id)
      const session = sessions.find(item => item.id === id)
      if (!session) return json({ error: 'not found' }, 404)
      return json({
        ...session,
        messages: [
          { id: `${id}-m1`, session_id: id, job_id: id === sessionAId ? jobId : undefined, role: 'user', kind: 'codex', content: session.title, created_at: createdAt },
        ],
        runs: session.latest_job ? [{
          id: jobId, state: 'completed', mode: 'fix', created_at: createdAt, updated_at: finishedAt, finished_at: finishedAt,
          prompt_preview: sessionATitle, refinement_intent: false, refinement_turn: 1,
        }] : [],
        jobs: session.latest_job ? [job] : [],
      })
    }
    if (path === '/api/jobs') return json({ jobs: [job] })
    if (path === '/api/approvals') return json({ approvals: [] })
    if (path === '/api/nodes') return json({ nodes: [] })
    if (path === '/api/computer/status') {
      return json({ armed: false, arm_remaining_seconds: 0, screenshots: [], screen_preview_enabled: false })
    }
    if (path === `/api/jobs/${jobId}/diff`) return json({ job_id: jobId, diff: '' })
    if (path === `/api/jobs/${jobId}/events`) {
      initialGetUrls.push(url.pathname + url.search)
      if (options.initialEvents) {
        const res = await options.initialEvents()
        return json(res.body, res.status ?? 200)
      }
      return json({ events: [makeEvent(1, '初始事件一')] })
    }
    if (path === '/api/events/stream') {
      streamUrls.push(url.pathname + url.search)
      const index = streamUrls.length - 1
      const entry = options.streamResponses?.[index]
      entry?.after?.(url)
      // No scripted body: leave the socket open. Fulfilling an empty body ends
      // the stream, and the client reconnects 1.5s later.
      if (!entry) return
      return route.fulfill({
        status: 200,
        headers: { 'content-type': 'text/event-stream' },
        body: entry.body,
      })
    }
    return json({})
  })

  return { initialGetUrls, streamUrls, sessionDetailIds }
}

async function openTelemetry(page: Page) {
  const summary = page.locator('.telemetry-summary')
  await expect(summary).toBeVisible()
  await summary.click()
}

test('changing the conversation while the same job stays selected does not reopen the stream', async ({ page }) => {
  const sessionBFetched = deferred<void>()
  const trackers = await installApi(page, {
    sharedJob: true,
    onSessionDetail: id => {
      if (id === sessionBId) sessionBFetched.resolve()
    },
  })

  await page.goto('/#tasks')
  await expect(page.locator('.telemetry-summary')).toContainText('运行日志（1 条）')
  await expect.poll(() => trackers.streamUrls.length).toBe(1)
  expect(trackers.initialGetUrls).toHaveLength(1)

  // Switch to 会话乙, which points at the same job id (q-stream-1).
  await page.locator('button.session-item', { hasText: sessionBTitle }).click()
  await sessionBFetched.promise
  // Give React a chance to run any effect triggered by the session change.
  await expect.poll(() => trackers.sessionDetailIds).toContain(sessionBId)

  expect(trackers.initialGetUrls).toHaveLength(1)
  expect(trackers.streamUrls).toHaveLength(1)
  await expect(page.locator('.telemetry-summary')).toContainText('运行日志（1 条）')
})

test('stream waits for the initial GET and connects with after set to its last sequence', async ({ page }) => {
  const releaseInitialGet = deferred<void>()
  const initialGetStarted = deferred<void>()
  const trackers = await installApi(page, {
    initialEvents: async () => {
      initialGetStarted.resolve()
      await releaseInitialGet.promise
      return { body: { events: [makeEvent(1, '历史一'), makeEvent(4, '历史四')] } }
    },
  })

  await page.goto('/#tasks')
  await initialGetStarted.promise
  // While the initial replay GET is in flight, no SSE connection may start yet.
  expect(trackers.streamUrls).toHaveLength(0)

  releaseInitialGet.resolve()
  await expect.poll(() => trackers.streamUrls.length).toBe(1)
  expect(trackers.streamUrls[0]).toContain('after=4')
  await expect(page.locator('.telemetry-summary')).toContainText('运行日志（2 条）')
})

test('events in one chunk before a malformed frame are still shown', async ({ page }) => {
  const chunk = [
    `data: ${JSON.stringify(makeEvent(2, '同块事件一', 'assistant.delta'))}`,
    `data: ${JSON.stringify(makeEvent(3, '同块事件二', 'assistant.completed'))}`,
    'data: {not-valid-json',
    '',
  ].join('\n\n')
  const trackers = await installApi(page, {
    initialEvents: async () => ({ body: { events: [] } }),
    streamResponses: [{ body: chunk }, { body: '' }],
  })

  await page.goto('/#tasks')
  await expect(page.locator('.telemetry-summary')).toContainText('运行日志（2 条）')
  await openTelemetry(page)
  await expect(page.locator('.telemetry-list')).toContainText('同块事件一')
  await expect(page.locator('.telemetry-list')).toContainText('同块事件二')

  // The reconnect must resume after the last valid event in the broken chunk.
  await expect.poll(() => trackers.streamUrls.length, { timeout: 4000 }).toBeGreaterThanOrEqual(2)
  expect(trackers.streamUrls[1]).toContain('after=3')
})

test('a failing initial GET still opens the stream', async ({ page }) => {
  const streamChunk = `data: ${JSON.stringify(makeEvent(5, '降级后收到的事件', 'assistant.completed'))}\n\n`
  const trackers = await installApi(page, {
    initialEvents: async () => ({ status: 500, body: { error: 'events unavailable' } }),
    streamResponses: [{ body: streamChunk }],
  })

  await page.goto('/#tasks')
  await expect.poll(() => trackers.streamUrls.length).toBe(1)
  expect(trackers.streamUrls[0]).toContain('after=0')
  await expect(page.locator('.telemetry-summary')).toContainText('运行日志（1 条）')
  await openTelemetry(page)
  await expect(page.locator('.telemetry-list')).toContainText('降级后收到的事件')
})
