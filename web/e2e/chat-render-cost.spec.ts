import { expect, test, type Page, type Route } from '@playwright/test'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { createServer, type ViteDevServer } from 'vite'

type RenderEvent = { id: string; phase: string }
type RcEvents = {
  rows: RenderEvent[]
  list: RenderEvent[]
  lastEventAt: number
  markdownCount: number
}
type CallbackRecord = { name: string; gen: number; arg?: unknown }

declare global {
  interface Window {
    __rcEvents: RcEvents
    __harness: {
      rerender: () => void
      setDayOffset: (days: number) => void
      getGen: () => number
      calls: CallbackRecord[]
    }
  }
}

const webRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const SESSION_ID = 'render-cost-session'

const todayAt1405 = () => {
  const d = new Date()
  d.setHours(14, 5, 0, 0)
  return d.toISOString()
}

function makeHistory() {
  const ts = todayAt1405()
  return [
    {
      role: 'user',
      text: '帮我整理发布检查清单',
      created_at: ts,
    },
    {
      role: 'assistant',
      text: '好的，建议先确认测试通过再合并。',
      created_at: ts,
      task_suggestion: {
        prompt: '确认测试通过并合并',
        session_id: SESSION_ID,
      },
    },
    {
      role: 'assistant',
      text: '理解指令暂时连不上，可以到 设置 › 理解指令 看看。',
      kind: 'notice',
      created_at: ts,
    },
    {
      role: 'assistant',
      text: '调用失败，请检查模型设置。\n原始信息：HTTP 401',
      kind: 'error',
      created_at: ts,
    },
    {
      role: 'assistant',
      text: '需要确认删除操作',
      created_at: ts,
      approval: {
        id: 'appr-1',
        tool_name: 'pi.destructive_task',
        arg: 'tmp/old-build',
        status: 'pending',
      },
    },
    {
      role: 'assistant',
      text: '需要确认第二个操作',
      created_at: ts,
      approval: {
        id: 'appr-2',
        tool_name: 'email.send',
        arg: 'team@example.com',
        status: 'pending',
      },
    },
    {
      role: 'assistant',
      text: '代码改动已准备好',
      created_at: ts,
      change_card: {
        job_id: 'job-change-1',
        files: 2,
        additions: 10,
        deletions: 3,
      },
    },
  ]
}

const HARNESS_HTML = `<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" /></head>
<body style="margin:0">
<div id="root" style="height:100vh"></div>
<script type="module">
  import React, { useState, useEffect } from 'react';
  import { createRoot } from 'react-dom/client';
  import { ChatPanel } from '/src/components/ChatPanel.tsx';

  const RealDate = Date;
  let dayOffsetMs = 0;
  function ShiftableDate(...args) {
    if (args.length === 0) return new RealDate(RealDate.now() + dayOffsetMs);
    return new RealDate(...args);
  }
  ShiftableDate.prototype = RealDate.prototype;
  ShiftableDate.now = () => RealDate.now() + dayOffsetMs;
  ShiftableDate.parse = RealDate.parse;
  ShiftableDate.UTC = RealDate.UTC;
  window.Date = ShiftableDate;

  window.__rcEvents = { rows: [], list: [], lastEventAt: 0, markdownCount: 0 };
  const calls = [];
  let triggerRerender = () => {};
  let currentGen = 0;

  function Harness() {
    const [gen, setGen] = useState(0);
    currentGen = gen;
    triggerRerender = () => setGen(g => g + 1);
    return React.createElement(ChatPanel, {
      token: 'test-token',
      agentSessionId: '${SESSION_ID}',
      agentName: 'Conveyor',
      onApprovalDecided: () => calls.push({ name: 'onApprovalDecided', gen }),
      onPrepareTask: (s) => calls.push({ name: 'onPrepareTask', gen, arg: s }),
      onOpenModelSettings: () => calls.push({ name: 'onOpenModelSettings', gen }),
      onOpenIntentSettings: () => calls.push({ name: 'onOpenIntentSettings', gen }),
      onMakeGoal: (draft) => calls.push({ name: 'onMakeGoal', gen, arg: draft }),
      onBusyChange: () => {},
      onSessionChange: () => {},
    });
  }

  window.__harness = {
    rerender: () => triggerRerender(),
    setDayOffset: (days) => { dayOffsetMs = days * 86_400_000; },
    getGen: () => currentGen,
    calls,
  };

  createRoot(document.getElementById('root')).render(React.createElement(Harness));
</script>
</body>
</html>`

function instrumentChatMessageRow(code: string, id: string): string | null {
  if (!id.replace(/\\/g, '/').endsWith('/src/chat/ChatMessageRow.tsx')) return null

  const header = `import { Profiler as __RcProfiler, createElement as __rcH } from 'react';\n`
  let out = code
  let changed = false

  // Memoised row/list (current design)
  if (out.includes('export const ChatMessageRow = memo(ChatMessageRowInner);')) {
    out = out.replace(
      'export const ChatMessageRow = memo(ChatMessageRowInner);',
      `const __RcProfiledRow = (props) =>
  __rcH(__RcProfiler, {
    id: props.message.id,
    onRender: (pid, phase) => {
      if (window.__rcEvents) {
        window.__rcEvents.rows.push({ id: pid, phase });
        window.__rcEvents.lastEventAt = performance.now();
      }
    },
  }, __rcH(ChatMessageRowInner, props));
export const ChatMessageRow = memo(__RcProfiledRow);`,
    )
    changed = true
  } else if (out.includes('export function ChatMessageRow(')) {
    // Non-memoised row (fails the test when memo is removed)
    out = out.replace('export function ChatMessageRow(', 'function __RcOrigRow(')
    out += `\nexport function ChatMessageRow(props) {
  return __rcH(__RcProfiler, {
    id: props.message.id,
    onRender: (pid, phase) => {
      if (window.__rcEvents) {
        window.__rcEvents.rows.push({ id: pid, phase });
        window.__rcEvents.lastEventAt = performance.now();
      }
    },
  }, __rcH(__RcOrigRow, props));
}\n`
    changed = true
  }

  if (out.includes('export const ChatMessageList = memo(ChatMessageListInner);')) {
    out = out.replace(
      'export const ChatMessageList = memo(ChatMessageListInner);',
      `const __RcProfiledList = (props) =>
  __rcH(__RcProfiler, {
    id: '__list__',
    onRender: (pid, phase) => {
      if (window.__rcEvents) {
        window.__rcEvents.list.push({ id: pid, phase });
        window.__rcEvents.lastEventAt = performance.now();
      }
    },
  }, __rcH(ChatMessageListInner, props));
export const ChatMessageList = memo(__RcProfiledList);`,
    )
    changed = true
  }

  return changed ? header + out : null
}

function instrumentMarkdownContent(code: string, id: string): string | null {
  if (!id.replace(/\\/g, '/').endsWith('/src/components/MarkdownContent.tsx')) return null
  if (!code.includes('export default function MarkdownContent(')) return null
  return `import { useEffect as __rcUseEffect, createElement as __rcMdH } from 'react';
${code.replace('export default function MarkdownContent(', 'function __RcOrigMarkdownContent(')}
export default function MarkdownContent(props) {
  __rcUseEffect(() => {
    if (window.__rcEvents) {
      window.__rcEvents.markdownCount += 1;
      window.__rcEvents.lastEventAt = performance.now();
    }
    return () => {
      if (window.__rcEvents) window.__rcEvents.markdownCount -= 1;
    };
  }, []);
  return __rcMdH(__RcOrigMarkdownContent, props);
}
`
}

// One worker, so one dev server. Several of them starting at once rebuild the same dependency cache;
// the one that loses never gets its Markdown chunk and the test times out.
test.describe.configure({ mode: 'default' })

let viteServer: ViteDevServer
let viteOrigin = ''
let activeSse: { write: (event: string, data: unknown) => void; end: () => void } | null = null
let sseConnected: Promise<void> = Promise.resolve()
let resolveSseConnected: (() => void) | null = null

function prepareSse() {
  activeSse = null
  sseConnected = new Promise<void>(resolve => { resolveSseConnected = resolve })
}

test.beforeAll(async () => {
  viteServer = await createServer({
    root: webRoot,
    // CI starts scripts/web_chat_browser_smoke.mjs at the same time: two servers must not share a cache.
    cacheDir: 'node_modules/.vite-render-cost',
    configFile: false,
    logLevel: 'error',
    server: { host: '127.0.0.1', port: 0 },
    optimizeDeps: { include: ['react', 'react-dom/client', 'react-markdown', 'remark-gfm'] },
    plugins: [{
      name: 'chat-render-cost-fixture',
      transform(code, id) {
        const next = instrumentChatMessageRow(code, id) ?? instrumentMarkdownContent(code, id)
        return next ? { code: next, map: null } : null
      },
      configureServer(server) {
        server.middlewares.use(async (req, res, next) => {
          if (req.url === '/__chat_render_cost') {
            res.setHeader('Content-Type', 'text/html')
            res.end(await server.transformIndexHtml(req.url, HARNESS_HTML))
            return
          }
          if (req.url === '/api/chat' && req.method === 'POST') {
            res.writeHead(200, {
              'Content-Type': 'text/event-stream',
              'Cache-Control': 'no-cache',
              Connection: 'keep-alive',
            })
            res.flushHeaders()
            activeSse = {
              write(event, data) {
                res.write(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`)
              },
              end() {
                res.end()
              },
            }
            resolveSseConnected?.()
            return
          }
          next()
        })
      },
    }],
  })
  await viteServer.listen()
  const address = viteServer.httpServer?.address()
  if (!address || typeof address === 'string') {
    throw new Error('Failed to start Vite dev server for chat-render-cost spec')
  }
  viteOrigin = `http://127.0.0.1:${address.port}`
})

test.afterAll(async () => {
  await viteServer?.close()
})

async function setupRoutes(page: Page, history = makeHistory()) {
  await page.route('**/api/**', async (route: Route) => {
    const url = new URL(route.request().url())
    if (url.pathname === '/api/chat/history') {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ session_id: SESSION_ID, messages: history }),
      })
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({}),
    })
  })
}

async function openAndWait(page: Page) {
  const pageErrors: string[] = []
  page.on('pageerror', err => pageErrors.push(err.message))
  await page.goto(`${viteOrigin}/__chat_render_cost`)
  await expect(page.getByText('好的，建议先确认测试通过再合并。')).toBeVisible()
  await expect(page.locator('.transcript-message')).toHaveCount(7)
  // FormattedText renders a Suspense fallback with the same text until lazy MarkdownContent commits.
  await waitForMarkdownAndIdle(page)
  expect(pageErrors).toEqual([])
}

async function resetEvents(page: Page) {
  await page.evaluate(() => {
    window.__rcEvents.rows.length = 0
    window.__rcEvents.list.length = 0
  })
}

async function readEvents(page: Page): Promise<RcEvents> {
  return page.evaluate(() => ({
    rows: [...window.__rcEvents.rows],
    list: [...window.__rcEvents.list],
  }))
}

async function waitForMarkdownAndIdle(page: Page) {
  await page.waitForFunction(() => {
    const expected = document.querySelectorAll('.formatted-text-flow').length
    const events = window.__rcEvents
    return expected > 0
      && events.markdownCount >= expected
      && events.lastEventAt > 0
      && performance.now() - events.lastEventAt >= 500
  }, undefined, { polling: 50 })
}

// Sending flips `busy`, which re-renders the task_suggestion row. On a loaded machine that
// commit can still land after resetEvents(), so wait until profiler events go quiet.
async function waitForRowEventsToSettle(page: Page) {
  await expect(page.locator('.chat-thinking')).toBeVisible()
  await waitForMarkdownAndIdle(page)
}

test('typing, parent re-renders, and SSE deltas do not re-render existing rows', async ({ page }) => {
  const history = makeHistory()
  prepareSse()
  await setupRoutes(page, history)
  // Let POST /api/chat reach the Vite middleware so SSE delta chunks stream live.
  await page.route('**/api/chat', async (route: Route) => {
    if (route.request().method() === 'POST') return route.continue()
    return route.fallback()
  })

  await openAndWait(page)
  const existingIds = await page.evaluate(() => {
    const seen = new Set(window.__rcEvents.rows.map(e => e.id))
    return [...seen]
  })
  expect(existingIds.length).toBe(7)

  await resetEvents(page)

  // 1. Typing in composer: 0 list renders, 0 row renders.
  const box = page.getByLabel('给 Conveyor 发消息')
  await box.pressSequentially('你好世界')
  expect(await box.inputValue()).toBe('你好世界')

  let events = await readEvents(page)
  expect(events.rows).toEqual([])
  expect(events.list).toEqual([])

  // 2. Parent re-renders with fresh inline callbacks: 0 list renders, 0 row renders.
  await page.evaluate(async () => {
    window.__harness.rerender()
    window.__harness.rerender()
    window.__harness.rerender()
  })
  await expect(box).toHaveValue('你好世界')

  events = await readEvents(page)
  expect(events.rows).toEqual([])
  expect(events.list).toEqual([])

  // 3. Sending adds only the new user row; only the task_suggestion row (hist-1) reacts to `busy`.
  await page.getByRole('button', { name: '发送' }).click()
  await expect(page.getByText('你好世界')).toBeVisible()
  await sseConnected

  events = await readEvents(page)
  const taskSuggestionId = existingIds.find(id => id.startsWith('hist-1-'))
  expect(taskSuggestionId).toBeTruthy()
  const rerenderedOtherExisting = events.rows.filter(
    e => existingIds.includes(e.id) && e.id !== taskSuggestionId,
  )
  expect(rerenderedOtherExisting).toEqual([])
  expect(events.rows.some(e => e.id === taskSuggestionId)).toBe(true)

  // 4. Live SSE delta updates: 0 list renders, 0 row renders (not even hist-1).
  await waitForRowEventsToSettle(page)
  await resetEvents(page)
  activeSse!.write('delta', { text: '正在思考' })
  await expect(page.getByText('正在思考')).toBeVisible()
  activeSse!.write('delta', { text: '正在思考中…' })
  await expect(page.getByText('正在思考中…')).toBeVisible()
  activeSse!.write('delta', { text: '已经整理好了' })
  await expect(page.getByText('已经整理好了')).toBeVisible()

  events = await readEvents(page)
  expect(events.rows).toEqual([])
  expect(events.list).toEqual([])

  activeSse!.write('message', { text: '已经整理好了' })
  activeSse!.write('done', {})
  activeSse!.end()
  await expect(page.getByText('已经整理好了')).toBeVisible()
})

test('approval busy flag only re-renders the clicked approval row', async ({ page }) => {
  await setupRoutes(page)
  let releaseApproval!: () => void
  const approvalHeld = new Promise<void>(resolve => { releaseApproval = resolve })

  await page.route('**/api/approvals/appr-1/approve', async (route: Route) => {
    await approvalHeld
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ status: 'accepted', result: '' }),
    })
  })

  await openAndWait(page)
  await resetEvents(page)

  const cards = page.locator('.chat-approval-card')
  await expect(cards).toHaveCount(2)
  await cards.nth(0).getByRole('button', { name: '批准' }).click()
  await expect(cards.nth(0).getByRole('button', { name: '正在执行…' })).toBeDisabled()

  const events = await readEvents(page)
  const renderedIds = [...new Set(events.rows.map(e => e.id))]
  expect(renderedIds.length).toBe(1)
  expect(renderedIds[0]).toMatch(/^hist-4-/)

  releaseApproval()
  await expect(page.locator('.chat-approval-record')).toBeVisible()
})

test('lane busy answer keeps the deletion card and both buttons usable', async ({ page }) => {
  await setupRoutes(page)
  const busyText = '现在有别的任务在执行，还没有删除任何东西。等它结束后再点一次「批准」；如果卡片过期了，请重新发一次删除请求。'

  await page.route('**/api/approvals/appr-1/approve', async (route: Route) => {
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ id: 'appr-1', kind: 'tool', status: 'lane_busy', result: busyText, executed: false }),
    })
  })

  await openAndWait(page)

  const card = page.locator('.chat-approval-card').nth(0)
  await card.getByRole('button', { name: '批准' }).click()

  await expect(page.getByText(busyText)).toBeVisible()
  await expect(card.getByRole('button', { name: '批准' })).toBeEnabled()
  await expect(card.getByRole('button', { name: '拒绝' })).toBeEnabled()
  await expect(page.getByText('已批准')).toHaveCount(0)
})

test('approved deletion that failed shows as approved with its result, not expired', async ({ page }) => {
  await setupRoutes(page)
  const failedText = '删除没有完成，提醒仍然保留。请稍后再试。'

  await page.route('**/api/approvals/appr-1/approve', async (route: Route) => {
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ id: 'appr-1', kind: 'tool', status: 'failed', result: failedText, executed: true }),
    })
  })

  await openAndWait(page)

  const card = page.locator('.chat-approval-card').nth(0)
  await card.getByRole('button', { name: '批准' }).click()

  await expect(page.locator('.chat-approval-record', { hasText: '已批准' })).toBeVisible()
  await expect(page.getByText(failedText)).toBeVisible()
  await expect(page.getByText('已过期')).toHaveCount(0)
})

test('reminders.cancel card and resolved record show summary instead of bare number', async ({ page }) => {
  const ts = todayAt1405()
  const summary = '取消提醒 #8 · 12月25日 周五 10:00 · 交房租'
  await setupRoutes(page, [
    {
      role: 'user',
      text: '取消提醒 8',
      created_at: ts,
    },
    {
      role: 'assistant',
      text: '好的，请先确认。',
      created_at: ts,
    },
    {
      role: 'assistant',
      text: '需要确认取消提醒',
      created_at: ts,
      approval: {
        id: 'rem-with-summary',
        tool_name: 'reminders.cancel',
        arg: '8',
        summary,
        status: 'pending',
      },
    },
    {
      role: 'assistant',
      text: '旧卡片没有摘要',
      created_at: ts,
      approval: {
        id: 'rem-legacy',
        tool_name: 'reminders.cancel',
        arg: '9',
        status: 'pending',
      },
    },
    {
      role: 'assistant',
      text: '其他工具保持原样',
      created_at: ts,
      approval: {
        id: 'other-tool',
        tool_name: 'pi.destructive_task',
        arg: 'tmp/old-build',
        summary: '不应该覆盖对象',
        status: 'pending',
      },
    },
  ])
  await page.route('**/api/approvals/rem-with-summary/approve', async (route: Route) => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify({ status: 'accepted', result: '已取消提醒 #8', executed: true }),
  }))
  await page.route('**/api/approvals/rem-legacy/reject', async (route: Route) => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify({ status: 'rejected', result: '已取消', executed: true }),
  }))

  const pageErrors: string[] = []
  page.on('pageerror', err => pageErrors.push(err.message))
  await page.goto(`${viteOrigin}/__chat_render_cost`)
  await expect(page.locator('.chat-approval-card')).toHaveCount(3)

  const cards = page.locator('.chat-approval-card')
  await expect(cards.nth(0).locator('.chat-approval-target')).toHaveText('对象：#8 · 12月25日 周五 10:00 · 交房租')
  await expect(cards.nth(1).locator('.chat-approval-target')).toHaveText('对象：9')
  await expect(cards.nth(2).locator('.chat-approval-target')).toHaveText('对象：tmp/old-build')

  await cards.nth(0).getByRole('button', { name: '批准' }).click()
  await expect(page.locator('.chat-approval-record').nth(0)).toHaveText('已批准 · 取消提醒 · #8 · 12月25日 周五 10:00 · 交房租')

  await cards.nth(0).getByRole('button', { name: '拒绝' }).click()
  await expect(page.locator('.chat-approval-record').nth(1)).toHaveText('已拒绝 · 取消提醒 · 9')
  expect(pageErrors).toEqual([])
})

test('latest-ref callbacks, change card continue, and midnight dayKey rollover work', async ({ page }) => {
  await setupRoutes(page)
  await openAndWait(page)

  // Advance parent callback generation before invoking buttons.
  await page.evaluate(() => {
    window.__harness.rerender()
    window.__harness.rerender()
  })
  const expectedGen = await page.evaluate(() => window.__harness.getGen())
  expect(expectedGen).toBeGreaterThanOrEqual(2)

  // 理解指令设置 button keeps its text replacement and invokes latest callback.
  await expect(page.getByText('可以到 设置 › 理解指令 看看')).toHaveCount(0)
  await page.getByRole('button', { name: '打开理解指令设置' }).click()

  // 模型设置 button invokes latest callback.
  await page.getByRole('button', { name: '打开模型设置' }).click()

  // Task suggestion button invokes latest callback.
  await page.getByRole('button', { name: '准备执行任务 →' }).click()

  // 设为目标 finds the previous user message from messagesRef and invokes latest callback.
  await page.getByRole('button', { name: '设为目标' }).first().click()

  // 继续改 sets the notice and focuses the composer.
  await page.getByRole('button', { name: '继续改' }).click()
  await expect(page.getByText('在下面接着说要怎么改。')).toBeVisible()
  await expect(page.getByLabel('给 Conveyor 发消息')).toBeFocused()

  const calls = await page.evaluate(() => window.__harness.calls)
  expect(calls.map(c => ({ name: c.name, gen: c.gen }))).toEqual([
    { name: 'onOpenIntentSettings', gen: expectedGen },
    { name: 'onOpenModelSettings', gen: expectedGen },
    { name: 'onPrepareTask', gen: expectedGen },
    { name: 'onMakeGoal', gen: expectedGen },
  ])
  const goalDraft = String(calls.find(c => c.name === 'onMakeGoal')?.arg || '')
  expect(goalDraft).toContain('帮我整理发布检查清单')
  expect(goalDraft).toContain('好的，建议先确认测试通过再合并。')

  // Midnight rollover: dayKey changes, rows re-render, and 14:05 becomes 昨天 14:05.
  await expect(page.locator('time', { hasText: /^14:05$/ }).first()).toBeVisible()
  await resetEvents(page)
  await page.evaluate(() => {
    window.__harness.setDayOffset(1)
    window.__harness.rerender()
  })
  await expect(page.locator('time', { hasText: /^昨天 14:05$/ }).first()).toBeVisible()
  const rolloverEvents = await readEvents(page)
  expect(rolloverEvents.rows.length).toBeGreaterThanOrEqual(7)
})
