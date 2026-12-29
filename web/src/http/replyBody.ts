/**
 * The JSON body of a reply.
 *
 * A read that says 200 but brings no JSON has failed: the reply was cut off (signal lost, server
 * restarting) or a proxy answered with its own page. Taken as {}, it crashed the page that drew it.
 *
 * Otherwise an unreadable body gives {}. The caller of a failed request looks at the status, and a
 * write that was answered with 200 did happen, so it must not be reported as failed and sent again.
 */
export async function replyBody(response: Response, method = 'GET'): Promise<any> {
  try {
    return await response.json()
  } catch (reason) {
    if (!response.ok || method.toUpperCase() !== 'GET') return {}
    if (reason instanceof Error && reason.name === 'AbortError') throw reason
    throw new Error('服务器的回复没有传完，请稍后重试。')
  }
}
