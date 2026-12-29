import { expect, type Page, type Route } from '@playwright/test'

// The console on a stand-in server. It answers what a test says in `replies` and keeps every write.

export type Write = { call: string; body: unknown; askedByPage: boolean }
export type Reply = { status?: number; body?: unknown; raw?: string | Buffer; headers?: Record<string, string>; after?: number }
export type Replies = Record<string, Reply | ((body: any) => Reply)>

const TOKEN = 'stand-in-token'
const AGENT = {
  id: 'default', name: 'Conveyor', color: '#f97316', is_default: true, session_id: 's-default', instructions: '',
  workspace_path: '', status: 'idle', last_message: '', last_activity: '', created_at: '', updated_at: '',
}

export async function openConsole(page: Page, view: string, replies: Replies, { agents = true, sidePanel = true, features = {} as Record<string, boolean> } = {}) {
  const writes: Write[] = []
  const errors: string[] = []
  page.on('pageerror', error => errors.push(error.message))
  await page.addInitScript(({ token, panel }) => {
    localStorage.setItem('conveyor-token', token)
    localStorage.setItem('conveyor-context-panel', panel)
    localStorage.setItem('conveyor-chat-context-panel', panel)
  }, { token: TOKEN, panel: sidePanel ? 'open' : 'closed' })
  await page.route('**/api/**', async (route: Route) => {
    const request = route.request()
    const url = new URL(request.url())
    const method = request.method()
    const text = request.postData()
    const headers = request.headers()
    if (headers.authorization !== `Bearer ${TOKEN}`) return route.fulfill({ status: 401, body: '{}' })
    if (method !== 'GET') {
      // The server refuses a JSON body that does not say it is one.
      if (text !== null && headers['content-type'] !== 'application/json') return route.fulfill({ status: 415, body: '{}' })
      writes.push({
        call: `${method} ${url.pathname}${url.search}`, body: text === null ? null : JSON.parse(text),
        askedByPage: headers['x-requested-with'] === 'XMLHttpRequest',
      })
    }
    const known = replies[`${method} ${url.pathname}`] ?? DEFAULTS[`${method} ${url.pathname}`]
    const reply = typeof known === 'function' ? known(text === null ? null : JSON.parse(text)) : known
    if (reply?.after) await new Promise(resolve => setTimeout(resolve, reply.after))
    return route.fulfill({
      status: reply?.status || 200, headers: { 'content-type': 'application/json', ...reply?.headers },
      body: reply?.raw ?? JSON.stringify(reply?.body ?? (method === 'GET' ? { items: [], sessions: [], jobs: [], approvals: [], messages: [], events: [] } : {})),
    })
  })
  const DEFAULTS: Replies = {
    'GET /api/system/status': { body: {
      uptime_seconds: 10, load_average: [0.2, 0.1, 0.1], cpu_count: 2, memory: { total: null, available: null },
      disk: { total: 1000, used: 0, free: 1000 }, queue: { depth: 0, paused: false, states: {} },
      channels: { telegram: { configured: true }, feishu: { configured: false } }, nodes: [],
      features: { agents, long_term_memory: true, routines: true, approval_inbox: true, skills: true, mcp: true, webhooks: true, agent_supervisor: true, ...features },
    } },
    'GET /api/agents': { body: { enabled: agents, agents: agents ? [AGENT] : [] } },
    'GET /api/config/provider': { body: {
      provider_id: 'deepseek', provider_name: 'DeepSeek', model: 'deepseek-chat', reasoning_effort: 'minimal',
      base_url: 'https://api.deepseek.com/v1', wire_api: 'chat', env_key: 'DEEPSEEK_API_KEY', api_key_configured: true, api_key_hint: '••••8a34',
    } },
    'GET /api/computer/status': { body: { armed: false, arm_remaining_seconds: 0, screenshots: [], screen_preview_enabled: true } },
    'GET /api/nodes': { body: { nodes: [] } },
    'GET /api/takeover/status': { status: 404 },
    'GET /api/screen/status': { body: { enabled: false } },
    'GET /api/routines': { body: { routines: [] } },
    'GET /api/reminders': { body: { reminders: [] } },
    'GET /api/inbox': { body: { unread: 0, items: [] } },
    'GET /api/browser/approvals': { body: { approvals: [], kill_switch: false } },
    'GET /api/supervisor/goals': { body: { goals: [] } },
    'GET /api/supervisor/tasks': { body: { tasks: [] } },
    'GET /api/supervisor/repositories': { body: { repositories: [] } },
  }
  await page.goto(`/#${view}`)
  await expect(page.locator('main.app-shell')).toBeVisible()
  return { writes, errors, last: () => writes[writes.length - 1] }
}

export const sent = (call: string, body: unknown, askedByPage = false): Write => ({ call, body, askedByPage })

/** The change was made, but the reply that says so was cut off: signal lost, server restarting. */
export const CUT_OFF: Reply = { raw: '{"id":"x","na' }

export const worktree = (id: string) => ({
  id, path: `/srv/${id}`, branch: 'feat/a', head: 'a1b2c3d4e5f6', is_main: false, managed: true, locked: false, chat_session_id: `web:web-console:${id}`,
})
export const project = (id: string, name: string, tree: string) => ({
  id, name, path: `/srv/${id}`, source_machine: 'dev', validation_source: 'none', worktrees: [worktree(tree)],
})
export const task = (id: string, state: string, goal = '修登录') => ({
  id, goal, repo_path: '/srv/repo-a', worktree_path: '/srv/wt-a', branch: 'feat/a', state, stage: 'done',
  created_at: '2026-12-28T00:00:00Z', updated_at: '2026-12-28T01:00:00Z', metadata: { repo_id: 'repo-a', worktree_id: 'wt-a' },
})
const noChecks = (id: string) => ({ body: { repo_id: id, candidates: [], selected: [], source: 'repo', env_commands: [], effective: [] } })
const role = { executor: 'claude', model: null, available: true }

/** The 项目 page with the project Shop, whose only worktree has no task yet. */
export const PROJECT_PAGE: Replies = {
  'GET /api/supervisor/capabilities': { body: {
    enabled: true, coordinator: { executor: 'pi', model: 'x' }, roles: { analyst: role, implementer: role, reviewer: role },
    executors: [{ name: 'claude', label: 'Claude Code', available: true }], deployment: { configured: true, can_start: true, reason: null }, source_machine: 'dev',
  } },
  'GET /api/supervisor/repositories': { body: { repositories: [project('repo-a', 'Shop', 'wt-a')] } },
  'GET /api/supervisor/deployments': { body: { deployments: [], count: 0 } },
  'GET /api/supervisor/repositories/repo-a/validation': noChecks('repo-a'),
  'GET /api/supervisor/repositories/repo-b/validation': noChecks('repo-b'),
}
