import React, { useCallback, useEffect, useImperativeHandle, useRef, useState } from 'react'
import { ArrowDown } from 'lucide-react'
import { api } from '../api'
import type { ArchiveMessage } from '../types'
import { dateKey, formatDateSeparator } from '../utils'
import { MessageView } from './MessageView'
import type { LightboxEntry } from './Lightbox'

const PAGE_SIZE = 100
const OVERSCAN = 12
const DEFAULT_ROW_HEIGHT = 96
const BLOCK_SIZE = 256
const MAX_DOM_HEIGHT = 12_000_000
const MAX_CACHED_ITEMS = 4000

export interface VirtualTimelineHandle {
  jumpToMessage: (msgId: number) => void
  scrollToBottom: () => void
  setMessageFavorite: (msgId: number, isFavorite: boolean) => void
}

interface Props {
  targetId: string
  expectedCount: number
  isMerged: boolean
  chatTitle: string
  initialJumpMsgId?: number | null
  initialJumpSeq?: number
  highlightTerms?: string[]
  currentFindMsgId?: number | null
  onToggleFavorite: (msgId: number, currentFav: boolean) => void
  onOpenLightbox: (entry: LightboxEntry) => void
}

export const VirtualTimeline = React.forwardRef<VirtualTimelineHandle, Props>(function VirtualTimeline(
  {
    targetId,
    expectedCount,
    isMerged,
    chatTitle,
    initialJumpMsgId,
    initialJumpSeq,
    highlightTerms,
    currentFindMsgId,
    onToggleFavorite,
    onOpenLightbox,
  },
  ref,
) {
  const viewportRef = useRef<HTMLDivElement | null>(null)
  const generationRef = useRef(0)

  const totalRef = useRef(0)
  const itemsRef = useRef<Map<number, ArchiveMessage>>(new Map())
  const heightsRef = useRef<Map<number, number>>(new Map())
  const blockSumsRef = useRef<Float64Array>(new Float64Array(0))
  const totalHeightRef = useRef(0)
  const inFlightStartsRef = useRef<Set<number>>(new Set())
  const pinnedToBottomRef = useRef(true)
  const pendingCenterIndexRef = useRef<number | null>(null)
  const highlightTimerRef = useRef<number | null>(null)

  const [total, setTotal] = useState(0)
  const [range, setRange] = useState<{ start: number; end: number }>({ start: 0, end: -1 })
  const [renderTick, setRenderTick] = useState(0)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [showScrollBottom, setShowScrollBottom] = useState(false)
  const [floatingDate, setFloatingDate] = useState<string | null>(null)
  const [floatingVisible, setFloatingVisible] = useState(false)
  const [jumpHighlightId, setJumpHighlightId] = useState<number | null>(null)
  const floatingTimerRef = useRef<number | null>(null)

  const initBlocks = useCallback((count: number) => {
    totalRef.current = count
    const numBlocks = Math.ceil(count / BLOCK_SIZE)
    const blocks = new Float64Array(numBlocks)
    let sum = 0
    for (let b = 0; b < numBlocks; b++) {
      const start = b * BLOCK_SIZE
      const end = Math.min(count, start + BLOCK_SIZE)
      let bs = 0
      for (let i = start; i < end; i++) {
        bs += heightsRef.current.get(i) ?? DEFAULT_ROW_HEIGHT
      }
      blocks[b] = bs
      sum += bs
    }
    blockSumsRef.current = blocks
    totalHeightRef.current = sum
  }, [])

  const getRowHeight = useCallback((idx: number) => {
    return heightsRef.current.get(idx) ?? DEFAULT_ROW_HEIGHT
  }, [])

  const getOffsetTop = useCallback((idx: number) => {
    const blocks = blockSumsRef.current
    const fullBlocks = Math.floor(idx / BLOCK_SIZE)
    let y = 0
    for (let b = 0; b < fullBlocks && b < blocks.length; b++) {
      y += blocks[b]
    }
    const start = fullBlocks * BLOCK_SIZE
    for (let i = start; i < idx && i < totalRef.current; i++) {
      y += heightsRef.current.get(i) ?? DEFAULT_ROW_HEIGHT
    }
    return y
  }, [])

  const getIndexAtY = useCallback((y: number) => {
    const count = totalRef.current
    if (count <= 0) return 0
    const clampedY = Math.max(0, y)
    const blocks = blockSumsRef.current
    let acc = 0
    let b = 0
    while (b < blocks.length && acc + blocks[b] <= clampedY) {
      acc += blocks[b]
      b++
    }
    let idx = b * BLOCK_SIZE
    while (idx < count) {
      const h = heightsRef.current.get(idx) ?? DEFAULT_ROW_HEIGHT
      if (acc + h > clampedY) return idx
      acc += h
      idx++
    }
    return Math.max(0, count - 1)
  }, [])

  const getScale = useCallback(() => {
    const raw = totalHeightRef.current
    return raw > MAX_DOM_HEIGHT ? MAX_DOM_HEIGHT / raw : 1
  }, [])

  const evictDistantItems = useCallback((centerIdx: number) => {
    const map = itemsRef.current
    if (map.size <= MAX_CACHED_ITEMS) return
    const entries = Array.from(map.keys()).sort(
      (a, b) => Math.abs(b - centerIdx) - Math.abs(a - centerIdx),
    )
    const toDrop = map.size - Math.floor(MAX_CACHED_ITEMS * 0.75)
    for (let i = 0; i < toDrop; i++) {
      map.delete(entries[i])
    }
  }, [])

  const fetchPage = useCallback(
    async (pageStart: number, gen: number) => {
      const aligned = Math.max(0, Math.floor(pageStart / PAGE_SIZE) * PAGE_SIZE)
      if (aligned >= totalRef.current && totalRef.current > 0) return
      if (inFlightStartsRef.current.has(aligned)) return
      inFlightStartsRef.current.add(aligned)
      try {
        const res = await api.getMessages(targetId, { offset: aligned, limit: PAGE_SIZE })
        if (gen !== generationRef.current) return
        if (res.total !== totalRef.current) {
          initBlocks(res.total)
          setTotal(res.total)
        }
        for (let i = 0; i < res.messages.length; i++) {
          itemsRef.current.set(res.offset + i, res.messages[i])
        }
        evictDistantItems(aligned + PAGE_SIZE / 2)
        setRenderTick((t) => t + 1)
      } catch {
        // Ignore transient fetch errors during fast scroll
      } finally {
        inFlightStartsRef.current.delete(aligned)
      }
    },
    [targetId, initBlocks, evictDistantItems],
  )

  const recomputeVisibleRange = useCallback(() => {
    const vp = viewportRef.current
    const count = totalRef.current
    if (!vp || count <= 0) {
      setRange({ start: 0, end: -1 })
      return
    }
    const scale = getScale()
    const scrollTop = vp.scrollTop / scale
    const viewH = vp.clientHeight / scale

    const firstVisible = getIndexAtY(scrollTop)
    const lastVisible = getIndexAtY(scrollTop + viewH)
    const start = Math.max(0, firstVisible - OVERSCAN)
    const end = Math.min(count - 1, lastVisible + OVERSCAN)

    setRange((prev) => (prev.start === start && prev.end === end ? prev : { start, end }))

    const distFromBottom = vp.scrollHeight - (vp.scrollTop + vp.clientHeight)
    const nearBottom = distFromBottom < 80
    pinnedToBottomRef.current = nearBottom
    setShowScrollBottom(distFromBottom > 320)

    const topMsg = itemsRef.current.get(firstVisible)
    if (topMsg) {
      setFloatingDate(formatDateSeparator(topMsg.timestamp_utc))
    }

    // Prefetch missing pages around visible window
    const gen = generationRef.current
    const firstPage = Math.max(0, Math.floor((start - 20) / PAGE_SIZE) * PAGE_SIZE)
    const lastPage = Math.max(0, Math.floor((end + 20) / PAGE_SIZE) * PAGE_SIZE)
    for (let p = firstPage; p <= lastPage; p += PAGE_SIZE) {
      let missing = false
      const checkEnd = Math.min(count, p + PAGE_SIZE)
      for (let i = p; i < checkEnd; i++) {
        if (!itemsRef.current.has(i)) {
          missing = true
          break
        }
      }
      if (missing) {
        void fetchPage(p, gen)
      }
    }
  }, [fetchPage, getIndexAtY, getScale])

  const triggerHighlight = useCallback((msgId: number) => {
    setJumpHighlightId(msgId)
    if (highlightTimerRef.current != null) {
      window.clearTimeout(highlightTimerRef.current)
    }
    highlightTimerRef.current = window.setTimeout(() => {
      setJumpHighlightId(null)
    }, 2800)
  }, [])

  const scrollToIndex = useCallback(
    (idx: number, position: 'center' | 'bottom' = 'center') => {
      const vp = viewportRef.current
      if (!vp) return
      const scale = getScale()
      const top = getOffsetTop(idx) * scale
      if (position === 'bottom') {
        vp.scrollTop = Math.max(0, vp.scrollHeight - vp.clientHeight)
      } else {
        vp.scrollTop = Math.max(0, top - vp.clientHeight * 0.36)
      }
      recomputeVisibleRange()
    },
    [getOffsetTop, getScale, recomputeVisibleRange],
  )

  const jumpToMessage = useCallback(
    async (msgId: number) => {
      const gen = generationRef.current
      pinnedToBottomRef.current = false

      // Check if already cached
      for (const [idx, m] of itemsRef.current.entries()) {
        if (m.id === msgId) {
          pendingCenterIndexRef.current = idx
          scrollToIndex(idx, 'center')
          triggerHighlight(msgId)
          return
        }
      }

      setLoading(itemsRef.current.size === 0)
      try {
        const res = await api.getMessages(targetId, { around: msgId, limit: PAGE_SIZE })
        if (gen !== generationRef.current) return
        if (res.total !== totalRef.current) {
          initBlocks(res.total)
          setTotal(res.total)
        }
        for (let i = 0; i < res.messages.length; i++) {
          itemsRef.current.set(res.offset + i, res.messages[i])
        }
        const targetIdx =
          res.highlight_index != null
            ? res.offset + res.highlight_index
            : Math.min(res.offset, Math.max(0, res.total - 1))
        pendingCenterIndexRef.current = targetIdx
        setLoading(false)
        setRenderTick((t) => t + 1)
        requestAnimationFrame(() => {
          if (gen !== generationRef.current) return
          scrollToIndex(targetIdx, 'center')
          triggerHighlight(msgId)
        })
      } catch (err) {
        if (gen === generationRef.current) {
          setError((err as Error).message || 'Не удалось перейти к сообщению')
          setLoading(false)
        }
      }
    },
    [targetId, initBlocks, scrollToIndex, triggerHighlight],
  )

  const scrollToBottom = useCallback(async () => {
    const gen = generationRef.current
    pinnedToBottomRef.current = true
    pendingCenterIndexRef.current = null
    const count = totalRef.current
    if (count > 0) {
      const tailStart = Math.max(0, count - PAGE_SIZE)
      if (!itemsRef.current.has(count - 1)) {
        await fetchPage(tailStart, gen)
        if (gen !== generationRef.current) return
      }
    }
    requestAnimationFrame(() => {
      const vp = viewportRef.current
      if (!vp) return
      vp.scrollTop = vp.scrollHeight
      recomputeVisibleRange()
    })
  }, [fetchPage, recomputeVisibleRange])

  const setMessageFavorite = useCallback((msgId: number, isFavorite: boolean) => {
    let changed = false
    for (const [idx, m] of itemsRef.current.entries()) {
      if (m.id === msgId) {
        itemsRef.current.set(idx, { ...m, is_favorite: isFavorite })
        changed = true
      }
    }
    if (changed) setRenderTick((t) => t + 1)
  }, [])

  useImperativeHandle(
    ref,
    () => ({
      jumpToMessage: (id: number) => {
        void jumpToMessage(id)
      },
      scrollToBottom: () => {
        void scrollToBottom()
      },
      setMessageFavorite,
    }),
    [jumpToMessage, scrollToBottom, setMessageFavorite],
  )

  // Initial load on targetId change or explicit jump request
  useEffect(() => {
    const gen = ++generationRef.current
    itemsRef.current.clear()
    heightsRef.current.clear()
    inFlightStartsRef.current.clear()
    pendingCenterIndexRef.current = null
    totalRef.current = 0
    blockSumsRef.current = new Float64Array(0)
    totalHeightRef.current = 0
    setTotal(0)
    setRange({ start: 0, end: -1 })
    setFloatingDate(null)
    setShowScrollBottom(false)
    setError(null)
    setLoading(true)

    const ctrl = new AbortController()

    async function bootstrap() {
      try {
        if (initialJumpMsgId != null) {
          pinnedToBottomRef.current = false
          const res = await api.getMessages(
            targetId,
            { around: initialJumpMsgId, limit: PAGE_SIZE },
            ctrl.signal,
          )
          if (gen !== generationRef.current) return
          initBlocks(res.total)
          setTotal(res.total)
          for (let i = 0; i < res.messages.length; i++) {
            itemsRef.current.set(res.offset + i, res.messages[i])
          }
          const targetIdx =
            res.highlight_index != null
              ? res.offset + res.highlight_index
              : Math.min(res.offset, Math.max(0, res.total - 1))
          pendingCenterIndexRef.current = targetIdx
          setLoading(false)
          setRenderTick((t) => t + 1)
          requestAnimationFrame(() => {
            if (gen !== generationRef.current) return
            scrollToIndex(targetIdx, 'center')
            triggerHighlight(initialJumpMsgId)
          })
          return
        }

        pinnedToBottomRef.current = true
        const guessOffset = Math.max(0, expectedCount - PAGE_SIZE)
        let res = await api.getMessages(
          targetId,
          { offset: guessOffset, limit: PAGE_SIZE },
          ctrl.signal,
        )
        if (gen !== generationRef.current) return

        if (res.total > 0 && res.offset + res.messages.length < res.total) {
          const trueTail = Math.max(0, res.total - PAGE_SIZE)
          res = await api.getMessages(
            targetId,
            { offset: trueTail, limit: PAGE_SIZE },
            ctrl.signal,
          )
          if (gen !== generationRef.current) return
        }

        initBlocks(res.total)
        setTotal(res.total)
        for (let i = 0; i < res.messages.length; i++) {
          itemsRef.current.set(res.offset + i, res.messages[i])
        }
        setLoading(false)
        setRenderTick((t) => t + 1)
        requestAnimationFrame(() => {
          if (gen !== generationRef.current) return
          const vp = viewportRef.current
          if (vp) {
            vp.scrollTop = vp.scrollHeight
          }
          recomputeVisibleRange()
        })
      } catch (err) {
        if ((err as Error).name === 'AbortError' || gen !== generationRef.current) return
        setError((err as Error).message || 'Не удалось загрузить сообщения')
        setLoading(false)
      }
    }

    void bootstrap()
    return () => {
      ctrl.abort()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [targetId, initialJumpMsgId, initialJumpSeq])

  // Update row height callback for measured rows
  const onMeasureRow = useCallback(
    (idx: number, measuredHeight: number) => {
      if (!Number.isFinite(measuredHeight) || measuredHeight <= 0) return
      const rounded = Math.ceil(measuredHeight)
      const prev = heightsRef.current.get(idx) ?? DEFAULT_ROW_HEIGHT
      if (Math.abs(rounded - prev) < 1) return

      const delta = rounded - prev
      heightsRef.current.set(idx, rounded)
      const b = Math.floor(idx / BLOCK_SIZE)
      if (b < blockSumsRef.current.length) {
        blockSumsRef.current[b] += delta
      }
      totalHeightRef.current += delta

      const vp = viewportRef.current
      if (vp) {
        if (pinnedToBottomRef.current) {
          vp.scrollTop = vp.scrollHeight
        } else if (pendingCenterIndexRef.current != null) {
          const scale = getScale()
          const targetTop = getOffsetTop(pendingCenterIndexRef.current) * scale
          vp.scrollTop = Math.max(0, targetTop - vp.clientHeight * 0.36)
        } else if (idx < range.start) {
          vp.scrollTop = Math.max(0, vp.scrollTop + delta * getScale())
        }
      }
      setRenderTick((t) => t + 1)
    },
    [getOffsetTop, getScale, range.start],
  )

  useEffect(() => {
    const vp = viewportRef.current
    if (!vp) return
    let raf = 0
    const onScroll = () => {
      pendingCenterIndexRef.current = null
      if (vp.scrollTop > 48) {
        setFloatingVisible(true)
        if (floatingTimerRef.current != null) window.clearTimeout(floatingTimerRef.current)
        floatingTimerRef.current = window.setTimeout(() => setFloatingVisible(false), 1100)
      } else {
        setFloatingVisible(false)
      }
      if (raf) return
      raf = requestAnimationFrame(() => {
        raf = 0
        recomputeVisibleRange()
      })
    }
    vp.addEventListener('scroll', onScroll, { passive: true })
    const ro = new ResizeObserver(() => recomputeVisibleRange())
    ro.observe(vp)
    return () => {
      vp.removeEventListener('scroll', onScroll)
      if (raf) cancelAnimationFrame(raf)
      ro.disconnect()
    }
  }, [recomputeVisibleRange])

  useEffect(() => {
    return () => {
      if (highlightTimerRef.current != null) {
        window.clearTimeout(highlightTimerRef.current)
      }
      if (floatingTimerRef.current != null) {
        window.clearTimeout(floatingTimerRef.current)
      }
    }
  }, [])

  const scale = getScale()
  const spacerHeight = Math.max(0, Math.round(totalHeightRef.current * scale))

  const visibleIndices: number[] = []
  if (total > 0 && range.end >= range.start) {
    for (let i = range.start; i <= Math.min(total - 1, range.end); i++) {
      visibleIndices.push(i)
    }
  }

  return (
    <div className="relative flex min-h-0 flex-1">
      {floatingVisible && floatingDate && total > 0 && (
        <div className="pointer-events-none absolute top-3 left-1/2 z-[5] -translate-x-1/2">
          <span className="rounded-full bg-paper/92 px-3 py-1 font-serif text-[13px] italic text-ink-2 shadow-[0_0_0_1px_var(--rule)] backdrop-blur-sm">
            {floatingDate}
          </span>
        </div>
      )}

      <div
        ref={viewportRef}
        data-testid="timeline-viewport"
        tabIndex={0}
        aria-label="История сообщений"
        className="scroll-thin min-h-0 flex-1 overflow-y-auto outline-none"
      >
        {loading && total === 0 ? (
          <div className="flex h-full items-center justify-center text-[14px] text-ink-3">
            Загрузка переписки…
          </div>
        ) : error ? (
          <div className="flex h-full items-center justify-center px-6 text-center text-[14px] text-accent">
            {error}
          </div>
        ) : total === 0 ? (
          <div className="flex h-full items-center justify-center px-6 text-center font-serif text-[18px] text-ink-3">
            В этой переписке пока нет сообщений
          </div>
        ) : (
          <div
            className="relative mx-auto max-w-[700px] px-4 sm:px-8"
            style={{ height: `${spacerHeight + 48}px` }}
            data-tick={renderTick}
          >
            {visibleIndices.map((idx) => {
              const msg = itemsRef.current.get(idx)
              const prevMsg = idx > 0 ? itemsRef.current.get(idx - 1) : undefined
              const topPx = Math.round(getOffsetTop(idx) * scale)
              const showDateSep =
                msg != null &&
                (idx === 0 || (prevMsg != null && dateKey(prevMsg.timestamp_utc) !== dateKey(msg.timestamp_utc)))

              return (
                <MeasuredRow
                  key={`${targetId}-${idx}`}
                  idx={idx}
                  topPx={topPx}
                  minHeight={getRowHeight(idx)}
                  onMeasure={onMeasureRow}
                >
                  {msg ? (
                    <>
                      {showDateSep && (
                        <div className="flex justify-center pt-5 pb-3">
                          <span className="rounded-full bg-paper/95 px-3 py-1 font-serif text-[13.5px] italic text-ink-2 shadow-[0_0_0_1px_var(--rule)]">
                            {formatDateSeparator(msg.timestamp_utc)}
                          </span>
                        </div>
                      )}
                      <MessageView
                        msg={msg}
                        merged={isMerged}
                        chatTitle={chatTitle}
                        highlightTerms={highlightTerms}
                        isJumpHighlighted={jumpHighlightId === msg.id}
                        isCurrentFindMatch={currentFindMsgId === msg.id}
                        onJumpToMsg={(id) => void jumpToMessage(id)}
                        onToggleFavorite={onToggleFavorite}
                        onOpenLightbox={onOpenLightbox}
                      />
                    </>
                  ) : (
                    <div className="py-2">
                      <div className="h-14 w-64 animate-pulse rounded-2xl bg-sheet-2/80" />
                    </div>
                  )}
                </MeasuredRow>
              )
            })}
          </div>
        )}
      </div>

      {showScrollBottom && (
        <button
          type="button"
          onClick={() => void scrollToBottom()}
          className="absolute right-5 bottom-5 z-10 flex h-10 cursor-pointer items-center gap-2 rounded-full bg-sheet px-4 text-[13px] font-medium text-ink-2 shadow-print transition-colors duration-150 hover:text-ink sm:right-8"
        >
          <ArrowDown size={15} />
          К последним
        </button>
      )}
    </div>
  )
})

function MeasuredRow({
  idx,
  topPx,
  minHeight,
  onMeasure,
  children,
}: {
  idx: number
  topPx: number
  minHeight: number
  onMeasure: (idx: number, height: number) => void
  children: React.ReactNode
}) {
  const elRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    const el = elRef.current
    if (!el) return
    const report = () => {
      const h = el.getBoundingClientRect().height
      if (h > 0) onMeasure(idx, h)
    }
    report()
    const ro = new ResizeObserver(report)
    ro.observe(el)
    return () => ro.disconnect()
  }, [idx, onMeasure])

  return (
    <div
      ref={elRef}
      style={{
        position: 'absolute',
        top: `${topPx}px`,
        left: '16px',
        right: '16px',
        minHeight: `${Math.min(minHeight, 40)}px`,
      }}
    >
      {children}
    </div>
  )
}
