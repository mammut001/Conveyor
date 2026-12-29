import type { Dispatch, SetStateAction } from 'react'
import { MODEL_SEARCH_MIN, trimLabel } from './format'
import type { Worker, WorkerModelsData } from './types'

export function WorkerModelBox({
  worker,
  workerModels,
  modelStatus,
  modelFilter,
  setModelFilter,
  savingModelId,
  savedModelTickId,
  loadModels,
  setWorkerModel,
}: {
  worker: Worker
  workerModels: Record<string, WorkerModelsData>
  modelStatus: Record<string, 'loading' | 'failed'>
  modelFilter: Record<string, string>
  setModelFilter: Dispatch<SetStateAction<Record<string, string>>>
  savingModelId: string
  savedModelTickId: string
  loadModels: (workerId: string, force?: boolean) => Promise<void>
  setWorkerModel: (workerId: string, model: string | null) => Promise<void>
}) {
  if (worker.id === 'pi') return null
  if (!worker.installed || !worker.models_supported) return null
  if (!worker.runnable) {
    return (
      <div className="worker-model-box">
        <p className="guard-sub">这个执行者暂时不参与轮换，所以现在不能选模型。</p>
      </div>
    )
  }
  const data = workerModels[worker.id]
  const status = modelStatus[worker.id]
  const all = (data?.models || []).filter((m, i, arr) => arr.findIndex(x => x.id === m.id) === i)
  const filter = (modelFilter[worker.id] || '').trim().toLowerCase()
  const shown = filter
    ? all.filter(m => m.id.toLowerCase().includes(filter) || (m.label || '').toLowerCase().includes(filter))
    : all
  const searchable = all.length > MODEL_SEARCH_MIN
  const current = worker.model || ''
  return (
    <div className="worker-model-box">
      <div className="worker-model-row">
        <label htmlFor={`worker-model-${worker.id}`} className="guard-sub worker-model-label">
          模型：
        </label>
        {searchable && (
          <input
            type="search"
            className="guard-input worker-model-search"
            aria-label={`搜索 ${worker.label} 的模型`}
            placeholder={`搜索模型（共 ${all.length} 个）`}
            value={modelFilter[worker.id] || ''}
            onChange={e => setModelFilter(prev => ({ ...prev, [worker.id]: e.target.value }))}
          />
        )}
        <select
          id={`worker-model-${worker.id}`}
          aria-label={`${worker.label} 模型选择`}
          className="guard-select worker-model-select"
          value={current}
          onFocus={() => { void loadModels(worker.id) }}
          onClick={() => { void loadModels(worker.id) }}
          onChange={e => {
            const val = e.target.value === '' ? null : e.target.value
            void setWorkerModel(worker.id, val)
          }}
          disabled={savingModelId === worker.id}
        >
          <option value="">使用默认</option>
          {shown.map(m => (
            <option key={m.id} value={m.id}>
              {m.label && m.label !== m.id ? `${trimLabel(m.label, 70)} · ${m.id}` : m.id}
            </option>
          ))}
          {worker.model && !shown.some(m => m.id === worker.model) && (
            <option value={worker.model}>{worker.model}</option>
          )}
        </select>
        {savedModelTickId === worker.id && <span className="worker-saved-tick" role="status">✓ 已保存</span>}
      </div>
      {status === 'loading' && <p className="guard-sub worker-model-state" role="status">正在读取模型列表…</p>}
      {status === 'failed' && (
        <p className="worker-model-state worker-model-failed" role="alert">
          <span>读取模型列表失败。</span>
          <button type="button" className="guard-btn guard-btn-small" onClick={() => { void loadModels(worker.id, true) }}>重试</button>
        </p>
      )}
      {!status && data && (
        <p className="guard-sub worker-model-state">
          {filter ? `找到 ${shown.length} 个，共 ${all.length} 个模型` : `共 ${all.length} 个模型`}
        </p>
      )}
      {!status && !data && <p className="guard-sub worker-model-state">点一下选择框，读取可选的模型。</p>}
    </div>
  )
}
