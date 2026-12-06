import React, { useRef, useState } from 'react'
import {
  Bookmark,
  CornerUpLeft,
  FileText,
  Forward,
  ImageOff,
  MapPin,
  Mic,
  Phone,
  Play,
  User,
} from 'lucide-react'
import type { ArchiveMessage, MediaAttachment, PlatformMeta, TextEntity } from '../types'
import {
  authorToneIndex,
  encodeMediaUrl,
  formatBytes,
  formatDuration,
  formatFullDateTime,
  formatNumber,
  formatTimeHM,
  initialsForTitle,
  isMessageFromMe,
  safeHref,
} from '../utils'
import { HighlightText, SourceMark } from './Parts'
import type { LightboxEntry } from './Lightbox'

const URL_RE = /(https?:\/\/[^\s<>()]+|www\.[^\s<>()]+)/gi

function renderPlainWithLinks(
  text: string,
  highlightTerms: string[] | undefined,
  currentHighlight: boolean | undefined,
  keyPrefix: string,
): React.ReactNode {
  if (!text) return null
  const nodes: React.ReactNode[] = []
  let last = 0
  let match: RegExpExecArray | null
  let idx = 0
  URL_RE.lastIndex = 0
  while ((match = URL_RE.exec(text)) !== null) {
    if (match.index > last) {
      const seg = text.slice(last, match.index)
      nodes.push(
        <React.Fragment key={`${keyPrefix}p${idx++}`}>
          <HighlightText text={seg} terms={highlightTerms} current={currentHighlight} />
        </React.Fragment>,
      )
    }
    const raw = match[0]
    const href = safeHref(raw)
    if (href) {
      nodes.push(
        <a
          key={`${keyPrefix}a${idx++}`}
          href={href}
          target="_blank"
          rel="noopener noreferrer"
          className="text-accent underline decoration-accent/40 underline-offset-2 hover:decoration-accent"
        >
          <HighlightText text={raw} terms={highlightTerms} current={currentHighlight} />
        </a>,
      )
    } else {
      nodes.push(
        <React.Fragment key={`${keyPrefix}u${idx++}`}>
          <HighlightText text={raw} terms={highlightTerms} current={currentHighlight} />
        </React.Fragment>,
      )
    }
    last = match.index + raw.length
  }
  if (last < text.length) {
    nodes.push(
      <React.Fragment key={`${keyPrefix}e${idx++}`}>
        <HighlightText text={text.slice(last)} terms={highlightTerms} current={currentHighlight} />
      </React.Fragment>,
    )
  }
  return <>{nodes}</>
}

function SpoilerSpan({ children }: { children: React.ReactNode }) {
  const [revealed, setRevealed] = useState(false)
  return (
    <span
      role="button"
      tabIndex={0}
      title={revealed ? undefined : 'Нажмите, чтобы показать скрытый текст'}
      onClick={() => setRevealed((r) => !r)}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault()
          setRevealed((r) => !r)
        }
      }}
      className={`msg-spoiler ${revealed ? 'revealed' : ''}`}
    >
      {children}
    </span>
  )
}

function wrapEntityNode(
  type: string,
  node: React.ReactNode,
  rawText: string,
  extra: Record<string, unknown>,
  key: string,
): React.ReactNode {
  switch (type) {
    case 'bold':
      return <strong key={key} className="font-semibold">{node}</strong>
    case 'italic':
      return <em key={key} className="italic">{node}</em>
    case 'underline':
      return <u key={key}>{node}</u>
    case 'strikethrough':
      return <s key={key}>{node}</s>
    case 'code':
      return <code key={key} className="msg-inline-code">{node}</code>
    case 'pre':
      return (
        <pre key={key} className="msg-code-block">
          {typeof extra.language === 'string' && extra.language ? (
            <div className="mb-1 text-[11px] text-ink-3">{extra.language}</div>
          ) : null}
          <code>{node}</code>
        </pre>
      )
    case 'blockquote':
      return <blockquote key={key} className="msg-blockquote">{node}</blockquote>
    case 'spoiler':
      return <SpoilerSpan key={key}>{node}</SpoilerSpan>
    case 'text_link':
    case 'link': {
      const href = safeHref(extra.href || extra.url || rawText)
      return href ? (
        <a
          key={key}
          href={href}
          target="_blank"
          rel="noopener noreferrer"
          className="text-accent underline decoration-accent/40 underline-offset-2 hover:decoration-accent"
        >
          {node}
        </a>
      ) : (
        <React.Fragment key={key}>{node}</React.Fragment>
      )
    }
    case 'email':
      return (
        <a key={key} href={`mailto:${rawText}`} className="text-accent underline underline-offset-2">
          {node}
        </a>
      )
    case 'phone':
      return (
        <a key={key} href={`tel:${rawText}`} className="text-accent underline underline-offset-2">
          {node}
        </a>
      )
    case 'mention':
    case 'mention_name':
    case 'hashtag':
    case 'cashtag':
    case 'bot_command':
      return <span key={key} className="font-medium text-accent">{node}</span>
    default:
      return <React.Fragment key={key}>{node}</React.Fragment>
  }
}

export function FormattedText({
  text,
  entities,
  highlightTerms,
  currentHighlight,
}: {
  text: string
  entities?: TextEntity[]
  highlightTerms?: string[]
  currentHighlight?: boolean
}) {
  if (!text) return null
  if (!Array.isArray(entities) || entities.length === 0) {
    return (
      <span className="whitespace-pre-wrap break-words">
        {renderPlainWithLinks(text, highlightTerms, currentHighlight, 'plain')}
      </span>
    )
  }

  // Code-point indexing matches Python str indices
  const chars = Array.from(text)
  const totalLen = chars.length
  const valid = entities
    .filter((e) => e && typeof e.offset === 'number' && typeof e.length === 'number' && e.length > 0)
    .map((e) => ({
      type: e.type,
      start: Math.max(0, Math.min(totalLen, e.offset)),
      end: Math.max(0, Math.min(totalLen, e.offset + e.length)),
      extra: (e.extra || {}) as Record<string, unknown>,
    }))
    .filter((e) => e.end > e.start)
    .sort((a, b) => a.start - b.start || b.end - a.end)

  if (valid.length === 0) {
    return (
      <span className="whitespace-pre-wrap break-words">
        {renderPlainWithLinks(text, highlightTerms, currentHighlight, 'plain')}
      </span>
    )
  }

  const pointsSet = new Set<number>([0, totalLen])
  for (const ent of valid) {
    pointsSet.add(ent.start)
    pointsSet.add(ent.end)
  }
  const points = Array.from(pointsSet).sort((a, b) => a - b)

  const segments: React.ReactNode[] = []
  for (let i = 0; i < points.length - 1; i++) {
    const a = points[i]
    const b = points[i + 1]
    if (b <= a) continue
    const chunkText = chars.slice(a, b).join('')
    const active = valid.filter((e) => e.start <= a && e.end >= b)
    let node: React.ReactNode = (
      <HighlightText text={chunkText} terms={highlightTerms} current={currentHighlight} />
    )
    for (let j = active.length - 1; j >= 0; j--) {
      const ent = active[j]
      node = wrapEntityNode(ent.type, node, chunkText, ent.extra, `s${i}e${j}`)
    }
    segments.push(<React.Fragment key={`seg${i}`}>{node}</React.Fragment>)
  }

  return <span className="whitespace-pre-wrap break-words">{segments}</span>
}

function RoundVideoPlayer({ url, duration }: { url: string; duration?: number | null }) {
  const videoRef = useRef<HTMLVideoElement | null>(null)
  const [playing, setPlaying] = useState(false)

  function toggle() {
    const v = videoRef.current
    if (!v) return
    if (v.paused) {
      v.play().catch(() => {})
    } else {
      v.pause()
    }
  }

  const durStr = formatDuration(duration)

  return (
    <div
      onClick={toggle}
      role="button"
      tabIndex={0}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault()
          toggle()
        }
      }}
      title="Нажмите для воспроизведения кружка"
      className="relative size-44 cursor-pointer select-none sm:size-52"
    >
      <video
        ref={videoRef}
        src={url}
        playsInline
        preload="metadata"
        onPlay={() => setPlaying(true)}
        onPause={() => setPlaying(false)}
        onEnded={() => setPlaying(false)}
        className="size-full rounded-full bg-sheet-2 object-cover shadow-print"
      />
      {!playing && (
        <span className="pointer-events-none absolute inset-0 grid place-items-center">
          <span className="grid size-11 place-items-center rounded-full bg-black/55 text-white">
            <Play size={18} fill="currentColor" />
          </span>
        </span>
      )}
      <span className="pointer-events-none absolute bottom-2 left-1/2 flex -translate-x-1/2 items-center gap-1 rounded-full bg-black/60 px-2 py-0.5 text-[11px] font-medium text-white">
        <Play size={9} fill="currentColor" /> {durStr || 'Кружок'}
      </span>
    </div>
  )
}

function MediaAttachmentView({
  item,
  msg,
  mine,
  chatTitle,
  onOpenLightbox,
}: {
  item: MediaAttachment
  msg: ArchiveMessage
  mine: boolean
  chatTitle?: string
  onOpenLightbox?: (entry: LightboxEntry) => void
}) {
  const missing = Boolean(item.missing) || !item.stored_relpath
  const kind = String(item.kind || 'document').toLowerCase()
  const bubble = mine
    ? 'rounded-2xl rounded-br-[6px] border border-mine-rule bg-mine'
    : 'rounded-2xl rounded-bl-[6px] border border-rule bg-sheet shadow-[0_1px_2px_rgba(20,20,30,0.04)]'

  if (missing) {
    const whatMap: Record<string, string> = {
      photo: 'Фото',
      video: 'Видео',
      voice: 'Голосовое',
      round_video: 'Видеосообщение',
      sticker: 'Стикер',
      audio: 'Аудио',
      document: 'Файл',
    }
    const what = whatMap[kind] || 'Медиа'
    const reason = String(item.missing_reason || '').trim()
    return (
      <div className="flex w-[min(72vw,350px)] max-w-full items-start gap-3 rounded-2xl border border-dashed border-rule-2 px-4 py-3 text-[13px] text-ink-2">
        <ImageOff size={17} className="mt-0.5 shrink-0 text-ink-3" />
        <div className="min-w-0">
          <div className="font-medium text-ink">
            {what} не экспортировано{item.filename ? ` (${item.filename})` : ''}
          </div>
          <div className="mt-0.5 leading-relaxed text-ink-3">
            {reason && !reason.toLowerCase().includes('медиа не экспортировано')
              ? reason
              : 'При выгрузке был выбран вариант «Без медиа» или файл отсутствовал в архиве.'}
          </div>
        </div>
      </div>
    )
  }

  const url = encodeMediaUrl(item.stored_relpath)
  const fname = item.filename || 'файл'

  if (kind === 'photo') {
    return (
      <figure
        className={`w-[min(72vw,380px)] max-w-full cursor-pointer bg-sheet p-2 pb-2.5 shadow-print transition-transform duration-150 hover:scale-[1.005] ${
          mine ? '' : 'rotate-[-0.4deg]'
        }`}
        onClick={() =>
          onOpenLightbox?.({
            url,
            kind: 'photo',
            filename: fname,
            caption: msg.text || undefined,
            author: msg.author,
            chatTitle,
            dateLabel: formatFullDateTime(msg.timestamp_utc),
            msgId: msg.id,
            isFavorite: msg.is_favorite,
          })
        }
      >
        <img
          src={url}
          alt={fname}
          loading="lazy"
          className="max-h-[340px] w-full bg-sheet-2 object-cover"
        />
      </figure>
    )
  }

  if (kind === 'video') {
    return (
      <figure className="w-[min(72vw,380px)] max-w-full bg-sheet p-2 pb-2.5 shadow-print">
        <video
          src={url}
          controls
          preload="metadata"
          playsInline
          className="max-h-[340px] w-full rounded bg-black"
        />
      </figure>
    )
  }

  if (kind === 'round_video') {
    return <RoundVideoPlayer url={url} duration={item.duration_sec} />
  }

  if (kind === 'voice' || kind === 'audio') {
    const dur = formatDuration(item.duration_sec)
    const label = kind === 'voice' ? 'Голосовое сообщение' : fname
    return (
      <div className={`w-[min(72vw,330px)] max-w-full px-3.5 py-2.5 ${bubble}`}>
        <div className="mb-1.5 flex items-center justify-between gap-2 text-[12px] text-ink-2">
          <span className="flex min-w-0 items-center gap-1.5 truncate font-medium">
            <Mic size={13} className="shrink-0 text-accent" />
            <span className="truncate">{label}</span>
          </span>
          <span className="shrink-0 text-ink-3">{dur || (item.size_bytes ? formatBytes(item.size_bytes) : '')}</span>
        </div>
        <audio controls preload="none" src={url} className="h-8 w-full" />
      </div>
    )
  }

  if (kind === 'sticker') {
    const lower = fname.toLowerCase()
    if (lower.endsWith('.webm') || lower.endsWith('.mp4')) {
      return (
        <video
          src={url}
          autoPlay
          loop
          muted
          playsInline
          className="max-h-40 max-w-40 rounded-lg"
        />
      )
    }
    if (lower.endsWith('.tgs')) {
      const emoji = typeof msg.extra?.sticker_emoji === 'string' ? msg.extra.sticker_emoji : '✨'
      return (
        <div className="flex items-center gap-2 rounded-xl border border-rule bg-sheet px-3 py-2 text-[13px] text-ink-2">
          <span className="text-[32px] leading-none">{emoji}</span>
          <span>Анимированный стикер</span>
        </div>
      )
    }
    return <img src={url} alt={fname} loading="lazy" className="max-h-40 max-w-40 object-contain" />
  }

  return (
    <a
      href={url}
      download={fname}
      className={`flex w-[min(72vw,330px)] max-w-full items-center gap-3 px-4 py-3 transition-colors hover:border-accent ${bubble}`}
    >
      <span className="grid size-10 shrink-0 place-items-center rounded-lg bg-accent-soft text-accent">
        <FileText size={18} />
      </span>
      <div className="min-w-0 flex-1">
        <div className="truncate text-[14px] font-medium text-ink">{fname}</div>
        <div className="text-[12px] text-ink-3">
          {item.size_bytes ? `${formatBytes(item.size_bytes)} · ` : ''}скачать
        </div>
      </div>
    </a>
  )
}

function SpecialCardView({ msg, mine }: { msg: ArchiveMessage; mine: boolean }) {
  const extra = msg.extra || {}
  const bubble = mine
    ? 'rounded-2xl rounded-br-[6px] border border-mine-rule bg-mine'
    : 'rounded-2xl rounded-bl-[6px] border border-rule bg-sheet shadow-[0_1px_2px_rgba(20,20,30,0.04)]'

  if (msg.type === 'poll' && extra.poll && typeof extra.poll === 'object') {
    const poll = extra.poll as {
      question?: string
      answers?: Array<{ text?: string; label?: string; voters?: number; votes?: number } | string>
      options?: Array<{ text?: string; label?: string; voters?: number; votes?: number } | string>
      total_voters?: number
      closed?: boolean
    }
    const question = poll.question || 'Опрос'
    const rawOpts = Array.isArray(poll.answers) ? poll.answers : Array.isArray(poll.options) ? poll.options : []
    const parsed = rawOpts.map((opt) => {
      if (typeof opt === 'string') return { label: opt, votes: 0 }
      return {
        label: String(opt.text || opt.label || ''),
        votes: Number(opt.voters ?? opt.votes ?? 0),
      }
    })
    const totalVoters =
      Number(poll.total_voters) || parsed.reduce((acc, o) => acc + o.votes, 0)

    return (
      <div className={`w-[min(72vw,350px)] max-w-full px-4 py-3 ${bubble}`}>
        <div className="text-[12px] text-ink-3">
          Опрос · {formatNumber(totalVoters)} {poll.closed ? '· завершён' : 'голосов'}
        </div>
        <div className="mt-1 font-serif text-[15.5px] font-medium">{question}</div>
        <ul className="mt-3 space-y-2.5">
          {parsed.map((o, idx) => {
            const pct = totalVoters > 0 ? Math.round((o.votes / totalVoters) * 100) : 0
            return (
              <li key={`${o.label}-${idx}`}>
                <div className="flex justify-between gap-2 text-[13.5px]">
                  <span className="min-w-0 flex-1 break-words">{o.label}</span>
                  <span className="shrink-0 text-ink-3">
                    {o.votes > 0 ? `${pct}%` : ''}
                  </span>
                </div>
                <div className="mt-1 h-1.5 overflow-hidden rounded-full bg-sheet-2">
                  <div className="h-full rounded-full bg-accent" style={{ width: `${pct}%` }} />
                </div>
              </li>
            )
          })}
        </ul>
      </div>
    )
  }

  if (msg.type === 'location') {
    const loc = (extra.location || {}) as {
      latitude?: number
      lat?: number
      longitude?: number
      lon?: number
      lng?: number
      title?: string
      address?: string
      label?: string
    }
    const lat = loc.latitude ?? loc.lat
    const lon = loc.longitude ?? loc.lon ?? loc.lng
    const coords =
      lat != null && lon != null ? `${Number(lat).toFixed(5)}, ${Number(lon).toFixed(5)}` : loc.label || ''
    const title = loc.title || loc.address || 'Геолокация'
    const sub = loc.title && loc.address ? loc.address : coords || 'Координаты в сообщении'

    return (
      <div
        className={`w-[min(72vw,300px)] max-w-full overflow-hidden ${
          mine
            ? 'rounded-2xl rounded-br-[6px] border border-mine-rule bg-mine'
            : 'rounded-2xl rounded-bl-[6px] border border-rule bg-sheet shadow-[0_1px_2px_rgba(20,20,30,0.04)]'
        }`}
      >
        {/* Чистая офлайн SVG-подложка карты без внешних запросов */}
        <div className="relative h-28 overflow-hidden bg-sheet-2">
          <svg
            viewBox="0 0 300 112"
            className="size-full text-rule-2"
            aria-hidden="true"
            preserveAspectRatio="none"
          >
            <path
              d="M0 24H300M0 56H300M0 88H300M45 0V112M110 0V112M190 0V112M255 0V112"
              stroke="currentColor"
              strokeWidth="0.8"
              opacity="0.55"
            />
            <path
              d="M-10 92 Q 95 62, 150 56 T 310 18"
              fill="none"
              stroke="currentColor"
              strokeWidth="4"
              opacity="0.65"
            />
            <path
              d="M62 -6 Q 124 44, 150 56 T 232 120"
              fill="none"
              stroke="currentColor"
              strokeWidth="2.5"
              opacity="0.5"
            />
          </svg>
          <MapPin
            size={28}
            className="absolute top-1/2 left-1/2 -translate-x-1/2 -translate-y-full fill-accent text-sheet"
          />
        </div>
        <div className="px-4 py-2.5">
          <div className="text-[14px] font-medium">{title}</div>
          <div className="text-[12px] text-ink-3">{sub}</div>
        </div>
      </div>
    )
  }

  if (msg.type === 'contact') {
    const c = (extra.contact || {}) as {
      first_name?: string
      last_name?: string
      name?: string
      phone_number?: string
      phone?: string
    }
    const fullName = [c.first_name, c.last_name].filter(Boolean).join(' ') || c.name || 'Контакт'
    const phone = c.phone_number || c.phone || ''
    return (
      <div className={`flex w-[min(72vw,300px)] max-w-full items-center gap-3 px-4 py-3 ${bubble}`}>
        <span className="grid size-10 shrink-0 place-items-center rounded-full bg-sheet-2 text-ink-2">
          <User size={18} />
        </span>
        <div className="min-w-0">
          <div className="truncate text-[14px] font-medium">{fullName}</div>
          {phone && <div className="text-[12.5px] text-ink-3">{phone}</div>}
        </div>
      </div>
    )
  }

  return null
}

const AUTHOR_AVATAR_TONES = [
  'bg-accent-soft text-accent border-accent/20',
  'bg-src-whatsapp-soft text-src-whatsapp border-src-whatsapp/20',
  'bg-src-telegram-soft text-src-telegram border-src-telegram/20',
  'bg-src-viber-soft text-src-viber border-src-viber/20',
  'bg-src-ok-soft text-src-ok border-src-ok/20',
  'bg-src-discord-soft text-src-discord border-src-discord/20',
] as const

const AUTHOR_NAME_TONES = [
  'text-accent',
  'text-src-whatsapp',
  'text-src-telegram',
  'text-src-viber',
  'text-src-ok',
  'text-src-discord',
] as const

export function MessageView({
  msg,
  merged,
  chatTitle,
  isMine,
  sameSenderAsPrev,
  sameSenderAsNext,
  customPlatforms,
  highlightTerms,
  isJumpHighlighted,
  isCurrentFindMatch,
  onJumpToMsg,
  onToggleFavorite,
  onOpenLightbox,
}: {
  msg: ArchiveMessage
  merged?: boolean
  chatTitle?: string
  isMine?: boolean
  sameSenderAsPrev?: boolean
  sameSenderAsNext?: boolean
  customPlatforms?: PlatformMeta[]
  highlightTerms?: string[]
  isJumpHighlighted?: boolean
  isCurrentFindMatch?: boolean
  onJumpToMsg?: (msgId: number) => void
  onToggleFavorite?: (msgId: number, currentFav: boolean) => void
  onOpenLightbox?: (entry: LightboxEntry) => void
}) {
  const type = msg.type || 'text'

  if (type === 'system' || type === 'call') {
    const txt = msg.text || (type === 'call' ? 'Звонок' : 'Системное событие')
    return (
      <div
        data-msg-id={msg.id}
        className={`flex justify-center py-2 ${isJumpHighlighted ? 'msg-jump-highlight' : ''}`}
      >
        <span className="inline-flex items-center gap-1.5 rounded-full border border-rule bg-sheet/80 px-3 py-1 text-[12px] text-ink-3">
          {type === 'call' && <Phone size={12} />}
          <span>{txt}</span>
          <span>·</span>
          <span>{formatTimeHM(msg.timestamp_utc)}</span>
        </span>
      </div>
    )
  }

  if (type === 'deleted') {
    const authorPart = msg.author ? `${msg.author}: ` : ''
    const txt = msg.text || 'Сообщение удалено'
    return (
      <div
        data-msg-id={msg.id}
        className={`flex justify-center py-1.5 ${isJumpHighlighted ? 'msg-jump-highlight' : ''}`}
      >
        <span className="rounded-full border border-dashed border-rule-2 px-3 py-1 text-[12px] italic text-ink-3">
          {authorPart}
          {txt} · {formatTimeHM(msg.timestamp_utc)}
        </span>
      </div>
    )
  }

  const mine = isMine !== undefined ? isMine : isMessageFromMe(msg, null)
  const toneIdx = authorToneIndex(msg.author)
  const bubble = mine
    ? `rounded-2xl ${sameSenderAsNext ? 'rounded-br-[10px]' : 'rounded-br-[5px]'} ${
        sameSenderAsPrev ? 'rounded-tr-[10px]' : ''
      } border border-mine-rule bg-mine`
    : `rounded-2xl ${sameSenderAsNext ? 'rounded-bl-[10px]' : 'rounded-bl-[5px]'} ${
        sameSenderAsPrev ? 'rounded-tl-[10px]' : ''
      } border border-rule bg-sheet shadow-[0_1px_2px_rgba(20,20,30,0.04)]`
  const hasMedia = Array.isArray(msg.media) && msg.media.length > 0
  const pollObj =
    type === 'poll' && msg.extra?.poll && typeof msg.extra.poll === 'object'
      ? (msg.extra.poll as { question?: string })
      : null
  const hasSpecial = Boolean(pollObj) || type === 'location' || type === 'contact'
  const isFav = Boolean(msg.is_favorite)
  const fullTip = formatFullDateTime(msg.timestamp_utc) + (msg.source_tz ? ` (${msg.source_tz})` : '')

  // Avoid duplicating Telegram/WhatsApp parser poll summary ("Опрос: ..." / "POLL: ...") below the poll card
  const trimmedText = (msg.text || '').trim()
  const pollQuestion = (pollObj?.question || '').trim()
  const isRedundantPollText =
    Boolean(pollObj) &&
    !msg.reply_preview &&
    !msg.reply_to &&
    Boolean(trimmedText) &&
    (/^(опрос|poll)\s*:/i.test(trimmedText) ||
      (Boolean(pollQuestion) && trimmedText.toLowerCase() === pollQuestion.toLowerCase()) ||
      /(^|\n)\s*(OPTION|ВАРИАНТ)\s*:/i.test(trimmedText))
  const showTextBubble =
    (!isRedundantPollText && Boolean(msg.text)) ||
    Boolean(msg.reply_preview) ||
    Boolean(msg.reply_to) ||
    (!hasMedia && !hasSpecial)

  // Standalone visual print card when a photo/video is accompanied by caption text
  const singlePhotoWithCaption =
    hasMedia &&
    msg.media.length === 1 &&
    !msg.media[0].missing &&
    Boolean(msg.media[0].stored_relpath) &&
    msg.media[0].kind === 'photo' &&
    !hasSpecial &&
    !msg.reply_preview &&
    !msg.reply_to

  return (
    <div
      data-msg-id={msg.id}
      data-msg-side={mine ? 'mine' : 'peer'}
      className={`group relative flex w-full ${mine ? 'justify-end' : 'justify-start'} ${
        sameSenderAsPrev ? 'pt-0.5' : 'pt-2.5'
      } ${sameSenderAsNext ? 'pb-0.5' : 'pb-1.5'} ${isJumpHighlighted ? 'msg-jump-highlight' : ''}`}
    >
      <div
        className={`flex max-w-[min(92%,640px)] sm:max-w-[min(78%,640px)] items-end gap-2.5 ${
          mine ? 'flex-row-reverse' : 'flex-row'
        }`}
      >
        {/* Аватар собеседника слева (в конце серии сообщений одного автора) */}
        {!mine && (
          <div className="w-[30px] shrink-0 self-end pb-[22px]" aria-hidden="true">
            {!sameSenderAsNext && msg.author ? (
              <span
                title={msg.author}
                className={`grid size-[30px] place-items-center rounded-full border text-[11px] font-semibold tracking-tight select-none ${AUTHOR_AVATAR_TONES[toneIdx]}`}
              >
                {initialsForTitle(msg.author)}
              </span>
            ) : null}
          </div>
        )}

        <div className={`flex min-w-0 flex-col ${mine ? 'items-end' : 'items-start'}`}>
          {/* Имя отправителя над первым сообщением в серии (для входящих) */}
          {!mine && !sameSenderAsPrev && msg.author && (
            <div className={`mb-1 px-1 text-[12px] font-semibold leading-none ${AUTHOR_NAME_TONES[toneIdx]}`}>
              {msg.author}
            </div>
          )}

          {msg.forwarded_from && (
            <div className="mb-1 flex items-center gap-1.5 px-1 text-[12px] text-ink-3">
              <Forward size={12} /> Переслано от{' '}
              <span className="font-medium text-ink-2">{msg.forwarded_from}</span>
            </div>
          )}

          {/* Строка пузыря + кнопка закладки рядом с пузырём */}
          <div className={`flex max-w-full items-end gap-1.5 ${mine ? 'flex-row-reverse' : 'flex-row'}`}>
            {singlePhotoWithCaption ? (
              <figure
                className={`w-[min(72vw,380px)] max-w-full bg-sheet p-2 pb-3 shadow-print ${mine ? '' : 'rotate-[-0.4deg]'}`}
              >
                <img
                  src={encodeMediaUrl(msg.media[0].stored_relpath)}
                  alt={msg.media[0].filename || ''}
                  loading="lazy"
                  onClick={() =>
                    onOpenLightbox?.({
                      url: encodeMediaUrl(msg.media[0].stored_relpath),
                      kind: 'photo',
                      filename: msg.media[0].filename,
                      caption: msg.text || undefined,
                      author: msg.author,
                      chatTitle,
                      dateLabel: formatFullDateTime(msg.timestamp_utc),
                      msgId: msg.id,
                      isFavorite: isFav,
                    })
                  }
                  className="max-h-[340px] w-full cursor-pointer bg-sheet-2 object-cover"
                />
                {msg.text && (
                  <figcaption className="px-1.5 pt-2.5 font-serif text-[14.5px] leading-snug text-ink">
                    <FormattedText
                      text={msg.text}
                      entities={msg.entities}
                      highlightTerms={highlightTerms}
                      currentHighlight={isCurrentFindMatch}
                    />
                  </figcaption>
                )}
              </figure>
            ) : (
              <div className={`flex min-w-0 max-w-full flex-col gap-1.5 ${mine ? 'items-end' : 'items-start'}`}>
                {hasSpecial && <SpecialCardView msg={msg} mine={mine} />}

                {hasMedia && (
                  <div className={`flex max-w-full flex-col gap-1.5 ${mine ? 'items-end' : 'items-start'}`}>
                    {msg.media.map((item, i) => (
                      <MediaAttachmentView
                        key={`${msg.id}-m${i}`}
                        item={item}
                        msg={msg}
                        mine={mine}
                        chatTitle={chatTitle}
                        onOpenLightbox={onOpenLightbox}
                      />
                    ))}
                  </div>
                )}

                {showTextBubble && (
                  <div className={`w-fit max-w-full break-words px-3.5 py-2 text-[14.5px] leading-relaxed text-ink ${bubble}`}>
                    {msg.reply_preview ? (
                      <button
                        type="button"
                        onClick={() => onJumpToMsg?.(msg.reply_preview!.id)}
                        title="Перейти к исходному сообщению"
                        className="mb-1.5 flex w-full cursor-pointer gap-2 border-l-2 border-accent/60 pl-2 text-left text-[12.5px] text-ink-2 transition-colors hover:text-ink"
                      >
                        <CornerUpLeft size={12} className="mt-0.5 shrink-0" />
                        <span className="line-clamp-1">
                          <b className="font-medium">{msg.reply_preview.author || 'Сообщение'}:</b>{' '}
                          {msg.reply_preview.text || '[Медиа]'}
                        </span>
                      </button>
                    ) : msg.reply_to ? (
                      <div className="mb-1.5 flex items-center gap-1.5 border-l-2 border-rule-2 pl-2 text-[12px] text-ink-3">
                        <CornerUpLeft size={11} />
                        <span>Ответ на сообщение #{msg.reply_to}</span>
                      </div>
                    ) : null}

                    {msg.text ? (
                      <FormattedText
                        text={msg.text}
                        entities={msg.entities}
                        highlightTerms={highlightTerms}
                        currentHighlight={isCurrentFindMatch}
                      />
                    ) : !hasMedia && !hasSpecial ? (
                      <span className="text-[13px] italic text-ink-3">[Пустое сообщение]</span>
                    ) : null}
                  </div>
                )}
              </div>
            )}

            {/* Кнопка закладки рядом с пузырём (всегда видима для избранных, по наведению для остальных) */}
            {onToggleFavorite && (
              <button
                type="button"
                data-testid={`fav-btn-${msg.id}`}
                onClick={() => onToggleFavorite(msg.id, isFav)}
                aria-label={isFav ? 'Убрать из избранного' : 'Добавить в избранное'}
                title={isFav ? 'Убрать из избранного' : 'Добавить в избранное'}
                className={`mb-0.5 grid size-7 shrink-0 cursor-pointer place-items-center rounded-full bg-sheet shadow-[0_0_0_1px_var(--rule)] transition-opacity duration-150 focus-visible:opacity-100 ${
                  isFav
                    ? 'text-accent opacity-100'
                    : 'text-ink-3 opacity-0 group-hover:opacity-100 hover:text-accent'
                }`}
              >
                <Bookmark size={13} className={isFav ? 'fill-accent' : ''} />
              </button>
            )}
          </div>

          {/* Метаданные: время, изменено, источник, реакции */}
          <div
            className={`mt-1 flex flex-wrap items-center gap-2 px-1 text-[11.5px] text-ink-3 ${
              mine ? 'justify-end' : 'justify-start'
            }`}
            title={fullTip}
          >
            <span>{formatTimeHM(msg.timestamp_utc)}</span>
            {msg.edited && <span className="italic">изменено</span>}
            {merged && <SourceMark source={msg.source} customPlatforms={customPlatforms} className="opacity-85" />}
            {Array.isArray(msg.reactions) && msg.reactions.length > 0 && (
              <span className="inline-flex items-center gap-1 rounded-full bg-sheet-2 px-2 py-0.5 text-[12px] text-ink">
                {msg.reactions.map((r, i) => (
                  <span key={`${r.emoji}-${i}`} title={r.authors?.join(', ') || undefined}>
                    {r.emoji}
                    {r.count && r.count > 1 ? <span className="ml-0.5 text-[10.5px] text-ink-3">{r.count}</span> : null}
                  </span>
                ))}
              </span>
            )}
            {isFav && !onToggleFavorite && (
              <span className="inline-flex items-center text-accent" title="В избранном">
                <Bookmark size={12} className="fill-accent text-accent" />
              </span>
            )}
          </div>
        </div>
      </div>
    </div>
  )
}
