import { useEffect, useRef, useState } from 'react'
import type { Dispatch, DragEvent as ReactDragEvent, PointerEvent as ReactPointerEvent, RefObject, SetStateAction } from 'react'
import { findScroller } from './format'
import type { Worker } from './types'

export function useWorkerDrag({
  workersRef,
  setWorkers,
  setOrderDirty,
}: {
  workersRef: RefObject<Worker[]>
  setWorkers: Dispatch<SetStateAction<Worker[]>>
  setOrderDirty: (value: boolean) => void
}) {
  const [dragId, setDragId] = useState<string | null>(null)
  const [dropIndex, setDropIndex] = useState<number | null>(null)
  const [dragDy, setDragDy] = useState(0)

  const dragRef = useRef<string | null>(null)
  const dragStartYRef = useRef(0)
  const dragMovedRef = useRef(false)
  const lastYRef = useRef(0)
  const scrollerRef = useRef<HTMLElement | null>(null)
  const rafRef = useRef(0)
  const windowDragCleanupRef = useRef<(() => void) | null>(null)
  const cardRefs = useRef(new Map<string, HTMLLIElement>())

  /** Move worker `id` so it lands before the slot `insertAt` (0..n) of the current list. */
  function reorderTo(id: string, insertAt: number) {
    const list = workersRef.current
    const from = list.findIndex(w => w.id === id)
    if (from < 0) return
    const to = insertAt > from ? insertAt - 1 : insertAt
    if (to === from) return
    const next = [...list]
    const [moved] = next.splice(from, 1)
    next.splice(to, 0, moved)
    setWorkers(next)
    setOrderDirty(true)
  }

  function slotFromY(y: number): number {
    const list = workersRef.current
    for (let i = 0; i < list.length; i++) {
      const el = cardRefs.current.get(list[i].id)
      if (!el) continue
      const rect = el.getBoundingClientRect()
      const top = list[i].id === dragRef.current ? rect.top - dragDyRef.current : rect.top
      if (y < top + rect.height / 2) return i
    }
    return list.length
  }
  const dragDyRef = useRef(0)

  function autoScrollTick() {
    if (!dragRef.current) return
    if (dragMovedRef.current) {
      const y = lastYRef.current
      const scroller = scrollerRef.current
      const top = scroller ? scroller.getBoundingClientRect().top : 0
      const bottom = scroller ? scroller.getBoundingClientRect().bottom : window.innerHeight
      const edge = 72
      let delta = 0
      if (y < top + edge) delta = -Math.ceil(((top + edge - y) / edge) * 18)
      else if (y > bottom - edge) delta = Math.ceil(((y - (bottom - edge)) / edge) * 18)
      if (delta) {
        if (scroller) scroller.scrollTop += delta
        else window.scrollBy(0, delta)
      }
    }
    rafRef.current = requestAnimationFrame(autoScrollTick)
  }

  function beginDrag(id: string, startY: number) {
    dragRef.current = id
    dragStartYRef.current = startY
    dragMovedRef.current = false
    lastYRef.current = startY
    scrollerRef.current = findScroller(cardRefs.current.get(id) || null)
    setDragId(id)
    windowDragCleanupRef.current?.()
    // Keep HTML5 drops working even if the target top card is clipped above <ul> / behind the topbar.
    const onWindowDragOver = (ev: DragEvent) => {
      if (!dragRef.current) return
      ev.preventDefault()
      if (ev.dataTransfer) ev.dataTransfer.dropEffect = 'move'
      if (Math.abs(ev.clientY - dragStartYRef.current) > 4) dragMovedRef.current = true
      lastYRef.current = ev.clientY
      setDropIndex(slotFromY(ev.clientY))
    }
    const onWindowDrop = (ev: DragEvent) => {
      const current = dragRef.current
      if (!current) return
      ev.preventDefault()
      reorderTo(current, slotFromY(ev.clientY))
      endDrag()
    }
    window.addEventListener('dragover', onWindowDragOver)
    window.addEventListener('drop', onWindowDrop)
    windowDragCleanupRef.current = () => {
      window.removeEventListener('dragover', onWindowDragOver)
      window.removeEventListener('drop', onWindowDrop)
    }
    cancelAnimationFrame(rafRef.current)
    rafRef.current = requestAnimationFrame(autoScrollTick)
  }

  function endDrag() {
    dragRef.current = null
    dragDyRef.current = 0
    dragMovedRef.current = false
    windowDragCleanupRef.current?.()
    windowDragCleanupRef.current = null
    cancelAnimationFrame(rafRef.current)
    setDragId(null)
    setDropIndex(null)
    setDragDy(0)
  }

  useEffect(() => () => {
    cancelAnimationFrame(rafRef.current)
    windowDragCleanupRef.current?.()
  }, [])

  // Mouse: native HTML5 drag and drop from the handle.
  function onHandleDragStart(event: ReactDragEvent, id: string) {
    event.dataTransfer.effectAllowed = 'move'
    event.dataTransfer.setData('text/plain', id)
    const card = cardRefs.current.get(id)
    if (card) event.dataTransfer.setDragImage(card, 24, 24)
    beginDrag(id, event.clientY)
  }

  function onListDragOver(event: ReactDragEvent) {
    if (!dragRef.current) return
    event.preventDefault()
    event.stopPropagation()
    event.dataTransfer.dropEffect = 'move'
    if (Math.abs(event.clientY - dragStartYRef.current) > 4) dragMovedRef.current = true
    lastYRef.current = event.clientY
    setDropIndex(slotFromY(event.clientY))
  }

  function onListDrop(event: ReactDragEvent) {
    const id = dragRef.current
    if (!id) return
    event.preventDefault()
    event.stopPropagation()
    reorderTo(id, slotFromY(event.clientY))
    endDrag()
  }

  // Touch / pen: pointer events on the handle (touch-action: none keeps the page from scrolling).
  function onHandlePointerDown(event: ReactPointerEvent, id: string) {
    if (event.pointerType === 'mouse') return
    event.preventDefault()
    const startY = event.clientY
    beginDrag(id, startY)
    const move = (ev: PointerEvent) => {
      if (Math.abs(ev.clientY - startY) > 4) dragMovedRef.current = true
      lastYRef.current = ev.clientY
      dragDyRef.current = ev.clientY - startY
      setDragDy(ev.clientY - startY)
      setDropIndex(slotFromY(ev.clientY))
    }
    const finish = (ev: PointerEvent) => {
      window.removeEventListener('pointermove', move)
      window.removeEventListener('pointerup', finish)
      window.removeEventListener('pointercancel', finish)
      if (ev.type === 'pointerup' && dragRef.current === id) reorderTo(id, slotFromY(ev.clientY))
      endDrag()
    }
    window.addEventListener('pointermove', move)
    window.addEventListener('pointerup', finish)
    window.addEventListener('pointercancel', finish)
  }

  return {
    cardRefs,
    dragId,
    dropIndex,
    dragDy,
    handlers: {
      endDrag,
      onHandleDragStart,
      onListDragOver,
      onListDrop,
      onHandlePointerDown,
    },
  }
}
