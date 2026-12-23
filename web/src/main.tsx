import { Component, StrictMode, type ErrorInfo, type ReactNode } from 'react'
import { createRoot } from 'react-dom/client'
import App from './App'
import { HumanTakeoverPanel } from './components/HumanTakeoverPanel'
import './styles.css'
import './v2.css'
import './primary.css'
import './takeover.css'
import './workflows.css'
import './ux/shell.css'
import './ux/chat.css'
import './ux/tasks.css'
import './ux/guard.css'
import './ux/knowledge.css'
import './ux/manage.css'

const chunkErrors = new WeakSet<object>()
const CHUNK_RELOAD_KEY = 'conveyor-chunk-reload-at'
const CHUNK_RELOAD_COOLDOWN_MS = 60_000
const CHUNK_ERROR_PATTERNS = [
  'Failed to fetch dynamically imported module',
  'error loading dynamically imported module',
  'Importing a module script failed',
  'is not a valid JavaScript MIME type',
]

// Do not call preventDefault: Vite rethrows the same error so RootErrorBoundary can match it by identity.
// Reloading directly here would interrupt chat replies whose MarkdownContent has its own fallback.
window.addEventListener('vite:preloadError', event => {
  const payload = (event as Event & { payload?: unknown }).payload
  if (payload && typeof payload === 'object') chunkErrors.add(payload)
})

function isChunkError(error: Error): boolean {
  if (chunkErrors.has(error)) return true
  const message = String(error?.message || error)
  return CHUNK_ERROR_PATTERNS.some(pattern => message.includes(pattern))
}

function canAutoReload(): boolean {
  if (navigator.onLine === false) return false
  try {
    const last = Number(sessionStorage.getItem(CHUNK_RELOAD_KEY) || 0)
    return !(Number.isFinite(last) && last > 0 && Date.now() - last < CHUNK_RELOAD_COOLDOWN_MS)
  } catch {
    return false
  }
}

/** Last line of defence: a render error shows a Chinese page instead of a blank screen. */
class RootErrorBoundary extends Component<{ children: ReactNode }, { error: Error | null; attempt: number; reloading: boolean }> {
  state = { error: null as Error | null, attempt: 0, reloading: false }
  static getDerivedStateFromError(error: Error) {
    return { error, reloading: isChunkError(error) && canAutoReload() }
  }
  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error('render error', error, info.componentStack)
    if (!isChunkError(error)) return
    if (!canAutoReload()) {
      if (this.state.reloading) this.setState({ reloading: false })
      return
    }
    try {
      sessionStorage.setItem(CHUNK_RELOAD_KEY, String(Date.now()))
    } catch {
      this.setState({ reloading: false })
      return
    }
    window.location.reload()
  }
  render() {
    const { error, attempt, reloading } = this.state
    if (!error) return <div key={attempt} className="primary-interface">{this.props.children}</div>
    if (reloading) {
      return (
        <div className="root-error" role="status" aria-live="polite">
          <div className="root-error-card">
            <h1>控制台已更新，正在重新打开…</h1>
          </div>
        </div>
      )
    }
    const chunkError = isChunkError(error)
    const detail = String(error.message || error).split('\n')[0].slice(0, 200)
    return (
      <div className="root-error" role="alert">
        <div className="root-error-card">
          <h1>{chunkError ? '新版本暂时没能加载' : '页面出了点问题'}</h1>
          <p>{chunkError
            ? '控制台可能刚刚更新，或当前网络不可用。请点击重试重新加载。'
            : '别担心，你的数据没有丢。可以先重试；如果还是不行，请刷新页面。'}</p>
          <div className="root-error-actions">
            <button
              type="button"
              className="root-error-btn primary"
              onClick={() => chunkError
                ? window.location.reload()
                : this.setState({ error: null, attempt: attempt + 1 })}
            >重试</button>
            <button type="button" className="root-error-btn" onClick={() => window.location.reload()}>刷新页面</button>
          </div>
          <details><summary>详情</summary><code>{detail}</code></details>
        </div>
      </div>
    )
  }
}

/** First focusable element: jumps past the navigation to the page content. */
function SkipLink() {
  return (
    <a className="skip-link" href="#main-content" onClick={event => {
      event.preventDefault()
      const target = document.querySelector<HTMLElement>('.stream-panel, .unlock-card')
      if (!target) return
      if (!target.hasAttribute('tabindex')) target.tabIndex = -1
      target.focus()
      target.scrollIntoView?.({ block: 'start' })
    }}>跳到主要内容</a>
  )
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <RootErrorBoundary>
      <SkipLink />
      <App />
      <HumanTakeoverPanel />
    </RootErrorBoundary>
  </StrictMode>,
)
