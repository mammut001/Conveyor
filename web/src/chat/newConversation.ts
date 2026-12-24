import { useSyncExternalStore } from 'react'

export type NewConversation = {
  id: number
  agentName: string
  text: string
  send: boolean
  sessionId?: string
  failed?: boolean
}

const CREATE_TIMEOUT_MS = 20_000
const COMPOSITION_TIMEOUT_MS = 5_000
const TAKE_TIMEOUT_MS = 3_000

let state: NewConversation | null = null
let nextId = 0
let timer: number | undefined
let composing = false
let compositionWaiters: Array<() => void> = []
const listeners = new Set<() => void>()

function emit() {
  for (const listener of listeners) listener()
}

function clearTimer() {
  if (timer !== undefined) {
    window.clearTimeout(timer)
    timer = undefined
  }
}

function flushCompositionWaiters() {
  const waiters = compositionWaiters
  compositionWaiters = []
  for (const waiter of waiters) waiter()
}

function fail(id: number, force = false) {
  if (!state || state.id !== id || state.failed) return
  if (!force && state.sessionId !== undefined) return
  clearTimer()
  state = { ...state, failed: true }
  emit()
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

export function useNewConversation(): NewConversation | null {
  return useSyncExternalStore(subscribe, () => state, () => null)
}

export function beginNewConversation(agentName: string): number {
  clearTimer()
  composing = false
  flushCompositionWaiters()
  const id = ++nextId
  state = { id, agentName, text: '', send: false }
  timer = window.setTimeout(() => { fail(id) }, CREATE_TIMEOUT_MS)
  emit()
  return id
}

export function setNewConversationText(text: string): void {
  if (!state || state.failed) return
  state = { ...state, text, send: false }
  emit()
}

export function queueNewConversationSend(): void {
  if (!state || state.failed) return
  state = { ...state, send: true }
  emit()
}

export function setNewConversationComposing(on: boolean): void {
  composing = on
  if (!on) flushCompositionWaiters()
}

export async function finishNewConversation(id: number, sessionId: string): Promise<void> {
  if (!state || state.id !== id || state.failed) return
  if (composing) {
    await new Promise<void>(resolve => {
      let settled = false
      const done = () => {
        if (settled) return
        settled = true
        window.clearTimeout(limit)
        // Wait one macrotask so the final composition input event commits first.
        window.setTimeout(resolve, 0)
      }
      const limit = window.setTimeout(done, COMPOSITION_TIMEOUT_MS)
      compositionWaiters.push(done)
    })
  }
  if (!state || state.id !== id || state.failed) return
  clearTimer()
  state = { ...state, sessionId }
  timer = window.setTimeout(() => { fail(id, true) }, TAKE_TIMEOUT_MS)
  emit()
}

export function failNewConversation(id: number): void {
  fail(id)
}

export function takeNewConversation(id: number): NewConversation | null {
  if (!state || state.id !== id) return null
  const taken = state
  state = null
  composing = false
  clearTimer()
  flushCompositionWaiters()
  emit()
  return taken
}
