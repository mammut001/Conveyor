import type { PendingDispatch } from './types'

const CONTEXT_STORAGE_KEY = 'conveyor-supervisor-context-v1'
const PENDING_DISPATCH_PREFIX = 'conveyor-supervisor-pending-dispatch:v1:'
/** N20: the one-paragraph 项目 intro stays closed once the owner has read it. */
export const PROJECT_INTRO_DISMISSED_KEY = 'conveyor-supervisor-intro-dismissed'

export function generateRequestId(): string {
  const bytes = new Uint8Array(16)
  window.crypto.getRandomValues(bytes)
  return Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('')
}

export function computeFingerprint(value: unknown): string {
  const text = JSON.stringify(value)
  let hash = 2166136261
  for (let i = 0; i < text.length; i += 1) {
    hash = Math.imul(hash ^ text.charCodeAt(i), 16777619)
  }
  return `${text.length}:${(hash >>> 0).toString(16)}`
}

export function loadPendingDispatch(contextKey: string): PendingDispatch | null {
  try {
    const raw = window.sessionStorage.getItem(`${PENDING_DISPATCH_PREFIX}${contextKey}`)
    return raw ? (JSON.parse(raw) as PendingDispatch) : null
  } catch {
    return null
  }
}

export function savePendingDispatch(contextKey: string, pending: PendingDispatch | null): void {
  try {
    const key = `${PENDING_DISPATCH_PREFIX}${contextKey}`
    if (!pending) window.sessionStorage.removeItem(key)
    else window.sessionStorage.setItem(key, JSON.stringify(pending))
  } catch {
    // Ignore storage quota / privacy errors; in-memory ref still protects retry.
  }
}

export function loadSavedContext(): { repoId: string; worktreeId: string } {
  try {
    const raw = window.localStorage.getItem(CONTEXT_STORAGE_KEY)
    if (!raw) return { repoId: '', worktreeId: '' }
    const parsed = JSON.parse(raw) as { repoId?: string; worktreeId?: string }
    return { repoId: parsed.repoId || '', worktreeId: parsed.worktreeId || '' }
  } catch {
    return { repoId: '', worktreeId: '' }
  }
}

export function saveContext(repoId: string, worktreeId: string): void {
  try {
    if (!repoId && !worktreeId) window.localStorage.removeItem(CONTEXT_STORAGE_KEY)
    else window.localStorage.setItem(CONTEXT_STORAGE_KEY, JSON.stringify({ repoId, worktreeId }))
  } catch {
    // Ignore storage errors
  }
}
