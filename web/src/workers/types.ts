export type WorkerQuota = {
  state: 'available' | 'cooling'
  reset_at: number | null
  reason: string | null
}

export type UsageWindow = {
  name: string
  used_percent: number
  resets_at: number | null
}

export type WorkerUsage = {
  windows: UsageWindow[]
  plan: string | null
  fetched_at: number | null
  available: boolean
}

export type SwitchLogEntry = {
  at: number
  from: string | null
  to: string
  reason: 'threshold' | 'quota_error' | 'unavailable' | string
  detail?: string
}

export type Worker = {
  id: string
  label: string
  installed: boolean
  version: string | null
  path: string | null
  auth: 'ok' | 'needs_login' | 'unknown'
  login_command: string | null
  install_command: string | null
  install_supported: boolean
  runnable: boolean
  enabled: boolean
  priority: number
  quota: WorkerQuota
  models_supported?: boolean
  model?: string | null
  login_supported?: boolean
  auth_hint?: string | null
  provider?: { configured: boolean; explicit?: boolean; provider_name: string | null; model: string | null } | null
  usage?: WorkerUsage
  threshold_percent?: number
  over_threshold?: boolean
  /** Last 测试 result: null = never tested, ok:null+kind:unsupported = cannot be tested. */
  last_check?: WorkerCheck | null
}

/** Result of POST /api/workers/<id>/check: does this executor actually work right now. */
export type WorkerCheck = {
  ok: boolean | null
  worker_id: string
  provider: string | null
  provider_name?: string | null
  model: string | null
  latency_ms: number | null
  kind: string
  message: string
  detail?: string | null
  checked_at: string | null
}

export type WorkersPayload = {
  enabled: boolean
  install_enabled: boolean
  workers: Worker[]
  active: string | null
  switch_log?: SwitchLogEntry[]
}


export type Problem = { message: string; detail?: string }
export type ServerError = { error?: string; code?: string; status?: number }
export type LoginState = 'waiting_url' | 'open_url' | 'needs_code' | 'done' | 'failed'


export type LoginSessionState = {
  session: string
  state: LoginState | 'cancelled'
  url: string | null
  message: string
  codeDraft: string
  codeError: string
  submittingCode: boolean
  canceling: boolean
}

export type WorkerModelsData = {
  models: { id: string; label: string }[]
  cached_at?: number
}

/** One request of the 执行者 page. `data` is null when a change was made but the reply was cut off. */
export type WorkersCall = (path: string, method?: string, body?: unknown) => Promise<
  | { ok: false; status: number; data: null; err: ServerError }
  | { ok: true; status: number; data: unknown; err: ServerError }
>
