import React, { useEffect, useMemo, useState } from 'react'
import { BarChart3 } from 'lucide-react'
import { api } from '../api'
import type { ChatStatsResponse, ChatSummary, PlatformMeta, SourceStatsEntry } from '../types'
import { formatChatsCount, formatMessagesCount, formatNumber, formatYmdShort } from '../utils'
import { getPlatformInfo, getPlatformSourcesFromChat, platformStyleVars } from '../platforms'
import { SourceMark } from '../components/Parts'

const MEDIA_KIND_LABELS: Record<string, string> = {
  photo: 'Фото',
  video: 'Видео',
  voice: 'Голосовые',
  round_video: 'Кружки',
  audio: 'Аудио',
  document: 'Документы',
  sticker: 'Стикеры',
  other: 'Прочее',
}

const WEEKDAY_ACCUSATIVE: Record<string, string> = {
  Пн: 'понедельникам',
  Вт: 'вторникам',
  Ср: 'средам',
  Чт: 'четвергам',
  Пт: 'пятницам',
  Сб: 'субботам',
  Вс: 'воскресеньям',
}

const AUTHOR_BAR_COLORS = ['bg-accent', 'bg-rule-2', 'bg-wa', 'bg-tg', 'bg-ink-3']

export function StatsScreen({
  chats,
  initialTargetId,
  customPlatforms,
  onSearchWord,
}: {
  chats: ChatSummary[]
  initialTargetId?: string | null
  customPlatforms?: PlatformMeta[]
  onSearchWord: (word: string) => void
}) {
  const [selectedTarget, setSelectedTarget] = useState<string>(initialTargetId || 'all')
  const [sourceFilter, setSourceFilter] = useState<string>('')
  const [stats, setStats] = useState<ChatStatsResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [timelineMode, setTimelineMode] = useState<'years' | 'days'>('years')

  const availablePlatforms = useMemo(() => {
    const counts = new Map<string, number>()
    for (const c of chats) {
      for (const s of getPlatformSourcesFromChat(c)) {
        counts.set(s, (counts.get(s) || 0) + 1)
      }
    }
    return Array.from(counts.entries())
      .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
      .map(([slug, count]) => ({ slug, count }))
  }, [chats])

  useEffect(() => {
    if (initialTargetId) {
      setSelectedTarget(initialTargetId)
      setSourceFilter('')
    }
  }, [initialTargetId])

  useEffect(() => {
    const ctrl = new AbortController()
    setLoading(true)
    setError(null)
    api
      .getStats(
        selectedTarget,
        {
          source: selectedTarget === 'all' && sourceFilter ? sourceFilter : null,
          signal: ctrl.signal,
        },
        ctrl.signal,
      )
      .then((res) => setStats(res))
      .catch((err) => {
        if ((err as Error).name !== 'AbortError') {
          setError((err as Error).message || 'Не удалось загрузить статистику')
        }
      })
      .finally(() => setLoading(false))
    return () => ctrl.abort()
  }, [selectedTarget, sourceFilter])

  const selectedChat = chats.find((c) => c.target_id === selectedTarget) || null

  const sourceBreakdown = useMemo<SourceStatsEntry[]>(() => {
    if (selectedTarget !== 'all') return []
    if (Array.isArray(stats?.by_source) && stats!.by_source!.length > 0) {
      return [...stats!.by_source!]
        .filter((s) => s.messages > 0 || s.chats > 0)
        .sort((a, b) => b.messages - a.messages)
    }
    // Fallback derived from chat summaries if backend hasn't populated by_source
    const map = new Map<string, SourceStatsEntry>()
    for (const c of chats) {
      const srcs = getPlatformSourcesFromChat(c)
      const perSourceMsgs = srcs.length > 0 ? Math.round((c.message_count || 0) / srcs.length) : 0
      for (const s of srcs) {
        const info = getPlatformInfo(s, customPlatforms)
        const prev = map.get(s)
        if (prev) {
          prev.chats += 1
          prev.messages += perSourceMsgs
        } else {
          map.set(s, {
            source: s,
            label: info.label,
            chats: 1,
            messages: perSourceMsgs,
          })
        }
      }
    }
    return Array.from(map.values()).sort((a, b) => b.messages - a.messages)
  }, [selectedTarget, stats?.by_source, chats, customPlatforms])

  const totalSourceMessages = useMemo(
    () => sourceBreakdown.reduce((acc, s) => acc + Math.max(0, Number(s.messages || 0)), 0),
    [sourceBreakdown],
  )

  const yearlyBars = useMemo(() => {
    const byYear = new Map<string, number>()
    for (const d of stats?.by_day || []) {
      const y = String(d.date || '').slice(0, 4)
      if (y) byYear.set(y, (byYear.get(y) || 0) + Number(d.count || 0))
    }
    return Array.from(byYear.entries())
      .sort((a, b) => a[0].localeCompare(b[0]))
      .map(([year, count]) => ({ year, count }))
  }, [stats])

  const dailyBars = useMemo(() => (stats?.by_day || []).slice(-60), [stats])

  const useYearsView = yearlyBars.length >= 2 && timelineMode === 'years'

  const peakYear = useMemo(() => {
    if (yearlyBars.length === 0) return null
    return yearlyBars.reduce((best, cur) => (cur.count > best.count ? cur : best), yearlyBars[0])
  }, [yearlyBars])

  const peakHour = useMemo(() => {
    const hours = stats?.by_hour || []
    if (hours.length === 0) return null
    const best = hours.reduce((b, c) => (c.count > b.count ? c : b), hours[0])
    return best.count > 0 ? best : null
  }, [stats])

  const peakWeekday = useMemo(() => {
    const wds = stats?.by_weekday || []
    if (wds.length === 0) return null
    const best = wds.reduce((b, c) => (c.count > b.count ? c : b), wds[0])
    return best.count > 0 ? best : null
  }, [stats])

  const photoVideoCount =
    Number(stats?.by_media_kind?.photo || 0) +
    Number(stats?.by_media_kind?.video || 0) +
    Number(stats?.by_media_kind?.round_video || 0)
  const voiceCount = Number(stats?.by_media_kind?.voice || 0)
  const activeDays = stats?.by_day?.length || 0
  const maxYearVal = Math.max(1, ...yearlyBars.map((y) => y.count))
  const maxDayVal = Math.max(1, ...dailyBars.map((d) => d.count))
  const maxHourVal = Math.max(1, ...(stats?.by_hour || []).map((h) => h.count))
  const maxWeekdayVal = Math.max(1, ...(stats?.by_weekday || []).map((w) => w.count))
  const maxWordVal = Math.max(1, ...(stats?.top_words || []).map((w) => w.count))

  const mediaEntries = Object.entries(stats?.by_media_kind || {}).filter(([, count]) => count > 0)

  return (
    <div className="scroll-thin min-h-0 flex-1 overflow-y-auto">
      <div className="mx-auto max-w-[1040px] px-5 pt-6 pb-14 sm:px-8 lg:px-10 lg:pt-9">
        {/* Выбор переписки и платформы */}
        <div className="flex flex-wrap items-center gap-3">
          <label className="flex items-center gap-2 text-[13px] text-ink-2">
            <span>Переписка:</span>
            <select
              value={selectedTarget}
              onChange={(e) => {
                setSelectedTarget(e.target.value)
                if (e.target.value !== 'all') setSourceFilter('')
              }}
              aria-label="Выбрать переписку для статистики"
              data-testid="stats-chat-select"
              className="h-9 cursor-pointer rounded-lg border border-rule bg-sheet px-3 text-[13.5px] font-medium text-ink outline-none focus:border-accent"
            >
              <option value="all">Весь архив</option>
              {chats.map((c) => (
                <option key={c.target_id} value={c.target_id}>
                  {c.title} ({formatNumber(c.message_count)})
                </option>
              ))}
            </select>
          </label>

          {selectedTarget === 'all' && availablePlatforms.length > 1 && (
            <label className="flex items-center gap-2 text-[13px] text-ink-2">
              <span>Платформа:</span>
              <select
                value={sourceFilter}
                onChange={(e) => setSourceFilter(e.target.value)}
                aria-label="Фильтр статистики по платформе"
                data-testid="stats-platform-select"
                className="h-9 cursor-pointer rounded-lg border border-rule bg-sheet px-3 text-[13.5px] text-ink outline-none focus:border-accent"
              >
                <option value="">Все платформы</option>
                {availablePlatforms.map(({ slug }) => {
                  const info = getPlatformInfo(slug, customPlatforms)
                  return (
                    <option key={slug} value={slug}>
                      {info.label}
                    </option>
                  )
                })}
              </select>
            </label>
          )}

          {selectedChat && (
            <SourceMark
              sources={getPlatformSourcesFromChat(selectedChat)}
              customPlatforms={customPlatforms}
            />
          )}
        </div>

        {loading ? (
          <div className="py-20 text-center text-[14px] text-ink-3">Подсчёт статистики…</div>
        ) : error ? (
          <div className="py-20 text-center text-[14px] text-accent">{error}</div>
        ) : !stats || stats.total_messages === 0 ? (
          <div className="mx-auto max-w-md py-20 text-center">
            <BarChart3 size={32} strokeWidth={1.4} className="mx-auto text-ink-3" />
            <p className="mt-4 font-serif text-[22px]">Пока нет данных для статистики</p>
            <p className="mt-2 text-[14px] text-ink-2">
              Импортируйте хотя бы одну переписку, чтобы увидеть графики активности, авторов и частые слова.
            </p>
          </div>
        ) : (
          <>
            {/* Главное — история в одном предложении */}
            <h1 className="mt-5 max-w-3xl font-serif text-[26px] leading-[1.28] font-medium tracking-tight sm:text-[34px]">
              <span className="text-accent">{formatMessagesCount(stats.total_messages)}</span>
              {stats.first_date && stats.last_date
                ? ` с ${formatYmdShort(stats.first_date)} по ${formatYmdShort(stats.last_date)}`
                : ''}
              .
              {peakWeekday && peakHour
                ? ` Чаще всего переписка идёт по ${WEEKDAY_ACCUSATIVE[peakWeekday.day] || peakWeekday.day}, около ${String(peakHour.hour).padStart(2, '0')}:00.`
                : ''}
            </h1>

            {/* KPI */}
            <dl className="mt-8 grid grid-cols-2 gap-x-8 gap-y-4 border-y border-rule py-5 sm:grid-cols-4">
              <div>
                <dt className="text-[12.5px] text-ink-3">Фото и видео</dt>
                <dd className="mt-0.5 font-serif text-[22px] font-medium">{formatNumber(photoVideoCount)}</dd>
              </div>
              <div>
                <dt className="text-[12.5px] text-ink-3">Голосовые</dt>
                <dd className="mt-0.5 font-serif text-[22px] font-medium">{formatNumber(voiceCount)}</dd>
              </div>
              <div>
                <dt className="text-[12.5px] text-ink-3">Первое сообщение</dt>
                <dd className="mt-0.5 font-serif text-[22px] font-medium">{formatYmdShort(stats.first_date)}</dd>
              </div>
              <div>
                <dt className="text-[12.5px] text-ink-3">Дней с перепиской</dt>
                <dd className="mt-0.5 font-serif text-[22px] font-medium">{formatNumber(activeDays)}</dd>
              </div>
            </dl>

            {/* По платформам (только в режиме «Весь архив») */}
            {selectedTarget === 'all' && sourceBreakdown.length > 0 && (
              <section className="mt-10" data-testid="stats-by-source">
                <div className="flex flex-wrap items-baseline justify-between gap-2">
                  <h2 className="font-serif text-[19px] font-medium">По платформам</h2>
                  {sourceFilter && (
                    <button
                      type="button"
                      onClick={() => setSourceFilter('')}
                      className="cursor-pointer text-[12.5px] text-accent underline-offset-4 hover:underline"
                    >
                      Показать все платформы
                    </button>
                  )}
                </div>

                {totalSourceMessages > 0 && (
                  <div className="mt-4 flex h-3 overflow-hidden rounded-full bg-sheet-2">
                    {sourceBreakdown.map((entry) => {
                      const info = getPlatformInfo(entry.source, customPlatforms)
                      const pct = (entry.messages / totalSourceMessages) * 100
                      if (pct <= 0) return null
                      return (
                        <div
                          key={entry.source}
                          title={`${info.label}: ${formatMessagesCount(entry.messages)} (${pct.toFixed(1)}%)`}
                          style={
                            info.isCustom
                              ? ({
                                  ...(platformStyleVars(info) as React.CSSProperties),
                                  width: `${Math.max(1.5, pct)}%`,
                                } as React.CSSProperties)
                              : {
                                  backgroundColor: info.colorCss,
                                  width: `${Math.max(1.5, pct)}%`,
                                }
                          }
                          className={info.isCustom ? 'cbk-src-dot' : ''}
                        />
                      )
                    })}
                  </div>
                )}

                <div className="mt-4 grid gap-2 sm:grid-cols-2">
                  {sourceBreakdown.map((entry) => {
                    const info = getPlatformInfo(entry.source, customPlatforms)
                    const pct =
                      totalSourceMessages > 0
                        ? ((entry.messages / totalSourceMessages) * 100).toFixed(1).replace('.', ',')
                        : '0'
                    const isSelected = sourceFilter === entry.source
                    return (
                      <button
                        key={entry.source}
                        type="button"
                        onClick={() => setSourceFilter(isSelected ? '' : entry.source)}
                        className={`flex cursor-pointer items-center gap-3 rounded-lg border px-3.5 py-2.5 text-left text-[13.5px] transition-colors ${
                          isSelected
                            ? 'border-accent bg-accent-soft/50'
                            : 'border-rule bg-sheet hover:border-rule-2'
                        }`}
                      >
                        <SourceMark
                          source={entry.source}
                          customPlatforms={customPlatforms}
                          showDot
                          className="text-[13px]"
                        />
                        <span className="text-[12.5px] text-ink-3">{pct}%</span>
                        <span className="ml-auto text-right text-[12.5px] text-ink-2">
                          {formatMessagesCount(entry.messages)} · {formatChatsCount(entry.chats)}
                        </span>
                      </button>
                    )
                  })}
                </div>
              </section>
            )}

            {/* Активность по годам / по дням */}
            <section className="mt-10">
              <div className="flex flex-wrap items-baseline justify-between gap-3">
                <div>
                  <h2 className="font-serif text-[19px] font-medium">
                    {useYearsView ? 'Год за годом' : 'Активность по дням'}
                  </h2>
                  <p className="mt-1 text-[13px] text-ink-3">
                    {useYearsView ? 'Сообщений в год.' : `Последние ${dailyBars.length} активных дней.`}
                  </p>
                </div>
                {yearlyBars.length >= 2 && (
                  <div className="flex rounded-lg bg-sheet-2 p-1 text-[12.5px]">
                    <button
                      type="button"
                      onClick={() => setTimelineMode('years')}
                      className={`cursor-pointer rounded-md px-2.5 py-1 ${
                        useYearsView ? 'bg-sheet font-medium text-ink shadow-[0_1px_0_var(--rule)]' : 'text-ink-2'
                      }`}
                    >
                      По годам
                    </button>
                    <button
                      type="button"
                      onClick={() => setTimelineMode('days')}
                      className={`cursor-pointer rounded-md px-2.5 py-1 ${
                        !useYearsView ? 'bg-sheet font-medium text-ink shadow-[0_1px_0_var(--rule)]' : 'text-ink-2'
                      }`}
                    >
                      По дням
                    </button>
                  </div>
                )}
              </div>

              {useYearsView ? (
                <>
                  <div className="mt-5 flex h-48 items-end gap-2 sm:gap-3">
                    {yearlyBars.map((y) => {
                      const isPeak = peakYear && y.year === peakYear.year
                      const label =
                        y.count >= 1000
                          ? `${(y.count / 1000).toFixed(1).replace('.', ',')}к`
                          : String(y.count)
                      return (
                        <div
                          key={y.year}
                          title={`${y.year}: ${formatMessagesCount(y.count)}`}
                          className="flex h-full min-w-0 flex-1 flex-col items-center justify-end gap-2"
                        >
                          <span className="text-[11px] text-ink-3">{label}</span>
                          <div
                            style={{ height: `${Math.max(5, Math.round((y.count / maxYearVal) * 100))}%` }}
                            className={`w-full rounded-t-sm ${isPeak ? 'bg-accent' : 'bg-rule-2'}`}
                          />
                          <span className="text-[11.5px] text-ink-2">{y.year}</span>
                        </div>
                      )
                    })}
                  </div>
                  {peakYear && (
                    <p className="mt-3 text-[13px] text-ink-2">
                      <span className="font-medium text-accent">{peakYear.year}</span> — самый разговорчивый год:{' '}
                      {formatMessagesCount(peakYear.count)}.
                    </p>
                  )}
                </>
              ) : (
                <>
                  <div className="mt-5 flex h-44 items-end gap-[3px]">
                    {dailyBars.map((d) => {
                      const pct = Math.max(4, Math.round((d.count / maxDayVal) * 100))
                      return (
                        <div
                          key={d.date}
                          title={`${formatYmdShort(d.date)}: ${formatMessagesCount(d.count)}`}
                          style={{ height: `${pct}%` }}
                          className={`min-w-[3px] flex-1 rounded-t-[2px] ${
                            d.count === maxDayVal ? 'bg-accent' : 'bg-rule-2'
                          }`}
                        />
                      )
                    })}
                  </div>
                  {dailyBars.length > 0 && (
                    <div className="mt-1.5 flex justify-between text-[11px] text-ink-3">
                      <span>{formatYmdShort(dailyBars[0].date)}</span>
                      {dailyBars.length > 2 && (
                        <span>{formatYmdShort(dailyBars[Math.floor(dailyBars.length / 2)].date)}</span>
                      )}
                      <span>{formatYmdShort(dailyBars[dailyBars.length - 1].date)}</span>
                    </div>
                  )}
                </>
              )}
            </section>

            {/* Кто пишет + Время суток */}
            <div className="mt-12 grid gap-12 lg:grid-cols-[1.1fr_1fr]">
              <section>
                <h2 className="font-serif text-[19px] font-medium">Кто пишет</h2>
                {stats.by_author.length > 0 ? (
                  <>
                    <div className="mt-5 flex h-3 overflow-hidden rounded-full bg-sheet-2">
                      {stats.by_author.slice(0, 5).map((a, i) => (
                        <div
                          key={a.author}
                          title={`${a.author}: ${a.percent}%`}
                          className={AUTHOR_BAR_COLORS[i % AUTHOR_BAR_COLORS.length]}
                          style={{ width: `${Math.max(1, a.percent)}%` }}
                        />
                      ))}
                    </div>
                    <div className="mt-4 space-y-3">
                      {stats.by_author.slice(0, 10).map((a, i) => (
                        <div key={a.author} className="flex items-baseline gap-3 text-[14px]">
                          <span
                            className={`size-2.5 shrink-0 rounded-full ${AUTHOR_BAR_COLORS[i % AUTHOR_BAR_COLORS.length]}`}
                          />
                          <span className="min-w-0 truncate font-medium">{a.author}</span>
                          <span className="shrink-0 text-ink-3">{a.percent.toFixed(1).replace('.', ',')}%</span>
                          <span className="ml-auto shrink-0 text-right text-[13px] text-ink-2">
                            {formatMessagesCount(a.count)}
                          </span>
                        </div>
                      ))}
                    </div>
                  </>
                ) : (
                  <p className="mt-3 text-[13.5px] text-ink-3">Нет данных об авторах.</p>
                )}
              </section>

              <section className="space-y-8">
                <div>
                  <h2 className="font-serif text-[19px] font-medium">Время суток</h2>
                  <div className="mt-5 flex h-24 items-end gap-[3px]">
                    {(stats.by_hour || []).map((h) => {
                      const pct = h.count > 0 ? Math.max(6, Math.round((h.count / maxHourVal) * 100)) : 3
                      const isPeak = peakHour != null && h.count >= maxHourVal * 0.8 && h.count > 0
                      return (
                        <div
                          key={h.hour}
                          title={`${String(h.hour).padStart(2, '0')}:00 — ${formatMessagesCount(h.count)}`}
                          style={{ height: `${pct}%` }}
                          className={`flex-1 rounded-t-[2px] ${isPeak ? 'bg-accent' : 'bg-rule-2'}`}
                        />
                      )
                    })}
                  </div>
                  <div className="mt-1.5 flex justify-between text-[11px] text-ink-3">
                    <span>0:00</span>
                    <span>6:00</span>
                    <span>12:00</span>
                    <span>18:00</span>
                    <span>23:00</span>
                  </div>
                </div>

                <div>
                  <h2 className="font-serif text-[17px] font-medium">Дни недели</h2>
                  <div className="mt-4 flex h-20 items-end gap-2">
                    {(stats.by_weekday || []).map((w) => {
                      const pct = w.count > 0 ? Math.max(8, Math.round((w.count / maxWeekdayVal) * 100)) : 4
                      const isPeak = peakWeekday && w.day === peakWeekday.day
                      return (
                        <div
                          key={w.day}
                          title={`${w.day}: ${formatMessagesCount(w.count)}`}
                          className="flex h-full flex-1 flex-col items-center justify-end gap-1.5"
                        >
                          <div
                            style={{ height: `${pct}%` }}
                            className={`w-full rounded-t-[2px] ${isPeak ? 'bg-accent' : 'bg-rule-2'}`}
                          />
                          <span className="text-[11.5px] text-ink-2">{w.day}</span>
                        </div>
                      )
                    })}
                  </div>
                </div>
              </section>
            </div>

            {/* Распределение медиа */}
            {mediaEntries.length > 0 && (
              <section className="mt-12 border-t border-rule pt-8">
                <h2 className="font-serif text-[19px] font-medium">Вложения по типам</h2>
                <div className="mt-4 flex flex-wrap gap-2">
                  {mediaEntries.map(([kindKey, count]) => (
                    <span
                      key={kindKey}
                      className="inline-flex items-baseline gap-2 rounded-lg border border-rule bg-sheet px-3.5 py-2 text-[13.5px]"
                    >
                      <span className="text-ink-2">{MEDIA_KIND_LABELS[kindKey] || kindKey}</span>
                      <span className="font-serif text-[16px] font-medium text-ink">{formatNumber(count)}</span>
                    </span>
                  ))}
                </div>
              </section>
            )}

            {/* Самые частые слова */}
            {stats.top_words.length > 0 && (
              <section className="mt-12 border-t border-rule pt-8">
                <h2 className="font-serif text-[19px] font-medium">Самые частые слова</h2>
                <p className="mt-1 text-[12.5px] text-ink-3">Нажмите на слово, чтобы найти его в архиве.</p>
                <div className="mt-4 flex flex-wrap items-baseline gap-x-5 gap-y-2.5 font-serif leading-none">
                  {stats.top_words.slice(0, 28).map((w) => {
                    const size = Math.round(15 + (w.count / maxWordVal) * 20)
                    return (
                      <button
                        key={w.word}
                        type="button"
                        onClick={() => onSearchWord(w.word)}
                        style={{ fontSize: `${size}px` }}
                        className={`cursor-pointer transition-colors hover:text-accent ${
                          size > 24 ? 'text-ink' : 'text-ink-2'
                        }`}
                      >
                        {w.word}
                        <sup className="ml-0.5 font-sans text-[10px] text-ink-3">
                          {formatNumber(w.count)}
                        </sup>
                      </button>
                    )
                  })}
                </div>
              </section>
            )}
          </>
        )}
      </div>
    </div>
  )
}
