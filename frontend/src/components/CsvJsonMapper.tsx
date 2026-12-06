import React, { useEffect, useMemo, useState } from 'react'
import { AlertTriangle, ArrowRight, Plus, RefreshCw, Table, X } from 'lucide-react'
import { api } from '../api'
import { BUILTIN_PLATFORMS } from '../platforms'
import type {
  CsvJsonColumnMapping,
  ImportOptions,
  ImportPreviewResult,
  PlatformMeta,
} from '../types'
import { isSelfAuthor } from '../utils'
import { Button, SourceMark } from './Parts'

const DATE_FORMAT_PRESETS: Array<{ value: string; label: string }> = [
  { value: '', label: 'Определить автоматически' },
  { value: '%Y-%m-%d %H:%M:%S', label: 'ГГГГ-ММ-ДД ЧЧ:ММ:СС (ISO)' },
  { value: '%d.%m.%Y %H:%M:%S', label: 'ДД.ММ.ГГГГ ЧЧ:ММ:СС' },
  { value: '%d.%m.%Y %H:%M', label: 'ДД.ММ.ГГГГ ЧЧ:ММ' },
  { value: '%m/%d/%Y %H:%M', label: 'ММ/ДД/ГГГГ ЧЧ:ММ' },
  { value: 'unix', label: 'Unix timestamp (секунды / мс)' },
]

const TZ_OFFSETS: Array<{ value: string; label: string }> = [
  { value: '', label: 'Как в файле (без смещения)' },
  { value: '-720', label: 'UTC−12:00' },
  { value: '-480', label: 'UTC−08:00' },
  { value: '-300', label: 'UTC−05:00' },
  { value: '0', label: 'UTC+00:00' },
  { value: '60', label: 'UTC+01:00' },
  { value: '120', label: 'UTC+02:00' },
  { value: '180', label: 'UTC+03:00 (Москва)' },
  { value: '240', label: 'UTC+04:00' },
  { value: '300', label: 'UTC+05:00 (Екатеринбург)' },
  { value: '360', label: 'UTC+06:00' },
  { value: '420', label: 'UTC+07:00 (Новосибирск)' },
  { value: '480', label: 'UTC+08:00' },
  { value: '600', label: 'UTC+10:00 (Владивосток)' },
]

function cellStr(row: Record<string, unknown>, col?: string): string {
  if (!col) return ''
  const v = row[col]
  if (v == null) return ''
  if (typeof v === 'object') {
    try {
      return JSON.stringify(v)
    } catch {
      return String(v)
    }
  }
  return String(v)
}

export function CsvJsonMapper({
  file,
  localPath,
  selectedSource,
  customPlatforms,
  disabled,
  onSelectSource,
  onRequestCustomSource,
  onStartImport,
  onCancel,
}: {
  file?: File | null
  localPath?: string | null
  selectedSource: string
  customPlatforms: PlatformMeta[]
  disabled?: boolean
  onSelectSource: (slug: string) => void
  onRequestCustomSource: () => void
  onStartImport: (options: ImportOptions) => void
  onCancel: () => void
}) {
  const [preview, setPreview] = useState<ImportPreviewResult | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const [dateCol, setDateCol] = useState('')
  const [authorCol, setAuthorCol] = useState('')
  const [textCol, setTextCol] = useState('')
  const [chatCol, setChatCol] = useState('')
  const [mediaCol, setMediaCol] = useState('')
  const [dateFormat, setDateFormat] = useState('')
  const [tzOffset, setTzOffset] = useState('')
  const [chatTitle, setChatTitle] = useState('')

  const targetLabel = file ? file.name : localPath || 'Файл'

  async function loadPreview() {
    if (!file && !localPath) return
    setLoading(true)
    setError(null)
    try {
      const res = file
        ? await api.previewImportFile(file)
        : await api.previewImportPath(localPath!)
      setPreview(res)
      const sug = res.suggested_mapping || {}
      setDateCol(sug.date || '')
      setAuthorCol(sug.author || '')
      setTextCol(sug.text || '')
      setChatCol(sug.chat || '')
      setMediaCol(sug.media || '')
      setDateFormat(sug.date_format || '')
      if (!chatTitle && file) {
        setChatTitle(file.name.replace(/\.(csv|tsv|json|jsonl|txt)$/i, ''))
      }
    } catch (err) {
      setError((err as Error).message || 'Не удалось прочитать структуру файла')
      setPreview(null)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void loadPreview()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [file, localPath])

  const columns = preview?.columns || []
  const sampleRows = preview?.sample_rows || []
  const previewBubbles = useMemo(() => {
    return sampleRows.slice(0, 3).map((row, idx) => {
      const author = cellStr(row, authorCol) || (idx % 2 === 0 ? 'Собеседник' : 'Я')
      const text = cellStr(row, textCol) || '—'
      const date = cellStr(row, dateCol) || '—'
      const chat = cellStr(row, chatCol) || chatTitle || 'Импорт'
      const media = cellStr(row, mediaCol)
      return { author, text, date, chat, media, mine: isSelfAuthor(author) }
    })
  }, [sampleRows, dateCol, authorCol, textCol, chatCol, mediaCol, chatTitle])

  const effectiveSource = selectedSource || 'generic'
  const canImport = Boolean(!loading && preview && dateCol && (textCol || mediaCol))

  function handleConfirm() {
    if (!canImport || disabled) return
    const mapping: CsvJsonColumnMapping = {
      date: dateCol || undefined,
      author: authorCol || undefined,
      text: textCol || undefined,
      chat: chatCol || undefined,
      media: mediaCol || undefined,
      date_format: dateFormat || undefined,
      delimiter: preview?.delimiter || undefined,
      source_slug: effectiveSource,
    }
    const tzNum = tzOffset !== '' ? Number(tzOffset) : null
    if (tzNum != null && Number.isFinite(tzNum)) {
      mapping.tz_offset_minutes = tzNum
    }
    const opts: ImportOptions = {
      csv_mapping: mapping,
      tz_offset_minutes: tzNum != null && Number.isFinite(tzNum) ? tzNum : null,
      custom_source: effectiveSource !== 'generic' ? effectiveSource : null,
      chat_title: chatTitle.trim() || null,
    }
    onStartImport(opts)
  }

  return (
    <div
      data-testid="csv-json-mapper"
      className="cbk-pop-in rounded-2xl border border-rule bg-sheet p-5 shadow-print sm:p-6"
    >
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-rule pb-4">
        <div className="min-w-0">
          <div className="flex items-center gap-2 text-[12px] text-ink-3">
            <Table size={14} className="text-accent" />
            <span>Мастер сопоставления колонок CSV / JSON</span>
            {preview?.format && (
              <span className="rounded bg-sheet-2 px-1.5 py-0.5 font-mono text-[11px] uppercase text-ink-2">
                {preview.format}
                {preview.delimiter ? ` (${preview.delimiter === '\t' ? 'TAB' : preview.delimiter})` : ''}
              </span>
            )}
          </div>
          <h3 className="mt-1 truncate font-serif text-[20px] font-medium">{targetLabel}</h3>
        </div>
        <button
          type="button"
          onClick={onCancel}
          aria-label="Закрыть мастер колонок"
          className="grid size-8 shrink-0 cursor-pointer place-items-center rounded-full text-ink-3 hover:bg-sheet-2 hover:text-ink"
        >
          <X size={16} />
        </button>
      </div>

      {loading ? (
        <div className="py-12 text-center text-[13.5px] text-ink-3">
          Читаем заголовки и первые строки файла…
        </div>
      ) : error ? (
        <div className="my-4 rounded-xl border border-accent/40 bg-accent-soft p-4">
          <div className="flex items-start gap-2.5">
            <AlertTriangle size={17} className="mt-0.5 shrink-0 text-accent" />
            <div className="min-w-0 flex-1">
              <div className="text-[14px] font-medium text-ink">Не удалось разобрать таблицу</div>
              <p className="mt-1 text-[13px] text-ink-2">{error}</p>
              <div className="mt-3 flex gap-2">
                <Button variant="line" size="sm" onClick={() => void loadPreview()}>
                  <RefreshCw size={13} /> Повторить
                </Button>
                <Button variant="quiet" size="sm" onClick={onCancel}>
                  Отмена
                </Button>
              </div>
            </div>
          </div>
        </div>
      ) : (
        <div className="mt-5 space-y-6">
          {/* Таблица исходных строк */}
          {columns.length > 0 && sampleRows.length > 0 && (
            <div>
              <div className="mb-2 flex items-baseline justify-between text-[12px] text-ink-3">
                <span>Первые строки файла ({columns.length} полей)</span>
                {preview?.row_count_estimate != null && (
                  <span>Всего строк: ~{preview.row_count_estimate.toLocaleString('ru-RU')}</span>
                )}
              </div>
              <div className="scroll-thin overflow-x-auto rounded-lg border border-rule bg-paper">
                <table className="w-full text-left text-[12px]">
                  <thead className="border-b border-rule bg-sheet-2 text-ink-2">
                    <tr>
                      {columns.slice(0, 8).map((c) => (
                        <th key={c} className="px-2.5 py-2 font-mono font-medium whitespace-nowrap">
                          {c}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-rule">
                    {sampleRows.slice(0, 4).map((row, rIdx) => (
                      <tr key={rIdx}>
                        {columns.slice(0, 8).map((c) => (
                          <td
                            key={c}
                            className="max-w-[180px] truncate px-2.5 py-1.5 text-ink-2"
                            title={cellStr(row, c)}
                          >
                            {cellStr(row, c) || <span className="text-ink-3">—</span>}
                          </td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {/* Сопоставление полей */}
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            <ColumnSelect
              label="Дата и время *"
              value={dateCol}
              columns={columns}
              onChange={setDateCol}
            />
            <ColumnSelect
              label="Автор"
              value={authorCol}
              columns={columns}
              onChange={setAuthorCol}
            />
            <ColumnSelect
              label="Текст сообщения *"
              value={textCol}
              columns={columns}
              onChange={setTextCol}
            />
            <ColumnSelect
              label="Чат / канал (опц.)"
              value={chatCol}
              columns={columns}
              onChange={setChatCol}
            />
            <ColumnSelect
              label="Медиа / файл (опц.)"
              value={mediaCol}
              columns={columns}
              onChange={setMediaCol}
            />
            <label className="block">
              <span className="text-[12px] text-ink-3">Название чата (если не в колонке)</span>
              <input
                value={chatTitle}
                onChange={(e) => setChatTitle(e.target.value)}
                placeholder="Например: Рабочий архив"
                className="mt-1 h-9 w-full rounded-lg border border-rule bg-paper px-2.5 text-[13px] text-ink outline-none focus:border-accent placeholder:text-ink-3"
              />
            </label>
          </div>

          {/* Дополнительные параметры и выбор платформы */}
          <div className="grid gap-3 border-t border-rule pt-4 sm:grid-cols-3">
            <label className="block">
              <span className="text-[12px] text-ink-3">Формат даты</span>
              <select
                value={dateFormat}
                onChange={(e) => setDateFormat(e.target.value)}
                className="mt-1 h-9 w-full rounded-lg border border-rule bg-paper px-2.5 text-[13px] text-ink outline-none focus:border-accent"
              >
                {DATE_FORMAT_PRESETS.map((p) => (
                  <option key={p.value || 'auto'} value={p.value}>
                    {p.label}
                  </option>
                ))}
              </select>
            </label>

            <label className="block">
              <span className="text-[12px] text-ink-3">Часовой пояс</span>
              <select
                value={tzOffset}
                onChange={(e) => setTzOffset(e.target.value)}
                className="mt-1 h-9 w-full rounded-lg border border-rule bg-paper px-2.5 text-[13px] text-ink outline-none focus:border-accent"
              >
                {TZ_OFFSETS.map((t) => (
                  <option key={t.value || 'none'} value={t.value}>
                    {t.label}
                  </option>
                ))}
              </select>
            </label>

            <div>
              <span className="block text-[12px] text-ink-3">Платформа / источник</span>
              <div className="mt-1 flex gap-1.5">
                <select
                  value={effectiveSource}
                  onChange={(e) => onSelectSource(e.target.value)}
                  className="h-9 min-w-0 flex-1 rounded-lg border border-rule bg-paper px-2.5 text-[13px] text-ink outline-none focus:border-accent"
                >
                  {BUILTIN_PLATFORMS.map((p) => (
                    <option key={p.slug} value={p.slug}>
                      {p.label}
                    </option>
                  ))}
                  {customPlatforms
                    .filter((cp) => !BUILTIN_PLATFORMS.some((b) => b.slug === cp.slug))
                    .map((cp) => (
                      <option key={cp.slug} value={cp.slug}>
                        {cp.display_name}
                      </option>
                    ))}
                </select>
                <button
                  type="button"
                  onClick={onRequestCustomSource}
                  title="Создать свой источник"
                  aria-label="Создать свой источник"
                  className="grid size-9 shrink-0 cursor-pointer place-items-center rounded-lg border border-rule bg-paper text-accent transition-colors hover:bg-accent-soft"
                >
                  <Plus size={15} />
                </button>
              </div>
            </div>
          </div>

          {/* Живой предпросмотр 3 сообщений */}
          {previewBubbles.length > 0 && (
            <div className="rounded-xl border border-rule bg-paper p-4">
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2 text-[12px] text-ink-3">
                <span>Предпросмотр сообщений ({previewBubbles.length} из примера)</span>
                <SourceMark source={effectiveSource} customPlatforms={customPlatforms} variant="pill" showDot />
              </div>
              <div className="space-y-2.5">
                {previewBubbles.map((b, i) => (
                  <div key={i} className={`flex flex-col ${b.mine ? 'items-end' : 'items-start'}`}>
                    <div
                      className={`max-w-[85%] px-3.5 py-2 text-[13.5px] leading-relaxed ${
                        b.mine
                          ? 'rounded-2xl rounded-br-md bg-mine text-ink'
                          : 'rounded-2xl rounded-bl-md border border-rule bg-sheet text-ink'
                      }`}
                    >
                      <div className="whitespace-pre-wrap break-words">{b.text}</div>
                      {b.media && (
                        <div className="mt-1 font-mono text-[11.5px] text-ink-3">Вложение: {b.media}</div>
                      )}
                    </div>
                    <div className="mt-0.5 flex items-center gap-2 px-1 text-[11px] text-ink-3">
                      <span className="font-medium text-ink-2">{b.author}</span>
                      <span>{b.date}</span>
                      {chatCol && <span>· {b.chat}</span>}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          )}

          {!canImport && (
            <p className="text-[12.5px] text-accent">
              Выберите колонку с датой и колонку с текстом (или вложением), чтобы продолжить.
            </p>
          )}

          <div className="flex flex-wrap items-center justify-end gap-2 border-t border-rule pt-4">
            <Button variant="quiet" onClick={onCancel} disabled={disabled}>
              Отмена
            </Button>
            <Button onClick={handleConfirm} disabled={!canImport || disabled}>
              Импортировать с этой разметкой <ArrowRight size={15} />
            </Button>
          </div>
        </div>
      )}
    </div>
  )
}

function ColumnSelect({
  label,
  value,
  columns,
  onChange,
}: {
  label: string
  value: string
  columns: string[]
  onChange: (v: string) => void
}) {
  return (
    <label className="block">
      <span className="text-[12px] text-ink-3">{label}</span>
      <select
        value={value}
        onChange={(e) => onChange(e.target.value)}
        className="mt-1 h-9 w-full rounded-lg border border-rule bg-paper px-2.5 text-[13px] text-ink outline-none focus:border-accent"
      >
        <option value="">— не выбрано —</option>
        {columns.map((c) => (
          <option key={c} value={c}>
            {c}
          </option>
        ))}
      </select>
    </label>
  )
}
