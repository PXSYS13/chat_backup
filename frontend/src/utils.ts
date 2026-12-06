import type { ArchiveMessage, AuthorInfo, ChatSummary, DroppedFileEntry, SourceKind } from './types'
import { getPlatformSourcesFromChat, normalizePlatformSlug } from './platforms'

export const MONTHS_RU_NOM = [
  'Январь',
  'Февраль',
  'Март',
  'Апрель',
  'Май',
  'Июнь',
  'Июль',
  'Август',
  'Сентябрь',
  'Октябрь',
  'Ноябрь',
  'Декабрь',
]

export const MONTHS_RU_GEN = [
  'января',
  'февраля',
  'марта',
  'апреля',
  'мая',
  'июня',
  'июля',
  'августа',
  'сентября',
  'октября',
  'ноября',
  'декабря',
]

export const MONTHS_RU_SHORT = [
  'янв',
  'фев',
  'мар',
  'апр',
  'май',
  'июн',
  'июл',
  'авг',
  'сен',
  'окт',
  'ноя',
  'дек',
]

export function formatNumber(n: number | null | undefined): string {
  return Number(n || 0).toLocaleString('ru-RU')
}

export function pluralRu(n: number, one: string, few: string, many: string): string {
  const abs = Math.abs(Math.trunc(n))
  const mod100 = abs % 100
  const mod10 = abs % 10
  if (mod100 >= 11 && mod100 <= 19) return many
  if (mod10 === 1) return one
  if (mod10 >= 2 && mod10 <= 4) return few
  return many
}

export function formatMessagesCount(n: number): string {
  return `${formatNumber(n)} ${pluralRu(n, 'сообщение', 'сообщения', 'сообщений')}`
}

export function formatChatsCount(n: number): string {
  return `${formatNumber(n)} ${pluralRu(n, 'переписка', 'переписки', 'переписок')}`
}

export function formatBytes(bytes: number | null | undefined): string {
  const b = Number(bytes || 0)
  if (!Number.isFinite(b) || b <= 0) return '0 Б'
  if (b < 1024) return `${b} Б`
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1).replace('.', ',')} КБ`
  if (b < 1024 * 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(1).replace('.', ',')} МБ`
  return `${(b / (1024 * 1024 * 1024)).toFixed(1).replace('.', ',')} ГБ`
}

export function formatDuration(sec: number | null | undefined): string {
  if (sec == null || !Number.isFinite(Number(sec))) return ''
  const total = Math.max(0, Math.round(Number(sec)))
  const m = Math.floor(total / 60)
  const s = total % 60
  return `${m}:${String(s).padStart(2, '0')}`
}

export function formatCountdownMMSS(seconds: number): string {
  const total = Math.max(0, Math.floor(Number(seconds || 0)))
  const m = Math.floor(total / 60)
  const s = total % 60
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
}

export function dateKey(tsUtc: number): string {
  const d = new Date(Number(tsUtc || 0) * 1000)
  return `${d.getFullYear()}-${d.getMonth() + 1}-${d.getDate()}`
}

export function formatDateSeparator(tsUtc: number): string {
  const d = new Date(Number(tsUtc || 0) * 1000)
  const now = new Date()
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate())
  const target = new Date(d.getFullYear(), d.getMonth(), d.getDate())
  const diffDays = Math.round((today.getTime() - target.getTime()) / 86400000)
  if (diffDays === 0) return 'Сегодня'
  if (diffDays === 1) return 'Вчера'
  return `${d.getDate()} ${MONTHS_RU_GEN[d.getMonth()]} ${d.getFullYear()}`
}

export function formatDayMonth(tsUtc: number): string {
  const d = new Date(Number(tsUtc || 0) * 1000)
  return `${d.getDate()} ${MONTHS_RU_GEN[d.getMonth()]}`
}

export function formatYear(tsUtc: number): string {
  const d = new Date(Number(tsUtc || 0) * 1000)
  return String(d.getFullYear())
}

export function formatTimeHM(tsUtc: number): string {
  const d = new Date(Number(tsUtc || 0) * 1000)
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

export function formatFullDateTime(tsUtc: number): string {
  const d = new Date(Number(tsUtc || 0) * 1000)
  return `${d.getDate()} ${MONTHS_RU_GEN[d.getMonth()]} ${d.getFullYear()}, ${formatTimeHM(tsUtc)}`
}

export function formatIsoDateTime(iso: string | null | undefined): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return String(iso).slice(0, 16).replace('T', ' ')
  return `${d.getDate()} ${MONTHS_RU_GEN[d.getMonth()]} ${d.getFullYear()}, ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

export function formatShortDate(tsUtc: number | null | undefined): string {
  if (!tsUtc) return ''
  const d = new Date(Number(tsUtc) * 1000)
  const now = new Date()
  if (
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate()
  ) {
    return formatTimeHM(tsUtc)
  }
  if (d.getFullYear() === now.getFullYear()) {
    return `${d.getDate()} ${MONTHS_RU_SHORT[d.getMonth()]}`
  }
  return `${d.getDate()} ${MONTHS_RU_SHORT[d.getMonth()]} ${d.getFullYear()}`
}

export function formatYmdShort(ymd: string | null | undefined): string {
  if (!ymd) return '—'
  const parts = String(ymd).slice(0, 10).split('-')
  if (parts.length !== 3) return ymd
  const y = Number(parts[0])
  const m = Number(parts[1]) - 1
  const d = Number(parts[2])
  if (!Number.isFinite(y) || m < 0 || m > 11 || !Number.isFinite(d)) return ymd
  return `${d} ${MONTHS_RU_SHORT[m]} ${y}`
}

export function formatMonthYear(tsUtc: number): string {
  const d = new Date(Number(tsUtc || 0) * 1000)
  return `${MONTHS_RU_NOM[d.getMonth()]} ${d.getFullYear()}`
}

export function initialsForTitle(title: string): string {
  const clean = String(title || '?').trim()
  if (!clean) return '?'
  const words = clean.match(/[\p{L}\p{N}]+/gu)
  if (words && words.length >= 2) {
    const a = Array.from(words[0])[0] || ''
    const b = Array.from(words[1])[0] || ''
    return (a + b).toUpperCase()
  }
  if (words && words.length === 1) {
    return Array.from(words[0]).slice(0, 2).join('').toUpperCase()
  }
  return Array.from(clean).slice(0, 2).join('').toUpperCase()
}

export function formatSpanYears(
  firstTs: number | null | undefined,
  lastTs: number | null | undefined,
): string {
  if (!firstTs && !lastTs) return ''
  if (!firstTs && lastTs) return `до ${formatShortDate(lastTs)}`
  const y1 = new Date(Number(firstTs) * 1000).getFullYear()
  if (!lastTs) return String(y1)
  const y2 = new Date(Number(lastTs) * 1000).getFullYear()
  if (!Number.isFinite(y1) || !Number.isFinite(y2)) return ''
  return y1 === y2 ? String(y1) : `${y1} — ${y2}`
}

export function sourceKindFromChat(
  chat: Pick<ChatSummary, 'kind' | 'sources'> & { source?: string | null },
): SourceKind {
  const sources = getPlatformSourcesFromChat(chat)
  if (chat.kind === 'group' || sources.length > 1) return 'merged'
  return sources[0] || 'generic'
}

export function normalizeSource(src: string | null | undefined): SourceKind {
  return normalizePlatformSlug(src)
}

export function encodeMediaUrl(storedRelpath: string | null | undefined): string {
  if (!storedRelpath) return ''
  const parts = String(storedRelpath)
    .replace(/\\/g, '/')
    .split('/')
    .filter(Boolean)
    .map((p) => encodeURIComponent(p))
  return '/media/' + parts.join('/')
}

export function normalizeRu(str: string | null | undefined): string {
  return String(str || '')
    .toLowerCase()
    .replace(/ё/g, 'е')
    .trim()
}

export function safeHref(url: unknown): string | null {
  const u = String(url || '').trim()
  if (!u) return null
  if (/^(https?:\/\/|mailto:|tel:)/i.test(u)) return u
  if (/^www\./i.test(u)) return 'https://' + u
  return null
}

export function shortenPath(fullPath: string | null | undefined): string {
  if (!fullPath) return ''
  const norm = String(fullPath).trim()
  if (norm.length <= 28) return norm
  const sep = norm.includes('\\') ? '\\' : '/'
  const parts = norm.split(/[\\/]/).filter(Boolean)
  if (parts.length <= 2) return norm
  return `…${sep}${parts.slice(-2).join(sep)}`
}

export const ME_AUTHOR_STORAGE_KEY = 'chatbk_me_author_v1'
export const GLOBAL_ME_AUTHOR_STORAGE_KEY = 'chatbk_global_me_author_v1'
export const ME_NONE_SENTINEL = '__none__'

const SELF_AUTHOR_NAMES = new Set([
  'я',
  'вы',
  'me',
  'you',
  'self',
  'saved messages',
  'избранное',
])

const CHAT_TITLE_PREFIX_RE =
  /^(?:чат\s+whatsapp\s+с|whatsapp\s+chat\s+with|переписка\s+с|диалог\s+с|чат\s+с|chat\s+with|direct\s+message\s+with|dm\s+with)\s+/i

const CHAT_TITLE_PLATFORM_SUFFIX_RE =
  /\s*\((?:whatsapp|telegram|vk|вконтакте|discord|instagram|facebook|messenger|viber|signal|twitter|x|slack|ok|одноклассники)\)\s*$/i

export function isSelfAuthor(author: string | null | undefined): boolean {
  const a = normalizeRu(author)
  return SELF_AUTHOR_NAMES.has(a)
}

/** Нормализует имя участника или название чата для сопоставления в диалогах 1-на-1. */
export function normalizeIdentityName(raw: string | null | undefined): string {
  let s = String(raw || '').trim()
  if (!s) return ''
  s = s.replace(CHAT_TITLE_PREFIX_RE, '').replace(CHAT_TITLE_PLATFORM_SUFFIX_RE, '')
  s = s
    .toLowerCase()
    .replace(/ё/g, 'е')
    .replace(/[^\p{L}\p{N}\s]+/gu, ' ')
    .replace(/\s+/g, ' ')
    .trim()
  return s
}

/** Проверяет, соответствует ли имя участника названию личного чата (например, «Дили» <-> «Чат WhatsApp с Дили ❤️»). */
export function authorMatchesChatTitle(
  author: string | null | undefined,
  chatTitle: string | null | undefined,
): boolean {
  const na = normalizeIdentityName(author)
  const nt = normalizeIdentityName(chatTitle)
  if (!na || !nt) return false
  if (na === nt) return true
  const shorter = na.length <= nt.length ? na : nt
  if (shorter.length >= 2 && (nt.includes(na) || na.includes(nt))) {
    return true
  }
  const aFirst = na.split(' ')[0] || ''
  const tFirst = nt.split(' ')[0] || ''
  if (aFirst.length >= 2 && aFirst === tFirst) {
    return true
  }
  return false
}

export function hasExplicitFromMeMeta(
  msg: Pick<ArchiveMessage, 'extra'> | null | undefined,
): boolean {
  const extra = msg?.extra
  if (!extra || typeof extra !== 'object') return false
  if (extra.is_from_me === true || extra.from_me === true || extra.outgoing === true || extra.out === true) {
    return true
  }
  if (typeof extra.sender_role === 'string') {
    const role = extra.sender_role.trim().toLowerCase()
    if (role === 'me' || role === 'self' || role === 'outgoing' || role === 'owner') {
      return true
    }
  }
  return false
}

export interface ResolveMeAuthorInput {
  chatId?: string | null
  chatTitle?: string | null
  authors?: Array<string | Pick<AuthorInfo, 'author' | 'canonical_author' | 'count'>>
  messages?: Array<Pick<ArchiveMessage, 'author' | 'type' | 'extra'>>
  metaMeAuthor?: string | null
  explicitOverride?: string | null
  globalMeAuthor?: string | null
}

/**
 * Определяет, какой участник переписки является «мной» (сообщения справа).
 * Приоритеты:
 * 1) Ручной выбор пользователя для этого чата (`explicitOverride`, включая `'__none__'` = «Все слева»);
 * 2) Явная метаинформация парсера (`extra.is_from_me` / `from_me` / `outgoing` / `sender_role === 'me'`);
 * 3) Стандартные системные имена («Я», «Вы», «Me», «You»);
 * 4) Автоопределение диалога 1-на-1 по совпадению имени собеседника с `chatTitle` (например «Дили» -> «Big boss» справа);
 * 5) Глобально запомненное пользователем имя «Это я» (если оно есть среди участников этого чата);
 * 6) Иначе `null` (оставляем выбор пользователю в 1 клик через заголовок чата).
 */
export function resolveMeAuthor({
  chatTitle,
  authors = [],
  messages = [],
  metaMeAuthor,
  explicitOverride,
  globalMeAuthor,
}: ResolveMeAuthorInput): string | null {
  // 1. Персональный выбор пользователя для этого чата
  if (explicitOverride === ME_NONE_SENTINEL) {
    return ME_NONE_SENTINEL
  }
  if (explicitOverride && explicitOverride.trim()) {
    return explicitOverride.trim()
  }

  // Собираем участников с весом по числу сообщений (упорядочиваем по убыванию)
  const authorWeights = new Map<string, { label: string; count: number }>()
  const addAuthor = (rawName: string | null | undefined, weight: number) => {
    const label = String(rawName || '').trim()
    if (!label) return
    const key = normalizeRu(label)
    const prev = authorWeights.get(key)
    if (prev) {
      prev.count += weight
    } else {
      authorWeights.set(key, { label, count: weight })
    }
  }

  for (const a of authors) {
    if (typeof a === 'string') {
      addAuthor(a, 1)
    } else if (a) {
      addAuthor(a.canonical_author || a.author, Math.max(1, Number(a.count || 1)))
    }
  }

  const metaMeCounts = new Map<string, { label: string; count: number }>()
  for (const m of messages) {
    const t = m.type || 'text'
    if (t === 'system' || t === 'call') continue
    const label = String(m.author || '').trim()
    if (label && authorWeights.size === 0) {
      addAuthor(label, 1)
    } else if (label && !authorWeights.has(normalizeRu(label))) {
      addAuthor(label, 1)
    }
    if (label && hasExplicitFromMeMeta(m)) {
      const k = normalizeRu(label)
      const prev = metaMeCounts.get(k)
      if (prev) prev.count += 1
      else metaMeCounts.set(k, { label, count: 1 })
    }
  }

  // 2. Явная метаинформация парсера (is_from_me / outgoing)
  if (metaMeCounts.size > 0) {
    const best = Array.from(metaMeCounts.values()).sort((a, b) => b.count - a.count)[0]
    if (best?.label) return best.label
  }
  if (metaMeAuthor && metaMeAuthor.trim()) {
    return metaMeAuthor.trim()
  }

  const ranked = Array.from(authorWeights.values()).sort((a, b) => b.count - a.count)

  // 3. Стандартные имена «Я» / «Вы» / «Me» / «You»
  for (const entry of ranked) {
    if (isSelfAuthor(entry.label)) {
      return entry.label
    }
  }

  // 4. Диалог 1-на-1: сопоставление участников с названием переписки
  if (ranked.length >= 2 && chatTitle && chatTitle.trim()) {
    const totalWeight = ranked.reduce((acc, r) => acc + r.count, 0)
    const topTwoWeight = ranked[0].count + ranked[1].count
    const isDominantPair = ranked.length === 2 || (totalWeight > 0 && topTwoWeight / totalWeight >= 0.9)
    if (isDominantPair) {
      const pair = [ranked[0].label, ranked[1].label]
      const m0 = authorMatchesChatTitle(pair[0], chatTitle)
      const m1 = authorMatchesChatTitle(pair[1], chatTitle)
      if (m0 && !m1) return pair[1]
      if (m1 && !m0) return pair[0]
    }
  }

  // 5. Глобально запомненное имя «Это я»
  if (globalMeAuthor && globalMeAuthor.trim()) {
    const targetNorm = normalizeIdentityName(globalMeAuthor)
    const exactKey = normalizeRu(globalMeAuthor)
    for (const entry of ranked) {
      if (
        normalizeRu(entry.label) === exactKey ||
        (targetNorm.length >= 2 && normalizeIdentityName(entry.label) === targetNorm)
      ) {
        return entry.label
      }
    }
  }

  return null
}

/** Определяет, относится ли конкретное сообщение к правой стороне («Мои сообщения»). */
export function isMessageFromMe(
  msg: Pick<ArchiveMessage, 'author' | 'extra'>,
  resolvedMeAuthor?: string | null,
): boolean {
  if (resolvedMeAuthor === ME_NONE_SENTINEL) {
    return false
  }
  if (resolvedMeAuthor && resolvedMeAuthor.trim()) {
    const msgAuthor = normalizeRu(msg.author)
    if (msgAuthor) {
      return msgAuthor === normalizeRu(resolvedMeAuthor)
    }
    return hasExplicitFromMeMeta(msg)
  }
  return hasExplicitFromMeMeta(msg) || isSelfAuthor(msg.author)
}

/** Детерминированный индекс палитры участника (0..5) для стабильной окраски аватаров и имён. */
export function authorToneIndex(author: string | null | undefined): number {
  const s = normalizeRu(author) || '?'
  let h = 0
  for (let i = 0; i < s.length; i++) {
    h = ((h << 5) - h + s.charCodeAt(i)) | 0
  }
  return Math.abs(h) % 6
}

export function loadMeAuthorOverrides(): Record<string, string> {
  try {
    const raw = localStorage.getItem(ME_AUTHOR_STORAGE_KEY)
    if (!raw) return {}
    const parsed = JSON.parse(raw)
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      return parsed as Record<string, string>
    }
  } catch {
    // ignore storage errors
  }
  return {}
}

export function saveMeAuthorOverride(targetId: string, value: string | null): Record<string, string> {
  const map = loadMeAuthorOverrides()
  if (value == null || value === '') {
    delete map[targetId]
  } else {
    map[targetId] = value
  }
  try {
    localStorage.setItem(ME_AUTHOR_STORAGE_KEY, JSON.stringify(map))
  } catch {
    // ignore storage errors
  }
  return map
}

export function loadGlobalMeAuthor(): string | null {
  try {
    const raw = localStorage.getItem(GLOBAL_ME_AUTHOR_STORAGE_KEY)
    return raw && raw.trim() ? raw.trim() : null
  } catch {
    return null
  }
}

export function saveGlobalMeAuthor(authorName: string | null): void {
  try {
    if (!authorName || !authorName.trim() || authorName === ME_NONE_SENTINEL) {
      localStorage.removeItem(GLOBAL_ME_AUTHOR_STORAGE_KEY)
    } else {
      localStorage.setItem(GLOBAL_ME_AUTHOR_STORAGE_KEY, authorName.trim())
    }
  } catch {
    // ignore storage errors
  }
}

/** Recursively collect files & directories from a drag-and-drop DataTransfer. */
export async function collectDroppedEntries(dataTransfer: DataTransfer): Promise<DroppedFileEntry[]> {
  const results: DroppedFileEntry[] = []
  const items = Array.from(dataTransfer.items || [])

  interface FsEntryLike {
    isFile: boolean
    isDirectory: boolean
    name: string
    file?: (cb: (f: File) => void, err?: (e: unknown) => void) => void
    createReader?: () => { readEntries: (cb: (e: FsEntryLike[]) => void, err?: (e: unknown) => void) => void }
  }

  async function readDirectoryAll(dirEntry: FsEntryLike, prefix: string): Promise<void> {
    if (!dirEntry.createReader) return
    const reader = dirEntry.createReader()
    while (true) {
      const batch = await new Promise<FsEntryLike[]>((resolve, reject) =>
        reader.readEntries(resolve, reject),
      )
      if (!batch || batch.length === 0) break
      for (const entry of batch) {
        await walkEntry(entry, prefix ? `${prefix}/${dirEntry.name}` : dirEntry.name)
      }
    }
  }

  async function walkEntry(entry: FsEntryLike, prefix: string): Promise<void> {
    if (entry.isFile && entry.file) {
      const file = await new Promise<File>((resolve, reject) => entry.file!(resolve, reject))
      const relPath = prefix ? `${prefix}/${entry.name}` : entry.name
      results.push({ file, relPath })
    } else if (entry.isDirectory) {
      await readDirectoryAll(entry, prefix)
    }
  }

  const entries: FsEntryLike[] = []
  for (const item of items) {
    const withEntry = item as DataTransferItem & { webkitGetAsEntry?: () => FsEntryLike | null }
    if (typeof withEntry.webkitGetAsEntry === 'function') {
      const ent = withEntry.webkitGetAsEntry()
      if (ent) entries.push(ent)
    }
  }

  if (entries.length > 0) {
    for (const entry of entries) {
      await walkEntry(entry, '')
    }
    return results
  }

  for (const file of Array.from(dataTransfer.files || [])) {
    const rel = (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name
    results.push({ file, relPath: rel })
  }
  return results
}

/** Parse Russian dd.mm.yyyy or yyyy-mm-dd date input into YYYY-MM-DD, or null. */
export function parseRuDateInput(raw: string): string | null {
  const s = raw.trim()
  if (!s) return null
  const isoMatch = /^(\d{4})-(\d{1,2})-(\d{1,2})$/.exec(s)
  if (isoMatch) {
    const y = Number(isoMatch[1])
    const m = Number(isoMatch[2])
    const d = Number(isoMatch[3])
    if (m >= 1 && m <= 12 && d >= 1 && d <= 31 && y >= 1990 && y <= 2100) {
      return `${String(y).padStart(4, '0')}-${String(m).padStart(2, '0')}-${String(d).padStart(2, '0')}`
    }
  }
  const ruMatch = /^(\d{1,2})[./-](\d{1,2})[./-](\d{4})$/.exec(s)
  if (ruMatch) {
    const d = Number(ruMatch[1])
    const m = Number(ruMatch[2])
    const y = Number(ruMatch[3])
    if (m >= 1 && m <= 12 && d >= 1 && d <= 31 && y >= 1990 && y <= 2100) {
      return `${String(y).padStart(4, '0')}-${String(m).padStart(2, '0')}-${String(d).padStart(2, '0')}`
    }
  }
  return null
}
