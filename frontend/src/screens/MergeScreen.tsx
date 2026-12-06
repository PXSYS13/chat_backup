import React, { useEffect, useMemo, useState } from 'react'
import { Check, Search, Undo2, X } from 'lucide-react'
import { api } from '../api'
import type { ChatSummary, MergeSuggestion, PlatformMeta, RawChat } from '../types'
import {
  formatMessagesCount,
  formatNumber,
  formatSpanYears,
  initialsForTitle,
  normalizeRu,
} from '../utils'
import {
  getPlatformInfo,
  getPlatformSourcesFromChat,
  normalizePlatformSlug,
  platformStyleVars,
  type PlatformInfo,
} from '../platforms'
import { Avatar, Button, PageHead, SourceMark } from '../components/Parts'

interface AuthorMapRow {
  source: string
  original_author: string
  count: number
  canonical_author: string
}

interface SourceSpanEntry {
  slug: string
  info: PlatformInfo
  minTs: number | null
  maxTs: number | null
  fromPct: number
  toPct: number
}

function yearOf(ts: number): number {
  return new Date(ts * 1000).getFullYear()
}

export function MergeScreen({
  chats,
  rawChats,
  customPlatforms,
  onMerged,
  onUnmerged,
  onNotify,
}: {
  chats: ChatSummary[]
  rawChats: RawChat[]
  customPlatforms?: PlatformMeta[]
  onMerged: (targetId: string, title: string) => Promise<void>
  onUnmerged: () => Promise<void>
  onNotify: (text: string, kind?: 'info' | 'success' | 'error') => void
}) {
  const [suggestions, setSuggestions] = useState<MergeSuggestion[]>([])
  const [dismissedKeys, setDismissedKeys] = useState<Set<string>>(new Set())
  const [loadingSuggestions, setLoadingSuggestions] = useState(true)

  const [pickerQuery, setPickerQuery] = useState('')
  const [pickerSource, setPickerSource] = useState('all')

  const [selectedIds, setSelectedIds] = useState<Set<number>>(new Set())
  const [title, setTitle] = useState('')
  const [authorRows, setAuthorRows] = useState<AuthorMapRow[]>([])
  const [loadingAuthors, setLoadingAuthors] = useState(false)
  const [submitting, setSubmitting] = useState(false)

  async function loadSuggestions() {
    setLoadingSuggestions(true)
    try {
      const res = await api.getMergeSuggestions()
      setSuggestions(res.suggestions || [])
    } catch {
      setSuggestions([])
    } finally {
      setLoadingSuggestions(false)
    }
  }

  useEffect(() => {
    void loadSuggestions()
  }, [rawChats])

  const pickerPlatforms = useMemo(() => {
    const counts = new Map<string, number>()
    for (const c of rawChats) {
      const slug = normalizePlatformSlug(c.source)
      counts.set(slug, (counts.get(slug) || 0) + 1)
    }
    return Array.from(counts.entries())
      .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
      .map(([slug, count]) => ({ slug, count }))
  }, [rawChats])

  const filteredRawChats = useMemo(() => {
    const q = normalizeRu(pickerQuery)
    return rawChats.filter((c) => {
      if (pickerSource !== 'all' && normalizePlatformSlug(c.source) !== pickerSource) {
        return false
      }
      if (!q) return true
      return normalizeRu(c.title).includes(q)
    })
  }, [rawChats, pickerQuery, pickerSource])

  const selectedList = useMemo(
    () => rawChats.filter((c) => selectedIds.has(c.id)),
    [rawChats, selectedIds],
  )

  const selectedIdsSortedKey = useMemo(
    () => Array.from(selectedIds).sort((a, b) => a - b).join(','),
    [selectedIds],
  )

  // Fetch authors whenever selected chats change
  useEffect(() => {
    const ids = Array.from(selectedIds)
    if (ids.length < 2) {
      setAuthorRows([])
      return
    }
    let cancelled = false
    setLoadingAuthors(true)
    Promise.all(ids.map((id) => api.getAuthors(`c:${id}`)))
      .then((lists) => {
        if (cancelled) return
        const rows: AuthorMapRow[] = []
        const seen = new Set<string>()
        const normMap = new Map<string, string>()

        for (const res of lists) {
          for (const a of res.authors || []) {
            if (!a.author) continue
            const key = `${a.source}|${a.author}`
            if (seen.has(key)) continue
            seen.add(key)
            const norm = normalizeRu(a.author)
            if (!normMap.has(norm)) normMap.set(norm, a.author)
            rows.push({
              source: a.source,
              original_author: a.author,
              count: Number(a.count || 0),
              canonical_author: normMap.get(norm) || a.author,
            })
          }
        }
        setAuthorRows(rows)
      })
      .catch(() => {
        if (!cancelled) setAuthorRows([])
      })
      .finally(() => {
        if (!cancelled) setLoadingAuthors(false)
      })
    return () => {
      cancelled = true
    }
  }, [selectedIdsSortedKey, selectedIds])

  // Пропорциональные полосы диапазонов дат и вычисление пересечения по источникам
  const spanSummary = useMemo(() => {
    if (selectedList.length === 0) {
      return {
        entries: [] as SourceSpanEntry[],
        globalMinYear: null as number | null,
        globalMaxYear: null as number | null,
        hasRealSpan: false,
        overlapNote: null as string | null,
      }
    }

    const bySource = new Map<string, { minTs: number | null; maxTs: number | null }>()
    for (const c of selectedList) {
      const slug = normalizePlatformSlug(c.source)
      const first = c.first_timestamp_utc ?? c.last_timestamp_utc ?? null
      const last = c.last_timestamp_utc ?? c.first_timestamp_utc ?? null
      const cur = bySource.get(slug) || { minTs: null, maxTs: null }
      if (first != null && (cur.minTs == null || first < cur.minTs)) cur.minTs = first
      if (last != null && (cur.maxTs == null || last > cur.maxTs)) cur.maxTs = last
      bySource.set(slug, cur)
    }

    let globalMin: number | null = null
    let globalMax: number | null = null
    for (const range of bySource.values()) {
      if (range.minTs != null && (globalMin == null || range.minTs < globalMin)) globalMin = range.minTs
      if (range.maxTs != null && (globalMax == null || range.maxTs > globalMax)) globalMax = range.maxTs
    }

    const hasRealSpan = globalMin != null && globalMax != null && globalMax > globalMin
    const totalSpan = hasRealSpan ? globalMax! - globalMin! : 1

    const entries: SourceSpanEntry[] = Array.from(bySource.entries()).map(([slug, r]) => {
      const info = getPlatformInfo(slug, customPlatforms)
      if (!hasRealSpan || r.minTs == null || r.maxTs == null) {
        return { slug, info, minTs: r.minTs, maxTs: r.maxTs, fromPct: 0, toPct: 100 }
      }
      const rawFrom = ((r.minTs - globalMin!) / totalSpan) * 100
      const rawTo = ((r.maxTs - globalMin!) / totalSpan) * 100
      const fromPct = Math.max(0, Math.min(94, rawFrom))
      const toPct = Math.max(fromPct + 6, Math.min(100, rawTo))
      return { slug, info, minTs: r.minTs, maxTs: r.maxTs, fromPct, toPct }
    })

    // Проверяем пересечение временных интервалов между выбранными чатами/источниками
    let overlapNote: string | null = null
    if (hasRealSpan && selectedList.length >= 2) {
      const intervals = selectedList
        .map((c) => {
          const a = c.first_timestamp_utc ?? c.last_timestamp_utc
          const b = c.last_timestamp_utc ?? c.first_timestamp_utc
          if (a == null || b == null) return null
          return [Math.min(a, b), Math.max(a, b)] as const
        })
        .filter((x): x is readonly [number, number] => x !== null)

      let overlapStart: number | null = null
      let overlapEnd: number | null = null
      for (let i = 0; i < intervals.length; i++) {
        for (let j = i + 1; j < intervals.length; j++) {
          const s = Math.max(intervals[i][0], intervals[j][0])
          const e = Math.min(intervals[i][1], intervals[j][1])
          if (s <= e) {
            if (overlapStart == null || s < overlapStart) overlapStart = s
            if (overlapEnd == null || e > overlapEnd) overlapEnd = e
          }
        }
      }

      if (overlapStart != null && overlapEnd != null) {
        const y1 = yearOf(overlapStart)
        const y2 = yearOf(overlapEnd)
        overlapNote =
          y1 === y2
            ? `Пересекаются: ${y1} год — сообщения встанут в хронологическом порядке.`
            : `Пересекаются: ${y1} — ${y2} — сообщения встанут по времени.`
      } else if (intervals.length >= 2) {
        overlapNote = 'Идут подряд без пересечения — хронология склеится ровно.'
      }
    }

    return {
      entries,
      globalMinYear: globalMin != null ? yearOf(globalMin) : null,
      globalMaxYear: globalMax != null ? yearOf(globalMax) : null,
      hasRealSpan,
      overlapNote,
    }
  }, [selectedList, customPlatforms])

  const allAuthorNames = useMemo(
    () => Array.from(new Set(authorRows.map((r) => r.original_author))),
    [authorRows],
  )

  const visibleSuggestions = useMemo(
    () => suggestions.filter((s) => !dismissedKeys.has(s.chat_ids.join('-'))),
    [suggestions, dismissedKeys],
  )

  const mergedGroups = useMemo(() => chats.filter((c) => c.kind === 'group'), [chats])

  function toggleChat(chatId: number) {
    setSelectedIds((prev) => {
      const next = new Set(prev)
      if (next.has(chatId)) next.delete(chatId)
      else next.add(chatId)
      if (next.size >= 2 && !title.trim()) {
        const first = rawChats.find((c) => next.has(c.id))
        if (first) setTitle(first.title)
      }
      return next
    })
  }

  function applySuggestion(sug: MergeSuggestion) {
    setSelectedIds(new Set(sug.chat_ids.map(Number)))
    setTitle(sug.suggested_title || '')
  }

  async function handleSubmitMerge() {
    const ids = Array.from(selectedIds)
    const cleanTitle = title.trim()
    if (ids.length < 2) {
      onNotify('Выберите минимум два чата для объединения', 'error')
      return
    }
    if (!cleanTitle) {
      onNotify('Укажите название для объединённой переписки', 'error')
      return
    }
    setSubmitting(true)
    try {
      const mapping = authorRows
        .filter((r) => r.canonical_author.trim())
        .map((r) => ({
          source: r.source,
          original_author: r.original_author,
          canonical_author: r.canonical_author.trim(),
        }))
      const res = await api.mergeChats({
        chat_ids: ids,
        title: cleanTitle,
        author_mapping: mapping,
      })
      setSelectedIds(new Set())
      setTitle('')
      setAuthorRows([])
      await onMerged(res.target_id, cleanTitle)
      void loadSuggestions()
    } catch (err) {
      onNotify((err as Error).message || 'Не удалось объединить переписки', 'error')
    } finally {
      setSubmitting(false)
    }
  }

  async function handleUnmerge(groupId: number, groupTitle: string) {
    try {
      await api.unmergeGroup(groupId)
      onNotify(`Переписка «${groupTitle}» разъединена`, 'success')
      await onUnmerged()
      void loadSuggestions()
    } catch (err) {
      onNotify((err as Error).message || 'Не удалось разъединить переписку', 'error')
    }
  }

  const combinedMessages = selectedList.reduce((acc, c) => acc + Number(c.message_count || 0), 0)

  return (
    <div className="scroll-thin min-h-0 flex-1 overflow-y-auto">
      <PageHead
        title="Объединить переписки"
        lead="Общались с человеком в разных мессенджерах или аккаунтах? Соберите все истории в одну хронологическую ленту. Исходные чаты остаются — объединение можно отменить."
      />

      <div className="mx-auto max-w-[1040px] px-5 py-8 sm:px-8 lg:px-10">
        {/* Автоматические предложения */}
        {!loadingSuggestions && visibleSuggestions.length > 0 && (
          <section className="mb-10">
            <h2 className="font-serif text-[15px] italic text-ink-2">Похоже, это один человек</h2>
            <div className="mt-3 space-y-3">
              {visibleSuggestions.map((sug, i) => {
                const key = sug.chat_ids.join('-')
                const pairTitle =
                  sug.chats && sug.chats.length >= 2
                    ? `«${sug.chats[0].title}» и «${sug.chats[1].title}»`
                    : sug.suggested_title
                const sugSources = (sug.chats || []).map((c) => c.source).filter(Boolean)
                const pct = Math.round((sug.score || 0) * 100)
                return (
                  <div
                    key={key}
                    className="flex flex-wrap items-center gap-x-5 gap-y-3 rounded-xl bg-sheet px-5 py-4 shadow-[0_1px_0_var(--rule)]"
                  >
                    <Avatar initials={initialsForTitle(sug.suggested_title)} size={40} tone={i} />
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="text-[15px] font-medium">{pairTitle}</span>
                        {sugSources.length > 0 && (
                          <SourceMark sources={sugSources} customPlatforms={customPlatforms} />
                        )}
                      </div>
                      <div className="mt-0.5 text-[13px] text-ink-2">
                        {sug.reason} · совпадение {pct}%
                      </div>
                    </div>
                    <div className="flex gap-2">
                      <Button
                        variant="quiet"
                        size="sm"
                        onClick={() => setDismissedKeys((prev) => new Set(prev).add(key))}
                      >
                        Не то
                      </Button>
                      <Button size="sm" onClick={() => applySuggestion(sug)}>
                        Выбрать эту пару
                      </Button>
                    </div>
                  </div>
                )
              })}
            </div>
          </section>
        )}

        <div className="grid gap-10 lg:grid-cols-[1fr_340px]">
          <div className="min-w-0">
            <h2 className="font-serif text-[19px] font-medium">Что объединяем</h2>
            {rawChats.length === 0 ? (
              <p className="mt-3 text-[14px] text-ink-3">
                Сначала импортируйте хотя бы две переписки из любых поддерживаемых сервисов.
              </p>
            ) : (
              <>
                {/* Быстрый поиск и фильтр по платформе */}
                {(rawChats.length > 4 || pickerPlatforms.length > 1) && (
                  <div className="mt-3 flex flex-wrap items-center gap-2">
                    <label className="flex h-9 min-w-[180px] flex-1 items-center gap-2 rounded-lg bg-sheet-2 px-3 text-ink-3">
                      <Search size={14} />
                      <input
                        value={pickerQuery}
                        onChange={(e) => setPickerQuery(e.target.value)}
                        placeholder="Найти переписку…"
                        aria-label="Поиск переписок для объединения"
                        className="min-w-0 flex-1 bg-transparent text-[13px] text-ink outline-none placeholder:text-ink-3"
                      />
                      {pickerQuery && (
                        <button
                          type="button"
                          aria-label="Очистить поиск"
                          onClick={() => setPickerQuery('')}
                          className="cursor-pointer text-ink-3 hover:text-ink"
                        >
                          <X size={13} />
                        </button>
                      )}
                    </label>
                    {pickerPlatforms.length > 1 && (
                      <div className="flex flex-wrap gap-1 text-[11.5px]">
                        <button
                          type="button"
                          onClick={() => setPickerSource('all')}
                          className={`cursor-pointer rounded-md px-2 py-1 transition-colors ${
                            pickerSource === 'all'
                              ? 'bg-sheet font-medium text-ink shadow-[0_0_0_1px_var(--rule)]'
                              : 'text-ink-3 hover:text-ink'
                          }`}
                        >
                          Все
                        </button>
                        {pickerPlatforms.map(({ slug }) => {
                          const info = getPlatformInfo(slug, customPlatforms)
                          const active = pickerSource === slug
                          return (
                            <button
                              key={slug}
                              type="button"
                              onClick={() => setPickerSource(active ? 'all' : slug)}
                              className={`cursor-pointer rounded-md px-2 py-1 transition-colors ${
                                active
                                  ? 'bg-sheet font-medium text-ink shadow-[0_0_0_1px_var(--rule)]'
                                  : 'text-ink-3 hover:text-ink'
                              }`}
                            >
                              {info.shortLabel}
                            </button>
                          )
                        })}
                      </div>
                    )}
                  </div>
                )}

                <ul className="mt-3 border-t border-rule">
                  {filteredRawChats.length === 0 ? (
                    <li className="py-6 text-center text-[13px] text-ink-3">
                      Нет переписок по выбранному фильтру
                    </li>
                  ) : (
                    filteredRawChats.map((c) => {
                      const on = selectedIds.has(c.id)
                      const span = formatSpanYears(c.first_timestamp_utc, c.last_timestamp_utc)
                      return (
                        <li key={c.id}>
                          <button
                            type="button"
                            onClick={() => toggleChat(c.id)}
                            className="flex w-full cursor-pointer items-center gap-3 border-b border-rule py-3 text-left transition-colors hover:bg-sheet/50"
                          >
                            <span
                              className={`grid size-5 shrink-0 place-items-center rounded border transition-colors ${
                                on ? 'border-accent bg-accent text-accent-ink' : 'border-rule-2 bg-sheet'
                              }`}
                            >
                              {on && <Check size={13} strokeWidth={2.6} />}
                            </span>
                            <div className="min-w-0 flex-1">
                              <div className="truncate text-[14px] font-medium">
                                {c.title}
                                {c.merged_group_id != null && (
                                  <span className="ml-2 text-[12px] font-normal text-ink-3">
                                    (уже в группе)
                                  </span>
                                )}
                              </div>
                              {span && <div className="text-[11.5px] text-ink-3">{span}</div>}
                            </div>
                            <SourceMark source={c.source} customPlatforms={customPlatforms} />
                            <span className="hidden w-28 text-right text-[12.5px] text-ink-3 sm:block">
                              {formatNumber(c.message_count)} сообщ.
                            </span>
                          </button>
                        </li>
                      )
                    })
                  )}
                </ul>
              </>
            )}

            {/* Кто есть кто — сопоставление авторов */}
            {selectedIds.size >= 2 && (
              <div className="mt-10">
                <h2 className="font-serif text-[19px] font-medium">Кто есть кто</h2>
                <p className="mt-1 text-[13px] text-ink-2">
                  Одно имя для одного человека — так статистика и поиск не раздвоятся.
                </p>

                {loadingAuthors ? (
                  <p className="mt-4 text-[13px] text-ink-3">Загрузка списка авторов…</p>
                ) : authorRows.length === 0 ? (
                  <p className="mt-4 text-[13px] text-ink-3">В выбранных чатах не найдены авторы.</p>
                ) : (
                  <>
                    <datalist id="merge-author-datalist">
                      {allAuthorNames.map((n) => (
                        <option key={n} value={n} />
                      ))}
                    </datalist>
                    <table className="mt-4 w-full text-left text-[13.5px]">
                      <thead className="text-[12px] text-ink-3">
                        <tr className="border-b border-rule">
                          <th className="py-2 font-normal">В экспорте</th>
                          <th className="hidden py-2 font-normal sm:table-cell">Сообщений</th>
                          <th className="py-2 font-normal">Показывать как</th>
                        </tr>
                      </thead>
                      <tbody>
                        {authorRows.map((row, idx) => (
                          <tr key={`${row.source}-${row.original_author}`} className="border-b border-rule">
                            <td className="py-2.5 pr-3">
                              <div>{row.original_author}</div>
                              <SourceMark source={row.source} customPlatforms={customPlatforms} />
                            </td>
                            <td className="hidden py-2.5 pr-3 text-ink-2 sm:table-cell">
                              {formatNumber(row.count)}
                            </td>
                            <td className="py-2.5">
                              <input
                                list="merge-author-datalist"
                                value={row.canonical_author}
                                onChange={(e) => {
                                  const val = e.target.value
                                  setAuthorRows((prev) =>
                                    prev.map((r, i) => (i === idx ? { ...r, canonical_author: val } : r)),
                                  )
                                }}
                                aria-label={`Отображать ${row.original_author} как`}
                                className="h-9 w-full rounded-lg border border-rule bg-sheet px-2.5 text-[13.5px] text-ink outline-none focus:border-accent"
                              />
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </>
                )}
              </div>
            )}
          </div>

          {/* Правая колонка: итог с пропорциональной шкалой дат */}
          <aside className="lg:border-l lg:border-rule lg:pl-8">
            <h2 className="font-serif text-[19px] font-medium">Получится</h2>
            <label className="mt-4 block">
              <span className="text-[12.5px] text-ink-3">Название объединённой переписки</span>
              <input
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                placeholder="Например: Мама"
                className="mt-1.5 h-10 w-full rounded-lg border border-rule bg-sheet px-3 font-serif text-[16px] text-ink outline-none focus:border-accent placeholder:font-sans placeholder:text-[13.5px] placeholder:text-ink-3"
              />
            </label>

            {spanSummary.entries.length > 0 && (
              <div className="mt-6 space-y-2.5" data-testid="merge-span-bars">
                {spanSummary.entries.map((entry) => (
                  <SpanBar
                    key={entry.slug}
                    label={entry.info.label}
                    from={entry.fromPct}
                    to={entry.toPct}
                    platformInfo={entry.info}
                  />
                ))}
                {selectedList.length >= 2 && (
                  <SpanBar label="Вместе" from={0} to={100} accent />
                )}
                {spanSummary.hasRealSpan &&
                  spanSummary.globalMinYear != null &&
                  spanSummary.globalMaxYear != null && (
                    <div className="flex justify-between pl-[88px] text-[11px] text-ink-3">
                      <span>{spanSummary.globalMinYear}</span>
                      <span>{spanSummary.globalMaxYear}</span>
                    </div>
                  )}
              </div>
            )}

            <p className="mt-4 text-[13px] leading-relaxed text-ink-2">
              {selectedList.length < 2 ? (
                'Выберите как минимум две переписки слева, чтобы собрать их в одну хронологическую ленту.'
              ) : (
                <>
                  {formatMessagesCount(combinedMessages)} из {selectedList.length} переписок в одной ленте.
                  {spanSummary.overlapNote ? ` ${spanSummary.overlapNote}` : ''}
                </>
              )}
            </p>

            <Button
              className="mt-6 w-full"
              disabled={selectedIds.size < 2 || !title.trim() || submitting}
              onClick={() => void handleSubmitMerge()}
            >
              {submitting ? 'Объединяем…' : 'Объединить'}
            </Button>
          </aside>
        </div>

        {/* Уже объединённые */}
        <section className="mt-14">
          <h2 className="border-b border-rule pb-2 font-serif text-[19px] font-medium">Уже объединены</h2>
          {mergedGroups.length === 0 ? (
            <p className="py-5 text-[13.5px] text-ink-3">Пока нет объединённых переписок.</p>
          ) : (
            mergedGroups.map((g) => (
              <div
                key={g.target_id}
                className="flex flex-wrap items-center gap-x-4 gap-y-2 border-b border-rule py-3.5"
              >
                <span className="text-[14px] font-medium">{g.title}</span>
                <SourceMark
                  sources={getPlatformSourcesFromChat(g)}
                  customPlatforms={customPlatforms}
                />
                <span className="text-[12.5px] text-ink-3">
                  {formatMessagesCount(g.message_count)} · чатов: {(g.member_chat_ids || []).length}
                </span>
                <Button
                  variant="quiet"
                  size="sm"
                  className="ml-auto"
                  onClick={() => void handleUnmerge(g.id, g.title)}
                >
                  <Undo2 size={14} />
                  Разъединить
                </Button>
              </div>
            ))
          )}
        </section>
      </div>
    </div>
  )
}

function SpanBar({
  label,
  from,
  to,
  platformInfo,
  accent,
}: {
  label: string
  from: number
  to: number
  platformInfo?: PlatformInfo
  accent?: boolean
}) {
  const safeFrom = Math.max(0, Math.min(96, from))
  const safeTo = Math.max(safeFrom + 4, Math.min(100, to))
  const posStyle: React.CSSProperties = {
    left: `${safeFrom}%`,
    width: `${safeTo - safeFrom}%`,
  }

  return (
    <div className="flex items-center gap-3">
      <span className="w-[76px] shrink-0 truncate text-[12px] text-ink-2" title={label}>
        {label}
      </span>
      <div className="relative h-2 flex-1 overflow-hidden rounded-full bg-sheet-2">
        {accent ? (
          <div className="absolute inset-y-0 rounded-full bg-accent" style={posStyle} />
        ) : platformInfo?.isCustom ? (
          <div
            className="cbk-src-dot absolute inset-y-0 rounded-full"
            style={{
              ...posStyle,
              ...(platformStyleVars(platformInfo) as React.CSSProperties),
            }}
          />
        ) : (
          <div
            className="absolute inset-y-0 rounded-full"
            style={{
              ...posStyle,
              backgroundColor: platformInfo?.colorCss || 'var(--rule-2)',
            }}
          />
        )}
      </div>
    </div>
  )
}
