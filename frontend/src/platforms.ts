import type { BuiltinPlatformSlug, ChatSummary, PlatformMeta } from './types'

export type PlatformCategory = 'messenger' | 'social' | 'work' | 'generic' | 'custom'

export interface PlatformGuideItem {
  slug: string
  title: string
  subtitle?: string
  steps: string[]
  note?: string
}

export interface PlatformInfo {
  slug: string
  label: string
  shortLabel: string
  category: PlatformCategory
  colorLight: string
  colorDark: string
  softLight: string
  softDark: string
  /** CSS expression for foreground text/dot color (adapts to light/dark theme for built-ins). */
  colorCss: string
  /** CSS expression for soft pill/avatar background (adapts to light/dark theme for built-ins). */
  softCss: string
  acceptedExts: string[]
  supportsAutoSync: boolean
  isCustom: boolean
}

export interface CustomSwatch {
  id: string
  label: string
  colorLight: string
  colorDark: string
  softLight: string
  softDark: string
}

/** Приглушённые редакционные оттенки в стиле «Фарфор и Графит» для пользовательских источников. */
export const CUSTOM_SWATCHES: CustomSwatch[] = [
  { id: 'burgundy', label: 'Бордо', colorLight: '#7a2e3b', colorDark: '#e29aa3', softLight: '#f5e9eb', softDark: '#3a2228' },
  { id: 'sage', label: 'Шалфей', colorLight: '#2c7350', colorDark: '#86c3a1', softLight: '#e5f0ea', softDark: '#1f2c25' },
  { id: 'slate', label: 'Сланец', colorLight: '#2d6596', colorDark: '#8fb9e2', softLight: '#e6eef6', softDark: '#1e2733' },
  { id: 'indigo', label: 'Индиго', colorLight: '#52549c', colorDark: '#a6a8e8', softLight: '#ebebf7', softDark: '#242436' },
  { id: 'plum', label: 'Слива', colorLight: '#784369', colorDark: '#d298c1', softLight: '#f3eaf0', softDark: '#30212c' },
  { id: 'ochre', label: 'Охра', colorLight: '#a85d22', colorDark: '#e4a772', softLight: '#f8eee5', softDark: '#34261c' },
  { id: 'teal', label: 'Бирюза', colorLight: '#266b6b', colorDark: '#82c5c5', softLight: '#e4f1f1', softDark: '#1c2c2c' },
  { id: 'graphite', label: 'Графит', colorLight: '#5b5f66', colorDark: '#b0b4bc', softLight: '#efefee', softDark: '#26272a' },
]

export const ALL_ACCEPTED_EXTENSIONS =
  '.zip,.txt,.json,.jsonl,.html,.htm,.csv,.tsv,.js,.db,.sqlite,.sqlite3'

export const BUILTIN_PLATFORMS: PlatformInfo[] = [
  {
    slug: 'whatsapp',
    label: 'WhatsApp',
    shortLabel: 'WA',
    category: 'messenger',
    colorLight: '#2c7350',
    colorDark: '#86c3a1',
    softLight: '#e5f0ea',
    softDark: '#1f2c25',
    colorCss: 'var(--src-whatsapp)',
    softCss: 'var(--src-whatsapp-soft)',
    acceptedExts: ['.zip', '.txt'],
    supportsAutoSync: false,
    isCustom: false,
  },
  {
    slug: 'telegram',
    label: 'Telegram',
    shortLabel: 'TG',
    category: 'messenger',
    colorLight: '#2d6596',
    colorDark: '#8fb9e2',
    softLight: '#e6eef6',
    softDark: '#1e2733',
    colorCss: 'var(--src-telegram)',
    softCss: 'var(--src-telegram-soft)',
    acceptedExts: ['.json', '.html', '.htm', '.zip'],
    supportsAutoSync: true,
    isCustom: false,
  },
  {
    slug: 'vk',
    label: 'ВКонтакте',
    shortLabel: 'VK',
    category: 'social',
    colorLight: '#2b5b9e',
    colorDark: '#85b2ec',
    softLight: '#e6eef9',
    softDark: '#1d2635',
    colorCss: 'var(--src-vk)',
    softCss: 'var(--src-vk-soft)',
    acceptedExts: ['.zip', '.html', '.htm', '.json'],
    supportsAutoSync: true,
    isCustom: false,
  },
  {
    slug: 'discord',
    label: 'Discord',
    shortLabel: 'DC',
    category: 'social',
    colorLight: '#52549c',
    colorDark: '#a6a8e8',
    softLight: '#ebebf7',
    softDark: '#242436',
    colorCss: 'var(--src-discord)',
    softCss: 'var(--src-discord-soft)',
    acceptedExts: ['.json', '.zip', '.csv'],
    supportsAutoSync: true,
    isCustom: false,
  },
  {
    slug: 'instagram',
    label: 'Instagram',
    shortLabel: 'IG',
    category: 'social',
    colorLight: '#9e3c63',
    colorDark: '#e394b3',
    softLight: '#f7e8ef',
    softDark: '#35202a',
    colorCss: 'var(--src-instagram)',
    softCss: 'var(--src-instagram-soft)',
    acceptedExts: ['.zip', '.json'],
    supportsAutoSync: false,
    isCustom: false,
  },
  {
    slug: 'facebook',
    label: 'Messenger',
    shortLabel: 'FB',
    category: 'social',
    colorLight: '#34609a',
    colorDark: '#8cb5e6',
    softLight: '#e7eff8',
    softDark: '#1e2836',
    colorCss: 'var(--src-facebook)',
    softCss: 'var(--src-facebook-soft)',
    acceptedExts: ['.zip', '.json'],
    supportsAutoSync: false,
    isCustom: false,
  },
  {
    slug: 'viber',
    label: 'Viber',
    shortLabel: 'VB',
    category: 'messenger',
    colorLight: '#6c4b94',
    colorDark: '#bc9fe0',
    softLight: '#efeaf6',
    softDark: '#292135',
    colorCss: 'var(--src-viber)',
    softCss: 'var(--src-viber-soft)',
    acceptedExts: ['.zip', '.csv', '.db', '.sqlite'],
    supportsAutoSync: true,
    isCustom: false,
  },
  {
    slug: 'signal',
    label: 'Signal',
    shortLabel: 'SG',
    category: 'messenger',
    colorLight: '#2d5f9e',
    colorDark: '#8bb6eb',
    softLight: '#e6eef8',
    softDark: '#1e2735',
    colorCss: 'var(--src-signal)',
    softCss: 'var(--src-signal-soft)',
    acceptedExts: ['.json', '.jsonl', '.csv', '.txt', '.zip'],
    supportsAutoSync: false,
    isCustom: false,
  },
  {
    slug: 'twitter',
    label: 'X (Twitter)',
    shortLabel: 'X',
    category: 'social',
    colorLight: '#474a52',
    colorDark: '#b4b7bf',
    softLight: '#ececee',
    softDark: '#26272b',
    colorCss: 'var(--src-twitter)',
    softCss: 'var(--src-twitter-soft)',
    acceptedExts: ['.zip', '.js', '.json'],
    supportsAutoSync: false,
    isCustom: false,
  },
  {
    slug: 'slack',
    label: 'Slack',
    shortLabel: 'SL',
    category: 'work',
    colorLight: '#784369',
    colorDark: '#d298c1',
    softLight: '#f3eaf0',
    softDark: '#30212c',
    colorCss: 'var(--src-slack)',
    softCss: 'var(--src-slack-soft)',
    acceptedExts: ['.zip', '.json'],
    supportsAutoSync: true,
    isCustom: false,
  },
  {
    slug: 'ok',
    label: 'Одноклассники',
    shortLabel: 'OK',
    category: 'social',
    colorLight: '#a85d22',
    colorDark: '#e4a772',
    softLight: '#f8eee5',
    softDark: '#34261c',
    colorCss: 'var(--src-ok)',
    softCss: 'var(--src-ok-soft)',
    acceptedExts: ['.zip', '.html', '.htm', '.json'],
    supportsAutoSync: false,
    isCustom: false,
  },
  {
    slug: 'generic',
    label: 'CSV / JSON',
    shortLabel: 'Файл',
    category: 'generic',
    colorLight: '#5b5f66',
    colorDark: '#b0b4bc',
    softLight: '#efefee',
    softDark: '#26272a',
    colorCss: 'var(--src-generic)',
    softCss: 'var(--src-generic-soft)',
    acceptedExts: ['.csv', '.tsv', '.json', '.jsonl'],
    supportsAutoSync: false,
    isCustom: false,
  },
]

const BUILTIN_MAP: Record<string, PlatformInfo> = Object.fromEntries(
  BUILTIN_PLATFORMS.map((p) => [p.slug, p]),
)

const SLUG_ALIASES: Record<string, BuiltinPlatformSlug> = {
  wa: 'whatsapp',
  whatsapp: 'whatsapp',
  tg: 'telegram',
  telegram: 'telegram',
  vk: 'vk',
  vkontakte: 'vk',
  dc: 'discord',
  discord: 'discord',
  ig: 'instagram',
  insta: 'instagram',
  instagram: 'instagram',
  fb: 'facebook',
  facebook: 'facebook',
  messenger: 'facebook',
  facebook_messenger: 'facebook',
  vb: 'viber',
  viber: 'viber',
  sg: 'signal',
  signal: 'signal',
  x: 'twitter',
  'x.com': 'twitter',
  twitter: 'twitter',
  sl: 'slack',
  slack: 'slack',
  ok: 'ok',
  'ok.ru': 'ok',
  ok_ru: 'ok',
  odnoklassniki: 'ok',
  generic: 'generic',
  csv: 'generic',
  json: 'generic',
  file: 'generic',
}

export function isCustomPlatformSlug(slug: string | null | undefined): boolean {
  return String(slug || '').trim().toLowerCase().startsWith('custom:')
}

/** Приводит сырое имя источника к каноническому slug, сохраняя пользовательские и неизвестные платформы. */
export function normalizePlatformSlug(raw: string | null | undefined): string {
  const cleaned = String(raw || '').trim().toLowerCase()
  if (!cleaned) return 'generic'
  if (cleaned === 'merged') return 'merged'
  if (cleaned in SLUG_ALIASES) return SLUG_ALIASES[cleaned]
  return cleaned
}

function hashSlug(slug: string): number {
  let h = 0
  for (let i = 0; i < slug.length; i++) {
    h = ((h << 5) - h + slug.charCodeAt(i)) | 0
  }
  return Math.abs(h)
}

function humanizeSlug(slug: string): string {
  const bare = slug.replace(/^custom:/i, '').replace(/[_-]+/g, ' ').trim()
  if (!bare) return 'Источник'
  return bare.charAt(0).toUpperCase() + bare.slice(1)
}

function makeShortLabel(label: string): string {
  const words = label.trim().split(/\s+/).filter(Boolean)
  if (words.length >= 2) {
    return (words[0][0] + words[1][0]).toUpperCase()
  }
  return label.trim().slice(0, 2).toUpperCase() || '??'
}

function findCustomMeta(
  slug: string,
  customPlatforms?: PlatformMeta[] | Record<string, PlatformMeta> | null,
): PlatformMeta | null {
  if (!customPlatforms) return null
  if (Array.isArray(customPlatforms)) {
    return (
      customPlatforms.find(
        (p) => normalizePlatformSlug(p.slug) === slug || p.slug.toLowerCase() === slug,
      ) || null
    )
  }
  return customPlatforms[slug] || customPlatforms[slug.toLowerCase()] || null
}

/** Возвращает полные метаданные платформы для встроенного, пользовательского или неизвестного slug. */
export function getPlatformInfo(
  rawSlug: string | null | undefined,
  customPlatforms?: PlatformMeta[] | Record<string, PlatformMeta> | null,
): PlatformInfo {
  const slug = normalizePlatformSlug(rawSlug)
  const builtin = BUILTIN_MAP[slug]
  if (builtin) return builtin

  const custom = findCustomMeta(slug, customPlatforms)
  const fallbackSwatch = CUSTOM_SWATCHES[hashSlug(slug) % CUSTOM_SWATCHES.length]
  const colorLight = custom?.color_light || fallbackSwatch.colorLight
  const colorDark = custom?.color_dark || fallbackSwatch.colorDark
  const softLight = custom?.soft_light || fallbackSwatch.softLight
  const softDark = custom?.soft_dark || fallbackSwatch.softDark
  const label = custom?.display_name || humanizeSlug(slug)
  const shortLabel = custom?.short_label || makeShortLabel(label)

  return {
    slug,
    label,
    shortLabel,
    category: (custom?.category as PlatformCategory) || 'custom',
    colorLight,
    colorDark,
    softLight,
    softDark,
    colorCss: colorLight,
    softCss: softLight,
    acceptedExts: ['.csv', '.tsv', '.json', '.jsonl', '.zip'],
    supportsAutoSync: false,
    isCustom: true,
  }
}

/** Возвращает CSS custom properties для адаптивной окраски пользовательского источника (.cbk-src-*). */
export function platformStyleVars(info: PlatformInfo): Record<string, string> {
  return {
    '--cbk-fg-light': info.colorLight,
    '--cbk-fg-dark': info.colorDark,
    '--cbk-bg-light': info.softLight,
    '--cbk-bg-dark': info.softDark,
  }
}

/** Извлекает дедуплицированный список нормализованных slug-ов платформ для чата или группы. */
export function getPlatformSourcesFromChat(
  chat: Pick<ChatSummary, 'sources'> & { source?: string | null },
): string[] {
  const rawList =
    Array.isArray(chat.sources) && chat.sources.length > 0
      ? chat.sources
      : chat.source
        ? [chat.source]
        : []
  const out: string[] = []
  const seen = new Set<string>()
  for (const s of rawList) {
    const norm = normalizePlatformSlug(s)
    if (!norm || norm === 'merged' || seen.has(norm)) continue
    seen.add(norm)
    out.push(norm)
  }
  return out.length > 0 ? out : ['generic']
}

/** Форматирует 1+ источников в лаконичную редакционную строку («WhatsApp», «ВКонтакте + Telegram», «WhatsApp + Discord +2»). */
export function formatSourcesLabel(
  sources: string[] | string | null | undefined,
  customPlatforms?: PlatformMeta[] | Record<string, PlatformMeta> | null,
): string {
  const list = Array.isArray(sources) ? sources : sources ? [sources] : []
  const unique: string[] = []
  const seen = new Set<string>()
  for (const item of list) {
    const norm = normalizePlatformSlug(item)
    if (!norm || norm === 'merged' || seen.has(norm)) continue
    seen.add(norm)
    unique.push(norm)
  }
  if (unique.length === 0) return 'Архив'
  const names = unique.map((s) => getPlatformInfo(s, customPlatforms).label)
  if (names.length <= 2) return names.join(' + ')
  return `${names[0]} + ${names[1]} +${names.length - 2}`
}

export const PLATFORM_GUIDES: Record<BuiltinPlatformSlug, PlatformGuideItem> = {
  whatsapp: {
    slug: 'whatsapp',
    title: 'WhatsApp',
    subtitle: 'Android и iPhone',
    steps: [
      'Android: откройте чат → ⋮ → Ещё → Экспорт чата. iPhone: имя чата сверху → Экспорт чата.',
      'Выберите «Прикрепить медиа», чтобы сохранить фото, видео и голосовые.',
      'Сохраните .zip в «Файлы» или «Загрузки» и перетащите сюда либо отправьте с телефона по QR.',
    ],
    note: 'Если время сообщений смещено, укажите часовой пояс в параметрах импорта.',
  },
  telegram: {
    slug: 'telegram',
    title: 'Telegram Desktop',
    subtitle: 'JSON и HTML',
    steps: [
      'Один чат: ⋮ → Экспорт истории чата. Все чаты: Настройки → Продвинутые → Экспорт данных.',
      'Отметьте фото, видео, голосовые и увеличьте лимит размера файлов.',
      'Выберите формат «Машиночитаемый JSON» (поддерживается и экспорт HTML) и укажите папку.',
    ],
    note: 'Рекомендуется JSON — он сохраняет реакции, ответы, опросы и точное форматирование.',
  },
  vk: {
    slug: 'vk',
    title: 'ВКонтакте',
    subtitle: 'Архив данных VK (HTML / JSON)',
    steps: [
      'Откройте vk.com/data_protection → «Запросить архив» и отметьте раздел «Сообщения».',
      'Дождитесь готовности архива и скачайте .zip на компьютер.',
      'Перетащите архив .zip или распакованную папку messages/ в Чат БК.',
    ],
    note: 'Поддерживаются обе кодировки архива VK (CP1251 и UTF-8), а также автосинк через VK API.',
  },
  discord: {
    slug: 'discord',
    title: 'Discord',
    subtitle: 'DiscordChatExporter JSON или Data Package',
    steps: [
      'Для полной истории канала/ЛС используйте DiscordChatExporter с форматом JSON и вложениями.',
      'Либо запросите официальный «Пакет данных» в Настройки → Конфиденциальность.',
      'Перетащите полученный .json или .zip пакета данных в окно импорта.',
    ],
    note: 'В официальном пакете данных хранятся только ваши исходящие сообщения; для полных переписок используйте JSON-экспорт или Bot API.',
  },
  instagram: {
    slug: 'instagram',
    title: 'Instagram',
    subtitle: 'Центр аккаунтов Meta (JSON)',
    steps: [
      'Откройте Центр аккаунтов → Ваша информация → Скачать информацию → «Сообщения».',
      'Обязательно выберите формат JSON (не HTML) и удобное качество медиа.',
      'Перетащите скачанный .zip или папку messages/inbox/ сюда — кодировка кириллицы исправится автоматически.',
    ],
  },
  facebook: {
    slug: 'facebook',
    title: 'Messenger (Facebook)',
    subtitle: 'Центр аккаунтов Meta (JSON)',
    steps: [
      'Откройте Настройки → Центр аккаунтов → Скачать информацию → выберите «Сообщения».',
      'Выберите формат JSON и скачайте архив на компьютер.',
      'Перетащите .zip или папку messages/ — Чат БК сам исправит кодировку и прикрепит медиа.',
    ],
  },
  viber: {
    slug: 'viber',
    title: 'Viber',
    subtitle: 'Резервная копия CSV или Viber Desktop (viber.db)',
    steps: [
      'На телефоне: Ещё → Настройки → Вызовы и сообщения → Журнал сообщений по email → сохраните .zip/.csv.',
      'Либо на ПК найдите локальную базу Viber Desktop (viber.db в папке профиля).',
      'Перетащите файл сюда или подключите автоотслеживание viber.db в разделе «Подключения».',
    ],
    note: 'Локальная база viber.db читается строго в режиме «только чтение» и не мешает работе Viber.',
  },
  signal: {
    slug: 'signal',
    title: 'Signal',
    subtitle: 'JSON, JSONL, CSV или текстовый экспорт',
    steps: [
      'Выгрузите чаты через signal-export (или инструмент экспорта Signal Desktop) в JSON/CSV/TXT.',
      'Сохраните папку вместе с вложениями (media/attachments) на компьютер.',
      'Перетащите файл или папку в Чат БК — источник определится автоматически.',
    ],
  },
  twitter: {
    slug: 'twitter',
    title: 'X (Twitter)',
    subtitle: 'Архив аккаунта (direct-messages.js)',
    steps: [
      'Откройте Настройки → Ваша учётная запись → «Скачать архив ваших данных».',
      'Скачайте .zip архив и найдите файлы data/direct-messages.js и direct-messages-group.js.',
      'Перетащите весь .zip или папку data/ в окно импорта.',
    ],
  },
  slack: {
    slug: 'slack',
    title: 'Slack',
    subtitle: 'Экспорт рабочего пространства (ZIP / JSON)',
    steps: [
      'Откройте настройки рабочего пространства Slack → Import/Export Data → Export.',
      'Скачайте .zip с файлами users.json, channels.json и папками каналов по датам.',
      'Перетащите .zip в Чат БК — имена участников, треды и реакции восстановятся автоматически.',
    ],
  },
  ok: {
    slug: 'ok',
    title: 'Одноклассники',
    subtitle: 'Архив сообщений (HTML / JSON)',
    steps: [
      'Запросите выгрузку данных аккаунта в настройках профиля Одноклассников.',
      'Скачайте архив .zip или сохранённую папку сообщений на компьютер.',
      'Перетащите файл или папку в Чат БК для добавления в общий архив.',
    ],
  },
  generic: {
    slug: 'generic',
    title: 'Универсальный CSV / JSON',
    subtitle: 'Любая таблица, другой мессенджер или резервная копия',
    steps: [
      'Подготовьте файл .csv, .tsv, .json или .jsonl с полями даты, автора и текста.',
      'Выберите «CSV / JSON» в мастере импорта и откройте предпросмотр колонок.',
      'Сопоставьте столбцы, задайте имя чата или свой источник — и запустите импорт.',
    ],
  },
}

export function getPlatformGuide(rawSlug: string | null | undefined): PlatformGuideItem {
  const slug = normalizePlatformSlug(rawSlug)
  if (slug in PLATFORM_GUIDES) {
    return PLATFORM_GUIDES[slug as BuiltinPlatformSlug]
  }
  return PLATFORM_GUIDES.generic
}
