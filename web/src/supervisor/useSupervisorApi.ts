import { useCallback } from 'react'
import { request, type ApiCall, type RequestOptions } from '../http/request'

export function useSupervisorApi(token: string): ApiCall {
  return useCallback(<T,>(path: string, options?: RequestOptions) => request<T>(token, path, {
    fallback: status => `请求失败 (${status})`,
    ...options,
  }), [token])
}
