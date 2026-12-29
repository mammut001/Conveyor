import { replyBody } from './replyBody'

/** Per-token conditional GET reader: keeps each parsed value alongside its ETag. */
export class HttpStatusError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

export type ConditionalReader = {
  read: <T>(token: string, path: string, parse: (data: unknown) => T) => Promise<T>
}

export function createConditionalReader(): ConditionalReader {
  const entries = new Map<string, { etag: string; value: unknown }>()

  const read = async <T>(token: string, path: string, parse: (data: unknown) => T): Promise<T> => {
    // Snapshot before awaiting so a 304 returns the body for the ETag it sent,
    // even if an overlapping poll overwrote the entry while this request was in flight.
    const cached = entries.get(path)
    const send = (etag?: string) => fetch(path, {
      cache: 'no-store',
      headers: {
        Authorization: `Bearer ${token}`,
        ...(etag ? { 'If-None-Match': etag } : {}),
      },
    })
    let res = await send(cached?.etag)
    if (res.status === 304) {
      if (cached) return cached.value as T
      res = await send()
    }
    if (!res.ok) {
      if (res.status === 404 || res.status === 409) entries.delete(path)
      const body = await res.json().catch(() => null) as { error?: unknown } | null
      const raw = typeof body?.error === 'string' && body.error ? body.error : `HTTP ${res.status}`
      throw new HttpStatusError(res.status, raw)
    }
    const value = parse(await replyBody(res))
    if (res.status === 200) {
      const etag = res.headers.get('ETag')
      if (etag) entries.set(path, { etag, value })
      else entries.delete(path)
    }
    return value
  }

  return { read }
}
