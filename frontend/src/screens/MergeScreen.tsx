import React, { useEffect, useMemo, useState } from 'react'
import { Check, Undo2 } from 'lucide-react'
import { api } from '../api'
import type { ChatSummary, MergeSuggestion, RawChat } from '../types'
import { formatMessagesCount, formatNumber, initialsForTitle, normalizeRu, sourceKindFromChat } from '../utils'
import { Avatar, Button, PageHead, SourceMark } from '../components/Parts'

interface AuthorMapRow {
  source: string
  original_author: string
  count: number
  canonical_author: string
}

export function MergeScreen({
  chats,
  rawChats,
  onMerged,
  onUnmerged,
  onNotify,
}: {
  chats: ChatSummary[]
  rawChats: RawChat[]
  onMerged: (targetId: string, title: string) => Promise<void>
  onUnmerged: () => Promise<void>
  onNotify: (text: string, kind?: 'info' | 'success' | 'error') => void
}) {
  const [suggestions, setSuggestions] = useState<MergeSuggestion[]>([])
  const [dismissedKeys, setDismissedKeys] = useState<Set<string>>(new Set())
  const [loadingSuggestions, setLoadingSuggestions] = useState(true)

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
  const hasWa = selectedList.some((c) => c.source === 'whatsapp')
  const hasTg = selectedList.some((c) => c.source === 'telegram')

  return (
    <div className="scroll-thin min-h-0 flex-1 overflow-y-auto">
      <PageHead
        title="Объединить переписки"
        lead="Общались с человеком сначала в WhatsApp, потом в Telegram? Соберите обе истории в одну ленту. Исходные чаты остаются — объединение можно отменить."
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
                const pct = Math.round((sug.score || 0) * 100)
                return (
                  <div
                    key={key}
                    className="flex flex-wrap items-center gap-x-5 gap-y-3 rounded-xl bg-sheet px-5 py-4 shadow-[0_1px_0_var(--rule)]"
                  >
                    <Avatar initials={initialsForTitle(sug.suggested_title)} size={40} tone={i} />
                    <div className="min-w-0 flex-1">
                      <div className="text-[15px] font-medium">{pairTitle}</div>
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
                Сначала импортируйте хотя бы две переписки из WhatsApp или Telegram.
              </p>
            ) : (
              <ul className="mt-3 border-t border-rule">
                {rawChats.map((c) => {
                  const on = selectedIds.has(c.id)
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
                        <span className="min-w-0 flex-1 truncate text-[14px] font-medium">
                          {c.title}
                          {c.merged_group_id != null && (
                            <span className="ml-2 text-[12px] font-normal text-ink-3">(уже в группе)</span>
                          )}
                        </span>
                        <SourceMark source={c.source} />
                        <span className="hidden w-28 text-right text-[12.5px] text-ink-3 sm:block">
                          {formatNumber(c.message_count)} сообщ.
                        </span>
                      </button>
                    </li>
                  )
                })}
              </ul>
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
                              <SourceMark source={row.source} />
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

          {/* Правая колонка: итог */}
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

            {selectedList.length > 0 && (
              <div className="mt-6 space-y-2.5">
                {hasWa && <SpanBar label="WhatsApp" tone="bg-wa" />}
                {hasTg && <SpanBar label="Telegram" tone="bg-tg" />}
                {selectedList.length >= 2 && <SpanBar label="Вместе" tone="bg-accent" />}
              </div>
            )}

            <p className="mt-4 text-[13px] leading-relaxed text-ink-2">
              {selectedList.length < 2
                ? 'Выберите как минимум две переписки слева, чтобы собрать их в одну хронологическую ленту.'
                : `${formatMessagesCount(combinedMessages)} из ${selectedList.length} переписок встанут в хронологическом порядке.`}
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
                <SourceMark source={sourceKindFromChat(g)} />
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

function SpanBar({ label, tone }: { label: string; tone: string }) {
  return (
    <div className="flex items-center gap-3">
      <span className="w-[68px] shrink-0 text-[12px] text-ink-2">{label}</span>
      <div className="relative h-2 flex-1 overflow-hidden rounded-full bg-sheet-2">
        <div className={`h-full w-full rounded-full ${tone}`} />
      </div>
    </div>
  )
}
