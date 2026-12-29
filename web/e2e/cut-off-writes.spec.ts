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
  await page.getByLabel('构建项目').uncheck()
  await page.getByLabel('运行测试').uncheck()
  await page.locator('.sup-checks-body').getByRole('button', { name: '保存' }).click()
  await expect(page.getByText('自动检查：未设置')).toBeVisible()

  await page.getByRole('button', { name: '新建项目' }).click()
  await page.getByLabel('项目名称').fill('运维门户')
  await page.getByRole('button', { name: '创建项目' }).click()
  await expect(page.getByLabel('项目名称')).toHaveCount(0)
  await expect(page.getByRole('tree', { name: '仓库与工作目录列表' })).toContainText('运维门户')
  expect(errors).toEqual([])
})

test('project page: start a project while the list is being read', async ({ page }) => {
  const projects = [project('repo-a', 'Shop', 'wt-a')]
  let slow = 0
  const { writes, errors } = await openConsole(page, 'code', {
    ...PROJECT_PAGE,
    // Answered with what there was when it was asked.
    'GET /api/supervisor/repositories': () => ({ body: { repositories: [...projects] }, after: slow }),
    'GET /api/supervisor/repositories/repo-a/validation': { body: {
      repo_id: 'repo-a', candidates: [{ id: 'test', label: '运行测试', argv: ['npm', 'test'], reason: '', available: true, unavailable_reason: '' }],
      selected: [], source: 'repo', env_commands: [], effective: [],
    } },
    'POST /api/supervisor/repositories/repo-a/validation': { body: {
      repo_id: 'repo-a', candidates: [], selected: ['test'], source: 'repo', env_commands: [], effective: [],
    } },
    'POST /api/supervisor/projects': body => { slow = 0; projects.push(project('repo-b', body.name, 'wt-b')); return CUT_OFF },
  })
  await page.getByText('自动检查：', { exact: false }).first().click()
  await page.getByLabel('运行测试').check()
  await page.getByRole('button', { name: '新建项目' }).click()
  await page.getByLabel('项目名称').fill('运维门户')
  slow = 4000
  await page.locator('.sup-checks-body').getByRole('button', { name: '保存' }).click()
  await expect.poll(() => writes.length).toBe(1)
  await page.getByRole('button', { name: '创建项目' }).click()
  const list = page.getByRole('tree', { name: '仓库与工作目录列表' })
  await expect(list).toContainText('运维门户', { timeout: 2000 })
  await page.waitForTimeout(4000)
  await expect(list).toContainText('运维门户')
  expect(errors).toEqual([])
})

test('project page: start a task while an older one is picked', async ({ page }) => {
  const tasks = [task('task-2', 'completed', '补日志'), task('task-1', 'completed', '修登录')]
  const detail = (id: string) => () => ({ body: { ...tasks.find(item => item.id === id), handoffs: [], executions: [] } })
  const { errors } = await openConsole(page, 'code', {
    ...PROJECT_PAGE,
    'GET /api/supervisor/tasks': () => ({ body: { tasks, count: tasks.length } }),
    'GET /api/supervisor/tasks/task-1': detail('task-1'),
    'GET /api/supervisor/tasks/task-2': detail('task-2'),
    'GET /api/supervisor/tasks/task-9': detail('task-9'),
    'POST /api/supervisor/tasks': body => { tasks.unshift(task('task-9', 'pending', body.goal)); return { body: tasks[0] } },
    'POST /api/supervisor/tasks/task-9/dispatch': () => { tasks[0] = task('task-9', 'running', tasks[0].goal); return CUT_OFF },
  })
  await page.locator('.sup-run-history-bar').click()
  const older = page.locator('.sup-run-row-button', { hasText: 'task-1' })
  await older.click()
  await expect(older).toHaveAttribute('aria-pressed', 'true')
  await page.getByRole('textbox', { name: '任务目标' }).fill('给登录页加测试')
  await page.getByRole('button', { name: '开始执行' }).click()
  const result = page.getByRole('region', { name: '当前任务进度与结果' })
  await expect(result).toContainText('给登录页加测试')
  await expect(result).toContainText('执行中')
  await expect(older).toHaveAttribute('aria-pressed', 'false')
  expect(errors).toEqual([])
})

test('project page: test the built-in executor', async ({ page }) => {
  let checked = false
  const check = { ok: true, message: '可以用', checked_at: at, duration_ms: 900 }
  const { last, errors } = await openConsole(page, 'code', {
    ...PROJECT_PAGE,
    'GET /api/supervisor/capabilities': { body: {
      ...(PROJECT_PAGE['GET /api/supervisor/capabilities'] as { body: object }).body,
      roles: Object.fromEntries(['analyst', 'implementer', 'reviewer'].map(name => [name, { executor: 'pi', model: null, available: true }])),
      executors: [{ name: 'pi', label: 'Pi', available: true }],
    } },
    'GET /api/workers': () => ({ body: { active: 'pi', install_enabled: false, switch_log: [], workers: [{
      id: 'pi', label: 'Pi（内置）', installed: true, version: '1.0', path: null, auth: 'ok', login_command: '', install_command: null, install_supported: false,
      runnable: true, enabled: true, priority: 1, quota: { state: 'available', reset_at: null, reason: null }, last_check: checked ? check : null,
    }] } }),
    'POST /api/workers/pi/check': () => { checked = true; return CUT_OFF },
  })
  const card = page.locator('.sup-role-card', { hasText: '分析' })
  await card.getByRole('button', { name: '测试一下' }).click()
  // The next look at the executors brings the result.
  await expect(card.locator('.sup-role-badge')).toHaveText('已测试可用', { timeout: 8000 })
  expect(last()).toEqual(sent('POST /api/workers/pi/check', {}))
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
  // The page reads the conversation again by itself.
  await expect(page.getByText('旧构建已经删掉了。')).toBeVisible()
  await expect(page.locator('.chat-approval-record')).toContainText('已批准')
  await expect(page.locator('.chat-inline-error')).toHaveCount(0)
  expect(last()).toEqual(sent('POST /api/approvals/ap-1/approve', {}))
  expect(errors).toEqual([])
})

test('chat: approve an action that was decided elsewhere', async ({ page }) => {
  let approval = { id: 'ap-1', tool_name: 'pi.destructive_task', arg: 'tmp/old-build', status: 'pending' }
  const { errors } = await openConsole(page, 'chat', {
    'GET /api/chat/history': () => ({ body: { messages: [{ role: 'assistant', text: '需要你确认', created_at: at, approval }] } }),
    'POST /api/approvals/ap-1/approve': () => { approval = { ...approval, status: 'denied' }; return { status: 404, body: { error: 'not found' } } },
  })
  await page.locator('.chat-approval-card').getByRole('button', { name: '批准' }).click()
  await expect(page.locator('.chat-approval-record')).toContainText('已拒绝')
  await expect(page.getByText('已过期')).toHaveCount(0)
  expect(errors).toEqual([])
})

test('chat: approve an action while an answer is being written', async ({ page }) => {
  let approval = { id: 'ap-1', tool_name: 'pi.destructive_task', arg: 'tmp/old-build', status: 'pending' }
  const { errors } = await openConsole(page, 'chat', {
    'GET /api/chat/history': () => ({ body: { messages: [{ role: 'assistant', text: '需要你确认', created_at: at, approval }] } }),
    'POST /api/chat': { after: 3000, headers: { 'content-type': 'text/event-stream' }, raw: 'event: message\ndata: {"text":"下午三点。"}\n\nevent: done\ndata: {}\n\n' },
    'POST /api/approvals/ap-1/approve': () => { approval = { ...approval, status: 'approved' }; return CUT_OFF },
  })
  await page.locator('.chat-composer textarea').fill('几点开会')
  await page.getByRole('button', { name: '发送', exact: true }).click()
  await page.locator('.chat-approval-card').getByRole('button', { name: '批准' }).click()
  // Reading the conversation now would wipe the question that is being answered.
  await expect(page.getByText('操作的结果没有传回来')).toBeVisible()
  await expect(page.getByText('几点开会')).toBeVisible()
  await page.getByRole('button', { name: '重试', exact: true }).click()
  await expect(page.locator('.chat-approval-record')).toContainText('已批准')
  expect(errors).toEqual([])
})

test('chat: approve an action that has expired while an answer is being written', async ({ page }) => {
  const approval = { id: 'ap-1', tool_name: 'pi.destructive_task', arg: 'tmp/old-build', status: 'pending' }
  const { errors } = await openConsole(page, 'chat', {
    'GET /api/chat/history': () => ({ body: { messages: [{ role: 'assistant', text: '需要你确认', created_at: at, approval }] } }),
    'POST /api/chat': { after: 3000, headers: { 'content-type': 'text/event-stream' }, raw: 'event: message\ndata: {"text":"下午三点。"}\n\nevent: done\ndata: {}\n\n' },
    'POST /api/approvals/ap-1/approve': { status: 404, body: { error: 'not found' } },
  })
  await page.locator('.chat-composer textarea').fill('几点开会')
  await page.getByRole('button', { name: '发送', exact: true }).click()
  await page.locator('.chat-approval-card').getByRole('button', { name: '批准' }).click()
  await expect(page.locator('.chat-approval-record')).toContainText('已过期')
  await expect(page.locator('.chat-inline-error')).toHaveCount(0)
  await expect(page.getByText('几点开会')).toBeVisible()
  await expect(page.getByText('下午三点。')).toBeVisible({ timeout: 6000 })
  expect(errors).toEqual([])
})

test('chat: approve an action below an answer that broke off', async ({ page }) => {
  const approval = (id: string) => ({ id, tool_name: 'pi.destructive_task', arg: id, status: 'pending' })
  const [old, fresh] = [approval('tmp/old-build'), approval('tmp/new-build')]
  const asked: object[] = []
  const { errors } = await openConsole(page, 'chat', {
    'GET /api/chat/history': () => ({ body: { messages: [
      ...[old, fresh].map(item => ({ role: 'assistant', text: '需要你确认', created_at: at, approval: item })), ...asked,
    ] } }),
    // The server keeps the question. The half of the answer that arrived is on the page only.
    'POST /api/chat': () => {
      asked.push({ role: 'user', text: '几点开会', created_at: at })
      return { headers: { 'content-type': 'text/event-stream' }, raw: 'event: delta\ndata: {"text":"下午三点，在二楼"}\n\n' }
    },
    'POST /api/approvals/tmp%2Fold-build/approve': { status: 404, body: { error: 'not found' } },
    'POST /api/approvals/tmp%2Fnew-build/approve': () => { fresh.status = 'approved'; return CUT_OFF },
  })
  await page.locator('.chat-composer textarea').fill('几点开会')
  await page.getByRole('button', { name: '发送', exact: true }).click()
  await expect(page.getByText('下午三点，在二楼')).toBeVisible()
  const press = (name: string) => page.locator('.chat-approval-card', { hasText: name }).getByRole('button', { name: '批准' }).click()
  const settled = (name: string) => page.locator('.chat-approval-record', { hasText: name })
  await press('tmp/old-build')
  await expect(settled('tmp/old-build')).toContainText('已过期')
  await press('tmp/new-build')
  // Done, but how is not known yet, so there is nothing left to press again.
  await expect(settled('tmp/new-build')).toContainText('已处理')
  await expect(page.getByText('操作的结果没有传回来')).toBeVisible()
  await expect(page.getByText('下午三点，在二楼')).toBeVisible()
  await page.getByRole('button', { name: '重试', exact: true }).click()
  await expect(settled('tmp/new-build')).toContainText('已批准')
  expect(errors).toEqual([])
})

test('chat: approve an action, and then the conversation cannot be read', async ({ page }) => {
  const approval = { id: 'ap-1', tool_name: 'pi.destructive_task', arg: 'tmp/old-build', status: 'pending' }
  let signal = true
  const { errors } = await openConsole(page, 'chat', {
    'GET /api/chat/history': () => signal ? { body: { messages: [{ role: 'assistant', text: '需要你确认', created_at: at, approval }] } } : { status: 503, body: {} },
    'POST /api/approvals/ap-1/approve': () => { approval.status = 'approved'; signal = false; return CUT_OFF },
  })
  await page.locator('.chat-approval-card').getByRole('button', { name: '批准' }).click()
  await expect(page.getByText('操作的结果没有传回来')).toBeVisible()
  await expect(page.locator('.chat-approval-record')).toContainText('已处理')
  signal = true
  await page.getByRole('button', { name: '重试', exact: true }).click()
  await expect(page.locator('.chat-approval-record')).toContainText('已批准')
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
  await expect(shown.getByRole('status')).toContainText('已开始持续改进「Shop」')
  await expect(shown.getByRole('button', { name: '开始', exact: true })).toBeDisabled()
  await expect(page.locator('.chat-inline-error')).toHaveCount(0)
  expect(writes).toEqual([sent('POST /api/chat/actions', { action_id: 'act-1' })])
  expect(errors).toEqual([])
})

test('chat: press a button that goes on with a step on this page', async ({ page }) => {
  // The stored conversation says that the button was pressed, but not what the page has to do next.
  const card = (id: string, label: string, action: string, outcome: string, payload = {}) => ({
    id, title: label, text: '', used: false, outcome: '', buttons: [{ id: `press-${id}`, label, action, style: 'secondary', payload }], then: outcome,
  })
  const cards = [
    card('a', '让它开始干活', 'prefill_timed_goal', '已填到输入框，确认后发送就开始', { repo_id: 'repo-a', repo_name: 'Shop' }),
    card('d', '去创建项目', 'prefill_create_project', '请在输入框中补充项目名称'),
    card('b', '不是', 'reject_clarified_intent', '好的，按普通对话回答'),
    card('c', '改一改', 'edit_timed_goal', '已转到「项目 › 目标」修改', { repo_id: 'repo-a', worktree_id: 'wt-a', goal_outcome: '首页一秒内打开' }),
  ]
  const { writes, errors } = await openConsole(page, 'chat', {
    ...PROJECT_PAGE,
    'GET /api/chat/history': () => ({ body: { messages: cards.map(item => (
      { role: 'assistant', text: item.title, kind: 'action_card', created_at: at, action_card: item }
    )) } }),
    'POST /api/chat/actions': body => {
      const pressed = cards.find(item => item.buttons[0].id === body.action_id)!
      Object.assign(pressed, { used: true, outcome: pressed.then })
      return CUT_OFF
    },
  })
  const press = (label: string) => page.locator('.chat-action-card').getByRole('button', { name: label, exact: true }).click()
  const box = page.locator('.chat-composer textarea')
  await press('让它开始干活')
  await expect(box).toHaveValue('在 Shop 上持续改进 2 小时：')
  await press('去创建项目')
  await expect(box).toHaveValue('帮我创建一个项目叫 ')
  await press('不是')
  await expect(page.getByText('服务器的回复没有传回来，请把刚才那句话再发一次。')).toBeVisible()
  await press('改一改')
  await expect(page.locator('.sup-goals-view textarea').first()).toHaveValue('首页一秒内打开')
  expect(writes).toHaveLength(4)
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
  const run = (id: number, name: string) => ({
    id, routine_id: id, routine_name: name, status: 'approval_pending', trigger: 'schedule', output: '要删除旧日志', started_at: at, finished_at: at,
    read_at: null, approval_id: `tok-${id}`, approval: { id: `tok-${id}`, status: 'pending' },
  })
  const [disk, logs] = [run(1, '清理磁盘'), run(2, '清理日志')]
  // The first press comes to nothing (another task was running), the second one is done.
  const presses = [{}, { status: 'executed', approval: { id: 'tok-1', status: 'approved' } }]
  const { writes, errors } = await openConsole(page, 'inbox', {
    'GET /api/inbox': () => ({ body: { unread: 2, items: [disk, logs] } }),
    'POST /api/approvals/tok-1/approve': () => { Object.assign(disk, presses.shift()); return CUT_OFF },
    'POST /api/approvals/tok-2/approve': () => { Object.assign(logs, { status: 'expired', approval: { id: 'tok-2', status: 'expired' } }); return CUT_OFF },
  })
  const row = (name: string) => page.locator('.pending-row', { hasText: name })
  const again = '处理的结果没有传回来。这条还在等你处理，可以再点一次。'
  await row('清理磁盘').getByRole('button', { name: '批准' }).click()
  await expect(row('清理磁盘')).toContainText(again)
  await expect(row('清理日志')).not.toContainText(again)
  await row('清理磁盘').getByRole('button', { name: '批准' }).click()
  await page.locator('.pending-history > summary').click()
  await expect(page.locator('.pending-history .pending-row')).toContainText('清理磁盘')
  await expect(row('清理磁盘').locator('.pending-outcome')).toHaveText('已批准')

  // Too late: there is nothing left to press again.
  await row('清理日志').getByRole('button', { name: '批准' }).click()
  await expect(row('清理日志').getByRole('button', { name: '去看' })).toBeVisible()
  await expect(row('清理日志')).not.toContainText(again)
  const press = sent('POST /api/approvals/tok-1/approve', {})
  expect(writes).toEqual([press, press, sent('POST /api/approvals/tok-2/approve', {})])
  expect(errors).toEqual([])
})

test('待处理: approve what is no longer listed afterwards', async ({ page }) => {
  let items = [{
    id: 'ap-1', kind: 'tool', source: 'chat', tool_name: 'email.send', summary: '发送周报', danger: 'write', arg: 'boss@example.com', editable: false, draft: null,
    created_at: at, session_id: 's',
  }]
  const { writes, errors } = await openConsole(page, 'inbox', {
    'GET /api/approval-inbox': () => ({ body: { items, counts: { total: items.length } } }),
    'POST /api/approval-inbox/ap-1/approve': () => { items = []; return CUT_OFF },
  })
  await page.getByRole('list', { name: '待处理' }).getByRole('button', { name: '批准' }).click()
  await page.locator('.pending-history > summary').click()
  // Approved, refused or expired: nobody knows, so nothing is claimed.
  await expect(page.locator('.pending-history')).toContainText('结果不确定')
  await expect(page.locator('.pending-history')).not.toContainText('已批准')
  expect(writes).toHaveLength(1)
  expect(errors).toEqual([])
})

test('待处理: approve, and then the list cannot be read', async ({ page }) => {
  const waiting = (id: string, summary: string) => ({
    id, kind: 'tool', source: 'chat', tool_name: 'notes.add', summary, danger: 'write', arg: summary, editable: false, draft: null, created_at: at, session_id: 's',
  })
  const items = [waiting('ap-1', '发送周报'), waiting('ap-2', '删除草稿'), waiting('ap-3', '归档日志')]
  let signal = true
  const { writes, errors } = await openConsole(page, 'inbox', {
    'GET /api/approval-inbox': () => signal ? { body: { items, counts: { total: items.length } } } : { status: 503, body: {} },
    // Another task was running: nothing was done, and nobody heard it.
    'POST /api/approval-inbox/ap-1/approve': () => { signal = false; return CUT_OFF },
    'POST /api/approval-inbox/ap-2/reject': () => { signal = true; items.splice(1, 1); return { status: 404, body: { error: 'not found' } } },
  })
  const open = page.getByRole('list', { name: '待处理' }).locator('.pending-row')
  const again = '处理的结果没有传回来。这条还在等你处理，可以再点一次。'
  await open.filter({ hasText: '发送周报' }).getByRole('button', { name: '批准' }).click()
  // The list on the page is older than the press, so it does not say whether the row still waits.
  await expect(open).toHaveCount(2)
  await expect(page.getByText(again)).toHaveCount(0)
  await page.locator('.pending-history > summary').click()
  const past = page.getByRole('list', { name: '历史' }).locator('.pending-row')
  await expect(past).toHaveCount(1)
  await expect(past).toContainText('结果不确定')

  await open.filter({ hasText: '删除草稿' }).getByRole('button', { name: '拒绝' }).click()
  await expect(past).toHaveCount(1)
  await expect(past).toContainText('删除草稿')
  await expect(past).toContainText('已过期')
  await expect(open.filter({ hasText: '发送周报' })).toContainText(again)
  await expect(open.filter({ hasText: '归档日志' })).not.toContainText(again)
  expect(writes).toHaveLength(2)
  expect(errors).toEqual([])
})

test('待处理: a routine\'s approval is one row, before and after', async ({ page }) => {
  let run: any = {
    id: 1, routine_id: 1, routine_name: '清理磁盘', status: 'approval_pending', trigger: 'schedule', output: '要删除旧日志', started_at: at, finished_at: at,
    read_at: null, approval_id: 'tok-1', approval: { id: 'tok-1', status: 'pending' },
  }
  let items = [{
    id: 'tok-1', kind: 'tool', source: 'routine', routine_id: 1, routine_name: '清理磁盘', tool_name: 'pi.destructive_task', summary: '删除旧日志', danger: 'destructive',
    arg: '/var/log/old', editable: false, draft: null, created_at: at, session_id: 's',
  }]
  const { errors } = await openConsole(page, 'inbox', {
    'GET /api/inbox': () => ({ body: { unread: 1, items: [run] } }),
    'GET /api/approval-inbox': () => ({ body: { items, counts: { total: items.length } } }),
    'POST /api/approval-inbox/tok-1/approve': () => {
      items = []
      run = { ...run, status: 'executed', approval: { id: 'tok-1', status: 'approved' } }
      return CUT_OFF
    },
  })
  const rows = page.locator('.pending-row')
  await expect(rows).toHaveCount(1)
  await rows.getByRole('button', { name: '批准' }).click()
  await page.locator('.pending-history > summary').click()
  await expect(rows).toHaveCount(1)
  // The reply was lost, but the inbox knows.
  await expect(rows.locator('.pending-outcome')).toHaveText('已批准')
  expect(errors).toEqual([])
})

test('memory: keep a sentence', async ({ page }) => {
  const items: object[] = []
  const replies = [CUT_OFF, { status: 201, body: { ok: true, id: 1 } }]
  const { writes, errors } = await openConsole(page, 'memory', {
    'GET /api/memory': () => ({ body: { items, counts: { profile: items.length, log: 0 }, shared: false, profile_cap: 8 } }),
    'POST /api/memory': body => {
      // The same sentence twice is kept once.
      if (!items.length) items.push({ id: 1, kind: 'profile', source: 'owner', text: body.text, day: '2026-12-28', created_at: at, updated_at: at, source_channel: 'web' })
      return replies.shift()!
    },
  })
  const box = page.getByLabel('添加一条记忆')
  await box.fill('我喜欢简短回答')
  await page.getByRole('button', { name: '记住', exact: true }).click()
  // The server refuses with a 200 as well, so the text stays until somebody says it is kept.
  await expect(page.getByText('服务器的回复没有传回来，请再点一次「记住」。')).toBeVisible()
  await expect(box).toHaveValue('我喜欢简短回答')
  await page.getByRole('button', { name: '记住', exact: true }).click()
  await expect(page.getByText('已记住。')).toBeVisible()
  await expect(box).toHaveValue('')
  expect(writes[1]).toEqual(writes[0])
  expect(errors).toEqual([])
})

test('值守: run a patrol', async ({ page }) => {
  const found = { source: 'host.disk', severity: 'warning', title: '磁盘快满了', summary: '只剩 2 GB', fingerprint: 'host.disk', created_at: at }
  const replies = [CUT_OFF, { body: { ok: true, is_healthy: false, alerts: [found], suppressed: [], timestamp: at } }]
  const { last, errors } = await openConsole(page, 'teammate', {
    // What a patrol started here finds is only in its reply; it is not added to this list.
    'GET /api/teammate/status': { body: {
      enabled: true, is_paused: false, paused_until: null, muted_sources: [], interval_seconds: 300, cooldown_seconds: 7200, last_patrol_at: at,
      total_alerts_count: 0, recent_alerts: [], monitored_services: [], thresholds: { disk_pct: 90, disk_gb: 3, load_ratio: 2, error_burst: 5 },
      status_text: '',
    } },
    'POST /api/teammate/patrol': () => replies.shift()!,
  }, { features: { teammate: true } })
  await page.getByRole('button', { name: '立即巡检' }).click()
  await expect(page.getByText('巡检的结果没有传回来，请再点一次「立即巡检」。')).toBeVisible()
  await expect(page.getByText('巡检没有完成')).toHaveCount(0)
  await page.getByRole('button', { name: '立即巡检' }).click()
  await expect(page.getByText('磁盘快满了')).toBeVisible()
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
