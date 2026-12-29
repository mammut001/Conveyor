import { createHash } from 'node:crypto'
import { expect, test } from '@playwright/test'
import { openPendingRoutines } from './helpers'
import { openConsole, sent, type Reply } from './standInServer'

// What the console sends when the owner presses a button that changes something, and what it says
// when the server refuses. None of these buttons had a test.

test('skills: create, edit, switch off, import, delete', async ({ page }) => {
  const skill = {
    slug: 'release', name: '发布检查', description: '上线前看一遍', triggers: '发布', body: '1. 跑测试', enabled: true,
    created_at: '2026-12-01T00:00:00Z', updated_at: '2026-12-01T00:00:00Z', use_count: 0, last_used_at: null,
  }
  let refuse = true
  const { last, writes, errors } = await openConsole(page, 'skills', {
    'GET /api/skills': { body: { items: [skill], count: 1 } },
    'POST /api/skills': body => refuse && !body.markdown ? { status: 409, body: { error: '这个标识已经有了' } } : { status: 201, body: skill },
    'DELETE /api/skills/release': { status: 404, body: { error: 'not found' } },
  })
  await page.getByRole('button', { name: '新建技能' }).click()
  await page.getByPlaceholder('例如：代码审查清单').fill('周报')
  await page.getByPlaceholder('例如：code-review').fill('weekly')
  await page.getByPlaceholder('这个技能做什么、什么时候用').fill('写周报')
  await page.getByPlaceholder('例如：审查, PR, 合并请求').fill('周报')
  await page.getByPlaceholder('写下给助手的完整说明…').fill('列三件事')
  await page.getByRole('button', { name: '保存技能' }).click()
  await expect(page.getByText('这个标识已经有了')).toBeVisible()
  refuse = false
  await page.getByRole('button', { name: '保存技能' }).click()
  await expect(page.getByRole('button', { name: '保存技能' })).toHaveCount(0)
  expect(last()).toEqual(sent('POST /api/skills', { name: '周报', slug: 'weekly', description: '写周报', triggers: '周报', body: '列三件事' }))

  await page.getByRole('button', { name: '编辑', exact: true }).click()
  await page.getByPlaceholder('写下给助手的完整说明…').fill('1. 跑测试\n2. 备份')
  await page.getByRole('button', { name: '保存技能' }).click()
  await expect(page.getByRole('button', { name: '保存技能' })).toHaveCount(0)
  expect(last()).toEqual(sent('PUT /api/skills/release', { name: '发布检查', description: '上线前看一遍', triggers: '发布', body: '1. 跑测试\n2. 备份' }))

  await page.getByRole('button', { name: '● 已启用' }).click()
  await expect.poll(last).toEqual(sent('PUT /api/skills/release', { enabled: false }))

  await page.getByRole('button', { name: '导入 Markdown' }).click()
  await page.getByLabel('要导入的 Markdown').fill('---\nname: 备份\n---\n每天一次\n')
  await page.getByRole('button', { name: '导入', exact: true }).click()
  await expect(page.getByLabel('要导入的 Markdown')).toHaveCount(0)
  expect(last()).toEqual(sent('POST /api/skills', { markdown: '---\nname: 备份\n---\n每天一次' }))

  // Deleted elsewhere in the meantime: the answer 404 counts as done.
  await page.getByRole('button', { name: '删除', exact: true }).click()
  await page.getByRole('button', { name: '确定删除' }).click()
  await expect(page.getByText('确定删除？')).toHaveCount(0)
  expect(last()).toEqual(sent('DELETE /api/skills/release', null))
  await expect(page.locator('.error-banner')).toHaveCount(0)
  expect(writes).toHaveLength(6)
  expect(errors).toEqual([])
})

test('connectors: switch off, refresh, and what a failure says', async ({ page }) => {
  const server = (extra: object) => ({
    name: 'files', transport: 'stdio', target: 'npx files', enabled: true, status: 'ok', error: null, tool_count: 0, tools: [], checked_at: null, ...extra,
  })
  const refreshes: Reply[] = [
    { status: 502, body: server({ status: 'error', error: 'spawn failed' }) },
    { status: 500, raw: '<html>' },
    { body: server({ status: 'ok', tool_count: 7 }) },
  ]
  const switches: Reply[] = [
    { status: 409, body: { error: '配置文件是只读的' } },
    { body: server({ enabled: false }) },
    { raw: '{"name":"files","ena' },
  ]
  const { last, errors } = await openConsole(page, 'connectors', {
    'GET /api/mcp/servers': { body: { items: [server({})], config_path: '/etc/mcp.json', count: 1 } },
    'PUT /api/mcp/servers/files': () => switches.shift()!,
    'POST /api/mcp/servers/files/refresh': () => refreshes.shift()!,
  })
  await page.getByRole('button', { name: '已启用' }).click()
  await expect(page.getByText('切换失败：配置文件是只读的')).toBeVisible()
  await page.getByRole('button', { name: '已启用' }).click()
  await expect(page.getByRole('button', { name: '已停用' })).toBeVisible()
  expect(last()).toEqual(sent('PUT /api/mcp/servers/files', { enabled: false }))
  const refresh = page.getByRole('button', { name: '刷新', exact: true })
  await refresh.click()
  await expect(page.getByText('连不上这个 MCP 服务：spawn failed')).toBeVisible()
  expect(last()).toEqual(sent('POST /api/mcp/servers/files/refresh', {}))
  await refresh.click()
  await expect(page.getByText('刷新失败（HTTP 500）')).toBeVisible()
  await refresh.click()
  await expect(page.getByText('发现的工具（7）')).toBeVisible()

  // The switch was made, but its reply was cut off on the way.
  await page.getByRole('button', { name: '已启用' }).click()
  await expect(page.getByRole('button', { name: '已停用' })).toBeVisible()
  await expect(page.getByText('发现的工具（7）')).toBeVisible()
  expect(errors).toEqual([])
})

test('待处理: pause a routine, remove its webhook, mark all results read', async ({ page }) => {
  const routine = {
    id: 5, name: '早报', schedule: '0 9 * * *', prompt: '总结', deliver: ['web'], enabled: true, next_run_at: '2026-12-30T01:00:00Z',
    last_run_at: null, last_status: null, hook: { hook_id: 'h1', path: '/hooks/h1', created_at: '2026-12-01T00:00:00Z' },
  }
  const { last, errors } = await openConsole(page, 'inbox', {
    'GET /api/routines': { body: { routines: [routine] } },
    'GET /api/inbox': { body: { unread: 2, items: [
      { id: 9, routine_id: 5, routine_name: '早报', status: 'ok', result: '今天没有大事', created_at: '2026-12-29T01:00:00Z', read_at: null },
    ] } },
    'POST /api/routines/5/pause': { status: 500, body: { error: '数据库忙' } },
    'DELETE /api/routines/5/hook': { status: 404 },
  })
  await openPendingRoutines(page)
  await page.getByRole('button', { name: '暂停', exact: true }).click()
  await expect(page.getByText('数据库忙').first()).toBeAttached()
  expect(last()).toEqual(sent('POST /api/routines/5/pause', {}))
  await page.getByRole('button', { name: '移除 Webhook' }).click()
  await page.getByRole('button', { name: '确定移除' }).click()
  await expect(page.getByRole('button', { name: '确定移除' })).toHaveCount(0)
  expect(last()).toEqual(sent('DELETE /api/routines/5/hook', null))
  await page.getByRole('button', { name: '全部标为已读' }).click()
  await expect.poll(last).toEqual(sent('POST /api/inbox/read-all', {}))
  expect(errors).toEqual([])
})

test('memory: change a sentence', async ({ page }) => {
  const { last, errors } = await openConsole(page, 'memory', {
    'GET /api/memory': { body: {
      items: [{ id: 3, kind: 'facts', text: '我住在北京', day: '2026-11-01', created_at: '2026-11-01T00:00:00Z', updated_at: '', source_channel: 'web' }],
      counts: { profile: 0, facts: 1, log: 0 }, shared: false, profile_cap: 20,
    } },
  })
  await page.getByRole('button', { name: '编辑', exact: true }).click()
  await page.getByLabel('修改记忆内容').fill('我住在上海')
  await page.getByRole('button', { name: '保存', exact: true }).click()
  await expect(page.getByLabel('修改记忆内容')).toHaveCount(0)
  expect(last()).toEqual(sent('PUT /api/memory/3', { text: '我住在上海' }))
  expect(errors).toEqual([])
})

test('tasks: archive a conversation; computer: ask for a screenshot', async ({ page }) => {
  const session = (id: string) => ({
    id, channel: 'web', created_at: '2026-12-28T00:00:00Z', last_activity: '2026-12-28T00:00:00Z', job_count: 1, message_count: 2,
    title: `会话 ${id}`, latest_job: { id: `job-${id}`, state: 'completed', prompt: '修 bug', mode: 'cli', created_at: '2026-12-28T00:00:00Z' },
  })
  const { last, errors } = await openConsole(page, 'tasks', {
    'GET /api/sessions': { body: { sessions: [session('one'), session('two')] } },
    'GET /api/sessions/one': { body: { ...session('one'), messages: [], jobs: [], runs: [] } },
    'GET /api/sessions/two': { body: { ...session('two'), messages: [], jobs: [], runs: [] } },
    'POST /api/computer/screenshot': { status: 409, body: { error: '主机没有连上' } },
  }, { agents: false })
  await page.getByRole('button', { name: '归档会话' }).first().click()
  await expect.poll(last).toEqual(sent('DELETE /api/sessions/one', null))
  await page.getByRole('button', { name: '截取', exact: true }).click()
  await expect(page.locator('.screen-request-status.failed')).toBeVisible()
  expect(last()).toEqual(sent('POST /api/computer/screenshot', {}))
  expect(errors).toEqual([])
})

test('human takeover: start, open the remote desktop, a refused cancel, hand back', async ({ page }) => {
  let lease: null | object = null
  const status = () => ({ body: {
    enabled: true, takeover: lease, privacy_mode: Boolean(lease), closing: null, transport_allowed: true,
    transport: lease && { phase: 'ready', running: true, ready: true, url: 'about:blank' },
  } })
  const { last, errors } = await openConsole(page, 'chat', {
    'GET /api/takeover/status': status,
    'POST /api/takeover/start': body => { lease = { id: 'lease-1', state: 'waiting_for_human', reason: body.reason, remaining_seconds: 300 }; return status() },
    'POST /api/takeover/activate': status,
    'POST /api/takeover/cancel': { status: 409, body: { error: '桌面还在关闭' } },
    'POST /api/takeover/complete': () => { lease = null; return status() },
  })
  await page.getByRole('tab', { name: '电脑' }).click()
  await page.getByRole('button', { name: '我来接手' }).click()
  await expect(page.getByText('隐私模式 · 助手已暂停')).toBeVisible()
  expect(last()).toEqual(sent('POST /api/takeover/start', { reason: 'operator_requested', ttl_seconds: 300 }))
  await page.getByRole('link', { name: '打开远程桌面' }).click()
  await expect.poll(last).toEqual(sent('POST /api/takeover/activate', { session_id: 'lease-1' }))
  await page.getByRole('button', { name: '取消接手' }).click()
  await expect(page.getByText('接手操作没有成功（桌面还在关闭）')).toBeVisible()
  expect(last()).toEqual(sent('POST /api/takeover/cancel', { session_id: 'lease-1' }))
  await page.getByRole('button', { name: '完成，交还助手' }).click()
  await expect(page.getByRole('button', { name: '我来接手' })).toBeVisible()
  expect(last()).toEqual(sent('POST /api/takeover/complete', { session_id: 'lease-1' }))
  expect(errors).toEqual([])
})

test('project page: start a deployment, start a new project', async ({ page }) => {
  const worktree = (id: string, branch: string) => ({
    id, path: `/srv/${id}`, branch, head: 'a1b2c3d4e5f6', is_main: false, managed: true, locked: false, chat_session_id: `web:web-console:${id}`,
  })
  const repo = (id: string, name: string, tree: string) => ({ id, name, path: `/srv/${id}`, source_machine: 'dev', validation_source: 'none', worktrees: [worktree(tree, 'feat/a')] })
  const role = { executor: 'claude', model: null, available: true }
  const task = {
    id: 'task-1', goal: '修登录', repo_path: '/srv/repo-a', worktree_path: '/srv/wt-a', branch: 'feat/a', state: 'completed', stage: 'done',
    created_at: '2026-12-28T00:00:00Z', updated_at: '2026-12-28T01:00:00Z', metadata: { repo_id: 'repo-a', worktree_id: 'wt-a' },
  }
  const checks = { candidates: [], selected: [], source: 'repo', env_commands: [], effective: [] }
  let taken = true
  const { last, errors } = await openConsole(page, 'code', {
    'GET /api/supervisor/capabilities': { body: {
      enabled: true, coordinator: { executor: 'pi', model: 'x' }, roles: { analyst: role, implementer: role, reviewer: role },
      executors: [{ name: 'claude', label: 'Claude Code', available: true }], deployment: { configured: true, can_start: true, reason: null }, source_machine: 'dev',
    } },
    'GET /api/supervisor/repositories': { body: { repositories: [repo('repo-a', 'Shop', 'wt-a')] } },
    'GET /api/supervisor/tasks': { body: { tasks: [task], count: 1 } },
    'GET /api/supervisor/tasks/task-1': { body: { ...task, handoffs: [], executions: [] } },
    'GET /api/supervisor/deployments': { body: { deployments: [], count: 0 } },
    'GET /api/supervisor/repositories/repo-a/validation': { body: { repo_id: 'repo-a', ...checks } },
    'GET /api/supervisor/repositories/repo-b/validation': { body: { repo_id: 'repo-b', ...checks } },
    'POST /api/supervisor/deployments': { status: 409, body: { error: '上一次部署还没结束', code: 'deployment_busy' } },
    'POST /api/supervisor/projects': body => taken
      ? { status: 409, body: { error: '已经有同名的项目了', code: 'project_exists' } }
      : { status: 201, body: { repository: repo('repo-b', body.name, 'wt-b'), worktree: worktree('wt-b', 'feat/a') } },
  })
  await page.getByRole('tab', { name: '部署', exact: true }).click()
  await page.getByRole('button', { name: '开始部署' }).click()
  await expect(page.getByText('上一次部署还没结束')).toBeVisible()
  expect(last()).toEqual(sent('POST /api/supervisor/deployments', { task_id: 'task-1' }))

  await page.getByRole('button', { name: '新建项目' }).click()
  await page.getByLabel('项目名称').fill('运维门户')
  await page.getByRole('button', { name: '创建项目' }).click()
  await expect(page.getByText('已经有同名的项目了')).toBeVisible()
  taken = false
  await page.getByRole('button', { name: '创建项目' }).click()
  await expect(page.getByLabel('项目名称')).toHaveCount(0)
  expect(last()).toEqual(sent('POST /api/supervisor/projects', { name: '运维门户' }, true))
  expect(errors).toEqual([])
})

test('reminders on this device: subscribe, and unsubscribe when the console is locked', async ({ page }) => {
  await page.addInitScript(() => {
    const subscription = {
      endpoint: 'https://push.example/1', unsubscribe: async () => true,
      toJSON: () => ({ endpoint: 'https://push.example/1', keys: { p256dh: 'p', auth: 'a' } }),
    }
    let current: typeof subscription | null = null
    const registration = {
      scope: new URL('/', location.href).href, active: null, waiting: null, unregister: async () => true,
      pushManager: { getSubscription: async () => current, subscribe: async () => (current = subscription) },
    }
    const stub = (target: object, name: string, value: unknown) => Object.defineProperty(target, name, { configurable: true, value })
    stub(navigator, 'serviceWorker', { register: async () => registration, getRegistrations: async () => [registration] })
    stub(window, 'PushManager', class {})
    stub(window, 'Notification', { requestPermission: async () => 'granted' })
  })
  const { last, errors } = await openConsole(page, 'chat', {
    'GET /api/push/config': { body: { enabled: true, public_key: 'AQAB' } },
    'POST /api/push/subscribe': { body: { ok: true } },
  }, { features: { pwa: true } })
  await page.getByRole('button', { name: '开启提醒' }).click()
  await expect(page.getByRole('button', { name: '提醒已开启' })).toBeVisible()
  expect(last()).toEqual(sent('POST /api/push/subscribe', { subscription: { endpoint: 'https://push.example/1', keys: { p256dh: 'p', auth: 'a' } } }))
  await page.locator('header.topbar').getByRole('button', { name: '锁定', exact: true }).click()
  await page.getByRole('alertdialog', { name: '锁定控制台？' }).getByRole('button', { name: '锁定', exact: true }).click()
  // The id is the SHA-256 of the endpoint, so the address itself is not sent again.
  await expect.poll(last).toEqual(sent('DELETE /api/push/subscribe', { id: createHash('sha256').update('https://push.example/1').digest('hex') }))
  expect(errors).toEqual([])
})
