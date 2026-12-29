import { useMemo } from 'react'
import { ChatPanel, type TaskSuggestion } from '../components/ChatPanel'
import { NARROW_DISCUSSION_HINT, WIDE_DISCUSSION_HINT } from '../components/taskDraftHandoff'
import { supCoordinatorLabel } from './labels'
import type { SupervisorCapabilities, SupervisorWorktree } from './types'

export function DiscussionPane({
  narrowViewport,
  subTab,
  capabilities,
  coordinatorFallbackName,
  selectedWorktree,
  token,
  active,
  handlePrepareTask,
  handleMakeGoal,
  hasActiveGoalInWorktree,
}: {
  narrowViewport: boolean
  subTab: 'goals' | 'workspace' | 'chat' | 'deploy'
  capabilities: SupervisorCapabilities | null
  coordinatorFallbackName?: string
  selectedWorktree: SupervisorWorktree
  token: string
  active: boolean
  handlePrepareTask: (suggestion: TaskSuggestion) => void
  handleMakeGoal: (draft: string) => void
  hasActiveGoalInWorktree: boolean
}) {
  // 讨论 uses the coordinator chat model. The owner sees one plain Chinese line; the raw
  // executor code and model id stay in the 技术详情 disclosure (QA N29).
  const coordinatorPlain = useMemo(() => supCoordinatorLabel(capabilities?.coordinator?.executor), [capabilities?.coordinator])
  const coordinatorTech = useMemo(() => {
    const executor = capabilities?.coordinator?.executor || ''
    const model = capabilities?.coordinator?.model || ''
    return [executor, model].filter(Boolean).join(' · ') || coordinatorFallbackName || ''
  }, [capabilities?.coordinator, coordinatorFallbackName])

  return (
    <div
      className="sup-chat-pane"
      style={narrowViewport && subTab !== 'chat' ? { display: 'none' } : undefined}
      aria-label="讨论"
    >
      <div className="sup-chat-pane-header">
        <div>
          <strong>讨论</strong>
          <small>用来聊方案的模型：{coordinatorPlain}</small>
          {coordinatorTech && (
            <details className="sup-chat-tech">
              <summary>技术详情</summary>
              <span>{coordinatorTech}</span>
            </details>
          )}
        </div>
        <span className="sup-chat-pane-badge">讨论不自动执行</span>
      </div>

      {selectedWorktree.chat_session_id ? (
        <div className="sup-chat-pane-body">
          <ChatPanel
            key={selectedWorktree.chat_session_id}
            token={token}
            active={active && (!narrowViewport || subTab === 'chat')}
            agentSessionId={selectedWorktree.chat_session_id}
            onPrepareTask={handlePrepareTask}
            onMakeGoal={handleMakeGoal}
            makeGoalDisabledReason={hasActiveGoalInWorktree ? '这个工作目录已经有进行中的目标' : ''}
            discussionOnly
            discussionHandoffHint={narrowViewport ? NARROW_DISCUSSION_HINT : WIDE_DISCUSSION_HINT}
          />
        </div>
      ) : (
        <div className="sup-chat-unbound" role="status">
          <strong>当前工作目录尚未绑定对话会话</strong>
          <p>
            {narrowViewport
              ? '后端还没有为这个工作目录分配对话会话。为避免伪造虚构会话，此处不显示模拟聊天；你仍可在「任务与结果」填写「当前任务目标」并点击「开始执行」。'
              : '后端还没有为这个工作目录分配对话会话。为避免伪造虚构会话，此处不显示模拟聊天；你仍可在左侧直接填写「当前任务目标」并点击「开始执行」。'}
          </p>
        </div>
      )}
    </div>
  )
}
