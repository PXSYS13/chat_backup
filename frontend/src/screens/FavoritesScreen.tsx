import React, { useEffect, useMemo, useState } from 'react'
import { ArrowUpRight, Bookmark, BookText, Pencil, Trash2, Check, X } from 'lucide-react'
import { api } from '../api'
import type { FavoriteItem, Section } from '../types'
import { encodeMediaUrl, formatDayMonth, formatYear, pluralRu } from '../utils'
import { Button, SourceMark } from '../components/Parts'
import { FormattedText } from '../components/MessageView'
import type { LightboxEntry } from '../components/Lightbox'

export function FavoritesScreen({
  onNavigate,
  onOpenMessage,
  onFavoritesChanged,
  onOpenLightbox,
}: {
  onNavigate: (s: Section) => void
  onOpenMessage: (targetId: string, msgId: number) => void
  onFavoritesChanged: () => void
  onOpenLightbox: (entry: LightboxEntry) => void
}) {
  const [items, setItems] = useState<FavoriteItem[]>([])
  const [total, setTotal] = useState(0)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [selectedChat, setSelectedChat] = useState<string>('all')
  const [editingNoteId, setEditingNoteId] = useState<number | null>(null)
  const [noteDraft, setNoteDraft] = useState('')

  async function loadFavorites() {
    setLoading(true)
    setError(null)
    try {
      const res = await api.getFavorites(0, 200)
      setItems(res.items || [])
      setTotal(res.total || 0)
    } catch (err) {
      setError((err as Error).message || 'Не удалось загрузить избранное')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void loadFavorites()
  }, [])

  const collections = useMemo(() => {
    const byChat = new Map<string, { id: string; title: string; count: number }>()
    for (const it of items) {
      const existing = byChat.get(it.target_id)
      if (existing) existing.count++
      else byChat.set(it.target_id, { id: it.target_id, title: it.chat_title || 'Переписка', count: 1 })
    }
    return [
      { id: 'all', title: 'Все закладки', count: items.length },
      ...Array.from(byChat.values()).sort((a, b) => b.count - a.count),
    ]
  }, [items])

  const visibleItems = useMemo(() => {
    if (selectedChat === 'all') return items
    return items.filter((it) => it.target_id === selectedChat)
  }, [items, selectedChat])

  async function handleRemove(msgId: number) {
    try {
      await api.removeFavorite(msgId)
      setItems((prev) => prev.filter((it) => it.msg_id !== msgId))
      setTotal((t) => Math.max(0, t - 1))
      onFavoritesChanged()
    } catch {
      // ignore
    }
  }

  async function handleSaveNote(msgId: number) {
    try {
      await api.addFavorite(msgId, noteDraft.trim())
      setItems((prev) =>
        prev.map((it) => (it.msg_id === msgId ? { ...it, note: noteDraft.trim() } : it)),
      )
      setEditingNoteId(null)
    } catch {
      // ignore
    }
  }

  if (loading) {
    return (
      <div className="flex flex-1 items-center justify-center text-[14px] text-ink-3">
        Загрузка избранного…
      </div>
    )
  }

  if (error) {
    return (
      <div className="flex flex-1 items-center justify-center px-6 text-center text-[14px] text-accent">
        {error}
      </div>
    )
  }

  if (items.length === 0) {
    return (
      <div className="flex flex-1 items-center px-6 py-12 sm:px-12">
        <div className="mx-auto max-w-[520px]">
          <Bookmark size={28} strokeWidth={1.4} className="text-ink-3" />
          <h1 className="mt-4 font-serif text-[32px] leading-tight font-medium">
            Здесь соберутся самые дорогие моменты
          </h1>
          <p className="mt-3 text-[15px] leading-relaxed text-ink-2">
            Отметьте сообщение или фото закладкой — наведите на него в переписке и нажмите на значок закладки. Все
            сохранённые моменты появятся здесь в хронологическом порядке.
          </p>
          <Button className="mt-7" onClick={() => onNavigate('archive')}>
            Перейти к перепискам
          </Button>
        </div>
      </div>
    )
  }

  const activeCol = collections.find((c) => c.id === selectedChat) ?? collections[0]

  return (
    <div className="flex min-h-0 flex-1 flex-col md:flex-row">
      {/* Подборки по перепискам */}
      <nav
        aria-label="Подборки избранного"
        className="shrink-0 border-b border-rule px-5 py-5 md:w-[240px] md:border-r md:border-b-0 md:py-8"
      >
        <h2 className="mb-3 font-serif text-[20px] font-medium">Избранное</h2>
        <ul className="scroll-thin flex gap-1 overflow-x-auto md:flex-col md:overflow-visible">
          {collections.map((c) => (
            <li key={c.id} className="shrink-0">
              <button
                type="button"
                onClick={() => setSelectedChat(c.id)}
                className={`flex w-full cursor-pointer items-baseline gap-3 rounded-lg px-3 py-2 text-left text-[14px] whitespace-nowrap transition-colors duration-150 ${
                  selectedChat === c.id
                    ? 'bg-sheet font-medium shadow-[0_1px_0_var(--rule)]'
                    : 'text-ink-2 hover:bg-sheet/60 hover:text-ink'
                }`}
              >
                <span className="min-w-0 flex-1 truncate">{c.title}</span>
                <span className="text-[12px] text-ink-3">{c.count}</span>
              </button>
            </li>
          ))}
        </ul>
      </nav>

      {/* Содержимое */}
      <section className="scroll-thin min-h-0 min-w-0 flex-1 overflow-y-auto">
        <header className="flex flex-wrap items-end justify-between gap-4 border-b border-rule px-5 pt-6 pb-5 sm:px-8 lg:px-10 lg:pt-8">
          <div className="min-w-0">
            <h1 className="font-serif text-[30px] leading-tight font-medium tracking-tight">
              {activeCol.title}
            </h1>
            <p className="mt-1 text-[13.5px] text-ink-2">
              {visibleItems.length}{' '}
              {pluralRu(visibleItems.length, 'момент', 'момента', 'моментов')}
              {selectedChat === 'all' && total > visibleItems.length ? ` (всего ${total})` : ''}
            </p>
          </div>
          <Button variant="line" size="sm" onClick={() => onNavigate('export')}>
            <BookText size={15} /> Экспорт архива
          </Button>
        </header>

        <ol className="mx-auto max-w-[760px] px-5 py-6 sm:px-8">
          {visibleItems.map((it) => {
            const firstPhoto = (it.media || []).find(
              (m) => m.kind === 'photo' && !m.missing && m.stored_relpath,
            )
            const firstPhotoUrl = firstPhoto ? encodeMediaUrl(firstPhoto.stored_relpath) : null
            const firstAudio = (it.media || []).find(
              (m) => (m.kind === 'voice' || m.kind === 'audio') && !m.missing && m.stored_relpath,
            )

            return (
              <li
                key={it.msg_id}
                className="grid grid-cols-[76px_1fr] gap-4 border-b border-rule py-6 last:border-b-0 sm:grid-cols-[100px_1fr] sm:gap-6"
              >
                <div className="pt-0.5 text-[12.5px] leading-snug text-ink-3">
                  <div className="font-serif text-[15px] text-ink-2">
                    {formatDayMonth(it.timestamp_utc)}
                  </div>
                  <div>{formatYear(it.timestamp_utc)}</div>
                </div>

                <div className="min-w-0">
                  {firstPhotoUrl && (
                    <img
                      src={firstPhotoUrl}
                      alt={firstPhoto?.filename || ''}
                      loading="lazy"
                      onClick={() =>
                        onOpenLightbox({
                          url: firstPhotoUrl,
                          kind: 'photo',
                          filename: firstPhoto?.filename,
                          caption: it.text || undefined,
                          author: it.author,
                          chatTitle: it.chat_title,
                          dateLabel: `${formatDayMonth(it.timestamp_utc)} ${formatYear(it.timestamp_utc)}`,
                          msgId: it.msg_id,
                          targetId: it.target_id,
                          isFavorite: true,
                        })
                      }
                      className="mb-3 max-h-[300px] w-full max-w-[420px] cursor-pointer bg-sheet object-cover p-1.5 shadow-print"
                    />
                  )}

                  {firstAudio && (
                    <audio
                      controls
                      preload="none"
                      src={encodeMediaUrl(firstAudio.stored_relpath)}
                      className="mb-3 h-8 w-full max-w-sm"
                    />
                  )}

                  {it.text && (
                    <div
                      className={`leading-relaxed text-ink ${
                        firstPhotoUrl ? 'font-serif text-[16px]' : 'font-serif text-[18px]'
                      }`}
                    >
                      <FormattedText text={it.text} entities={it.entities} />
                    </div>
                  )}

                  <div className="mt-2.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-[12.5px] text-ink-3">
                    <span className="font-medium text-ink-2">{it.author || 'Участник'}</span>
                    <span>{it.chat_title}</span>
                    <SourceMark source={it.source} />
                    <div className="ml-auto flex items-center gap-3">
                      <button
                        type="button"
                        onClick={() => {
                          setEditingNoteId(it.msg_id)
                          setNoteDraft(it.note || '')
                        }}
                        className="inline-flex cursor-pointer items-center gap-1 text-ink-3 hover:text-ink"
                      >
                        <Pencil size={12} /> {it.note ? 'Заметка' : 'Добавить заметку'}
                      </button>
                      <button
                        type="button"
                        onClick={() => onOpenMessage(it.target_id, it.msg_id)}
                        className="inline-flex cursor-pointer items-center gap-1 text-ink-2 hover:text-accent"
                      >
                        Открыть в переписке <ArrowUpRight size={13} />
                      </button>
                      <button
                        type="button"
                        onClick={() => void handleRemove(it.msg_id)}
                        aria-label="Убрать из избранного"
                        title="Убрать из избранного"
                        className="inline-flex cursor-pointer items-center gap-1 text-ink-3 hover:text-accent"
                      >
                        <Trash2 size={13} />
                      </button>
                    </div>
                  </div>

                  {editingNoteId === it.msg_id ? (
                    <div className="mt-3 flex items-center gap-2">
                      <input
                        autoFocus
                        value={noteDraft}
                        onChange={(e) => setNoteDraft(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter') void handleSaveNote(it.msg_id)
                          if (e.key === 'Escape') setEditingNoteId(null)
                        }}
                        placeholder="Личная заметка к этому моменту…"
                        className="h-8 min-w-0 flex-1 rounded-md border border-rule bg-sheet px-2.5 text-[13px] text-ink outline-none focus:border-accent"
                      />
                      <button
                        type="button"
                        onClick={() => void handleSaveNote(it.msg_id)}
                        aria-label="Сохранить заметку"
                        className="grid size-8 cursor-pointer place-items-center rounded-md bg-accent text-accent-ink"
                      >
                        <Check size={14} />
                      </button>
                      <button
                        type="button"
                        onClick={() => setEditingNoteId(null)}
                        aria-label="Отмена"
                        className="grid size-8 cursor-pointer place-items-center rounded-md border border-rule text-ink-2 hover:text-ink"
                      >
                        <X size={14} />
                      </button>
                    </div>
                  ) : it.note ? (
                    <p className="mt-3 border-l-2 border-accent/50 pl-3 text-[13.5px] italic text-ink-2">
                      {it.note}
                    </p>
                  ) : null}
                </div>
              </li>
            )
          })}
        </ol>
      </section>
    </div>
  )
}
