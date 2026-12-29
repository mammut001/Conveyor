import { requestError, send } from './request'
import { replyBody } from './replyBody'

/**
 * Polls whose answer has not changed. The server then says 304 without a body, and the value read
 * before is returned as the same object, so React can skip drawing it again.
 */
export function createEtagCache() {
  const entries = new Map<string, { etag: string; value: unknown }>()
  return {
    clear: () => entries.clear(),
    forget: (path: string) => { entries.delete(path) },
    /** `ask` sends the request with the headers it is given; `parse` throws when the answer is an error. */
    async read<T>(
      path: string, ask: (headers: Record<string, string>) => Promise<Response>, parse: (response: Response) => Promise<T>,
    ): Promise<T> {
      // Read the entry once: a 304 means the value its ETag was sent for, not whatever an
      // overlapping poll stored while this request was in flight.
      const known = entries.get(path)
      let response = await ask(known ? { 'If-None-Match': known.etag } : {})
      if (response.status === 304) {
        if (known) return known.value as T
        response = await ask({})
      }
      const value = await parse(response)
      const etag = response.headers.get('ETag')
      if (etag) entries.set(path, { etag, value })
      else entries.delete(path)
      return value
    },
  }
}

/** Reads lists with one ETag cache of its own. An error status throws a `RequestError`. */
export function createConditionalReader() {
  const cache = createEtagCache()
  return {
    read: <T>(token: string, path: string, parse: (data: unknown) => T): Promise<T> => cache.read(
      path,
      headers => send(token, path, { cache: 'no-store', headers }),
      async response => {
        if (response.ok) return parse(await replyBody(response))
        if (response.status === 404 || response.status === 409) cache.forget(path)
        throw await requestError(response)
      },
    ),
  }
}
