import { expect, test } from '@playwright/test'
import { openPendingRoutines } from './helpers'
import { CUT_OFF, openConsole, project, PROJECT_PAGE, sent, task } from './standInServer'

// The server did what was asked, but its reply was cut off on the way. The page must stay up, must
// not say that it failed, and must show what the server has now.

const at = '2026-12-28T00:00:00Z'

test('project page: save the checks, start a project', async ({ page }) => {
  const check = (id: string, label: string) => ({ id, label, argv: ['npm', id], reason: '', available: true, unavailable_reason: '' })
  const projects = [project('repo-a', 'Shop', 'wt-a')]
  const { last, errors } = await openConsole(page, 'code', {
    ...PROJECT_PAGE,
    'GET /api/supervisor/repositories': () => ({ body: { repositories: projects } }),
    'GET /api/supervisor/repositories/repo-a/validation': { body: {
      repo_id: 'repo-a', candidates: [check('test', '运行测试'), check('build', '构建项目')], selected: ['test'], source: 'repo', env_commands: [], effective: [],
    } },
    'POST /api/supervisor/repositories/repo-a/validation': CUT_OFF,
    'POST /api/supervisor/projects': body => { projects.push(project('repo-b', body.name, 'wt-b')); return CUT_OFF },
  })
  await expect(page.getByText('自动检查：1 项')).toBeVisible()
  await page.getByText('自动检查：1 项').click()
  await page.getByLabel('构建项目').check()
  await page.locator('.sup-checks-body').getByRole('button', { name: '保存' }).click()
  await expect(page.locator('.sup-checks-saved')).toHaveText('已保存')
  await expect(page.getByText('自动检查：2 项')).toBeVisible()
  await expect(page.getByLabel('构建项目')).toBeChecked()
  expect(last()).toEqual(sent('POST /api/supervisor/repositories/repo-a/validation', { selected: ['test', 'build'] }))

  await page.getByRole('button', { name: '新建项目' }).click()
  await page.getByLabel('项目名称').fill('运维门户')
  await page.getByRole('button', { name: '创建项目' }).click()
  await expect(page.getByLabel('项目名称')).toHaveCount(0)
  await expect(page.getByRole('tree', { name: '仓库与工作目录列表' })).toContainText('运维门户')
  expect(errors).toEqual([])
})

test('project page: start a task, stop it', async ({ page }) => {
  const tasks: ReturnType<typeof task>[] = []
  const replies = [CUT_OFF]
  const { writes, errors } = await openConsole(page, 'code', {
    ...PROJECT_PAGE,
    'GET /api/supervisor/tasks': () => ({ body: { tasks, count: tasks.length } }),
    'GET /api/supervisor/tasks/task-9': () => ({ body: { ...tasks[0], handoffs: [], executions: [] } }),
    'POST /api/supervisor/tasks': body => {
      if (!tasks.length) tasks.push(task('task-9', 'pending', body.goal))
      return replies.shift() || { body: tasks[0] }
    },
    'POST /api/supervisor/tasks/task-9/dispatch': () => { tasks[0] = task('task-9', 'running', tasks[0].goal); return CUT_OFF },
    'POST /api/supervisor/tasks/task-9/cancel': () => { tasks[0] = task('task-9', 'cancelled', tasks[0].goal); return CUT_OFF },
  })
  const goal = page.getByRole('textbox', { name: '任务目标' })
  await goal.fill('给登录页加测试')
  await page.getByRole('button', { name: '开始执行' }).click()
  // Without the task's id the page cannot go on by itself; asking again finds the same task.
  await expect(page.getByText('服务器的回复没有传完，请再点一次「重试派发」。')).toBeVisible()
  await page.getByRole('button', { name: '重试派发' }).click()
  const result = page.getByRole('region', { name: '当前任务进度与结果' })
  await expect(result).toContainText('执行中')
  await expect(result).toContainText('给登录页加测试')
  await expect(goal).toHaveValue('')
  const [first, second, start] = writes
  expect(second).toEqual(first)
  expect(start.call).toBe('POST /api/supervisor/tasks/task-9/dispatch')

  await result.getByRole('button', { name: '取消任务' }).click()
  await expect(result).toContainText('已取消', { timeout: 8000 })
  expect(writes).toHaveLength(4)
  expect(errors).toEqual([])
})

test('project page: stop a goal', async ({ page }) => {
  const goal = (state: string) => ({
    id: 'goal-1', repo_id: 'repo-a', worktree_id: 'wt-a', title: '首页一秒内打开', outcome: '首页一秒内打开', max_iterations: 5, role_overrides: {},
    state, created_at: '2026-12-28T00:00:00Z', updated_at: '2026-12-28T00:01:00Z', question: '', summary: '', stop_reason: '', last_next_prompt: '',
    iterations_used: 0, iterations: [],
  })
  let now = goal('running')
  const { last, errors } = await openConsole(page, 'code', {
    ...PROJECT_PAGE,
    'GET /api/supervisor/goals': () => ({ body: { goals: [now], count: 1 } }),
    'GET /api/supervisor/goals/goal-1': () => ({ body: now }),
    'POST /api/supervisor/goals/goal-1/stop': () => { now = goal('stopped'); return CUT_OFF },
  })
  await page.getByRole('button', { name: '停止', exact: true }).click()
  await page.getByRole('button', { name: '确认停止' }).click()
  await expect(page.getByRole('button', { name: '开始新目标' })).toBeVisible()
  await expect(page.getByText('没有停止成功')).toHaveCount(0)
  expect(last()).toEqual(sent('POST /api/supervisor/goals/goal-1/stop', {}))
  expect(errors).toEqual([])
})

test('workers: change the order, sign in', async ({ page }) => {
  const worker = (id: string, label: string, auth: string) => ({
    id, label, installed: true, version: '1.0', path: `/bin/${id}`, auth, login_command: `${id} login`, install_command: null, install_supported: false,
    runnable: true, enabled: true, priority: 1, quota: { state: 'available', reset_at: null, reason: null }, login_supported: true,
  })
  let workers = [worker('claude-code', 'Claude Code', 'needs_login'), worker('codex', 'Codex CLI', 'ok')]
  const starts = [CUT_OFF, { body: { session: 's-2', state: 'waiting_url', url: null, message: '' } }]
  const looks = [CUT_OFF, { body: { session: 's-2', state: 'open_url', url: 'https://login.example/x', message: '' } }]
  const { writes, errors } = await openConsole(page, 'workers', {
    'GET /api/workers': () => ({ body: { workers, active: 'claude-code', install_enabled: false, switch_log: [] } }),
    'POST /api/workers/order': body => {
      workers = body.order.map((id: string) => workers.find(item => item.id === id))
      return CUT_OFF
    },
    'POST /api/workers/claude-code/login/start': () => starts.shift()!,
    'GET /api/workers/claude-code/login/s-2': () => looks.length > 1 ? looks.shift()! : looks[0],
  })
  const cards = page.locator('li.worker-card')
  await expect(cards.first()).toContainText('Claude Code')
  await cards.first().getByRole('button', { name: '下移' }).click()
  await page.getByRole('button', { name: '保存顺序' }).click()
  await expect(page.getByText('已保存执行者顺序。')).toBeVisible()
  await expect(cards.first()).toContainText('Codex CLI')
  await expect(page.getByRole('button', { name: '保存顺序' })).toBeDisabled()

  const claude = cards.filter({ hasText: 'Claude Code' })
  await claude.getByRole('button', { name: '登录', exact: true }).click()
  await expect(page.getByText('服务器的回复没有传完，请再点一次「登录」。')).toBeVisible()
  await claude.getByRole('button', { name: '登录', exact: true }).click()
  // One look at how the login is going is cut off as well: the next one tells.
  await expect(claude.getByRole('button', { name: '打开登录页面' })).toBeVisible({ timeout: 8000 })
  expect(writes.map(write => write.call)).toEqual([
    'POST /api/workers/order', 'POST /api/workers/claude-code/login/start', 'POST /api/workers/claude-code/login/start',
  ])
  expect(errors).toEqual([])
})

test('chat: approve an action', async ({ page }) => {
  let approval = { id: 'ap-1', tool_name: 'pi.destructive_task', arg: 'tmp/old-build', status: 'pending' }
  let result: object[] = []
  const { last, errors } = await openConsole(page, 'chat', {
    'GET /api/chat/history': () => ({ body: { messages: [{ role: 'assistant', text: '需要你确认', created_at: at, approval }, ...result] } }),
    'POST /api/approvals/ap-1/approve': () => {
      approval = { ...approval, status: 'approved' }
      result = [{ role: 'assistant', text: '旧构建已经删掉了。', created_at: at }]
      return CUT_OFF
    },
  })
  await page.locator('.chat-approval-card').getByRole('button', { name: '批准' }).click()
  await expect(page.getByText('操作的结果没有传回来')).toBeVisible()
  await expect(page.getByText('已过期')).toHaveCount(0)
  await page.getByRole('button', { name: '重试', exact: true }).click()
  await expect(page.getByText('旧构建已经删掉了。')).toBeVisible()
  await expect(page.locator('.chat-approval-record')).toContainText('已批准')
  expect(last()).toEqual(sent('POST /api/approvals/ap-1/approve', {}))
  expect(errors).toEqual([])
})

test('settings: save the model; assistants: add one', async ({ page }) => {
  let config = {
    provider_id: 'deepseek', provider_name: 'DeepSeek', model: 'deepseek-chat', reasoning_effort: 'minimal',
    base_url: 'https://api.deepseek.com/v1', wire_api: 'chat', env_key: 'DEEPSEEK_API_KEY', api_key_configured: true, api_key_hint: '••••8a34',
  }
  const assistant = (id: string, name: string) => ({
    id, name, color: '#f97316', is_default: id === 'default', session_id: `s-${id}`, instructions: '', workspace_path: '', status: 'idle',
    last_message: '', last_activity: '', created_at: '', updated_at: '',
  })
  const agents = [assistant('default', 'Conveyor')]
  const { last, writes, errors } = await openConsole(page, 'tasks', {
    'GET /api/config/provider': () => ({ body: config }),
    'POST /api/config/provider': body => { config = { ...config, model: body.model }; return CUT_OFF },
    'GET /api/agents': () => ({ body: { enabled: true, agents } }),
    'POST /api/agents': body => { agents.push(assistant('finance', body.name)); return CUT_OFF },
  })
  await page.getByRole('button', { name: '新建助手' }).first().click()
  const dialog = page.getByRole('dialog', { name: '新建助手' })
  await dialog.getByLabel('名称').fill('财务')
  await dialog.getByRole('button', { name: '创建' }).click()
  await expect(dialog).toHaveCount(0)
  await expect(page.locator('#shell-side-panel')).toContainText('财务')
  expect(await page.evaluate(() => localStorage.getItem('conveyor-agent'))).not.toBe('undefined')
  expect(writes).toHaveLength(1)

  await page.locator('header.topbar').getByRole('button', { name: '设置' }).click()
  await page.locator('#shell-nav-menu').getByRole('button', { name: /^模型与理解指令/ }).click()
  const settings = page.getByRole('dialog', { name: '模型设置' })
  await settings.getByLabel('模型', { exact: true }).fill('deepseek-reasoner')
  await settings.getByRole('button', { name: '保存', exact: true }).click()
  await expect(settings.getByText('已保存，新任务会使用这个配置')).toBeVisible()
  await expect(settings.getByLabel('模型', { exact: true })).toHaveValue('deepseek-reasoner')
  await expect(settings.getByPlaceholder('已配置 ••••8a34')).toBeVisible()
  expect(last().call).toBe('POST /api/config/provider')
  expect(errors).toEqual([])
})

test('chat: press a button on a card', async ({ page }) => {
  let card = {
    id: 'card-1', title: '确认开始持续改进', text: '准备持续改进 10 小时。', used: false, outcome: '',
    buttons: [{ id: 'act-1', label: '开始', action: 'confirm_start_timed_goal', style: 'primary', payload: {} }],
  }
  const { writes, errors } = await openConsole(page, 'chat', {
    'GET /api/chat/history': () => ({ body: { messages: [
      { role: 'assistant', text: card.text, kind: 'action_card', created_at: at, action_card: card },
    ] } }),
    'POST /api/chat/actions': () => { card = { ...card, used: true, outcome: '已开始持续改进「Shop」' }; return CUT_OFF },
  })
  const shown = page.locator('.chat-action-card')
  await shown.getByRole('button', { name: '开始', exact: true }).click()
  await expect(page.getByText('操作的结果没有传回来')).toBeVisible()
  await page.getByRole('button', { name: '重试', exact: true }).click()
  await expect(shown.getByRole('status')).toContainText('已开始持续改进「Shop」')
  await expect(shown.getByRole('button', { name: '开始', exact: true })).toBeDisabled()
  expect(writes).toEqual([sent('POST /api/chat/actions', { action_id: 'act-1' })])
  expect(errors).toEqual([])
})

test('待处理: a webhook secret that was lost, and one that has been replaced', async ({ page }) => {
  let hook: object | null = null
  const routine = {
    id: 5, name: '早报', schedule: '0 9 * * *', prompt: '总结', deliver: ['web'], enabled: true, next_run_at: '2026-12-30T01:00:00Z',
    created_at: at, updated_at: at,
  }
  const replies = [CUT_OFF, { status: 201, body: { hook_id: 'h1', secret: 'whsec_two', path: '/hooks/h1' } }, CUT_OFF]
  const { writes, errors } = await openConsole(page, 'inbox', {
    'GET /api/routines': () => ({ body: { routines: [{ ...routine, hook }] } }),
    'POST /api/routines/5/hook': () => { hook = { hook_id: 'h1', created_at: at, fire_count: 0 }; return replies.shift()! },
  })
  await openPendingRoutines(page)
  const lost = page.getByText('Webhook 已经设好，但密钥没有传回来。请点「更换密钥」再拿一次。')
  const replace = async () => {
    await page.getByRole('button', { name: '更换密钥' }).click()
    await page.getByRole('button', { name: '确定更换' }).click()
  }
  await page.getByRole('button', { name: '创建 Webhook' }).click()
  await expect(lost).toBeVisible()
  await replace()
  await expect(page.getByRole('region', { name: 'Webhook 信息' })).toContainText('whsec_two')
  await expect(lost).toHaveCount(0)
  // The secret on screen stops working as soon as it is replaced, also when the new one is lost.
  await replace()
  await expect(lost).toBeVisible()
  await expect(page.getByText('whsec_two')).toHaveCount(0)
  expect(writes).toHaveLength(3)
  expect(errors).toEqual([])
})

test('待处理: approve what a routine asks for', async ({ page }) => {
  const { last, errors } = await openConsole(page, 'inbox', {
    'GET /api/inbox': { body: { unread: 1, items: [{
      id: 9, routine_id: 5, routine_name: '清理磁盘', status: 'approval_pending', trigger: 'schedule', output: '要删除旧日志', started_at: at, finished_at: at,
      read_at: null, approval_id: 'tok-1', approval: { id: 'tok-1', status: 'pending' },
    }] } },
    'POST /api/approvals/tok-1/approve': CUT_OFF,
  })
  await page.getByRole('list', { name: '待处理' }).getByRole('button', { name: '批准' }).click()
  await page.locator('.pending-history > summary').click()
  // It may have been refused as well (another task was running), so nothing is claimed.
  await expect(page.locator('.pending-history')).toContainText('结果不确定')
  await expect(page.locator('.pending-history')).not.toContainText('已批准')
  expect(last()).toEqual(sent('POST /api/approvals/tok-1/approve', {}))
  expect(errors).toEqual([])
})

test('值守: run a patrol', async ({ page }) => {
  let alerts: object[] = []
  const { last, errors } = await openConsole(page, 'teammate', {
    'GET /api/teammate/status': () => ({ body: {
      enabled: true, is_paused: false, paused_until: null, muted_sources: [], interval_seconds: 300, cooldown_seconds: 7200, last_patrol_at: at,
      total_alerts_count: alerts.length, recent_alerts: alerts, monitored_services: [], thresholds: { disk_pct: 90, disk_gb: 3, load_ratio: 2, error_burst: 5 },
      status_text: '',
    } }),
    'POST /api/teammate/patrol': () => {
      alerts = [{ source: 'host.disk', severity: 'warning', title: '磁盘快满了', summary: '只剩 2 GB', fingerprint: 'host.disk', created_at: at }]
      return CUT_OFF
    },
  }, { features: { teammate: true } })
  await page.getByRole('button', { name: '立即巡检' }).click()
  await expect(page.getByText('巡检跑完了，但结果没有传回来。发现的问题会列在下面。')).toBeVisible()
  await expect(page.getByText('磁盘快满了')).toBeVisible()
  await expect(page.getByText('巡检没有完成')).toHaveCount(0)
  expect(last()).toEqual(sent('POST /api/teammate/patrol', { force: true }))
  expect(errors).toEqual([])
})

test('settings: save how requests are understood, and test it', async ({ page }) => {
  let config = { provider: 'gemini', endpoint: '', model: '', secret_name: 'GEMINI_API_KEY', secret_configured: true, ready: true, available_secrets: ['GEMINI_API_KEY'] }
  let reads = 0
  const { last, errors } = await openConsole(page, 'chat', {
    'GET /api/config/intent-decider': () => { reads += 1; return { body: config } },
    'POST /api/config/intent-decider': body => { config = { ...config, ...body }; return CUT_OFF },
    'POST /api/config/intent-decider/test': CUT_OFF,
  })
  await page.locator('header.topbar').getByRole('button', { name: '设置' }).click()
  await page.locator('#shell-nav-menu').getByRole('button', { name: /^模型与理解指令/ }).click()
  const section = page.getByRole('dialog', { name: '模型设置' }).getByRole('region', { name: '理解指令' })
  await expect(section.getByLabel('服务商')).toHaveValue('gemini')
  await section.getByRole('button', { name: '测试', exact: true }).click()
  await expect(section.getByText('测试的结果没有传回来，请再测一次')).toBeVisible()
  expect(last().call).toBe('POST /api/config/intent-decider/test')

  await section.getByLabel('服务商').selectOption('jev')
  await section.getByLabel('接口地址').fill('https://jev.example.com/v1/decisions')
  const before = reads
  await section.getByRole('button', { name: '保存理解指令' }).click()
  await expect(section.getByText('✓ 已保存理解指令设置')).toBeVisible()
  await expect.poll(() => reads).toBeGreaterThan(before)
  await expect(section.getByLabel('接口地址')).toHaveValue('https://jev.example.com/v1/decisions')
  expect(errors).toEqual([])
})
