import React, { useEffect, useMemo, useState } from 'react'
import { ChevronLeft, ChevronRight } from 'lucide-react'
import { api } from '../api'
import type { ChatTimelineResponse } from '../types'
import { formatMessagesCount, formatNumber, MONTHS_RU_SHORT, parseRuDateInput } from '../utils'

const MONTHS_FULL_LABEL = ['Янв', 'Фев', 'Мар', 'Апр', 'Май', 'Июн', 'Июл', 'Авг', 'Сен', 'Окт', 'Ноя', 'Дек']

/** Переход к дате: реальные годы и месяцы из /api/chats/<id>/timeline + ввод даты дд.мм.гггг. */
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
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [selectedYear, setSelectedYear] = useState<number | null>(null)
  const [dateInput, setDateInput] = useState('')
  const [dateError, setDateError] = useState<string | null>(null)
  const [jumpingDate, setJumpingDate] = useState(false)

  useEffect(() => {
    const ctrl = new AbortController()
    setLoading(true)
    setError(null)
    api
      .getChatTimeline(targetId, ctrl.signal)
      .then((data) => {
        setTimeline(data)
        const sortedYears = [...(data.years || [])].sort((a, b) => b.year - a.year)
        setSelectedYear(sortedYears[0]?.year ?? null)
      })
      .catch((err) => {
        if ((err as Error).name !== 'AbortError') {
          setError((err as Error).message || 'Не удалось загрузить календарь')
        }
      })
      .finally(() => setLoading(false))
    return () => ctrl.abort()
  }, [targetId])

  const yearsAsc = useMemo(() => {
    return [...(timeline?.years || [])].sort((a, b) => a.year - b.year)
  }, [timeline])

  const yearIdx = yearsAsc.findIndex((y) => y.year === selectedYear)
  const currentYearObj = yearIdx >= 0 ? yearsAsc[yearIdx] : yearsAsc[yearsAsc.length - 1] ?? null

  const monthsByNumber = useMemo(() => {
    const map = new Map<number, { count: number; first_msg_id: number }>()
    for (const m of currentYearObj?.months || []) {
      map.set(m.month, { count: m.count, first_msg_id: m.first_msg_id })
    }
    return map
  }, [currentYearObj])

  const maxMonthCount = useMemo(() => {
    let m = 1
    for (const entry of monthsByNumber.values()) {
      if (entry.count > m) m = entry.count
    }
    return m
  }, [monthsByNumber])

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
      // Ищем сообщение в этот день; если за день нет — берём ближайшее начиная с этой даты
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
      className="animate-popover w-[min(92vw,372px)] rounded-xl border border-rule bg-sheet p-4 text-ink shadow-print"
    >
      {loading ? (
        <div className="py-8 text-center text-[13px] text-ink-3">Загрузка календаря…</div>
      ) : error ? (
        <div className="py-6 text-center text-[13px] text-accent">{error}</div>
      ) : !currentYearObj ? (
        <div className="py-6 text-center text-[13px] text-ink-3">В переписке пока нет сообщений</div>
      ) : (
        <>
          <div className="flex items-center justify-between">
            <button
              type="button"
              aria-label="Предыдущий год"
              disabled={yearIdx <= 0}
              onClick={() => yearIdx > 0 && setSelectedYear(yearsAsc[yearIdx - 1].year)}
              className="grid size-8 cursor-pointer place-items-center rounded-full text-ink-2 hover:bg-sheet-2 disabled:cursor-not-allowed disabled:opacity-30"
            >
              <ChevronLeft size={17} />
            </button>
            <div className="text-center">
              <div className="font-serif text-[20px] font-medium">{currentYearObj.year}</div>
              <div className="text-[11.5px] text-ink-3">{formatMessagesCount(currentYearObj.count)}</div>
            </div>
            <button
              type="button"
              aria-label="Следующий год"
              disabled={yearIdx < 0 || yearIdx >= yearsAsc.length - 1}
              onClick={() =>
                yearIdx >= 0 && yearIdx < yearsAsc.length - 1 && setSelectedYear(yearsAsc[yearIdx + 1].year)
              }
              className="grid size-8 cursor-pointer place-items-center rounded-full text-ink-2 hover:bg-sheet-2 disabled:cursor-not-allowed disabled:opacity-30"
            >
              <ChevronRight size={17} />
            </button>
          </div>

          <div className="mt-4 grid grid-cols-4 gap-2">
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
                      ? `${MONTHS_RU_SHORT[idx]} ${currentYearObj.year}: ${formatMessagesCount(info!.count)}`
                      : `${MONTHS_RU_SHORT[idx]} ${currentYearObj.year}: нет сообщений`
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

          {yearsAsc.length > 1 && (
            <div className="mt-3 flex flex-wrap gap-1">
              {yearsAsc.map((y) => (
                <button
                  key={y.year}
                  type="button"
                  onClick={() => setSelectedYear(y.year)}
                  className={`cursor-pointer rounded px-2 py-0.5 text-[11.5px] transition-colors ${
                    y.year === currentYearObj.year
                      ? 'bg-accent text-accent-ink font-medium'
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
