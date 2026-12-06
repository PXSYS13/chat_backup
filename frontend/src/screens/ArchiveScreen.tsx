import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Archive as ArchiveIcon,
  ArrowLeftRight,
  BarChart3,
  CalendarDays,
  Check,
  ChevronDown,
  ChevronLeft,
  ChevronUp,
  RotateCcw,
  Search,
  UserCheck,
  X,
} from 'lucide-react'
import { api } from '../api'
import type { AuthorInfo, ChatSummary, PlatformMeta, SearchHit, Section } from '../types'
import {
  formatMessagesCount,
  formatNumber,
  formatShortDate,
  formatSpanYears,
  initialsForTitle,
  loadGlobalMeAuthor,
  loadMeAuthorOverrides,
  ME_NONE_SENTINEL,
  normalizeRu,
  resolveMeAuthor,
  saveGlobalMeAuthor,
  saveMeAuthorOverride,
} from '../utils'
import { getPlatformInfo, getPlatformSourcesFromChat, platformStyleVars } from '../platforms'
import { Avatar, EmptyArchive, SourceMark } from '../components/Parts'
import { DateJump } from '../components/DateJump'
import {
  VirtualTimeline,
  type TimelineDiscoveredContext,
  type VirtualTimelineHandle,
} from '../components/VirtualTimeline'
import type { LightboxEntry } from '../components/Lightbox'

type OpenPanel = 'none' | 'find' | 'date' | 'me'

export function ArchiveScreen({
  chats,
  activeTargetId,
  jumpRequest,
  customPlatforms,
  onSelectChat,
  onNavigate,
  onOpenStats,
  onOpenExport,
  onOpenGuide,
  onToggleFavorite,
  onOpenLightbox,
}: {
  chats: ChatSummary[]
  activeTargetId: string | null
  jumpRequest: { targetId: string; msgId: number; seq: number } | null
  customPlatforms?: PlatformMeta[]
  onSelectChat: (targetId: string) => void
  onNavigate: (s: Section) => void
  onOpenStats: (targetId: string) => void
  onOpenExport: (targetId: string) => void
  onOpenGuide: () => void
  onToggleFavorite: (msgId: number, currentFav: boolean) => Promise<void>
  onOpenLightbox: (entry: LightboxEntry) => void
}) {
  const [filterQuery, setFilterQuery] = useState('')
  const [sourceFilter, setSourceFilter] = useState<string>('all')
  const [showListMobile, setShowListMobile] = useState(false)
  const [openPanel, setOpenPanel] = useState<OpenPanel>('none')

  // In-chat quick find state
  const [findQuery, setFindQuery] = useState('')
  const [findHits, setFindHits] = useState<SearchHit[]>([])
  const [findTotal, setFindTotal] = useState(0)
  const [findIndex, setFindIndex] = useState(0)
  const [findLoading, setFindLoading] = useState(false)

  // Участники активной переписки и выбор «Кто я» (сообщения справа)
  const [meOverrides, setMeOverrides] = useState<Record<string, string>>(() => loadMeAuthorOverrides())
  const [globalMeAuthor, setGlobalMeAuthor] = useState<string | null>(() => loadGlobalMeAuthor())
  const [chatAuthors, setChatAuthors] = useState<AuthorInfo[]>([])
  const [timelineCtx, setTimelineCtx] = useState<TimelineDiscoveredContext>({
    authors: [],
    metaMeAuthor: null,
  })

  const timelineRef = useRef<VirtualTimelineHandle | null>(null)
  const headerActionsRef = useRef<HTMLDivElement | null>(null)

  // Динамические платформы, реально присутствующие в архиве
  const { presentPlatforms, mergedCount } = useMemo(() => {
    const counts = new Map<string, number>()
    let merged = 0
    for (const c of chats) {
      const srcs = getPlatformSourcesFromChat(c)
      if (c.kind === 'group' || srcs.length > 1) merged += 1
      for (const s of srcs) {
        counts.set(s, (counts.get(s) || 0) + 1)
      }
    }
    const list = Array.from(counts.entries())
      .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
      .map(([slug, count]) => ({ slug, count }))
    return { presentPlatforms: list, mergedCount: merged }
  }, [chats])

  // Сбрасываем выбранный фильтр, если такой платформы больше нет в архиве
  useEffect(() => {
    if (sourceFilter === 'all') return
    if (sourceFilter === 'merged') {
      if (mergedCount === 0) setSourceFilter('all')
      return
    }
    if (!presentPlatforms.some((p) => p.slug === sourceFilter)) {
      setSourceFilter('all')
    }
  }, [sourceFilter, presentPlatforms, mergedCount])

  const filteredChats = useMemo(() => {
    const q = normalizeRu(filterQuery)
    return chats.filter((c) => {
      if (sourceFilter !== 'all') {
        const srcs = getPlatformSourcesFromChat(c)
        if (sourceFilter === 'merged') {
          if (c.kind !== 'group' && srcs.length <= 1) return false
        } else if (!srcs.includes(sourceFilter)) {
          return false
        }
      }
      if (!q) return true
      return normalizeRu(c.title).includes(q)
    })
  }, [chats, filterQuery, sourceFilter])

  const activeChat = useMemo(() => {
    if (activeTargetId) {
      const found = chats.find((c) => c.target_id === activeTargetId)
      if (found) return found
    }
    return chats[0] || null
  }, [chats, activeTargetId])

  // Close DateJump or Me-Author popover when clicking outside
  useEffect(() => {
    if (openPanel !== 'date' && openPanel !== 'me') return
    const onDown = (e: MouseEvent) => {
      if (headerActionsRef.current && !headerActionsRef.current.contains(e.target as Node)) {
        setOpenPanel('none')
      }
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpenPanel('none')
    }
    window.addEventListener('mousedown', onDown)
    window.addEventListener('keydown', onKey)
    return () => {
      window.removeEventListener('mousedown', onDown)
      window.removeEventListener('keydown', onKey)
    }
  }, [openPanel])

  // Загружаем список участников текущего чата для точного разделения лево/право
  useEffect(() => {
    const tid = activeChat?.target_id
    setChatAuthors([])
    setTimelineCtx({ authors: [], metaMeAuthor: null })
    if (!tid) return
    let cancelled = false
    api
      .getAuthors(tid)
      .then((res) => {
        if (!cancelled) setChatAuthors(res.authors || [])
      })
      .catch(() => {
        if (!cancelled) setChatAuthors([])
      })
    return () => {
      cancelled = true
    }
  }, [activeChat?.target_id])

  const handleTimelineContext = useCallback((ctx: TimelineDiscoveredContext) => {
    setTimelineCtx(ctx)
  }, [])

  // Агрегированные участники активного чата (из /api/chats/<id>/authors + загруженных сообщений)
  const participants = useMemo(() => {
    const map = new Map<string, { name: string; count: number }>()
    for (const a of chatAuthors) {
      const name = String(a.canonical_author || a.author || '').trim()
      if (!name) continue
      const key = normalizeRu(name)
      const prev = map.get(key)
      if (prev) prev.count += Number(a.count || 0)
      else map.set(key, { name, count: Number(a.count || 0) })
    }
    for (const rawName of timelineCtx.authors) {
      const name = rawName.trim()
      if (!name) continue
      const key = normalizeRu(name)
      if (!map.has(key)) {
        map.set(key, { name, count: 0 })
      }
    }
    return Array.from(map.values()).sort((a, b) => b.count - a.count || a.name.localeCompare(b.name))
  }, [chatAuthors, timelineCtx.authors])

  const activeOverride = activeChat ? meOverrides[activeChat.target_id] ?? null : null

  const resolvedMeAuthor = useMemo(() => {
    if (!activeChat) return null
    return resolveMeAuthor({
      chatId: activeChat.target_id,
      chatTitle: activeChat.title,
      authors: participants.map((p) => ({
        author: p.name,
        canonical_author: p.name,
        count: Math.max(1, p.count),
      })),
      metaMeAuthor: timelineCtx.metaMeAuthor,
      explicitOverride: activeOverride,
      globalMeAuthor,
    })
  }, [activeChat, participants, timelineCtx.metaMeAuthor, activeOverride, globalMeAuthor])

  function handleSelectMeAuthor(value: string | null) {
    if (!activeChat) return
    const nextMap = saveMeAuthorOverride(activeChat.target_id, value)
    setMeOverrides(nextMap)
    if (value && value !== ME_NONE_SENTINEL) {
      saveGlobalMeAuthor(value)
      setGlobalMeAuthor(value)
    }
    setOpenPanel('none')
  }

  function handleSwapSides() {
    if (!activeChat || participants.length < 2) return
    const first = participants[0].name
    const second = participants[1].name
    const isFirstCurrentlyMe =
      resolvedMeAuthor != null &&
      resolvedMeAuthor !== ME_NONE_SENTINEL &&
      normalizeRu(resolvedMeAuthor) === normalizeRu(first)
    const nextMe = isFirstCurrentlyMe ? second : first
    handleSelectMeAuthor(nextMe)
  }

  // Ctrl+F opens in-chat search bar
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'f' && activeChat) {
        e.preventDefault()
        setOpenPanel('find')
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [activeChat])

  // Run in-chat quick find when findQuery changes
  useEffect(() => {
    if (openPanel !== 'find' || !activeChat) return
    const q = findQuery.trim()
    if (!q) {
      setFindHits([])
      setFindTotal(0)
      setFindIndex(0)
      return
    }
    const ctrl = new AbortController()
    const timer = window.setTimeout(async () => {
      setFindLoading(true)
      try {
        const res = await api.search(
          { q, target_id: activeChat.target_id, limit: 50 },
          ctrl.signal,
        )
        setFindHits(res.items || [])
        setFindTotal(res.total || 0)
        setFindIndex(0)
        if (res.items && res.items.length > 0) {
          timelineRef.current?.jumpToMessage(res.items[0].msg_id)
        }
      } catch (err) {
        if ((err as Error).name !== 'AbortError') {
          setFindHits([])
          setFindTotal(0)
        }
      } finally {
        setFindLoading(false)
      }
    }, 240)
    return () => {
      window.clearTimeout(timer)
      ctrl.abort()
    }
  }, [findQuery, openPanel, activeChat])

  // Reset quick find on chat change
  useEffect(() => {
    setOpenPanel('none')
    setFindQuery('')
    setFindHits([])
    setFindTotal(0)
    setFindIndex(0)
  }, [activeChat?.target_id])

  if (chats.length === 0 || !activeChat) {
    return <EmptyArchive onNavigate={onNavigate} onOpenGuide={onOpenGuide} />
  }

  const activeSources = getPlatformSourcesFromChat(activeChat)
  const activeSpan = formatSpanYears(activeChat.first_timestamp_utc, activeChat.last_timestamp_utc)
  const activeJump =
    jumpRequest && jumpRequest.targetId === activeChat.target_id ? jumpRequest : null

  const findTerms =
    openPanel === 'find' && findQuery.trim()
      ? findQuery.trim().split(/\s+/).filter(Boolean)
      : undefined
  const currentFindHit =
    openPanel === 'find' && findHits.length > 0 ? findHits[findIndex] ?? null : null

  function stepFind(delta: number) {
    if (findHits.length === 0) return
    const next = (findIndex + delta + findHits.length) % findHits.length
    setFindIndex(next)
    timelineRef.current?.jumpToMessage(findHits[next].msg_id)
  }

  async function handleToggleFav(msgId: number, currentFav: boolean) {
    timelineRef.current?.setMessageFavorite(msgId, !currentFav)
    try {
      await onToggleFavorite(msgId, currentFav)
    } catch {
      timelineRef.current?.setMessageFavorite(msgId, currentFav)
    }
  }

  const showFilterStrip = presentPlatforms.length > 1 || mergedCount > 0

  return (
    <div className="relative flex min-h-0 flex-1">
      {/* Список переписок */}
      <section
        aria-label="Список переписок"
        className={`${
          showListMobile ? 'flex' : 'hidden'
        } absolute inset-0 z-20 w-full flex-col bg-paper lg:static lg:flex lg:w-[300px] lg:shrink-0 lg:border-r lg:border-rule`}
      >
        <div className="px-5 pt-6 pb-3">
          <div className="flex items-baseline justify-between">
            <h2 className="font-serif text-[20px] font-medium">Переписки</h2>
            <span className="text-[12px] text-ink-3">{filteredChats.length}</span>
          </div>

          <label className="mt-3 flex h-9 items-center gap-2 rounded-lg bg-sheet-2 px-3 text-ink-3">
            <Search size={15} strokeWidth={1.8} />
            <input
              value={filterQuery}
              onChange={(e) => setFilterQuery(e.target.value)}
              placeholder="Найти по имени"
              aria-label="Найти переписку по имени"
              className="min-w-0 flex-1 bg-transparent text-[13.5px] text-ink outline-none placeholder:text-ink-3"
            />
            {filterQuery && (
              <button
                type="button"
                aria-label="Очистить фильтр"
                onClick={() => setFilterQuery('')}
                className="cursor-pointer text-ink-3 hover:text-ink"
              >
                <X size={14} />
              </button>
            )}
          </label>

          {/* Динамический фильтр по платформам в архиве */}
          {showFilterStrip && (
            <div
              role="tablist"
              aria-label="Фильтр по платформам"
              className="scroll-thin mt-2.5 flex gap-1 overflow-x-auto pb-0.5 text-[11.5px]"
            >
              <button
                type="button"
                role="tab"
                aria-selected={sourceFilter === 'all'}
                onClick={() => setSourceFilter('all')}
                className={`shrink-0 cursor-pointer rounded-md px-2 py-1 whitespace-nowrap transition-colors ${
                  sourceFilter === 'all'
                    ? 'bg-sheet font-medium text-ink shadow-[0_0_0_1px_var(--rule)]'
                    : 'text-ink-3 hover:text-ink'
                }`}
              >
                Все
              </button>
              {presentPlatforms.map(({ slug, count }) => {
                const info = getPlatformInfo(slug, customPlatforms)
                const active = sourceFilter === slug
                return (
                  <button
                    key={slug}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    title={`${info.label} (${count})`}
                    onClick={() => setSourceFilter(active ? 'all' : slug)}
                    className={`inline-flex shrink-0 cursor-pointer items-center gap-1.5 rounded-md px-2 py-1 whitespace-nowrap transition-colors ${
                      active
                        ? 'bg-sheet font-medium text-ink shadow-[0_0_0_1px_var(--rule)]'
                        : 'text-ink-3 hover:text-ink'
                    }`}
                  >
                    {info.isCustom ? (
                      <span
                        style={platformStyleVars(info) as React.CSSProperties}
                        className="cbk-src-dot size-1.5 shrink-0 rounded-full"
                        aria-hidden="true"
                      />
                    ) : (
                      <span
                        style={{ backgroundColor: info.colorCss }}
                        className="size-1.5 shrink-0 rounded-full"
                        aria-hidden="true"
                      />
                    )}
                    <span>{info.shortLabel}</span>
                    <span className="text-[10.5px] opacity-70">{count}</span>
                  </button>
                )
              })}
              {mergedCount > 0 && (
                <button
                  type="button"
                  role="tab"
                  aria-selected={sourceFilter === 'merged'}
                  onClick={() => setSourceFilter(sourceFilter === 'merged' ? 'all' : 'merged')}
                  className={`shrink-0 cursor-pointer rounded-md px-2 py-1 whitespace-nowrap transition-colors ${
                    sourceFilter === 'merged'
                      ? 'bg-sheet font-medium text-ink shadow-[0_0_0_1px_var(--rule)]'
                      : 'text-ink-3 hover:text-ink'
                  }`}
                >
                  Склеенные
                </button>
              )}
            </div>
          )}
        </div>

        <ul className="scroll-thin min-h-0 flex-1 overflow-y-auto px-2 pb-4">
          {filteredChats.length === 0 ? (
            <li className="px-3 py-8 text-center text-[13px] text-ink-3">
              Переписки по фильтру не найдены
            </li>
          ) : (
            filteredChats.map((c, i) => {
              const isActive = c.target_id === activeChat.target_id
              const cSources = getPlatformSourcesFromChat(c)
              return (
                <li key={c.target_id}>
                  <button
                    type="button"
                    data-chat-id={c.target_id}
                    onClick={() => {
                      onSelectChat(c.target_id)
                      setShowListMobile(false)
                    }}
                    className={`flex w-full cursor-pointer gap-3 rounded-lg px-3 py-2.5 text-left transition-colors duration-150 ${
                      isActive ? 'bg-sheet shadow-[0_1px_0_var(--rule)]' : 'hover:bg-sheet/60'
                    }`}
                  >
                    <Avatar initials={initialsForTitle(c.title)} size={38} tone={i} />
                    <div className="min-w-0 flex-1">
                      <div className="flex items-baseline gap-2">
                        <span className="truncate text-[14px] font-medium">{c.title}</span>
                        <span className="ml-auto shrink-0 text-[11.5px] text-ink-3">
                          {formatShortDate(c.last_timestamp_utc)}
                        </span>
                      </div>
                      <div className="mt-0.5 truncate text-[12.5px] text-ink-2">
                        {c.last_preview || formatMessagesCount(c.message_count)}
                      </div>
                      <SourceMark
                        sources={cSources}
                        customPlatforms={customPlatforms}
                        className="mt-1 block"
                      />
                    </div>
                  </button>
                </li>
              )
            })
          )}
        </ul>
      </section>

      {/* Лента активной переписки */}
      <section className="relative flex min-w-0 flex-1 flex-col">
        <header className="flex flex-wrap items-center gap-x-4 gap-y-3 border-b border-rule px-4 py-4 sm:px-8">
          <button
            type="button"
            onClick={() => setShowListMobile(true)}
            aria-label="Все переписки"
            className="-ml-1 grid size-9 shrink-0 cursor-pointer place-items-center rounded-full text-ink-2 hover:bg-sheet-2 lg:hidden"
          >
            <ChevronLeft size={20} />
          </button>

          <div className="min-w-0 flex-1">
            <h1 className="truncate font-serif text-[24px] leading-tight font-medium">
              {activeChat.title}
            </h1>
            <div className="mt-1 flex flex-wrap items-center gap-x-2 text-[12.5px] text-ink-3">
              <span>{formatMessagesCount(activeChat.message_count)}</span>
              {activeSpan && (
                <>
                  <span>·</span>
                  <span>{activeSpan}</span>
                </>
              )}
              <span>·</span>
              <SourceMark sources={activeSources} customPlatforms={customPlatforms} />
            </div>
          </div>

          <div ref={headerActionsRef} className="relative flex items-center gap-1">
            {participants.length > 0 && (
              <button
                type="button"
                data-testid="me-author-picker"
                aria-label="Выбрать, чьи сообщения показывать справа"
                aria-expanded={openPanel === 'me'}
                title={
                  resolvedMeAuthor && resolvedMeAuthor !== ME_NONE_SENTINEL
                    ? `Ваши сообщения справа: ${resolvedMeAuthor}. Нажмите, чтобы поменять сторону.`
                    : 'Выберите себя, чтобы разделить переписку на левую и правую стороны'
                }
                onClick={() => setOpenPanel((p) => (p === 'me' ? 'none' : 'me'))}
                className={`mr-1 inline-flex h-8 max-w-[175px] cursor-pointer items-center gap-1.5 rounded-full border px-2.5 text-[12px] transition-colors duration-150 ${
                  openPanel === 'me'
                    ? 'border-accent bg-accent-soft text-accent'
                    : 'border-rule bg-sheet text-ink-2 hover:border-rule-2 hover:text-ink'
                }`}
              >
                <UserCheck
                  size={13}
                  strokeWidth={1.9}
                  className={
                    resolvedMeAuthor && resolvedMeAuthor !== ME_NONE_SENTINEL
                      ? 'shrink-0 text-accent'
                      : 'shrink-0 text-ink-3'
                  }
                />
                <span className="truncate">
                  {resolvedMeAuthor === ME_NONE_SENTINEL
                    ? 'Все слева'
                    : resolvedMeAuthor
                      ? `Я: ${resolvedMeAuthor}`
                      : 'Кто я?'}
                </span>
              </button>
            )}

            <HeadBtn
              label="Найти в переписке"
              on={openPanel === 'find'}
              onClick={() => setOpenPanel((p) => (p === 'find' ? 'none' : 'find'))}
            >
              <Search size={16} strokeWidth={1.8} />
            </HeadBtn>
            <HeadBtn
              label="Перейти к дате"
              testId="btn-date-jump"
              on={openPanel === 'date'}
              onClick={() => setOpenPanel((p) => (p === 'date' ? 'none' : 'date'))}
            >
              <CalendarDays size={16} strokeWidth={1.8} />
            </HeadBtn>
            <HeadBtn label="Статистика" onClick={() => onOpenStats(activeChat.target_id)}>
              <BarChart3 size={16} strokeWidth={1.8} />
            </HeadBtn>
            <HeadBtn label="Экспорт" onClick={() => onOpenExport(activeChat.target_id)}>
              <ArchiveIcon size={16} strokeWidth={1.8} />
            </HeadBtn>

            {openPanel === 'me' && (
              <div
                data-testid="me-author-popover"
                style={{ transformOrigin: 'top right' }}
                className="cbk-pop-in absolute top-11 right-0 z-30 w-[min(90vw,288px)] rounded-xl border border-rule bg-sheet p-3 text-ink shadow-print"
              >
                <div className="px-1.5 pb-2">
                  <div className="font-serif text-[15px] font-medium">Кто вы в этом чате?</div>
                  <p className="mt-0.5 text-[11.5px] leading-snug text-ink-3">
                    Ваши сообщения будут справа, а собеседника — слева.
                  </p>
                </div>

                {participants.length === 2 && (
                  <button
                    type="button"
                    data-testid="btn-swap-sides"
                    onClick={handleSwapSides}
                    className="mb-2 flex w-full cursor-pointer items-center justify-center gap-2 rounded-lg bg-accent-soft px-3 py-2 text-[12.5px] font-medium text-accent transition-colors hover:brightness-95"
                  >
                    <ArrowLeftRight size={14} />
                    <span>Поменять местами</span>
                  </button>
                )}

                <div className="scroll-thin max-h-52 space-y-0.5 overflow-y-auto">
                  {participants.map((p, i) => {
                    const selected =
                      resolvedMeAuthor != null &&
                      resolvedMeAuthor !== ME_NONE_SENTINEL &&
                      normalizeRu(resolvedMeAuthor) === normalizeRu(p.name)
                    return (
                      <button
                        key={p.name}
                        type="button"
                        onClick={() => handleSelectMeAuthor(p.name)}
                        className={`flex w-full cursor-pointer items-center gap-2.5 rounded-lg px-2 py-1.5 text-left text-[13px] transition-colors ${
                          selected ? 'bg-sheet-2 font-medium text-ink' : 'text-ink-2 hover:bg-sheet-2/70 hover:text-ink'
                        }`}
                      >
                        <Avatar initials={initialsForTitle(p.name)} size={24} tone={i} />
                        <span className="min-w-0 flex-1 truncate">{p.name}</span>
                        {p.count > 0 && (
                          <span className="shrink-0 text-[11px] text-ink-3">{formatNumber(p.count)}</span>
                        )}
                        {selected && <Check size={14} className="shrink-0 text-accent" />}
                      </button>
                    )
                  })}
                </div>

                <div className="mt-2 space-y-0.5 border-t border-rule pt-2">
                  <button
                    type="button"
                    onClick={() => handleSelectMeAuthor(ME_NONE_SENTINEL)}
                    className={`flex w-full cursor-pointer items-center justify-between rounded-lg px-2 py-1.5 text-left text-[12.5px] transition-colors ${
                      resolvedMeAuthor === ME_NONE_SENTINEL
                        ? 'bg-sheet-2 font-medium text-ink'
                        : 'text-ink-2 hover:bg-sheet-2/70 hover:text-ink'
                    }`}
                  >
                    <span>Все слева</span>
                    {resolvedMeAuthor === ME_NONE_SENTINEL && <Check size={14} className="text-accent" />}
                  </button>
                  {activeOverride != null && (
                    <button
                      type="button"
                      onClick={() => handleSelectMeAuthor(null)}
                      className="flex w-full cursor-pointer items-center gap-1.5 rounded-lg px-2 py-1.5 text-left text-[12px] text-ink-3 transition-colors hover:bg-sheet-2/70 hover:text-ink"
                    >
                      <RotateCcw size={12} />
                      <span>Автоопределение</span>
                    </button>
                  )}
                </div>
              </div>
            )}

            {openPanel === 'date' && (
              <div className="absolute top-11 right-0 z-30">
                <DateJump
                  targetId={activeChat.target_id}
                  onJumpToMsg={(msgId) => timelineRef.current?.jumpToMessage(msgId)}
                  onClose={() => setOpenPanel('none')}
                />
              </div>
            )}
          </div>
        </header>

        {openPanel === 'find' && (
          <div className="flex items-center gap-2 border-b border-rule bg-sheet px-4 py-2 sm:px-8">
            <Search size={15} className="shrink-0 text-ink-3" />
            <input
              autoFocus
              value={findQuery}
              onChange={(e) => setFindQuery(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault()
                  stepFind(e.shiftKey ? -1 : 1)
                } else if (e.key === 'Escape') {
                  setOpenPanel('none')
                }
              }}
              placeholder="Найти в переписке (ё = е)…"
              aria-label="Найти в переписке"
              className="min-w-0 flex-1 bg-transparent text-[14px] text-ink outline-none placeholder:text-ink-3"
            />
            {findQuery.trim() && (
              <span className="text-[12.5px] whitespace-nowrap text-ink-3">
                {findLoading
                  ? 'Поиск…'
                  : findHits.length > 0
                    ? `${findIndex + 1} из ${findTotal}`
                    : 'Не найдено'}
              </span>
            )}
            <HeadBtn label="Предыдущее" onClick={() => stepFind(-1)}>
              <ChevronUp size={16} />
            </HeadBtn>
            <HeadBtn label="Следующее" onClick={() => stepFind(1)}>
              <ChevronDown size={16} />
            </HeadBtn>
            <HeadBtn label="Закрыть поиск" onClick={() => setOpenPanel('none')}>
              <X size={16} />
            </HeadBtn>
          </div>
        )}

        <VirtualTimeline
          ref={timelineRef}
          targetId={activeChat.target_id}
          expectedCount={activeChat.message_count}
          isMerged={activeChat.kind === 'group' || activeSources.length > 1}
          chatTitle={activeChat.title}
          resolvedMeAuthor={resolvedMeAuthor}
          customPlatforms={customPlatforms}
          initialJumpMsgId={activeJump?.msgId ?? null}
          initialJumpSeq={activeJump?.seq}
          highlightTerms={findTerms}
          currentFindMsgId={currentFindHit?.msg_id ?? null}
          onTimelineContextDiscovered={handleTimelineContext}
          onToggleFavorite={(id, fav) => void handleToggleFav(id, fav)}
          onOpenLightbox={(entry) =>
            onOpenLightbox({
              ...entry,
              targetId: activeChat.target_id,
            })
          }
        />
      </section>
    </div>
  )
}

function HeadBtn({
  label,
  testId,
  on,
  onClick,
  children,
}: {
  label: string
  testId?: string
  on?: boolean
  onClick?: () => void
  children: React.ReactNode
}) {
  return (
    <button
      type="button"
      data-testid={testId}
      aria-label={label}
      title={label}
      aria-pressed={on}
      onClick={onClick}
      className={`grid size-9 shrink-0 cursor-pointer place-items-center rounded-lg transition-colors duration-150 ${
        on ? 'bg-accent-soft text-accent' : 'text-ink-2 hover:bg-sheet-2 hover:text-ink'
      }`}
    >
      {children}
    </button>
  )
}
