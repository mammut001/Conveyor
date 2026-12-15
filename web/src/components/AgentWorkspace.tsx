import { ChatPanel, type ChatPanelProps } from './ChatPanel'
import type { Agent } from './AgentList'

type Props = ChatPanelProps & {
  agent: Agent
  /** The conversation the left list opened. Falls back to this assistant's main session. */
  sessionId?: string
}

export function AgentWorkspace({ agent, token, sessionId, ...chatProps }: Props) {
  const conversation = sessionId || agent.session_id
  return (
    <section className="agent-screen" aria-label={`和 ${agent.name} 的对话`}>
      <div className="chat-body-with-rail" style={{ display: 'flex', flex: 1, minWidth: 0, minHeight: 0 }}>
        <div className="chat-main-column" style={{ display: 'flex', flexDirection: 'column', flex: 1, minWidth: 0, minHeight: 0 }}>
          <ChatPanel key={`${agent.id}:${conversation}`} {...chatProps} token={token}
            agentSessionId={conversation} agentName={agent.name} agentColor={agent.color}
            active={chatProps.active !== false} />
        </div>
      </div>
    </section>
  )
}
