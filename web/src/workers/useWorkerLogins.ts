import { useCallback, useEffect, useState } from 'react'
import type { Dispatch, SetStateAction } from 'react'
import { describeServerError } from './format'
import type { LoginSessionState, LoginState, Problem, WorkersCall } from './types'

export function useWorkerLogins({
  call,
  load,
  setActionProblem,
}: {
  call: WorkersCall
  load: () => Promise<void>
  setActionProblem: Dispatch<SetStateAction<Problem | null>>
}) {
  const [loginSessions, setLoginSessions] = useState<Record<string, LoginSessionState>>({})
  const [startingLoginId, setStartingLoginId] = useState('')

  // Active ids plus their session ids. A restarted login gets a new session and
  // must poll that one. Typing a code or an unchanged poll answer must not restart the timer.
  const activeLoginKey = Object.entries(loginSessions)
    .filter((entry): entry is [string, LoginSessionState] => {
      const session = entry[1]
      return session.state === 'waiting_url' || session.state === 'open_url' || session.state === 'needs_code'
    })
    .map(([id, session]) => `${id}\0${session.session}`)
    .sort()
    .join('\n')

  useEffect(() => {
    const activeIds = Object.keys(loginSessions).filter(id => {
      const s = loginSessions[id]
      return s && (s.state === 'waiting_url' || s.state === 'open_url' || s.state === 'needs_code')
    })
    if (activeIds.length === 0) return

    const interval = setInterval(() => {
      activeIds.forEach(async id => {
        // Session from this effect's closure, not a later render: the key above restarted us if it changed.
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
            const url = data.url !== undefined ? (data.url || null) : cur.url
            const message = data.message !== undefined ? (data.message || '') : cur.message
            if (cur.state === data.state && cur.url === url && cur.message === message) return prev
            return {
              ...prev,
              [id]: { ...cur, state: data.state, url, message },
            }
          })
          if (data.state === 'done') void load()
        } catch {
          // keep polling
        }
      })
    }, 2000)

    return () => clearInterval(interval)
  }, [activeLoginKey, call, load])

  const startLogin = useCallback(async (workerId: string) => {
    setStartingLoginId(workerId)
    setActionProblem(null)
    try {
      const res = await call(`/api/workers/${encodeURIComponent(workerId)}/login/start`, 'POST')
      if (!res.ok) {
        setActionProblem(describeServerError(res.err, '发起登录失败，请稍后重试。'))
        return
      }
      const data = res.data as { session: string; state: LoginState; url?: string | null; message?: string } | null
      if (!data) {
        // Starting again is safe: the server drops the login it has just begun.
        setActionProblem({ message: '服务器的回复没有传完，请再点一次「登录」。' })
        return
      }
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
  }, [call, load, setActionProblem])

  const submitCode = useCallback(async (workerId: string) => {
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
      // The code has been handed over. When this look at the result fails, the next poll tells.
      const check = await call(`/api/workers/${encodeURIComponent(workerId)}/login/${encodeURIComponent(session.session)}`).catch(() => null)
      if (check?.ok) {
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
  }, [loginSessions, call, load])

  const cancelLogin = useCallback(async (workerId: string) => {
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
  }, [loginSessions, call])

  return {
    loginSessions,
    setLoginSessions,
    startingLoginId,
    startLogin,
    submitCode,
    cancelLogin,
  }
}
