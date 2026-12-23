import type { Dispatch, SetStateAction } from 'react'
import type { LoginSessionState, Worker } from './types'

export function WorkerLoginBox({
  worker,
  session,
  startingLoginId,
  startLogin,
  cancelLogin,
  submitCode,
  setLoginSessions,
}: {
  worker: Worker
  session: LoginSessionState | undefined
  startingLoginId: string
  startLogin: (workerId: string) => Promise<void>
  cancelLogin: (workerId: string) => Promise<void>
  submitCode: (workerId: string) => Promise<void>
  setLoginSessions: Dispatch<SetStateAction<Record<string, LoginSessionState>>>
}) {
  return (
    <div className="worker-login-box">
      {!session ? (
        <div className="worker-login-action">
          <button
            type="button"
            className="guard-btn guard-btn-small guard-btn-primary"
            disabled={startingLoginId === worker.id}
            onClick={() => { void startLogin(worker.id) }}
          >
            {startingLoginId === worker.id ? '正在准备登录…' : '登录'}
          </button>
        </div>
      ) : (
        <div className="worker-login-flow" role="group" aria-label={`${worker.label} 登录流程`}>
          {(session.state === 'waiting_url' || (startingLoginId === worker.id && !session.url)) && (
            <div className="worker-login-waiting">
              <span className="guard-muted">正在准备登录…</span>
              <button
                type="button"
                className="guard-btn guard-btn-small"
                disabled={session.canceling}
                onClick={() => { void cancelLogin(worker.id) }}
              >
                取消
              </button>
            </div>
          )}

          {(session.state === 'open_url' || (session.state === 'needs_code' && session.url)) && (
            <div className="worker-login-open-section">
              <div className="worker-login-url-row">
                {session.url && (
                  <a
                    href={session.url}
                    target="_blank"
                    rel="noopener"
                    role="button"
                    className="guard-btn guard-btn-small guard-btn-primary"
                  >
                    打开登录页面
                  </a>
                )}
                <button
                  type="button"
                  className="guard-btn guard-btn-small"
                  disabled={session.canceling}
                  onClick={() => { void cancelLogin(worker.id) }}
                >
                  取消
                </button>
              </div>
              <p className="guard-sub worker-login-hint">在浏览器打开的页面完成授权后返回此处</p>
            </div>
          )}

          {session.state === 'needs_code' && (
            <form
              className="worker-login-code-form"
              onSubmit={e => {
                e.preventDefault()
                void submitCode(worker.id)
              }}
            >
              <input
                type="text"
                className="guard-input worker-login-code-input"
                placeholder="把登录页面显示的登录码粘贴到这里"
                aria-label="把登录页面显示的登录码粘贴到这里"
                aria-invalid={Boolean(session.codeError)}
                value={session.codeDraft}
                disabled={session.submittingCode}
                onChange={e => {
                  const val = e.target.value
                  setLoginSessions(prev => ({
                    ...prev,
                    [worker.id]: { ...prev[worker.id], codeDraft: val, codeError: '' },
                  }))
                }}
                autoFocus
              />
              <div className="worker-login-code-actions">
                <button
                  type="submit"
                  className="guard-btn guard-btn-small guard-btn-primary"
                  disabled={!session.codeDraft.trim() || session.submittingCode}
                >
                  {session.submittingCode ? '提交中…' : '提交'}
                </button>
                {!session.url && (
                  <button
                    type="button"
                    className="guard-btn guard-btn-small"
                    disabled={session.canceling}
                    onClick={() => { void cancelLogin(worker.id) }}
                  >
                    取消
                  </button>
                )}
              </div>
              {session.codeError && <p className="field-error worker-code-error" role="alert">{session.codeError}</p>}
            </form>
          )}

          {session.state === 'done' && (
            <p className="guard-feedback guard-feedback-ok" role="status">
              {session.message || '登录成功。'}
            </p>
          )}

          {session.state === 'cancelled' && (
            <div className="worker-login-failed-row">
              <span className="guard-sub worker-login-cancelled">已取消。</span>
              <button
                type="button"
                className="guard-btn guard-btn-small"
                onClick={() => { void startLogin(worker.id) }}
              >
                重新开始登录
              </button>
            </div>
          )}

          {session.state === 'failed' && (
            <div className="worker-login-failed-row" role="alert">
              <span className="guard-feedback guard-feedback-error">
                {session.message || '登录失败，请重试。'}
              </span>
              <button
                type="button"
                className="guard-btn guard-btn-small"
                onClick={() => { void startLogin(worker.id) }}
              >
                重试
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  )
}
