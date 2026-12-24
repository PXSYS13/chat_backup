import React, { useEffect, useMemo, useState } from 'react'
import {
  AlertTriangle,
  ArrowRight,
  Bookmark,
  ChevronLeft,
  ChevronRight,
  Plug,
  RefreshCw,
} from 'lucide-react'
import type { ChatSummary, HomeOverview, PlatformCountItem, PlatformMeta, Section } from '../types'
import {
  formatChatsCount,
  formatIsoDateTime,
  formatMessagesCount,
  formatNumber,
  formatShortDate,
  formatYmdShort,
  initialsForTitle,
  pluralRu,
} from '../utils'
import { getPlatformSourcesFromChat, normalizePlatformSlug } from '../platforms'
import { Avatar, Button, EmptyArchive, SourceMark } from '../components/Parts'

export function HomeScreen({
  home,
  chats,
  loading,
  customPlatforms,
  onNavigate,
  onOpenChat,
  onOpenMessage,
  onOpenGuide,
  onToggleFavorite,
  onRefreshHome,
}: {
  home: HomeOverview | null
  chats: ChatSummary[]
  loading: boolean
  customPlatforms?: PlatformMeta[]
  onNavigate: (s: Section) => void
  onOpenChat: (targetId: string) => void
  onOpenMessage: (targetId: string, msgId: number) => void
  onOpenGuide: () => void
  onToggleFavorite: (msgId: number, currentFav: boolean) => Promise<void>
  onRefreshHome: () => Promise<void>
}) {
  const [idx, setIdx] = useState(0)
  const [favPending, setFavPending] = useState(false)

  const memories = home?.memories || []
  const safeIdx = memories.length > 0 ? Math.min(Math.max(idx, 0), memories.length - 1) : 0
  const activeMemory = memories[safeIdx] || null

  useEffect(() => {
    setIdx(0)
  }, [memories.length])

  const platformBreakdown = useMemo<PlatformCountItem[]>(() => {
    const raw = home?.platform_counts
    if (Array.isArray(raw) && raw.length > 0) {
      return raw
        .filter((item) => item && item.source && (item.chats > 0 || item.messages > 0))
        .sort((a, b) => (b.messages || b.chats) - (a.messages || a.chats))
    }
    if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
      const entries = Object.entries(raw)
        .filter(([, count]) => Number(count) > 0)
        .map(([source, count]) => ({
          source: normalizePlatformSlug(source),
          chats: Number(count),
          messages: 0,
        }))
      if (entries.length > 0) {
        return entries.sort((a, b) => b.chats - a.chats)
      }
    }
    // Derive from loaded chats if backend didn't provide platform_counts
    const map = new Map<string, PlatformCountItem>()
    for (const c of chats) {
      for (const s of getPlatformSourcesFromChat(c)) {
        const cur = map.get(s)
        if (cur) {
          cur.chats += 1
          cur.messages += Number(c.message_count || 0)
        } else {
          map.set(s, { source: s, chats: 1, messages: Number(c.message_count || 0) })
        }
      }
    }
    return Array.from(map.values()).sort((a, b) => b.messages - a.messages || b.chats - a.chats)
  }, [home?.platform_counts, chats])

  // Пустой архив: главной нечего показать — встречаем экраном первого импорта.
  if (!loading && chats.length === 0 && (!home || home.summary.messages_count === 0)) {
    return <EmptyArchive onNavigate={onNavigate} onOpenGuide={onOpenGuide} />
  }

  const staleList =
    home?.stale_chats && home.stale_chats.length > 0
      ? home.stale_chats
      : (home?.stale_whatsapp || []).map((s) => ({ ...s, source: s.source || 'whatsapp' }))
  const topStale = staleList[0] || null
  const topStaleSource = topStale ? normalizePlatformSlug(topStale.source || 'whatsapp') : 'whatsapp'

  const recentChats = (home?.recent_chats && home.recent_chats.length > 0 ? home.recent_chats : chats).slice(0, 4)
  const otherYears = home?.other_years || []
  const summary = home?.summary
  const syncSummary = home?.sync_summary ?? null

  const activeConnections = syncSummary?.active_connections ?? syncSummary?.enabled_connections ?? 0
  const activeRuns = syncSummary?.active_runs ?? 0
  const errorConnections = syncSummary?.error_connections ?? 0
  const syncPaused = Boolean(syncSummary?.paused)

  async function handleMemoryFav() {
    if (!activeMemory || favPending) return
    setFavPending(true)
    try {
      await onToggleFavorite(activeMemory.msg_id, activeMemory.is_favorite)
      await onRefreshHome()
    } finally {
      setFavPending(false)
    }
  }

  const firstDateLabel = summary?.first_timestamp_iso ? formatYmdShort(summary.first_timestamp_iso) : null
  const lastImportLabel = summary?.last_import_iso ? formatIsoDateTime(summary.last_import_iso) : null

  return (
    <div className="scroll-thin min-h-0 flex-1 overflow-y-auto">
      <div className="mx-auto max-w-[1120px] px-5 pt-6 pb-14 sm:px-8 lg:px-10 lg:pt-9">
        <p className="text-[13px] text-ink-3">{home?.today_label || 'Сегодня'}</p>

        {/* Итоги года нужны в декабре и январе, в остальное время они ждут в меню. */}
        {[0, 11].includes(new Date().getMonth()) && (
          <button
            type="button"
            data-testid="home-year-link"
            onClick={() => onNavigate('year')}
            className="mt-3 inline-flex cursor-pointer items-center gap-2 rounded-lg bg-accent-soft px-4 py-2.5 text-left text-[14px] font-medium text-accent transition-[filter] duration-150 hover:brightness-95"
          >
            <span>Итоги года в переписках готовы</span>
            <ArrowRight size={16} aria-hidden="true" />
          </button>
        )}

        <div className="mt-6 grid gap-10 lg:grid-cols-[minmax(0,1fr)_320px] lg:gap-12">
          {/* В этот день — главное */}
          <section className="min-w-0">
            <div className="flex items-end justify-between gap-4">
              <div className="min-w-0">
                <h1 className="font-serif text-[30px] leading-tight font-medium tracking-tight sm:text-[36px]">
                  В этот день
                </h1>
                {activeMemory ? (
                  <p className="mt-1 truncate text-[14px] text-ink-2">
                    {activeMemory.ago_label} · {activeMemory.chat_title}
                  </p>
                ) : (
                  <p className="mt-1 text-[14px] text-ink-2">
                    {loading ? 'Подбираем моменты из вашего архива…' : 'Моменты из ваших переписок'}
                  </p>
                )}
              </div>

              {memories.length > 1 && (
                <div className="flex shrink-0 items-center gap-1">
                  <button
                    type="button"
                    aria-label="Раньше"
                    disabled={safeIdx === 0}
                    onClick={() => setIdx((i) => Math.max(0, i - 1))}
                    className="grid size-9 cursor-pointer place-items-center rounded-full text-ink-2 transition-colors duration-150 hover:bg-sheet-2 hover:text-ink disabled:cursor-not-allowed disabled:opacity-30"
                  >
                    <ChevronLeft size={18} />
                  </button>
                  <span className="w-12 text-center text-[12.5px] text-ink-3">
                    {safeIdx + 1} / {memories.length}
                  </span>
                  <button
                    type="button"
                    aria-label="Дальше"
                    disabled={safeIdx === memories.length - 1}
                    onClick={() => setIdx((i) => Math.min(memories.length - 1, i + 1))}
                    className="grid size-9 cursor-pointer place-items-center rounded-full text-ink-2 transition-colors duration-150 hover:bg-sheet-2 hover:text-ink disabled:cursor-not-allowed disabled:opacity-30"
                  >
                    <ChevronRight size={18} />
                  </button>
                </div>
              )}
            </div>

            {activeMemory ? (
              <>
                {activeMemory.photo_url ? (
                  <figure className="mt-5 bg-sheet p-3 pb-5 shadow-print sm:p-4 sm:pb-6">
                    <img
                      src={activeMemory.photo_url}
                      alt={activeMemory.text || activeMemory.chat_title}
                      className="aspect-[16/10] w-full bg-sheet-2 object-cover"
                    />
                    <figcaption className="px-1 pt-4 sm:px-2">
                      {activeMemory.text && (
                        <p className="font-serif text-[19px] leading-snug sm:text-[21px]">
                          «{activeMemory.text}»
                        </p>
                      )}
                      <div className="mt-3 flex flex-wrap items-center gap-x-3 gap-y-1 text-[13px] text-ink-3">
                        <span className="font-medium text-ink-2">{activeMemory.author || 'Участник'}</span>
                        <span>{activeMemory.date_label}</span>
                        <SourceMark source={activeMemory.source} customPlatforms={customPlatforms} />
                      </div>
                    </figcaption>
                  </figure>
                ) : (
                  <figure className="mt-5 border border-rule bg-sheet px-6 py-8 shadow-print sm:px-9 sm:py-10">
                    <blockquote className="font-serif text-[21px] leading-[1.45] text-ink sm:text-[25px]">
                      «{activeMemory.text || 'Сообщение из архива'}»
                    </blockquote>
                    <figcaption className="mt-5 flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-rule pt-4 text-[13px] text-ink-3">
                      <span className="font-medium text-ink-2">{activeMemory.author || 'Участник'}</span>
                      <span>{activeMemory.date_label}</span>
                      <SourceMark source={activeMemory.source} customPlatforms={customPlatforms} />
                    </figcaption>
                  </figure>
                )}

                <div className="mt-4 flex flex-wrap gap-2">
                  <Button
                    variant="line"
                    size="sm"
                    onClick={() => onOpenMessage(activeMemory.target_id, activeMemory.msg_id)}
                  >
                    Открыть переписку в этот день <ArrowRight size={14} />
                  </Button>
                  <Button
                    variant="quiet"
                    size="sm"
                    disabled={favPending}
                    onClick={() => void handleMemoryFav()}
                  >
                    <Bookmark
                      size={14}
                      className={activeMemory.is_favorite ? 'fill-accent text-accent' : ''}
                    />
                    {activeMemory.is_favorite ? 'В избранном' : 'В избранное'}
                  </Button>
                </div>
              </>
            ) : (
              <div className="mt-5 rounded-xl border border-rule bg-sheet px-6 py-10 text-center">
                <p className="font-serif text-[19px] text-ink">
                  {loading ? 'Загружаем воспоминания…' : 'Пока недостаточно сообщений для карточки дня'}
                </p>
                <p className="mt-2 text-[13.5px] text-ink-2">
                  Откройте любую переписку или загрузите ещё экспорты из мессенджеров и соцсетей.
                </p>
                <Button variant="line" size="sm" className="mt-4" onClick={() => onNavigate('archive')}>
                  Перейти к перепискам <ArrowRight size={14} />
                </Button>
              </div>
            )}

            {/* Остальные годы */}
            {otherYears.length > 0 && (
              <ul className="mt-10 border-t border-rule">
                {otherYears.map((o) => (
                  <li key={`${o.year}-${o.msg_id}`}>
                    <button
                      type="button"
                      onClick={() => onOpenMessage(o.target_id, o.msg_id)}
                      className="flex w-full cursor-pointer items-baseline gap-4 border-b border-rule py-3.5 text-left transition-colors duration-150 hover:bg-sheet/70"
                    >
                      <span className="w-12 shrink-0 font-serif text-[17px] text-accent">{o.year}</span>
                      <span className="min-w-0 flex-1 truncate text-[14px]">
                        <span className="font-medium">{o.chat_title}:</span>{' '}
                        <span className="text-ink-2">{o.text || '[Медиа]'}</span>
                      </span>
                      <span className="hidden shrink-0 text-[12.5px] text-ink-3 sm:block">
                        {formatMessagesCount(o.count)}
                      </span>
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </section>

          {/* Правая колонка */}
          <aside className="space-y-8">
            {/* Сбой автобэкапа или устаревший экспорт */}
            {errorConnections > 0 && (
              <section className="rounded-xl border border-accent/30 bg-accent-soft p-5">
                <div className="flex items-center gap-2 text-[13px] font-medium text-accent">
                  <AlertTriangle size={14} strokeWidth={2} />
                  Ошибка автобэкапа
                </div>
                <p className="mt-2 font-serif text-[18px] leading-snug">
                  {errorConnections}{' '}
                  {pluralRu(errorConnections, 'подключение требует', 'подключения требуют', 'подключений требуют')}{' '}
                  внимания
                </p>
                <p className="mt-1.5 text-[13px] leading-relaxed text-ink-2">
                  Последняя синхронизация завершилась с ошибкой — проверьте токен, путь к папке или журнал.
                </p>
                <Button size="sm" className="mt-4" onClick={() => onNavigate('connections')}>
                  Открыть подключения
                </Button>
              </section>
            )}

            {topStale && (
              <section className="rounded-xl bg-accent-soft p-5">
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2 text-[13px] font-medium text-accent">
                    <RefreshCw size={14} strokeWidth={2} />
                    Пора обновить
                  </div>
                  <SourceMark source={topStaleSource} customPlatforms={customPlatforms} variant="pill" />
                </div>
                <p className="mt-2 font-serif text-[18px] leading-snug">
                  «{topStale.title}» не обновлялась {topStale.label}
                </p>
                <p className="mt-2 text-[13px] leading-relaxed text-ink-2">
                  {topStaleSource === 'whatsapp'
                    ? 'WhatsApp отдаёт только около 10 000 последних сообщений. Сделайте свежий экспорт, пока старые не выпали — дубли пропустятся сами.'
                    : 'Загрузите свежий экспорт или подключите автоматическое обновление — дубликаты пропустятся сами.'}
                </p>
                {staleList.length > 1 && (
                  <p className="mt-1.5 text-[12px] text-ink-3">
                    И ещё {staleList.length - 1}{' '}
                    {pluralRu(staleList.length - 1, 'переписка', 'переписки', 'переписок')} давно без обновлений
                  </p>
                )}
                <div className="mt-4 flex flex-wrap gap-2">
                  {topStaleSource === 'whatsapp' ? (
                    <Button size="sm" onClick={() => onNavigate('phone')}>
                      Передать с телефона
                    </Button>
                  ) : (
                    <>
                      <Button size="sm" onClick={() => onNavigate('import')}>
                        Импортировать
                      </Button>
                      <Button variant="line" size="sm" onClick={() => onNavigate('connections')}>
                        Автобэкап
                      </Button>
                    </>
                  )}
                </div>
              </section>
            )}

            {/* Подключения и автобэкап */}
            <section
              data-testid="home-sync-card"
              className="rounded-xl border border-rule bg-sheet p-5"
            >
              <div className="flex items-center justify-between gap-2">
                <h2 className="flex items-center gap-2 font-serif text-[17px] font-medium">
                  <Plug size={15} strokeWidth={1.8} className="text-accent" />
                  Подключения и автобэкап
                </h2>
                <span
                  aria-hidden="true"
                  className={`size-2 shrink-0 rounded-full ${
                    activeRuns > 0
                      ? 'cbk-pulse-dot bg-accent'
                      : errorConnections > 0
                        ? 'bg-accent'
                        : activeConnections > 0 && !syncPaused
                          ? 'bg-ok'
                          : 'bg-rule-2'
                  }`}
                />
              </div>

              {activeConnections > 0 ? (
                <div className="mt-2.5 space-y-1 text-[13px] leading-relaxed text-ink-2">
                  <p>
                    {activeRuns > 0 ? (
                      <span className="font-medium text-accent">Идёт синхронизация ({activeRuns})…</span>
                    ) : syncPaused ? (
                      <span>
                        Расписание на паузе · {activeConnections}{' '}
                        {pluralRu(activeConnections, 'подключение', 'подключения', 'подключений')}
                      </span>
                    ) : (
                      <span>
                        Активно {activeConnections}{' '}
                        {pluralRu(activeConnections, 'подключение', 'подключения', 'подключений')}
                      </span>
                    )}
                  </p>
                  {syncSummary?.last_sync_at && (
                    <p className="text-[12px] text-ink-3">
                      Последняя проверка: {formatIsoDateTime(syncSummary.last_sync_at)}
                    </p>
                  )}
                  {syncSummary?.next_run_at && !syncPaused && (
                    <p className="text-[12px] text-ink-3">
                      Следующий запуск: {formatIsoDateTime(syncSummary.next_run_at)}
                    </p>
                  )}
                </div>
              ) : (
                <p className="mt-2 text-[13px] leading-relaxed text-ink-2">
                  Настройте наблюдение за папкой, автосинк аккаунтов или резервную копию базы на внешний диск.
                </p>
              )}

              <Button
                variant="line"
                size="sm"
                className="mt-4"
                onClick={() => onNavigate('connections')}
              >
                Настроить
              </Button>
            </section>

            {recentChats.length > 0 && (
              <section>
                <h2 className="font-serif text-[18px] font-medium">Продолжить чтение</h2>
                <ul className="mt-3">
                  {recentChats.map((c, i) => (
                    <li key={c.target_id}>
                      <button
                        type="button"
                        onClick={() => onOpenChat(c.target_id)}
                        className="-mx-2 flex w-[calc(100%+1rem)] cursor-pointer items-center gap-3 rounded-lg px-2 py-2 text-left transition-colors duration-150 hover:bg-sheet"
                      >
                        <Avatar initials={initialsForTitle(c.title)} size={34} tone={i} />
                        <div className="min-w-0 flex-1">
                          <div className="flex items-center gap-2">
                            <span className="truncate text-[14px] font-medium">{c.title}</span>
                          </div>
                          <div className="flex items-center gap-1.5 truncate text-[12.5px] text-ink-3">
                            <span className="truncate">
                              {c.last_timestamp_utc
                                ? `${formatShortDate(c.last_timestamp_utc)} · ${formatMessagesCount(c.message_count)}`
                                : formatMessagesCount(c.message_count)}
                            </span>
                            <SourceMark
                              sources={c.sources}
                              customPlatforms={customPlatforms}
                              compact
                              className="shrink-0 opacity-85"
                            />
                          </div>
                        </div>
                      </button>
                    </li>
                  ))}
                </ul>
              </section>
            )}

            <section>
              <h2 className="font-serif text-[18px] font-medium">Архив</h2>
              <p className="mt-2 text-[13.5px] leading-relaxed text-ink-2">
                {formatChatsCount(summary?.chats_count ?? chats.length)},{' '}
                {formatMessagesCount(summary?.messages_count ?? 0)}
                {summary && summary.media_count > 0
                  ? ` и ${formatNumber(summary.media_count)} ${pluralRu(summary.media_count, 'медиафайл', 'медиафайла', 'медиафайлов')}`
                  : ''}
                {firstDateLabel ? ` — с ${firstDateLabel}` : ''}.
                {lastImportLabel ? ` Последний импорт: ${lastImportLabel}.` : ''}
              </p>

              {platformBreakdown.length > 1 && (
                <div className="mt-3 flex flex-wrap gap-1.5" aria-label="Источники в архиве">
                  {platformBreakdown.map((item) => (
                    <span
                      key={item.source}
                      className="inline-flex items-center gap-1.5 rounded-full border border-rule bg-sheet px-2.5 py-0.5 text-[11.5px]"
                    >
                      <SourceMark
                        source={item.source}
                        customPlatforms={customPlatforms}
                        showDot
                      />
                      <span className="text-ink-3">{formatNumber(item.chats)}</span>
                    </span>
                  ))}
                </div>
              )}

              <button
                type="button"
                onClick={() => onNavigate('import')}
                className="mt-3 cursor-pointer text-[13.5px] text-accent underline-offset-4 hover:underline"
              >
                Импортировать ещё
              </button>
            </section>
          </aside>
        </div>
      </div>
    </div>
  )
}
