import React, { useEffect, useMemo, useState } from 'react'
import {
  AlertTriangle,
  Check,
  ChevronLeft,
  Copy,
  Database,
  Eye,
  FolderOpen,
  Globe,
  Info,
  KeyRound,
  Plug,
  Send,
  ShieldCheck,
  X,
} from 'lucide-react'
import { api } from '../api'
import type {
  ConnectionDTO,
  ConnectorCapability,
  ConnectorFieldSpec,
  PlatformMeta,
} from '../types'
import { Button, SourceMark } from './Parts'

const SCHEDULE_OPTIONS = [
  { value: 0, label: 'Только вручную' },
  { value: 15, label: 'Каждые 15 минут' },
  { value: 60, label: 'Каждый час' },
  { value: 360, label: 'Каждые 6 часов' },
  { value: 1440, label: 'Раз в сутки' },
]

/** Запасное описание встроенных коннекторов, если сервер вернул неполные метаданные. */
export const FALLBACK_CAPABILITIES: ConnectorCapability[] = [
  {
    connector_type: 'folder_watch',
    platform: 'generic',
    display_name: 'Наблюдение за папкой / облачным диском',
    description:
      'Автоматически подхватывает новые экспорты WhatsApp, Telegram, VK, Discord, Instagram и др., сохранённые в выбранную папку (Яндекс Диск, Google Диск, OneDrive, Загрузки).',
    category: 'local',
    available: true,
    supports_schedule: true,
    requires_secret: false,
    fields: [
      {
        key: 'watch_dir',
        label: 'Путь к папке на диске',
        type: 'path',
        required: true,
        placeholder: 'C:\\Users\\Name\\OneDrive\\ChatExports',
      },
      {
        key: 'source_hint',
        label: 'Платформа по умолчанию',
        type: 'select',
        default: '',
        options: [
          { value: '', label: 'Определять автоматически' },
          { value: 'whatsapp', label: 'WhatsApp' },
          { value: 'telegram', label: 'Telegram' },
          { value: 'vk', label: 'ВКонтакте' },
          { value: 'discord', label: 'Discord' },
          { value: 'instagram', label: 'Instagram' },
          { value: 'facebook', label: 'Messenger' },
          { value: 'viber', label: 'Viber' },
          { value: 'signal', label: 'Signal' },
          { value: 'twitter', label: 'X (Twitter)' },
          { value: 'slack', label: 'Slack' },
          { value: 'ok', label: 'Одноклассники' },
        ],
      },
      { key: 'recursive', label: 'Сканировать вложенные папки', type: 'checkbox', default: true },
    ],
  },
  {
    connector_type: 'viber_db',
    platform: 'viber',
    display_name: 'Viber Desktop (локальная база viber.db)',
    description:
      'Читает локальную базу Viber Desktop строго в режиме «только чтение» и инкрементально догружает новые сообщения.',
    category: 'local',
    available: true,
    supports_schedule: true,
    requires_secret: false,
    fields: [
      {
        key: 'db_path',
        label: 'Путь к viber.db',
        type: 'path',
        required: true,
        placeholder: 'C:\\Users\\Name\\AppData\\Roaming\\ViberPC\\79990000000\\viber.db',
      },
    ],
  },
  {
    connector_type: 'telegram_bot',
    platform: 'telegram',
    display_name: 'Telegram Bot API',
    description:
      'Забирает новые сообщения из каналов и групп, где добавлен ваш бот. Работает без сторонних библиотек.',
    category: 'api',
    available: true,
    supports_schedule: true,
    requires_secret: true,
    fields: [
      {
        key: 'bot_token',
        label: 'Токен бота (от @BotFather)',
        type: 'password',
        secret: true,
        required: true,
        placeholder: '123456789:AAH...',
      },
      { key: 'download_media', label: 'Скачивать вложения (фото, голосовые, файлы)', type: 'checkbox', default: true },
    ],
  },
  {
    connector_type: 'telegram_mtproto',
    platform: 'telegram',
    display_name: 'Telegram (личный аккаунт · MTProto)',
    description:
      'Инкрементальная синхронизация личных диалогов и каналов через официальный MTProto (требуется опциональный пакет telethon).',
    category: 'api',
    available: false,
    missing_dependency: 'telethon',
    supports_auth_flow: true,
    supports_schedule: true,
    requires_secret: true,
    fields: [
      { key: 'api_id', label: 'API ID (my.telegram.org)', type: 'text', secret: true, required: true, placeholder: '12345678' },
      { key: 'api_hash', label: 'API Hash', type: 'password', secret: true, required: true, placeholder: '0123456789abcdef...' },
      { key: 'phone', label: 'Номер телефона', type: 'text', required: true, placeholder: '+79991234567' },
    ],
  },
  {
    connector_type: 'discord_bot',
    platform: 'discord',
    display_name: 'Discord Bot API',
    description:
      'Автоматически сохраняет историю выбранных каналов Discord с учётом лимитов REST API v10 и вложений.',
    category: 'api',
    available: true,
    supports_schedule: true,
    requires_secret: true,
    fields: [
      { key: 'bot_token', label: 'Discord Bot Token', type: 'password', secret: true, required: true, placeholder: 'MT...' },
      {
        key: 'channel_ids',
        label: 'ID каналов (через запятую)',
        type: 'text',
        required: true,
        placeholder: '112233445566778899, 998877665544332211',
      },
      { key: 'download_media', label: 'Сохранять вложения', type: 'checkbox', default: true },
    ],
  },
  {
    connector_type: 'vk_api',
    platform: 'vk',
    display_name: 'ВКонтакте API',
    description:
      'Инкрементально загружает диалоги и историю сообщений ВКонтакте через токен доступа (API v5.199).',
    category: 'api',
    available: true,
    supports_schedule: true,
    requires_secret: true,
    fields: [
      { key: 'access_token', label: 'Токен доступа VK', type: 'password', secret: true, required: true, placeholder: 'vk1.a...' },
      {
        key: 'peer_ids',
        label: 'ID диалогов (пусто — все активные)',
        type: 'text',
        placeholder: '123456, 2000000001',
      },
    ],
  },
  {
    connector_type: 'slack_api',
    platform: 'slack',
    display_name: 'Slack Web API',
    description:
      'Сохраняет каналы, треды и личные сообщения рабочего пространства Slack по курсору времени.',
    category: 'api',
    available: true,
    supports_schedule: true,
    requires_secret: true,
    fields: [
      { key: 'bot_token', label: 'Slack Token (xoxb- / xoxp-)', type: 'password', secret: true, required: true, placeholder: 'xoxb-...' },
      {
        key: 'channel_ids',
        label: 'ID каналов (пусто — все доступные)',
        type: 'text',
        placeholder: 'C01234567, D07654321',
      },
    ],
  },
  {
    connector_type: 'http_feed',
    platform: 'generic',
    display_name: 'HTTP-лента / локальный Webhook',
    description:
      'Опрашивает ваш JSON/NDJSON-источник по расписанию или принимает входящие сообщения на локальный Webhook Чат БК.',
    category: 'webhook',
    available: true,
    supports_schedule: true,
    requires_secret: false,
    fields: [
      {
        key: 'feed_url',
        label: 'URL JSON/NDJSON-ленты (необязательно для Webhook)',
        type: 'text',
        placeholder: 'http://127.0.0.1:9000/messages.json',
      },
      {
        key: 'auth_token',
        label: 'Токен авторизации (Bearer / X-ChatBK-Token)',
        type: 'password',
        secret: true,
        placeholder: 'Секретный ключ',
      },
      {
        key: 'chat_title',
        label: 'Название чата по умолчанию',
        type: 'text',
        placeholder: 'Внешняя лента',
      },
    ],
  },
]

const CONNECTOR_HINTS: Record<string, string[]> = {
  folder_watch: [
    'Укажите папку, куда вы складываете экспорты чатов (например, папку синхронизации Яндекс Диска, Google Диска, OneDrive или «Загрузки»).',
    'Чат БК запоминает уже обработанные файлы по размеру и дате изменения — дубликаты не создаются.',
  ],
  viber_db: [
    'В Windows база обычно находится в %APPDATA%\\ViberPC\\<ваш_номер>\\viber.db.',
    'Чат БК открывает файл строго в режиме «только чтение», поэтому Viber может работать параллельно.',
  ],
  telegram_bot: [
    'Создайте бота через @BotFather командой /newbot и скопируйте выданный токен.',
    'Добавьте бота в нужную группу или канал (отключите Privacy Mode в @BotFather, чтобы бот видел все сообщения группы).',
  ],
  telegram_mtproto: [
    'Получите API ID и API Hash в личном кабинете разработчика my.telegram.org → API development tools.',
    'После сохранения подключения пройдите подтверждение кодом из Telegram прямо здесь (поддерживается облачный пароль 2FA).',
  ],
  discord_bot: [
    'Создайте приложение в Discord Developer Portal → Bot → включите «Message Content Intent» и скопируйте Bot Token.',
    'Пригласите бота на сервер с правом «Read Message History» и укажите ID нужных каналов (ПКМ по каналу → «Копировать ID»).',
  ],
  vk_api: [
    'Создайте токен доступа с правом messages (например, через Standalone-приложение VK или токен сообщества).',
    'Укажите ID конкретных диалогов или оставьте поле пустым, чтобы синхронизировать последние переписки.',
  ],
  slack_api: [
    'Создайте Slack App → OAuth & Permissions → добавьте права channels:history, groups:history, im:history, users:read.',
    'Установите приложение в рабочее пространство и скопируйте токен xoxb-… (или пользовательский xoxp-…).',
  ],
  http_feed: [
    'Для приёма по Webhook сохраните подключение и отправляйте POST JSON на локальный адрес с заголовком X-ChatBK-Token.',
    'Для опроса по расписанию укажите URL, отдающий JSON-массив или NDJSON со стандартными полями date, author, text.',
  ],
}

function mergeCapabilities(serverCaps: ConnectorCapability[]): ConnectorCapability[] {
  if (!serverCaps || serverCaps.length === 0) return FALLBACK_CAPABILITIES
  const fallbackByType = new Map(FALLBACK_CAPABILITIES.map((c) => [c.connector_type, c]))
  return serverCaps.map((cap) => {
    const fb = fallbackByType.get(cap.connector_type)
    return {
      ...fb,
      ...cap,
      fields: cap.fields && cap.fields.length > 0 ? cap.fields : fb?.fields || [],
    }
  })
}

export function ConnectorDrawer({
  open,
  mode,
  capabilities,
  initialConnectorType,
  editingConnection,
  customPlatforms,
  onClose,
  onSaved,
  onNotify,
}: {
  open: boolean
  mode: 'create' | 'edit'
  capabilities: ConnectorCapability[]
  initialConnectorType?: string | null
  editingConnection?: ConnectionDTO | null
  customPlatforms?: PlatformMeta[]
  onClose: () => void
  onSaved: (conn: ConnectionDTO) => void
  onNotify: (text: string, kind?: 'info' | 'success' | 'error') => void
}) {
  const mergedCaps = useMemo(() => mergeCapabilities(capabilities), [capabilities])

  const [selectedType, setSelectedType] = useState<string | null>(null)
  const [name, setName] = useState('')
  const [enabled, setEnabled] = useState(true)
  const [scheduleMinutes, setScheduleMinutes] = useState(60)
  const [configValues, setConfigValues] = useState<Record<string, unknown>>({})
  const [secretValues, setSecretValues] = useState<Record<string, string>>({})
  const [revealedSecrets, setRevealedSecrets] = useState<Set<string>>(new Set())

  const [saving, setSaving] = useState(false)
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState<{ ok: boolean; text: string } | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [copiedCmd, setCopiedCmd] = useState(false)
  const [copiedWebhook, setCopiedWebhook] = useState(false)

  // Telegram MTProto interactive auth state
  const [savedConn, setSavedConn] = useState<ConnectionDTO | null>(null)
  const [authPhone, setAuthPhone] = useState('')
  const [authCode, setAuthCode] = useState('')
  const [auth2fa, setAuth2fa] = useState('')
  const [authBusy, setAuthBusy] = useState(false)
  const [authMsg, setAuthMsg] = useState<{ ok: boolean; text: string } | null>(null)

  const activeCap = useMemo(
    () => mergedCaps.find((c) => c.connector_type === selectedType) || null,
    [mergedCaps, selectedType],
  )

  function initForCapability(cap: ConnectorCapability, existing?: ConnectionDTO | null) {
    setSelectedType(cap.connector_type)
    setName(existing?.name || cap.display_name)
    setEnabled(existing ? Boolean(existing.enabled) : true)
    setScheduleMinutes(existing ? Number(existing.schedule_minutes ?? 60) : cap.connector_type === 'folder_watch' ? 15 : 60)

    const nextCfg: Record<string, unknown> = {}
    for (const f of cap.fields || []) {
      if (f.secret) continue
      if (existing && existing.config && f.key in existing.config) {
        const val = existing.config[f.key]
        nextCfg[f.key] = Array.isArray(val) ? val.join(', ') : val
      } else if (f.default !== undefined) {
        nextCfg[f.key] = f.default
      } else {
        nextCfg[f.key] = f.type === 'checkbox' ? false : ''
      }
    }
    setConfigValues(nextCfg)
    setSecretValues({})
    setRevealedSecrets(new Set())
    setError(null)
    setTestResult(null)
    setAuthMsg(null)
    setAuthCode('')
    setAuth2fa('')
    setAuthPhone(String(nextCfg.phone || ''))
  }

  useEffect(() => {
    if (!open) return
    setSavedConn(editingConnection || null)
    if (mode === 'edit' && editingConnection) {
      const cap =
        mergedCaps.find((c) => c.connector_type === editingConnection.connector_type) ||
        FALLBACK_CAPABILITIES[0]
      initForCapability(cap, editingConnection)
    } else if (initialConnectorType) {
      const cap = mergedCaps.find((c) => c.connector_type === initialConnectorType) || null
      if (cap) initForCapability(cap, null)
      else setSelectedType(null)
    } else {
      setSelectedType(null)
      setError(null)
      setTestResult(null)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, mode, editingConnection?.id, initialConnectorType])

  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !saving) onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, saving, onClose])

  if (!open) return null

  const activeConnection = savedConn || editingConnection || null
  const localCaps = mergedCaps.filter((c) => c.category === 'local')
  const apiCaps = mergedCaps.filter((c) => c.category !== 'local')

  function buildPayload() {
    if (!activeCap) return null
    const cfg: Record<string, unknown> = {}
    const secrets: Record<string, unknown> = {}
    for (const f of activeCap.fields || []) {
      if (f.secret) {
        const raw = (secretValues[f.key] || '').trim()
        if (raw) secrets[f.key] = raw
      } else if (f.type === 'checkbox') {
        cfg[f.key] = Boolean(configValues[f.key])
      } else if (f.type === 'number') {
        const n = Number(configValues[f.key])
        if (Number.isFinite(n)) cfg[f.key] = n
      } else {
        const raw = String(configValues[f.key] ?? '').trim()
        if (f.key === 'channel_ids' || f.key === 'peer_ids') {
          cfg[f.key] = raw
            ? raw
                .split(/[\s,;]+/)
                .map((x) => x.trim())
                .filter(Boolean)
            : []
        } else {
          cfg[f.key] = raw
        }
      }
    }
    return { cfg, secrets }
  }

  async function handleSave(e: React.FormEvent) {
    e.preventDefault()
    if (!activeCap || saving) return
    const cleanName = name.trim()
    if (!cleanName) {
      setError('Укажите название подключения')
      return
    }
    const built = buildPayload()
    if (!built) return

    // Validate required fields
    for (const f of activeCap.fields || []) {
      if (!f.required) continue
      if (f.secret) {
        const alreadyStored = Boolean(activeConnection?.has_secret)
        if (!alreadyStored && !built.secrets[f.key]) {
          setError(`Заполните обязательное поле «${f.label}»`)
          return
        }
      } else {
        const val = built.cfg[f.key]
        const empty =
          val == null ||
          val === '' ||
          (Array.isArray(val) && val.length === 0)
        if (empty) {
          setError(`Заполните обязательное поле «${f.label}»`)
          return
        }
      }
    }

    setSaving(true)
    setError(null)
    try {
      let conn: ConnectionDTO
      if (activeConnection) {
        const res = await api.updateConnection(activeConnection.id, {
          name: cleanName,
          enabled,
          schedule_minutes: scheduleMinutes,
          config: built.cfg,
          secrets: Object.keys(built.secrets).length > 0 ? built.secrets : undefined,
        })
        conn = res.connection
      } else {
        const res = await api.createConnection({
          platform: activeCap.platform,
          connector_type: activeCap.connector_type,
          name: cleanName,
          enabled,
          schedule_minutes: scheduleMinutes,
          config: built.cfg,
          secrets: Object.keys(built.secrets).length > 0 ? built.secrets : undefined,
        })
        conn = res.connection
      }
      setSavedConn(conn)
      onSaved(conn)
      onNotify(
        activeConnection ? `Подключение «${conn.name}» обновлено` : `Подключение «${conn.name}» добавлено`,
        'success',
      )
      // Keep drawer open for Telegram MTProto auth step if not yet authorized
      if (!(activeCap.supports_auth_flow && activeCap.available && conn.auth_state !== 'authorized')) {
        onClose()
      }
    } catch (err) {
      setError((err as Error).message || 'Не удалось сохранить подключение')
    } finally {
      setSaving(false)
    }
  }

  async function handleTest() {
    if (!activeConnection || testing) return
    setTesting(true)
    setTestResult(null)
    try {
      const res = await api.testConnection(activeConnection.id)
      if (res.ok) {
        const info =
          typeof res.account_info === 'string'
            ? res.account_info
            : res.message || 'Соединение установлено'
        setTestResult({ ok: true, text: info })
      } else {
        setTestResult({ ok: false, text: res.error || 'Проверка не пройдена' })
      }
    } catch (err) {
      setTestResult({ ok: false, text: (err as Error).message || 'Ошибка проверки подключения' })
    } finally {
      setTesting(false)
    }
  }

  async function handleAuthStep(action: 'send_code' | 'verify_code' | 'verify_2fa' | 'logout') {
    if (!activeConnection || authBusy) return
    setAuthBusy(true)
    setAuthMsg(null)
    try {
      const res = await api.authConnection(activeConnection.id, {
        action,
        phone: authPhone.trim() || undefined,
        code: authCode.trim() || undefined,
        password: auth2fa || undefined,
      })
      const updated: ConnectionDTO = { ...activeConnection, auth_state: res.auth_state }
      setSavedConn(updated)
      onSaved(updated)
      setAuthMsg({
        ok: Boolean(res.ok),
        text: res.message || res.error || `Состояние авторизации: ${res.auth_state}`,
      })
      if (action === 'verify_code') setAuthCode('')
      if (action === 'verify_2fa') setAuth2fa('')
    } catch (err) {
      setAuthMsg({ ok: false, text: (err as Error).message || 'Ошибка авторизации' })
    } finally {
      setAuthBusy(false)
    }
  }

  function renderField(f: ConnectorFieldSpec) {
    if (f.type === 'checkbox') {
      return (
        <label
          key={f.key}
          className="flex cursor-pointer items-center gap-2.5 rounded-lg border border-rule bg-paper px-3 py-2.5 text-[13.5px] text-ink"
        >
          <input
            type="checkbox"
            checked={Boolean(configValues[f.key])}
            onChange={(e) => setConfigValues((prev) => ({ ...prev, [f.key]: e.target.checked }))}
            className="size-4 accent-[var(--accent)]"
          />
          <span>{f.label}</span>
        </label>
      )
    }

    if (f.type === 'select' && f.options) {
      return (
        <label key={f.key} className="block">
          <span className="text-[12.5px] font-medium text-ink-2">{f.label}</span>
          <select
            value={String(configValues[f.key] ?? '')}
            onChange={(e) => setConfigValues((prev) => ({ ...prev, [f.key]: e.target.value }))}
            className="mt-1.5 h-10 w-full rounded-lg border border-rule bg-paper px-3 text-[13.5px] text-ink outline-none focus:border-accent"
          >
            {f.options.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </label>
      )
    }

    if (f.secret) {
      const revealed = revealedSecrets.has(f.key)
      const hasExistingSecret = Boolean(activeConnection?.has_secret)
      return (
        <div key={f.key}>
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <label htmlFor={`conn-field-${f.key}`} className="text-[12.5px] font-medium text-ink-2">
              {f.label}
              {f.required && !hasExistingSecret && <span className="ml-0.5 text-accent">*</span>}
            </label>
            {hasExistingSecret && (
              <span className="inline-flex items-center gap-1 text-[11.5px] text-ok">
                <KeyRound size={11} />
                Сохранён ({activeConnection?.secret_backend?.toUpperCase() || 'DPAPI'}
                {activeConnection?.secret_hint ? ` · ${activeConnection.secret_hint}` : ''})
              </span>
            )}
          </div>
          <div className="mt-1.5 flex h-10 items-center rounded-lg border border-rule bg-paper px-3 focus-within:border-accent">
            <input
              id={`conn-field-${f.key}`}
              type={f.type === 'password' && !revealed ? 'password' : 'text'}
              autoComplete="off"
              value={secretValues[f.key] || ''}
              onChange={(e) => setSecretValues((prev) => ({ ...prev, [f.key]: e.target.value }))}
              placeholder={
                hasExistingSecret
                  ? 'Оставьте пустым, чтобы сохранить текущий секрет'
                  : f.placeholder || ''
              }
              className="min-w-0 flex-1 bg-transparent font-mono text-[13px] text-ink outline-none placeholder:font-sans placeholder:text-ink-3"
            />
            {f.type === 'password' && (
              <button
                type="button"
                aria-label={revealed ? 'Скрыть значение' : 'Показать значение'}
                onClick={() =>
                  setRevealedSecrets((prev) => {
                    const next = new Set(prev)
                    if (next.has(f.key)) next.delete(f.key)
                    else next.add(f.key)
                    return next
                  })
                }
                className="ml-2 cursor-pointer text-ink-3 hover:text-ink"
              >
                <Eye size={15} />
              </button>
            )}
          </div>
          {f.help && <p className="mt-1 text-[12px] text-ink-3">{f.help}</p>}
        </div>
      )
    }

    return (
      <label key={f.key} className="block">
        <span className="text-[12.5px] font-medium text-ink-2">
          {f.label}
          {f.required && <span className="ml-0.5 text-accent">*</span>}
        </span>
        <input
          type={f.type === 'number' ? 'number' : 'text'}
          value={String(configValues[f.key] ?? '')}
          onChange={(e) => setConfigValues((prev) => ({ ...prev, [f.key]: e.target.value }))}
          placeholder={f.placeholder || ''}
          className={`mt-1.5 h-10 w-full rounded-lg border border-rule bg-paper px-3 text-[13.5px] text-ink outline-none focus:border-accent placeholder:text-ink-3 ${
            f.type === 'path' ? 'font-mono text-[13px] placeholder:font-sans' : ''
          }`}
        />
        {f.help && <p className="mt-1 text-[12px] text-ink-3">{f.help}</p>}
      </label>
    )
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={mode === 'edit' ? 'Настройка подключения' : 'Новое подключение'}
      onClick={(e) => {
        if (e.target === e.currentTarget && !saving) onClose()
      }}
      className="cbk-fade-in fixed inset-0 z-50 flex justify-end bg-black/45 backdrop-blur-[2px]"
    >
      <div className="cbk-zoom-in flex h-full w-full max-w-[560px] flex-col border-l border-rule bg-sheet text-ink shadow-print">
        <header className="flex items-center gap-3 border-b border-rule px-6 py-4">
          {mode === 'create' && activeCap && !initialConnectorType && (
            <button
              type="button"
              onClick={() => {
                setSelectedType(null)
                setError(null)
                setTestResult(null)
              }}
              aria-label="Назад к выбору источника"
              className="-ml-1 grid size-8 shrink-0 cursor-pointer place-items-center rounded-full text-ink-2 hover:bg-sheet-2 hover:text-ink"
            >
              <ChevronLeft size={18} />
            </button>
          )}
          <div className="min-w-0 flex-1">
            <h2 className="truncate font-serif text-[21px] leading-tight font-medium">
              {!activeCap
                ? 'Добавить подключение'
                : mode === 'edit'
                  ? `Настройка: ${activeCap.display_name}`
                  : activeCap.display_name}
            </h2>
            <p className="mt-0.5 text-[12.5px] text-ink-3">
              Токены шифруются локально (Windows DPAPI) и никогда не сохраняются в открытом виде.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            disabled={saving}
            aria-label="Закрыть"
            className="grid size-8 shrink-0 cursor-pointer place-items-center rounded-full text-ink-3 hover:bg-sheet-2 hover:text-ink"
          >
            <X size={17} />
          </button>
        </header>

        <div className="scroll-thin min-h-0 flex-1 overflow-y-auto px-6 py-5">
          {!activeCap ? (
            <div className="space-y-7">
              <section>
                <div className="mb-3 flex items-center gap-2 font-serif text-[14.5px] italic text-ink-2">
                  <FolderOpen size={14} className="text-accent" />
                  <span>Локальные источники (без выхода в интернет)</span>
                </div>
                <div className="space-y-2.5">
                  {localCaps.map((cap) => (
                    <CapabilityCard
                      key={cap.connector_type}
                      cap={cap}
                      customPlatforms={customPlatforms}
                      onSelect={() => initForCapability(cap, null)}
                    />
                  ))}
                </div>
              </section>

              <section>
                <div className="mb-3 flex items-center gap-2 font-serif text-[14.5px] italic text-ink-2">
                  <Globe size={14} className="text-accent" />
                  <span>Аккаунты, боты и API</span>
                </div>
                <div className="space-y-2.5">
                  {apiCaps.map((cap) => (
                    <CapabilityCard
                      key={cap.connector_type}
                      cap={cap}
                      customPlatforms={customPlatforms}
                      onSelect={() => initForCapability(cap, null)}
                    />
                  ))}
                </div>
              </section>
            </div>
          ) : (
            <form id="connector-drawer-form" onSubmit={handleSave} className="space-y-5">
              <div className="flex flex-wrap items-center gap-2">
                <SourceMark source={activeCap.platform} customPlatforms={customPlatforms} variant="pill" showDot />
                <span className="text-[12.5px] text-ink-3">{activeCap.description}</span>
              </div>

              {!activeCap.available && activeCap.missing_dependency && (
                <div className="rounded-xl border border-accent/40 bg-accent-soft p-4">
                  <div className="flex items-start gap-2.5">
                    <AlertTriangle size={18} className="mt-0.5 shrink-0 text-accent" />
                    <div className="min-w-0 flex-1">
                      <div className="text-[14px] font-medium text-ink">
                        Требуется опциональный пакет «{activeCap.missing_dependency}»
                      </div>
                      <p className="mt-1 text-[13px] leading-relaxed text-ink-2">
                        Этот коннектор не входит в базовый офлайн-комплект. Установите библиотеку локально и
                        перезапустите Чат БК (или используйте Telegram Bot API без зависимостей):
                      </p>
                      <div className="mt-2.5 flex items-center gap-2 rounded-lg border border-rule bg-sheet px-3 py-1.5 font-mono text-[12.5px] text-ink">
                        <span className="min-w-0 flex-1 truncate">pip install {activeCap.missing_dependency}</span>
                        <button
                          type="button"
                          onClick={() => {
                            void navigator.clipboard?.writeText(`pip install ${activeCap.missing_dependency}`)
                            setCopiedCmd(true)
                            window.setTimeout(() => setCopiedCmd(false), 1800)
                          }}
                          className="inline-flex cursor-pointer items-center gap-1 text-[12px] text-accent hover:underline"
                        >
                          {copiedCmd ? <Check size={13} /> : <Copy size={13} />}
                          {copiedCmd ? 'Скопировано' : 'Копировать'}
                        </button>
                      </div>
                    </div>
                  </div>
                </div>
              )}

              <label className="block">
                <span className="text-[12.5px] font-medium text-ink-2">
                  Название подключения <span className="text-accent">*</span>
                </span>
                <input
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder={activeCap.display_name}
                  className="mt-1.5 h-10 w-full rounded-lg border border-rule bg-paper px-3 text-[14px] text-ink outline-none focus:border-accent"
                />
              </label>

              {/* Динамические поля конфигурации и секретов */}
              <div className="space-y-4">
                {(activeCap.fields || []).map((f) => renderField(f))}
              </div>

              {/* Локальный Webhook URL (если применимо) */}
              {activeCap.connector_type === 'http_feed' && activeConnection?.webhook_url && (
                <div className="rounded-xl border border-rule bg-paper p-3.5">
                  <div className="text-[12px] font-medium text-ink-2">Локальный адрес Webhook</div>
                  <div className="mt-1.5 flex items-center gap-2">
                    <input
                      readOnly
                      value={activeConnection.webhook_url}
                      className="h-9 min-w-0 flex-1 rounded-lg border border-rule bg-sheet px-2.5 font-mono text-[12px] text-ink"
                    />
                    <Button
                      variant="line"
                      size="sm"
                      onClick={() => {
                        void navigator.clipboard?.writeText(activeConnection.webhook_url || '')
                        setCopiedWebhook(true)
                        window.setTimeout(() => setCopiedWebhook(false), 1800)
                      }}
                    >
                      {copiedWebhook ? <Check size={13} /> : <Copy size={13} />}
                      {copiedWebhook ? 'Готово' : 'Копировать'}
                    </Button>
                  </div>
                  <p className="mt-1.5 text-[11.5px] text-ink-3">
                    Передавайте заголовок <code className="msg-inline-code">X-ChatBK-Token</code> с заданным токеном.
                  </p>
                </div>
              )}

              {/* Расписание и активность */}
              <div className="grid gap-3 border-t border-rule pt-4 sm:grid-cols-2">
                <label className="block">
                  <span className="text-[12.5px] font-medium text-ink-2">Расписание автобэкапа</span>
                  <select
                    value={scheduleMinutes}
                    onChange={(e) => setScheduleMinutes(Number(e.target.value))}
                    className="mt-1.5 h-10 w-full rounded-lg border border-rule bg-paper px-3 text-[13.5px] text-ink outline-none focus:border-accent"
                  >
                    {SCHEDULE_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </label>

                <div className="flex items-end">
                  <label className="flex h-10 w-full cursor-pointer items-center gap-2.5 rounded-lg border border-rule bg-paper px-3 text-[13.5px]">
                    <input
                      type="checkbox"
                      checked={enabled}
                      onChange={(e) => setEnabled(e.target.checked)}
                      className="size-4 accent-[var(--accent)]"
                    />
                    <span>Подключение активно</span>
                  </label>
                </div>
              </div>

              {/* Интерактивная авторизация Telegram MTProto (phone → code → 2FA) */}
              {activeCap.supports_auth_flow && activeConnection && activeCap.available && (
                <div className="rounded-xl border border-rule bg-paper p-4 space-y-3">
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2 text-[13.5px] font-medium">
                      <ShieldCheck size={15} className="text-accent" />
                      <span>Авторизация Telegram (MTProto)</span>
                    </div>
                    <span className="rounded-full bg-sheet-2 px-2 py-0.5 text-[11.5px] text-ink-2">
                      {activeConnection.auth_state || 'не авторизован'}
                    </span>
                  </div>

                  {activeConnection.auth_state === 'authorized' ? (
                    <div className="flex items-center justify-between gap-3 text-[13px] text-ok">
                      <span className="flex items-center gap-1.5">
                        <Check size={14} /> Сессия активна и защищена локально
                      </span>
                      <Button
                        variant="quiet"
                        size="sm"
                        disabled={authBusy}
                        onClick={() => void handleAuthStep('logout')}
                      >
                        Выйти
                      </Button>
                    </div>
                  ) : (
                    <div className="space-y-2.5">
                      <div className="flex gap-2">
                        <input
                          value={authPhone}
                          onChange={(e) => setAuthPhone(e.target.value)}
                          placeholder="+79991234567"
                          className="h-9 min-w-0 flex-1 rounded-lg border border-rule bg-sheet px-2.5 text-[13px] text-ink outline-none focus:border-accent"
                        />
                        <Button
                          variant="line"
                          size="sm"
                          disabled={authBusy || !authPhone.trim()}
                          onClick={() => void handleAuthStep('send_code')}
                        >
                          <Send size={13} /> Выслать код
                        </Button>
                      </div>

                      {activeConnection.auth_state === 'awaiting_code' && (
                        <div className="flex gap-2">
                          <input
                            value={authCode}
                            onChange={(e) => setAuthCode(e.target.value)}
                            placeholder="Код подтверждения из Telegram"
                            className="h-9 min-w-0 flex-1 rounded-lg border border-rule bg-sheet px-2.5 font-mono text-[13px] text-ink outline-none focus:border-accent"
                          />
                          <Button
                            size="sm"
                            disabled={authBusy || !authCode.trim()}
                            onClick={() => void handleAuthStep('verify_code')}
                          >
                            Подтвердить
                          </Button>
                        </div>
                      )}

                      {activeConnection.auth_state === 'awaiting_2fa' && (
                        <div className="flex gap-2">
                          <input
                            type="password"
                            value={auth2fa}
                            onChange={(e) => setAuth2fa(e.target.value)}
                            placeholder="Облачный пароль 2FA"
                            className="h-9 min-w-0 flex-1 rounded-lg border border-rule bg-sheet px-2.5 text-[13px] text-ink outline-none focus:border-accent"
                          />
                          <Button
                            size="sm"
                            disabled={authBusy || !auth2fa}
                            onClick={() => void handleAuthStep('verify_2fa')}
                          >
                            Войти
                          </Button>
                        </div>
                      )}
                    </div>
                  )}

                  {authMsg && (
                    <p className={`text-[12.5px] ${authMsg.ok ? 'text-ok' : 'text-accent'}`}>{authMsg.text}</p>
                  )}
                </div>
              )}

              {/* Инструкция по настройке */}
              {CONNECTOR_HINTS[activeCap.connector_type] && (
                <details className="rounded-xl border border-rule bg-paper px-4 py-3 text-[13px]">
                  <summary className="flex cursor-pointer items-center gap-2 font-medium text-ink-2 hover:text-ink">
                    <Info size={14} className="text-accent" />
                    Как получить токен или путь
                  </summary>
                  <ul className="mt-2.5 list-disc space-y-1.5 pl-5 text-[12.5px] leading-relaxed text-ink-2">
                    {CONNECTOR_HINTS[activeCap.connector_type].map((step, i) => (
                      <li key={i}>{step}</li>
                    ))}
                  </ul>
                </details>
              )}

              {testResult && (
                <div
                  role="status"
                  className={`flex items-center gap-2 rounded-lg px-3.5 py-2.5 text-[13px] ${
                    testResult.ok ? 'bg-wa-soft text-ok' : 'bg-accent-soft text-accent'
                  }`}
                >
                  {testResult.ok ? <Check size={15} /> : <AlertTriangle size={15} />}
                  <span>{testResult.text}</span>
                </div>
              )}

              {error && (
                <p role="alert" className="text-[13px] text-accent">
                  {error}
                </p>
              )}
            </form>
          )}
        </div>

        <footer className="flex flex-wrap items-center justify-between gap-2 border-t border-rule px-6 py-4">
          <div>
            {activeCap && activeConnection && (
              <Button
                variant="line"
                size="sm"
                disabled={testing || saving}
                onClick={() => void handleTest()}
              >
                <Plug size={14} />
                {testing ? 'Проверяем…' : 'Проверить подключение'}
              </Button>
            )}
          </div>
          <div className="flex items-center gap-2">
            <Button variant="quiet" onClick={onClose} disabled={saving}>
              {activeCap ? 'Отмена' : 'Закрыть'}
            </Button>
            {activeCap && (
              <Button
                type="submit"
                form="connector-drawer-form"
                disabled={saving || !name.trim()}
              >
                {saving
                  ? 'Сохраняем…'
                  : activeConnection
                    ? 'Сохранить изменения'
                    : 'Подключить'}
              </Button>
            )}
          </div>
        </footer>
      </div>
    </div>
  )
}

function CapabilityCard({
  cap,
  customPlatforms,
  onSelect,
}: {
  cap: ConnectorCapability
  customPlatforms?: PlatformMeta[]
  onSelect: () => void
}) {
  const Icon =
    cap.connector_type === 'folder_watch'
      ? FolderOpen
      : cap.connector_type === 'viber_db'
        ? Database
        : cap.category === 'webhook'
          ? Globe
          : Plug

  return (
    <button
      type="button"
      onClick={onSelect}
      className="flex w-full cursor-pointer items-start gap-3.5 rounded-xl border border-rule bg-paper p-4 text-left transition-colors duration-150 hover:border-accent hover:bg-sheet"
    >
      <span className="grid size-9 shrink-0 place-items-center rounded-lg bg-sheet-2 text-ink-2">
        <Icon size={17} strokeWidth={1.7} />
      </span>
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-[14px] font-medium text-ink">{cap.display_name}</span>
          <SourceMark source={cap.platform} customPlatforms={customPlatforms} variant="pill" compact />
          {!cap.available && cap.missing_dependency && (
            <span className="rounded-full bg-accent-soft px-2 py-0.5 text-[11px] font-medium text-accent">
              Нужен {cap.missing_dependency}
            </span>
          )}
        </div>
        <p className="mt-1 text-[12.5px] leading-relaxed text-ink-2">{cap.description}</p>
      </div>
    </button>
  )
}
