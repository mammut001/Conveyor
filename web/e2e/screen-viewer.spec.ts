import { expect, test, type Page } from '@playwright/test'
import { CUT_OFF, openConsole, sent, type Replies, type Reply } from './standInServer'

// The two pictures that open over the whole console: the live screen of the agent's desktop, which the
// owner can take control of, and the last screenshot of the host.

const picture: Reply = {
  headers: { 'content-type': 'image/png', 'x-frame-seq': '7', 'x-screen-width': '1280', 'x-screen-height': '800' },
  raw: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==', 'base64'),
}

function liveScreen() {
  const state = { controlling: false, pictures: 0 }
  const status = () => ({ body: {
    enabled: true, available: true, reason: '', control_enabled: true, controlling: state.controlling, agent_paused: state.controlling,
    blocked_by: null, dedicated: true, width: 1280, height: 800,
  } })
  const replies: Replies = {
    'GET /api/screen/status': status,
    'GET /api/screen/frame': () => { state.pictures += 1; return { ...picture, after: 200 } },
    'POST /api/screen/launch': { status: 202, body: { ok: true } },
    'POST /api/screen/control': body => { state.controlling = body.action === 'take'; return status() },
    'POST /api/screen/input': { body: { ok: true } },
  }
  return { state, replies }
}

async function openViewer(page: Page) {
  await page.getByRole('tab', { name: '电脑' }).click()
  await page.getByRole('button', { name: '放大实时画面' }).click()
  const viewer = page.getByRole('dialog', { name: 'Conveyor 的屏幕' })
  await expect(viewer).toContainText('1280 × 800')
  return viewer
}

const control = (action: 'take' | 'release') => sent('POST /api/screen/control', { action, agent: 'default' })

test('live screen: open the browser, take over, type, hand back', async ({ page }) => {
  const { last, writes, errors } = await openConsole(page, 'chat', liveScreen().replies)
  const viewer = await openViewer(page)
  expect(last()).toEqual(sent('POST /api/screen/launch', { agent: 'default' }))
  await viewer.getByRole('button', { name: '接管操作' }).click()
  await expect(viewer.getByRole('button', { name: '交还给助手' })).toBeVisible()
  expect(last()).toEqual(control('take'))
  await viewer.getByLabel('发送到主机的文字').fill('你好')
  await viewer.getByRole('button', { name: '发送', exact: true }).click()
  await expect.poll(() => writes.slice(-2)).toEqual([
    sent('POST /api/screen/input', { events: [{ t: 'text', text: '你好' }], agent: 'default' }),
    sent('POST /api/screen/input', { events: [{ t: 'key', key: 'Enter', mods: [] }], agent: 'default' }),
  ])
  await viewer.getByRole('button', { name: '交还给助手' }).click()
  await expect(viewer.getByRole('button', { name: '接管操作' })).toBeVisible()
  expect(last()).toEqual(control('release'))

  // The whole panel is taken down while the owner is in control.
  await viewer.getByRole('button', { name: '接管操作' }).click()
  await expect(viewer.getByRole('button', { name: '交还给助手' })).toBeVisible()
  const before = writes.length
  await page.getByRole('tab', { name: '详情' }).dispatchEvent('click')
  await expect.poll(() => writes.slice(before)).toEqual([control('release')])
  expect(errors).toEqual([])
})

test('live screen: control changes hands also when the reply about it is cut off', async ({ page }) => {
  const { state, replies } = liveScreen()
  const { last, errors } = await openConsole(page, 'chat', {
    ...replies,
    'POST /api/screen/control': body => { state.controlling = body.action === 'take'; return CUT_OFF },
    'POST /api/screen/input': CUT_OFF,
  })
  const viewer = await openViewer(page)
  await viewer.getByRole('button', { name: '接管操作' }).click()
  await expect(viewer.getByRole('button', { name: '交还给助手' })).toBeVisible({ timeout: 2000 })
  await viewer.getByLabel('发送到主机的文字').fill('你好')
  await viewer.getByRole('button', { name: '发送', exact: true }).click()
  await expect.poll(last).toEqual(sent('POST /api/screen/input', { events: [{ t: 'key', key: 'Enter', mods: [] }], agent: 'default' }))
  await viewer.getByRole('button', { name: '交还给助手' }).click()
  await expect(viewer.getByRole('button', { name: '接管操作' })).toBeVisible({ timeout: 2000 })
  await expect(page.getByText('没有送达')).toHaveCount(0)
  expect(errors).toEqual([])
})

test('live screen: no picture is fetched for a side panel that is not shown', async ({ page }) => {
  // Without agents the panel is there from the start, hidden on every page but 对话 and 任务.
  const { state, replies } = liveScreen()
  await openConsole(page, 'skills', replies, { agents: false })
  await expect(page.getByRole('button', { name: '放大实时画面', includeHidden: true })).toBeAttached()
  await page.waitForTimeout(1500)
  expect(state.pictures).toBe(0)
  await page.evaluate(() => { window.location.hash = 'tasks' })
  await expect.poll(() => state.pictures).toBeGreaterThan(0)
})

test('live screen: behind another page it hands control back and fetches no pictures', async ({ page }) => {
  const { state, replies } = liveScreen()
  const { writes, errors } = await openConsole(page, 'skills', replies)
  await page.evaluate(() => { window.location.hash = 'chat' })
  const viewer = await openViewer(page)
  await viewer.getByRole('button', { name: '接管操作' }).click()
  await expect(viewer.getByRole('button', { name: '交还给助手' })).toBeVisible()
  const before = writes.length
  await page.goBack()
  await expect(page.getByRole('heading', { name: '技能', level: 1 })).toBeVisible()
  await expect.poll(() => writes.slice(before)).toEqual([control('release')])
  const pictures = state.pictures
  await page.waitForTimeout(2500)
  expect(state.pictures).toBe(pictures)

  // Back on the page: the small picture runs again, and the large one waits to be opened.
  await page.goForward()
  await expect.poll(() => state.pictures).toBeGreaterThan(pictures)
  await expect(page.getByRole('button', { name: '放大实时画面' })).toBeVisible()
  await expect(viewer).toHaveCount(0)
  expect(writes.slice(before)).toEqual([control('release')])
  expect(errors).toEqual([])
})

test('live screen: the keyboard stays in the picture, and Escape goes to the host while the owner is in control', async ({ page }) => {
  const { last } = await openConsole(page, 'chat', liveScreen().replies)
  const viewer = await openViewer(page)
  const close = viewer.getByRole('button', { name: '关闭实时画面' })
  await expect(close).toBeFocused()
  await page.keyboard.press('Tab')
  await expect(viewer.getByRole('button', { name: '打开浏览器' })).toBeFocused()
  await page.keyboard.press('Shift+Tab')
  await expect(close).toBeFocused()

  await viewer.getByRole('button', { name: '接管操作' }).click()
  await expect(viewer.getByLabel('实时画面', { exact: true })).toBeFocused()
  for (const key of ['Escape', 'Tab']) {
    await page.keyboard.press(key)
    await expect.poll(last).toEqual(sent('POST /api/screen/input', { events: [{ t: 'key', key, mods: [] }], agent: 'default' }))
  }
  await viewer.getByRole('button', { name: '交还给助手' }).click()
  await expect(viewer.getByRole('button', { name: '接管操作' })).toBeVisible()
  await page.keyboard.press('Escape')
  await expect(viewer).toHaveCount(0)
  await expect(page.getByRole('button', { name: '放大实时画面' })).toBeFocused()
})

test.describe('on a phone', () => {
  const upright = { width: 402, height: 874 }
  const sideways = { width: 874, height: 402 }
  test.use({ viewport: upright })

  async function openComputerTab(page: Page) {
    await page.evaluate(() => { window.location.hash = 'chat' })
    await page.getByRole('button', { name: '详情', exact: true }).click()
    await page.getByRole('tab', { name: '电脑' }).click()
  }

  test('live screen: held sideways, the picture stays and stays under control until Back closes it', async ({ page }) => {
    const { state, replies } = liveScreen()
    const { writes, errors } = await openConsole(page, 'skills', replies, { sidePanel: false })
    await openComputerTab(page)
    await page.getByRole('button', { name: '放大实时画面' }).click()
    const viewer = page.getByRole('dialog', { name: 'Conveyor 的屏幕' })
    await viewer.getByRole('button', { name: '接管操作' }).click()
    await expect(viewer.getByRole('button', { name: '交还给助手' })).toBeVisible()
    const before = writes.length
    for (const size of [sideways, upright]) {
      await page.setViewportSize(size)
      const pictures = state.pictures
      await expect.poll(() => state.pictures).toBeGreaterThan(pictures + 2)
      await expect(viewer.getByRole('button', { name: '交还给助手' })).toBeInViewport({ ratio: 1 })
      expect(await viewer.boundingBox()).toEqual({ x: 0, y: 0, ...size })
    }
    expect(writes).toHaveLength(before)
    await page.goBack()
    await expect(viewer).toHaveCount(0)
    await expect.poll(() => writes.slice(before)).toEqual([control('release')])
    expect(errors).toEqual([])
  })

  test('host screenshot: closing it leaves the side panel open, and held sideways it stays until Back closes it', async ({ page }) => {
    const { errors } = await openConsole(page, 'skills', {
      'GET /api/computer/status': { body: {
        armed: false, arm_remaining_seconds: 0, screen_preview_enabled: true,
        screenshots: [{ artifact_id: 'shot-1', width: 1280, height: 800, created_at: '2026-12-29T01:00:00Z', node_id: 'mac' }],
      } },
      'GET /api/artifacts/shot-1': {
        headers: { 'content-type': 'image/svg+xml' },
        raw: '<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="800"><rect width="1280" height="800" fill="teal"/></svg>',
      },
    }, { sidePanel: false })
    await openComputerTab(page)
    const small = page.getByRole('button', { name: '放大查看主机截图' })
    const viewer = page.getByRole('dialog', { name: '主机截图' })
    for (const close of [() => viewer.getByRole('button', { name: '关闭截图' }).click(), () => page.keyboard.press('Escape')]) {
      await small.click()
      await expect(viewer).toBeVisible()
      await close()
      await expect(viewer).toHaveCount(0)
      await expect(small).toBeInViewport({ ratio: 1 })
    }
    await small.click()
    for (const size of [sideways, upright]) {
      await page.setViewportSize(size)
      await expect(viewer.getByRole('button', { name: '关闭截图' })).toBeInViewport({ ratio: 1 })
      await expect(viewer.getByRole('img')).toBeInViewport({ ratio: 1 })
      expect(await viewer.boundingBox()).toEqual({ x: 0, y: 0, ...size })
    }
    await page.goBack()
    await expect(viewer).toHaveCount(0)
    expect(errors).toEqual([])
  })
})
