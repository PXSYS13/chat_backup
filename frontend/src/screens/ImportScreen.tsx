import React, { useEffect, useRef, useState } from 'react'
import { AlertTriangle, ArrowRight, Check, FolderDown, HardDrive, Smartphone } from 'lucide-react'
import { api, ApiError } from '../api'
import type { DroppedFileEntry, ImportHistoryItem, ImportJobStatus, Section } from '../types'
import { collectDroppedEntries, formatIsoDateTime, formatMessagesCount, formatNumber } from '../utils'
import { Button, PageHead, SourceMark } from '../components/Parts'

export type ImportTab = 'upload' | 'guide' | 'history'

const TABS: { id: ImportTab; label: string }[] = [
  { id: 'upload', label: 'Загрузить' },
  { id: 'guide', label: 'Как выгрузить чат' },
  { id: 'history', label: 'История импортов' },
]

const GUIDES: { key: string; title: string; source: 'whatsapp' | 'telegram'; steps: string[]; note?: string }[] = [
  {
    key: 'whatsapp',
    title: 'Android',
    source: 'whatsapp',
    steps: [
      'Откройте чат → ⋮ в правом верхнем углу → Ещё → Экспорт чата.',
      'Выберите «Прикрепить файлы», чтобы сохранить фото и голосовые.',
      'Сохраните .zip в «Загрузки» и передайте сюда по QR или кабелю.',
    ],
  },
  {
    key: 'whatsapp',
    title: 'iPhone',
    source: 'whatsapp',
    steps: [
      'Откройте чат и нажмите на имя собеседника вверху.',
      'Пролистайте вниз → Экспорт чата → «Прикрепить медиа».',
      '«Сохранить в Файлы», затем передайте .zip по QR или кабелю.',
    ],
  },
  {
    key: 'telegram',
    title: 'Telegram Desktop',
    source: 'telegram',
    steps: [
      'Один чат: ⋮ → Экспорт истории чата. Все чаты: Настройки → Продвинутые → Экспорт данных.',
      'Отметьте фото, видео, голосовые и увеличьте лимит размера.',
      'Перетащите папку с result.json сюда или укажите путь к ней.',
    ],
    note: 'Формат — только «Машиночитаемый JSON», не HTML.',
  },
]

export function ImportScreen({
  initialTab,
  pendingEntries,
  importsHistory,
  onClearPendingEntries,
  onImportComplete,
  onNavigate,
  onOpenChat,
}: {
  initialTab?: ImportTab
  pendingEntries: DroppedFileEntry[] | null
  importsHistory: ImportHistoryItem[]
  onClearPendingEntries: () => void
  onImportComplete: (firstChatTargetId?: string | null) => Promise<void>
  onNavigate: (s: Section) => void
  onOpenChat: (targetId: string) => void
}) {
  const [tab, setTab] = useState<ImportTab>(initialTab || 'upload')
  const [highlightGuide, setHighlightGuide] = useState<string | null>(null)
  const [sourceHint, setSourceHint] = useState<string>('')
  const [localPath, setLocalPath] = useState<string>('')
  const [dragOver, setDragOver] = useState(false)

  const [uploadingLabel, setUploadingLabel] = useState<string | null>(null)
  const [job, setJob] = useState<ImportJobStatus | null>(null)
  const [uploadError, setUploadError] = useState<{ message: string; guideKey: string } | null>(null)
  const [importedFirstTarget, setImportedFirstTarget] = useState<string | null>(null)

  const fileInputRef = useRef<HTMLInputElement | null>(null)
  const folderInputRef = useRef<HTMLInputElement | null>(null)
  const pollTimerRef = useRef<number | null>(null)

  useEffect(() => {
    if (initialTab) setTab(initialTab)
  }, [initialTab])

  useEffect(() => {
    return () => {
      if (pollTimerRef.current != null) window.clearTimeout(pollTimerRef.current)
    }
  }, [])

  // If files were dropped globally on window, upload immediately
  useEffect(() => {
    if (pendingEntries && pendingEntries.length > 0) {
      const batch = pendingEntries
      onClearPendingEntries()
      setTab('upload')
      void startUpload(batch)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pendingEntries])

  function stopPolling() {
    if (pollTimerRef.current != null) {
      window.clearTimeout(pollTimerRef.current)
      pollTimerRef.current = null
    }
  }

  function resetFeedback() {
    stopPolling()
    setUploadingLabel(null)
    setJob(null)
    setUploadError(null)
    setImportedFirstTarget(null)
  }

  function startPolling(jobId: string) {
    stopPolling()
    const tick = async () => {
      try {
        const st = await api.getImportStatus(jobId)
        setJob(st)
        if (st.done) {
          setUploadingLabel(null)
          if (st.error) {
            setUploadError({
              message: st.error,
              guideKey: st.guide_key || 'general',
            })
            return
          }
          const chatIds = st.result?.chat_ids
          const firstTarget = Array.isArray(chatIds) && chatIds.length > 0 ? `c:${chatIds[0]}` : null
          setImportedFirstTarget(firstTarget)
          await onImportComplete(firstTarget)
          return
        }
        pollTimerRef.current = window.setTimeout(tick, 320)
      } catch (err) {
        setUploadingLabel(null)
        setUploadError({
          message: (err as Error).message || 'Потеряна связь с задачей импорта',
          guideKey: 'general',
        })
      }
    }
    void tick()
  }

  async function startUpload(entries: DroppedFileEntry[]) {
    if (!entries.length) return
    resetFeedback()
    setUploadingLabel(
      entries.length === 1 ? entries[0].file.name : `Файлов: ${entries.length}`,
    )
    try {
      const res = await api.uploadImport(entries, sourceHint || undefined)
      startPolling(res.job_id)
    } catch (err) {
      setUploadingLabel(null)
      const guideKey =
        err instanceof ApiError && typeof err.data.guide_key === 'string'
          ? err.data.guide_key
          : 'general'
      setUploadError({
        message: (err as Error).message || 'Не удалось загрузить файлы',
        guideKey,
      })
    }
  }

  async function handleLocalPathImport(e: React.FormEvent) {
    e.preventDefault()
    const p = localPath.trim()
    if (!p) return
    resetFeedback()
    setUploadingLabel(p)
    try {
      const res = await api.importFromPath(p, sourceHint || undefined)
      startPolling(res.job_id)
    } catch (err) {
      setUploadingLabel(null)
      const guideKey =
        err instanceof ApiError && typeof err.data.guide_key === 'string'
          ? err.data.guide_key
          : 'general'
      setUploadError({
        message: (err as Error).message || 'Не удалось импортировать указанный путь',
        guideKey,
      })
    }
  }

  const isRunning = Boolean(uploadingLabel && (!job || !job.done))
  const isDone = Boolean(job && job.done && !job.error)

  const progressPct =
    job && job.total && job.total > 0
      ? Math.max(4, Math.min(100, Math.round(((job.current || 0) / job.total) * 100)))
      : null

  const stageStep = !job
    ? 0
    : job.stage === 'starting' || job.stage === 'detect' || job.stage === 'parse' || job.stage === 'parsing'
      ? 0
      : job.stage === 'media' || job.stage === 'import' || job.stage === 'importing'
        ? 1
        : 2

  return (
    <div className="scroll-thin min-h-0 flex-1 overflow-y-auto">
      <PageHead
        title="Импорт переписки"
        lead="Повторный импорт того же чата добавит только новые сообщения — дубликаты сообщений и фото пропускаются."
      />

      <div className="border-b border-rule px-5 sm:px-8 lg:px-10">
        <div role="tablist" className="flex gap-6 overflow-x-auto">
          {TABS.map((t) => (
            <button
              key={t.id}
              role="tab"
              type="button"
              aria-selected={tab === t.id}
              onClick={() => setTab(t.id)}
              className={`-mb-px shrink-0 cursor-pointer border-b-2 py-3 text-[14px] whitespace-nowrap transition-colors duration-150 ${
                tab === t.id ? 'border-accent font-medium text-ink' : 'border-transparent text-ink-2 hover:text-ink'
              }`}
            >
              {t.label}
              {t.id === 'history' && importsHistory.length > 0 && (
                <span className="ml-1.5 text-[12px] text-ink-3">{importsHistory.length}</span>
              )}
            </button>
          ))}
        </div>
      </div>

      <div className="mx-auto max-w-[1040px] px-5 py-8 sm:px-8 lg:px-10">
        {tab === 'upload' && (
          <div className="grid gap-10 lg:grid-cols-[1fr_300px]">
            <div className="min-w-0">
              {/* Скрытые input'ы для файлов и папок */}
              <input
                ref={fileInputRef}
                type="file"
                multiple
                accept=".zip,.txt,.json"
                className="hidden"
                onChange={(e) => {
                  const files = Array.from(e.target.files || []).map((f) => ({
                    file: f,
                    relPath: f.name,
                  }))
                  e.target.value = ''
                  if (files.length) void startUpload(files)
                }}
              />
              <input
                ref={folderInputRef}
                type="file"
                multiple
                // @ts-expect-error webkitdirectory is standard in Chromium/Firefox/Safari
                webkitdirectory=""
                directory=""
                className="hidden"
                onChange={(e) => {
                  const files = Array.from(e.target.files || []).map((f) => ({
                    file: f,
                    relPath: (f as File & { webkitRelativePath?: string }).webkitRelativePath || f.name,
                  }))
                  e.target.value = ''
                  if (files.length) void startUpload(files)
                }}
              />

              {/* Состояние: прогресс */}
              {isRunning ? (
                <div className="rounded-2xl border border-rule bg-sheet px-6 py-8">
                  <div className="flex items-baseline justify-between gap-4">
                    <p className="truncate font-serif text-[20px]">Импорт «{uploadingLabel}»</p>
                    <span className="shrink-0 text-[13px] text-ink-3">
                      {progressPct != null ? `${progressPct}%` : `Шаг ${stageStep + 1} из 3`}
                    </span>
                  </div>
                  <p className="mt-1 text-[13.5px] text-ink-2">
                    {job?.message || 'Потоковая загрузка на локальный сервер…'}
                  </p>
                  <div className="mt-5 h-1.5 overflow-hidden rounded-full bg-sheet-2">
                    {progressPct != null ? (
                      <div
                        className="h-full rounded-full bg-accent transition-[width] duration-200"
                        style={{ width: `${progressPct}%` }}
                      />
                    ) : (
                      <div className="progress-indeterminate h-full rounded-full bg-accent" />
                    )}
                  </div>
                  <ol className="mt-6 space-y-2 text-[13.5px]">
                    <Step done={stageStep > 0} active={stageStep === 0} label="Чтение и разбор экспорта" />
                    <Step done={stageStep > 1} active={stageStep === 1} label="Сохранение сообщений и медиафайлов" />
                    <Step done={false} active={stageStep === 2} label="Поисковый индекс" />
                  </ol>
                </div>
              ) : isDone && job ? (
                <div className="rounded-2xl border border-rule bg-sheet px-6 py-8">
                  <div className="flex items-center gap-3">
                    <span className="grid size-8 shrink-0 place-items-center rounded-full bg-wa-soft text-ok">
                      <Check size={17} strokeWidth={2.2} />
                    </span>
                    <p className="font-serif text-[20px]">Импорт завершён</p>
                  </div>
                  <p className="mt-2 text-[13.5px] text-ink-2">{job.message}</p>
                  <dl className="mt-6 grid grid-cols-3 gap-4 border-t border-rule pt-5 text-[13px]">
                    <div>
                      <dt className="text-ink-3">Новых сообщений</dt>
                      <dd className="mt-0.5 font-serif text-[22px]">{formatNumber(job.result?.added ?? 0)}</dd>
                    </div>
                    <div>
                      <dt className="text-ink-3">Новых медиа</dt>
                      <dd className="mt-0.5 font-serif text-[22px]">{formatNumber(job.result?.media_saved ?? 0)}</dd>
                    </div>
                    <div>
                      <dt className="text-ink-3">Пропущено дублей</dt>
                      <dd className="mt-0.5 font-serif text-[22px] text-ink-2">
                        {formatNumber(job.result?.duplicates ?? 0)}
                      </dd>
                    </div>
                  </dl>

                  {Array.isArray(job.result?.warnings) && job.result!.warnings!.length > 0 && (
                    <details className="mt-4 text-[13px]">
                      <summary className="cursor-pointer text-ink-2 hover:text-ink">
                        Предупреждения ({job.result!.warnings!.length})
                      </summary>
                      <ul className="mt-2 space-y-1 pl-4 font-mono text-[12px] text-ink-3">
                        {job.result!.warnings!.slice(0, 20).map((w, i) => (
                          <li key={i}>{typeof w === 'string' ? w : w.message || JSON.stringify(w)}</li>
                        ))}
                      </ul>
                    </details>
                  )}

                  <div className="mt-6 flex flex-wrap gap-3">
                    <Button
                      onClick={() =>
                        importedFirstTarget ? onOpenChat(importedFirstTarget) : onNavigate('archive')
                      }
                    >
                      Открыть переписку <ArrowRight size={15} />
                    </Button>
                    <Button variant="quiet" onClick={resetFeedback}>
                      Импортировать ещё
                    </Button>
                  </div>
                </div>
              ) : uploadError ? (
                <div role="alert" className="rounded-2xl border border-accent/40 bg-accent-soft px-6 py-7">
                  <div className="flex items-start gap-3">
                    <AlertTriangle size={20} className="mt-0.5 shrink-0 text-accent" />
                    <div>
                      <p className="font-serif text-[19px]">Не удалось распознать экспорт</p>
                      <p className="mt-1.5 max-w-lg text-[13.5px] leading-relaxed text-ink-2">
                        {uploadError.message}
                      </p>
                      <div className="mt-4 flex flex-wrap gap-2">
                        <Button
                          variant="line"
                          size="sm"
                          onClick={() => {
                            setHighlightGuide(uploadError.guideKey)
                            setTab('guide')
                          }}
                        >
                          Как выгрузить правильно
                        </Button>
                        <Button variant="quiet" size="sm" onClick={resetFeedback}>
                          Попробовать другой файл
                        </Button>
                      </div>
                    </div>
                  </div>
                </div>
              ) : (
                <div
                  onDragOver={(e) => {
                    e.preventDefault()
                    setDragOver(true)
                  }}
                  onDragLeave={() => setDragOver(false)}
                  onDrop={async (e) => {
                    e.preventDefault()
                    e.stopPropagation()
                    setDragOver(false)
                    const entries = await collectDroppedEntries(e.dataTransfer)
                    if (entries.length > 0) void startUpload(entries)
                  }}
                  className={`flex flex-col items-center rounded-2xl border-2 border-dashed px-6 py-14 text-center transition-colors ${
                    dragOver ? 'border-accent bg-accent-soft/40' : 'border-rule-2 bg-sheet'
                  }`}
                >
                  <FolderDown size={34} strokeWidth={1.4} className="text-ink-3" />
                  <p className="mt-4 font-serif text-[22px] leading-snug">
                    Перетащите сюда файл или папку экспорта
                  </p>
                  <p className="mt-2 max-w-md text-[13.5px] leading-relaxed text-ink-2">
                    WhatsApp — .zip, .txt или папка. Telegram Desktop — result.json, .zip или папка. Мессенджер
                    определится сам.
                  </p>
                  <div className="mt-6 flex flex-wrap justify-center gap-3">
                    <Button onClick={() => fileInputRef.current?.click()}>Выбрать файл</Button>
                    <Button variant="line" onClick={() => folderInputRef.current?.click()}>
                      Выбрать папку
                    </Button>
                  </div>
                  <label className="mt-5 flex items-center gap-2 text-[12.5px] text-ink-3">
                    <span>Источник:</span>
                    <select
                      value={sourceHint}
                      onChange={(e) => setSourceHint(e.target.value)}
                      className="rounded-md border border-rule bg-paper px-2 py-1 text-[12.5px] text-ink"
                    >
                      <option value="">Определить автоматически</option>
                      <option value="whatsapp">WhatsApp</option>
                      <option value="telegram">Telegram (JSON)</option>
                    </select>
                  </label>
                </div>
              )}

              {/* Импорт локального пути */}
              <form onSubmit={handleLocalPathImport} className="mt-8">
                <label className="flex items-center gap-2 text-[14px] font-medium">
                  <HardDrive size={16} strokeWidth={1.7} className="text-ink-3" />
                  Большой экспорт — от 1 ГБ
                </label>
                <p className="mt-1 text-[13px] text-ink-2">
                  Укажите путь к файлу или папке на диске — она прочитается на месте, без лишнего копирования.
                </p>
                <div className="mt-3 flex flex-col gap-2 sm:flex-row">
                  <input
                    value={localPath}
                    onChange={(e) => setLocalPath(e.target.value)}
                    placeholder="D:\Telegram Desktop\ChatExport_2026-06-14"
                    aria-label="Путь к файлу или папке на диске"
                    className="h-10 min-w-0 flex-1 rounded-lg border border-rule bg-sheet px-3 font-mono text-[13px] text-ink outline-none focus:border-accent placeholder:text-ink-3"
                  />
                  <Button type="submit" variant="line" disabled={isRunning || !localPath.trim()}>
                    Импортировать с диска
                  </Button>
                </div>
              </form>
            </div>

            <aside className="lg:border-l lg:border-rule lg:pl-8">
              <Smartphone size={22} strokeWidth={1.5} className="text-ink-3" />
              <p className="mt-3 font-serif text-[18px] leading-snug">Экспорт остался на телефоне?</p>
              <p className="mt-2 text-[13.5px] leading-relaxed text-ink-2">
                Отсканируйте QR-код и отправьте архив по домашнему Wi-Fi. Без кабеля, облака и почты.
              </p>
              <Button variant="line" size="sm" className="mt-4" onClick={() => onNavigate('phone')}>
                Передать с телефона
              </Button>
            </aside>
          </div>
        )}

        {tab === 'guide' && (
          <div className="grid gap-x-10 gap-y-10 md:grid-cols-3">
            {GUIDES.map((g) => {
              const highlighted = highlightGuide === g.key
              return (
                <section
                  key={g.title}
                  className={`flex flex-col rounded-xl transition-colors ${
                    highlighted ? 'bg-accent-soft/50 p-4 -m-4 ring-1 ring-accent/40' : ''
                  }`}
                >
                  <SourceMark source={g.source} />
                  <h3 className="mt-1 font-serif text-[20px] font-medium">{g.title}</h3>
                  <ol className="mt-4 space-y-3 border-l border-rule pl-5">
                    {g.steps.map((s, i) => (
                      <li key={i} className="relative text-[13.5px] leading-relaxed text-ink-2">
                        <span className="absolute top-0 -left-[29px] grid size-4.5 place-items-center rounded-full bg-paper font-serif text-[12px] text-ink">
                          {i + 1}
                        </span>
                        {s}
                      </li>
                    ))}
                  </ol>
                  {g.note && (
                    <p className="mt-auto pt-5 text-[12.5px] leading-relaxed text-accent">{g.note}</p>
                  )}
                </section>
              )
            })}
          </div>
        )}

        {tab === 'history' && (
          importsHistory.length === 0 ? (
            <p className="py-10 text-[14px] text-ink-3">История импортов пока пуста.</p>
          ) : (
            <table className="w-full text-left text-[13.5px]">
              <thead className="text-[12px] text-ink-3">
                <tr className="border-b border-rule">
                  <th className="py-2 font-normal">Когда</th>
                  <th className="py-2 font-normal">Экспорт</th>
                  <th className="hidden py-2 font-normal sm:table-cell">Источник</th>
                  <th className="py-2 text-right font-normal">Добавлено</th>
                </tr>
              </thead>
              <tbody>
                {importsHistory.map((h) => (
                  <tr key={h.id} className="border-b border-rule">
                    <td className="py-3 pr-3 whitespace-nowrap text-ink-2">
                      {formatIsoDateTime(h.imported_at)}
                    </td>
                    <td className="py-3 pr-3 font-medium">
                      <div>{h.input_name || 'Импорт'}</div>
                      <div className="text-[12px] font-normal text-ink-3">
                        Чатов: {formatNumber(h.chats_count)} · Дублей пропущено: {formatNumber(h.skipped_duplicates)} · Медиа: {formatNumber(h.media_saved)}
                      </div>
                    </td>
                    <td className="hidden py-3 pr-3 sm:table-cell">
                      <SourceMark source={h.source} />
                    </td>
                    <td className="py-3 text-right whitespace-nowrap text-ink-2">
                      {formatMessagesCount(h.added_messages)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )
        )}
      </div>
    </div>
  )
}

function Step({ label, done, active }: { label: string; done?: boolean; active?: boolean }) {
  return (
    <li className={`flex items-center gap-2.5 ${done ? 'text-ink-2' : active ? 'text-ink' : 'text-ink-3'}`}>
      <span
        className={`grid size-4 place-items-center rounded-full border ${
          done ? 'border-ok bg-ok text-sheet' : active ? 'border-accent' : 'border-rule-2'
        }`}
      >
        {done && <Check size={10} strokeWidth={3} />}
        {active && <span className="size-1.5 rounded-full bg-accent" />}
      </span>
      {label}
    </li>
  )
}
