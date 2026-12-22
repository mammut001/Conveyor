import { useCallback } from 'react'

export function useSupervisorApi(token: string) {
  const apiCall = useCallback(async <T,>(path: string, init?: RequestInit): Promise<T> => {
    const res = await fetch(path, {
      ...init,
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${token}`,
        ...(init?.headers || {}),
      },
    })
    const body = await res.json().catch(() => ({}))
    if (!res.ok) {
      const err = new Error(body.error || body.message || `请求失败 (${res.status})`) as Error & { status?: number; code?: string }
      err.status = res.status
      err.code = body.code
      throw err
    }
    return body as T
  }, [token])

  return apiCall
}
