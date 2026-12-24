import React from 'react'
import {
  BookOpen,
  Search,
  FolderDown,
  Smartphone,
  Plug,
  GitMerge,
  BarChart3,
  CalendarHeart,
  Archive,
  Moon,
  Sun,
  ShieldCheck,
  Home,
  Images,
  Bookmark,
  Heart,
} from 'lucide-react'
import type { Section, Theme } from '../types'
import { formatBytes, formatChatsCount, formatCountdownMMSS, formatMessagesCount, shortenPath } from '../utils'

export interface SidebarMeta {
  chatsCount: number
  messagesCount: number
  favoritesCount?: number
  dataDir: string
  diskBytes: number | null
}

export interface SidebarSyncStatus {
  activeConnections: number
  activeRuns: number
  hasError: boolean
  paused?: boolean
}

type Props = {
  section: Section
  theme: Theme
  phoneActive: boolean
  phoneExpiresIn: number
  meta: SidebarMeta
  syncStatus?: SidebarSyncStatus | null
  onNavigate: (s: Section) => void
  onToggleTheme: () => void
  onOpenSupport?: () => void
  children: React.ReactNode
}

export function Shell({
  section,
  theme,
  phoneActive,
  phoneExpiresIn,
  meta,
  syncStatus,
  onNavigate,
  onToggleTheme,
  onOpenSupport,
  children,
}: Props) {
  const shortDir = shortenPath(meta.dataDir)
  const diskLabel = meta.diskBytes != null && meta.diskBytes > 0 ? ` · ${formatBytes(meta.diskBytes)}` : ''
  const hasAutoSync = Boolean(syncStatus && syncStatus.activeConnections > 0)

  const privacyLabel = hasAutoSync ? 'Локальная база · автобэкап' : 'Только на этом компьютере'
  const privacyTitle = hasAutoSync
    ? 'Архив хранится локально на этом компьютере. В сеть обращаются только включённые вами подключения по расписанию; телеметрии и облаков нет.'
    : 'Сервер запущен только на 127.0.0.1. Нет телеметрии, облаков и сетевых запросов.'

  return (
    <div className={`${theme === 'dark' ? 'dark' : ''} h-full`}>
      <div className="flex h-full min-h-[600px] flex-col bg-paper font-sans text-ink md:flex-row">
        <aside className="flex shrink-0 flex-col border-b border-binding-rule bg-binding text-binding-ink md:w-[232px] md:border-r md:border-b-0">
          <div className="px-5 pt-5 pb-4 md:pb-6">
            <div className="flex items-center justify-between gap-2">
              <button
                type="button"
                onClick={() => onNavigate('home')}
                className="cursor-pointer text-left font-serif text-[22px] leading-none font-medium tracking-tight text-binding-ink"
              >
                Чат БК
              </button>
              <button
                type="button"
                onClick={onToggleTheme}
                data-testid="theme-toggle"
                aria-label={theme === 'dark' ? 'Светлая тема' : 'Тёмная тема'}
                title={theme === 'dark' ? 'Светлая тема' : 'Тёмная тема'}
                className="grid size-9 shrink-0 cursor-pointer place-items-center rounded-full text-binding-ink-2 transition-colors duration-150 hover:bg-binding-hover hover:text-binding-ink"
              >
                {theme === 'dark' ? <Sun size={17} strokeWidth={1.8} /> : <Moon size={17} strokeWidth={1.8} />}
              </button>
            </div>
            <div
              className="mt-1 flex items-center gap-1.5 text-[11.5px] text-binding-ink-2"
              title={privacyTitle}
            >
              <ShieldCheck size={13} strokeWidth={1.8} className="shrink-0" />
              <span className="whitespace-nowrap">{privacyLabel}</span>
            </div>
          </div>

          <nav
            aria-label="Разделы"
            className="scroll-thin flex gap-1 overflow-x-auto px-3 pb-3 md:flex-col md:overflow-visible md:pb-0"
          >
            <NavGroup label="Читать" />
            {READ.map((item) => (
              <NavItem
                key={item.id}
                item={item}
                active={section === item.id}
                badge={item.id === 'favorites' && meta.favoritesCount ? meta.favoritesCount : undefined}
                onNavigate={onNavigate}
              />
            ))}
            <NavGroup label="Пополнить" />
            {ADD.map((item) => {
              if (item.id === 'phone') {
                return (
                  <NavItem
                    key={item.id}
                    item={item}
                    active={section === item.id}
                    onNavigate={onNavigate}
                    live={phoneActive}
                    liveLabel={phoneActive ? formatCountdownMMSS(phoneExpiresIn) : undefined}
                  />
                )
              }
              if (item.id === 'connections') {
                const running = Boolean(syncStatus && syncStatus.activeRuns > 0)
                const hasError = Boolean(syncStatus && syncStatus.hasError)
                const activeCount = syncStatus?.activeConnections ?? 0
                const dotTone = running
                  ? 'running'
                  : hasError
                    ? 'error'
                    : activeCount > 0 && !syncStatus?.paused
                      ? 'ok'
                      : undefined
                return (
                  <NavItem
                    key={item.id}
                    item={item}
                    active={section === item.id}
                    onNavigate={onNavigate}
                    statusDot={dotTone}
                    badge={activeCount > 0 ? activeCount : undefined}
                  />
                )
              }
              return (
                <NavItem key={item.id} item={item} active={section === item.id} onNavigate={onNavigate} />
              )
            })}
            <NavGroup label="Сохранить" />
            {KEEP.map((item) => (
              <NavItem key={item.id} item={item} active={section === item.id} onNavigate={onNavigate} />
            ))}
          </nav>

          <div className="mt-auto">
            {onOpenSupport && (
              <div className="px-3 pb-2 md:pt-3 md:pb-3">
                <button
                  type="button"
                  data-testid="nav-support"
                  onClick={onOpenSupport}
                  className="flex w-full cursor-pointer items-center gap-3 rounded-lg px-3 py-2 text-left text-[13.5px] whitespace-nowrap text-binding-ink-2 transition-colors duration-150 hover:bg-binding-hover hover:text-binding-ink"
                >
                  <Heart size={16} strokeWidth={1.7} className="shrink-0 text-accent" />
                  <span>Поддержать проект</span>
                </button>
              </div>
            )}

            <div className="hidden border-t border-binding-rule px-5 py-4 text-[12px] leading-relaxed text-binding-ink-2 md:block">
              <div className="text-binding-ink">
                {formatChatsCount(meta.chatsCount)} · {formatMessagesCount(meta.messagesCount)}
              </div>
              <div className="mt-0.5 truncate" title={meta.dataDir || undefined}>
                {shortDir || 'Локальный архив'}
                {diskLabel}
              </div>
            </div>
          </div>
        </aside>

        <main className="relative flex min-h-0 min-w-0 flex-1 flex-col">{children}</main>
      </div>
    </div>
  )
}

function NavGroup({ label }: { label: string }) {
  return (
    <div className="hidden px-3 pt-4 pb-1.5 font-serif text-[12.5px] italic text-binding-ink-2 first:pt-0 md:block">
      {label}
    </div>
  )
}

function NavItem({
  item,
  active,
  live,
  liveLabel,
  badge,
  statusDot,
  onNavigate,
}: {
  item: { id: Section; label: string; icon: React.ElementType }
  active: boolean
  live?: boolean
  liveLabel?: string
  badge?: number
  statusDot?: 'ok' | 'running' | 'error'
  onNavigate: (s: Section) => void
}) {
  const Icon = item.icon
  return (
    <button
      type="button"
      data-nav={item.id}
      onClick={() => onNavigate(item.id)}
      aria-current={active ? 'page' : undefined}
      className={`flex shrink-0 cursor-pointer items-center gap-3 rounded-lg px-3 py-2 text-left text-[14px] whitespace-nowrap transition-colors duration-150 ${
        active
          ? 'bg-sheet text-ink shadow-[0_1px_2px_rgba(20,20,30,0.06),0_0_0_1px_var(--binding-rule)]'
          : 'text-ink-2 hover:bg-binding-hover hover:text-binding-ink'
      }`}
    >
      <Icon size={17} strokeWidth={1.7} className={active ? 'text-accent' : ''} />
      <span>{item.label}</span>
      {live && (
        <span className="ml-auto flex items-center gap-1.5 font-mono text-[11px] text-ok">
          <span className="size-1.5 rounded-full bg-current" />
          {liveLabel || 'активен'}
        </span>
      )}
      {!live && (statusDot || (badge != null && badge > 0)) && (
        <span className="ml-auto flex items-center gap-1.5 text-[11.5px] text-binding-ink-2">
          {statusDot && (
            <span
              className={`size-1.5 rounded-full ${
                statusDot === 'running'
                  ? 'cbk-pulse-dot bg-accent'
                  : statusDot === 'error'
                    ? 'bg-accent'
                    : 'bg-ok'
              }`}
              aria-hidden="true"
            />
          )}
          {badge != null && badge > 0 && <span>{badge}</span>}
        </span>
      )}
    </button>
  )
}

const READ: { id: Section; label: string; icon: React.ElementType }[] = [
  { id: 'home', label: 'Главная', icon: Home },
  { id: 'archive', label: 'Переписки', icon: BookOpen },
  { id: 'media', label: 'Фото и видео', icon: Images },
  { id: 'favorites', label: 'Избранное', icon: Bookmark },
  { id: 'search', label: 'Поиск', icon: Search },
  { id: 'stats', label: 'Статистика', icon: BarChart3 },
  { id: 'year', label: 'Итоги года', icon: CalendarHeart },
]

const ADD: { id: Section; label: string; icon: React.ElementType }[] = [
  { id: 'import', label: 'Импорт', icon: FolderDown },
  { id: 'phone', label: 'С телефона', icon: Smartphone },
  { id: 'connections', label: 'Подключения', icon: Plug },
  { id: 'merge', label: 'Объединить', icon: GitMerge },
]

const KEEP: { id: Section; label: string; icon: React.ElementType }[] = [
  { id: 'export', label: 'Экспорт', icon: Archive },
]
