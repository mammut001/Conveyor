import type { Page, Request } from '@playwright/test'

/** Which top-bar area holds each page; pages not listed here live in 设置 (更多 on a phone). */
const AREA_OF: Record<string, string> = {
  项目: '工作', 任务: '工作', 工作流: '工作', 收件箱: '待处理', 审批: '待处理',
}
const AREAS = new Set(['对话', '工作', '待处理'])

function labelPattern(label: string): RegExp {
  // A badge can follow the label in the accessible name ("待处理 3" / "3待处理").
  return new RegExp(`^(?:\\d+\\s*)?${label}(?:[\\s\\d,，]|$)`)
}

/** 工作 no longer has tabs. 项目 / 任务 / 工作流 still open through the hash those pages keep. */
async function clickAreaTab(page: Page, label: string): Promise<void> {
  const tab = page.locator('.shell-subnav').getByRole('button', { name: labelPattern(label) })
  if (await tab.count()) {
    await tab.first().click()
    return
  }
  const hash = label === '项目' ? 'code' : label === '任务' ? 'tasks' : label === '工作流' ? 'workflows' : ''
  if (!hash) return
  await page.evaluate(next => { window.location.hash = next }, hash)
  await page.waitForFunction(expected => location.hash === `#${expected}`, hash)
}

/**
 * Open a shell destination by its Chinese label (e.g. '对话', '任务', '记忆', '执行者').
 * The top bar (phone: bottom bar) holds 对话 / 工作 / 待处理; a page inside 工作 or 待处理 is
 * opened through its tab under the title; configuration pages through the 设置 menu on a
 * desktop or the phone 底部导航 -> 更多 sheet.
 */
export async function openPage(page: Page, label: string): Promise<void> {
  const bottomNav = page.getByRole('navigation', { name: '底部导航' })
  const phone = await bottomNav.isVisible()
  const bar = phone ? bottomNav : page.getByRole('navigation', { name: '主导航' })
  const area = AREAS.has(label) ? label : AREA_OF[label]
  if (area) {
    await bar.getByRole('button', { name: labelPattern(area) }).first().click()
    // 收件箱 / 审批 are no longer tabs. 收件箱 opens the 定时任务 disclosure on the one 待处理 page.
    if (label === '收件箱') {
      await openPendingRoutines(page)
      return
    }
    if (label === '审批') return
    if (area !== label) await clickAreaTab(page, label)
    return
  }
  if (phone) {
    await bottomNav.getByRole('button', { name: '更多' }).click()
    const sheet = page.getByRole('dialog', { name: '更多' })
    await sheet.getByRole('button', { name: label, exact: true }).click()
    return
  }
  const settingsBtn = page.locator('header.topbar .settings-button')
  if ((await settingsBtn.getAttribute('aria-expanded')) !== 'true') await settingsBtn.click()
  await page.locator('#shell-nav-menu').getByRole('button', { name: label, exact: true }).click()
}

/** 定时任务 lives in a collapsed block at the bottom of 待处理. */
export async function openPendingRoutines(page: Page): Promise<void> {
  const routines = page.locator('details.pending-routines')
  await routines.waitFor()
  if (!(await routines.evaluate(node => (node as HTMLDetailsElement).open))) {
    await routines.locator('> summary').click()
  }
}

/** Open the 模型设置 dialog: desktop 设置 menu -> 模型与理解指令, or phone 更多 -> 设置. */
export async function openModelSettings(page: Page): Promise<void> {
  const bottomNav = page.getByRole('navigation', { name: '底部导航' })
  if (await bottomNav.isVisible()) {
    await bottomNav.getByRole('button', { name: '更多' }).click()
    await page.getByRole('dialog', { name: '更多' }).getByRole('button', { name: '设置' }).click()
    return
  }
  const settingsBtn = page.locator('header.topbar .settings-button')
  if ((await settingsBtn.getAttribute('aria-expanded')) !== 'true') await settingsBtn.click()
  await page.locator('#shell-nav-menu').getByRole('button', { name: /^模型与理解指令/ }).click()
}

/**
 * App.tsx and the 工作 list poll some of the same addresses. Only the list reads past the browser's
 * cache; a test cannot see that on a request, so the page marks it. Call this before `goto`.
 */
export async function markWorkListRequests(page: Page): Promise<void> {
  await page.addInitScript(() => {
    const original = window.fetch.bind(window)
    window.fetch = (input, init) => {
      const headers = new Headers(init?.headers)
      if (init?.cache === 'no-store') headers.set('x-no-store', '1')
      return original(input, { ...init, headers })
    }
  })
}

export const fromWorkList = (request: Request) => request.headers()['x-no-store'] === '1'
