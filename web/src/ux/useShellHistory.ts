import { useEffect, type Dispatch, type RefObject, type SetStateAction } from 'react'
import { VIEW_LABELS, urlForView, viewFromLocation, type ShellView } from './shellNav'

export function useShellHistory({
  authenticated,
  view,
  setView,
  viewRef,
  historyModeRef,
  goalsWaiting,
}: {
  authenticated: boolean
  view: ShellView
  setView: Dispatch<SetStateAction<ShellView>>
  viewRef: RefObject<ShellView>
  historyModeRef: RefObject<'push' | 'replace'>
  goalsWaiting: number
}) {
  // URL ⇄ view: a view change writes #view (a new history entry; redirects replace it),
  // back/forward and edited hashes switch the view. The query string (?agent=, ?approval=) is kept.
  useEffect(() => {
    if (!authenticated) return
    const target = urlForView(view)
    if (`${window.location.pathname}${window.location.search}${window.location.hash}` !== target) {
      if (historyModeRef.current === 'push') window.history.pushState(window.history.state, '', target)
      else window.history.replaceState(window.history.state, '', target)
    }
    historyModeRef.current = 'push'
  }, [authenticated, view])
  // Tab title: the page name, prefixed with 「(N) 」 while N goals wait for the owner's reply.
  useEffect(() => {
    if (!authenticated) { document.title = 'Conveyor 控制台'; return }
    document.title = `${goalsWaiting > 0 ? `(${goalsWaiting}) ` : ''}${VIEW_LABELS[view]} · Conveyor 控制台`
  }, [authenticated, view, goalsWaiting])
  useEffect(() => {
    const followLocation = () => {
      const next = viewFromLocation()
      if (!next || next === viewRef.current) return
      historyModeRef.current = 'replace'
      setView(next)
    }
    window.addEventListener('popstate', followLocation)
    window.addEventListener('hashchange', followLocation)
    return () => {
      window.removeEventListener('popstate', followLocation)
      window.removeEventListener('hashchange', followLocation)
    }
  }, [])
}
