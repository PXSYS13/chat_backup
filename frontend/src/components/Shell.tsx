import React from 'react'
import {
  BookOpen,
  Search,
  FolderDown,
  Smartphone,
  GitMerge,
  BarChart3,
  Archive,
  Moon,
  Sun,
  ShieldCheck,
  Home,
  Images,
  Bookmark,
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

type Props = {
  section: Section
  theme: Theme
  phoneActive: boolean
  phoneExpiresIn: number
  meta: SidebarMeta
  onNavigate: (s: Section) => void
  onToggleTheme: () => void
  children: React.ReactNode
}

export function Shell({
  section,
  theme,
  phoneActive,
  phoneExpiresIn,
  meta,
  onNavigate,
  onToggleTheme,
  children,
}: Props) {
  const shortDir = shortenPath(meta.dataDir)
  const diskLabel = meta.diskBytes != null && meta.diskBytes > 0 ? ` · ${formatBytes(meta.diskBytes)}` : ''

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
              title="Сервер запущен только на 127.0.0.1. Нет телеметрии, облаков и сетевых запросов."
            >
              <ShieldCheck size={13} strokeWidth={1.8} className="shrink-0" />
              <span className="whitespace-nowrap">Только на этом компьютере</span>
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
            {ADD.map((item) => (
              <NavItem
                key={item.id}
                item={item}
                active={section === item.id}
                onNavigate={onNavigate}
                live={item.id === 'phone' && phoneActive}
                liveLabel={item.id === 'phone' && phoneActive ? formatCountdownMMSS(phoneExpiresIn) : undefined}
              />
            ))}
            <NavGroup label="Сохранить" />
            {KEEP.map((item) => (
              <NavItem key={item.id} item={item} active={section === item.id} onNavigate={onNavigate} />
            ))}
          </nav>

          <div className="mt-auto hidden border-t border-binding-rule px-5 py-4 text-[12px] leading-relaxed text-binding-ink-2 md:block">
            <div className="text-binding-ink">
              {formatChatsCount(meta.chatsCount)} · {formatMessagesCount(meta.messagesCount)}
            </div>
            <div className="mt-0.5 truncate" title={meta.dataDir || undefined}>
              {shortDir || 'Локальный архив'}
              {diskLabel}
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
  onNavigate,
}: {
  item: { id: Section; label: string; icon: React.ElementType }
  active: boolean
  live?: boolean
  liveLabel?: string
  badge?: number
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
      {!live && badge != null && badge > 0 && (
        <span className="ml-auto text-[11.5px] text-binding-ink-2">{badge}</span>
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
]

const ADD: { id: Section; label: string; icon: React.ElementType }[] = [
  { id: 'import', label: 'Импорт', icon: FolderDown },
  { id: 'phone', label: 'С телефона', icon: Smartphone },
  { id: 'merge', label: 'Объединить', icon: GitMerge },
]

const KEEP: { id: Section; label: string; icon: React.ElementType }[] = [
  { id: 'export', label: 'Экспорт', icon: Archive },
]
