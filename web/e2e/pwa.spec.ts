import { expect, test, type Page, type Route } from '@playwright/test'
import { exercisePendingList } from './pendingList'

async function openConsole(page: Page, pwa: boolean, mobileUI = false) {
  const observed: string[] = []
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  await page.route('**/api/**', async (route: Route) => {
    const path = new URL(route.request().url()).pathname
    observed.push(path)
    let data: unknown = {}
    if (path === '/api/system/status') data = {
      uptime_seconds: 10, load_average: [0, 0, 0], cpu_count: 1,
      memory: { total: null, available: null },
      disk: { total: 1, used: 0, free: 1 },
      queue: { depth: 0, paused: false, states: {} },
      channels: { telegram: { configured: false }, feishu: { configured: false } },
      nodes: [], features: { pwa, mobile_ui: mobileUI, approval_inbox: true },
    }
    else if (path === '/api/sessions') data = { sessions: [] }
    else if (path === '/api/jobs') data = { jobs: [] }
    else if (path === '/api/approvals') data = { approvals: [] }
    else if (path === '/api/nodes') data = { nodes: [] }
    else if (path === '/api/agents') data = { enabled: false, agents: [] }
    else if (path === '/api/computer/status') data = { armed: false, arm_remaining_seconds: 0, screenshots: [] }
    else if (path === '/api/approval-inbox') data = { items: [
      { id: 'approval123', source: 'chat', summary: '要删除旧日志', created_at: '2026-11-03T01:00:00Z', kind: 'job' },
    ] }
    else if (path === '/api/browser/approvals') data = { approvals: [], kill_switch: false }
    else if (path === '/api/inbox') data = { items: [], unread: 0 }
    else if (path === '/api/supervisor/goals') data = { goals: [] }
    await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(data) })
  })
  // A prior scenario can leave an authenticated token in this same page.
  // Lock explicitly (锁定 asks for confirmation) before navigating so we never
  // fill a transient form that React is about to replace during token restoration.
  const lock = page.locator('header.topbar').getByRole('button', { name: '锁定', exact: true })
  if (await lock.isVisible()) {
    await lock.click()
    await page.getByRole('alertdialog', { name: '锁定控制台？' }).getByRole('button', { name: '锁定', exact: true }).click()
  }
  await page.goto('/')
  const unlock = page.getByLabel('访问令牌')
  if (await unlock.isVisible()) {
    await unlock.fill('pwa-test-token-0123456789abcdef0123456789abcdef')
    await page.getByRole('button', { name: '解锁', exact: true }).click()
  }
  try {
    await expect(page.locator('main.app-shell')).toBeVisible()
  } catch (error) {
    console.log('PWA E2E diagnostics', JSON.stringify({
      observed, errors, body: (await page.locator('body').innerText()).slice(0, 1200),
    }))
    throw error
  }
}

test('PWA manifest link preserves mobile mode and push opt-in follows PWA flag', async ({ page }) => {
  await openConsole(page, false)
  await expect(page.locator('link[rel="manifest"]')).toHaveCount(0)
  await expect(page.getByRole('button', { name: /开启提醒/ })).toHaveCount(0)
  // Existing mobile UI installs the manifest independently of PWA.
  await page.unroute('**/api/**')
  await openConsole(page, false, true)
  await expect(page.locator('link[rel="manifest"]')).toHaveAttribute('href', '/manifest.webmanifest')
  await expect(page.getByRole('button', { name: /开启提醒/ })).toHaveCount(0)
  // Re-load with server PWA feature bit flipped, not a frontend env variable.
  await page.unroute('**/api/**')
  await openConsole(page, true)
  await expect(page.locator('link[rel="manifest"]')).toHaveAttribute('href', '/manifest.webmanifest')
  await expect(page.getByRole('button', { name: /开启提醒/ })).toBeVisible()
  const manifest = await page.request.get('/manifest.webmanifest')
  expect(manifest.ok()).toBeTruthy()
  expect((await manifest.json()).name).toBe('Conveyor')
})

test('notification deep link lands on the approval row inside 待处理', async ({ page }) => {
  await openConsole(page, true)
  await page.goto('/?approval=approval123#approvals')
  await expect(page.locator('main.app-shell')).toBeVisible()
  await expect(page).toHaveURL(/approval=approval123/)
  await expect(page).toHaveURL(/#approvals$/)
  await expect(page.locator('.stream-header h1')).toHaveText('待处理')
  await expect(page.getByRole('navigation', { name: '主导航' }).getByRole('button', { name: /待处理/ })).toHaveAttribute('aria-current', 'page')
  const row = page.locator('#pwa-review-approval123')
  await expect(row).toBeVisible()
  await expect(row).toHaveClass(/is-located/)
  await expect(row).toContainText('要删除旧日志')
  await page.setViewportSize({ width: 390, height: 844 })
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth)
  expect(overflow).toBeLessThanOrEqual(0)
  const box = await row.getByRole('button', { name: '批准', exact: true }).boundingBox()
  expect(box).not.toBeNull()
  expect(box!.width).toBeGreaterThanOrEqual(40)
  expect(box!.height).toBeGreaterThanOrEqual(40)
})

test('待处理: four sources, one badge, history, a Chinese failure line, and old links', async ({ page }) => {
  test.setTimeout(60_000)
  await exercisePendingList(page)
})
