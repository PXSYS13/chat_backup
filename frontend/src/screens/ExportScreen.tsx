import React, { useEffect, useMemo, useState } from 'react'
import {
  AlertTriangle,
  BookText,
  Check,
  Download,
  ExternalLink,
  FileSpreadsheet,
  FileText,
  FolderOpen,
} from 'lucide-react'
import { api } from '../api'
import type { ChatSummary, PlatformMeta } from '../types'
import { formatBytes, formatChatsCount, formatMessagesCount } from '../utils'
import { getPlatformSourcesFromChat } from '../platforms'
import { Button, PageHead, SourceMark } from '../components/Parts'

const FORMATS: { ext: 'pdf' | 'txt' | 'csv'; label: string; text: string; icon: React.ElementType }[] = [
  { ext: 'pdf', label: 'PDF', text: 'Книга переписки для печати — с датами и фотографиями', icon: BookText },
  { ext: 'txt', label: 'TXT', text: 'Только текст, UTF-8', icon: FileText },
  { ext: 'csv', label: 'CSV', text: 'Таблица для Excel — откроется без «кракозябр»', icon: FileSpreadsheet },
]

export function ExportScreen({
  chats,
  initialTargetId,
  customPlatforms,
  diskBytes,
  onExported,
  onNotify,
}: {
  chats: ChatSummary[]
  initialTargetId?: string | null
  customPlatforms?: PlatformMeta[]
  diskBytes?: number | null
  onExported?: () => void
  onNotify: (text: string, kind?: 'info' | 'success' | 'error') => void
}) {
  const [scope, setScope] = useState<'all' | 'current'>(initialTargetId ? 'current' : 'all')
  const [selectedTarget, setSelectedTarget] = useState<string>(initialTargetId || chats[0]?.target_id || '')
  const [outputDir, setOutputDir] = useState('')
  const [portableBusy, setPortableBusy] = useState(false)
  const [openingFolder, setOpeningFolder] = useState(false)
  const [portableDone, setPortableDone] = useState<{
    downloadUrl?: string
    filename?: string
    path?: string
  } | null>(null)
  const [portableError, setPortableError] = useState<string | null>(null)

  const [singleBusyFmt, setSingleBusyFmt] = useState<string | null>(null)
  const [singleMessage, setSingleMessage] = useState<{ ok: boolean; text: string } | null>(null)

  // Подгружаем фактический объём архива для реалистичной оценки размера экспорта
  const [fetchedDiskBytes, setFetchedDiskBytes] = useState<number | null>(null)

  useEffect(() => {
    if (diskBytes != null && diskBytes > 0) return
    let cancelled = false
    api
      .getHome()
      .then((res) => {
        if (!cancelled && res?.summary?.disk_bytes != null) {
          setFetchedDiskBytes(res.summary.disk_bytes)
        }
      })
      .catch(() => {})
    return () => {
      cancelled = true
    }
  }, [diskBytes])

  useEffect(() => {
    if (initialTargetId) {
      setSelectedTarget(initialTargetId)
      setScope('current')
    }
  }, [initialTargetId])

  useEffect(() => {
    if (!selectedTarget && chats.length > 0) {
      setSelectedTarget(chats[0].target_id)
    }
  }, [chats, selectedTarget])

  const selectedChat = chats.find((c) => c.target_id === selectedTarget) || chats[0] || null

  const sizeEstimates = useMemo(() => {
    const totalMessages = chats.reduce((acc, c) => acc + Math.max(0, Number(c.message_count || 0)), 0)
    const knownBytes = diskBytes && diskBytes > 0 ? diskBytes : fetchedDiskBytes
    // Грубая оценка, если реальный размер диска не известен: ~1.8 КБ на сообщение с HTML/данными
    const allBytes =
      knownBytes && knownBytes > 0
        ? knownBytes
        : totalMessages > 0
          ? Math.max(64 * 1024, totalMessages * 1800)
          : null

    let currentBytes: number | null = null
    if (selectedChat) {
      if (knownBytes && knownBytes > 0 && totalMessages > 0) {
        const share = Math.max(0, Number(selectedChat.message_count || 0)) / totalMessages
        currentBytes = Math.max(64 * 1024, Math.round(knownBytes * share))
      } else if (selectedChat.message_count > 0) {
        currentBytes = Math.max(64 * 1024, selectedChat.message_count * 1800)
      }
    }

    return {
      allLabel: allBytes != null ? `≈ ${formatBytes(allBytes)}` : null,
      currentLabel: currentBytes != null ? `≈ ${formatBytes(currentBytes)}` : null,
    }
  }, [chats, selectedChat, diskBytes, fetchedDiskBytes])

  async function handleExportPortable() {
    if (portableBusy) return
    setPortableBusy(true)
    setPortableDone(null)
    setPortableError(null)
    try {
      const cleanDir = outputDir.trim() || null
      const targetIds = scope === 'current' && selectedChat ? [selectedChat.target_id] : null
      const res = await api.exportPortable({
        target_ids: targetIds,
        as_zip: !cleanDir,
        output_dir: cleanDir,
      })
      const resolvedPath =
        res.path || (res as { output_path?: string }).output_path || undefined
      setPortableDone({
        downloadUrl: res.download_url,
        filename: res.filename,
        path: resolvedPath,
      })
      if (res.download_url) {
        const a = document.createElement('a')
        a.href = res.download_url
        a.download = res.filename || 'ЧатБК_архив.zip'
        document.body.appendChild(a)
        a.click()
        a.remove()
      }
      onNotify('Портативный архив готов', 'success')
      onExported?.()
    } catch (err) {
      const msg = (err as Error).message || 'Не удалось создать портативный архив'
      setPortableError(msg)
      onNotify(msg, 'error')
    } finally {
      setPortableBusy(false)
    }
  }

  async function handleOpenExportFolder(folderPath: string) {
    if (openingFolder) return
    setOpeningFolder(true)
    try {
      const res = await api.openSystemFolder(folderPath)
      if (!res.ok) {
        onNotify(res.error || 'Не удалось открыть папку в проводнике', 'error')
      }
    } catch (err) {
      onNotify((err as Error).message || 'Не удалось открыть папку в проводнике', 'error')
    } finally {
      setOpeningFolder(false)
    }
  }

  async function handleExportSingle(fmt: 'pdf' | 'txt' | 'csv') {
    if (!selectedChat || singleBusyFmt) return
    setSingleBusyFmt(fmt)
    setSingleMessage(null)
    const url = `/api/export/chat/${encodeURIComponent(selectedChat.target_id)}?format=${encodeURIComponent(fmt)}`
    try {
      const res = await fetch(url)
      if (!res.ok) {
        let msg = `Ошибка экспорта (${res.status})`
        try {
          const data = await res.json()
          if (data?.error) msg = String(data.error)
        } catch {
          // ignore
        }
        setSingleMessage({ ok: false, text: msg })
        return
      }
      const blob = await res.blob()
      const blobUrl = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = blobUrl
      a.download = `${selectedChat.title || 'chat'}.${fmt}`
      document.body.appendChild(a)
      a.click()
      a.remove()
      window.setTimeout(() => URL.revokeObjectURL(blobUrl), 10000)
      setSingleMessage({ ok: true, text: `Файл ${fmt.toUpperCase()} для «${selectedChat.title}» готов.` })
      onExported?.()
    } catch (err) {
      setSingleMessage({ ok: false, text: (err as Error).message || 'Ошибка скачивания' })
    } finally {
      setSingleBusyFmt(null)
    }
  }

  const previewFolderName = scope === 'current' && selectedChat ? selectedChat.title : 'ЧатБК_архив'

  return (
    <div className="scroll-thin min-h-0 flex-1 overflow-y-auto">
      <PageHead
        title="Экспорт"
        lead="Сохраните архив так, чтобы его можно было открыть без Чат БК — на флешке, у родителей, через много лет."
      />

      <div className="mx-auto max-w-[1040px] px-5 py-8 sm:px-8 lg:px-10">
        {/* Главное: портативный архив */}
        <section className="grid gap-8 md:grid-cols-[1fr_280px]">
          <div className="min-w-0">
            <h2 className="font-serif text-[24px] leading-tight font-medium">Портативный архив</h2>
            <p className="mt-2 max-w-xl text-[14px] leading-relaxed text-ink-2">
              Папка с index.html и всеми фото. Открывается двойным щелчком в любом браузере — без программы и без
              интернета.
            </p>

            <fieldset className="mt-6 space-y-2">
              <legend className="mb-2 text-[12.5px] text-ink-3">Что сохранить</legend>

              <label
                className={`flex cursor-pointer items-center gap-3 rounded-lg border px-4 py-3 transition-colors duration-150 ${
                  scope === 'all' ? 'border-accent bg-accent-soft/50' : 'border-rule hover:border-rule-2'
                }`}
              >
                <input
                  type="radio"
                  name="export-scope"
                  checked={scope === 'all'}
                  onChange={() => setScope('all')}
                  className="size-4 accent-[var(--accent)]"
                />
                <span className="flex-1 text-[14px] font-medium">
                  Весь архив{chats.length > 0 ? ` — ${formatChatsCount(chats.length)}` : ''}
                </span>
                {sizeEstimates.allLabel && (
                  <span
                    className="shrink-0 text-[12.5px] text-ink-3"
                    title="Ориентировочная оценка размера экспорта"
                  >
                    {sizeEstimates.allLabel}
                  </span>
                )}
              </label>

              {chats.length > 0 && (
                <label
                  className={`flex cursor-pointer flex-wrap items-center gap-3 rounded-lg border px-4 py-3 transition-colors duration-150 ${
                    scope === 'current' ? 'border-accent bg-accent-soft/50' : 'border-rule hover:border-rule-2'
                  }`}
                >
                  <input
                    type="radio"
                    name="export-scope"
                    checked={scope === 'current'}
                    onChange={() => setScope('current')}
                    className="size-4 accent-[var(--accent)]"
                  />
                  <span className="text-[14px] font-medium">Одна переписка:</span>
                  <select
                    value={selectedTarget}
                    onClick={() => setScope('current')}
                    onChange={(e) => {
                      setSelectedTarget(e.target.value)
                      setScope('current')
                    }}
                    aria-label="Переписка для портативного экспорта"
                    className="h-8 min-w-0 flex-1 rounded-md border border-rule bg-sheet px-2 text-[13.5px] text-ink"
                  >
                    {chats.map((c) => (
                      <option key={c.target_id} value={c.target_id}>
                        {c.title} ({formatMessagesCount(c.message_count)})
                      </option>
                    ))}
                  </select>
                  {sizeEstimates.currentLabel && (
                    <span
                      className="shrink-0 text-[12.5px] text-ink-3"
                      title="Ориентировочная оценка размера экспорта"
                    >
                      {sizeEstimates.currentLabel}
                    </span>
                  )}
                </label>
              )}
            </fieldset>

            <label className="mt-5 block">
              <span className="text-[12.5px] text-ink-3">Куда сохранить</span>
              <div className="mt-1.5 flex h-10 items-center gap-2 rounded-lg border border-rule bg-sheet px-3">
                <FolderOpen size={15} className="shrink-0 text-ink-3" />
                <input
                  value={outputDir}
                  onChange={(e) => setOutputDir(e.target.value)}
                  placeholder="Оставьте пустым, чтобы скачать .zip"
                  className="min-w-0 flex-1 bg-transparent font-mono text-[13px] text-ink outline-none placeholder:font-sans placeholder:text-ink-3"
                />
              </div>
            </label>

            <div className="mt-6 space-y-3">
              <Button
                disabled={portableBusy || chats.length === 0}
                onClick={() => void handleExportPortable()}
              >
                {portableBusy ? 'Формируем архив…' : 'Создать портативный архив'}
              </Button>

              {portableBusy && (
                <div className="max-w-md">
                  <div className="text-[13px] text-ink-2">Подготавливаем HTML, данные и медиафайлы…</div>
                  <div className="mt-2 h-1.5 overflow-hidden rounded-full bg-sheet-2">
                    <div className="progress-indeterminate h-full rounded-full bg-accent" />
                  </div>
                </div>
              )}

              {portableDone && (
                <div className="flex flex-wrap items-center gap-3 text-[13.5px]">
                  <span className="flex items-center gap-2 text-ok">
                    <Check size={16} strokeWidth={2.2} />
                    {portableDone.downloadUrl
                      ? `Готово: ${portableDone.filename || 'архив.zip'}`
                      : `Сохранено: ${portableDone.path}`}
                  </span>
                  {portableDone.downloadUrl && (
                    <a
                      href={portableDone.downloadUrl}
                      download={portableDone.filename || 'archive.zip'}
                      className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-rule-2 px-3 text-[13px] font-medium text-ink hover:bg-sheet-2"
                    >
                      <Download size={14} /> Скачать ещё раз
                    </a>
                  )}
                  {!portableDone.downloadUrl && portableDone.path && (
                    <Button
                      variant="line"
                      size="sm"
                      disabled={openingFolder}
                      data-testid="btn-open-export-folder"
                      onClick={() => void handleOpenExportFolder(portableDone.path!)}
                    >
                      <ExternalLink size={14} />
                      {openingFolder ? 'Открываем…' : 'Открыть папку'}
                    </Button>
                  )}
                </div>
              )}

              {portableError && (
                <p className="flex items-center gap-2 text-[13.5px] text-accent">
                  <AlertTriangle size={15} /> {portableError}
                </p>
              )}
            </div>
          </div>

          {/* Как это выглядит на флешке */}
          <figure className="self-start bg-sheet p-5 font-mono text-[12.5px] leading-[1.9] text-ink-2 shadow-print">
            <figcaption className="mb-2 font-sans text-[12px] text-ink-3">Что будет в папке</figcaption>
            <div className="truncate text-ink">{previewFolderName}/</div>
            <div className="pl-4">
              <span className="text-accent">index.html</span> ← открыть
            </div>
            <div className="pl-4">media/ · фото, видео, голосовые</div>
            <div className="pl-4">data/ · manifest.js, chat_*.js</div>
          </figure>
        </section>

        {/* Одна переписка в файл */}
        <section className="mt-14">
          <div className="flex flex-wrap items-baseline justify-between gap-3 border-b border-rule pb-2">
            <h2 className="font-serif text-[19px] font-medium">Одна переписка в файл</h2>
            {chats.length > 0 && (
              <select
                value={selectedTarget}
                onChange={(e) => setSelectedTarget(e.target.value)}
                aria-label="Переписка для экспорта в файл"
                className="h-8 max-w-[260px] rounded-md border border-rule bg-sheet px-2.5 text-[13px] text-ink"
              >
                {chats.map((c) => (
                  <option key={c.target_id} value={c.target_id}>
                    {c.title}
                  </option>
                ))}
              </select>
            )}
          </div>

          <ul>
            {FORMATS.map((f) => {
              const Icon = f.icon
              const busy = singleBusyFmt === f.ext
              return (
                <li
                  key={f.ext}
                  className="flex flex-wrap items-center gap-x-4 gap-y-2 border-b border-rule py-3.5"
                >
                  <Icon size={18} strokeWidth={1.6} className="text-ink-3" />
                  <span className="w-12 text-[14px] font-medium">{f.label}</span>
                  <span className="min-w-0 flex-1 text-[13.5px] text-ink-2">{f.text}</span>
                  <Button
                    variant="line"
                    size="sm"
                    disabled={!selectedChat || Boolean(singleBusyFmt)}
                    onClick={() => void handleExportSingle(f.ext)}
                  >
                    {busy ? 'Подготовка…' : `Сохранить ${f.label}`}
                  </Button>
                </li>
              )
            })}
          </ul>

          {singleMessage && (
            <p className={`mt-3 text-[13px] ${singleMessage.ok ? 'text-ok' : 'text-accent'}`}>
              {singleMessage.text}
            </p>
          )}
          {selectedChat ? (
            <div className="mt-3 flex flex-wrap items-center gap-2 text-[12.5px] text-ink-3">
              <span>Сохраняется переписка «{selectedChat.title}».</span>
              <SourceMark
                sources={getPlatformSourcesFromChat(selectedChat)}
                customPlatforms={customPlatforms}
              />
            </div>
          ) : (
            <p className="mt-3 text-[12.5px] text-ink-3">
              Импортируйте хотя бы одну переписку, чтобы экспортировать её в PDF, TXT или CSV.
            </p>
          )}
        </section>
      </div>
    </div>
  )
}
