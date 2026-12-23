import { useEffect, useRef, useState, type FormEvent } from 'react'
import { describeFailure, isTokenRejected } from './failureText'

/** 令牌正在被服务器确认时的那一秒：只有一个牌子，没有任何输入框。 */
export function OpeningScreen() {
  return <main className="unlock-shell">
    <div className="unlock-card unlock-card--opening">
      <div className="brand-mark" aria-hidden="true">C</div>
      <p className="unlock-lead" role="status">正在打开…</p>
    </div>
  </main>
}

export function UnlockScreen({ tokenDraft, onTokenDraftChange, rememberToken, onRememberTokenChange, error, canRetry, onRetry, onSubmit }: {
  tokenDraft: string; onTokenDraftChange: (value: string) => void
  rememberToken: boolean; onRememberTokenChange: (value: boolean) => void
  error: string; canRetry: boolean; onRetry: () => void
  onSubmit: (event: FormEvent) => void
}) {
  const [showToken, setShowToken] = useState(false)
  const [missing, setMissing] = useState(false)
  const [waiting, setWaiting] = useState(false)
  const inputRef = useRef<HTMLInputElement>(null)
  // A new error ends the wait (success unmounts this screen); never spin forever.
  useEffect(() => {
    if (error) setWaiting(false)
    if (isTokenRejected(error)) inputRef.current?.focus()
  }, [error])
  useEffect(() => {
    if (!waiting) return
    const timer = window.setTimeout(() => setWaiting(false), 15_000)
    return () => window.clearTimeout(timer)
  }, [waiting])
  const rejected = isTokenRejected(error)
  const failure = missing ? { text: '请先输入访问令牌。', detail: undefined } : error ? describeFailure(error, '暂时无法解锁，请稍后再试。') : null
  return <main className="unlock-shell">
    <form className="unlock-card" noValidate onSubmit={event => {
      if (!tokenDraft.trim()) { event.preventDefault(); setMissing(true); inputRef.current?.focus(); return }
      setMissing(false); setWaiting(true); onSubmit(event)
    }}>
      <div className="brand-mark" aria-hidden="true">C</div>
      <h1>解锁 Conveyor 控制台</h1>
      <p className="unlock-lead">输入访问令牌即可使用，默认只在本标签页有效。</p>
      <label className="unlock-label" htmlFor="unlock-token">访问令牌</label>
      <div className={`token-field ${missing || rejected ? 'has-error' : ''}`}>
        <input id="unlock-token" ref={inputRef} type={showToken ? 'text' : 'password'} autoFocus autoComplete="current-password"
          autoCapitalize="off" autoCorrect="off" spellCheck={false} placeholder="输入访问令牌"
          value={tokenDraft} onChange={event => { setMissing(false); onTokenDraftChange(event.target.value) }}
          aria-invalid={missing || rejected} aria-describedby={failure ? 'unlock-error' : undefined} />
        <button type="button" className="token-toggle" aria-controls="unlock-token" aria-label={showToken ? '隐藏令牌' : '显示令牌'}
          onClick={() => { setShowToken(value => !value); inputRef.current?.focus() }}>{showToken ? '隐藏' : '显示'}</button>
      </div>
      {failure && <div className="unlock-error" id="unlock-error" role="alert">
        <span>{failure.text}</span>
        {failure.detail && <small>{failure.detail}</small>}
        {!missing && !rejected && canRetry && <button type="button" disabled={waiting} onClick={() => { setWaiting(true); onRetry() }}>重试</button>}
      </div>}
      <label className="remember-token">
        <input type="checkbox" checked={rememberToken} onChange={event => onRememberTokenChange(event.target.checked)} />
        <span>在这台设备上记住<small>令牌会保存在这个浏览器里，直到你点“锁定”。只在自己的设备上勾选。</small></span>
      </label>
      <button className="primary" type="submit" disabled={waiting}>{waiting ? '正在解锁…' : '解锁'}</button>
    </form>
  </main>
}
