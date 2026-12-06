import React, { useEffect, useMemo, useState } from 'react'
import { ArrowUpRight, Bookmark, BookText, Check, Folder, Pencil, Plus, Trash2, X } from 'lucide-react'
import { api } from '../api'
import type { FavoriteCollection, FavoriteItem, PlatformMeta, Section } from '../types'
import { encodeMediaUrl, formatDayMonth, formatYear, pluralRu } from '../utils'
import { Button, SourceMark } from '../components/Parts'
import { FormattedText } from '../components/MessageView'
import type { LightboxEntry } from '../components/Lightbox'

type NavSelection =
  | { kind: 'all' }
  | { kind: 'collection'; id: number }
  | { kind: 'chat'; targetId: string }

export function FavoritesScreen({
  customPlatforms,
  onNavigate,
  onOpenMessage,
  onFavoritesChanged,
  onOpenLightbox,
}: {
  customPlatforms?: PlatformMeta[]
  onNavigate: (s: Section) => void
  onOpenMessage: (targetId: string, msgId: number) => void
  onFavoritesChanged: () => void
  onOpenLightbox: (entry: LightboxEntry) => void
}) {
  const [items, setItems] = useState<FavoriteItem[]>([])
  const [collections, setCollections] = useState<FavoriteCollection[]>([])
  const [total, setTotal] = useState(0)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [selection, setSelection] = useState<NavSelection>({ kind: 'all' })

  // Inline note editing
  const [editingNoteId, setEditingNoteId] = useState<number | null>(null)
  const [noteDraft, setNoteDraft] = useState('')

  // Inline new collection creation
  const [addingCollection, setAddingCollection] = useState(false)
  const [newCollectionName, setNewCollectionName] = useState('')
  const [collectionBusy, setCollectionBusy] = useState(false)
  const [collectionError, setCollectionError] = useState<string | null>(null)

  // PDF book export state
  const [pdfBusy, setPdfBusy] = useState(false)
  const [pdfNotice, setPdfNotice] = useState<{ ok: boolean; text: string } | null>(null)

  async function loadFavorites() {
    setLoading(true)
    setError(null)
    try {
      const [favRes, colRes] = await Promise.all([
        api.getFavorites(0, 200),
        api.fetchFavoriteCollections().catch(() => ({ collections: [] as FavoriteCollection[] })),
      ])
      setItems(favRes.items || [])
      setTotal(favRes.total || 0)
      const cols =
        colRes.collections && colRes.collections.length > 0
          ? colRes.collections
          : favRes.collections || []
      setCollections(cols)
    } catch (err) {
      setError((err as Error).message || 'Не удалось загрузить избранное')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void loadFavorites()
  }, [])

  const collectionCounts = useMemo(() => {
    const map = new Map<number, number>()
    for (const it of items) {
      if (it.collection_id != null) {
        map.set(it.collection_id, (map.get(it.collection_id) || 0) + 1)
      }
    }
    return map
  }, [items])

  const chatGroups = useMemo(() => {
    const byChat = new Map<string, { id: string; title: string; count: number }>()
    for (const it of items) {
      const existing = byChat.get(it.target_id)
      if (existing) existing.count++
      else byChat.set(it.target_id, { id: it.target_id, title: it.chat_title || 'Переписка', count: 1 })
    }
    return Array.from(byChat.values()).sort((a, b) => b.count - a.count)
  }, [items])

  const visibleItems = useMemo(() => {
    if (selection.kind === 'all') return items
    if (selection.kind === 'collection') {
      return items.filter((it) => it.collection_id === selection.id)
    }
    return items.filter((it) => it.target_id === selection.targetId)
  }, [items, selection])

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

  async function handleSaveNote(msgId: number, currentCollectionId?: number | null) {
    try {
      await api.addFavorite(msgId, noteDraft.trim(), currentCollectionId)
      setItems((prev) =>
        prev.map((it) => (it.msg_id === msgId ? { ...it, note: noteDraft.trim() } : it)),
      )
      setEditingNoteId(null)
    } catch {
      // ignore
    }
  }

  async function handleAssignCollection(msgId: number, collectionId: number | null) {
    const prevItems = items
    const targetCol = collectionId != null ? collections.find((c) => c.id === collectionId) : null
    setItems((prev) =>
      prev.map((it) =>
        it.msg_id === msgId
          ? {
              ...it,
              collection_id: collectionId,
              collection_name: targetCol?.name ?? null,
            }
          : it,
      ),
    )
    try {
      await api.updateFavoriteCollection(msgId, collectionId)
    } catch {
      // Revert if endpoint rejected update
      setItems(prevItems)
    }
  }

  async function handleCreateCollection(e: React.FormEvent) {
    e.preventDefault()
    const clean = newCollectionName.trim()
    if (!clean || collectionBusy) return
    setCollectionBusy(true)
    setCollectionError(null)
    try {
      const res = await api.createFavoriteCollection(clean)
      if (res.collection) {
        setCollections((prev) => [...prev, res.collection])
        setSelection({ kind: 'collection', id: res.collection.id })
      }
      setNewCollectionName('')
      setAddingCollection(false)
    } catch (err) {
      setCollectionError((err as Error).message || 'Не удалось создать подборку')
    } finally {
      setCollectionBusy(false)
    }
  }

  async function handleDeleteCollection(colId: number) {
    if (collectionBusy) return
    setCollectionBusy(true)
    try {
      await api.deleteFavoriteCollection(colId)
      setCollections((prev) => prev.filter((c) => c.id !== colId))
      setItems((prev) =>
        prev.map((it) =>
          it.collection_id === colId ? { ...it, collection_id: null, collection_name: null } : it,
        ),
      )
      if (selection.kind === 'collection' && selection.id === colId) {
        setSelection({ kind: 'all' })
      }
    } catch {
      // ignore
    } finally {
      setCollectionBusy(false)
    }
  }

  async function handleDownloadPdfBook() {
    if (pdfBusy) return
    setPdfBusy(true)
    setPdfNotice(null)
    const activeCollectionId = selection.kind === 'collection' ? selection.id : null
    const url = api.favoritesPdfUrl(activeCollectionId)
    try {
      const res = await fetch(url)
      if (!res.ok) {
        let msg = `Не удалось собрать PDF-книгу (${res.status})`
        try {
          const data = await res.json()
          if (data?.error) msg = String(data.error)
        } catch {
          // ignore
        }
        setPdfNotice({ ok: false, text: msg })
        return
      }
      const blob = await res.blob()
      const blobUrl = URL.createObjectURL(blob)
      const activeCol =
        selection.kind === 'collection' ? collections.find((c) => c.id === selection.id) : null
      const filename = activeCol ? `${activeCol.name}.pdf` : 'Избранное_ЧатБК.pdf'
      const a = document.createElement('a')
      a.href = blobUrl
      a.download = filename
      document.body.appendChild(a)
      a.click()
      a.remove()
      window.setTimeout(() => URL.revokeObjectURL(blobUrl), 10000)
      setPdfNotice({ ok: true, text: `PDF-книга «${filename}» сохранена.` })
    } catch (err) {
      setPdfNotice({ ok: false, text: (err as Error).message || 'Ошибка при скачивании PDF' })
    } finally {
      setPdfBusy(false)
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
            Отметьте сообщение или фото закладкой — наведите на него в переписке и нажмите на значок закладки. Потом
            разложите по подборкам и сохраните любую как PDF-книгу.
          </p>
          <Button className="mt-7" onClick={() => onNavigate('archive')}>
            Перейти к перепискам
          </Button>
        </div>
      </div>
    )
  }

  const activeTitle =
    selection.kind === 'all'
      ? 'Все закладки'
      : selection.kind === 'collection'
        ? collections.find((c) => c.id === selection.id)?.name || 'Подборка'
        : chatGroups.find((c) => c.id === selection.targetId)?.title || 'Переписка'

  return (
    <div className="flex min-h-0 flex-1 flex-col md:flex-row">
      {/* Подборки и фильтры по перепискам */}
      <nav
        aria-label="Подборки избранного"
        className="shrink-0 border-b border-rule px-5 py-5 md:w-[248px] md:border-r md:border-b-0 md:py-8"
      >
        <h2 className="mb-3 font-serif text-[20px] font-medium">Избранное</h2>

        <ul className="scroll-thin flex gap-1 overflow-x-auto md:flex-col md:overflow-visible">
          <li className="shrink-0">
            <button
              type="button"
              onClick={() => setSelection({ kind: 'all' })}
              className={`flex w-full cursor-pointer items-baseline gap-3 rounded-lg px-3 py-2 text-left text-[14px] whitespace-nowrap transition-colors duration-150 ${
                selection.kind === 'all'
                  ? 'bg-sheet font-medium shadow-[0_1px_0_var(--rule)]'
                  : 'text-ink-2 hover:bg-sheet/60 hover:text-ink'
              }`}
            >
              <span className="min-w-0 flex-1 truncate">Все закладки</span>
              <span className="text-[12px] text-ink-3">{items.length}</span>
            </button>
          </li>

          {collections.map((col) => {
            const active = selection.kind === 'collection' && selection.id === col.id
            const cnt = collectionCounts.get(col.id) ?? col.count ?? 0
            return (
              <li key={col.id} className="group flex shrink-0 items-center gap-1">
                <button
                  type="button"
                  onClick={() => setSelection({ kind: 'collection', id: col.id })}
                  className={`flex min-w-0 flex-1 cursor-pointer items-baseline gap-2.5 rounded-lg px-3 py-2 text-left text-[14px] whitespace-nowrap transition-colors duration-150 ${
                    active
                      ? 'bg-sheet font-medium shadow-[0_1px_0_var(--rule)]'
                      : 'text-ink-2 hover:bg-sheet/60 hover:text-ink'
                  }`}
                >
                  <Folder size={13} className="shrink-0 self-center text-ink-3" />
                  <span className="min-w-0 flex-1 truncate">{col.name}</span>
                  <span className="text-[12px] text-ink-3">{cnt}</span>
                </button>
                <button
                  type="button"
                  aria-label={`Удалить подборку «${col.name}»`}
                  title="Удалить подборку"
                  disabled={collectionBusy}
                  onClick={() => void handleDeleteCollection(col.id)}
                  className="hidden size-7 shrink-0 cursor-pointer place-items-center rounded-md text-ink-3 opacity-0 transition-opacity group-hover:opacity-100 hover:bg-sheet-2 hover:text-accent focus-visible:opacity-100 md:grid"
                >
                  <Trash2 size={13} />
                </button>
              </li>
            )
          })}

          <li className="shrink-0 md:mt-2">
            {addingCollection ? (
              <form onSubmit={handleCreateCollection} className="space-y-1.5 pt-1">
                <div className="flex items-center gap-1.5">
                  <input
                    autoFocus
                    value={newCollectionName}
                    onChange={(e) => {
                      setNewCollectionName(e.target.value)
                      if (collectionError) setCollectionError(null)
                    }}
                    onKeyDown={(e) => {
                      if (e.key === 'Escape') {
                        setAddingCollection(false)
                        setNewCollectionName('')
                        setCollectionError(null)
                      }
                    }}
                    placeholder="Название подборки…"
                    aria-label="Название новой подборки"
                    className="h-8 min-w-0 flex-1 rounded-md border border-rule bg-sheet px-2.5 text-[13px] text-ink outline-none focus:border-accent"
                  />
                  <button
                    type="submit"
                    disabled={collectionBusy || !newCollectionName.trim()}
                    aria-label="Создать подборку"
                    className="grid size-8 shrink-0 cursor-pointer place-items-center rounded-md bg-accent text-accent-ink disabled:opacity-45"
                  >
                    <Check size={14} />
                  </button>
                  <button
                    type="button"
                    aria-label="Отмена"
                    onClick={() => {
                      setAddingCollection(false)
                      setNewCollectionName('')
                      setCollectionError(null)
                    }}
                    className="grid size-8 shrink-0 cursor-pointer place-items-center rounded-md border border-rule text-ink-2 hover:text-ink"
                  >
                    <X size={14} />
                  </button>
                </div>
                {collectionError && <p className="text-[11.5px] text-accent">{collectionError}</p>}
              </form>
            ) : (
              <button
                type="button"
                data-testid="btn-new-collection"
                onClick={() => setAddingCollection(true)}
                className="flex cursor-pointer items-center gap-2 rounded-lg px-3 py-2 text-[13.5px] whitespace-nowrap text-accent transition-colors duration-150 hover:bg-accent-soft"
              >
                <Plus size={15} /> Новая подборка
              </button>
            )}
          </li>
        </ul>

        {chatGroups.length > 0 && (
          <div className="mt-6 hidden border-t border-rule pt-4 md:block">
            <div className="mb-2 px-3 font-serif text-[12.5px] italic text-ink-3">По перепискам</div>
            <ul className="space-y-0.5">
              {chatGroups.map((c) => {
                const active = selection.kind === 'chat' && selection.targetId === c.id
                return (
                  <li key={c.id}>
                    <button
                      type="button"
                      onClick={() => setSelection({ kind: 'chat', targetId: c.id })}
                      className={`flex w-full cursor-pointer items-baseline gap-3 rounded-lg px-3 py-1.5 text-left text-[13.5px] transition-colors duration-150 ${
                        active
                          ? 'bg-sheet font-medium text-ink shadow-[0_1px_0_var(--rule)]'
                          : 'text-ink-2 hover:bg-sheet/60 hover:text-ink'
                      }`}
                    >
                      <span className="min-w-0 flex-1 truncate">{c.title}</span>
                      <span className="text-[11.5px] text-ink-3">{c.count}</span>
                    </button>
                  </li>
                )
              })}
            </ul>
          </div>
        )}
      </nav>

      {/* Содержимое */}
      <section className="scroll-thin min-h-0 min-w-0 flex-1 overflow-y-auto">
        <header className="flex flex-wrap items-end justify-between gap-4 border-b border-rule px-5 pt-6 pb-5 sm:px-8 lg:px-10 lg:pt-8">
          <div className="min-w-0">
            <h1 className="font-serif text-[30px] leading-tight font-medium tracking-tight">
              {activeTitle}
            </h1>
            <p className="mt-1 text-[13.5px] text-ink-2">
              {visibleItems.length}{' '}
              {pluralRu(visibleItems.length, 'момент', 'момента', 'моментов')}
              {selection.kind === 'all' && total > visibleItems.length ? ` (всего ${total})` : ''}
            </p>
            {pdfNotice && (
              <p className={`mt-1.5 text-[12.5px] ${pdfNotice.ok ? 'text-ok' : 'text-accent'}`}>
                {pdfNotice.text}
              </p>
            )}
          </div>
          <Button
            variant="line"
            size="sm"
            disabled={pdfBusy || visibleItems.length === 0}
            data-testid="btn-favorites-pdf"
            onClick={() => void handleDownloadPdfBook()}
          >
            <BookText size={15} /> {pdfBusy ? 'Собираем PDF…' : 'Сохранить как PDF-книгу'}
          </Button>
        </header>

        {visibleItems.length === 0 ? (
          <div className="mx-auto max-w-md px-5 py-16 text-center">
            <p className="font-serif text-[20px]">В этой подборке пока пусто</p>
            <p className="mt-2 text-[13.5px] text-ink-2">
              Откройте «Все закладки» и выберите эту подборку рядом с нужным сообщением.
            </p>
            <Button
              variant="line"
              size="sm"
              className="mt-4"
              onClick={() => setSelection({ kind: 'all' })}
            >
              Показать все закладки
            </Button>
          </div>
        ) : (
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

                    <div className="mt-2.5 flex flex-wrap items-center gap-x-3 gap-y-1.5 text-[12.5px] text-ink-3">
                      <span className="font-medium text-ink-2">{it.author || 'Участник'}</span>
                      <span>{it.chat_title}</span>
                      <SourceMark source={it.source} customPlatforms={customPlatforms} />

                      {collections.length > 0 && (
                        <select
                          value={it.collection_id != null ? String(it.collection_id) : ''}
                          onChange={(e) => {
                            const val = e.target.value
                            void handleAssignCollection(it.msg_id, val ? Number(val) : null)
                          }}
                          aria-label="Подборка для закладки"
                          className="h-6 cursor-pointer rounded border border-rule bg-sheet px-1.5 text-[11.5px] text-ink-2 outline-none focus:border-accent"
                        >
                          <option value="">Без подборки</option>
                          {collections.map((c) => (
                            <option key={c.id} value={String(c.id)}>
                              {c.name}
                            </option>
                          ))}
                        </select>
                      )}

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
                            if (e.key === 'Enter') void handleSaveNote(it.msg_id, it.collection_id)
                            if (e.key === 'Escape') setEditingNoteId(null)
                          }}
                          placeholder="Личная заметка к этому моменту…"
                          className="h-8 min-w-0 flex-1 rounded-md border border-rule bg-sheet px-2.5 text-[13px] text-ink outline-none focus:border-accent"
                        />
                        <button
                          type="button"
                          onClick={() => void handleSaveNote(it.msg_id, it.collection_id)}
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
        )}
      </section>
    </div>
  )
}
