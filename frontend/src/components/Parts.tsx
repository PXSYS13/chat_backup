import React from 'react'
import { FolderDown, Smartphone } from 'lucide-react'
import type { Section, SourceKind } from '../types'
import { normalizeSource } from '../utils'

/** Метка мессенджера: короткое слово, а не логотип — архив нейтрален к источнику. */
export function SourceMark({ source, className = '' }: { source: SourceKind | string; className?: string }) {
  const s = normalizeSource(source)
  if (s === 'merged') {
    return (
      <span className={`inline-flex items-center gap-1 text-[11px] font-medium whitespace-nowrap ${className}`}>
        <span className="text-wa">WhatsApp</span>
        <span className="text-ink-3">+</span>
        <span className="text-tg">Telegram</span>
      </span>
    )
  }
  return (
    <span
      className={`text-[11px] font-medium whitespace-nowrap ${s === 'whatsapp' ? 'text-wa' : 'text-tg'} ${className}`}
    >
      {s === 'whatsapp' ? 'WhatsApp' : 'Telegram'}
    </span>
  )
}

export function Avatar({ initials, size = 40, tone = 0 }: { initials: string; size?: number; tone?: number }) {
  const tones = ['bg-accent-soft text-accent', 'bg-wa-soft text-wa', 'bg-tg-soft text-tg', 'bg-sheet-2 text-ink-2']
  return (
    <div
      style={{ width: size, height: size, fontSize: Math.round(size * 0.36) }}
      className={`grid shrink-0 place-items-center rounded-full font-serif font-medium select-none ${tones[Math.abs(tone) % tones.length]}`}
    >
      {initials}
    </div>
  )
}

/** Заголовок раздела: серифная строка с тонким описанием. */
export function PageHead({
  title,
  lead,
  aside,
}: {
  title: string
  lead?: React.ReactNode
  aside?: React.ReactNode
}) {
  return (
    <header className="flex flex-wrap items-end justify-between gap-4 border-b border-rule px-5 pt-6 pb-5 sm:px-8 lg:px-10 lg:pt-9">
      <div className="min-w-0 max-w-2xl">
        <h1 className="font-serif text-[28px] leading-tight font-medium tracking-tight sm:text-[32px]">{title}</h1>
        {lead && <p className="mt-2 text-[14.5px] leading-relaxed text-ink-2">{lead}</p>}
      </div>
      {aside}
    </header>
  )
}

export function Button({
  children,
  variant = 'primary',
  size = 'md',
  className = '',
  ...rest
}: React.ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: 'primary' | 'quiet' | 'line'
  size?: 'sm' | 'md'
}) {
  const v = {
    primary: 'bg-accent text-accent-ink hover:brightness-110',
    quiet: 'text-ink-2 hover:bg-sheet-2 hover:text-ink',
    line: 'border border-rule-2 text-ink hover:bg-sheet-2',
  }[variant]
  const s = size === 'sm' ? 'h-8 px-3 text-[13px]' : 'h-10 px-4 text-[14px]'
  return (
    <button
      type="button"
      className={`inline-flex shrink-0 cursor-pointer items-center justify-center gap-2 rounded-lg font-medium whitespace-nowrap transition-[background-color,color,filter,transform] duration-150 ease-out active:scale-[0.98] disabled:cursor-not-allowed disabled:opacity-50 ${v} ${s} ${className}`}
      {...rest}
    >
      {children}
    </button>
  )
}

/** Пустой архив: встречаем экраном первого импорта. */
export function EmptyArchive({
  onNavigate,
  onOpenGuide,
}: {
  onNavigate: (s: Section) => void
  onOpenGuide?: () => void
}) {
  return (
    <section className="scroll-thin flex min-w-0 flex-1 items-center overflow-y-auto px-6 py-12 sm:px-12">
      <div className="mx-auto w-full max-w-[560px]">
        <h1 className="font-serif text-[34px] leading-[1.15] font-medium tracking-tight sm:text-[40px]">
          Здесь будут храниться ваши переписки
        </h1>
        <p className="mt-4 text-[15.5px] leading-relaxed text-ink-2">
          Загрузите экспорт из WhatsApp или Telegram — сообщения, фото и голосовые останутся на этом компьютере. Ничего не
          уходит в интернет.
        </p>
        <div className="mt-8 flex flex-wrap gap-3">
          <Button onClick={() => onNavigate('import')}>
            <FolderDown size={16} strokeWidth={1.8} />
            Загрузить экспорт
          </Button>
          <Button variant="line" onClick={() => onNavigate('phone')}>
            <Smartphone size={16} strokeWidth={1.8} />
            Передать с телефона
          </Button>
        </div>
        <p className="mt-10 border-t border-rule pt-5 text-[13.5px] text-ink-3">
          Не знаете, как выгрузить чат?{' '}
          <button
            type="button"
            onClick={() => (onOpenGuide ? onOpenGuide() : onNavigate('import'))}
            className="cursor-pointer text-accent underline-offset-4 hover:underline"
          >
            Пошаговая инструкция для Android, iPhone и Telegram Desktop
          </button>
        </p>
      </div>
    </section>
  )
}

/** Подсветка совпадений с учётом ё == е. */
export function HighlightText({
  text,
  terms,
  current,
}: {
  text: string
  terms?: string[]
  current?: boolean
}) {
  if (!text) return null
  const cleanTerms = (terms || []).map((t) => t.trim()).filter(Boolean)
  if (cleanTerms.length === 0) return <>{text}</>

  const escaped = cleanTerms.map((t) =>
    t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&').replace(/[её]/gi, '[её]'),
  )
  const re = new RegExp(`(${escaped.join('|')})`, 'gi')
  const parts: React.ReactNode[] = []
  let last = 0
  let match: RegExpExecArray | null
  let k = 0
  while ((match = re.exec(text)) !== null) {
    if (match.index > last) {
      parts.push(<React.Fragment key={`t${k++}`}>{text.slice(last, match.index)}</React.Fragment>)
    }
    parts.push(
      <mark
        key={`m${k++}`}
        className={`rounded-sm px-0.5 ${current ? 'bg-accent text-accent-ink' : 'bg-mark text-ink'}`}
      >
        {match[0]}
      </mark>,
    )
    last = match.index + match[0].length
    if (match[0].length === 0) break
  }
  if (last < text.length) {
    parts.push(<React.Fragment key={`t${k++}`}>{text.slice(last)}</React.Fragment>)
  }
  return <>{parts}</>
}
