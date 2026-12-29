import { useEffect, useRef, type Dispatch, type RefObject, type SetStateAction } from 'react'

export function isEscapeKey(e: Pick<KeyboardEvent, 'key' | 'code' | 'keyCode'>): boolean {
  return e.key === 'Escape' || e.key === 'Esc' || e.code === 'Escape' || e.keyCode === 27
}

export function useMobileOverlays({
  mobileUiOn,
  anyMobileOverlayOpen,
  overlayStateRef,
  sessionsDrawerRef,
  contextDrawerRef,
  moreSheetRef,
  drawerOpenerRef,
  moreButtonRef,
  moreSheetOpen,
  sessionsDrawerOpen,
  contextDrawerOpen,
  setMoreSheetOpen,
  setSessionsDrawerOpen,
  setContextDrawerOpen,
}: {
  mobileUiOn: boolean
  anyMobileOverlayOpen: boolean
  overlayStateRef: RefObject<{ more: boolean; sessions: boolean; context: boolean }>
  sessionsDrawerRef: RefObject<HTMLElement | null>
  contextDrawerRef: RefObject<HTMLElement | null>
  moreSheetRef: RefObject<HTMLDivElement | null>
  drawerOpenerRef: RefObject<HTMLElement | null>
  moreButtonRef: RefObject<HTMLButtonElement | null>
  moreSheetOpen: boolean
  sessionsDrawerOpen: boolean
  contextDrawerOpen: boolean
  setMoreSheetOpen: Dispatch<SetStateAction<boolean>>
  setSessionsDrawerOpen: Dispatch<SetStateAction<boolean>>
  setContextDrawerOpen: Dispatch<SetStateAction<boolean>>
}) {
  // Close drawers / the More sheet on Escape and on any tap or click outside the
  // open drawer. The listeners are registered once (whenever the mobile UI is on),
  // on `window` in the CAPTURE phase, so they run before any element handler,
  // regardless of focus (a focused textarea cannot swallow Esc) and regardless of
  // which input path produced the tap: pointerdown (mouse, pen, touch and DevTools
  // touch emulation), touchend (touch without pointer events) and click (keyboard /
  // synthetic). After closing on pointerdown, the click that follows it is swallowed
  // so the tap does not also activate whatever was underneath the drawer.
  useEffect(() => {
    if (!mobileUiOn) return
    let swallowClicksUntil = 0
    const anyOpen = () => { const s = overlayStateRef.current; return s.more || s.sessions || s.context }
    const openDrawer = () => {
      const s = overlayStateRef.current
      return s.sessions ? sessionsDrawerRef.current : s.context ? contextDrawerRef.current : null
    }
    // A dialog drawn over the drawer (an enlarged picture) handles its own taps and its own Escape.
    const inDialogAbove = (target: EventTarget | null) => {
      const dialog = target instanceof Element ? target.closest('[aria-modal="true"]') : null
      return dialog !== null && ![sessionsDrawerRef, contextDrawerRef, moreSheetRef].some(ref => ref.current?.contains(dialog))
    }
    const closeAll = () => {
      setMoreSheetOpen(false)
      setSessionsDrawerOpen(false)
      setContextDrawerOpen(false)
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (!anyOpen() || !isEscapeKey(e) || inDialogAbove(e.target)) return
      e.preventDefault()
      e.stopPropagation()
      closeAll()
    }
    const onTap = (e: Event) => {
      if (e.type === 'click' && Date.now() < swallowClicksUntil) {
        swallowClicksUntil = 0
        e.preventDefault()
        e.stopPropagation()
        return
      }
      const drawer = openDrawer()
      if (!drawer) return // the More sheet handles its own overlay click
      const target = e.target as Node | null
      if (!target || drawer.contains(target) || inDialogAbove(target)) return
      if (e.cancelable) e.preventDefault()
      e.stopPropagation()
      if (e.type !== 'click') swallowClicksUntil = Date.now() + 800
      closeAll()
    }
    const tapEvents = ['pointerdown', 'touchend', 'click'] as const
    window.addEventListener('keydown', onKeyDown, true)
    tapEvents.forEach(type => window.addEventListener(type, onTap, { capture: true, passive: false }))
    return () => {
      window.removeEventListener('keydown', onKeyDown, true)
      tapEvents.forEach(type => window.removeEventListener(type, onTap, { capture: true }))
    }
  }, [mobileUiOn])

  // While a drawer or the sheet is open, pin the page zoom to 1: fixed overlays are
  // laid out against the layout viewport, so a pinch-zoomed / panned visual viewport
  // (e.g. DevTools device mode after a Shift-drag or trackpad pinch) can hide the
  // backdrop strip and part of the drawer off-screen. Clamping maximum-scale resets the
  // zoom; the original viewport (user zoom allowed) is restored on close.
  useEffect(() => {
    if (!mobileUiOn || !anyMobileOverlayOpen) return
    const meta = document.querySelector('meta[name="viewport"]')
    if (!meta) return
    const previous = meta.getAttribute('content') || 'width=device-width, initial-scale=1.0'
    meta.setAttribute('content', 'width=device-width, initial-scale=1.0, maximum-scale=1.0')
    return () => meta.setAttribute('content', previous)
  }, [mobileUiOn, anyMobileOverlayOpen])

  // Move focus into an opened drawer so keyboard users (and Esc) target the page;
  // when it closes, hand focus back to the button that opened it (or the More button)
  // instead of the hidden drawer (which may already have dropped focus to <body>).
  const drawerWasOpenRef = useRef(false)
  useEffect(() => {
    const drawer = sessionsDrawerOpen ? sessionsDrawerRef.current : contextDrawerOpen ? contextDrawerRef.current : null
    if (drawer) {
      drawerWasOpenRef.current = true
      drawer.focus({ preventScroll: true })
      return
    }
    if (!drawerWasOpenRef.current) return
    drawerWasOpenRef.current = false
    const active = document.activeElement
    if (!active || active === document.body || sessionsDrawerRef.current?.contains(active) || contextDrawerRef.current?.contains(active)) {
      const opener = drawerOpenerRef.current
      ;(opener?.isConnected ? opener : moreButtonRef.current)?.focus({ preventScroll: true })
    }
  }, [sessionsDrawerOpen, contextDrawerOpen])

  // The More sheet takes focus when it opens and gives it back to the More button.
  const moreSheetWasOpenRef = useRef(false)
  useEffect(() => {
    if (moreSheetOpen) {
      moreSheetWasOpenRef.current = true
      moreSheetRef.current?.focus({ preventScroll: true })
      return
    }
    if (!moreSheetWasOpenRef.current) return
    moreSheetWasOpenRef.current = false
    if (!document.activeElement || document.activeElement === document.body) moreButtonRef.current?.focus({ preventScroll: true })
  }, [moreSheetOpen])
}
