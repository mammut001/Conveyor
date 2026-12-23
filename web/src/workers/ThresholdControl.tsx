import { useEffect, useState } from 'react'
import type { Worker } from './types'

export function ThresholdControl({ worker, saving, onSave }: {
  worker: Worker
  saving: boolean
  onSave: (id: string, percent: number) => Promise<void>
}) {
  const saved = worker.threshold_percent ?? 95
  const [value, setValue] = useState(String(saved))
  const [error, setError] = useState('')
  useEffect(() => { setValue(String(saved)); setError('') }, [saved])
  const changed = value.trim() !== String(saved)
  return (
    <form
      className="worker-threshold"
      noValidate
      onSubmit={event => {
        event.preventDefault()
        const n = Number(value)
        if (!Number.isInteger(n) || n < 50 || n > 100) {
          setError('请填 50 到 100 之间的整数。')
          return
        }
        setError('')
        void onSave(worker.id, n)
      }}
    >
      <label className="worker-threshold-line">
        <span>到</span>
        <input
          type="number"
          inputMode="numeric"
          min={50}
          max={100}
          step={1}
          className="guard-input worker-threshold-input"
          aria-label={`${worker.label} 换班线百分比`}
          value={value}
          disabled={saving}
          onChange={e => { setValue(e.target.value); setError('') }}
        />
        <span>% 时换下一个</span>
      </label>
      {changed && (
        <button type="submit" className="guard-btn guard-btn-small guard-btn-primary" disabled={saving} aria-label={`保存 ${worker.label} 的换班线`}>
          {saving ? '保存中…' : '保存'}
        </button>
      )}
      {error && <span className="field-error worker-threshold-error" role="alert">{error}</span>}
    </form>
  )
}
