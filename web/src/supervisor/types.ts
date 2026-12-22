import type { WorkerCheck } from '../components/WorkersPanel'

/** The subset of GET /api/workers the role badges need: does Pi actually work right now. */
export type SupervisorWorkersData = {
  workers?: Array<{ id: string; installed: boolean; last_check?: WorkerCheck | null }>
  active?: string | null
} | null

export type SupervisorExecutorModel = { id: string; name: string }

export type SupervisorExecutorInfo = {
  name: string
  label: string
  available: boolean
  reason?: string
  models?: SupervisorExecutorModel[]
}

export type SupervisorRoleConfig = {
  executor: string
  model: string | null
  available: boolean
  reason?: string
}

export type SupervisorRoleKey = 'analyst' | 'implementer' | 'reviewer'

export type SupervisorCapabilities = {
  enabled: boolean
  missing_search_tools?: string[]
  coordinator: { executor: string; model: string | null }
  roles: Record<SupervisorRoleKey, SupervisorRoleConfig>
  executors: SupervisorExecutorInfo[]
  deployment: {
    configured: boolean
    can_start: boolean
    reason?: string
    source_machine?: string
    target_machine?: string
  }
  source_machine?: string
}

export type SupervisorWorktree = {
  id: string
  path: string
  branch: string
  head: string
  is_main: boolean
  managed: boolean
  locked: boolean
  active_task_id?: string
  active_task_state?: string | null
  chat_session_id?: string
  /** 创建工作目录的时间；老服务器不带这个字段，读的时候按「没有」处理。 */
  created_at?: string
  /** "ready" = 文件夹在位；"missing" = 文件夹丢了，改动还在分支上（可以「恢复工作目录」）。 */
  state?: string
  /** 文件夹丢了的快捷判断（老服务器不带这个字段，按在位处理）。 */
  missing?: boolean
  /** 文件夹丢了时：分支比主分支多出来的提交数。 */
  ahead_of_base?: number
}

export type SupervisorRepo = {
  id: string
  name: string
  path: string
  worktrees: SupervisorWorktree[]
  source_machine?: string
  /** "env" = server admin configured, "repo" = owner picked, "none" = nothing selected. */
  validation_source?: 'env' | 'repo' | 'none'
  archived_at?: string | null
}

export type SupervisorTask = {
  id: string
  goal: string
  repo_path?: string
  worktree_path?: string
  branch?: string
  base_sha?: string
  current_sha?: string
  state: string
  stage?: string
  repair_round?: number
  max_repair_rounds?: number
  created_at?: string
  updated_at?: string
  error?: string | null
  metadata?: {
    repo_id?: string
    worktree_id?: string
    acceptance_criteria?: string
    roles?: Record<string, { executor?: string; model?: string | null } | string>
    session_id?: string
    result_summary?: string
    changed_files?: Array<string | { path?: string; file?: string; name?: string; status?: string }>
    pr_status?: string
    [key: string]: unknown
  } | null
}

export type SupervisorHandoff = {
  id?: string | number
  from_role?: string
  to_role?: string
  stage?: string
  summary?: string
  created_at?: string
  [key: string]: unknown
}

export type SupervisorExecution = {
  id?: string | number
  role?: string
  executor?: string
  model?: string
  stage?: string
  status?: string
  output?: string
  error?: string
  started_at?: string
  finished_at?: string
  [key: string]: unknown
}

export type SupervisorAcceptance = {
  passed?: boolean
  status?: string
  criteria?: string
  summary?: string
  checks?: Array<{ name?: string; status?: string; detail?: string }>
  [key: string]: unknown
}

export type SupervisorTaskDetail = SupervisorTask & {
  handoffs?: SupervisorHandoff[]
  acceptance?: SupervisorAcceptance | null
  executions?: SupervisorExecution[]
  summary?: string
}

export type DeploymentStageKey = 'local_ci' | 'tailscale_transfer' | 'vps_verify' | 'service_switch' | 'health_check'

export type SupervisorDeploymentStage = {
  stage: string
  status: string
  detail?: string
  started_at?: string
  finished_at?: string
}

export type SupervisorDeployment = {
  id: string
  task_id?: string | null
  source_machine?: string | null
  target_machine?: string | null
  build_version?: string | null
  live_version?: string | null
  stage?: string | null
  status: string
  started_at?: string | null
  finished_at?: string | null
  error?: string | null
  metadata?: Record<string, unknown> | null
  stages?: SupervisorDeploymentStage[]
}

export type RoleOverrideEntry = {
  executor: string
  model: string
}

export type RoleOverrides = Record<SupervisorRoleKey, RoleOverrideEntry>

export type WorktreeDraft = {
  goal: string
  acceptanceCriteria: string
  preparedSessionId?: string
  fromSuggestion?: boolean
  handoffMode?: 'review' | 'read_only' | 'retry'
  roleOverrides?: Partial<RoleOverrides>
}

export type PendingDispatch = {
  fingerprint: string
  requestId: string
  taskId?: string
}

export type WorktreeDataSnapshot = {
  tasks: SupervisorTask[]
  selectedTaskId: string
  userSelected?: boolean
  taskDetail: SupervisorTaskDetail | null
  deployments: SupervisorDeployment[]
  loaded: boolean
  error: string
}

export type SupervisorNavigationRequest = {
  nonce: number
  repoId: string
  worktreeId?: string
  tab?: 'goals' | 'workspace'
  goalOutcome?: string
  goalId?: string
  showChanges?: boolean
}
