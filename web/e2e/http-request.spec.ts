import { expect, test } from '@playwright/test'
import { createConditionalReader, createEtagCache } from '../src/http/conditionalGet'
import { apiFor, errorText, request, RequestError, send } from '../src/http/request'
import { dropToken, forgetToken, rememberedToken, savedToken, saveToken } from '../src/http/token'

// web/src/http is the console's only way to the server. These tests call its functions directly,
// with stand-ins for fetch and for the browser's storage; no page is opened.

type Sent = { path: string; init: RequestInit; headers: Record<string, string> }

let sent: Sent[] = []
const originals = (['fetch', 'localStorage', 'sessionStorage'] as const)
  .map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)] as const)

test.afterEach(() => {
  for (const [name, original] of originals) {
    if (original) Object.defineProperty(globalThis, name, original)
    else delete (globalThis as Record<string, unknown>)[name]
  }
})

function replace(name: string, value: unknown) {
  Object.defineProperty(globalThis, name, { configurable: true, writable: true, value })
}

/** The server gives these replies, one per request. */
function answers(...replies: Response[]) {
  sent = []
  replace('fetch', async (path: string, init: RequestInit) => {
    sent.push({ path, init, headers: Object.fromEntries(new Headers(init.headers)) })
    const reply = replies.shift()
    if (!reply) throw new Error(`one request too many: ${path}`)
    return reply
  })
}

const json = (body: unknown, init?: ResponseInit) => new Response(JSON.stringify(body), init)
const problem = (promise: Promise<unknown>) => promise.then(
  value => { throw new Error(`expected a failure, got ${JSON.stringify(value)}`) },
  (reason: RequestError) => reason,
)

test.describe('one request', () => {
  test('JSON makes it a POST with the token, the type and the caller\'s own headers', async () => {
    answers(json({}))
    await send('secret-1', '/api/x', { json: { a: 1 }, headers: { 'X-Requested-With': 'XMLHttpRequest' }, keepalive: true, cache: 'no-store' })
    expect(sent[0].path).toBe('/api/x')
    expect(sent[0].init).toMatchObject({ method: 'POST', body: '{"a":1}', keepalive: true, cache: 'no-store' })
    expect(sent[0].headers).toEqual({
      authorization: 'Bearer secret-1', 'content-type': 'application/json', 'x-requested-with': 'XMLHttpRequest',
    })
  })

  test('a method given next to the JSON is kept, and so is a JSON body that is empty', async () => {
    answers(json({}), json({}), json({}))
    await send('t', '/api/x', { method: 'PUT', json: { on: false } })
    await send('t', '/api/x', { method: 'DELETE', json: {} })
    await send('t', '/api/x', { json: null })
    expect(sent.map(({ init }) => [init.method, init.body])).toEqual([['PUT', '{"on":false}'], ['DELETE', '{}'], ['POST', 'null']])
  })

  test('a read has no body and no content type', async () => {
    answers(json({}))
    await send('t', '/api/x')
    expect(sent[0].init.method).toBeUndefined()
    expect(sent[0].init.body).toBeUndefined()
    expect(sent[0].headers).toEqual({ authorization: 'Bearer t' })
  })

  test('a token that no header can carry is a failed request, not a crash', async () => {
    answers()
    const failed = send('令牌', '/api/x')
    expect((await problem(failed)).name).toBe('TypeError')
    expect(sent).toHaveLength(0)
  })

  test('a recording keeps its own content type', async () => {
    answers(json({}))
    const recording = new Blob(['sound'], { type: 'audio/webm' })
    await send('t', '/api/chat/voice', { method: 'POST', headers: { 'Content-Type': recording.type }, body: recording })
    expect(sent[0].init.body).toBe(recording)
    expect(sent[0].headers['content-type']).toBe('audio/webm')
  })
})

test.describe('what comes back', () => {
  test('the JSON of a good reply', async () => {
    answers(json({ items: [1, 2] }))
    expect(await request('t', '/api/x')).toEqual({ items: [1, 2] })
  })

  test('the server\'s own sentence, code and status when it refuses', async () => {
    answers(json({ error: '名字已经有了', message: 'Conflict', code: 'duplicate' }, { status: 409 }), json({ message: 'busy' }, { status: 503 }))
    const refused = await problem(request('t', '/api/x', { json: {} }))
    expect(refused).toBeInstanceOf(RequestError)
    expect([refused.message, refused.code, refused.status]).toEqual(['名字已经有了', 'duplicate', 409])
    expect((await problem(request('t', '/api/x'))).message).toBe('busy')
  })

  for (const [name, body] of [
    ['a page of a proxy', '<html>Bad gateway</html>'], ['no body', ''], ['null', 'null'], ['an empty sentence', '{"error":""}'],
    ['an object instead of a sentence', '{"error":{"text":"x"}}'],
  ]) {
    test(`the status, or the caller's own words, when an error brings ${name}`, async () => {
      answers(new Response(body, { status: 502 }), new Response(body, { status: 502 }), new Response(body, { status: 502 }))
      expect((await problem(request('t', '/api/x'))).message).toBe('HTTP 502')
      expect((await problem(request('t', '/api/x', { fallback: status => `请求失败 (${status})` }))).message).toBe('请求失败 (502)')
      expect(await errorText(await send('t', '/api/x'))).toBe('HTTP 502')
    })
  }

  test('a read that was cut off has failed; a change was still made, so its caller gets null', async () => {
    answers(new Response('{"items":[1,'), new Response('{"ok":tr'), new Response(null, { status: 204 }))
    await expect(request('t', '/api/x')).rejects.toThrow('没有传完')
    expect(await request('t', '/api/x', { json: {} })).toBeNull()
    expect(await request('t', '/api/x', { method: 'DELETE' })).toBeNull()
  })

  test('a page\'s own way to the server brings the token and the page\'s words for an error', async () => {
    const api = apiFor('secret-2', status => `没有成功 (${status})`)
    answers(json({ ok: true }), new Response('', { status: 500 }), new Response('', { status: 500 }))
    expect(await api('/api/x', { json: { a: 1 } })).toEqual({ ok: true })
    expect(sent[0].headers.authorization).toBe('Bearer secret-2')
    expect((await problem(api('/api/x'))).message).toBe('没有成功 (500)')
    expect((await problem(api('/api/x', { fallback: () => '这一次没有成功' }))).message).toBe('这一次没有成功')
  })
})

test.describe('lists that have not changed', () => {
  const list = (body: unknown, etag?: string) => json(body, etag ? { headers: { ETag: etag } } : undefined)
  const unchanged = () => new Response(null, { status: 304 })
  const asked = () => sent.map(({ headers }) => headers['if-none-match'] || '')
  const read = (cache: ReturnType<typeof createEtagCache>, path = '/api/jobs') => cache.read(
    path, headers => send('t', path, { headers }), response => readJson(response),
  )
  async function readJson(response: Response): Promise<unknown> {
    if (!response.ok) throw new Error(`HTTP ${response.status}`)
    return response.json()
  }

  test('give back the same object, so nothing is drawn again', async () => {
    answers(list([1], 'v1'), unchanged(), list([1, 2], 'v2'), unchanged())
    const cache = createEtagCache()
    const first = await read(cache)
    expect(await read(cache)).toBe(first)
    const second = await read(cache)
    expect(second).toEqual([1, 2])
    expect(await read(cache)).toBe(second)
    expect(asked()).toEqual(['', 'v1', 'v1', 'v2'])
  })

  test('a 304 stands for the version that was asked about, not for one that arrived meanwhile', async () => {
    const cache = createEtagCache()
    answers(list(['old'], 'v1'))
    await read(cache)
    let answerSlow = (_: Response) => {}
    const slow = cache.read('/api/jobs', headers => {
      expect(headers).toEqual({ 'If-None-Match': 'v1' })
      return new Promise<Response>(resolve => { answerSlow = resolve })
    }, readJson)
    answers(list(['new'], 'v2'))
    expect(await read(cache)).toEqual(['new'])
    answerSlow(unchanged())
    expect(await slow).toEqual(['old'])
  })

  test('a 304 nobody asked for is asked again in full', async () => {
    answers(unchanged(), list([1], 'v1'))
    expect(await read(createEtagCache())).toEqual([1])
    expect(asked()).toEqual(['', ''])
  })

  test('are read in full again after a reply without a version, or after the cache was cleared', async () => {
    const cache = createEtagCache()
    answers(list([1], 'v1'), list([2]), list([3], 'v3'), list([4], 'v4'))
    for (let i = 0; i < 3; i += 1) await read(cache)
    cache.clear()
    await read(cache)
    expect(asked()).toEqual(['', 'v1', '', ''])
  })

  test('are remembered per address, and an error does not forget them', async () => {
    const cache = createEtagCache()
    answers(list([1], 'v1'), list([2], 'w1'), new Response('', { status: 500 }), unchanged())
    const jobs = await read(cache)
    await read(cache, '/api/agents')
    await expect(read(cache)).rejects.toThrow('HTTP 500')
    expect(await read(cache)).toBe(jobs)
    expect(asked()).toEqual(['', '', 'v1', 'v1'])
  })

  for (const status of [404, 409]) test(`of a feature that was switched off are forgotten (${status})`, async () => {
    const reader = createConditionalReader()
    const shout = (data: unknown) => (data as string[]).map(word => word.toUpperCase())
    answers(list(['a'], 'v1'), unchanged(), json({ error: 'off' }, { status }), list(['b'], 'v2'))
    const first = await reader.read('t', '/api/goals', shout)
    expect(first).toEqual(['A'])
    expect(await reader.read('t', '/api/goals', shout)).toBe(first)
    const off = await problem(reader.read('t', '/api/goals', shout))
    expect([off.message, off.status]).toEqual(['off', status])
    expect(await reader.read('t', '/api/goals', shout)).toEqual(['B'])
    expect(asked()).toEqual(['', 'v1', 'v1', ''])
    expect(sent.every(({ init }) => init.cache === 'no-store')).toBe(true)
  })
})

test.describe('the access token', () => {
  function storage() {
    const values = new Map<string, string>()
    return {
      getItem: (key: string) => values.get(key) ?? null,
      setItem: (key: string, value: string) => { values.set(key, value) },
      removeItem: (key: string) => { values.delete(key) },
    }
  }

  test('is kept for this tab, and for later visits only when asked', () => {
    replace('sessionStorage', storage()); replace('localStorage', storage())
    expect([savedToken(), rememberedToken()]).toEqual(['', ''])
    saveToken('one', true)
    expect([savedToken(), rememberedToken()]).toEqual(['one', 'one'])
    replace('sessionStorage', storage()) // a new tab
    expect(savedToken()).toBe('one')
    saveToken('two', false)
    expect([savedToken(), rememberedToken()]).toEqual(['two', ''])
  })

  test('can be forgotten without locking this tab, and is gone everywhere once it is locked', () => {
    replace('sessionStorage', storage()); replace('localStorage', storage())
    saveToken('one', true)
    forgetToken()
    expect([savedToken(), rememberedToken()]).toEqual(['one', ''])
    saveToken('one', true)
    dropToken()
    expect([savedToken(), rememberedToken()]).toEqual(['', ''])
  })

  test('counts as missing when the browser blocks storage', () => {
    for (const name of ['sessionStorage', 'localStorage']) {
      Object.defineProperty(globalThis, name, { configurable: true, get() { throw new Error('blocked') } })
    }
    expect([savedToken(), rememberedToken()]).toEqual(['', ''])
    expect(() => dropToken()).not.toThrow()
  })
})
