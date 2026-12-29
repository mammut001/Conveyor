import type { SupervisorTaskDetail } from '../types'

// ---------------------------------------------------------------------------
// 目标（goal-driven loop）contract types — mirrors supervisor_goals.py payloads.
// All owner-facing copy is Simplified Chinese; raw backend codes never render.
// ---------------------------------------------------------------------------

export type GoalState = 'running' | 'waiting_user' | 'waiting_quota' | 'achieved' | 'stopped' | 'exhausted' | 'failed'
export type GoalMode = 'outcome' | 'continuous'

export type Goal = {
  id: string
  repo_id: string
  worktree_id: string
  title: string
  outcome: string
  max_iterations: number
  role_overrides: Record<string, unknown>
  state: GoalState
  created_at: string
  updated_at: string
  question: string
  summary: string
  stop_reason: string
  last_next_prompt: string
  iterations_used?: number
  deadline_at?: string | null
  mode?: GoalMode
  resume_at?: string | null
  rounds_passed?: number
  rounds_total?: number
  remaining_seconds?: number | null
  /** 这个目标已经花掉的模型用量；老服务器不会带这个字段，读的时候按没有处理。 */
  usage?: GoalUsage | null
  /** 这个目标改动了验证相关文件（检查脚本、已有测试、CI/测试配置）时的中文提示；没有可疑改动时为空或不带。 */
  integrity_warnings?: string[]
}

/** 模型用量：后端 conveyor/agents/agent_supervisor.py 里 usage 字典的原样拷贝。 */
export type GoalUsage = {
  input_tokens: number
  output_tokens: number
  cached_input_tokens: number
  runs_with_usage: number
  runs_without_usage: number
  /** 开始记录用量之前就跑完的执行轮次；老服务器不带这个字段，读的时候按 0 处理。 */
  runs_before_recording?: number
}

export type Iteration = {
  n: number
  task_id: string
  prompt: string
  decision: '' | 'continue' | 'achieved' | 'ask_user' | 'give_up'
  decision_reason: string
  started_at: string
  finished_at: string
  task_final_state: string
  task_state: string
  passed?: boolean
  round_title?: string
}

export type GoalDetail = Goal & {
  iterations: Iteration[]
  iterations_used: number
}

/** 任务详情里这一行用得到的字段（后端还会带上 started_at）。 */
export type GoalRoundTask = SupervisorTaskDetail & { started_at?: string | null }
