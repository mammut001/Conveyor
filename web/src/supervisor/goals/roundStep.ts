import { supExecutorLabel, supStageLabel, supStateLabel } from '../labels'
import type { SupervisorRoleKey } from '../types'
import type { GoalRoundTask } from './types'

// 任务状态里这些算「已经结束」：任务停了但评估结论还没写出来时，才提示「正在判断下一步…」。
const TASK_TERMINAL_STATES = ['completed', 'failed', 'cancelled', 'interrupted', 'missing']

/** Not the same set as `isTerminalTaskState` in `supervisor/taskState.ts`: this one knows `missing` and omits `succeeded`. */
export function isRoundTaskTerminal(state?: string | null): boolean {
  return TASK_TERMINAL_STATES.includes((state || '').trim().toLowerCase())
}

// 这一轮的任务已经停下来（结束或在等人）：接下来是评估器判断下一步。
const ROUND_TASK_SETTLED_STATES = [
  ...TASK_TERMINAL_STATES,
  'succeeded',
  'waiting_user',
  'waiting_for_user',
  'waiting_for_human',
]

const HAS_CHINESE = /[\u4e00-\u9fff]/

export function isRoundTaskSettled(state?: string | null): boolean {
  return ROUND_TASK_SETTLED_STATES.includes((state || '').trim().toLowerCase())
}

/** 这一轮现在在做哪一步：只返回白话中文。 */
export function goalRoundStepLabel(
  state?: string | null,
  stage?: string | null,
  repairRound?: number | null,
): string {
  const s = (state || '').trim().toLowerCase()
  // 后端阶段可能带「:轮次」后缀（例如 implementation:1），只看前半截。
  const st = (stage || '').trim().toLowerCase().split(':')[0]
  const repair = Math.max(0, Math.floor(Number(repairRound) || 0))
  if (!s) return '准备中'
  if (isRoundTaskSettled(s)) return '正在判断下一步…'
  if (s === 'repair_pending' || st === 'repair') return `自动修复第 ${Math.max(1, repair)} 轮`
  if (s === 'analyzing' || st === 'analysis' || st === 'analyzing') return '分析中'
  if (s === 'implementing' || st === 'implementation' || st === 'implementing') {
    return repair > 0 ? `自动修复第 ${repair} 轮` : '动手改'
  }
  if (st === 'validation') return '运行自动检查'
  if (s === 'reviewing' || st === 'review' || st === 'reviewing') return '检查中'
  if (s === 'dispatching' || s === 'pending_dispatch' || s === 'created') return '准备中'
  const stageLabel = st ? supStageLabel(st, s) : ''
  if (HAS_CHINESE.test(stageLabel)) return stageLabel
  const stateLabel = supStateLabel(s)
  if (HAS_CHINESE.test(stateLabel)) return stateLabel
  return '正在进行'
}

// 每一步对应哪个角色：执行记录里找不到正在跑的那条时，用任务里登记的角色执行者。
function stepRole(state: string, stage: string): SupervisorRoleKey | '' {
  const s = state.trim().toLowerCase()
  const st = stage.trim().toLowerCase().split(':')[0]
  if (st === 'validation') return ''
  if (s === 'analyzing' || st === 'analysis') return 'analyst'
  if (s === 'implementing' || s === 'repair_pending' || st === 'implementation' || st === 'repair') return 'implementer'
  if (s === 'reviewing' || st === 'review') return 'reviewer'
  return ''
}

/** 谁在做：正在跑的执行记录优先；自动检查由服务器自己跑，不写执行者。 */
export function goalRoundExecutor(task: GoalRoundTask | null, state: string, stage: string): string {
  if (!task) return ''
  const role = stepRole(state, stage)
  if (!role) return ''
  const executions = Array.isArray(task.executions) ? task.executions : []
  for (let i = executions.length - 1; i >= 0; i -= 1) {
    const ex = executions[i]
    if (!ex || typeof ex !== 'object') continue
    const status = (ex.status || '').trim().toLowerCase()
    if (status !== 'running' || (ex.finished_at || '').trim()) continue
    const name = (ex.executor || '').trim()
    if (!name || name === 'operator-validation') return ''
    return supExecutorLabel(name)
  }
  const roles = task.metadata?.roles
  const entry = roles ? roles[role] : undefined
  const name = typeof entry === 'string' ? entry : entry?.executor || ''
  return name.trim() ? supExecutorLabel(name) : ''
}
