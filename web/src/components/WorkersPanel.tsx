import { useCallback, useEffect, useRef, useState } from 'react'
import '../ux/workers.css'

import {
  describeServerError,
  guideText,
  mergePending,
  readError,
} from '../workers/format'
import type {
  Problem,
  ServerError,
  SwitchLogEntry,
  Worker,
  WorkersPayload,
} from '../workers/types'

export type { WorkerQuota, UsageWindow, WorkerUsage, SwitchLogEntry, Worker, WorkerCheck, WorkersPayload } from '../workers/types'

import { useWorkerDrag } from '../workers/useWorkerDrag'
import { useWorkerLogins } from '../workers/useWorkerLogins'
import { useWorkerModels } from '../workers/useWorkerModels'
import { WorkerCard } from '../workers/WorkerCard'
import { TechDetail } from '../workers/WorkerChips'
import { WorkersSummary } from '../workers/WorkersSummary'
import { copyText } from './CopyButton'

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
  const [copyFailure, setCopyFailure] = useState('')
  const [resettingId, setResettingId] = useState('')

  const dirtyRef = useRef(false)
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

  const {
    loginSessions,
    setLoginSessions,
    startingLoginId,
    startLogin,
    submitCode,
    cancelLogin,
  } = useWorkerLogins({ call, load, setActionProblem })

  const {
    workerModels,
    modelStatus,
    modelFilter,
    setModelFilter,
    savingModelId,
    savedModelTickId,
    loadModels,
    setWorkerModel,
  } = useWorkerModels({ call, applyPayload, setWorkers, setActionProblem })

  const {
    cardRefFor,
    dragId,
    dropIndex,
    dragDy,
    handlers: {
      endDrag,
      onHandleDragStart,
      onListDragOver,
      onListDrop,
      onHandlePointerDown,
    },
  } = useWorkerDrag({ workersRef, setWorkers, setOrderDirty })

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
  const runCheck = useCallback(async (workerId: string) => {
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
  }, [call, applyPayload])

  const moveWorker = useCallback((index: number, direction: -1 | 1) => {
    const list = workersRef.current
    const target = index + direction
    if (target < 0 || target >= list.length) return
    const next = [...list]
    const [moved] = next.splice(index, 1)
    next.splice(target, 0, moved)
    setWorkers(next)
    setOrderDirty(true)
  }, [setOrderDirty])

  const toggleWorker = useCallback((id: string) => {
    setWorkers(prev => prev.map(w => w.id === id ? { ...w, enabled: !w.enabled } : w))
    setOrderDirty(true)
  }, [setOrderDirty])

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

  const saveThreshold = useCallback(async (id: string, percent: number) => {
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
  }, [call, applyPayload, labelOf])

  const installWorker = useCallback(async (worker: Worker) => {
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
  }, [token, load])

  const resetQuota = useCallback(async (id: string) => {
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
  }, [call, applyPayload, labelOf])

  const copyCommand = useCallback(async (text: string, origin: HTMLElement | null = null) => {
    try {
      await copyText(text, origin)
    } catch {
      setCopiedCommand(current => current === text ? '' : current)
      setCopyFailure(text)
      return
    }
    setCopyFailure(current => current === text ? '' : current)
    setCopiedCommand(text)
    setTimeout(() => setCopiedCommand(current => current === text ? '' : current), 2000)
  }, [])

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
  const dropClassFor = (index: number) => {
    if (!showDrop || dropIndex === null) return ''
    if (dropIndex === index) return 'drop-before'
    if (dropIndex === workers.length && index === workers.length - 1) return 'drop-after'
    return ''
  }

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
                isDragged={dragId === worker.id}
                dropClass={dropClassFor(index)}
                dragDy={dragId === worker.id ? dragDy : 0}
                cardRef={cardRefFor(worker.id)}
                confirmInstallId={confirmInstallId}
                installingId={installingId}
                resettingId={resettingId}
                installOutput={installOutput}
                loginSessions={loginSessions}
                checkingId={checkingId}
                savingThresholdId={savingThresholdId}
                copiedCommand={copiedCommand}
                copyFailure={copyFailure}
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
