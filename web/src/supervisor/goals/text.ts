import type { Goal, GoalDetail, GoalState, GoalUsage } from './types'

export function roundPromptSummary(prompt: string): string {
  if (!prompt.startsWith('这是目标「')) return prompt
  const blankLineIndex = prompt.indexOf('\n\n')
  if (blankLineIndex === -1) return prompt
  let summary = prompt.slice(blankLineIndex + 2)
  if (summary.startsWith('本轮要做：')) {
    summary = summary.slice(5)
  }
  const trimmed = summary.trim()
  return trimmed || prompt
}

const GOAL_STATE_LABELS: Record<GoalState, string> = {
  running: '进行中',
  waiting_user: '等你回复',
  waiting_quota: '等待额度恢复',
  achieved: '已达成',
  stopped: '已停止',
  exhausted: '已用完轮数',
  failed: '失败',
}

const GOAL_DECISION_LABELS: Record<string, string> = {
  continue: '继续下一轮',
  achieved: '已达成',
  ask_user: '需要你决定',
  give_up: '放弃',
}

const GOAL_ACTIVE_STATES: GoalState[] = ['running', 'waiting_user', 'waiting_quota']

export function goalStateLabel(state?: string | null): string {
  const key = (state || '').trim().toLowerCase() as GoalState
  return GOAL_STATE_LABELS[key] || state || '未知'
}

export function goalDecisionLabel(decision?: string | null): string {
  const key = (decision || '').trim().toLowerCase()
  if (!key) return ''
  return GOAL_DECISION_LABELS[key] || ''
}

export function isActiveGoalState(state?: string | null): boolean {
  return GOAL_ACTIVE_STATES.includes((state || '').trim().toLowerCase() as GoalState)
}

// 目标标题：第一行、空白叠成一个空格、最长 40 个字再加「…」。后端老数据可能存着
// `[truncated]` 英文标记（或者干脆是空的），这时按同样规则从 outcome 现算一个——
// 老板只看中文，永远不该看到那种标记。
const TITLE_MAX_CHARS = 40
const TITLE_ELLIPSIS = '…'

export function goalDisplayTitle(goal?: { title?: string; outcome?: string } | null): string {
  const stored = (goal?.title || '').trim()
  const source = stored && !stored.includes('[truncated]') ? stored : goal?.outcome || ''
  const firstLine = source
    .split('\n')
    .map(line => line.trim())
    .find(line => line.length > 0) || ''
  const collapsed = firstLine.replace(/\s+/g, ' ').trim()
  if (!collapsed) return '新目标'
  return collapsed.length > TITLE_MAX_CHARS ? `${collapsed.slice(0, TITLE_MAX_CHARS)}${TITLE_ELLIPSIS}` : collapsed
}

export function formatRemainingDuration(totalSeconds?: number | null): string {
  if (totalSeconds == null || !Number.isFinite(totalSeconds)) return ''
  const clamped = Math.max(0, Math.floor(totalSeconds))
  const totalMinutes = Math.floor(clamped / 60)
  const hours = Math.floor(totalMinutes / 60)
  const minutes = totalMinutes % 60
  if (hours > 0) return `还剩 ${hours} 小时 ${minutes} 分`
  if (totalMinutes > 0) return `还剩 ${minutes} 分`
  return clamped > 0 ? '还剩不到 1 分钟' : '已到截止时间'
}

export function formatQuotaResumeClock(resumeAt?: string | null): string {
  const raw = (resumeAt || '').trim()
  if (!raw) return '模型额度暂时用完，稍后会自动继续'
  const parsed = new Date(raw)
  if (Number.isNaN(parsed.getTime())) return '模型额度暂时用完，稍后会自动继续'
  const hhmm = parsed.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
  return `模型额度暂时用完，会在 ${hhmm} 自动继续`
}

// 结果卡片怎么说这一步是怎么结束的：全部白话中文。
export function goalResultCopy(
  goal: Goal,
  detail?: GoalDetail | null,
): { headline: string; main: string; extra: string } {
  const state = (goal.state || '').trim().toLowerCase()
  const summary = (detail?.summary || goal.summary || '').trim()
  const reason = (detail?.stop_reason || goal.stop_reason || '').trim()
  const kept = '已做的改动都留在这个工作目录里。'
  switch (state) {
    case 'achieved':
      return {
        headline: '已达成',
        main: summary || reason || `目标已经达成，${kept}`,
        extra: summary && reason && summary !== reason ? reason : '',
      }
    case 'exhausted':
      if (reason === 'deadline') {
        return {
          headline: '时间到',
          main: summary || `时间到了，${kept}`,
          extra: '',
        }
      }
      if (reason === 'quota') {
        return {
          headline: '额度用完',
          main: summary || `模型额度用完了，下次可用时间已经超过截止时间，先停在这里。`,
          extra: '',
        }
      }
      return {
        headline: '轮数用完了，还没有达成',
        main: reason || `已经跑完 ${goal.max_iterations} 轮，目标还没有达成，${kept}`,
        extra: summary,
      }
    case 'failed':
      return {
        headline: '这个目标没有跑成功',
        main: reason || `这一轮没有跑成功，目标已经停止，${kept}`,
        extra: summary,
      }
    case 'stopped':
      return {
        headline: '已经停止',
        main: reason ? `你停止了这个目标（${reason}），${kept}` : `你停止了这个目标，${kept}`,
        extra: summary,
      }
    default:
      return { headline: '目标已结束', main: summary || reason || '目标已结束。', extra: '' }
  }
}

// Backend errors arrive as {error, code}; some messages are English. The owner only
// reads Chinese, so anything without Chinese characters becomes one generic line.
export function goalChineseError(err: unknown): string {
  const raw = err instanceof Error ? err.message.trim() : ''
  if (raw && /[\u4e00-\u9fff]/.test(raw)) return raw
  return '操作没有成功，请稍后再试'
}

export function goalStateTone(state?: string | null): string {
  const key = (state || '').trim().toLowerCase()
  if (key === 'running') return 'running'
  if (key === 'waiting_user' || key === 'waiting_quota') return 'waiting'
  if (key === 'achieved') return 'achieved'
  if (key === 'failed' || key === 'exhausted') return 'failed'
  return 'finished'
}

export function formatGoalTime(value?: string | null): string {
  const raw = (value || '').trim()
  if (!raw) return ''
  const parsed = new Date(raw)
  if (Number.isNaN(parsed.getTime())) return raw
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(parsed.getMonth() + 1)}-${pad(parsed.getDate())} ${pad(parsed.getHours())}:${pad(parsed.getMinutes())}`
}

/** 已经花了多少 token：和后端 format_tokens 同一套舍入规则（先舍入，再选单位）。
 *  <10000 精确到百位并带千分位（约 8,500 token），>=10000 用「万」，
 *  不到 10 万保留一位小数（约 3.4 万 token，末尾的 .0 省略），10 万以上只写整数万（约 12 万 token）。 */
export function formatTokens(n?: number | null): string {
  if (n == null || !Number.isFinite(n) || n <= 0) return '0 token'
  const value = Math.floor(n)
  // 先舍入到百位，再按舍入后的结果选单位：<1 万带千分位，>=1 万用「万」。
  const rounded = (Math.floor(value / 100) + (value % 100 >= 50 ? 1 : 0)) * 100
  // 1..49 舍入后是 0，但确实花了：说「不到 100 token」，而不是「0 token」。
  if (rounded <= 0) return '不到 100 token'
  if (rounded < 10000) return `约 ${rounded.toLocaleString('en-US')} token`
  // 万：不到 10 万保留一位小数（99999 先进位成 10 万，就不再带小数），以上只写整数万。
  const wan = rounded / 10000
  if (wan < 10) return `约 ${wan.toFixed(1).replace(/\.0$/, '')} 万 token`
  return `约 ${Math.floor(wan + 0.5)} 万 token`
}

/** 「已用约 3.4 万 token」+ 同样的备注；一条用量都没有时返回空串（不显示这一行）。 */
export function goalUsageLine(goal?: { usage?: GoalUsage | null } | null): string {
  // 老服务器可能只带一部分字段，读的时候一律按「没有」处理，不抛错。
  const usage = goal?.usage as Partial<GoalUsage> | null | undefined
  if (!usage) return ''
  const runsWithUsage = usage.runs_with_usage ?? 0
  const runsWithoutUsage = usage.runs_without_usage ?? 0
  // 开始记录用量之前就跑掉的轮次：不是执行者不报告，是那时候还没有记录。
  const runsBeforeRecording = usage.runs_before_recording ?? 0
  // 一条用量都没有，但这些轮次都早于记录起点：没有 token 数可显示，改成说明一句。
  if (runsWithUsage <= 0) {
    return runsBeforeRecording > 0 ? '这个目标是在开始记录用量之前跑的' : ''
  }
  const total = (usage.input_tokens ?? 0) + (usage.output_tokens ?? 0)
  let phrase = `已用${formatTokens(total)}`
  const notes: string[] = []

  const cached = usage.cached_input_tokens ?? 0
  if (cached > 0 && total > 0) {
    const pct = Math.round(100 * cached / total)
    if (pct > 0) notes.push(`约 ${pct}% 命中缓存`)
  }
  if (runsWithoutUsage > 0) notes.push('部分执行者没有报告用量')
  else if (runsBeforeRecording > 0) notes.push('更早的轮次还没开始记录用量')

  if (notes.length > 0) {
    phrase += `（${notes.join('；')}）`
  }
  return phrase
}

/** 「已经 3 分 12 秒」：不到一分钟只说秒，一小时以上只说小时和分。 */
export function goalElapsedLabel(totalSeconds: number): string {
  const sec = Math.max(0, Math.floor(totalSeconds))
  const h = Math.floor(sec / 3600)
  const m = Math.floor((sec % 3600) / 60)
  const s = sec % 60
  if (h > 0) return `已经 ${h} 小时 ${m} 分`
  if (m > 0) return `已经 ${m} 分 ${s} 秒`
  return `已经 ${s} 秒`
}
