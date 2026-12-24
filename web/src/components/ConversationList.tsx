import { useEffect, useId, useState } from 'react'
import { AgentAvatar, plainPreview, relativeTime, type Agent } from './AgentList'
import { titleOf, type Conversation } from './ConversationPicker'
import { ChatRequestError, describeChatError } from './chatFormat'
import { beginNewConversation, failNewConversation, finishNewConversation, useNewConversationPending } from '../chat/newConversation'
import './chatCards.css'

export type ConversationRow = {
  id: string
  title: string
  origin_channel: string
  session_id: string
  agent_id: string
  agent_name: string
  agent_color: string
  preview: string
  status: 'idle' | 'working' | 'waiting' | string
  last_failed?: boolean
  last_activity?: string
  last_message_role?: string | null
  workspace_path?: string
}

const STATUS_LABEL: Record<string, string> = { working: '运行中', waiting: '等你' }

function rowsFromAgents(agents: Agent[]): ConversationRow[] {
  return agents.map(agent => ({
    id: agent.id,
    title: '主会话',
    origin_channel: 'web',
    session_id: agent.session_id,
    agent_id: agent.id,
    agent_name: agent.name,
    agent_color: agent.color,
    preview: agent.last_message || '',
    status: agent.status,
    last_failed: agent.last_failed,
    last_activity: agent.last_activity || undefined,
    last_message_role: agent.last_message_role,
    workspace_path: agent.workspace_path,
  }))
}

function fullTime(value?: string): string | undefined {
  const date = new Date(value || '')
  return Number.isNaN(date.getTime()) ? undefined
    : date.toLocaleString('zh-CN', { year: 'numeric', month: 'long', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false })
}

export function ConversationList({ token, agents, selectedSessionId, onSelect, onNewAgent, onEditAgent, headerEnd }: {
  token: string
  agents: Agent[]
  selectedSessionId: string
  onSelect: (row: ConversationRow) => void
  onNewAgent: () => void
  onEditAgent: (agent: Agent) => void
  headerEnd?: React.ReactNode
}) {
  const [remote, setRemote] = useState<ConversationRow[] | null>(null)
  const [note, setNote] = useState<{ message: string; detail?: string } | null>(null)
  const [menu, setMenu] = useState(false)
  const [creating, setCreating] = useState(false)
  const handoffPending = useNewConversationPending()
  const menuId = useId()
  const now = Date.now()
  const rows = remote ?? rowsFromAgents(agents)

  useEffect(() => {
    const controller = new AbortController()
    let alive = true
    fetch('/api/conversations', { headers: { Authorization: `Bearer ${token}` }, signal: controller.signal })
      .then(async response => {
        if (response.status === 404) return null
        if (!response.ok) {
          const body = await response.json().catch(() => ({}))
          throw new ChatRequestError(body.error || '', response.status)
        }
        const body = await response.json()
        return Array.isArray(body.conversations) ? body.conversations as ConversationRow[] : null
      })
      .then(list => { if (alive) { setRemote(list); setNote(null) } })
      .catch(reason => {
        if (!alive || controller.signal.aborted) return
        const human = describeChatError(reason)
        setNote({ message: '对话列表没加载出来，先显示每个助手的主会话。', detail: human.detail })
        setRemote(null)
      })
    return () => { alive = false; controller.abort() }
  }, [token, agents])

  const create = async (agent: Agent) => {
    const handoff = beginNewConversation(agent.name)
    setCreating(true)
    setMenu(false)
    try {
      const response = await fetch('/api/agent-conversations/new', {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${token}`,
          'Content-Type': 'application/json',
          'X-Requested-With': 'XMLHttpRequest',
        },
        body: JSON.stringify({ agent_id: agent.id, title: '新话题' }),
      })
      const body = await response.json().catch(() => ({}))
      if (!response.ok) {
        const human = describeChatError(new ChatRequestError(body.error || '', response.status))
        setNote({ message: '没能新建对话。', detail: human.detail })
        return
      }
      const created = body.conversation as Conversation
      const row: ConversationRow = {
        id: created.id,
        title: created.title,
        origin_channel: created.origin_channel,
        session_id: created.session_id,
        agent_id: agent.id,
        agent_name: agent.name,
        agent_color: agent.color,
        preview: '',
        status: 'idle',
        last_activity: String(created.last_activity || created.created_at || ''),
        workspace_path: agent.workspace_path,
      }
      const shouldSelect = await finishNewConversation(handoff, created.session_id)
      setRemote(current => [row, ...(current ?? rowsFromAgents(agents))])
      if (shouldSelect) onSelect(row)
    } catch (reason) {
      const human = describeChatError(reason)
      setNote({ message: '没能新建对话。', detail: human.detail })
    } finally {
      failNewConversation(handoff)
      setCreating(false)
    }
  }

  return (
    <>
      <div className="panel-heading agent-list-heading">
        <h2>对话</h2>
        <span style={{ position: 'relative' }}>
          <button type="button" className="agent-new-btn" disabled={creating || handoffPending || !agents.length} aria-expanded={menu} aria-controls={menuId} onClick={() => setMenu(open => !open)}>
            <span aria-hidden="true">+</span> 新建对话
          </button>
          {menu && (
            <div id={menuId} className="conv-agent-menu" role="menu" aria-label="选一个助手">
              {agents.map(agent => (
                <button key={agent.id} type="button" role="menuitem" onClick={() => void create(agent)}>{agent.name}</button>
              ))}
            </div>
          )}
        </span>
        <button type="button" className="agent-new-btn" onClick={onNewAgent} aria-label="新建助手" title="新建助手">
          <span aria-hidden="true">+</span> 新建
        </button>
        {headerEnd}
      </div>
      {note && (
        <p className="conv-load-note" role="status">
          {note.message}
          {note.detail && <details><summary>技术细节</summary><code>{note.detail}</code></details>}
        </p>
      )}
      <div className="session-list agent-list conv-list">
        {rows.map(row => {
          const active = row.session_id === selectedSessionId
          const plain = plainPreview(row.preview || '')
          const text = plain ? (row.last_message_role === 'user' ? '你：' : '') + plain : '还没有对话'
          const time = relativeTime(row.last_activity, now)
          const state = row.status === 'waiting' || row.status === 'working' ? STATUS_LABEL[row.status] : ''
          const failed = !state && row.last_failed
          const agent = agents.find(item => item.id === row.agent_id)
          const title = titleOf({ id: row.id, title: row.title, origin_channel: row.origin_channel, session_id: row.session_id })
          return (
            <div key={`${row.agent_id}:${row.id}`} className={`agent-row conv-row ${active ? 'is-active' : ''}`}>
              <button
                type="button"
                className={`agent-item conv-item ${active ? 'active' : ''} ${state ? `is-${row.status}` : ''}`}
                aria-pressed={active}
                aria-current={active ? 'true' : undefined}
                title={`${row.agent_name} · ${title}${row.workspace_path ? ` · ${row.workspace_path}` : ''}\n${text}`}
                onClick={() => onSelect(row)}
              >
                <span className="agent-item-avatar">
                  <AgentAvatar agent={{ name: row.agent_name, color: row.agent_color }} size={36} />
                  {state && <span className={`agent-status-dot ${row.status}`} aria-hidden="true" />}
                  {failed && <span className="agent-status-dot failed" aria-hidden="true" />}
                </span>
                <span className="agent-item-text">
                  <span className="agent-item-title">
                    <strong>{row.agent_name}</strong>
                    {title && title !== row.agent_name && title !== '主会话' && <span className="conv-topic">{title}</span>}
                    {row.origin_channel === 'telegram' && <i className="conv-source">TG</i>}
                    {row.origin_channel === 'feishu' && <i className="conv-source">飞</i>}
                    {time && <time className="agent-item-time" dateTime={row.last_activity} title={fullTime(row.last_activity)}>{time}</time>}
                  </span>
                  <small className={`agent-item-preview ${plain ? '' : 'is-empty'}`}>
                    {state && <><span className={`agent-item-state ${row.status}`}>{state}</span><span aria-hidden="true"> · </span></>}
                    {failed && <><span className="agent-item-state failed">出错</span><span aria-hidden="true"> · </span></>}
                    {text}
                  </small>
                </span>
              </button>
              {agent && (
                <button type="button" className="agent-edit-btn" title="编辑助手" aria-label={`编辑 ${agent.name}`} onClick={() => onEditAgent(agent)}>
                  <svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">
                    <path d="M10.9 2.6a1.6 1.6 0 0 1 2.3 2.3L5.6 12.5 2.5 13.5l1-3.1 7.4-7.8Z" />
                    <path d="M9.6 4l2.4 2.4" />
                  </svg>
                </button>
              )}
            </div>
          )
        })}
        {!rows.length && <div className="empty agent-list-empty">还没有对话。</div>}
      </div>
    </>
  )
}
