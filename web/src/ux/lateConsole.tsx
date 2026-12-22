import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { IntentDeciderSection } from '../components/IntentDeciderSection'
import { bytes, formatTime, stateLabel, storedToken } from './consoleModel'
import type { ComputerStatus, ProviderConfig, SavedProvider, SystemStatus } from './consoleModel'
import { keepTabInside } from './dialogFocus'
import { describeFailure } from './failureText'
import {
  PRIMARY_PROVIDER_PRESET_COUNT,
  PROVIDER_ADVANCED_FIELDS,
  PROVIDER_FIELDS,
  PROVIDER_HINTS,
  PROVIDER_PRESETS,
  PROVIDER_TECH_FIELDS,
  REASONING_LABELS,
  describeModelsFailure,
  describeProviderError,
  hasStoredKey,
  hostnameOf,
  isLocalBaseUrl,
  normalizeEndpoint,
  presetKeyOptional,
  providerDraft,
  validateProvider,
  withDerivedIdentity,
} from './provider/providerModel'
import type { ProviderDraft, ProviderField, ProviderPreset } from './provider/providerModel'

export function ProviderSettings({ config, loadError, system, token, focusSection = null, onOpenSecrets, onClose, onRetry, onSave, onActivate }: {
  config: ProviderConfig | null; loadError: string; system: SystemStatus | null; token: string; focusSection?: 'intent' | null; onOpenSecrets: () => void; onClose: () => void; onRetry: () => void
  onSave: (payload: Record<string, string>) => Promise<void>
  onActivate: (payload: { provider_id: string; model?: string }) => Promise<void>
}) {
  const [draft, setDraft] = useState<ProviderDraft>(() => providerDraft(config))
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useState(false)
  const [activatingId, setActivatingId] = useState<string | null>(null)
  const [activateNote, setActivateNote] = useState('')
  const [activateError, setActivateError] = useState<{ text: string; detail?: string } | null>(null)
  const [confirmDiscard, setConfirmDiscard] = useState(false)
  const [error, setError] = useState<{ text: string; detail?: string } | null>(null)
  const [fieldErrors, setFieldErrors] = useState<Partial<Record<ProviderField, string>>>({})
  const [fetchingModels, setFetchingModels] = useState(false)
  const [fetchedModels, setFetchedModels] = useState<string[]>([])
  const [fetchModelsError, setFetchModelsError] = useState('')
  const [fetchModelsNote, setFetchModelsNote] = useState('')
  const [fetchModelsDetail, setFetchModelsDetail] = useState('')
  const [advancedOpen, setAdvancedOpen] = useState(false)
  // 技术设置 (服务商代号 / 密钥名称) is nested inside 高级; opening either opens both.
  const [techOpen, setTechOpen] = useState(false)
  const [selectedPreset, setSelectedPreset] = useState<string>('')
  const [morePresetsOpen, setMorePresetsOpen] = useState(false)
  const sheetRef = useRef<HTMLElement>(null)
  const discardCancelRef = useRef<HTMLButtonElement>(null)
  const controls = useRef<Partial<Record<ProviderField, HTMLInputElement | HTMLSelectElement | null>>>({})
  // The app polls /api/config/provider and hands back a new object each time. Adopt the server values only
  // while nothing here is edited, so a poll never wipes what the owner is typing or has just picked.
  const baselineRef = useRef<ProviderDraft | null>(null)
  // After a successful save the server's copy wins, even if it normalised a field differently.
  const adoptServerRef = useRef(false)
  useEffect(() => {
    if (!config) return
    const next = providerDraft(config)
    const previous = baselineRef.current
    baselineRef.current = next
    const adopt = adoptServerRef.current
    adoptServerRef.current = false
    setDraft(current => (adopt || previous === null || PROVIDER_FIELDS.every(field => current[field] === previous[field]) ? next : current))
  }, [config])
  const baseline = providerDraft(config)
  const dirty = Boolean(config) && PROVIDER_FIELDS.some(field => draft[field] !== baseline[field])

  // The saved key belongs to the saved key name. After picking a different provider, the saved key hint no longer applies.
  const sameKeyName = draft.env_key.trim().toUpperCase() === (config?.env_key || '').trim().toUpperCase()
  const keyMissingForNewService = !sameKeyName && !draft.api_key.trim() && !isLocalBaseUrl(draft.base_url) && !hasStoredKey(config, draft.env_key)

  const activePreset =
    selectedPreset === 'custom'
      ? 'custom'
      : PROVIDER_PRESETS.find(
          p =>
            draft.provider_id === p.provider_id &&
            draft.base_url === p.base_url &&
            draft.wire_api === p.wire_api
        )?.id || (selectedPreset || (draft.provider_id.trim() || draft.base_url.trim() ? 'custom' : ''))

  // Exact match of the saved fields against a preset; drives the chip highlight and the custom-mode note.
  const exactPreset = PROVIDER_PRESETS.find(
    p => draft.provider_id === p.provider_id && draft.base_url === p.base_url && draft.wire_api === p.wire_api
  )
  const activePresetInfo = PROVIDER_PRESETS.find(p => p.id === activePreset)
  // The rest stay folded away unless the owner opened them or the active preset is one of them.
  const morePresetsShown = morePresetsOpen || PROVIDER_PRESETS.slice(PRIMARY_PROVIDER_PRESET_COUNT).some(p => p.id === activePreset)
  const keyOptionalNow = presetKeyOptional(draft.provider_id)
  // 自定义 (or a typed address that matches no preset) pointing at a known provider's host: offer that preset.
  const typedHost = hostnameOf(draft.base_url)
  const hostPreset = typedHost && (activePreset === 'custom' || !exactPreset)
    ? PROVIDER_PRESETS.find(p => !p.keyOptional && hostnameOf(p.base_url) === typedHost)
    : undefined
  const hostPresetDiffers = Boolean(hostPreset) && (
    normalizeEndpoint(draft.base_url) !== normalizeEndpoint(hostPreset!.base_url) || draft.wire_api !== hostPreset!.wire_api
  )
  const requestUrl = draft.base_url.trim()
    ? `${draft.base_url.trim().replace(/\/+$/, '')}${draft.wire_api === 'responses' ? '/responses' : '/chat/completions'}`
    : ''

  function applyPreset(preset: ProviderPreset) {
    setSaved(false)
    setSelectedPreset(preset.id)
    // A model name (and the list fetched for it) belongs to one provider: switching provider drops both,
    // and the preset's first recommended model is filled in. Same provider with a model already set keeps it.
    const providerChanged = draft.provider_id.trim().toLowerCase() !== preset.provider_id
    setDraft(previous => ({
      ...previous,
      provider_id: preset.provider_id,
      provider_name: preset.provider_name,
      base_url: preset.base_url,
      wire_api: preset.wire_api,
      env_key: preset.env_key,
      model: providerChanged || !previous.model.trim() ? (preset.models[0] ?? '') : previous.model,
    }))
    setFieldErrors(previous => ({
      ...previous,
      provider_id: undefined,
      provider_name: undefined,
      base_url: undefined,
      wire_api: undefined,
      env_key: undefined,
      ...(providerChanged ? { model: undefined } : {}),
    }))
    if (providerChanged) {
      setFetchedModels([]); setFetchModelsNote(''); setFetchModelsError(''); setFetchModelsDetail('')
    }
  }

  /** 自定义 starts from a blank provider: nothing from the previous preset is carried over. */
  function chooseCustom() {
    if (activePreset === 'custom') return
    setSaved(false)
    setSelectedPreset('custom')
    setDraft(previous => ({
      ...previous,
      // A custom provider starts blank, on Chat Completions (the usual OpenAI-compatible interface).
      provider_id: '', provider_name: '', base_url: '', env_key: '', model: '', api_key: '', wire_api: 'chat', reasoning_effort: 'minimal',
    }))
    setFieldErrors({})
    setFetchedModels([]); setFetchModelsNote(''); setFetchModelsError(''); setFetchModelsDetail('')
  }

  /** Clicking a saved row's name fills the form below with that provider, for editing. */
  function loadSavedProvider(row: SavedProvider) {
    setSaved(false)
    setSelectedPreset('')
    setDraft(previous => ({
      ...previous,
      provider_id: row.provider_id, provider_name: row.provider_name, base_url: row.base_url,
      wire_api: row.wire_api, env_key: row.env_key, model: row.model || '',
    }))
    setFieldErrors({})
    setFetchedModels([]); setFetchModelsNote(''); setFetchModelsError(''); setFetchModelsDetail('')
  }

  /** 启用: makes a saved provider the one chat uses. Only the server's returned config is trusted. */
  async function activateSavedProvider(row: SavedProvider) {
    if (activatingId) return
    setActivateNote('')
    setActivateError(null)
    // A row saved without a model borrows the preset's first model; with no preset model there is nothing to send.
    const model = row.model.trim() || PROVIDER_PRESETS.find(preset => preset.provider_id === row.provider_id)?.models[0] || ''
    if (!model) {
      setActivateError({ text: '这个服务商还没有选模型：点它的名字，在下面选好模型后保存。' })
      return
    }
    setActivatingId(row.provider_id)
    try {
      await onActivate({ provider_id: row.provider_id, model })
      setActivateNote(`已切换到 ${row.provider_name || row.provider_id}，从下一条消息开始生效`)
    } catch (reason) {
      const message = (reason instanceof Error ? reason.message : '').trim()
      // A complete Chinese sentence from the server is shown as is; network and other failures keep the boilerplate.
      setActivateError(/[一-鿿]/.test(message) && !/failed to fetch|networkerror|load failed|network request failed/i.test(message)
        ? { text: message }
        : describeFailure(message, '切换服务商没有成功，请稍后再试。'))
    } finally {
      setActivatingId(null)
    }
  }

  async function fetchProviderModels() {
    const filled = withDerivedIdentity(draft)
    setFetchingModels(true)
    setFetchModelsError('')
    setFetchModelsNote('')
    setFetchModelsDetail('')
    try {
      const token = sessionStorage.getItem('conveyor-token') || storedToken()
      // Send what is on screen (not only what was saved): a first-time setup can fetch before saving.
      // An empty api_key tells the server to fall back to the key it already stores.
      const response = await fetch('/api/config/provider/models', {
        method: 'POST',
        headers: { Authorization: 'Bearer ' + token, 'Content-Type': 'application/json' },
        body: JSON.stringify({
          provider_id: filled.provider_id.trim().toLowerCase(),
          base_url: filled.base_url.trim(),
          wire_api: filled.wire_api,
          env_key: filled.env_key.trim().toUpperCase(),
          api_key: filled.api_key.trim(),
        }),
      })
      if (!response.ok) {
        const data = await response.json().catch(() => null) as { error?: string; code?: string } | null
        const raw = data?.error || `HTTP ${response.status}`
        setFetchModelsError(describeModelsFailure(raw, data?.code))
        setFetchModelsDetail(raw)
        return
      }
      const data = await response.json() as { models?: { id: string }[]; suggested_base_url?: string }
      if (data && Array.isArray(data.models)) {
        const ids = data.models.map(m => m.id).filter(Boolean)
        setFetchedModels(ids)
        // The server found the models only at 接口地址 + /v1: adopt that address (saved with 保存).
        const suggested = typeof data.suggested_base_url === 'string' ? data.suggested_base_url.trim() : ''
        if (suggested) {
          setSaved(false)
          setDraft(previous => ({ ...previous, base_url: suggested }))
          setFieldErrors(previous => ({ ...previous, base_url: undefined }))
        }
        if (ids.length === 0) setFetchModelsError('服务商返回的模型列表为空。')
        else if (suggested) setFetchModelsNote(`接口地址少了 /v1，已改成 ${suggested}，保存后生效。`)
        else setFetchModelsNote(`已获取 ${ids.length} 个模型，点一下「模型」输入框就能选择。`)
      } else {
        setFetchModelsError('获取模型列表失败：服务商返回的内容看不懂。请稍后再试。')
      }
    } catch {
      setFetchModelsError('获取模型列表失败：连不上服务器。请检查网络后再试。')
    } finally {
      setFetchingModels(false)
    }
  }

  useEffect(() => {
    if (confirmDiscard) discardCancelRef.current?.focus()
  }, [confirmDiscard])

  // Focus the sheet (not a field: no phone keyboard popping up); give focus back on close.
  useEffect(() => {
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null
    sheetRef.current?.focus()
    return () => { if (opener?.isConnected) opener.focus() }
  }, [])
  useEffect(() => {
    if (focusSection !== 'intent') return
    let cancelled = false
    let rafId = 0
    let timerId = 0
    const deadline = Date.now() + 1500
    const tryFocusIntent = () => {
      if (cancelled) return
      const heading = sheetRef.current?.querySelector<HTMLElement>('#intent-decider-title')
      if (heading) {
        heading.scrollIntoView({ block: 'start' })
        heading.focus({ preventScroll: true })
        return
      }
      if (Date.now() >= deadline) return
      timerId = window.setTimeout(() => {
        if (!cancelled) rafId = window.requestAnimationFrame(tryFocusIntent)
      }, 32)
    }
    rafId = window.requestAnimationFrame(tryFocusIntent)
    return () => {
      cancelled = true
      if (rafId) window.cancelAnimationFrame(rafId)
      if (timerId) window.clearTimeout(timerId)
    }
  }, [focusSection])
  const requestClose = useCallback(() => {
    if (confirmDiscard) {
      setConfirmDiscard(false)
      return
    }
    if (dirty && !saving) {
      setConfirmDiscard(true)
      return
    }
    onClose()
  }, [confirmDiscard, dirty, onClose, saving])
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.isComposing || event.keyCode === 229) return
      event.preventDefault()
      if (confirmDiscard) {
        setConfirmDiscard(false)
        return
      }
      if (dirty && !saving) {
        setConfirmDiscard(true)
        return
      }
      onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [confirmDiscard, dirty, onClose, saving])

  function update(name: ProviderField, value: string) {
    adoptServerRef.current = false
    setSaved(false)
    setDraft(previous => ({ ...previous, [name]: value }))
    // QA N27: the red border belongs to the message under the field. Typing in a field
    // drops both, so a form that has just been filled never still looks invalid.
    setFieldErrors(previous => (previous[name] ? { ...previous, [name]: undefined } : previous))
  }
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (saving || !config) return
    const filled = withDerivedIdentity(draft)
    const keyStored = hasStoredKey(config, filled.env_key)
    const errors = validateProvider(filled, config.api_key_configured || keyStored, presetKeyOptional(filled.provider_id))
    const filledKeyName = filled.env_key.trim().toUpperCase()
    if (filledKeyName !== (config.env_key || '').trim().toUpperCase() && !filled.api_key.trim() && !isLocalBaseUrl(filled.base_url) && !keyStored) {
      errors.api_key = `换了服务商，需要填写它的 API 密钥（${filledKeyName}）`
    }
    setFieldErrors(errors); setError(null); setSaved(false)
    if (filled.provider_id !== draft.provider_id || filled.env_key !== draft.env_key) {
      setDraft(previous => ({ ...previous, provider_id: filled.provider_id, env_key: filled.env_key }))
    }
    const first = PROVIDER_FIELDS.find(field => errors[field])
    if (first) {
      // A field inside the collapsed 高级 section must be opened before it can take focus;
      // 服务商代号 / 密钥名称 live one level deeper, inside 技术设置.
      if (PROVIDER_ADVANCED_FIELDS.includes(first)) {
        setAdvancedOpen(true)
        if (PROVIDER_TECH_FIELDS.includes(first)) setTechOpen(true)
      }
      window.setTimeout(() => controls.current[first]?.focus(), 0)
      return
    }
    setSaving(true)
    adoptServerRef.current = true
    try {
      await onSave({
        ...filled, provider_id: filled.provider_id.trim().toLowerCase(), provider_name: filled.provider_name.trim(),
        base_url: filled.base_url.trim(), model: filled.model.trim(), env_key: filled.env_key.trim().toUpperCase(), api_key: filled.api_key.trim(),
      })
      setSaved(true)
      setDraft(previous => ({ ...previous, api_key: '' }))
    } catch (reason) {
      adoptServerRef.current = false
      const described = describeProviderError(reason instanceof Error ? reason.message : '')
      if (described.field) {
        const field = described.field
        setFieldErrors({ [field]: described.text })
        if (PROVIDER_ADVANCED_FIELDS.includes(field)) {
          setAdvancedOpen(true)
          if (PROVIDER_TECH_FIELDS.includes(field)) setTechOpen(true)
        }
        window.setTimeout(() => controls.current[field]?.focus(), 0)
      }
      else setError({ text: described.text, detail: described.detail })
    } finally { setSaving(false) }
  }
  const hint = (name: ProviderField) => {
    if (name === 'api_key' && keyOptionalNow) return '本机运行一般不需要密钥，留空即可'
    return name === 'api_key' && config && !config.api_key_configured ? '还没有配置密钥，首次保存必须填写' : PROVIDER_HINTS[name]
  }
  // QA N27: a field's red state follows its current value, not only the stored message, so a
  // field the owner has just filled can never keep a red border (a filled form looks valid).
  const stillInvalid = (name: ProviderField) =>
    Boolean(fieldErrors[name]) && (Boolean(validateProvider(draft, Boolean(config?.api_key_configured), keyOptionalNow)[name]) || (name === 'api_key' && keyMissingForNewService))
  const control = (name: ProviderField) => ({
    id: `provider-${name}`,
    ref: (element: HTMLInputElement | HTMLSelectElement | null) => { controls.current[name] = element },
    value: draft[name],
    'aria-invalid': stillInvalid(name),
    'aria-describedby': fieldErrors[name] || hint(name) ? `provider-${name}-note` : undefined,
  })
  const field = (name: ProviderField, label: string, input: React.ReactNode, wide = false) => {
    const message = stillInvalid(name) ? fieldErrors[name] : undefined
    return (
      <div className={`dialog-field ${wide ? 'wide' : ''} ${message ? 'has-error' : ''}`}>
        <label htmlFor={`provider-${name}`}>{label}</label>
        {input}
        {message
          ? <p className="field-error" id={`provider-${name}-note`}>{message}</p>
          : hint(name) ? <p className="field-hint" id={`provider-${name}-note`}>{hint(name)}</p> : null}
      </div>
    )
  }
  const text = { autoCapitalize: 'off', autoCorrect: 'off', spellCheck: false, autoComplete: 'off' } as const

  return <div className="settings-backdrop" role="presentation" onMouseDown={event => { if (event.target === event.currentTarget) requestClose() }}>
    <section ref={sheetRef} tabIndex={-1} className="settings-sheet provider-settings" role="dialog" aria-modal="true" aria-labelledby="provider-settings-title" onKeyDown={keepTabInside}>
      <header>
        <div><h2 id="provider-settings-title">模型设置</h2><p>新任务会使用这里配置的模型服务。</p></div>
        <button type="button" className="close-button" onClick={requestClose} aria-label="关闭">×</button>
      </header>
      {!config ? (loadError
        ? <div className="settings-load-error" role="alert"><strong>读取模型设置失败</strong><span>{describeFailure(loadError, '请稍后再试。').text}</span><button type="button" onClick={onRetry}>重试</button></div>
        : <div className="settings-loading" role="status">加载中…</div>)
      : <form onSubmit={event => void submit(event)} noValidate>
        <div className="sheet-body">
          {config.saved_providers && config.saved_providers.length > 0 && (
            <section className="saved-providers-section" aria-labelledby="saved-providers-title">
              <div className="saved-providers-head">
                <h3 id="saved-providers-title">已添加的服务商</h3>
                <p className="saved-providers-hint">聊天、任务和理解指令之外的聊天回复都会用当前使用的服务商。</p>
              </div>
              <ul className="saved-providers-list">
                {config.saved_providers.map(row => {
                  const name = row.provider_name || row.provider_id
                  const keyText = row.api_key_configured ? `密钥 ${row.api_key_hint || '已添加'}` : '未添加密钥'
                  return (
                    <li key={row.provider_id} className={`saved-provider-row ${row.active ? 'is-active' : ''}`}>
                      <button type="button" className="saved-provider-info" onClick={() => loadSavedProvider(row)} title="载入到下面的表单编辑">
                        <span className="saved-provider-name">{name}</span>
                        <span className="saved-provider-model">{row.model || '未选择模型'}</span>
                        <span className={`saved-provider-key ${row.api_key_configured ? '' : 'is-missing'}`}>{keyText}</span>
                      </button>
                      {row.active
                        ? <span className="saved-provider-badge">当前使用</span>
                        : <button
                            type="button"
                            className="saved-provider-activate"
                            aria-label={`启用 ${name}`}
                            disabled={!row.api_key_configured || activatingId !== null}
                            title={row.api_key_configured ? undefined : '先添加密钥'}
                            onClick={() => void activateSavedProvider(row)}
                          >
                            {activatingId === row.provider_id ? '切换中…' : '启用'}
                          </button>}
                    </li>
                  )
                })}
              </ul>
              {activateError && <p className="saved-providers-error" role="alert">{activateError.text}{activateError.detail && <small> {activateError.detail}</small>}</p>}
              {activateNote && <p className="saved-providers-note" role="status">{activateNote}</p>}
            </section>
          )}
          <div className="provider-presets-section" role="group" aria-label="服务商预设">
            <span className="provider-presets-label">服务商预设：</span>
            <div className="provider-presets-chips">
              {(morePresetsShown ? PROVIDER_PRESETS : PROVIDER_PRESETS.slice(0, PRIMARY_PROVIDER_PRESET_COUNT)).map(preset => (
                <button
                  key={preset.id}
                  type="button"
                  className={`provider-preset-chip ${activePreset === preset.id ? 'is-active' : ''}`}
                  onClick={() => applyPreset(preset)}
                >
                  {preset.label}
                </button>
              ))}
              <button
                type="button"
                className={`provider-preset-chip ${activePreset === 'custom' ? 'is-active' : ''}`}
                onClick={chooseCustom}
              >
                自定义
              </button>
              {/* Shown open only because the active preset is one of them: then there is nothing to fold away. */}
              {!(morePresetsShown && !morePresetsOpen) && (
                <button
                  type="button"
                  className="provider-preset-chip provider-preset-more"
                  aria-expanded={morePresetsShown}
                  onClick={() => setMorePresetsOpen(open => !open)}
                >
                  {morePresetsShown ? '收起' : '更多服务商'}
                </button>
              )}
            </div>
          </div>
          <div className="form-grid">
            {field('provider_name', '显示名称', <input {...control('provider_name')} autoComplete="off" placeholder="我的模型" onChange={event => update('provider_name', event.target.value)} />)}
            {field('base_url', '接口地址', (
              <>
                <input {...control('base_url')} {...text} type="url" inputMode="url" className="mono-input" placeholder={activePresetInfo?.base_url || 'https://你的服务地址/v1'} onChange={event => update('base_url', event.target.value)} />
                {requestUrl && <p className="provider-endpoint-preview" aria-live="polite">实际请求地址：{requestUrl}</p>}
                {hostPreset && hostPresetDiffers && (
                  <div className="provider-preset-note" role="status">
                    <p>这是 {hostPreset.provider_name} 的地址。用 {hostPreset.provider_name} 预设可以自动补全正确的接口地址和接口类型。</p>
                    <button type="button" className="provider-preset-note-button" onClick={() => applyPreset(hostPreset)}>使用 {hostPreset.provider_name} 预设</button>
                  </div>
                )}
              </>
            ), true)}
            {field('model', '模型', (
              <div className="provider-model-wrapper">
                <div className="provider-model-row">
                  <input
                    {...control('model')}
                    {...text}
                    className="mono-input"
                    placeholder={activePresetInfo?.models.length ? `例如 ${activePresetInfo.models[0]}` : '先选服务商，或点「获取模型列表」'}
                    list={fetchedModels.length > 0 ? 'provider-models-datalist' : undefined}
                    onChange={event => update('model', event.target.value)}
                  />
                  <button
                    type="button"
                    className="guard-btn guard-btn-small provider-fetch-models-btn"
                    disabled={fetchingModels}
                    onClick={() => { void fetchProviderModels() }}
                  >
                    {fetchingModels ? '获取中…' : '获取模型列表'}
                  </button>
                </div>
                {activePresetInfo && activePresetInfo.models.length > 0 && (
                  <div className="provider-model-recommended">
                    <span>推荐：</span>
                    {activePresetInfo.models.map(id => (
                      <button key={id} type="button" className={`provider-model-chip ${draft.model === id ? 'is-active' : ''}`} onClick={() => update('model', id)}>{id}</button>
                    ))}
                  </div>
                )}
                {fetchedModels.length > 0 && (
                  <datalist id="provider-models-datalist">
                    {fetchedModels.map(id => (
                      <option key={id} value={id} />
                    ))}
                  </datalist>
                )}
                {fetchModelsNote && !fetchModelsError && (
                  <p className="field-hint provider-fetch-note" role="status">{fetchModelsNote}</p>
                )}
                {fetchModelsError && (
                  <p className="field-error provider-fetch-error" role="alert">{fetchModelsError}</p>
                )}
                {fetchModelsError && fetchModelsDetail && (
                  <details className="guard-tech-details provider-fetch-tech">
                    <summary>技术详情</summary>
                    <span className="guard-tech">{fetchModelsDetail}</span>
                  </details>
                )}
              </div>
            ))}
            {field('wire_api', '接口类型', <select {...control('wire_api')} onChange={event => update('wire_api', event.target.value)}><option value="chat">Chat Completions（/chat/completions）</option><option value="responses">Responses（/responses，仅 OpenAI 官方）</option></select>)}
            {field('api_key', 'API 密钥', (
              <>
                <input {...control('api_key')} {...text} type="password" placeholder={sameKeyName && config.api_key_configured ? `已配置 ${config.api_key_hint}，留空则保持不变` : isLocalBaseUrl(draft.base_url) ? '本机服务可不填密钥' : `粘贴 ${draft.provider_name.trim() || '这个服务商'} 的 API 密钥`} onChange={event => update('api_key', event.target.value)} />
                {activePresetInfo?.keyUrl && (
                  <a className="provider-key-link" href={activePresetInfo.keyUrl} target="_blank" rel="noreferrer">去 {activePresetInfo.provider_name} 获取密钥</a>
                )}
              </>
            ), true)}
            <details className="provider-advanced wide" open={advancedOpen} onToggle={event => setAdvancedOpen(event.currentTarget.open)}>
              <summary>高级</summary>
              <div className="form-grid provider-advanced-grid">
                {/* 服务商代号 and 密钥名称 are machine names the owner never types: they sit one
                    level deeper, under 技术设置, with one line saying they fill themselves in (QA N26). */}
                <details className="provider-tech wide" open={techOpen} onToggle={event => setTechOpen(event.currentTarget.open)}>
                  <summary>技术设置</summary>
                  <p className="provider-tech-note">这两项按上面的「显示名称」和「接口地址」自动填好，一般不用改。</p>
                  <div className="form-grid provider-tech-grid">
                    {field('provider_id', '服务商代号', <input {...control('provider_id')} {...text} className="mono-input" placeholder="deepseek" onChange={event => update('provider_id', event.target.value)} />)}
                    {field('env_key', '密钥名称', <input {...control('env_key')} {...text} className="mono-input" placeholder="OPENAI_API_KEY" onChange={event => update('env_key', event.target.value.toUpperCase())} />)}
                  </div>
                </details>
                {field('reasoning_effort', '推理强度', <select {...control('reasoning_effort')} onChange={event => update('reasoning_effort', event.target.value)}>{REASONING_LABELS.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select>)}
              </div>
            </details>
          </div>
          <div className="config-note">
            <strong>密钥只保存在服务器上</strong>
            <span>浏览器拿不到完整密钥。保存后，从下一个新任务开始生效。</span>
            <small>设置保存在服务器上。</small>
          </div>
          <IntentDeciderSection token={token} onOpenSecrets={onOpenSecrets} />
          {system && (
            <section className="server-status-section" aria-labelledby="provider-server-title">
              <h3 id="provider-server-title">这台服务器</h3>
              <div className="system-stats">
                <div title={system.load_average?.map(n => n.toFixed(2)).join(' / ')}><span>负载</span><strong>{system.load_average?.[0]?.toFixed(2) ?? '—'}</strong></div>
                <div><span>可用内存</span><strong>{bytes(system.memory?.available ?? null)}</strong></div>
                <div><span>可用磁盘</span><strong>{bytes(system.disk?.free ?? null)}</strong></div>
              </div>
              <div className="system-channels">
                <span className={system.channels?.telegram?.configured ? 'on' : ''}>Telegram {system.channels?.telegram?.configured ? '已配置' : '未配置'}</span>
                <span className={system.channels?.feishu?.configured ? 'on' : ''}>飞书 {system.channels?.feishu?.configured ? '已配置' : '未配置'}</span>
              </div>
            </section>
          )}
        </div>
        {confirmDiscard ? (
          <footer className="settings-discard-confirm" role="group" aria-label="确认放弃修改">
            <p>
              <strong>放弃还没保存的修改？</strong>
              <span>未保存的配置项变动将会丢失。</span>
            </p>
            <div className="settings-confirm-buttons">
              <button type="button" ref={discardCancelRef} onClick={() => setConfirmDiscard(false)}>继续编辑</button>
              <button type="button" className="danger-solid" onClick={onClose}>放弃修改</button>
            </div>
          </footer>
        ) : (
          <footer>
            {error && <div className="error-banner dialog-error" role="alert"><span>{error.text}</span>{error.detail && <small>{error.detail}</small>}</div>}
            <span className={`save-status ${saved ? 'visible' : ''}`} role="status">{saved ? '✓ 已保存，新任务会使用这个配置。' : ''}</span>
            <button type="button" onClick={requestClose}>{saved && !dirty ? '完成' : dirty ? '取消' : '关闭'}</button>
            <button type="submit" className="primary" disabled={saving}>{saving ? '正在保存…' : '保存'}</button>
          </footer>
        )}
      </form>}
    </section>
  </div>
}

export function StatusBadge({ state }: { state: string }) { return <span className={`status-badge ${state}`}><i />{stateLabel(state)}</span> }
export function Empty({ text }: { text: string }) { return <div className="empty">{text}</div> }
export function KeyValue({ label, value, mono = false }: { label: string; value: string; mono?: boolean }) { return <div className="key-value"><span>{label}</span><strong className={mono ? 'mono' : ''} title={mono ? value : undefined}>{value}</strong></div> }
export function ContextSection({
  title,
  children,
  collapsible = false,
  storageKey,
  defaultCollapsed = false,
  resetKey,
  autoExpandKey,
  className = '',
  meta,
  hideTitle = false,
}: {
  title: string
  className?: string
  /** Short summary beside the title (e.g. "3 个文件"); stays visible when collapsed. */
  meta?: string
  children: React.ReactNode
  collapsible?: boolean
  storageKey?: string
  defaultCollapsed?: boolean
  resetKey?: string
  autoExpandKey?: string | null
  /** The selected tab already names this section (资料 / 电脑): label it for screen readers only. */
  hideTitle?: boolean
}) {
  const [collapsed, setCollapsed] = useState(() => {
    if (!collapsible) return false
    if (!storageKey) return defaultCollapsed
    try {
      const stored = localStorage.getItem(storageKey)
      return stored !== null ? stored === 'true' : defaultCollapsed
    } catch {
      return defaultCollapsed
    }
  })
  const lastResetRef = useRef(resetKey)
  const seenAutoExpandRef = useRef<Set<string>>(new Set())

  if (collapsible) {
    if (resetKey !== undefined && lastResetRef.current !== resetKey) {
      lastResetRef.current = resetKey
      if (autoExpandKey) {
        seenAutoExpandRef.current.add(autoExpandKey)
        if (collapsed) setCollapsed(false)
      } else if (!storageKey && defaultCollapsed && !collapsed) {
        setCollapsed(true)
      }
    } else if (autoExpandKey && !seenAutoExpandRef.current.has(autoExpandKey)) {
      seenAutoExpandRef.current.add(autoExpandKey)
      if (collapsed) setCollapsed(false)
    }
  }

  const toggle = () => {
    setCollapsed(prev => {
      const next = !prev
      if (storageKey) {
        try {
          localStorage.setItem(storageKey, String(next))
        } catch {}
      }
      return next
    })
  }

  if (hideTitle && !collapsible) return <section className={`context-section ${className}`} aria-label={title}>{children}</section>
  return (
    <section className={`context-section ${className} ${collapsible ? 'is-collapsible' : ''} ${collapsed ? 'is-collapsed' : ''}`}>
      <h3 className="eyebrow context-section-header">
        {collapsible ? (
          <button
            type="button"
            className="context-section-toggle"
            aria-expanded={!collapsed}
            onClick={toggle}
          >
            <span>{title}</span>
            {meta && <span className="context-section-meta">{meta}</span>}
            <span className="context-collapse-icon" aria-hidden="true">
              {collapsed ? '▸' : '▾'}
            </span>
          </button>
        ) : (
          <>{title}{meta && <span className="context-section-meta">{meta}</span>}</>
        )}
      </h3>
      {!collapsed && children}
    </section>
  )
}
export function AuthenticatedImage({ artifact, token }: { artifact: ComputerStatus['screenshots'][number]; token: string }) {
  const [url, setUrl] = useState('')
  const [expanded, setExpanded] = useState(false)
  const triggerRef = useRef<HTMLButtonElement>(null)
  const closeRef = useRef<HTMLButtonElement>(null)
  const wasExpandedRef = useRef(false)
  useEffect(() => {
    let active = true; let localUrl = ''
    setUrl('')
    void fetch(`/api/artifacts/${encodeURIComponent(artifact.artifact_id)}`, { headers: { Authorization: `Bearer ${token}` } })
      .then(response => response.ok ? response.blob() : Promise.reject())
      .then(blob => { if (active) { localUrl = URL.createObjectURL(blob); setUrl(localUrl) } })
      .catch(() => {})
    return () => { active = false; if (localUrl) URL.revokeObjectURL(localUrl) }
  }, [artifact.artifact_id, token])
  useEffect(() => {
    if (!expanded) {
      if (wasExpandedRef.current) triggerRef.current?.focus()
      wasExpandedRef.current = false
      return
    }
    wasExpandedRef.current = true
    closeRef.current?.focus()
    const closeOnEscape = (event: KeyboardEvent) => { if (event.key === 'Escape') setExpanded(false) }
    window.addEventListener('keydown', closeOnEscape)
    return () => window.removeEventListener('keydown', closeOnEscape)
  }, [expanded])
  return url ? <>
    <figure className="screenshot host-screen-preview">
      <button ref={triggerRef} type="button" className="screen-image-trigger" onClick={() => setExpanded(true)} aria-label="放大查看主机截图">
        <img src={url} alt="最近一次截取的主机屏幕" />
        <span>放大</span>
      </button>
      <figcaption><span>{artifact.width && artifact.height ? `${artifact.width} × ${artifact.height} · ` : ''}{formatTime(artifact.created_at)}</span><span>{artifact.node_id || 'Mac'}</span></figcaption>
    </figure>
    {expanded && <div className="screen-viewer-backdrop" role="presentation" onMouseDown={event => { if (event.target === event.currentTarget) setExpanded(false) }}>
      <section className="screen-viewer" role="dialog" aria-modal="true" aria-labelledby="screen-viewer-title" onKeyDown={event => {
        if (event.key !== 'Tab') return
        const focusable = event.currentTarget.querySelectorAll<HTMLElement>('button:not([disabled]), [href], input, select, textarea, [tabindex]:not([tabindex="-1"])')
        if (focusable.length === 0) { event.preventDefault(); return }
        const first = focusable[0]; const last = focusable[focusable.length - 1]
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus() }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus() }
      }}>
        <header className="screen-viewer-header">
          <div><p className="eyebrow">Mac · 只读</p><h2 id="screen-viewer-title">主机截图</h2><p>{artifact.width && artifact.height ? `${artifact.width} × ${artifact.height} · ` : ''}截取于 {formatTime(artifact.created_at)}</p></div>
          <button ref={closeRef} type="button" className="close-button" onClick={() => setExpanded(false)} aria-label="关闭截图">×</button>
        </header>
        <div className="screen-viewer-image-frame"><img src={url} alt="放大的主机截图" /></div>
        <footer className="screen-viewer-footer"><span>{artifact.node_id || 'Mac'} · 缩略图</span><span>原图只保存在 Mac 上，不会持续传输，也不能远程操作。</span></footer>
      </section>
    </div>}
  </> : null
}
