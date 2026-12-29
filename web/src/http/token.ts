/** Where the console keeps its access token: one copy for this tab, and one 「记住」 keeps for later visits. */
const KEY = 'conveyor-token'

/** The token 「记住」 stored on this device. */
export function rememberedToken(): string {
  try { return localStorage.getItem(KEY) || '' } catch { return '' }
}

/** The token this tab uses. A new tab has no copy of its own yet and takes the remembered one. */
export function savedToken(): string {
  try { return sessionStorage.getItem(KEY) || rememberedToken() } catch { return rememberedToken() }
}

export function saveToken(token: string, remember: boolean): void {
  sessionStorage.setItem(KEY, token)
  try { if (remember) localStorage.setItem(KEY, token); else localStorage.removeItem(KEY) } catch { /* storage unavailable */ }
}

/** Drop the remembered token. This tab keeps its copy until the console is locked. */
export function forgetToken(): void {
  try { localStorage.removeItem(KEY) } catch { /* storage unavailable */ }
}

/** The console is locked: this tab has no token any more either. */
export function dropToken(): void {
  forgetToken()
  try { sessionStorage.removeItem(KEY) } catch { /* storage unavailable */ }
}
