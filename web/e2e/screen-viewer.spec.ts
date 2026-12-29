import { expect, test, type Page } from '@playwright/test'
import { openConsole, sent, type Replies, type Reply } from './standInServer'

// The live screen of the agent's desktop: what is asked of the server, and who is in control.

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
