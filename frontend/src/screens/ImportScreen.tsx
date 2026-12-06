import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  AlertTriangle,
  ArrowRight,
  Check,
  ChevronDown,
  ChevronUp,
  FolderDown,
  HardDrive,
  Plug,
  Plus,
  SlidersHorizontal,
  Smartphone,
  Table,
} from 'lucide-react'
import { api, ApiError } from '../api'
import {
  ALL_ACCEPTED_EXTENSIONS,
  BUILTIN_PLATFORMS,
  getPlatformGuide,
  getPlatformInfo,
  isCustomPlatformSlug,
  PLATFORM_GUIDES,
  type PlatformCategory,
} from '../platforms'
import type {
  DroppedFileEntry,
  ImportHistoryItem,
  ImportJobStatus,
  ImportOptions,
  PlatformMeta,
  Section,
} from '../types'
import {
  collectDroppedEntries,
  formatIsoDateTime,
  formatMessagesCount,
  formatNumber,
} from '../utils'
import { Button, PageHead, SourceMark } from '../components/Parts'
import { CsvJsonMapper } from '../components/CsvJsonMapper'
import { CustomSourceModal } from '../components/CustomSourceModal'

export type ImportTab = 'upload' | 'guide' | 'history'

const TABS: { id: ImportTab; label: string }[] = [
  { id: 'upload', label: 'Загрузить' },
  { id: 'guide', label: 'Как выгрузить чат' },
  { id: 'history', label: 'История импортов' },
]

const GUIDE_CATEGORIES: Array<{ id: 'all' | PlatformCategory; label: string }> = [
  { id: 'all', label: 'Все' },
  { id: 'messenger', label: 'Мессенджеры' },
  { id: 'social', label: 'Соцсети' },
  { id: 'work', label: 'Рабочие' },
  { id: 'generic', label: 'CSV / JSON' },
]

const TZ_OPTIONS: Array<{ value: string; label: string }> = [
  { value: '', label: 'Авто (как в файле)' },
  { value: '-720', label: 'UTC−12:00' },
  { value: '-480', label: 'UTC−08:00 (Лос-Анджелес)' },
  { value: '-300', label: 'UTC−05:00 (Нью-Йорк)' },
  { value: '0', label: 'UTC+00:00 (Лондон)' },
  { value: '60', label: 'UTC+01:00 (Берлин)' },
  { value: '120', label: 'UTC+02:00 (Киев / Рига)' },
  { value: '180', label: 'UTC+03:00 (Москва / Минск)' },
  { value: '240', label: 'UTC+04:00 (Самара / Тбилиси)' },
  { value: '300', label: 'UTC+05:00 (Екатеринбург / Астана)' },
  { value: '360', label: 'UTC+06:00 (Омск / Бишкек)' },
  { value: '420', label: 'UTC+07:00 (Новосибирск / Красноярск)' },
  { value: '480', label: 'UTC+08:00 (Иркутск)' },
  { value: '540', label: 'UTC+09:00 (Якутск)' },
  { value: '600', label: 'UTC+10:00 (Владивосток)' },
  { value: '720', label: 'UTC+12:00 (Камчатка)' },
]

interface TypedImportError {
  kind: 'html-export' | 'error-zip' | 'error-space' | 'generic'
  title: string
  message: string
  guideKey: string
  canMapTabular?: boolean
}

function classifyImportError(
  message: string,
  guideKey: string,
  errorCode?: string | null,
  lastFilename?: string | null,
): TypedImportError {
  const lower = (message || '').toLowerCase()
  const code = (errorCode || '').toLowerCase()
  const isTabularFile = Boolean(lastFilename && /\.(csv|tsv|json|jsonl)$/i.test(lastFilename))

  if (
    code === 'telegram_html' ||
    code === 'html_export' ||
    (lower.includes('html') && (guideKey === 'telegram' || lower.includes('telegram')))
  ) {
    return {
      kind: 'html-export',
      title: 'Нераспознанный HTML-экспорт Telegram',
      message,
      guideKey: 'telegram',
    }
  }
  if (
    code === 'corrupt_zip' ||
    code === 'bad_zip' ||
    lower.includes('badzipfile') ||
    lower.includes('поврежд') ||
    lower.includes('не является zip') ||
    lower.includes('обрезан')
  ) {
    return {
      kind: 'error-zip',
      title: 'Архив повреждён или скачан не до конца',
      message,
      guideKey: guideKey || 'general',
    }
  }
  if (
    code === 'no_space' ||
    code === 'enospc' ||
    lower.includes('no space left') ||
    lower.includes('не хватает места') ||
    lower.includes('недостаточно места')
  ) {
    return {
      kind: 'error-space',
      title: 'Не хватает места на диске',
      message,
      guideKey: 'general',
    }
  }
  return {
    kind: 'generic',
    title: 'Не удалось распознать экспорт',
    message,
    guideKey: guideKey || 'general',
    canMapTabular: isTabularFile,
  }
}

function isTabularOrJsonName(name: string): boolean {
  return /\.(csv|tsv|json|jsonl)$/i.test(name.trim())
}

export function ImportScreen({
  initialTab,
  pendingEntries,
  importsHistory,
  customPlatforms = [],
  onPlatformCreated,
  onClearPendingEntries,
  onImportComplete,
  onNavigate,
  onOpenChat,
}: {
  initialTab?: ImportTab
  pendingEntries: DroppedFileEntry[] | null
  importsHistory: ImportHistoryItem[]
  customPlatforms?: PlatformMeta[]
  onPlatformCreated?: (platform: PlatformMeta) => void
  onClearPendingEntries: () => void
  onImportComplete: (firstChatTargetId?: string | null) => Promise<void>
  onNavigate: (s: Section) => void
  onOpenChat: (targetId: string) => void
}) {
  const [tab, setTab] = useState<ImportTab>(initialTab || 'upload')
  const [highlightGuide, setHighlightGuide] = useState<string | null>(null)
  const [guideCategory, setGuideCategory] = useState<'all' | PlatformCategory>('all')

  const [sourceHint, setSourceHint] = useState<string>('')
  const [localPath, setLocalPath] = useState<string>('')
  const [dragOver, setDragOver] = useState(false)

  // Advanced collapsible import options
  const [showOptions, setShowOptions] = useState(false)
  const [tzOffsetStr, setTzOffsetStr] = useState('')
  const [chatTitleOverride, setChatTitleOverride] = useState('')

  // Universal CSV / JSON Column Mapper state
  const [mapperTarget, setMapperTarget] = useState<{
    entries?: DroppedFileEntry[]
    file?: File
    localPath?: string
  } | null>(null)
  const [lastAttemptEntries, setLastAttemptEntries] = useState<DroppedFileEntry[] | null>(null)
  const [lastAttemptPath, setLastAttemptPath] = useState<string | null>(null)

  // Custom source creator modal
  const [customModalOpen, setCustomModalOpen] = useState(false)

  // Active import job state
  const [uploadingLabel, setUploadingLabel] = useState<string | null>(null)
  const [job, setJob] = useState<ImportJobStatus | null>(null)
  const [uploadError, setUploadError] = useState<TypedImportError | null>(null)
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

  // If files were dropped globally on window, handle immediately
  useEffect(() => {
    if (pendingEntries && pendingEntries.length > 0) {
      const batch = pendingEntries
      onClearPendingEntries()
      setTab('upload')
      void handlePickedEntries(batch)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pendingEntries])

  const onlyCustomPlatforms = useMemo(
    () =>
      customPlatforms.filter(
        (cp) => !BUILTIN_PLATFORMS.some((b) => b.slug === cp.slug),
      ),
    [customPlatforms],
  )

  const selectedPlatformInfo = useMemo(
    () => (sourceHint ? getPlatformInfo(sourceHint, customPlatforms) : null),
    [sourceHint, customPlatforms],
  )

  const visibleGuides = useMemo(() => {
    return BUILTIN_PLATFORMS.filter(
      (p) => guideCategory === 'all' || p.category === guideCategory,
    ).map((p) => ({
      info: p,
      guide: PLATFORM_GUIDES[p.slug as keyof typeof PLATFORM_GUIDES] || getPlatformGuide(p.slug),
    }))
  }, [guideCategory])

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

  function buildImportOptions(extra?: ImportOptions): ImportOptions | undefined {
    const opts: ImportOptions = { ...(extra || {}) }
    if (opts.tz_offset_minutes === undefined && tzOffsetStr !== '') {
      const n = Number(tzOffsetStr)
      if (Number.isFinite(n)) opts.tz_offset_minutes = n
    }
    if (!opts.chat_title && chatTitleOverride.trim()) {
      opts.chat_title = chatTitleOverride.trim()
    }
    if (!opts.custom_source && isCustomPlatformSlug(sourceHint)) {
      opts.custom_source = sourceHint
    }
    const hasAny =
      opts.tz_offset_minutes != null ||
      Boolean(opts.custom_source) ||
      Boolean(opts.chat_title) ||
      Boolean(opts.csv_mapping)
    return hasAny ? opts : undefined
  }

  function startPolling(jobId: string, labelForError?: string) {
    stopPolling()
    const tick = async () => {
      try {
        const st = await api.getImportStatus(jobId)
        setJob(st)
        if (st.done) {
          setUploadingLabel(null)
          if (st.error) {
            setUploadError(
              classifyImportError(st.error, st.guide_key || 'general', st.error_code, labelForError),
            )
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
        setUploadError(
          classifyImportError(
            (err as Error).message || 'Потеряна связь с задачей импорта',
            'general',
            null,
            labelForError,
          ),
        )
      }
    }
    void tick()
  }

  async function handlePickedEntries(entries: DroppedFileEntry[]) {
    if (!entries.length) return
    setLastAttemptEntries(entries)
    setLastAttemptPath(null)

    // Auto-open Universal CSV/JSON Mapper when user chose CSV/JSON or a custom source with a single tabular/JSON file
    const first = entries[0]
    if (
      entries.length === 1 &&
      isTabularOrJsonName(first.file.name) &&
      (sourceHint === 'generic' || isCustomPlatformSlug(sourceHint))
    ) {
      resetFeedback()
      setMapperTarget({ entries, file: first.file })
      return
    }
    await startUpload(entries)
  }

  async function startUpload(entries: DroppedFileEntry[], overrideOptions?: ImportOptions) {
    if (!entries.length) return
    setMapperTarget(null)
    resetFeedback()
    const label = entries.length === 1 ? entries[0].file.name : `Файлов: ${entries.length}`
    setUploadingLabel(label)
    try {
      const effectiveHint =
        overrideOptions?.csv_mapping
          ? 'generic'
          : isCustomPlatformSlug(sourceHint)
            ? 'generic'
            : sourceHint || undefined
      const res = await api.uploadImport(entries, effectiveHint, buildImportOptions(overrideOptions))
      startPolling(res.job_id, entries[0]?.file.name)
    } catch (err) {
      setUploadingLabel(null)
      const guideKey =
        err instanceof ApiError && typeof err.data.guide_key === 'string'
          ? err.data.guide_key
          : 'general'
      const errorCode =
        err instanceof ApiError && typeof err.data.error_code === 'string'
          ? err.data.error_code
          : null
      setUploadError(
        classifyImportError(
          (err as Error).message || 'Не удалось загрузить файлы',
          guideKey,
          errorCode,
          entries[0]?.file.name,
        ),
      )
    }
  }

  async function startPathImport(pathStr: string, overrideOptions?: ImportOptions) {
    const p = pathStr.trim()
    if (!p) return
    setMapperTarget(null)
    setLastAttemptPath(p)
    setLastAttemptEntries(null)
    resetFeedback()
    setUploadingLabel(p)
    try {
      const effectiveHint =
        overrideOptions?.csv_mapping
          ? 'generic'
          : isCustomPlatformSlug(sourceHint)
            ? 'generic'
            : sourceHint || undefined
      const res = await api.importFromPath(p, effectiveHint, buildImportOptions(overrideOptions))
      startPolling(res.job_id, p)
    } catch (err) {
      setUploadingLabel(null)
      const guideKey =
        err instanceof ApiError && typeof err.data.guide_key === 'string'
          ? err.data.guide_key
          : 'general'
      const errorCode =
        err instanceof ApiError && typeof err.data.error_code === 'string'
          ? err.data.error_code
          : null
      setUploadError(
        classifyImportError(
          (err as Error).message || 'Не удалось импортировать указанный путь',
          guideKey,
          errorCode,
          p,
        ),
      )
    }
  }

  function handleLocalPathSubmit(e: React.FormEvent) {
    e.preventDefault()
    const p = localPath.trim()
    if (!p) return
    if (
      isTabularOrJsonName(p) &&
      (sourceHint === 'generic' || isCustomPlatformSlug(sourceHint))
    ) {
      resetFeedback()
      setMapperTarget({ localPath: p })
      return
    }
    void startPathImport(p)
  }

  const isRunning = Boolean(uploadingLabel && (!job || !job.done))
  const isDone = Boolean(job && job.done && !job.error)
  const warnings = Array.isArray(job?.result?.warnings) ? job!.result!.warnings! : []
  const isPartial = Boolean(isDone && warnings.length > 0)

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
        lead="Загружайте экспорты из WhatsApp, Telegram, ВКонтакте, Discord, Instagram, Messenger, Viber, Signal, X, Slack, Одноклассников или CSV/JSON. Повторный импорт добавит только новое — дубликаты пропускаются."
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
                accept={ALL_ACCEPTED_EXTENSIONS}
                className="hidden"
                onChange={(e) => {
                  const files = Array.from(e.target.files || []).map((f) => ({
                    file: f,
                    relPath: f.name,
                  }))
                  e.target.value = ''
                  if (files.length) void handlePickedEntries(files)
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
                  if (files.length) void handlePickedEntries(files)
                }}
              />

              {/* Шаг 1: Выбор платформы / автоопределение */}
              {!isRunning && (
                <div className="mb-5">
                  <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
                    <span className="font-serif text-[14px] italic text-ink-2">Источник экспорта</span>
                    {selectedPlatformInfo && (
                      <button
                        type="button"
                        onClick={() => {
                          setHighlightGuide(selectedPlatformInfo.slug)
                          setGuideCategory('all')
                          setTab('guide')
                        }}
                        className="cursor-pointer text-[12px] text-accent underline-offset-4 hover:underline"
                      >
                        Как выгрузить из {selectedPlatformInfo.label}?
                      </button>
                    )}
                  </div>
                  <div className="flex flex-wrap gap-1.5" role="radiogroup" aria-label="Платформа импорта">
                    <button
                      type="button"
                      role="radio"
                      aria-checked={sourceHint === ''}
                      onClick={() => setSourceHint('')}
                      className={`cursor-pointer rounded-full border px-3 py-1 text-[12.5px] transition-colors ${
                        sourceHint === ''
                          ? 'border-accent bg-accent-soft font-medium text-accent'
                          : 'border-rule bg-sheet text-ink-2 hover:border-rule-2 hover:text-ink'
                      }`}
                    >
                      Автоопределение
                    </button>
                    {BUILTIN_PLATFORMS.map((p) => {
                      const active = sourceHint === p.slug
                      return (
                        <button
                          key={p.slug}
                          type="button"
                          role="radio"
                          aria-checked={active}
                          onClick={() => setSourceHint(p.slug)}
                          className={`inline-flex cursor-pointer items-center gap-1.5 rounded-full border px-3 py-1 text-[12.5px] transition-colors ${
                            active
                              ? 'border-accent bg-accent-soft font-medium text-ink'
                              : 'border-rule bg-sheet text-ink-2 hover:border-rule-2 hover:text-ink'
                          }`}
                        >
                          <span
                            className="size-1.5 rounded-full"
                            style={{ backgroundColor: p.colorCss }}
                            aria-hidden="true"
                          />
                          <span>{p.label}</span>
                        </button>
                      )
                    })}
                    {onlyCustomPlatforms.map((cp) => {
                      const active = sourceHint === cp.slug
                      return (
                        <button
                          key={cp.slug}
                          type="button"
                          role="radio"
                          aria-checked={active}
                          onClick={() => setSourceHint(cp.slug)}
                          className={`inline-flex cursor-pointer items-center gap-1.5 rounded-full border px-3 py-1 text-[12.5px] transition-colors ${
                            active
                              ? 'border-accent bg-accent-soft font-medium text-ink'
                              : 'border-rule bg-sheet text-ink-2 hover:border-rule-2 hover:text-ink'
                          }`}
                        >
                          <SourceMark source={cp.slug} customPlatforms={customPlatforms} showDot />
                        </button>
                      )
                    })}
                    <button
                      type="button"
                      onClick={() => setCustomModalOpen(true)}
                      data-testid="btn-add-custom-source"
                      className="inline-flex cursor-pointer items-center gap-1 rounded-full border border-dashed border-accent/60 px-3 py-1 text-[12.5px] font-medium text-accent transition-colors hover:bg-accent-soft"
                    >
                      <Plus size={13} /> Свой источник
                    </button>
                  </div>
                </div>
              )}

              {/* Мастер колонок CSV/JSON (если активен) */}
              {mapperTarget ? (
                <CsvJsonMapper
                  file={mapperTarget.file}
                  localPath={mapperTarget.localPath}
                  selectedSource={sourceHint || 'generic'}
                  customPlatforms={customPlatforms}
                  disabled={isRunning}
                  onSelectSource={(slug) => setSourceHint(slug)}
                  onRequestCustomSource={() => setCustomModalOpen(true)}
                  onCancel={() => setMapperTarget(null)}
                  onStartImport={(opts) => {
                    if (mapperTarget.entries) {
                      void startUpload(mapperTarget.entries, opts)
                    } else if (mapperTarget.localPath) {
                      void startPathImport(mapperTarget.localPath, opts)
                    }
                  }}
                />
              ) : isRunning ? (
                /* Состояние: прогресс */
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
              ) : isPartial && job ? (
                /* Состояние: частичный успех (Magic Patterns 'partial') */
                <div
                  data-testid="import-partial-card"
                  className="cbk-pop-in rounded-2xl border border-rule bg-sheet px-6 py-7"
                >
                  <div className="flex items-center gap-3">
                    <span className="grid size-8 shrink-0 place-items-center rounded-full bg-wa-soft text-ok">
                      <Check size={17} strokeWidth={2.2} />
                    </span>
                    <p className="font-serif text-[20px]">Импорт завершён, но не целиком</p>
                  </div>
                  <p className="mt-3 max-w-xl text-[13.5px] leading-relaxed text-ink-2">
                    Сохранено {formatMessagesCount(job.result?.added ?? 0)}
                    {(job.result?.media_saved ?? 0) > 0
                      ? ` и ${formatNumber(job.result?.media_saved ?? 0)} медиафайлов`
                      : ''}
                    . Появилось предупреждений: {warnings.length} — повреждённые или отсутствующие файлы отмечены в
                    ленте. Можно повторить экспорт с медиа, дубли пропустятся.
                  </p>
                  <details className="mt-4 text-[13px]">
                    <summary className="cursor-pointer font-medium text-ink-2 hover:text-ink">
                      Какие файлы или события пропущены ({warnings.length})
                    </summary>
                    <ul className="mt-2 max-h-48 space-y-1 overflow-y-auto pl-4 font-mono text-[12px] text-ink-3">
                      {warnings.slice(0, 25).map((w, i) => (
                        <li key={i}>{typeof w === 'string' ? w : w.message || JSON.stringify(w)}</li>
                      ))}
                      {warnings.length > 25 && <li>… и ещё {warnings.length - 25}</li>}
                    </ul>
                  </details>
                  <div className="mt-5 flex flex-wrap gap-3">
                    <Button
                      onClick={() =>
                        importedFirstTarget ? onOpenChat(importedFirstTarget) : onNavigate('archive')
                      }
                    >
                      Открыть переписку <ArrowRight size={15} />
                    </Button>
                    <Button variant="quiet" onClick={resetFeedback}>
                      Импортировать ещё раз
                    </Button>
                  </div>
                </div>
              ) : isDone && job ? (
                /* Состояние: полный успех */
                <div className="cbk-pop-in rounded-2xl border border-rule bg-sheet px-6 py-8">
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
                /* Состояние: типизированная ошибка (Magic Patterns error / error-zip / error-space) */
                <div
                  role="alert"
                  data-error-kind={uploadError.kind}
                  className="cbk-pop-in rounded-2xl border border-accent/40 bg-accent-soft px-6 py-7"
                >
                  <div className="flex items-start gap-3">
                    <AlertTriangle size={20} className="mt-0.5 shrink-0 text-accent" />
                    <div className="min-w-0 flex-1">
                      <p className="font-serif text-[19px]">{uploadError.title}</p>
                      <p className="mt-1.5 max-w-lg text-[13.5px] leading-relaxed text-ink-2">
                        {uploadError.message}
                      </p>
                      <div className="mt-4 flex flex-wrap gap-2">
                        {uploadError.kind === 'error-zip' ? (
                          <Button variant="line" size="sm" onClick={() => onNavigate('phone')}>
                            Передать с телефона заново
                          </Button>
                        ) : uploadError.kind === 'error-space' ? (
                          <Button variant="line" size="sm" onClick={() => onNavigate('connections')}>
                            Настроить копию на другом диске
                          </Button>
                        ) : (
                          <Button
                            variant="line"
                            size="sm"
                            onClick={() => {
                              setHighlightGuide(uploadError.guideKey)
                              setGuideCategory('all')
                              setTab('guide')
                            }}
                          >
                            {uploadError.kind === 'html-export'
                              ? 'Как сделать экспорт в JSON'
                              : 'Как выгрузить правильно'}
                          </Button>
                        )}

                        {uploadError.canMapTabular && (lastAttemptEntries?.[0] || lastAttemptPath) && (
                          <Button
                            variant="line"
                            size="sm"
                            onClick={() => {
                              setUploadError(null)
                              if (lastAttemptEntries?.[0]) {
                                setMapperTarget({
                                  entries: lastAttemptEntries,
                                  file: lastAttemptEntries[0].file,
                                })
                              } else if (lastAttemptPath) {
                                setMapperTarget({ localPath: lastAttemptPath })
                              }
                            }}
                          >
                            <Table size={14} /> Настроить колонки CSV / JSON
                          </Button>
                        )}

                        <Button variant="quiet" size="sm" onClick={resetFeedback}>
                          Попробовать другой файл
                        </Button>
                      </div>
                    </div>
                  </div>
                </div>
              ) : (
                /* Состояние: ожидание файла / папки */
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
                    if (entries.length > 0) void handlePickedEntries(entries)
                  }}
                  className={`flex flex-col items-center rounded-2xl border-2 border-dashed px-6 py-12 text-center transition-colors ${
                    dragOver ? 'border-accent bg-accent-soft/40' : 'border-rule-2 bg-sheet'
                  }`}
                >
                  <FolderDown size={34} strokeWidth={1.4} className="text-ink-3" />
                  <p className="mt-4 font-serif text-[22px] leading-snug">
                    {selectedPlatformInfo
                      ? `Перетащите экспорт ${selectedPlatformInfo.label}`
                      : 'Перетащите сюда файл или папку экспорта'}
                  </p>
                  <p className="mt-2 max-w-md text-[13.5px] leading-relaxed text-ink-2">
                    {selectedPlatformInfo
                      ? `Поддерживаемые форматы: ${selectedPlatformInfo.acceptedExts.join(', ')} или распакованная папка.`
                      : 'ZIP, TXT, JSON, HTML, CSV, JS (X/Twitter), viber.db или целая папка. Платформа определится автоматически.'}
                  </p>
                  <div className="mt-6 flex flex-wrap justify-center gap-3">
                    <Button onClick={() => fileInputRef.current?.click()}>Выбрать файл</Button>
                    <Button variant="line" onClick={() => folderInputRef.current?.click()}>
                      Выбрать папку
                    </Button>
                  </div>
                  {(sourceHint === 'generic' || isCustomPlatformSlug(sourceHint)) && (
                    <p className="mt-4 text-[12.5px] text-ink-3">
                      После выбора файла .csv, .tsv или .json откроется мастер сопоставления колонок с предпросмотром.
                    </p>
                  )}
                </div>
              )}

              {/* Свертываемые параметры импорта (часовой пояс WhatsApp / имя чата) */}
              {!isRunning && !mapperTarget && (
                <div className="mt-5 rounded-xl border border-rule bg-sheet">
                  <button
                    type="button"
                    onClick={() => setShowOptions((v) => !v)}
                    aria-expanded={showOptions}
                    className="flex w-full cursor-pointer items-center justify-between gap-2 px-4 py-3 text-left text-[13.5px] font-medium text-ink-2 transition-colors hover:text-ink"
                  >
                    <span className="flex items-center gap-2">
                      <SlidersHorizontal size={15} className="text-ink-3" />
                      Параметры импорта (часовой пояс, название чата)
                      {(tzOffsetStr !== '' || chatTitleOverride.trim()) && (
                        <span className="rounded-full bg-accent-soft px-2 py-0.5 text-[11px] text-accent">
                          настроено
                        </span>
                      )}
                    </span>
                    {showOptions ? <ChevronUp size={16} /> : <ChevronDown size={16} />}
                  </button>
                  {showOptions && (
                    <div className="grid gap-4 border-t border-rule px-4 py-4 sm:grid-cols-2">
                      <label className="block">
                        <span className="text-[12px] text-ink-3">Часовой пояс (для WhatsApp / CSV)</span>
                        <select
                          value={tzOffsetStr}
                          onChange={(e) => setTzOffsetStr(e.target.value)}
                          className="mt-1 h-9 w-full rounded-lg border border-rule bg-paper px-2.5 text-[13px] text-ink outline-none focus:border-accent"
                        >
                          {TZ_OPTIONS.map((o) => (
                            <option key={o.value || 'auto'} value={o.value}>
                              {o.label}
                            </option>
                          ))}
                        </select>
                      </label>
                      <label className="block">
                        <span className="text-[12px] text-ink-3">Переопределить название чата (опц.)</span>
                        <input
                          value={chatTitleOverride}
                          onChange={(e) => setChatTitleOverride(e.target.value)}
                          placeholder="Оставьте пустым — возьмётся из экспорта"
                          className="mt-1 h-9 w-full rounded-lg border border-rule bg-paper px-2.5 text-[13px] text-ink outline-none focus:border-accent placeholder:text-ink-3"
                        />
                      </label>
                    </div>
                  )}
                </div>
              )}

              {/* Импорт локального пути */}
              {!mapperTarget && (
                <form onSubmit={handleLocalPathSubmit} className="mt-7">
                  <label className="flex items-center gap-2 text-[14px] font-medium">
                    <HardDrive size={16} strokeWidth={1.7} className="text-ink-3" />
                    Большой экспорт с диска — от 1 ГБ или папка
                  </label>
                  <p className="mt-1 text-[13px] text-ink-2">
                    Укажите путь к файлу, архиву, базе viber.db или папке на диске — прочитается на месте, без
                    лишнего копирования.
                  </p>
                  <div className="mt-3 flex flex-col gap-2 sm:flex-row">
                    <input
                      value={localPath}
                      onChange={(e) => setLocalPath(e.target.value)}
                      placeholder="D:\Telegram Desktop\ChatExport_2026-06-14"
                      aria-label="Путь к файлу или папке на диске"
                      className="h-10 min-w-0 flex-1 rounded-lg border border-rule bg-sheet px-3 font-mono text-[13px] text-ink outline-none focus:border-accent placeholder:text-ink-3"
                    />
                    <div className="flex gap-2">
                      {isTabularOrJsonName(localPath) && (
                        <Button
                          variant="quiet"
                          disabled={isRunning || !localPath.trim()}
                          onClick={() => {
                            resetFeedback()
                            setMapperTarget({ localPath: localPath.trim() })
                          }}
                        >
                          <Table size={15} /> Колонки
                        </Button>
                      )}
                      <Button type="submit" variant="line" disabled={isRunning || !localPath.trim()}>
                        Импортировать с диска
                      </Button>
                    </div>
                  </div>
                </form>
              )}
            </div>

            {/* Правая колонка: альтернативные способы пополнения */}
            <aside className="space-y-8 lg:border-l lg:border-rule lg:pl-8">
              <div>
                <Smartphone size={22} strokeWidth={1.5} className="text-ink-3" />
                <p className="mt-3 font-serif text-[18px] leading-snug">Экспорт остался на телефоне?</p>
                <p className="mt-2 text-[13.5px] leading-relaxed text-ink-2">
                  Отсканируйте QR-код и отправьте архив по домашнему Wi-Fi. Без кабеля, облака и почты.
                </p>
                <Button variant="line" size="sm" className="mt-4" onClick={() => onNavigate('phone')}>
                  Передать с телефона
                </Button>
              </div>

              <div className="border-t border-rule pt-7">
                <Plug size={21} strokeWidth={1.5} className="text-ink-3" />
                <p className="mt-3 font-serif text-[18px] leading-snug">Нужен автобэкап?</p>
                <p className="mt-2 text-[13.5px] leading-relaxed text-ink-2">
                  Подключите Telegram, Discord, ВКонтакте, Slack, базу Viber или наблюдаемую папку облачного диска —
                  новые сообщения будут сохраняться по расписанию.
                </p>
                <Button variant="line" size="sm" className="mt-4" onClick={() => onNavigate('connections')}>
                  Открыть подключения
                </Button>
              </div>
            </aside>
          </div>
        )}

        {tab === 'guide' && (
          <div>
            <div className="mb-7 flex flex-wrap items-center gap-2">
              {GUIDE_CATEGORIES.map((cat) => (
                <button
                  key={cat.id}
                  type="button"
                  onClick={() => setGuideCategory(cat.id)}
                  className={`cursor-pointer rounded-full border px-3 py-1 text-[13px] transition-colors ${
                    guideCategory === cat.id
                      ? 'border-accent bg-accent-soft font-medium text-accent'
                      : 'border-rule bg-sheet text-ink-2 hover:border-rule-2 hover:text-ink'
                  }`}
                >
                  {cat.label}
                </button>
              ))}
            </div>

            <div className="grid gap-x-9 gap-y-10 md:grid-cols-2 xl:grid-cols-3">
              {visibleGuides.map(({ info, guide }) => {
                const highlighted = highlightGuide === info.slug
                return (
                  <section
                    key={info.slug}
                    className={`flex flex-col rounded-xl transition-colors ${
                      highlighted ? 'bg-accent-soft/50 p-4 -m-4 ring-1 ring-accent/40' : ''
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <SourceMark source={info.slug} showDot />
                      {guide.subtitle && (
                        <span className="text-[11.5px] text-ink-3">{guide.subtitle}</span>
                      )}
                    </div>
                    <h3 className="mt-1 font-serif text-[20px] font-medium">{guide.title}</h3>
                    <ol className="mt-4 space-y-3 border-l border-rule pl-5">
                      {guide.steps.map((s, i) => (
                        <li key={i} className="relative text-[13.5px] leading-relaxed text-ink-2">
                          <span className="absolute top-0 -left-[29px] grid size-4.5 place-items-center rounded-full bg-paper font-serif text-[12px] text-ink">
                            {i + 1}
                          </span>
                          {s}
                        </li>
                      ))}
                    </ol>
                    {guide.note && (
                      <p className="mt-auto pt-4 text-[12.5px] leading-relaxed text-accent">{guide.note}</p>
                    )}
                    <div className="mt-4 pt-1">
                      <button
                        type="button"
                        onClick={() => {
                          setSourceHint(info.slug)
                          setTab('upload')
                        }}
                        className="cursor-pointer text-[12.5px] font-medium text-ink-2 underline-offset-4 hover:text-accent hover:underline"
                      >
                        Выбрать для импорта →
                      </button>
                    </div>
                  </section>
                )
              })}
            </div>
          </div>
        )}

        {tab === 'history' &&
          (importsHistory.length === 0 ? (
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
                        Чатов: {formatNumber(h.chats_count)} · Дублей пропущено:{' '}
                        {formatNumber(h.skipped_duplicates)} · Медиа: {formatNumber(h.media_saved)}
                      </div>
                    </td>
                    <td className="hidden py-3 pr-3 sm:table-cell">
                      <SourceMark source={h.source} customPlatforms={customPlatforms} showDot />
                    </td>
                    <td className="py-3 text-right whitespace-nowrap text-ink-2">
                      {formatMessagesCount(h.added_messages)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          ))}
      </div>

      <CustomSourceModal
        open={customModalOpen}
        onClose={() => setCustomModalOpen(false)}
        onCreated={(platform) => {
          onPlatformCreated?.(platform)
          setSourceHint(platform.slug)
        }}
      />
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
