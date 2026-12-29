/**
 * The JSON body of a reply that says 200.
 *
 * A read that brings no JSON has failed: the reply was cut off (signal lost, server restarting) or
 * a proxy answered with its own page. Taken as {}, it crashed the page that drew it.
 *
 * A change was made all the same, so it must not be reported as failed and sent again. Its caller
 * gets null: the change went through, but what the server said about it is lost.
 */
export async function replyBody(response: Response, method = 'GET'): Promise<any> {
  try {
    return await response.json()
  } catch (reason) {
    if (method.toUpperCase() !== 'GET') return null
    if (reason instanceof Error && reason.name === 'AbortError') throw reason
    throw new Error('服务器的回复没有传完，请稍后重试。')
  }
}
