import React, { useCallback, useEffect, useRef, useState } from 'react'
import { Bookmark, ChevronLeft, ChevronRight, Download, MessageSquare, X } from 'lucide-react'

export interface LightboxEntry {
  url: string
  kind: 'photo' | 'video' | 'round_video' | string
  filename?: string
  caption?: string
  author?: string
  chatTitle?: string
  dateLabel?: string
  msgId?: number
  targetId?: string
  isFavorite?: boolean
}

function prefersReducedMotion(): boolean {
  try {
    return Boolean(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches)
  } catch {
    return false
  }
}

export function Lightbox({
  items,
  index,
  onClose,
  onIndex,
  onOpenMessage,
  onToggleFavorite,
}: {
  items: LightboxEntry[]
  index: number | null
  onClose: () => void
  onIndex?: (i: number) => void
  onOpenMessage?: (targetId: string, msgId: number) => void
  onToggleFavorite?: (msgId: number, currentFav: boolean) => void
}) {
  const safeIndex = index !== null && items.length > 0 ? Math.max(0, Math.min(index, items.length - 1)) : null
  const current = safeIndex !== null ? items[safeIndex] : null

  const [closing, setClosing] = useState(false)
  const closeTimerRef = useRef<number | null>(null)

  useEffect(() => {
    setClosing(false)
    return () => {
      if (closeTimerRef.current != null) {
        window.clearTimeout(closeTimerRef.current)
        closeTimerRef.current = null
      }
    }
  }, [safeIndex])

  const requestClose = useCallback(() => {
    if (closing) return
    if (prefersReducedMotion()) {
      onClose()
      return
    }
    setClosing(true)
    closeTimerRef.current = window.setTimeout(() => {
      closeTimerRef.current = null
      setClosing(false)
      onClose()
    }, 140)
  }, [closing, onClose])

  useEffect(() => {
    if (safeIndex === null) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        requestClose()
      } else if (e.key === 'ArrowLeft' && onIndex && safeIndex > 0) {
        e.preventDefault()
        onIndex(safeIndex - 1)
      } else if (e.key === 'ArrowRight' && onIndex && safeIndex < items.length - 1) {
        e.preventDefault()
        onIndex(safeIndex + 1)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [safeIndex, items.length, requestClose, onIndex])

  if (!current || safeIndex === null) return null

  const isVideo = current.kind === 'video' || current.kind === 'round_video'
  const isRound = current.kind === 'round_video'

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="Просмотр медиа"
      onClick={(e) => {
        if (e.target === e.currentTarget) requestClose()
      }}
      className={`cbk-fade-in fixed inset-0 z-50 flex flex-col bg-[#0e0e10]/96 text-[#ece9e4] transition-opacity duration-150 ${
        closing ? 'opacity-0' : 'opacity-100'
      }`}
    >
      <div className="flex items-center gap-3 px-4 py-3 sm:px-6">
        <div className="min-w-0 flex-1">
          <div className="truncate text-[14px] font-medium">
            {[current.author, current.chatTitle].filter(Boolean).join(' · ') || current.filename || 'Медиафайл'}
          </div>
          {current.dateLabel && <div className="text-[12.5px] text-[#a3a09a]">{current.dateLabel}</div>}
        </div>

        {onToggleFavorite && current.msgId != null && (
          <ViewerBtn
            label={current.isFavorite ? 'Убрать из избранного' : 'В избранное'}
            onClick={() => onToggleFavorite(current.msgId!, Boolean(current.isFavorite))}
          >
            <Bookmark size={17} className={current.isFavorite ? 'fill-[#e29aa3] text-[#e29aa3]' : ''} />
          </ViewerBtn>
        )}

        {onOpenMessage && current.targetId && current.msgId != null && (
          <ViewerBtn
            label="Показать в переписке"
            onClick={() => {
              onClose()
              onOpenMessage(current.targetId!, current.msgId!)
            }}
          >
            <MessageSquare size={17} />
          </ViewerBtn>
        )}

        <a
          href={current.url}
          download={current.filename || 'media'}
          aria-label="Скачать"
          title="Скачать"
          className="grid size-10 shrink-0 place-items-center rounded-full text-[#d8d4cd] transition-colors duration-150 hover:bg-white/10 hover:text-white"
        >
          <Download size={17} />
        </a>

        <ViewerBtn label="Закрыть" onClick={requestClose}>
          <X size={19} />
        </ViewerBtn>
      </div>

      <div
        className="relative flex min-h-0 flex-1 items-center justify-center px-4 pb-4 sm:px-16"
        onClick={(e) => {
          if (e.target === e.currentTarget) requestClose()
        }}
      >
        {isVideo ? (
          <video
            key={current.url}
            src={current.url}
            controls
            autoPlay
            playsInline
            className={`cbk-zoom-in transition-transform duration-150 ${closing ? 'scale-95' : 'scale-100'} ${
              isRound
                ? 'aspect-square max-h-[70vh] max-w-[70vw] rounded-full bg-black object-cover shadow-2xl'
                : 'max-h-[82vh] max-w-full rounded-md bg-black'
            }`}
          />
        ) : (
          <img
            key={current.url}
            src={current.url}
            alt={current.caption || current.filename || ''}
            className={`cbk-zoom-in max-h-[82vh] max-w-full object-contain transition-transform duration-150 ${
              closing ? 'scale-95' : 'scale-100'
            }`}
          />
        )}

        {onIndex && items.length > 1 && (
          <>
            <button
              type="button"
              aria-label="Предыдущее"
              disabled={safeIndex === 0}
              onClick={() => onIndex(safeIndex - 1)}
              className="absolute left-2 grid size-11 cursor-pointer place-items-center rounded-full text-[#ece9e4] transition-colors duration-150 hover:bg-white/10 disabled:cursor-not-allowed disabled:opacity-25 sm:left-4"
            >
              <ChevronLeft size={24} />
            </button>
            <button
              type="button"
              aria-label="Следующее"
              disabled={safeIndex === items.length - 1}
              onClick={() => onIndex(safeIndex + 1)}
              className="absolute right-2 grid size-11 cursor-pointer place-items-center rounded-full text-[#ece9e4] transition-colors duration-150 hover:bg-white/10 disabled:cursor-not-allowed disabled:opacity-25 sm:right-4"
            >
              <ChevronRight size={24} />
            </button>
          </>
        )}
      </div>

      {current.caption && (
        <p className="mx-auto max-w-2xl px-6 pb-6 text-center font-serif text-[17px] leading-snug">
          {current.caption}
        </p>
      )}
    </div>
  )
}

function ViewerBtn({
  label,
  onClick,
  children,
}: {
  label: string
  onClick?: () => void
  children: React.ReactNode
}) {
  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      onClick={onClick}
      className="grid size-10 shrink-0 cursor-pointer place-items-center rounded-full text-[#d8d4cd] transition-colors duration-150 hover:bg-white/10 hover:text-white"
    >
      {children}
    </button>
  )
}
