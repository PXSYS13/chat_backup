import React, { useEffect, useMemo, useState } from 'react'
import { ArrowUpRight, Download, FileText, Images, Mic, Play } from 'lucide-react'
import { api } from '../api'
import type { ChatSummary, MediaGalleryItem, MediaGalleryResponse, PlatformMeta } from '../types'
import {
  formatBytes,
  formatDuration,
  formatFullDateTime,
  formatMonthYear,
  formatNumber,
} from '../utils'
import { getPlatformInfo, getPlatformSourcesFromChat } from '../platforms'
import { Button, SourceMark } from '../components/Parts'
import { Lightbox, type LightboxEntry } from '../components/Lightbox'

const KIND_TABS = [
  { id: 'all', label: 'Все' },
  { id: 'photo', label: 'Фото' },
  { id: 'video', label: 'Видео' },
  { id: 'voice', label: 'Голосовые' },
  { id: 'round_video', label: 'Кружки' },
  { id: 'document', label: 'Файлы' },
] as const

const PAGE_LIMIT = 60

export function MediaScreen({
  chats,
  customPlatforms,
  onOpenMessage,
  onToggleFavorite,
}: {
  chats: ChatSummary[]
  customPlatforms?: PlatformMeta[]
  onOpenMessage: (targetId: string, msgId: number) => void
  onToggleFavorite: (msgId: number, currentFav: boolean) => Promise<void>
}) {
  const [targetId, setTargetId] = useState<string>('')
  const [sourceFilter, setSourceFilter] = useState<string>('')
  const [kind, setKind] = useState<string>('all')
  const [items, setItems] = useState<MediaGalleryItem[]>([])
  const [counts, setCounts] = useState<MediaGalleryResponse['counts']>({
    all: 0,
    photo: 0,
    video: 0,
    voice: 0,
    round_video: 0,
    document: 0,
  })
  const [total, setTotal] = useState(0)
  const [loading, setLoading] = useState(true)
  const [loadingMore, setLoadingMore] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [viewerIdx, setViewerIdx] = useState<number | null>(null)
  const [favSet, setFavSet] = useState<Set<number>>(new Set())

  const availablePlatforms = useMemo(() => {
    const countsMap = new Map<string, number>()
    for (const c of chats) {
      for (const s of getPlatformSourcesFromChat(c)) {
        countsMap.set(s, (countsMap.get(s) || 0) + 1)
      }
    }
    return Array.from(countsMap.entries())
      .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
      .map(([slug, count]) => ({ slug, count }))
  }, [chats])

  const filteredChats = useMemo(() => {
    if (!sourceFilter) return chats
    return chats.filter((c) => getPlatformSourcesFromChat(c).includes(sourceFilter))
  }, [chats, sourceFilter])

  // Если выбранный чат не относится к выбранной платформе — сбрасываем выбор чата
  useEffect(() => {
    if (!sourceFilter || !targetId) return
    const ok = filteredChats.some((c) => c.target_id === targetId)
    if (!ok) setTargetId('')
  }, [sourceFilter, targetId, filteredChats])

  useEffect(() => {
    const ctrl = new AbortController()
    setLoading(true)
    setError(null)
    api
      .getMediaGallery(
        {
          target_id: targetId || null,
          source: sourceFilter || null,
          kind,
          offset: 0,
          limit: PAGE_LIMIT,
        },
        ctrl.signal,
      )
      .then((res) => {
        setItems(res.items || [])
        setTotal(res.total || 0)
        if (res.counts) setCounts(res.counts)
      })
      .catch((err) => {
        if ((err as Error).name !== 'AbortError') {
          setError((err as Error).message || 'Не удалось загрузить медиа')
        }
      })
      .finally(() => setLoading(false))
    return () => ctrl.abort()
  }, [targetId, sourceFilter, kind])

  async function loadMore() {
    if (loadingMore || items.length >= total) return
    setLoadingMore(true)
    try {
      const res = await api.getMediaGallery({
        target_id: targetId || null,
        source: sourceFilter || null,
        kind,
        offset: items.length,
        limit: PAGE_LIMIT,
      })
      setItems((prev) => [...prev, ...(res.items || [])])
      setTotal(res.total || 0)
    } catch {
      // ignore
    } finally {
      setLoadingMore(false)
    }
  }

  const visualItems = useMemo(
    () =>
      items.filter(
        (m) => m.kind === 'photo' || m.kind === 'video' || m.kind === 'round_video' || m.kind === 'sticker',
      ),
    [items],
  )

  const lightboxEntries: LightboxEntry[] = useMemo(
    () =>
      visualItems.map((m) => ({
        url: m.url,
        kind: m.kind,
        filename: m.filename,
        caption: m.caption || undefined,
        author: m.author,
        chatTitle: m.chat_title,
        dateLabel: formatFullDateTime(m.timestamp_utc),
        msgId: m.msg_id,
        targetId: m.target_id,
        isFavorite: favSet.has(m.msg_id),
      })),
    [visualItems, favSet],
  )

  const groupedByMonth = useMemo(() => {
    const map = new Map<string, MediaGalleryItem[]>()
    for (const item of items) {
      const key = formatMonthYear(item.timestamp_utc)
      const list = map.get(key)
      if (list) list.push(item)
      else map.set(key, [item])
    }
    return Array.from(map.entries())
  }, [items])

  const isListKind = kind === 'voice' || kind === 'document'

  async function handleViewerToggleFav(msgId: number, currentFav: boolean) {
    await onToggleFavorite(msgId, currentFav)
    setFavSet((prev) => {
      const next = new Set(prev)
      if (currentFav) next.delete(msgId)
      else next.add(msgId)
      return next
    })
  }

  return (
    <div className="relative flex min-h-0 flex-1 flex-col">
      <header className="flex flex-wrap items-center gap-x-4 gap-y-3 border-b border-rule px-5 py-4 sm:px-8 lg:px-10">
        <h1 className="font-serif text-[26px] font-medium tracking-tight">Фото и видео</h1>

        <div className="flex flex-wrap items-center gap-2">
          {availablePlatforms.length > 1 && (
            <select
              value={sourceFilter}
              onChange={(e) => setSourceFilter(e.target.value)}
              aria-label="Выбрать платформу"
              data-testid="media-platform-select"
              className="h-9 max-w-[190px] cursor-pointer rounded-lg border border-rule bg-sheet px-2.5 text-[13.5px] text-ink outline-none focus:border-accent"
            >
              <option value="">Все платформы</option>
              {availablePlatforms.map(({ slug, count }) => {
                const info = getPlatformInfo(slug, customPlatforms)
                return (
                  <option key={slug} value={slug}>
                    {info.label} ({count})
                  </option>
                )
              })}
            </select>
          )}

          <select
            value={targetId}
            onChange={(e) => setTargetId(e.target.value)}
            aria-label="Выбрать переписку"
            className="h-9 max-w-[240px] cursor-pointer rounded-lg border border-rule bg-sheet px-2.5 text-[13.5px] text-ink outline-none focus:border-accent"
          >
            <option value="">Все переписки</option>
            {filteredChats.map((c) => (
              <option key={c.target_id} value={c.target_id}>
                {c.title}
              </option>
            ))}
          </select>
        </div>

        <div
          role="tablist"
          aria-label="Тип медиа"
          className="scroll-thin flex max-w-full overflow-x-auto rounded-lg bg-sheet-2 p-1 text-[13px] xl:ml-auto"
        >
          {KIND_TABS.map((tab) => {
            const cnt = counts[tab.id] ?? 0
            return (
              <button
                key={tab.id}
                role="tab"
                type="button"
                aria-selected={kind === tab.id}
                onClick={() => setKind(tab.id)}
                className={`cursor-pointer rounded-md px-3 py-1.5 whitespace-nowrap transition-colors duration-150 ${
                  kind === tab.id
                    ? 'bg-sheet font-medium text-ink shadow-[0_1px_0_var(--rule)]'
                    : 'text-ink-2 hover:text-ink'
                }`}
              >
                {tab.label}
                {cnt > 0 && <span className="ml-1.5 text-[11.5px] text-ink-3">{formatNumber(cnt)}</span>}
              </button>
            )
          })}
        </div>
      </header>

      <div className="scroll-thin min-h-0 flex-1 overflow-y-auto px-5 pt-2 pb-12 sm:px-8 lg:px-10">
        {loading ? (
          <div className="py-16 text-center text-[14px] text-ink-3">Загрузка галереи…</div>
        ) : error ? (
          <div className="py-16 text-center text-[14px] text-accent">{error}</div>
        ) : items.length === 0 ? (
          <div className="mx-auto max-w-md py-20 text-center">
            <Images size={32} strokeWidth={1.4} className="mx-auto text-ink-3" />
            <p className="mt-4 font-serif text-[22px]">Пока нет файлов этого типа</p>
            <p className="mt-2 text-[14px] leading-relaxed text-ink-2">
              Когда вы загрузите экспорт с медиафайлами, все фото, видео, голосовые и документы появятся здесь по месяцам.
            </p>
          </div>
        ) : (
          <>
            {groupedByMonth.map(([monthLabel, groupItems]) => {
              const groupVisual = groupItems.filter(
                (m) => m.kind === 'photo' || m.kind === 'video' || m.kind === 'round_video' || m.kind === 'sticker',
              )
              const groupNonVisual = groupItems.filter(
                (m) => m.kind !== 'photo' && m.kind !== 'video' && m.kind !== 'round_video' && m.kind !== 'sticker',
              )

              return (
                <section key={monthLabel} className="pt-7">
                  <div className="mb-3 flex items-baseline gap-3">
                    <h2 className="font-serif text-[18px] font-medium">{monthLabel}</h2>
                    <span className="text-[12.5px] text-ink-3">{groupItems.length}</span>
                  </div>

                  {!isListKind && groupVisual.length > 0 && (
                    <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-4 xl:grid-cols-5">
                      {groupVisual.map((m) => {
                        const vIdx = visualItems.indexOf(m)
                        const isVideo = m.kind === 'video' || m.kind === 'round_video'
                        const isRound = m.kind === 'round_video'
                        return (
                          <button
                            key={`${m.msg_id}-${m.stored_relpath}`}
                            type="button"
                            onClick={() => setViewerIdx(vIdx)}
                            aria-label={m.caption || m.filename || 'Открыть медиа'}
                            className="group relative aspect-square cursor-pointer overflow-hidden rounded-md bg-sheet-2 text-left"
                          >
                            {isVideo ? (
                              <video
                                src={m.url}
                                muted
                                playsInline
                                preload="metadata"
                                className={`size-full object-cover transition-transform duration-200 ease-out group-hover:scale-[1.03] ${
                                  isRound ? 'scale-[0.82] rounded-full group-hover:scale-[0.85]' : ''
                                }`}
                              />
                            ) : (
                              <img
                                src={m.url}
                                alt={m.caption || m.filename || ''}
                                loading="lazy"
                                className="size-full object-cover transition-transform duration-200 ease-out group-hover:scale-[1.03]"
                              />
                            )}
                            {isVideo && (
                              <span className="absolute right-2 bottom-2 flex items-center gap-1 rounded-full bg-black/60 px-2 py-0.5 text-[11.5px] font-medium text-white">
                                <Play size={10} fill="currentColor" />
                                {formatDuration(m.duration_sec) || (isRound ? 'Кружок' : 'Видео')}
                              </span>
                            )}
                          </button>
                        )
                      })}
                    </div>
                  )}

                  {groupNonVisual.length > 0 && (
                    <ul className={`${groupVisual.length > 0 ? 'mt-4' : ''} divide-y divide-rule border-t border-b border-rule`}>
                      {groupNonVisual.map((m) => {
                        const isAudio = m.kind === 'voice' || m.kind === 'audio'
                        return (
                          <li
                            key={`${m.msg_id}-${m.stored_relpath}`}
                            className="flex flex-wrap items-center gap-x-4 gap-y-2 py-3"
                          >
                            <span className="grid size-10 shrink-0 place-items-center rounded-lg bg-accent-soft text-accent">
                              {isAudio ? <Mic size={17} /> : <FileText size={17} />}
                            </span>
                            <div className="min-w-0 flex-1">
                              <div className="truncate text-[14px] font-medium text-ink">
                                {isAudio && m.kind === 'voice' ? 'Голосовое сообщение' : m.filename || 'Файл'}
                              </div>
                              <div className="mt-0.5 flex flex-wrap items-center gap-x-2 text-[12px] text-ink-3">
                                <span className="font-medium text-ink-2">{m.author || 'Участник'}</span>
                                <span>·</span>
                                <span>{m.chat_title}</span>
                                <span>·</span>
                                <span>{formatFullDateTime(m.timestamp_utc)}</span>
                                <SourceMark source={m.source} customPlatforms={customPlatforms} />
                                {m.size_bytes ? <span>· {formatBytes(m.size_bytes)}</span> : null}
                              </div>
                              {isAudio && (
                                <audio controls preload="none" src={m.url} className="mt-2 h-8 w-full max-w-md" />
                              )}
                            </div>
                            <div className="flex shrink-0 items-center gap-2">
                              <a
                                href={m.url}
                                download={m.filename || 'file'}
                                className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-rule-2 px-3 text-[12.5px] font-medium text-ink hover:bg-sheet-2"
                              >
                                <Download size={13} /> Скачать
                              </a>
                              <button
                                type="button"
                                onClick={() => onOpenMessage(m.target_id, m.msg_id)}
                                className="inline-flex h-8 cursor-pointer items-center gap-1 rounded-lg px-2.5 text-[12.5px] text-ink-2 hover:bg-sheet-2 hover:text-accent"
                              >
                                В переписке <ArrowUpRight size={13} />
                              </button>
                            </div>
                          </li>
                        )
                      })}
                    </ul>
                  )}
                </section>
              )
            })}

            <div className="pt-10 text-center">
              <p className="text-[13px] text-ink-3">
                Показано {formatNumber(items.length)} из {formatNumber(total)}
              </p>
              {items.length < total && (
                <Button
                  variant="line"
                  size="sm"
                  className="mt-3"
                  disabled={loadingMore}
                  onClick={() => void loadMore()}
                >
                  {loadingMore ? 'Загрузка…' : 'Показать ещё'}
                </Button>
              )}
            </div>
          </>
        )}
      </div>

      <Lightbox
        items={lightboxEntries}
        index={viewerIdx}
        onClose={() => setViewerIdx(null)}
        onIndex={setViewerIdx}
        onOpenMessage={onOpenMessage}
        onToggleFavorite={(msgId, fav) => void handleViewerToggleFav(msgId, fav)}
      />
    </div>
  )
}
