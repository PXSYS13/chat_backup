import React, { useEffect, useRef, useState } from 'react'
import { CalendarHeart, Download } from 'lucide-react'
import { api } from '../api'
import { Button } from '../components/Parts'
import { formatMessagesCount } from '../utils'
import {
  availableCards,
  CARD_SIZES,
  CARD_TITLES,
  describeCard,
  drawCard,
  loadCardFonts,
  type CardFormat,
  type CardKind,
  type CardPalette,
} from '../year/cards'
import type { YearSummary, YearSummaryResponse } from '../year/summary'
import '../year/fonts.css'

const FORMATS: { id: CardFormat; label: string }[] = [
  { id: 'story', label: 'Для сторис' },
  { id: 'feed', label: 'Для ленты' },
]

const PALETTE_OPTIONS: { id: CardPalette; label: string }[] = [
  { id: 'bordo', label: 'Бордо' },
  { id: 'porcelain', label: 'Светлая' },
  { id: 'graphite', label: 'Тёмная' },
]

function Choice<T extends string>({
  label,
  options,
  value,
  onChange,
}: {
  label: string
  options: { id: T; label: string }[]
  value: T
  onChange: (id: T) => void
}) {
  return (
    <div role="group" aria-label={label} className="flex rounded-lg bg-sheet-2 p-1 text-[13.5px]">
      {options.map((option) => (
        <button
          key={option.id}
          type="button"
          aria-pressed={value === option.id}
          onClick={() => onChange(option.id)}
          className={`h-8 cursor-pointer rounded-md px-3 transition-colors duration-150 ${
            value === option.id
              ? 'bg-sheet font-medium text-ink shadow-[0_1px_2px_rgba(20,20,30,0.12)]'
              : 'text-ink-2 hover:text-ink'
          }`}
        >
          {option.label}
        </button>
      ))}
    </div>
  )
}

function YearCard({
  kind,
  summary,
  format,
  palette,
  onError,
}: {
  kind: CardKind
  summary: YearSummary
  format: CardFormat
  palette: CardPalette
  onError: (message: string) => void
}) {
  const canvasRef = useRef<HTMLCanvasElement>(null)
  const size = CARD_SIZES[format]

  useEffect(() => {
    if (canvasRef.current) drawCard(canvasRef.current, kind, summary, format, palette)
  }, [kind, summary, format, palette])

  function save() {
    canvasRef.current?.toBlob((blob) => {
      if (!blob) {
        onError('Не получилось сохранить картинку. Попробуйте ещё раз.')
        return
      }
      const url = URL.createObjectURL(blob)
      const link = document.createElement('a')
      link.href = url
      link.download = `itogi-${summary.year}-${kind}-${size.width}x${size.height}.png`
      link.click()
      window.setTimeout(() => URL.revokeObjectURL(url), 10_000)
    }, 'image/png')
  }

  return (
    <figure className="min-w-0" data-testid={`year-card-${kind}`}>
      <canvas
        ref={canvasRef}
        width={size.width}
        height={size.height}
        role="img"
        aria-label={describeCard(kind, summary)}
        className="block h-auto w-full rounded-xl shadow-print"
      />
      <figcaption className="mt-3 flex items-center justify-between gap-3">
        <span className="truncate text-[14px] text-ink-2">{CARD_TITLES[kind]}</span>
        <Button variant="line" size="sm" onClick={save} aria-label={`Скачать карточку «${CARD_TITLES[kind]}»`}>
          <Download size={15} aria-hidden="true" />
          Скачать
        </Button>
      </figcaption>
    </figure>
  )
}

export function YearScreen({ onOpenImport }: { onOpenImport: () => void }) {
  const [year, setYear] = useState<number | null>(null)
  const [withNames, setWithNames] = useState(false)
  const [format, setFormat] = useState<CardFormat>('story')
  const [palette, setPalette] = useState<CardPalette>('bordo')
  const [data, setData] = useState<YearSummaryResponse | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [saveError, setSaveError] = useState<string | null>(null)
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    const ctrl = new AbortController()
    setError(null)
    Promise.all([api.getYearSummary({ year, names: withNames }, ctrl.signal), loadCardFonts()])
      .then(([response]) => {
        if (!ctrl.signal.aborted) setData(response)
      })
      .catch((err: Error) => {
        if (!ctrl.signal.aborted) setError(err.message || 'Не получилось посчитать итоги.')
      })
    return () => ctrl.abort()
  }, [year, withNames, attempt])

  const summary = data?.summary
  // На большом архиве подсчёт занимает секунду-две: прежние карточки остаются, но приглушены.
  const recounting = Boolean(
    summary && ((year !== null && year !== summary.year) || withNames !== summary.names_included),
  )
  return (
    <div className="scroll-thin min-h-0 flex-1 overflow-y-auto">
      <div className="mx-auto max-w-[1120px] px-5 pt-6 pb-14 sm:px-8 lg:px-10 lg:pt-9">
        <h1 className="font-serif text-[30px] leading-tight font-medium tracking-tight sm:text-[36px]">
          Итоги года в переписках
        </h1>
        <p className="mt-2 max-w-[62ch] text-[14.5px] text-ink-2">
          Картинки, которыми можно поделиться. Всё посчитано на этом компьютере и никуда не отправляется.
        </p>

        {error ? (
          <div role="alert" className="py-16">
            <p className="text-[15px] text-ink">{error}</p>
            <p className="mt-1 text-[14px] text-ink-2">Переписки целы, это касается только картинок.</p>
            <Button className="mt-4" onClick={() => setAttempt((n) => n + 1)}>
              Посчитать ещё раз
            </Button>
          </div>
        ) : !data ? (
          <p className="py-16 text-[14.5px] text-ink-3">Считаем сообщения за год…</p>
        ) : !summary ? (
          <div className="py-16">
            <CalendarHeart size={32} strokeWidth={1.4} className="text-ink-3" aria-hidden="true" />
            <p className="mt-4 font-serif text-[22px]">Пока не из чего подводить итоги</p>
            <p className="mt-1 text-[14px] text-ink-2">Добавьте хотя бы одну переписку, и карточки появятся здесь.</p>
            <Button className="mt-5" onClick={onOpenImport}>
              Добавить переписку
            </Button>
          </div>
        ) : (
          <>
            <div className="mt-6 flex flex-wrap items-center gap-x-4 gap-y-3">
              <select
                value={year ?? summary.year}
                onChange={(e) => setYear(Number(e.target.value))}
                aria-label="Год"
                className="h-10 cursor-pointer rounded-lg border border-rule-2 bg-sheet px-3 text-[14px] font-medium text-ink"
              >
                {data.years.map((item) => (
                  <option key={item.year} value={item.year}>
                    {item.year}, {formatMessagesCount(item.messages)}
                  </option>
                ))}
              </select>
              <Choice label="Размер картинки" options={FORMATS} value={format} onChange={setFormat} />
              <Choice label="Цвет" options={PALETTE_OPTIONS} value={palette} onChange={setPalette} />
              <label className="flex cursor-pointer items-center gap-2 text-[14px] text-ink">
                <input
                  type="checkbox"
                  checked={withNames}
                  onChange={(e) => setWithNames(e.target.checked)}
                  className="size-4 cursor-pointer accent-[var(--accent)]"
                />
                Показать имена
              </label>
            </div>
            <p className="mt-3 text-[13px] text-ink-3">
              {withNames
                ? 'На карточке «С кем пишем» видны названия чатов. Номера телефонов не показываем никогда.'
                : 'Имён, названий чатов и телефонов на картинках нет.'}
            </p>
            {saveError && (
              <p role="alert" className="mt-3 text-[14px] text-accent">
                {saveError}
              </p>
            )}
            <div
              aria-busy={recounting}
              className={`mt-7 grid grid-cols-1 gap-x-7 gap-y-9 transition-opacity duration-150 min-[520px]:grid-cols-2 xl:grid-cols-4 ${
                recounting ? 'opacity-50' : ''
              }`}
            >
              {availableCards(summary).map((kind) => (
                <YearCard
                  key={kind}
                  kind={kind}
                  summary={summary}
                  format={format}
                  palette={palette}
                  onError={setSaveError}
                />
              ))}
            </div>
          </>
        )}
      </div>
    </div>
  )
}
