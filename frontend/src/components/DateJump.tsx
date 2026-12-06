import React, { useEffect, useMemo, useState } from 'react'
import { ChevronLeft, ChevronRight } from 'lucide-react'
import { api } from '../api'
import type { ChatTimelineResponse, TimelineDay, TimelineYear } from '../types'
import {
  formatMessagesCount,
  formatNumber,
  MONTHS_RU_GEN,
  MONTHS_RU_SHORT,
  parseRuDateInput,
} from '../utils'

const MONTHS_FULL_LABEL = ['Янв', 'Фев', 'Мар', 'Апр', 'Май', 'Июн', 'Июл', 'Авг', 'Сен', 'Окт', 'Ноя', 'Дек']

function daysInMonth(year: number, monthIndex: number): number {
  return new Date(year, monthIndex + 1, 0).getDate()
}

/** Понедельник — первый день недели (0..6). */
function mondayOffset(year: number, monthIndex: number): number {
  return (new Date(year, monthIndex, 1).getDay() + 6) % 7
}

function pad2(n: number): string {
  return String(n).padStart(2, '0')
}

function extractDaysForYear(data: ChatTimelineResponse | null, year: number | null): TimelineDay[] {
  if (!data || year == null) return []
  const prefix = `${year}-`
  const fromRoot = Array.isArray(data.days)
    ? data.days.filter((d) => d && typeof d.date === 'string' && d.date.startsWith(prefix))
    : []
  if (fromRoot.length > 0) return fromRoot
  const yrEntry = (data.years || []).find((y) => typeof y === 'object' && y.year === year)
  if (yrEntry && Array.isArray(yrEntry.days)) {
    return yrEntry.days.filter((d) => d && typeof d.date === 'string' && d.date.startsWith(prefix))
  }
  return []
}

/**
 * Переход к дате: годовая тепловая карта по дням (12 мини-месяцев × 7 колонок Пн–Вс),
 * с плавным переходом к сетке месяцев, если дневные данные ещё загружаются или отсутствуют.
 */
export function DateJump({
  targetId,
  onJumpToMsg,
  onClose,
}: {
  targetId: string
  onJumpToMsg: (msgId: number) => void
  onClose: () => void
}) {
  const [timeline, setTimeline] = useState<ChatTimelineResponse | null>(null)
  const [daysByYear, setDaysByYear] = useState<Record<number, TimelineDay[]>>({})
  const [loading, setLoading] = useState(true)
  const [loadingYearDays, setLoadingYearDays] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [selectedYear, setSelectedYear] = useState<number | null>(null)
  const [dateInput, setDateInput] = useState('')
  const [dateError, setDateError] = useState<string | null>(null)
  const [jumpingDate, setJumpingDate] = useState(false)

  // Начальная загрузка структуры годов + дневных данных (если сервер отдаёт их сразу)
  useEffect(() => {
    const ctrl = new AbortController()
    setLoading(true)
    setError(null)
    setDaysByYear({})
    api
      .getChatTimeline(targetId, { include_days: true }, ctrl.signal)
      .then((data) => {
        setTimeline(data)
        const normalizedYears: number[] = []
        if (Array.isArray(data.years)) {
          for (const entry of data.years as Array<TimelineYear | number>) {
            const yVal = typeof entry === 'number' ? entry : entry?.year
            if (typeof yVal === 'number' && Number.isFinite(yVal)) normalizedYears.push(yVal)
          }
        }
        if (Array.isArray(data.year_list)) {
          for (const yVal of data.year_list) {
            if (typeof yVal === 'number' && !normalizedYears.includes(yVal)) normalizedYears.push(yVal)
          }
        }
        normalizedYears.sort((a, b) => b - a)
        const latestYear = normalizedYears[0] ?? null
        setSelectedYear(latestYear)

        const initialCache: Record<number, TimelineDay[]> = {}
        if (Array.isArray(data.days) && data.days.length > 0) {
          for (const d of data.days) {
            if (!d || typeof d.date !== 'string') continue
            const yNum = Number(d.date.slice(0, 4))
            if (!Number.isFinite(yNum)) continue
            if (!initialCache[yNum]) initialCache[yNum] = []
            initialCache[yNum].push(d)
          }
        }
        if (latestYear != null && !initialCache[latestYear]) {
          const fromNested = extractDaysForYear(data, latestYear)
          if (fromNested.length > 0) initialCache[latestYear] = fromNested
        }
        setDaysByYear(initialCache)
      })
      .catch((err) => {
        if ((err as Error).name !== 'AbortError') {
          setError((err as Error).message || 'Не удалось загрузить календарь')
        }
      })
      .finally(() => setLoading(false))
    return () => ctrl.abort()
  }, [targetId])

  // Догрузка дневной плотности для выбранного года (если её ещё нет в кэше)
  useEffect(() => {
    if (loading || selectedYear == null || Object.prototype.hasOwnProperty.call(daysByYear, selectedYear)) {
      return
    }
    const ctrl = new AbortController()
    setLoadingYearDays(true)
    api
      .getChatTimeline(targetId, { year: selectedYear, include_days: true }, ctrl.signal)
      .then((res) => {
        const extracted = extractDaysForYear(res, selectedYear)
        setDaysByYear((prev) => ({ ...prev, [selectedYear]: extracted }))
      })
      .catch(() => {
        // Fallback to month cards if day endpoint isn't supported yet
        setDaysByYear((prev) => ({ ...prev, [selectedYear]: [] }))
      })
      .finally(() => setLoadingYearDays(false))
    return () => ctrl.abort()
  }, [targetId, selectedYear, loading, daysByYear])

  const yearsAsc = useMemo(() => {
    const map = new Map<number, TimelineYear>()
    if (Array.isArray(timeline?.years)) {
      for (const entry of timeline.years as Array<TimelineYear | number>) {
        if (typeof entry === 'number') {
          if (!map.has(entry)) map.set(entry, { year: entry, count: 0, months: [] })
        } else if (entry && typeof entry.year === 'number') {
          map.set(entry.year, entry)
        }
      }
    }
    if (Array.isArray(timeline?.year_list)) {
      for (const yVal of timeline.year_list) {
        if (typeof yVal === 'number' && !map.has(yVal)) {
          map.set(yVal, { year: yVal, count: 0, months: [] })
        }
      }
    }
    return Array.from(map.values()).sort((a, b) => a.year - b.year)
  }, [timeline])

  const yearIdx = yearsAsc.findIndex((y) => y.year === selectedYear)
  const currentYearObj = yearIdx >= 0 ? yearsAsc[yearIdx] : yearsAsc[yearsAsc.length - 1] ?? null
  const activeYear = currentYearObj?.year ?? null

  const activeDays = useMemo(() => {
    if (activeYear == null) return []
    return daysByYear[activeYear] || []
  }, [daysByYear, activeYear])

  const dayMap = useMemo(() => {
    const map = new Map<string, TimelineDay>()
    for (const d of activeDays) {
      if (d && d.date && d.count > 0) map.set(d.date, d)
    }
    return map
  }, [activeDays])

  const maxDayCount = useMemo(() => {
    let m = 1
    for (const d of dayMap.values()) {
      if (d.count > m) m = d.count
    }
    return m
  }, [dayMap])

  const monthsByNumber = useMemo(() => {
    const map = new Map<number, { count: number; first_msg_id: number }>()
    for (const m of currentYearObj?.months || []) {
      map.set(m.month, { count: m.count, first_msg_id: m.first_msg_id })
    }
    // Если months пусты, агрегируем из activeDays
    if (map.size === 0 && activeDays.length > 0) {
      for (const d of activeDays) {
        const mNum = Number(d.date.slice(5, 7))
        if (!Number.isFinite(mNum) || mNum < 1 || mNum > 12 || d.count <= 0) continue
        const prev = map.get(mNum)
        if (!prev) {
          map.set(mNum, { count: d.count, first_msg_id: d.first_msg_id })
        } else {
          prev.count += d.count
        }
      }
    }
    return map
  }, [currentYearObj, activeDays])

  const maxMonthCount = useMemo(() => {
    let m = 1
    for (const entry of monthsByNumber.values()) {
      if (entry.count > m) m = entry.count
    }
    return m
  }, [monthsByNumber])

  const yearTotalCount = useMemo(() => {
    if (currentYearObj && currentYearObj.count > 0) return currentYearObj.count
    let sum = 0
    for (const entry of monthsByNumber.values()) sum += entry.count
    return sum
  }, [currentYearObj, monthsByNumber])

  const hasHeatmapDays = dayMap.size > 0 && activeYear != null

  async function handleDateSubmit(e: React.FormEvent) {
    e.preventDefault()
    setDateError(null)
    const ymd = parseRuDateInput(dateInput)
    if (!ymd) {
      setDateError('Введите дату в формате дд.мм.гггг')
      return
    }
    setJumpingDate(true)
    try {
      let res = await api.search({ target_id: targetId, date_from: ymd, date_to: ymd, limit: 1 })
      if (res.items.length === 0) {
        res = await api.search({ target_id: targetId, date_from: ymd, limit: 1 })
      }
      if (res.items.length === 0) {
        res = await api.search({ target_id: targetId, date_to: ymd, limit: 1 })
      }
      if (res.items.length > 0) {
        onJumpToMsg(res.items[0].msg_id)
        onClose()
      } else {
        setDateError('В переписке нет сообщений для этой даты')
      }
    } catch {
      setDateError('Не удалось перейти к дате')
    } finally {
      setJumpingDate(false)
    }
  }

  return (
    <div
      data-testid="date-jump-popover"
      style={{ transformOrigin: 'top right' }}
      className="cbk-pop-in w-[min(92vw,384px)] rounded-xl border border-rule bg-sheet p-4 text-ink shadow-print"
    >
      {loading ? (
        <div className="py-8 text-center text-[13px] text-ink-3">Загрузка календаря…</div>
      ) : error ? (
        <div className="py-6 text-center text-[13px] text-accent">{error}</div>
      ) : !currentYearObj || activeYear == null ? (
        <div className="py-6 text-center text-[13px] text-ink-3">В переписке пока нет сообщений</div>
      ) : (
        <>
          <div className="flex items-center justify-between">
            <button
              type="button"
              aria-label="Предыдущий год"
              disabled={yearIdx <= 0}
              onClick={() => yearIdx > 0 && setSelectedYear(yearsAsc[yearIdx - 1].year)}
              className="grid size-8 cursor-pointer place-items-center rounded-full text-ink-2 transition-colors hover:bg-sheet-2 disabled:cursor-not-allowed disabled:opacity-30"
            >
              <ChevronLeft size={17} />
            </button>
            <div className="text-center">
              <div className="font-serif text-[20px] leading-tight font-medium">{activeYear}</div>
              <div className="text-[11.5px] text-ink-3">
                {yearTotalCount > 0 ? formatMessagesCount(yearTotalCount) : '—'}
              </div>
            </div>
            <button
              type="button"
              aria-label="Следующий год"
              disabled={yearIdx < 0 || yearIdx >= yearsAsc.length - 1}
              onClick={() =>
                yearIdx >= 0 && yearIdx < yearsAsc.length - 1 && setSelectedYear(yearsAsc[yearIdx + 1].year)
              }
              className="grid size-8 cursor-pointer place-items-center rounded-full text-ink-2 transition-colors hover:bg-sheet-2 disabled:cursor-not-allowed disabled:opacity-30"
            >
              <ChevronRight size={17} />
            </button>
          </div>

          {hasHeatmapDays ? (
            <>
              {/* Годовая 7-колоночная тепловая карта по дням (Пн–Вс) */}
              <div
                data-testid="date-jump-heatmap"
                className="mt-4 grid grid-cols-4 gap-x-3 gap-y-3"
              >
                {MONTHS_FULL_LABEL.map((name, mi) => {
                  const monthNum = mi + 1
                  const mInfo = monthsByNumber.get(monthNum)
                  const hasMonthMsgs = Boolean(mInfo && mInfo.count > 0)
                  const totalDays = daysInMonth(activeYear, mi)
                  const leadEmpty = mondayOffset(activeYear, mi)
                  return (
                    <div key={name}>
                      <button
                        type="button"
                        disabled={!hasMonthMsgs}
                        onClick={() => {
                          if (mInfo) {
                            onJumpToMsg(mInfo.first_msg_id)
                            onClose()
                          }
                        }}
                        title={
                          hasMonthMsgs
                            ? `${MONTHS_RU_SHORT[mi]} ${activeYear}: ${formatMessagesCount(mInfo!.count)}`
                            : `${MONTHS_RU_SHORT[mi]} ${activeYear}: нет сообщений`
                        }
                        className={`mb-1 block text-left text-[11.5px] transition-colors ${
                          hasMonthMsgs
                            ? 'cursor-pointer font-medium text-ink-2 hover:text-accent'
                            : 'cursor-not-allowed text-ink-3/60'
                        }`}
                      >
                        {name}
                      </button>
                      <div className="grid grid-cols-7 gap-[2px]">
                        {Array.from({ length: leadEmpty }).map((_, i) => (
                          <span key={`o${i}`} aria-hidden="true" />
                        ))}
                        {Array.from({ length: totalDays }).map((_, di) => {
                          const dayNum = di + 1
                          const key = `${activeYear}-${pad2(monthNum)}-${pad2(dayNum)}`
                          const info = dayMap.get(key)
                          if (!info) {
                            return (
                              <span
                                key={dayNum}
                                aria-hidden="true"
                                className="aspect-square rounded-[2px] bg-sheet-2"
                              />
                            )
                          }
                          const ratio = info.count / maxDayCount
                          const opacity = 0.22 + ratio * 0.78
                          return (
                            <button
                              key={dayNum}
                              type="button"
                              onClick={() => {
                                onJumpToMsg(info.first_msg_id)
                                onClose()
                              }}
                              title={`${dayNum} ${MONTHS_RU_GEN[mi]} ${activeYear} · ${formatMessagesCount(info.count)}`}
                              aria-label={`${dayNum} ${name} ${activeYear}`}
                              style={{ opacity }}
                              className="aspect-square cursor-pointer rounded-[2px] bg-accent hover:outline hover:outline-1 hover:outline-ink"
                            />
                          )
                        })}
                      </div>
                    </div>
                  )
                })}
              </div>

              <div className="mt-3 flex items-center justify-between text-[11px] text-ink-3">
                <span>Нажмите на день или месяц</span>
                <span className="flex items-center gap-1" aria-hidden="true">
                  <span>Меньше</span>
                  <span className="size-2 rounded-[2px] bg-sheet-2" />
                  <span className="size-2 rounded-[2px] bg-accent" style={{ opacity: 0.3 }} />
                  <span className="size-2 rounded-[2px] bg-accent" style={{ opacity: 0.62 }} />
                  <span className="size-2 rounded-[2px] bg-accent" style={{ opacity: 1 }} />
                  <span>Больше</span>
                </span>
              </div>
            </>
          ) : (
            /* Фолбэк: 12 месяцев, пока дневные данные загружаются или недоступны */
            <div className="mt-4">
              {loadingYearDays && (
                <div className="mb-2 text-center text-[11.5px] text-ink-3">Загружаем календарь дней…</div>
              )}
              <div className="grid grid-cols-4 gap-2">
                {MONTHS_FULL_LABEL.map((name, idx) => {
                  const monthNum = idx + 1
                  const info = monthsByNumber.get(monthNum)
                  const hasMsgs = Boolean(info && info.count > 0)
                  const ratio = hasMsgs ? info!.count / maxMonthCount : 0
                  return (
                    <button
                      key={name}
                      type="button"
                      disabled={!hasMsgs}
                      onClick={() => {
                        if (info) {
                          onJumpToMsg(info.first_msg_id)
                          onClose()
                        }
                      }}
                      title={
                        hasMsgs
                          ? `${MONTHS_RU_SHORT[idx]} ${activeYear}: ${formatMessagesCount(info!.count)}`
                          : `${MONTHS_RU_SHORT[idx]} ${activeYear}: нет сообщений`
                      }
                      className={`flex flex-col items-start rounded-lg border px-2.5 py-2 text-left transition-colors duration-150 ${
                        hasMsgs
                          ? 'cursor-pointer border-rule hover:border-accent'
                          : 'cursor-not-allowed border-transparent bg-sheet-2/60 opacity-45'
                      }`}
                    >
                      <span className="text-[12px] font-medium text-ink">{name}</span>
                      <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-sheet-2">
                        {hasMsgs && (
                          <div
                            className="h-full rounded-full bg-accent"
                            style={{
                              width: `${Math.max(16, Math.round(ratio * 100))}%`,
                              opacity: 0.35 + ratio * 0.65,
                            }}
                          />
                        )}
                      </div>
                      <span className="mt-1 text-[10.5px] text-ink-3">
                        {hasMsgs ? formatNumber(info!.count) : '—'}
                      </span>
                    </button>
                  )
                })}
              </div>
            </div>
          )}

          {yearsAsc.length > 1 && (
            <div className="mt-3 flex flex-wrap gap-1">
              {yearsAsc.map((y) => (
                <button
                  key={y.year}
                  type="button"
                  onClick={() => setSelectedYear(y.year)}
                  className={`cursor-pointer rounded px-2 py-0.5 text-[11.5px] transition-colors ${
                    y.year === activeYear
                      ? 'bg-accent font-medium text-accent-ink'
                      : 'bg-sheet-2 text-ink-2 hover:text-ink'
                  }`}
                >
                  {y.year}
                </button>
              ))}
            </div>
          )}

          <form onSubmit={handleDateSubmit} className="mt-4 flex items-center gap-2 border-t border-rule pt-3">
            <input
              value={dateInput}
              onChange={(e) => {
                setDateInput(e.target.value)
                if (dateError) setDateError(null)
              }}
              placeholder="дд.мм.гггг"
              aria-label="Дата для перехода"
              className="h-8 min-w-0 flex-1 rounded-md border border-rule bg-paper px-2.5 text-[13px] text-ink outline-none focus:border-accent placeholder:text-ink-3"
            />
            <button
              type="submit"
              disabled={jumpingDate}
              className="h-8 cursor-pointer rounded-md bg-accent px-3 text-[13px] font-medium text-accent-ink disabled:opacity-50"
            >
              Перейти
            </button>
          </form>
          {dateError && <p className="mt-1.5 text-[12px] text-accent">{dateError}</p>}
        </>
      )}
    </div>
  )
}
