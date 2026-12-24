import { useSyncExternalStore } from 'react'

export type NewConversation = {
  id: number
  agentName: string
  text: string
  send: boolean
  sessionId?: string
  failed?: boolean
  ownerId?: number
  ownerSessionId?: string
}

type PanelBinding = {
  id: number
  sessionId?: string
  isActive: () => boolean
  restore: (text: string) => void
}

const CREATE_TIMEOUT_MS = 20_000
const COMPOSITION_TIMEOUT_MS = 5_000
const TAKE_TIMEOUT_MS = 3_000

let state: NewConversation | null = null
let nextId = 0
let nextPanelId = 0
let timer: number | undefined
let detachTimer: number | undefined
let detachingOwnerId: number | undefined
let composing = false
let compositionWaiters: Array<() => void> = []
const panels: PanelBinding[] = []
const listeners = new Set<() => void>()

export function draftStorageKey(agentSessionId?: string): string {
  return `conveyor-chat-draft:v1:${agentSessionId || 'free-chat'}`
}

function appendDraft(ownerSessionId: string | undefined, text: string): void {
  if (!text) return
  try {
    const key = draftStorageKey(ownerSessionId)
    const cur = sessionStorage.getItem(key) || ''
    sessionStorage.setItem(key, cur ? `${cur}\n${text}` : text)
  } catch { /* Typing still works if browser storage is unavailable. */ }
}

function restoreText(entry: NewConversation): void {
  if (!entry.text) return
  const owner = entry.ownerId === undefined ? undefined : panels.find(panel => panel.id === entry.ownerId)
  if (owner) owner.restore(entry.text)
  else appendDraft(entry.ownerSessionId, entry.text)
}

function emit() {
  for (const listener of listeners) listener()
}

function clearTimer() {
  if (timer !== undefined) {
    window.clearTimeout(timer)
    timer = undefined
  }
}

function clearDetachTimer() {
  if (detachTimer !== undefined) {
    window.clearTimeout(detachTimer)
    detachTimer = undefined
  }
  detachingOwnerId = undefined
}

function flushCompositionWaiters() {
  const waiters = compositionWaiters
  compositionWaiters = []
  for (const waiter of waiters) waiter()
}

function resetState() {
  state = null
  composing = false
  clearTimer()
  clearDetachTimer()
  flushCompositionWaiters()
  emit()
}

function flushDetach() {
  if (detachingOwnerId === undefined) return
  const ownerId = detachingOwnerId
  clearDetachTimer()
  if (!state || state.ownerId !== ownerId || state.sessionId !== undefined || state.failed) return
  appendDraft(state.ownerSessionId, state.text)
  resetState()
}

function fail(id: number, force = false) {
  flushDetach()
  const current = state
  if (!current || current.id !== id || current.failed) return
  if (!force && current.sessionId !== undefined) return
  if (current.ownerId === undefined || !panels.some(panel => panel.id === current.ownerId)) {
    appendDraft(current.ownerSessionId, current.text)
    resetState()
    return
  }
  clearTimer()
  flushCompositionWaiters()
  state = { ...current, failed: true }
  emit()
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

export function nextNewConversationPanelId(): number {
  return ++nextPanelId
}

export function registerNewConversationPanel(
  id: number,
  sessionId: string | undefined,
  isActive: () => boolean,
  restore: (text: string) => void,
): () => void {
  if (detachingOwnerId === id) clearDetachTimer()
  const binding: PanelBinding = { id, sessionId, isActive, restore }
  panels.push(binding)
  return () => {
    const index = panels.indexOf(binding)
    if (index >= 0) panels.splice(index, 1)
    if (state && state.ownerId === id && state.sessionId === undefined && !state.failed) {
      // Delay detach one tick so StrictMode cleanup/remount keeps the binding.
      clearDetachTimer()
      detachingOwnerId = id
      detachTimer = window.setTimeout(flushDetach, 0)
    }
  }
}

export function useNewConversation(): NewConversation | null {
  return useSyncExternalStore(subscribe, () => state, () => null)
}

export function useNewConversationPending(): boolean {
  return useSyncExternalStore(subscribe, () => state !== null, () => false)
}

export function beginNewConversation(agentName: string): number {
  flushDetach()
  if (state) restoreText(state)
  clearTimer()
  clearDetachTimer()
  composing = false
  flushCompositionWaiters()
  let owner: PanelBinding | undefined
  for (let i = panels.length - 1; i >= 0; i--) {
    if (panels[i].isActive()) { owner = panels[i]; break }
  }
  const id = ++nextId
  state = {
    id,
    agentName,
    text: '',
    send: false,
    ownerId: owner?.id,
    ownerSessionId: owner?.sessionId,
  }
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

export async function finishNewConversation(id: number, sessionId: string): Promise<boolean> {
  flushDetach()
  if (!state || state.id !== id || state.failed) return false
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
  flushDetach()
  if (!state || state.id !== id || state.failed) return false
  if (state.ownerId === undefined) {
    resetState()
    return true
  }
  clearTimer()
  state = { ...state, sessionId }
  timer = window.setTimeout(() => { fail(id, true) }, TAKE_TIMEOUT_MS)
  emit()
  return true
}

export function failNewConversation(id: number): void {
  fail(id)
}

export function takeNewConversation(id: number): NewConversation | null {
  if (!state || state.id !== id) return null
  const taken = state
  resetState()
  return taken
}
