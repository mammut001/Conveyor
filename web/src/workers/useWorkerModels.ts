import { useCallback, useState } from 'react'
import type { Dispatch, SetStateAction } from 'react'
import { describeServerError } from './format'
import type { Problem, ServerError, Worker, WorkerModelsData, WorkersPayload } from './types'

export function useWorkerModels({
  call,
  applyPayload,
  setWorkers,
  setActionProblem,
}: {
  call: (
    path: string,
    method?: string,
    body?: unknown,
  ) => Promise<
    | { ok: false; status: number; data: null; err: ServerError }
    | { ok: true; status: number; data: unknown; err: ServerError }
  >
  applyPayload: (data: WorkersPayload, replace?: boolean) => void
  setWorkers: Dispatch<SetStateAction<Worker[]>>
  setActionProblem: Dispatch<SetStateAction<Problem | null>>
}) {
  const [workerModels, setWorkerModels] = useState<Record<string, WorkerModelsData>>({})
  const [modelStatus, setModelStatus] = useState<Record<string, 'loading' | 'failed'>>({})
  const [modelFilter, setModelFilter] = useState<Record<string, string>>({})
  const [savingModelId, setSavingModelId] = useState('')
  const [savedModelTickId, setSavedModelTickId] = useState('')

  const loadModels = useCallback(async (workerId: string, force = false) => {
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
  }, [call, workerModels, modelStatus])

  const setWorkerModel = useCallback(async (workerId: string, model: string | null) => {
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
  }, [call, applyPayload, setWorkers, setActionProblem])

  return {
    workerModels,
    modelStatus,
    modelFilter,
    setModelFilter,
    savingModelId,
    savedModelTickId,
    loadModels,
    setWorkerModel,
  }
}
