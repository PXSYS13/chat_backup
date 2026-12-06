import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Search, X } from 'lucide-react'
import { api } from '../api'
import type { AuthorInfo, ChatSummary, PlatformMeta, SearchHit } from '../types'
import {
  encodeMediaUrl,
  formatChatsCount,
  formatMessagesCount,
  formatNumber,
  formatShortDate,
  formatTimeHM,
  pluralRu,
} from '../utils'
import { getPlatformInfo, getPlatformSourcesFromChat, platformStyleVars } from '../platforms'
import { Button, HighlightText, SourceMark } from '../components/Parts'

const FILTER_TYPES: { id: string; label: string }[] = [
  { id: '', label: 'Все' },
  { id: 'photo', label: 'Фото' },
  { id: 'video', label: 'Видео' },
  { id: 'voice', label: 'Голосовые' },
  { id: 'round_video', label: 'Кружки' },
  { id: 'link', label: 'Ссылки' },
  { id: 'file', label: 'Файлы' },
  { id: 'sticker', label: 'Стикеры' },
  { id: 'poll', label: 'Опросы' },
  { id: 'location', label: 'Геолокация' },
]

export function SearchScreen({
  chats,
  initialQuery,
  activeTargetId,
  customPlatforms,
  onOpenMessage,
}: {
  chats: ChatSummary[]
  initialQuery?: string
  activeTargetId: string | null
  customPlatforms?: PlatformMeta[]
  onOpenMessage: (targetId: string, msgId: number) => void
}) {
  const [query, setQuery] = useState(initialQuery || '')
  const [scope, setScope] = useState<'all' | 'one'>('all')
  const [selectedTarget, setSelectedTarget] = useState<string>(activeTargetId || chats[0]?.target_id || '')
  const [sourceFilter, setSourceFilter] = useState('')
  const [author, setAuthor] = useState('')
  const [dateFrom, setDateFrom] = useState('')
  const [dateTo, setDateTo] = useState('')
  const [filterType, setFilterType] = useState('')

  const [authors, setAuthors] = useState<AuthorInfo[]>([])
  const [items, setItems] = useState<SearchHit[]>([])
  const [total, setTotal] = useState(0)
  const [loading, setLoading] = useState(false)
  const [loadingMore, setLoadingMore] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [hasSearched, setHasSearched] = useState(false)

  const inputRef = useRef<HTMLInputElement | null>(null)

  const chatsByTarget = useMemo(() => {
    const map = new Map<string, ChatSummary>()
    for (const c of chats) map.set(c.target_id, c)
    return map
  }, [chats])

  const availablePlatforms = useMemo(() => {
    const counts = new Map<string, number>()
    for (const c of chats) {
      for (const s of getPlatformSourcesFromChat(c)) {
        counts.set(s, (counts.get(s) || 0) + 1)
      }
    }
    return Array.from(counts.entries())
      .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
      .map(([slug, count]) => ({ slug, count }))
  }, [chats])

  useEffect(() => {
    if (initialQuery != null && initialQuery !== '') {
      setQuery(initialQuery)
    }
  }, [initialQuery])

  useEffect(() => {
    if (!selectedTarget && chats.length > 0) {
      setSelectedTarget(activeTargetId || chats[0].target_id)
    }
  }, [chats, activeTargetId, selectedTarget])

  // Load authors for current scope
  useEffect(() => {
    const scopeTarget = scope === 'one' && selectedTarget ? selectedTarget : null
    api
      .getAuthors(scopeTarget)
      .then((res) => setAuthors(res.authors || []))
      .catch(() => setAuthors([]))
  }, [scope, selectedTarget])

  const aggregatedAuthors = useMemo(() => {
    const map = new Map<string, number>()
    for (const a of authors) {
      const name = a.canonical_author || a.author
      if (!name) continue
      map.set(name, (map.get(name) || 0) + Number(a.count || 0))
    }
    return Array.from(map.entries()).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
  }, [authors])

  const hasAnyFilter = Boolean(
    query.trim() ||
      (scope === 'one' && selectedTarget) ||
      sourceFilter ||
      author ||
      dateFrom ||
      dateTo ||
      filterType,
  )

  useEffect(() => {
    if (!hasAnyFilter) {
      setItems([])
      setTotal(0)
      setHasSearched(false)
      setError(null)
      return
    }

    const ctrl = new AbortController()
    const timer = window.setTimeout(async () => {
      setLoading(true)
      setError(null)
      try {
        const res = await api.search(
          {
            q: query.trim() || undefined,
            target_id: scope === 'one' && selectedTarget ? selectedTarget : null,
            source: sourceFilter || null,
            author: author || null,
            date_from: dateFrom || null,
            date_to: dateTo || null,
            type: filterType || null,
            offset: 0,
            limit: 50,
          },
          ctrl.signal,
        )
        setItems(res.items || [])
        setTotal(res.total || 0)
        setHasSearched(true)
      } catch (err) {
        if ((err as Error).name !== 'AbortError') {
          setError((err as Error).message || 'Ошибка поиска')
        }
      } finally {
        setLoading(false)
      }
    }, 220)

    return () => {
      window.clearTimeout(timer)
      ctrl.abort()
    }
  }, [query, scope, selectedTarget, sourceFilter, author, dateFrom, dateTo, filterType, hasAnyFilter])

  async function loadMore() {
    if (loadingMore || items.length >= total) return
    setLoadingMore(true)
    try {
      const res = await api.search({
        q: query.trim() || undefined,
        target_id: scope === 'one' && selectedTarget ? selectedTarget : null,
        source: sourceFilter || null,
        author: author || null,
        date_from: dateFrom || null,
        date_to: dateTo || null,
        type: filterType || null,
        offset: items.length,
        limit: 50,
      })
      setItems((prev) => [...prev, ...(res.items || [])])
      setTotal(res.total || 0)
    } catch {
      // ignore
    } finally {
      setLoadingMore(false)
    }
  }

  // Group search results by chat target_id preserving newest-first group ordering
  const groupedHits = useMemo(() => {
    const groups = new Map<
      string,
      { targetId: string; chatTitle: string; source: string; sources: string[]; isMerged: boolean; hits: SearchHit[] }
    >()
    for (const h of items) {
      const existing = groups.get(h.target_id)
      if (existing) {
        existing.hits.push(h)
        if (h.source && !existing.sources.includes(h.source)) {
          existing.sources.push(h.source)
        }
      } else {
        const chatMeta = chatsByTarget.get(h.target_id)
        const sources = chatMeta
          ? getPlatformSourcesFromChat(chatMeta)
          : h.source
            ? [h.source]
            : []
        const isMerged = h.target_id.startsWith('g:') || sources.length > 1
        groups.set(h.target_id, {
          targetId: h.target_id,
          chatTitle: h.chat_title || chatMeta?.title || 'Переписка',
          source: isMerged ? 'merged' : h.source,
          sources,
          isMerged,
          hits: [h],
        })
      }
    }
    return Array.from(groups.values())
  }, [items, chatsByTarget])

  function resetFilters() {
    setScope('all')
    setSourceFilter('')
    setAuthor('')
    setDateFrom('')
    setDateTo('')
    setFilterType('')
  }

  const hasSidebarFilter = Boolean(
    scope === 'one' || sourceFilter || author || dateFrom || dateTo || filterType,
  )

  return (
    <div className="scroll-thin min-h-0 flex-1 overflow-y-auto">
      <div className="border-b border-rule px-5 pt-6 pb-5 sm:px-8 lg:px-10 lg:pt-9">
        <label className="flex items-center gap-3 border-b-2 border-ink pb-2">
          <Search size={22} strokeWidth={1.6} className="shrink-0 text-ink-3" />
          <input
            ref={inputRef}
            autoFocus
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Слово, фраза, имя…"
            aria-label="Поиск по архиву"
            data-testid="search-query-input"
            className="min-w-0 flex-1 bg-transparent font-serif text-[24px] text-ink outline-none placeholder:text-ink-3 sm:text-[30px]"
          />
          {query && (
            <button
              type="button"
              aria-label="Очистить запрос"
              onClick={() => {
                setQuery('')
                inputRef.current?.focus()
              }}
              className="grid size-8 shrink-0 cursor-pointer place-items-center rounded-full text-ink-3 hover:bg-sheet-2 hover:text-ink"
            >
              <X size={16} />
            </button>
          )}
          <kbd className="hidden rounded border border-rule-2 px-1.5 py-0.5 text-[11px] text-ink-3 sm:block">
            Ctrl K
          </kbd>
        </label>
        <p className="mt-3 text-[13px] text-ink-3">
          Ищет по {chats.length > 0 ? `всем ${formatChatsCount(chats.length)}` : 'всему архиву'}. Буквы «ё» и «е»
          считаются одинаковыми.
        </p>
      </div>

      <div className="flex flex-col-reverse gap-8 px-5 py-6 sm:px-8 lg:flex-row lg:gap-12 lg:px-10">
        <section className="min-w-0 flex-1">
          {error ? (
            <div className="py-12 text-[14px] text-accent">{error}</div>
          ) : loading ? (
            <div className="py-12 text-[14px] text-ink-3">Ищем по архиву…</div>
          ) : !hasSearched ? (
            <div className="py-14">
              <p className="font-serif text-[22px] text-ink">Введите слово или выберите фильтр</p>
              <p className="mt-2 max-w-md text-[14px] leading-relaxed text-ink-2">
                Можно искать по тексту сообщений, платформе, имени автора, периоду дат или типу вложений — фото,
                голосовым, ссылкам и опросам.
              </p>
            </div>
          ) : items.length === 0 ? (
            <div className="py-14">
              <p className="font-serif text-[22px]">Ничего не нашлось</p>
              <p className="mt-2 max-w-md text-[14px] leading-relaxed text-ink-2">
                Попробуйте убрать фильтр по датам или платформе либо поискать по всему архиву, а не только в одной
                переписке.
              </p>
              {hasSidebarFilter && (
                <Button variant="line" size="sm" className="mt-4" onClick={resetFilters}>
                  Сбросить фильтры
                </Button>
              )}
            </div>
          ) : (
            <>
              <div className="mb-4 text-[13px] text-ink-3">
                <span className="font-medium text-ink">{formatMessagesCount(total)}</span> в{' '}
                {groupedHits.length} {pluralRu(groupedHits.length, 'переписке', 'переписках', 'переписках')}
              </div>

              {groupedHits.map((g) => (
                <div key={g.targetId} className="border-t border-rule pt-4 pb-6">
                  <div className="mb-3 flex items-baseline gap-3">
                    <h2 className="font-serif text-[18px] font-medium">{g.chatTitle}</h2>
                    <SourceMark
                      sources={g.sources}
                      source={g.source}
                      customPlatforms={customPlatforms}
                    />
                    <span className="ml-auto text-[12px] text-ink-3">
                      {g.hits.length}{' '}
                      {pluralRu(g.hits.length, 'совпадение', 'совпадения', 'совпадений')}
                    </span>
                  </div>

                  <ul className="space-y-1">
                    {g.hits.map((h) => {
                      const terms =
                        h.match_terms && h.match_terms.length > 0
                          ? h.match_terms
                          : query.trim()
                            ? query.trim().split(/\s+/)
                            : []
                      const firstPhoto = (h.media || []).find(
                        (m) => m.kind === 'photo' && !m.missing && m.stored_relpath,
                      )
                      return (
                        <li key={h.msg_id}>
                          <button
                            type="button"
                            onClick={() => onOpenMessage(h.target_id, h.msg_id)}
                            className="-mx-3 flex w-[calc(100%+1.5rem)] cursor-pointer gap-4 rounded-lg px-3 py-2.5 text-left transition-colors duration-150 hover:bg-sheet"
                          >
                            <div className="w-24 shrink-0 pt-0.5 text-[12px] leading-tight text-ink-3">
                              <div>{formatShortDate(h.timestamp_utc)}</div>
                              <div>{formatTimeHM(h.timestamp_utc)}</div>
                              {g.isMerged && h.source && (
                                <SourceMark
                                  source={h.source}
                                  customPlatforms={customPlatforms}
                                  compact
                                  className="mt-1 block opacity-85"
                                />
                              )}
                            </div>
                            <div className="min-w-0 flex-1 text-[14px] leading-relaxed">
                              {h.author && <span className="font-medium text-ink-2">{h.author}: </span>}
                              <HighlightText text={h.snippet || h.text || '[Медиа]'} terms={terms} />
                            </div>
                            {firstPhoto?.stored_relpath && (
                              <img
                                src={encodeMediaUrl(firstPhoto.stored_relpath)}
                                alt=""
                                loading="lazy"
                                className="size-12 shrink-0 rounded bg-sheet-2 object-cover"
                              />
                            )}
                          </button>
                        </li>
                      )
                    })}
                  </ul>
                </div>
              ))}

              {items.length < total && (
                <div className="pt-2">
                  <Button variant="line" size="sm" disabled={loadingMore} onClick={() => void loadMore()}>
                    {loadingMore
                      ? 'Загрузка…'
                      : `Показать ещё (${formatNumber(total - items.length)} осталось)`}
                  </Button>
                </div>
              )}
            </>
          )}
        </section>

        <aside className="shrink-0 lg:w-[260px]">
          <div className="space-y-6 lg:sticky lg:top-0">
            <FilterBlock title="Где искать">
              <div className="grid grid-cols-2 rounded-lg bg-sheet-2 p-1 text-[13px]">
                <button
                  type="button"
                  onClick={() => setScope('all')}
                  className={`cursor-pointer rounded-md py-1.5 transition-colors ${
                    scope === 'all' ? 'bg-sheet font-medium text-ink shadow-[0_1px_0_var(--rule)]' : 'text-ink-2'
                  }`}
                >
                  Весь архив
                </button>
                <button
                  type="button"
                  disabled={chats.length === 0}
                  onClick={() => setScope('one')}
                  className={`cursor-pointer rounded-md py-1.5 transition-colors disabled:opacity-40 ${
                    scope === 'one' ? 'bg-sheet font-medium text-ink shadow-[0_1px_0_var(--rule)]' : 'text-ink-2'
                  }`}
                >
                  Одна переписка
                </button>
              </div>
              {scope === 'one' && chats.length > 0 && (
                <select
                  value={selectedTarget}
                  onChange={(e) => setSelectedTarget(e.target.value)}
                  aria-label="Переписка для поиска"
                  className="mt-2 h-9 w-full rounded-lg border border-rule bg-sheet px-2.5 text-[13.5px] text-ink"
                >
                  {chats.map((c) => (
                    <option key={c.target_id} value={c.target_id}>
                      {c.title}
                    </option>
                  ))}
                </select>
              )}
            </FilterBlock>

            {availablePlatforms.length > 1 && (
              <FilterBlock title="Платформа">
                <div className="flex flex-wrap gap-1.5" data-testid="search-platform-filter">
                  <button
                    type="button"
                    onClick={() => setSourceFilter('')}
                    className={`flex cursor-pointer items-center gap-1 rounded-full border px-2.5 py-1 text-[12.5px] transition-colors duration-150 ${
                      sourceFilter === ''
                        ? 'border-accent bg-accent-soft text-accent'
                        : 'border-rule text-ink-2 hover:border-rule-2 hover:text-ink'
                    }`}
                  >
                    Все
                  </button>
                  {availablePlatforms.map(({ slug }) => {
                    const info = getPlatformInfo(slug, customPlatforms)
                    const active = sourceFilter === slug
                    return (
                      <button
                        key={slug}
                        type="button"
                        onClick={() => setSourceFilter(active ? '' : slug)}
                        className={`flex cursor-pointer items-center gap-1.5 rounded-full border px-2.5 py-1 text-[12.5px] transition-colors duration-150 ${
                          active
                            ? 'border-accent bg-accent-soft text-accent'
                            : 'border-rule text-ink-2 hover:border-rule-2 hover:text-ink'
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
                        <span>{info.label}</span>
                        {active && <X size={12} />}
                      </button>
                    )
                  })}
                </div>
              </FilterBlock>
            )}

            <FilterBlock title="Автор">
              <select
                value={author}
                onChange={(e) => setAuthor(e.target.value)}
                aria-label="Фильтр по автору"
                className="h-9 w-full rounded-lg border border-rule bg-sheet px-2.5 text-[13.5px] text-ink"
              >
                <option value="">Все авторы</option>
                {aggregatedAuthors.map(([name, cnt]) => (
                  <option key={name} value={name}>
                    {name} ({formatNumber(cnt)})
                  </option>
                ))}
              </select>
            </FilterBlock>

            <FilterBlock title="Период">
              <div className="space-y-2">
                <input
                  type="date"
                  value={dateFrom}
                  onChange={(e) => setDateFrom(e.target.value)}
                  aria-label="С даты"
                  className="h-9 w-full rounded-lg border border-rule bg-sheet px-2.5 text-[13px] text-ink"
                />
                <input
                  type="date"
                  value={dateTo}
                  onChange={(e) => setDateTo(e.target.value)}
                  aria-label="По дату"
                  className="h-9 w-full rounded-lg border border-rule bg-sheet px-2.5 text-[13px] text-ink"
                />
              </div>
            </FilterBlock>

            <FilterBlock title="Что в сообщении">
              <div className="flex flex-wrap gap-1.5">
                {FILTER_TYPES.map((t) => {
                  const active = filterType === t.id
                  return (
                    <button
                      key={t.id || 'all'}
                      type="button"
                      onClick={() => setFilterType(active && t.id !== '' ? '' : t.id)}
                      className={`flex cursor-pointer items-center gap-1 rounded-full border px-2.5 py-1 text-[12.5px] transition-colors duration-150 ${
                        active
                          ? 'border-accent bg-accent-soft text-accent'
                          : 'border-rule text-ink-2 hover:border-rule-2 hover:text-ink'
                      }`}
                    >
                      {t.label}
                      {active && t.id !== '' && <X size={12} />}
                    </button>
                  )
                })}
              </div>
            </FilterBlock>

            {hasSidebarFilter && (
              <button
                type="button"
                onClick={resetFilters}
                className="cursor-pointer text-[13px] text-accent underline-offset-4 hover:underline"
              >
                Сбросить все фильтры
              </button>
            )}
          </div>
        </aside>
      </div>
    </div>
  )
}

function FilterBlock({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div>
      <div className="mb-2 font-serif text-[13.5px] italic text-ink-2">{title}</div>
      {children}
    </div>
  )
}
