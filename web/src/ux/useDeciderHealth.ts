import { useEffect, useState } from 'react'

export function useDeciderHealth({
  authenticated,
  token,
  settingsOpen,
}: {
  authenticated: boolean
  token: string
  settingsOpen: boolean
}) {
  // 理解指令 health for the top status: a rejected key is shown once there (amber, with a fix
  // button) instead of as a line under every chat reply.
  const [deciderIssue, setDeciderIssue] = useState('')
  useEffect(() => {
    if (!authenticated || settingsOpen) return
    let active = true
    const load = () => {
      void fetch('/api/config/intent-decider', { headers: { Authorization: 'Bearer ' + token }, cache: 'no-store' })
        .then(res => res.ok ? res.json().catch(() => null) : null)
        .then((data: { provider?: string; health?: { unhealthy?: boolean; last_error_kind?: string | null; consecutive_failures?: number } } | null) => {
          if (!active) return
          const health = data?.health
          const off = !data || data.provider === 'off'
          const broken = !off && Boolean(health && (health.unhealthy || health.last_error_kind === 'auth' || Number(health.consecutive_failures || 0) >= 3))
          setDeciderIssue(broken ? '理解指令用不了' : '')
        })
        .catch(() => { /* the status stays as it was */ })
    }
    load()
    const timer = window.setInterval(load, 120_000)
    return () => { active = false; window.clearInterval(timer) }
  }, [authenticated, token, settingsOpen])
  return deciderIssue
}
