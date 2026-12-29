import { useEffect, type Dispatch, type RefObject, type SetStateAction } from 'react'
import { findVisibleComposer, isTypingTarget, type ShellView } from './shellNav'
import { isEscapeKey } from './useMobileOverlays'

export function useShellKeyboard({
  authenticated,
  shortcutViewsRef,
  setView,
  navMenuOpen,
  setNavMenuOpen,
  navMoreRef,
}: {
  authenticated: boolean
  shortcutViewsRef: RefObject<ShellView[]>
  setView: Dispatch<SetStateAction<ShellView>>
  navMenuOpen: boolean
  setNavMenuOpen: Dispatch<SetStateAction<boolean>>
  navMoreRef: RefObject<HTMLDivElement | null>
}) {
  // Keyboard: Alt+1…9 switch views, "/" focuses the message box of the view on screen.
  useEffect(() => {
    if (!authenticated) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.isComposing || event.keyCode === 229) return
      const modalOpen = Boolean(document.querySelector('[aria-modal="true"]'))
      if (event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && /^Digit[1-9]$/.test(event.code)) {
        const target = shortcutViewsRef.current[Number(event.code.slice(5)) - 1]
        if (!target || modalOpen) return
        event.preventDefault()
        setView(target)
        return
      }
      if (event.key === '/' && !event.altKey && !event.ctrlKey && !event.metaKey) {
        if (modalOpen || isTypingTarget(event.target)) return
        const box = findVisibleComposer()
        if (!box) return
        event.preventDefault()
        box.focus()
        box.setSelectionRange(box.value.length, box.value.length)
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [authenticated])

  // The desktop "更多" menu closes on Esc and on any click outside it.
  useEffect(() => {
    if (!navMenuOpen) return
    const onPointerDown = (event: PointerEvent) => {
      if (!navMoreRef.current?.contains(event.target as Node)) setNavMenuOpen(false)
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (!isEscapeKey(event)) return
      event.preventDefault()
      setNavMenuOpen(false)
      navMoreRef.current?.querySelector<HTMLButtonElement>('button')?.focus()
    }
    document.addEventListener('pointerdown', onPointerDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('pointerdown', onPointerDown)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [navMenuOpen])
}
