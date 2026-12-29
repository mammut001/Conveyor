/**
 * The console's one way to the server. A page says what it wants and what to show when that
 * fails; the access token, JSON and the server's error format are known only in this folder.
 */
import { replyBody } from './replyBody'

export type SendOptions = RequestInit & {
  /** Sent as the JSON body. Makes the request a POST unless `method` says otherwise. */
  json?: unknown
}

/** Send one request. For callers that look at the status themselves; `request` covers the usual case. */
export async function send(token: string, path: string, { json, ...init }: SendOptions = {}): Promise<Response> {
  const headers = new Headers(init.headers)
  headers.set('Authorization', `Bearer ${token}`)
  if (json === undefined) return fetch(path, { ...init, headers })
  headers.set('Content-Type', 'application/json')
  return fetch(path, { ...init, headers, method: init.method || 'POST', body: JSON.stringify(json) })
}

/** What a failed reply says about itself. `text` is the server's own sentence, or empty. */
export type ReplyProblem = { text: string; code: string; status: number }

export async function replyProblem(response: Response): Promise<ReplyProblem> {
  return { ...problemIn(await response.json().catch(() => null)), status: response.status }
}

/** The same from a body that was already read, for a caller that needs more of it. */
export function problemIn(body: unknown): Omit<ReplyProblem, 'status'> {
  const { error, message, code } = (body ?? {}) as Record<string, unknown>
  const words = (value: unknown) => typeof value === 'string' ? value : ''
  return { text: words(error) || words(message), code: words(code) }
}

/** The server's own sentence about a failed reply, or "HTTP 500" when it gave none. */
export async function errorText(response: Response): Promise<string> {
  const { text, status } = await replyProblem(response)
  return text || `HTTP ${status}`
}

/** A request the server answered with an error. */
export class RequestError extends Error {
  status: number
  code: string
  constructor(message: string, status: number, code = '') {
    super(message)
    this.name = 'RequestError'
    this.status = status
    this.code = code
  }
}

/** The error to throw for a failed reply. `fallback` words it when the server gave no sentence of its own. */
export async function requestError(response: Response, fallback = (status: number) => `HTTP ${status}`): Promise<RequestError> {
  const { text, code, status } = await replyProblem(response)
  return new RequestError(text || fallback(status), status, code)
}

export type RequestOptions = SendOptions & { fallback?: (status: number) => string }
/** Without a body and a method, a request only reads. */
type ReadOptions = RequestOptions & { json?: undefined; body?: undefined; method?: undefined }

/**
 * Send a request and return the JSON it is answered with. An error status throws a `RequestError`.
 *
 * A change can also return null: it was made, but the reply was cut off on the way. Whoever needs
 * the reply then reads the new state again.
 */
export function request<T>(token: string, path: string, options?: ReadOptions): Promise<T>
export function request<T>(token: string, path: string, options: RequestOptions): Promise<T | null>
export async function request<T>(token: string, path: string, { fallback, ...options }: RequestOptions = {}): Promise<T | null> {
  const response = await send(token, path, options)
  if (!response.ok) throw await requestError(response, fallback)
  return await replyBody(response, options.method || (options.json === undefined ? 'GET' : 'POST')) as T | null
}

/** `request` with the token already in it: what a page hands to its parts. */
export interface ApiCall {
  <T>(path: string, options?: ReadOptions): Promise<T>
  <T>(path: string, options: RequestOptions): Promise<T | null>
}

/** The `ApiCall` of one page. `fallback` words an error for which the server gave no sentence of its own. */
export function apiFor(token: string, fallback?: (status: number) => string): ApiCall {
  return <T>(path: string, options?: RequestOptions) => request<T>(token, path, { fallback, ...options }) as Promise<T>
}
