/**
 * Карточки «Итоги года»: рисуем прямо на canvas, поэтому предпросмотр и скачанный PNG
 * это одна и та же картинка. Модуль не знает о React и об API: на входе цифры и формат.
 */
import { formatNumber, MONTHS_RU_GEN, pluralRu } from '../utils'
import type { YearSummary } from './summary'

export const PROGRAM_NAME = 'Чат БК'
export const PROGRAM_ADDRESS = 'pxsys13.github.io/chat_backup'

export type CardKind = 'year' | 'rhythm' | 'people' | 'emoji'
export type CardFormat = 'story' | 'feed'
export type CardPalette = 'bordo' | 'porcelain' | 'graphite'

export const CARD_SIZES: Record<CardFormat, { width: number; height: number }> = {
  story: { width: 1080, height: 1920 },
  feed: { width: 1080, height: 1350 },
}

/** В сторис сверху и снизу лежат кнопки приложения, туда ничего важного не ставим. */
const SAFE: Record<CardFormat, { top: number; bottom: number }> = {
  story: { top: 250, bottom: 1660 },
  feed: { top: 84, bottom: 1270 },
}
const LEFT = 88
const WIDTH = 1080 - LEFT * 2
const RIGHT = LEFT + WIDTH

const SERIF = "'Card Serif', Georgia, 'Times New Roman', serif"
const SANS = "'Card Sans', system-ui, 'Segoe UI', sans-serif"
const EMOJI = "'Apple Color Emoji', 'Segoe UI Emoji', 'Noto Color Emoji', sans-serif"

interface Colors {
  bg: string
  ink: string
  ink2: string
  ink3: string
  rule: string
  bar: string
  barSoft: string
  peak: string
}

export const PALETTES: Record<CardPalette, Colors> = {
  bordo: {
    bg: '#66232f', ink: '#fcf5f0', ink2: '#efd9d6', ink3: '#d9b1b4', rule: '#8f4a56',
    bar: '#f0cfca', barSoft: '#a8646e', peak: '#fbe3a1',
  },
  porcelain: {
    bg: '#f7f7f5', ink: '#1b1b1f', ink2: '#4f5057', ink3: '#6b6c73', rule: '#d5d5d0',
    bar: '#7a2e3b', barSoft: '#d8bcc1', peak: '#1b1b1f',
  },
  graphite: {
    bg: '#151517', ink: '#e9e7e3', ink2: '#b3b1ac', ink3: '#94938e', rule: '#3a3a3f',
    bar: '#e29aa3', barSoft: '#59393f', peak: '#fbe3a1',
  },
}

const MONTHS_SHORT = ['янв', 'фев', 'мар', 'апр', 'май', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек']

const AFTER_HOUR = [
  'полуночи', 'часа ночи', 'двух ночи', 'трёх ночи', 'четырёх утра', 'пяти утра',
  'шести утра', 'семи утра', 'восьми утра', 'девяти утра', 'десяти утра', 'одиннадцати утра',
  'полудня', 'часа дня', 'двух дня', 'трёх дня', 'четырёх дня', 'пяти вечера',
  'шести вечера', 'семи вечера', 'восьми вечера', 'девяти вечера', 'десяти вечера', 'одиннадцати вечера',
]

const EVERY = ['', '', 'второе', 'третье', 'четвёртое', 'пятое', 'шестое', 'седьмое', 'восьмое', 'девятое', 'десятое']

const messagesWord = (n: number) => pluralRu(n, 'сообщение', 'сообщения', 'сообщений')

function dayMonth(iso: string): string {
  const [, month, day] = iso.split('-').map(Number)
  return `${day} ${MONTHS_RU_GEN[month - 1]}`
}

function indexOfMax(values: number[]): number {
  return values.reduce((best, value, i) => (value > values[best] ? i : best), 0)
}

function setFont(ctx: CanvasRenderingContext2D, size: number, weight = 400, family = SANS) {
  ctx.font = `${weight} ${size}px ${family}`
}

function write(
  ctx: CanvasRenderingContext2D,
  text: string,
  x: number,
  y: number,
  color: string,
  align: CanvasTextAlign = 'left',
) {
  ctx.fillStyle = color
  ctx.textAlign = align
  ctx.textBaseline = 'alphabetic'
  ctx.fillText(text, x, y)
}

/** Самый крупный кегль, при котором строка помещается в ширину. */
function fitSize(
  ctx: CanvasRenderingContext2D,
  text: string,
  width: number,
  max: number,
  weight: number,
  family: string,
): number {
  setFont(ctx, max, weight, family)
  const measured = ctx.measureText(text).width
  return measured <= width ? max : Math.floor((max * width) / measured)
}

function ellipsize(ctx: CanvasRenderingContext2D, text: string, width: number): string {
  if (ctx.measureText(text).width <= width) return text
  const symbols = Array.from(text)
  while (symbols.length > 1 && ctx.measureText(symbols.join('').trimEnd() + '…').width > width) symbols.pop()
  return symbols.join('').trimEnd() + '…'
}

/** Переносит по словам так, чтобы строки были близкой длины и последнее слово не висело одно. */
function balancedLines(ctx: CanvasRenderingContext2D, text: string, width: number): string[] {
  // Короткий предлог держим вместе со следующим словом, чтобы он не висел в конце строки.
  const words = text.replace(/(^| )([а-яё]{1,2}) /gi, '$1$2\u00a0').split(' ')
  const wrap = (limit: number) => {
    const lines: string[] = []
    let line = ''
    for (const word of words) {
      const next = line ? `${line} ${word}` : word
      if (line && ctx.measureText(next).width > limit) {
        lines.push(line)
        line = word
      } else line = next
    }
    return [...lines, line]
  }
  const best = wrap(width)
  for (let limit = width - 20; limit > width * 0.5; limit -= 20) {
    const lines = wrap(limit)
    if (lines.length > best.length) break
    if (lines.every((l) => ctx.measureText(l).width <= width)) best.splice(0, best.length, ...lines)
  }
  return best
}

function headline(ctx: CanvasRenderingContext2D, text: string, y: number, size: number, color: string): number {
  setFont(ctx, size, 500, SERIF)
  const lines = balancedLines(ctx, text, WIDTH)
  lines.forEach((line, i) => write(ctx, line, LEFT, y + i * size * 1.14, color))
  return y + (lines.length - 1) * size * 1.14
}

function bar(ctx: CanvasRenderingContext2D, x: number, y: number, w: number, h: number, color: string) {
  ctx.fillStyle = color
  ctx.beginPath()
  ctx.roundRect(x, y, w, h, Math.min(w, h) / 2)
  ctx.fill()
}

/** Ряд цифр с подписями над нижней строкой. */
function facts(ctx: CanvasRenderingContext2D, items: [string, string][], y: number, c: Colors) {
  if (items.length === 0) return
  const gap = 36
  const width = (WIDTH - gap * (items.length - 1)) / items.length
  const size = Math.min(...items.map(([value]) => fitSize(ctx, value, width, 62, 500, SERIF)))
  items.forEach(([value, label], i) => {
    const x = LEFT + i * (width + gap)
    setFont(ctx, size, 500, SERIF)
    write(ctx, value, x, y - 84, c.ink)
    setFont(ctx, 28)
    balancedLines(ctx, label, width).slice(0, 2).forEach((line, n) => write(ctx, line, x, y - 38 + n * 36, c.ink2))
  })
}

interface CardContext {
  ctx: CanvasRenderingContext2D
  s: YearSummary
  c: Colors
  format: CardFormat
  /** Первая строка содержимого под шапкой и последняя над адресом программы. */
  top: number
  bottom: number
}

function drawYear({ ctx, s, c, format, top, bottom }: CardContext) {
  const value = formatNumber(s.total)
  const size = fitSize(ctx, value, WIDTH, format === 'story' ? 250 : 216, 600, SERIF)
  setFont(ctx, size, 600, SERIF)
  const numberY = top + size * 0.86
  write(ctx, value, LEFT - size * 0.03, numberY, c.ink)
  setFont(ctx, 52, 400, SERIF)
  write(ctx, `${messagesWord(s.total)} за ${s.year} год`, LEFT, numberY + 78, c.ink2)

  // Каждый месяц похож на волну голосового сообщения: столбик на каждый день.
  const waveTop = numberY + (format === 'story' ? 150 : 124)
  const waveBottom = bottom - 190
  const row = (waveBottom - waveTop) / 12
  const x0 = LEFT + 82
  const step = (RIGHT - x0) / 31
  const thick = step * 0.46
  const max = Math.max(1, ...s.days)
  // Один праздничный день не должен превращать остальной год в ровную линию.
  const active = s.days.filter((count) => count > 0).sort((a, b) => a - b)
  const loud = Math.max(1, active[Math.floor(active.length * 0.96)] || 1)
  const now = new Date()
  const today = Date.UTC(now.getFullYear(), now.getMonth(), now.getDate())
  let index = 0
  for (let month = 0; month < 12; month++) {
    const y = waveTop + row * (month + 0.5)
    setFont(ctx, 28)
    write(ctx, MONTHS_SHORT[month], LEFT, y + 9, c.ink3)
    const length = new Date(Date.UTC(s.year, month + 1, 0)).getUTCDate()
    for (let day = 1; day <= length; day++, index++) {
      if (Date.UTC(s.year, month, day) > today) continue
      const count = s.days[index] || 0
      const x = x0 + (day - 1) * step + (step - thick) / 2
      if (count === 0) {
        bar(ctx, x + thick / 2 - 3, y - 3, 6, 6, c.rule)
        continue
      }
      const height = thick + (row * 0.94 - thick) * Math.min(1, count / loud) ** 1.25
      bar(ctx, x, y - height / 2, thick, height, count === max ? c.peak : c.bar)
    }
  }

  const items: [string, string][] = [
    [formatNumber(s.active_days), `${pluralRu(s.active_days, 'день', 'дня', 'дней')} с перепиской`],
  ]
  if (s.book_pages >= 20) {
    items.push([formatNumber(s.book_pages), `${pluralRu(s.book_pages, 'страница', 'страницы', 'страниц')}, если издать книгой`])
  }
  const growth = s.previous_total >= 100 ? Math.round((s.total / s.previous_total - 1) * 100) : 0
  const almostOver = now >= new Date(s.year, 11, 1)
  if (almostOver && Math.abs(growth) >= 5 && growth < 1000) {
    items.push([`${growth > 0 ? '+' : '−'}${Math.abs(growth)}%`, `к ${s.year - 1} году`])
  }
  facts(ctx, items, bottom, c)
}

function drawRhythm({ ctx, s, c, format, top, bottom }: CardContext) {
  const peak = indexOfMax(s.hours)
  const size = format === 'story' ? 92 : 80
  const after = headline(ctx, `Чаще всего мы пишем после ${AFTER_HOUR[peak]}`, top + size * 0.86, size, c.ink)

  // Сутки как одно большое голосовое сообщение: столбик на каждый час.
  const areaTop = after + (format === 'story' ? 90 : 60)
  const areaBottom = bottom - (format === 'story' ? 290 : 270)
  const middle = (areaTop + areaBottom) / 2
  const max = Math.max(1, ...s.hours)
  const step = WIDTH / 24
  const thick = step * 0.56
  s.hours.forEach((count, hour) => {
    const x = LEFT + hour * step + (step - thick) / 2
    const height = thick + (areaBottom - areaTop - thick) * (count / max)
    bar(ctx, x, middle - height / 2, thick, height, hour === peak ? c.peak : c.bar)
  })
  setFont(ctx, 28)
  for (const [hour, label] of [[0, 'ночь'], [6, 'утро'], [12, 'день'], [18, 'вечер']] as const) {
    write(ctx, label, LEFT + hour * step + (step - thick) / 2, areaBottom + 62, c.ink3)
  }

  const items: [string, string][] = []
  if (s.peak_day) {
    items.push([dayMonth(s.peak_day.date), `самый шумный день, ${formatNumber(s.peak_day.messages)} ${messagesWord(s.peak_day.messages)}`])
  }
  if (s.streak && s.streak.days >= 3) {
    items.push([
      `${formatNumber(s.streak.days)} ${pluralRu(s.streak.days, 'день', 'дня', 'дней')}`,
      'подряд без единого пропуска',
    ])
  }
  facts(ctx, items, bottom, c)
}

export function peopleHeadline(s: YearSummary): string {
  const share = s.people[0]?.share || 0
  if (share >= 0.95) return 'Почти все сообщения в одной переписке'
  if (share > 0.55) return 'Больше половины сообщений в одной переписке'
  if (share >= 0.45) return 'Половина сообщений в одной переписке'
  const every = Math.round(1 / Math.max(share, 0.01))
  if (every <= 10) return `Каждое ${EVERY[every]} сообщение в одной переписке`
  return 'Писали всем понемногу'
}

function drawPeople({ ctx, s, c, format, top, bottom }: CardContext) {
  const size = format === 'story' ? 92 : 80
  const after = headline(ctx, peopleHeadline(s), top + size * 0.86, size, c.ink)
  const areaTop = after + 80
  const areaBottom = bottom - 200
  const row = Math.min(190, (areaBottom - areaTop) / s.people.length)
  const offset = (areaBottom - areaTop - row * s.people.length) / 2
  const max = Math.max(1, s.people[0]?.messages || 1)
  s.people.forEach((person, i) => {
    const y = areaTop + offset + row * i + row * 0.42
    setFont(ctx, 40, 500)
    const count = formatNumber(person.messages)
    const countWidth = ctx.measureText(count).width
    write(ctx, count, RIGHT, y, i === 0 ? c.ink : c.ink2, 'right')
    setFont(ctx, 40, i === 0 ? 600 : 400)
    const kind = person.is_group ? 'Группа' : 'Личный чат'
    const label = person.name || (s.names_included ? kind : `${i + 1}. ${kind}`)
    write(ctx, ellipsize(ctx, label, WIDTH - countWidth - 40), LEFT, y, c.ink)
    bar(ctx, LEFT, y + 26, WIDTH, 18, c.barSoft)
    bar(ctx, LEFT, y + 26, Math.max(18, WIDTH * (person.messages / max)), 18, i === 0 ? c.peak : c.bar)
  })
  const share = Math.round(s.people.reduce((sum, p) => sum + p.share, 0) * 100)
  const items: [string, string][] = [
    [formatNumber(s.chats), `${pluralRu(s.chats, 'переписка', 'переписки', 'переписок')} за год`],
  ]
  if (s.chats > s.people.length) items.push([`${share}%`, 'сообщений в этой пятёрке'])
  facts(ctx, items, bottom, c)
}

const MEDIA_FACTS: [string[], (n: number) => string][] = [
  [['photo'], () => 'фото'],
  [['voice'], (n) => pluralRu(n, 'голосовое', 'голосовых', 'голосовых')],
  [['video', 'round_video'], () => 'видео'],
  [['sticker'], (n) => pluralRu(n, 'стикер', 'стикера', 'стикеров')],
]

function mediaFacts(s: YearSummary): [string, string][] {
  return MEDIA_FACTS.map(([kinds, label]): [number, string] => {
    const count = kinds.reduce((sum, kind) => sum + (s.media[kind] || 0), 0)
    return [count, label(count)]
  })
    .filter(([count]) => count > 0)
    .slice(0, 3)
    .map(([count, label]) => [formatNumber(count), label])
}

function drawEmoji({ ctx, s, c, format, top, bottom }: CardContext) {
  const size = format === 'story' ? 92 : 80
  const [first, ...rest] = s.emoji
  const after = headline(ctx, 'Смайлик года', top + size * 0.86, size, c.ink)
  const areaTop = after + 40
  const areaBottom = bottom - 200
  const restHeight = rest.length ? 190 : 0
  const big = Math.min(440, (areaBottom - areaTop - restHeight) * 0.66)
  const block = big + 120 + restHeight
  let y = areaTop + (areaBottom - areaTop - block) / 2

  setFont(ctx, big, 400, EMOJI)
  ctx.textBaseline = 'middle'
  ctx.textAlign = 'center'
  ctx.fillStyle = c.ink
  ctx.fillText(first.emoji, 540, y + big / 2)
  y += big + 84
  setFont(ctx, 52, 500, SERIF)
  write(ctx, `${formatNumber(first.count)} ${pluralRu(first.count, 'раз', 'раза', 'раз')}`, 540, y, c.ink, 'center')
  y += 60

  rest.forEach((item, i) => {
    const x = 540 + (i - (rest.length - 1) / 2) * 200
    setFont(ctx, 92, 400, EMOJI)
    ctx.textBaseline = 'middle'
    ctx.textAlign = 'center'
    ctx.fillStyle = c.ink
    ctx.fillText(item.emoji, x, y + 60)
    setFont(ctx, 32, 500)
    write(ctx, formatNumber(item.count), x, y + 156, c.ink2, 'center')
  })
  facts(ctx, mediaFacts(s), bottom, c)
}

/** Карточки, для которых в этом году хватает данных. */
export function availableCards(s: YearSummary): CardKind[] {
  const kinds: CardKind[] = ['year', 'rhythm']
  if (s.people.length >= 2) kinds.push('people')
  if (s.emoji.length > 0 && s.emoji[0].count >= 3) kinds.push('emoji')
  return kinds
}

export const CARD_TITLES: Record<CardKind, string> = {
  year: 'Весь год',
  rhythm: 'Когда пишем',
  people: 'С кем пишем',
  emoji: 'Смайлик года',
}

/** То же самое словами, для программ чтения с экрана. */
export function describeCard(kind: CardKind, s: YearSummary): string {
  switch (kind) {
    case 'year':
      return `${formatNumber(s.total)} ${messagesWord(s.total)} за ${s.year} год, дней с перепиской: ${s.active_days}`
    case 'rhythm':
      return `Чаще всего мы пишем после ${AFTER_HOUR[indexOfMax(s.hours)]}${s.peak_day ? `, самый шумный день ${dayMonth(s.peak_day.date)}` : ''}`
    case 'people':
      return `${peopleHeadline(s)}. ${s.people.map((p, i) => `${p.name || i + 1}: ${formatNumber(p.messages)}`).join(', ')}`
    case 'emoji':
      return `Смайлик года ${s.emoji[0].emoji}, ${formatNumber(s.emoji[0].count)} ${pluralRu(s.emoji[0].count, 'раз', 'раза', 'раз')}`
  }
}

/** Шрифты нужны до рисования: canvas сам их не дожидается. */
export async function loadCardFonts(): Promise<void> {
  const sample = 'Год 2026 abc ңөү'
  await Promise.all(
    ['400', '500', '600'].flatMap((weight) => [
      document.fonts.load(`${weight} 40px 'Card Serif'`, sample),
      document.fonts.load(`${weight} 40px 'Card Sans'`, sample),
    ]),
  )
}

export function drawCard(
  canvas: HTMLCanvasElement,
  kind: CardKind,
  s: YearSummary,
  format: CardFormat,
  palette: CardPalette,
): void {
  const { width, height } = CARD_SIZES[format]
  canvas.width = width
  canvas.height = height
  const ctx = canvas.getContext('2d')
  if (!ctx) throw new Error('Браузер не дал нарисовать карточку')
  const c = PALETTES[palette]
  const safe = SAFE[format]
  ctx.fillStyle = c.bg
  ctx.fillRect(0, 0, width, height)

  setFont(ctx, 30, 500)
  write(ctx, 'Год в переписках', LEFT, safe.top + 24, c.ink2)
  write(ctx, String(s.year), RIGHT, safe.top + 24, c.ink2, 'right')

  setFont(ctx, 30, 600)
  write(ctx, PROGRAM_NAME, LEFT, safe.bottom, c.ink)
  setFont(ctx, 28)
  write(ctx, PROGRAM_ADDRESS, RIGHT, safe.bottom, c.ink3, 'right')

  const draw = { year: drawYear, rhythm: drawRhythm, people: drawPeople, emoji: drawEmoji }[kind]
  draw({ ctx, s, c, format, top: safe.top + (format === 'story' ? 110 : 90), bottom: safe.bottom - 84 })
}
