import { useEffect, useId, useRef, useState } from 'react'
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
  is_root?: boolean
  last_failed?: boolean
  last_activity?: string
  last_message_role?: string | null
  workspace_path?: string
}

const STATUS_LABEL: Record<string, string> = { working: '运行中', waiting: '等你' }

function rowKey(row: ConversationRow): string {
  return `${row.agent_id}:${row.id}`
}

function canArchive(row: ConversationRow): boolean {
  return !row.is_root && row.status !== 'working' && row.status !== 'waiting'
}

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
    is_root: true,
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

type ArchiveItem = { agent_id: string; id: string }

async function postJson(token: string, path: string, body: unknown) {
  const response = await fetch(path, {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${token}`,
      'Content-Type': 'application/json',
      'X-Requested-With': 'XMLHttpRequest',
    },
    body: JSON.stringify(body),
  })
  const payload = await response.json().catch(() => ({}))
  if (!response.ok) throw new ChatRequestError(payload.error || '', response.status)
  return payload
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
  const [selecting, setSelecting] = useState(false)
  const [picked, setPicked] = useState<string[]>([])
  const [confirming, setConfirming] = useState(false)
  const [archiving, setArchiving] = useState(false)
  const [undo, setUndo] = useState<{ rows: ConversationRow[] } | null>(null)
  const anchor = useRef<string | null>(null)
  const handoffPending = useNewConversationPending()
  const menuId = useId()
  const now = Date.now()
  const rows = remote ?? rowsFromAgents(agents)
  const pickedRows = rows.filter(row => picked.includes(rowKey(row)) && canArchive(row))

  useEffect(() => {
    if (!undo) return
    const timer = window.setTimeout(() => setUndo(null), 6000)
    return () => window.clearTimeout(timer)
  }, [undo])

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
      .then(list => {
        if (!alive) return
        setRemote(list)
        setNote(current => current?.message.startsWith('对话列表没加载出来') ? null : current)
      })
      .catch(reason => {
        if (!alive || controller.signal.aborted) return
        const human = describeChatError(reason)
        setNote({ message: '对话列表没加载出来，先显示每个助手的主会话。', detail: human.detail })
        setRemote(null)
      })
    return () => { alive = false; controller.abort() }
  }, [token, agents])

  const stopSelecting = () => {
    setSelecting(false)
    setPicked([])
    setConfirming(false)
    anchor.current = null
  }

  const toggle = (row: ConversationRow, shift: boolean) => {
    if (!canArchive(row)) return
    const key = rowKey(row)
    setPicked(current => {
      const keys = rows.filter(canArchive).map(rowKey)
      if (shift && anchor.current) {
        const start = keys.indexOf(anchor.current)
        const end = keys.indexOf(key)
        if (start >= 0 && end >= 0) {
          const [lo, hi] = start < end ? [start, end] : [end, start]
          return Array.from(new Set([...current, ...keys.slice(lo, hi + 1)]))
        }
      }
      return current.includes(key) ? current.filter(item => item !== key) : [...current, key]
    })
    anchor.current = key
  }

  const create = async (agent: Agent) => {
    const handoff = beginNewConversation(agent.name)
    setCreating(true)
    setMenu(false)
    try {
      const body = await postJson(token, '/api/agent-conversations/new', { agent_id: agent.id, title: '新话题' })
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

  const commitArchive = async () => {
    const items: ArchiveItem[] = pickedRows.map(row => ({ agent_id: row.agent_id, id: row.id }))
    if (!items.length) return
    setArchiving(true)
    try {
      const body = await postJson(token, '/api/agent-conversations/archive', { items })
      const archived = new Set<string>(Array.isArray(body.archived) ? body.archived : [])
      const skipped = Array.isArray(body.skipped) ? body.skipped as { id: string; reason: string }[] : []
      const source = remote ?? rowsFromAgents(agents)
      const removed = source.filter(row => archived.has(row.id) && items.some(item => item.agent_id === row.agent_id && item.id === row.id))
      const removedKeys = new Set(removed.map(rowKey))
      const next = source.filter(row => !removedKeys.has(rowKey(row)))
      setRemote(next)
      setPicked(current => current.filter(key => !removedKeys.has(key)))
      setConfirming(false)
      const running = skipped.filter(item => item.reason === 'running').length
      if (running) setNote({ message: `${running} 个正在运行，没有归档` })
      else if (!removed.length && skipped.length) setNote({ message: '没有可归档的对话。' })
      else setNote(null)
      if (removed.length) setUndo({ rows: removed })
      const open = removed.find(row => row.session_id === selectedSessionId)
      if (open) {
        const root = next.find(row => row.agent_id === open.agent_id && row.is_root)
        if (root) onSelect(root)
      }
    } catch (reason) {
      const human = describeChatError(reason)
      setNote({ message: '没能归档。', detail: human.detail })
      setConfirming(false)
    } finally {
      setArchiving(false)
    }
  }

  const undoArchive = async () => {
    if (!undo) return
    const saved = undo.rows
    setUndo(null)
    try {
      const body = await postJson(token, '/api/agent-conversations/unarchive', {
        items: saved.map(row => ({ agent_id: row.agent_id, id: row.id })),
      })
      const restored = new Set<string>(Array.isArray(body.unarchived) ? body.unarchived : [])
      const back = saved.filter(row => restored.has(row.id))
      setRemote(current => {
        const list = current ?? []
        const known = new Set(list.map(rowKey))
        const merged = [...list, ...back.filter(row => !known.has(rowKey(row)))]
        merged.sort((a, b) => String(b.last_activity || '').localeCompare(String(a.last_activity || '')))
        return merged
      })
    } catch (reason) {
      const human = describeChatError(reason)
      setNote({ message: '没能撤销归档。', detail: human.detail })
    }
  }

  return (
    <>
      <div className="panel-heading agent-list-heading">
        {selecting ? (
          <div className="conv-select-bar">
            <span>已选 {pickedRows.length} 个</span>
            <button type="button" disabled={!pickedRows.length || archiving} onClick={() => setConfirming(true)}>归档</button>
            <button type="button" disabled={archiving} onClick={stopSelecting}>取消</button>
            <button type="button" disabled={archiving} onClick={() => setPicked(rows.filter(canArchive).map(rowKey))}>全选可归档的</button>
          </div>
        ) : (
          <>
            <h2>对话</h2>
            <button type="button" className="agent-new-btn" onClick={() => { setMenu(false); setSelecting(true) }}>选择</button>
            <span style={{ position: 'relative' }}>
              <button type="button" className="agent-new-btn" disabled={creating || handoffPending} aria-expanded={menu} aria-controls={menuId} onClick={() => setMenu(open => !open)}>
                <span aria-hidden="true">+</span> 新建对话
              </button>
              {menu && (
                <div id={menuId} className="conv-agent-menu" role="menu" aria-label="选一个助手">
                  {agents.map(agent => (
                    <button key={agent.id} type="button" role="menuitem" onClick={() => void create(agent)}>{agent.name}</button>
                  ))}
                  <button type="button" role="menuitem" className="conv-agent-menu-create" onClick={() => { setMenu(false); onNewAgent() }}>新建助手</button>
                </div>
              )}
            </span>
          </>
        )}
        {headerEnd}
      </div>
      {confirming && (
        <div className="conv-archive-dialog" role="dialog" aria-label="归档对话">
          <p>归档 {pickedRows.length} 个对话？记录会保留，只是从列表里移除。</p>
          <button type="button" disabled={archiving} onClick={() => setConfirming(false)}>取消</button>
          <button type="button" disabled={archiving} onClick={() => void commitArchive()}>{archiving ? '正在归档…' : '确认归档'}</button>
        </div>
      )}
      {note && (
        <p className="conv-load-note" role="status">
          {note.message}
          {note.detail && <details><summary>技术细节</summary><code>{note.detail}</code></details>}
        </p>
      )}
      {undo && (
        <p className="conv-load-note" role="status">
          已归档 {undo.rows.length} 个对话。
          <button type="button" className="conv-undo-btn" onClick={() => void undoArchive()}>撤销</button>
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
          const key = rowKey(row)
          return (
            <div key={key} className={`agent-row conv-row ${active ? 'is-active' : ''}`}>
              {selecting && (
                <label className="conv-check" title={row.is_root ? '主会话不能归档' : canArchive(row) ? undefined : '正在运行，不能归档'}>
                  <input
                    type="checkbox"
                    disabled={!canArchive(row)}
                    checked={canArchive(row) && picked.includes(key)}
                    aria-label={`选择 ${row.agent_name} · ${title}`}
                    onChange={event => toggle(row, Boolean((event.nativeEvent as MouseEvent).shiftKey))}
                  />
                </label>
              )}
              <button
                type="button"
                className={`agent-item conv-item ${active ? 'active' : ''} ${state ? `is-${row.status}` : ''}`}
                aria-pressed={selecting ? undefined : active}
                aria-current={!selecting && active ? 'true' : undefined}
                title={`${row.agent_name} · ${title}${row.workspace_path ? ` · ${row.workspace_path}` : ''}\n${text}`}
                onClick={event => { if (selecting) toggle(row, event.shiftKey); else onSelect(row) }}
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
              {!selecting && agent && (
                <button type="button" className="agent-edit-btn" title={`编辑助手 ${agent.name}`} aria-label={`编辑 ${agent.name}`} onClick={() => onEditAgent(agent)}>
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
