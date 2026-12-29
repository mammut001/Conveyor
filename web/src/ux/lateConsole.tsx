import { Suspense, lazy, useEffect, useRef, useState } from 'react'
import type { ComponentProps } from 'react'
import { formatTime, stateLabel } from './consoleModel'
import type { ComputerStatus } from './consoleModel'

const LazyProviderSettings = lazy(() => import('./provider/ProviderSettings').then(m => ({ default: m.ProviderSettings })))

let settingsPrefetched = false
export function prefetchProviderSettings() {
  if (settingsPrefetched || typeof window === 'undefined') return
  settingsPrefetched = true
  // Keep this import separate so a failed prefetch does not prevent lazy() from retrying on open.
  void import('./provider/ProviderSettings').catch(() => {})
}

export function ProviderSettings(props: ComponentProps<typeof LazyProviderSettings>) {
  return (
    <Suspense
      fallback={
        <div className="settings-backdrop" role="presentation" onMouseDown={event => { if (event.target === event.currentTarget) props.onClose() }}>
          <div className="settings-sheet provider-settings">
            <div className="settings-loading" role="status">加载中…</div>
          </div>
        </div>
      }
    >
      <LazyProviderSettings {...props} />
    </Suspense>
  )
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
