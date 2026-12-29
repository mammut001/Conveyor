import { useEffect, useId, useRef, type KeyboardEvent as ReactKeyboardEvent, type ReactNode, type RefObject } from 'react'
import { createPortal } from 'react-dom'

const FOCUSABLE = 'button:not([disabled]), [href], input, select, textarea, [tabindex]:not([tabindex="-1"])'

/**
 * An enlarged picture over the whole console.
 *
 * It is drawn on the page itself, not in the side panel it was opened from: that panel goes away when a
 * phone is held sideways. Whoever controls the screen in the picture keeps the Agent paused, so an open
 * picture has to stay in sight.
 */
export function ScreenViewer({ className = '', eyebrow, title, detail, actions, closeLabel, footer, locked = false, openerRef, onClose, children }: {
  className?: string
  eyebrow: string
  title: string
  detail: string
  actions?: ReactNode
  closeLabel: string
  footer: ReactNode
  /** While the operator controls the screen, Escape belongs to the host and a click beside the picture ends nothing. */
  locked?: boolean
  openerRef: RefObject<HTMLElement | null>
  onClose: () => void
  children: ReactNode
}) {
  const titleId = useId()
  const closeRef = useRef<HTMLButtonElement>(null)
  // The listeners stay the same for as long as the picture is open. One that is replaced while the
  // console follows Back to another page misses that very event.
  const onCloseRef = useRef(onClose)
  onCloseRef.current = onClose

  useEffect(() => {
    closeRef.current?.focus()
    return () => openerRef.current?.focus()
  }, [openerRef])

  // Back and Forward go to another page. The picture does not come along.
  useEffect(() => {
    const onLeave = () => onCloseRef.current()
    window.addEventListener('popstate', onLeave)
    return () => window.removeEventListener('popstate', onLeave)
  }, [])

  useEffect(() => {
    if (locked) return
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') onCloseRef.current() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [locked])

  const keepFocusInside = (event: ReactKeyboardEvent<HTMLElement>) => {
    if (event.key !== 'Tab' || event.defaultPrevented) return
    const controls = event.currentTarget.querySelectorAll<HTMLElement>(FOCUSABLE)
    const [first, last] = [controls[0], controls[controls.length - 1]]
    if (document.activeElement !== (event.shiftKey ? first : last)) return
    event.preventDefault()
    ;(event.shiftKey ? last : first).focus()
  }

  return createPortal(
    <div className="screen-viewer-backdrop" role="presentation" onMouseDown={event => { if (event.target === event.currentTarget && !locked) onClose() }}>
      <section className={`screen-viewer ${className}`} role="dialog" aria-modal="true" aria-labelledby={titleId} onKeyDown={keepFocusInside}>
        <header className="screen-viewer-header">
          <div><p className="eyebrow">{eyebrow}</p><h2 id={titleId}>{title}</h2><p>{detail}</p></div>
          <div className="screen-viewer-actions">
            {actions}
            <button ref={closeRef} type="button" className="close-button" onClick={onClose} aria-label={closeLabel}>×</button>
          </div>
        </header>
        <div className="screen-viewer-image-frame">{children}</div>
        <footer className="screen-viewer-footer">{footer}</footer>
      </section>
    </div>,
    document.body,
  )
}
