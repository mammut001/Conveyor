import { useCallback, useEffect, useRef, useState } from 'react'
import type { DragEvent as ReactDragEvent, PointerEvent as ReactPointerEvent } from 'react'
import '../ux/workers.css'

import {
  describeServerError,
  findScroller,
  guideText,
  mergePending,
  readError,
} from '../workers/format'
import type {
  LoginSessionState,
  LoginState,
  Problem,
  ServerError,
  SwitchLogEntry,
  Worker,
  WorkerModelsData,
  WorkersPayload,
} from '../workers/types'

export type { WorkerQuota, UsageWindow, WorkerUsage, SwitchLogEntry, Worker, WorkerCheck, WorkersPayload } from '../workers/types'

import { WorkerCard } from '../workers/WorkerCard'
import { TechDetail } from '../workers/WorkerChips'
import { WorkersSummary } from '../workers/WorkersSummary'

export function WorkersPanel({ token }: { token: string }) {
  const [workers, setWorkers] = useState<Worker[]>([])
  const [activeWorkerId, setActiveWorkerId] = useState<string | null>(null)
  const [switchLog, setSwitchLog] = useState<SwitchLogEntry[]>([])
  const [installEnabled, setInstallEnabled] = useState(false)
  const [loaded, setLoaded] = useState(false)
  const [featureOff, setFeatureOff] = useState(false)
  const [loadProblem, setLoadProblem] = useState<Problem | null>(null)
  const [actionProblem, setActionProblem] = useState<Problem | null>(null)
  const [notice, setNotice] = useState('')
  const [detecting, setDetecting] = useState(false)
  const [checkingId, setCheckingId] = useState('')
  const [refreshingUsage, setRefreshingUsage] = useState(false)
  const [savingOrder, setSavingOrder] = useState(false)
  const [orderDirty, setOrderDirtyState] = useState(false)
  const [savingThresholdId, setSavingThresholdId] = useState('')
  const [confirmInstallId, setConfirmInstallId] = useState('')
  const [installingId, setInstallingId] = useState('')
  const [installOutput, setInstallOutput] = useState<Record<string, { ok: boolean; output: string }>>({})
  const [copiedCommand, setCopiedCommand] = useState('')
  const [resettingId, setResettingId] = useState('')
  const [loginSessions, setLoginSessions] = useState<Record<string, LoginSessionState>>({})
  const [startingLoginId, setStartingLoginId] = useState('')
  const [workerModels, setWorkerModels] = useState<Record<string, WorkerModelsData>>({})
  const [modelStatus, setModelStatus] = useState<Record<string, 'loading' | 'failed'>>({})
  const [modelFilter, setModelFilter] = useState<Record<string, string>>({})
  const [savingModelId, setSavingModelId] = useState('')
  const [savedModelTickId, setSavedModelTickId] = useState('')
  const [dragId, setDragId] = useState<string | null>(null)
  const [dropIndex, setDropIndex] = useState<number | null>(null)
  const [dragDy, setDragDy] = useState(0)

  const dirtyRef = useRef(false)
  const dragRef = useRef<string | null>(null)
  const dragStartYRef = useRef(0)
  const dragMovedRef = useRef(false)
  const lastYRef = useRef(0)
  const scrollerRef = useRef<HTMLElement | null>(null)
  const rafRef = useRef(0)
  const windowDragCleanupRef = useRef<(() => void) | null>(null)
  const cardRefs = useRef(new Map<string, HTMLLIElement>())
  const workersRef = useRef<Worker[]>([])
  workersRef.current = workers

  const setOrderDirty = useCallback((value: boolean) => {
    dirtyRef.current = value
    setOrderDirtyState(value)
  }, [])

  const applyPayload = useCallback((data: WorkersPayload, replace = false) => {
    const list = Array.isArray(data.workers) ? data.workers : []
    setWorkers(prev => (dirtyRef.current && !replace ? mergePending(prev, list) : list))
    setActiveWorkerId(data.active || null)
    setInstallEnabled(Boolean(data.install_enabled))
    if (Array.isArray(data.switch_log)) setSwitchLog(data.switch_log)
  }, [])

  const call = useCallback(async (path: string, method = 'GET', body?: unknown) => {
    const headers: Record<string, string> = { Authorization: 'Bearer ' + token }
    if (body !== undefined) headers['Content-Type'] = 'application/json'
    const response = await fetch(path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      cache: method === 'GET' ? 'no-store' : undefined,
    })
    if (!response.ok) return { ok: false as const, status: response.status, data: null, err: await readError(response) }
    const data = await response.json().catch(() => null) as unknown
    return { ok: true as const, status: response.status, data, err: {} as ServerError }
  }, [token])

  const load = useCallback(async () => {
    try {
      const res = await call('/api/workers')
      if (res.status === 404) {
        setFeatureOff(true)
        setLoadProblem(null)
        return
      }
      if (!res.ok) {
        setLoadProblem(describeServerError(res.err, '无法读取执行者列表，请稍后重试。'))
        return
      }
      applyPayload(res.data as WorkersPayload)
      setFeatureOff(false)
      setLoadProblem(null)
    } catch {
      setLoadProblem({ message: '无法连接服务器，执行者列表暂时读取不到。' })
    } finally {
      setLoaded(true)
    }
  }, [call, applyPayload])

  useEffect(() => {
    setLoaded(false)
    void load()
  }, [load])

  const labelOf = useCallback((id: string | null) => {
    if (!id) return ''
    return workersRef.current.find(w => w.id === id)?.label || id
  }, [])

  useEffect(() => {
    const activeIds = Object.keys(loginSessions).filter(id => {
      const s = loginSessions[id]
      return s && (s.state === 'waiting_url' || s.state === 'open_url' || s.state === 'needs_code')
    })
    if (activeIds.length === 0) return

    const interval = setInterval(() => {
      activeIds.forEach(async id => {
        const current = loginSessions[id]
        if (!current || !current.session) return
        try {
          const res = await call(`/api/workers/${encodeURIComponent(id)}/login/${encodeURIComponent(current.session)}`)
          if (!res.ok) {
            const expired = res.err.code === 'session_not_found' || res.status === 404
            setLoginSessions(prev => {
              const cur = prev[id]
              if (!cur || cur.session !== current.session) return prev
              return {
                ...prev,
                [id]: {
                  ...cur,
                  state: 'failed',
                  message: expired ? '登录已超时，请重新开始登录。' : '检查登录状态失败，请重试。',
                },
              }
            })
            return
          }
          const data = res.data as { state: LoginState; url?: string | null; message?: string }
          setLoginSessions(prev => {
            const cur = prev[id]
            if (!cur || cur.session !== current.session || cur.state === 'cancelled') return prev
            return {
              ...prev,
              [id]: {
                ...cur,
                state: data.state,
                url: data.url !== undefined ? (data.url || null) : cur.url,
                message: data.message !== undefined ? (data.message || '') : cur.message,
              },
            }
          })
          if (data.state === 'done') void load()
        } catch {
          // keep polling
        }
      })
    }, 2000)

    return () => clearInterval(interval)
  }, [loginSessions, call, load])

  async function detect() {
    setDetecting(true)
    setActionProblem(null)
    setNotice('')
    const hadPending = dirtyRef.current
    try {
      const res = await call('/api/workers/detect', 'POST')
      if (!res.ok) {
        setActionProblem(describeServerError(res.err, '检测执行者失败，请稍后重试。'))
        return
      }
      applyPayload(res.data as WorkersPayload)
      setNotice(hadPending ? '已完成检测。你还没保存的顺序和开关改动都还在，点「保存顺序」才会生效。' : '已完成执行者检测。')
    } catch {
      setActionProblem({ message: '无法连接服务器，检测未完成。' })
    } finally {
      setDetecting(false)
    }
  }

  async function refreshUsage() {
    setRefreshingUsage(true)
    setActionProblem(null)
    setNotice('')
    try {
      const res = await call('/api/workers/usage/refresh', 'POST')
      if (!res.ok) {
        setActionProblem(describeServerError(res.err, '刷新用量失败，请稍后重试。'))
        return
      }
      applyPayload(res.data as WorkersPayload)
      setNotice('已刷新用量。')
    } catch {
      setActionProblem({ message: '无法连接服务器，用量没有刷新。' })
    } finally {
      setRefreshingUsage(false)
    }
  }

  // 测试：真的发一次请求，看这个执行者现在能不能用。返回最新列表，页面直接从里面更新。
  async function runCheck(workerId: string) {
    setCheckingId(workerId)
    setActionProblem(null)
    try {
      const res = await call(`/api/workers/${encodeURIComponent(workerId)}/check`, 'POST', {})
      if (!res.ok) {
        setActionProblem(describeServerError(res.err, '测试没有跑成功，请稍后重试。'))
        return
      }
      // The POST returns the full workers payload; adopt it so the card shows the fresh result.
      const data = res.data as WorkersPayload | null
      if (data && Array.isArray(data.workers)) applyPayload(data)
    } catch {
      setActionProblem({ message: '无法连接服务器，测试没有跑。' })
    } finally {
      setCheckingId('')
    }
  }

  function moveWorker(index: number, direction: -1 | 1) {
    const target = index + direction
    if (target < 0 || target >= workers.length) return
    const next = [...workers]
    const [moved] = next.splice(index, 1)
    next.splice(target, 0, moved)
    setWorkers(next)
    setOrderDirty(true)
  }

  /** Move worker `id` so it lands before the slot `insertAt` (0..n) of the current list. */
  function reorderTo(id: string, insertAt: number) {
    const list = workersRef.current
    const from = list.findIndex(w => w.id === id)
    if (from < 0) return
    const to = insertAt > from ? insertAt - 1 : insertAt
    if (to === from) return
    const next = [...list]
    const [moved] = next.splice(from, 1)
    next.splice(to, 0, moved)
    setWorkers(next)
    setOrderDirty(true)
  }

  function slotFromY(y: number): number {
    const list = workersRef.current
    for (let i = 0; i < list.length; i++) {
      const el = cardRefs.current.get(list[i].id)
      if (!el) continue
      const rect = el.getBoundingClientRect()
      const top = list[i].id === dragRef.current ? rect.top - dragDyRef.current : rect.top
      if (y < top + rect.height / 2) return i
    }
    return list.length
  }
  const dragDyRef = useRef(0)

  function autoScrollTick() {
    if (!dragRef.current) return
    if (dragMovedRef.current) {
      const y = lastYRef.current
      const scroller = scrollerRef.current
      const top = scroller ? scroller.getBoundingClientRect().top : 0
      const bottom = scroller ? scroller.getBoundingClientRect().bottom : window.innerHeight
      const edge = 72
      let delta = 0
      if (y < top + edge) delta = -Math.ceil(((top + edge - y) / edge) * 18)
      else if (y > bottom - edge) delta = Math.ceil(((y - (bottom - edge)) / edge) * 18)
      if (delta) {
        if (scroller) scroller.scrollTop += delta
        else window.scrollBy(0, delta)
      }
    }
    rafRef.current = requestAnimationFrame(autoScrollTick)
  }

  function beginDrag(id: string, startY: number) {
    dragRef.current = id
    dragStartYRef.current = startY
    dragMovedRef.current = false
    lastYRef.current = startY
    scrollerRef.current = findScroller(cardRefs.current.get(id) || null)
    setDragId(id)
    windowDragCleanupRef.current?.()
    // Keep HTML5 drops working even if the target top card is clipped above <ul> / behind the topbar.
    const onWindowDragOver = (ev: DragEvent) => {
      if (!dragRef.current) return
      ev.preventDefault()
      if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'move'
      if (Math.abs(ev.clientY - dragStartYRef.current) > 4) dragMovedRef.current = true
      lastYRef.current = ev.clientY
      setDropIndex(slotFromY(ev.clientY))
    }
    const onWindowDrop = (ev: DragEvent) => {
      const current = dragRef.current
      if (!current) return
      ev.preventDefault()
      reorderTo(current, slotFromY(ev.clientY))
      endDrag()
    }
    window.addEventListener('dragover', onWindowDragOver)
    window.addEventListener('drop', onWindowDrop)
    windowDragCleanupRef.current = () => {
      window.removeEventListener('dragover', onWindowDragOver)
      window.removeEventListener('drop', onWindowDrop)
    }
    cancelAnimationFrame(rafRef.current)
    rafRef.current = requestAnimationFrame(autoScrollTick)
  }

  function endDrag() {
    dragRef.current = null
    dragDyRef.current = 0
    dragMovedRef.current = false
    windowDragCleanupRef.current?.()
    windowDragCleanupRef.current = null
    cancelAnimationFrame(rafRef.current)
    setDragId(null)
    setDropIndex(null)
    setDragDy(0)
  }

  useEffect(() => () => {
    cancelAnimationFrame(rafRef.current)
    windowDragCleanupRef.current?.()
  }, [])

  // Mouse: native HTML5 drag and drop from the handle.
  function onHandleDragStart(event: ReactDragEvent, id: string) {
    event.dataTransfer.effectAllowed = 'move'
    event.dataTransfer.setData('text/plain', id)
    const card = cardRefs.current.get(id)
    if (card) event.dataTransfer.setDragImage(card, 24, 24)
    beginDrag(id, event.clientY)
  }

  function onListDragOver(event: ReactDragEvent) {
    if (!dragRef.current) return
    event.preventDefault()
    event.stopPropagation()
    event.dataTransfer.dropEffect = 'move'
    if (Math.abs(event.clientY - dragStartYRef.current) > 4) dragMovedRef.current = true
    lastYRef.current = event.clientY
    setDropIndex(slotFromY(event.clientY))
  }

  function onListDrop(event: ReactDragEvent) {
    const id = dragRef.current
    if (!id) return
    event.preventDefault()
    event.stopPropagation()
    reorderTo(id, slotFromY(event.clientY))
    endDrag()
  }

  // Touch / pen: pointer events on the handle (touch-action: none keeps the page from scrolling).
  function onHandlePointerDown(event: ReactPointerEvent, id: string) {
    if (event.pointerType === 'mouse') return
    event.preventDefault()
    const startY = event.clientY
    beginDrag(id, startY)
    const move = (ev: PointerEvent) => {
      if (Math.abs(ev.clientY - startY) > 4) dragMovedRef.current = true
      lastYRef.current = ev.clientY
      dragDyRef.current = ev.clientY - startY
      setDragDy(ev.clientY - startY)
      setDropIndex(slotFromY(ev.clientY))
    }
    const finish = (ev: PointerEvent) => {
      window.removeEventListener('pointermove', move)
      window.removeEventListener('pointerup', finish)
      window.removeEventListener('pointercancel', finish)
      if (ev.type === 'pointerup' && dragRef.current === id) reorderTo(id, slotFromY(ev.clientY))
      endDrag()
    }
    window.addEventListener('pointermove', move)
    window.addEventListener('pointerup', finish)
    window.addEventListener('pointercancel', finish)
  }

  function toggleWorker(id: string) {
    setWorkers(prev => prev.map(w => w.id === id ? { ...w, enabled: !w.enabled } : w))
    setOrderDirty(true)
  }

  async function saveOrder() {
    // Nothing unsaved: no request (the button is disabled too).
    if (!dirtyRef.current) return
    setSavingOrder(true)
    setActionProblem(null)
    setNotice('')
    try {
      const res = await call('/api/workers/order', 'POST', {
        order: workers.map(w => w.id),
        enabled: workers.filter(w => w.enabled).map(w => w.id),
      })
      if (!res.ok) {
        setActionProblem(describeServerError(res.err, '保存执行者顺序失败，请稍后重试。'))
        return
      }
      setOrderDirty(false)
      applyPayload(res.data as WorkersPayload, true)
      setNotice('已保存执行者顺序。')
    } catch {
      setActionProblem({ message: '无法连接服务器，顺序没有保存。' })
    } finally {
      setSavingOrder(false)
    }
  }

  async function saveThreshold(id: string, percent: number) {
    setSavingThresholdId(id)
    setActionProblem(null)
    setNotice('')
    try {
      const res = await call(`/api/workers/${encodeURIComponent(id)}/threshold`, 'POST', { threshold_percent: percent })
      if (!res.ok) {
        setActionProblem(describeServerError(res.err, '保存换班线失败，请稍后重试。'))
        return
      }
      applyPayload(res.data as WorkersPayload)
      setNotice(`已保存：${labelOf(id)} 用量到 ${percent}% 时换下一个。`)
    } catch {
      setActionProblem({ message: '无法连接服务器，换班线没有保存。' })
    } finally {
      setSavingThresholdId('')
    }
  }

  async function installWorker(worker: Worker) {
    setInstallingId(worker.id)
    setActionProblem(null)
    try {
      const response = await fetch(`/api/workers/${encodeURIComponent(worker.id)}/install`, {
        method: 'POST',
        headers: { Authorization: 'Bearer ' + token, 'Content-Type': 'application/json' },
        body: JSON.stringify({ confirm: true }),
      })
      const data = await response.json().catch(() => null) as { ok?: boolean; output?: string; error?: string; code?: string } | null
      const output = data?.output || data?.error || (response.ok ? '安装完成。' : `HTTP ${response.status}`)
      setInstallOutput(prev => ({
        ...prev,
        [worker.id]: { ok: Boolean(data?.ok), output },
      }))
      if (!response.ok || !data?.ok) {
        setActionProblem(describeServerError(data || { error: `HTTP ${response.status}` }, `安装 ${worker.label} 失败。`))
      } else {
        setNotice(`已安装 ${worker.label}。`)
        await load()
      }
    } catch {
      setActionProblem({ message: `无法连接服务器，${worker.label} 安装失败。` })
    } finally {
      setInstallingId('')
      setConfirmInstallId('')
    }
  }

  async function resetQuota(id: string) {
    setResettingId(id)
    setActionProblem(null)
    try {
      const res = await call(`/api/workers/${encodeURIComponent(id)}/reset-quota`, 'POST')
      if (!res.ok) {
        setActionProblem(describeServerError(res.err, '清除额度冷却失败。'))
        return
      }
      applyPayload(res.data as WorkersPayload)
      setNotice(`已重置 ${labelOf(id) || id} 的额度状态。`)
    } catch {
      setActionProblem({ message: '无法连接服务器，清除额度冷却失败。' })
    } finally {
      setResettingId('')
    }
  }

  async function startLogin(workerId: string) {
    setStartingLoginId(workerId)
    setActionProblem(null)
    try {
      const res = await call(`/api/workers/${encodeURIComponent(workerId)}/login/start`, 'POST')
      if (!res.ok) {
        setActionProblem(describeServerError(res.err, '发起登录失败，请稍后重试。'))
        return
      }
      const data = res.data as { session: string; state: LoginState; url?: string | null; message?: string }
      setLoginSessions(prev => ({
        ...prev,
        [workerId]: {
          session: data.session,
          state: data.state || 'waiting_url',
          url: data.url || null,
          message: data.message || '',
          codeDraft: '',
          codeError: '',
          submittingCode: false,
          canceling: false,
        },
      }))
      if (data.state === 'done') await load()
    } catch {
      setActionProblem({ message: '无法连接服务器，发起登录失败。' })
    } finally {
      setStartingLoginId('')
    }
  }

  async function submitCode(workerId: string) {
    const session = loginSessions[workerId]
    if (!session || !session.codeDraft.trim() || session.submittingCode) return
    setLoginSessions(prev => ({
      ...prev,
      [workerId]: { ...prev[workerId], submittingCode: true, codeError: '' },
    }))
    try {
      const code = session.codeDraft.trim()
      const res = await call(
        `/api/workers/${encodeURIComponent(workerId)}/login/${encodeURIComponent(session.session)}/code`,
        'POST',
        { code },
      )
      if (!res.ok) {
        // A wrong-looking code must not kill the login: keep the draft and ask again.
        const expired = res.err.code === 'session_not_found' || res.status === 404
        setLoginSessions(prev => ({
          ...prev,
          [workerId]: expired
            ? { ...prev[workerId], submittingCode: false, state: 'failed', message: '登录已超时，请重新开始登录。' }
            : {
              ...prev[workerId],
              submittingCode: false,
              codeError: res.err.code === 'bad_code' ? '登录码格式不正确，请检查后重新提交。' : '提交登录码失败，请重试。',
            },
        }))
        return
      }
      const check = await call(`/api/workers/${encodeURIComponent(workerId)}/login/${encodeURIComponent(session.session)}`)
      if (check.ok) {
        const data = check.data as { state: LoginState; url?: string | null; message?: string }
        setLoginSessions(prev => ({
          ...prev,
          [workerId]: {
            ...prev[workerId],
            submittingCode: false,
            state: data.state,
            url: data.url !== undefined ? (data.url || null) : prev[workerId].url,
            message: data.message !== undefined ? (data.message || '') : prev[workerId].message,
          },
        }))
        if (data.state === 'done') await load()
      } else {
        setLoginSessions(prev => ({
          ...prev,
          [workerId]: { ...prev[workerId], submittingCode: false },
        }))
      }
    } catch {
      setLoginSessions(prev => ({
        ...prev,
        [workerId]: { ...prev[workerId], submittingCode: false, codeError: '提交失败，请重试。' },
      }))
    }
  }

  async function cancelLogin(workerId: string) {
    const session = loginSessions[workerId]
    if (!session) return
    setLoginSessions(prev => ({
      ...prev,
      [workerId]: { ...prev[workerId], canceling: true },
    }))
    try {
      await call(`/api/workers/${encodeURIComponent(workerId)}/login/${encodeURIComponent(session.session)}/cancel`, 'POST')
    } catch {
      // the session expires on its own
    }
    setLoginSessions(prev => ({
      ...prev,
      [workerId]: { ...prev[workerId], canceling: false, state: 'cancelled', message: '已取消。' },
    }))
  }

  async function loadModels(workerId: string, force = false) {
    if ((workerModels[workerId] && !force) || modelStatus[workerId] === 'loading') return
    setModelStatus(prev => ({ ...prev, [workerId]: 'loading' }))
    try {
      const res = await call(`/api/workers/${encodeURIComponent(workerId)}/models`)
      if (res.ok && res.data && Array.isArray((res.data as WorkerModelsData).models)) {
        setWorkerModels(prev => ({ ...prev, [workerId]: res.data as WorkerModelsData }))
        setModelStatus(prev => { const next = { ...prev }; delete next[workerId]; return next })
      } else {
        setModelStatus(prev => ({ ...prev, [workerId]: 'failed' }))
      }
    } catch {
      setModelStatus(prev => ({ ...prev, [workerId]: 'failed' }))
    }
  }

  async function setWorkerModel(workerId: string, model: string | null) {
    setSavingModelId(workerId)
    setActionProblem(null)
    try {
      const res = await call(`/api/workers/${encodeURIComponent(workerId)}/model`, 'POST', { model })
      if (!res.ok) {
        setActionProblem(describeServerError(res.err, '保存模型设置失败。'))
        return
      }
      const data = res.data as WorkersPayload | null
      if (data && Array.isArray(data.workers)) applyPayload(data)
      else setWorkers(prev => prev.map(w => w.id === workerId ? { ...w, model } : w))
      setSavedModelTickId(workerId)
      setTimeout(() => {
        setSavedModelTickId(cur => cur === workerId ? '' : cur)
      }, 2000)
    } catch {
      setActionProblem({ message: '无法连接服务器，保存模型失败。' })
    } finally {
      setSavingModelId('')
    }
  }

  async function copyCommand(text: string) {
    let success = false
    try {
      if (navigator?.clipboard?.writeText) {
        await navigator.clipboard.writeText(text)
        success = true
      }
    } catch {
      // fallback
    }
    if (!success) {
      try {
        const ta = document.createElement('textarea')
        ta.value = text
        ta.style.position = 'fixed'
        ta.style.opacity = '0'
        document.body.appendChild(ta)
        ta.select()
        success = document.execCommand('copy')
        document.body.removeChild(ta)
      } catch {
        success = false
      }
    }
    setCopiedCommand(text)
    setTimeout(() => setCopiedCommand(cur => cur === text ? '' : cur), 2000)
  }

  if (featureOff) {
    return (
      <div className="guard-page guard-workers">
        <div className="guard-stack">
          <p className="guard-empty guard-muted">执行者功能未开启</p>
        </div>
      </div>
    )
  }

  const activeWorker = workers.find(w => w.id === activeWorkerId) || null
  const guide = loaded && !loadProblem ? guideText(workers) : null
  const logEntries = [...switchLog].sort((a, b) => b.at - a.at)
  const busy = detecting || savingOrder || refreshingUsage
  const dragFrom = dragId ? workers.findIndex(w => w.id === dragId) : -1
  const showDrop = dragId !== null && dropIndex !== null && dropIndex !== dragFrom && dropIndex !== dragFrom + 1

  return (
    <div className="guard-page guard-workers">
      <div className="guard-stack workers-stack">
        {loaded && !loadProblem && workers.length > 0 && (
          <WorkersSummary
            activeWorker={activeWorker}
            guide={guide}
            logEntries={logEntries}
            labelOf={labelOf}
          />
        )}

        <div className="workers-actions-row" role="toolbar" aria-label="执行者操作">
          {orderDirty && (
            <p className="workers-dirty" role="status">
              <span className="guard-badge guard-sev-warning">未保存</span>
              <span>顺序或开关改过了，点「保存顺序」后才会生效</span>
            </p>
          )}
          <button
            type="button"
            className="guard-btn"
            disabled={busy}
            aria-busy={refreshingUsage || undefined}
            onClick={() => { void refreshUsage() }}
          >
            {refreshingUsage ? '刷新中…' : '刷新用量'}
          </button>
          <button
            type="button"
            className="guard-btn"
            disabled={busy}
            aria-busy={detecting || undefined}
            onClick={() => { void detect() }}
          >
            {detecting ? '检测中…' : '重新检测'}
          </button>
          <button
            type="button"
            className={`guard-btn ${orderDirty ? 'guard-btn-primary is-highlight' : ''}`}
            disabled={busy || !orderDirty}
            aria-busy={savingOrder || undefined}
            onClick={() => { void saveOrder() }}
          >
            {savingOrder ? '保存中…' : '保存顺序'}
          </button>
        </div>

        {(notice || actionProblem) && (
          <div aria-live="polite">
            {notice && <p role="status" className="guard-feedback guard-feedback-ok">{notice}</p>}
            {actionProblem && (
              <div role="alert" className="guard-feedback guard-feedback-error">
                {actionProblem.message}
                <TechDetail problem={actionProblem} />
              </div>
            )}
          </div>
        )}

        {!loaded ? (
          <div className="workers-loading" aria-busy="true">
            <p className="guard-sub" role="status">正在检测已安装的执行者，第一次可能要几秒钟…</p>
            <ul className="workers-list" aria-hidden="true">
              {[0, 1, 2].map(i => (
                <li key={i} className="worker-card is-skeleton">
                  <span className="sk-line sk-title" />
                  <span className="sk-line sk-wide" />
                  <span className="sk-line sk-mid" />
                </li>
              ))}
            </ul>
          </div>
        ) : loadProblem ? (
          <div className="guard-empty" role="alert">
            <p>{loadProblem.message}</p>
            <TechDetail problem={loadProblem} />
            <button type="button" className="guard-btn" onClick={() => { setLoaded(false); void load() }}>重试</button>
          </div>
        ) : workers.length === 0 ? (
          <p className="guard-empty">暂无可用执行者</p>
        ) : (
          <ul
            className={`workers-list ${dragId ? 'is-dragging' : ''}`}
            aria-label="执行者列表"
            onDragOver={onListDragOver}
            onDrop={onListDrop}
          >
            {workers.map((worker, index) => (
              <WorkerCard
                key={worker.id}
                worker={worker}
                index={index}
                workers={workers}
                activeWorkerId={activeWorkerId}
                installEnabled={installEnabled}
                dragId={dragId}
                showDrop={showDrop}
                dropIndex={dropIndex}
                dragDy={dragDy}
                cardRef={el => { if (el) cardRefs.current.set(worker.id, el); else cardRefs.current.delete(worker.id) }}
                confirmInstallId={confirmInstallId}
                installingId={installingId}
                resettingId={resettingId}
                installOutput={installOutput}
                loginSessions={loginSessions}
                checkingId={checkingId}
                savingThresholdId={savingThresholdId}
                copiedCommand={copiedCommand}
                startingLoginId={startingLoginId}
                workerModels={workerModels}
                modelStatus={modelStatus}
                modelFilter={modelFilter}
                savingModelId={savingModelId}
                savedModelTickId={savedModelTickId}
                onHandleDragStart={onHandleDragStart}
                endDrag={endDrag}
                onHandlePointerDown={onHandlePointerDown}
                toggleWorker={toggleWorker}
                moveWorker={moveWorker}
                runCheck={runCheck}
                saveThreshold={saveThreshold}
                setConfirmInstallId={setConfirmInstallId}
                setActionProblem={setActionProblem}
                installWorker={installWorker}
                copyCommand={copyCommand}
                startLogin={startLogin}
                cancelLogin={cancelLogin}
                submitCode={submitCode}
                setLoginSessions={setLoginSessions}
                setModelFilter={setModelFilter}
                loadModels={loadModels}
                setWorkerModel={setWorkerModel}
                resetQuota={resetQuota}
              />
            ))}
          </ul>
        )}
      </div>
    </div>
  )
}
