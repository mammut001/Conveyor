import { useMemo } from 'react'
import { apiFor, type ApiCall } from '../http/request'

export function useSupervisorApi(token: string): ApiCall {
  return useMemo(() => apiFor(token, status => `请求失败 (${status})`), [token])
}
