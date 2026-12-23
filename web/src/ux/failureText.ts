export function isTokenRejected(message: string) {
  return /^(?:(?:Type)?Error:\s*)?token rejected$/i.test(message.trim())
}

/** A failed request → one short Chinese sentence, plus a muted technical detail when it helps. */
export function describeFailure(message: string, fallback: string): { text: string; detail?: string } {
  const raw = message.trim().replace(/^(?:Type)?Error:\s*/, '')
  if (/failed to fetch|networkerror|load failed|network request failed/i.test(raw)) return { text: '连不上服务器，请检查网络后重试。' }
  if (isTokenRejected(raw)) return { text: '访问令牌不正确，请检查后重试。' }
  const status = raw.match(/^request failed \((\d{3})\)$/i)
  if (status) return { text: Number(status[1]) >= 500 ? '服务器暂时出了问题，请稍后再试。' : fallback, detail: `HTTP ${status[1]}` }
  if (/internal error/i.test(raw)) return { text: '服务器暂时出了问题，请稍后再试。', detail: raw }
  return { text: fallback, detail: raw || undefined }
}
