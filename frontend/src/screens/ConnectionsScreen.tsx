import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  AlertTriangle,
  Check,
  Clock,
  Database,
  FolderOpen,
  Globe,
  HardDrive,
  KeyRound,
  Pause,
  Play,
  Plug,
  Plus,
  RefreshCw,
  RotateCcw,
  Settings,
  ShieldCheck,
  Trash2,
} from 'lucide-react'
import { api } from '../api'
import type {
  ConnectionDTO,
  ConnectorCapability,
  PlatformMeta,
  SyncRunDTO,
  VaultRunDTO,
  VaultTargetDTO,
} from '../types'
import { formatBytes, formatIsoDateTime, formatMessagesCount, formatNumber } from '../utils'
import { Button, PageHead, SourceMark } from '../components/Parts'
import { ConnectorDrawer, FALLBACK_CAPABILITIES } from '../components/ConnectorDrawer'

type HubTab = 'connections' | 'folders' | 'vault' | 'history'

const HUB_TABS: Array<{ id: HubTab; label: string }> = [
  { id: 'connections', label: 'Подключения' },
  { id: 'folders', label: 'Наблюдаемые папки' },
  { id: 'vault', label: 'Копия архива' },
  { id: 'history', label: 'Журнал' },
]

const VAULT_SCHEDULES = [
  { value: 0, label: 'Только вручную' },
  { value: 360, label: 'Каждые 6 часов' },
  { value: 1440, label: 'Ежедневно' },
  { value: 10080, label: 'Еженедельно' },
]

function formatSchedule(minutes: number): string {
  if (!minutes || minutes <= 0) return 'Вручную'
  if (minutes < 60) return `Каждые ${minutes} мин`
  if (minutes === 60) return 'Каждый час'
  if (minutes < 1440) return `Каждые ${Math.round(minutes / 60)} ч`
  if (minutes === 1440) return 'Ежедневно'
  if (minutes === 10080) return 'Еженедельно'
  return `Каждые ${Math.round(minutes / 1440)} дн`
}

export function ConnectionsScreen({
  customPlatforms = [],
  onConnectionsChanged,
  onDataChanged,
  onNotify,
}: {
  customPlatforms?: PlatformMeta[]
  onConnectionsChanged?: () => void
  onDataChanged?: () => Promise<void>
  onNotify: (
    text: string,
    kind?: 'info' | 'success' | 'error',
    action?: { label: string; onClick: () => void },
  ) => void
}) {
  const [tab, setTab] = useState<HubTab>('connections')
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)

  const [capabilities, setCapabilities] = useState<ConnectorCapability[]>(FALLBACK_CAPABILITIES)
  const [connections, setConnections] = useState<ConnectionDTO[]>([])
  const [schedulerPaused, setSchedulerPaused] = useState(false)
  const [activeRunsCount, setActiveRunsCount] = useState(0)
  const [secretBackend, setSecretBackend] = useState<string>('dpapi')
  const [runs, setRuns] = useState<SyncRunDTO[]>([])
  const [historyFilterConnId, setHistoryFilterConnId] = useState<string>('')

  // Vault targets & runs
  const [vaultTargets, setVaultTargets] = useState<VaultTargetDTO[]>([])
  const [vaultRuns, setVaultRuns] = useState<VaultRunDTO[]>([])
  const [vaultName, setVaultName] = useState('')
  const [vaultDestDir, setVaultDestDir] = useState('')
  const [vaultSchedule, setVaultSchedule] = useState(1440)
  const [vaultIncludeMedia, setVaultIncludeMedia] = useState(true)
  const [vaultKeepSnapshots, setVaultKeepSnapshots] = useState(5)
  const [vaultSubmitting, setVaultSubmitting] = useState(false)
  const [vaultBusyId, setVaultBusyId] = useState<number | null>(null)
  const [confirmDeleteVaultId, setConfirmDeleteVaultId] = useState<number | null>(null)

  // Quick-add watched folder state
  const [folderPath, setFolderPath] = useState('')
  const [folderName, setFolderName] = useState('')
  const [folderHint, setFolderHint] = useState('')
  const [folderRecursive, setFolderRecursive] = useState(true)
  const [folderSchedule, setFolderSchedule] = useState(15)
  const [folderAdding, setFolderAdding] = useState(false)

  // Drawer state
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [drawerMode, setDrawerMode] = useState<'create' | 'edit'>('create')
  const [drawerInitialType, setDrawerInitialType] = useState<string | null>(null)
  const [editingConn, setEditingConn] = useState<ConnectionDTO | null>(null)

  // Per-connection action spinners & inline delete confirmation
  const [syncingIds, setSyncingIds] = useState<Set<number>>(new Set())
  const [testingIds, setTestingIds] = useState<Set<number>>(new Set())
  const [schedulerBusy, setSchedulerBusy] = useState(false)
  const [confirmDeleteConnId, setConfirmDeleteConnId] = useState<number | null>(null)

  const prevRunningRef = useRef<boolean>(false)

  const refreshAll = useCallback(
    async (silent = false) => {
      if (!silent) {
        setLoading(true)
        setLoadError(null)
      }
      try {
        const [capsRes, connsRes, runsRes, vaultRes] = await Promise.all([
          api.fetchConnectors().catch(() => null),
          api.fetchConnections(),
          api.fetchSyncRuns({ limit: 50 }).catch(() => ({ runs: [] })),
          api.fetchVaultTargets().catch(() => ({ targets: [], recent_runs: [] })),
        ])
        if (capsRes?.connectors && capsRes.connectors.length > 0) {
          setCapabilities(capsRes.connectors)
        }
        setConnections(connsRes.connections || [])
        setSchedulerPaused(Boolean(connsRes.scheduler?.paused))
        setActiveRunsCount(Number(connsRes.scheduler?.active_runs || 0))
        if (connsRes.scheduler?.secret_backend) {
          setSecretBackend(connsRes.scheduler.secret_backend)
        }
        setRuns(runsRes.runs || [])
        setVaultTargets(vaultRes.targets || [])
        setVaultRuns(vaultRes.recent_runs || [])

        const nowRunning =
          Number(connsRes.scheduler?.active_runs || 0) > 0 ||
          (connsRes.connections || []).some((c) => c.is_running) ||
          (runsRes.runs || []).some((r) => r.status === 'running') ||
          (vaultRes.targets || []).some((t) => t.is_running)

        if (prevRunningRef.current && !nowRunning) {
          void onDataChanged?.()
        }
        prevRunningRef.current = nowRunning
      } catch (err) {
        if (!silent) {
          setLoadError((err as Error).message || 'Не удалось загрузить данные подключений')
        }
      } finally {
        if (!silent) setLoading(false)
      }
    },
    [onDataChanged],
  )

  useEffect(() => {
    void refreshAll(false)
  }, [refreshAll])

  const anyRunning = useMemo(
    () =>
      activeRunsCount > 0 ||
      syncingIds.size > 0 ||
      connections.some((c) => c.is_running) ||
      runs.some((r) => r.status === 'running') ||
      vaultTargets.some((t) => t.is_running) ||
      vaultRuns.some((r) => r.status === 'running'),
    [activeRunsCount, syncingIds, connections, runs, vaultTargets, vaultRuns],
  )

  // Live poll while any sync or vault backup is running
  useEffect(() => {
    if (!anyRunning) return
    const id = window.setInterval(() => {
      void refreshAll(true)
    }, 2200)
    return () => window.clearInterval(id)
  }, [anyRunning, refreshAll])

  const localConnections = useMemo(
    () =>
      connections.filter(
        (c) => c.connector_type === 'folder_watch' || c.connector_type === 'viber_db',
      ),
    [connections],
  )

  const apiConnections = useMemo(
    () =>
      connections.filter(
        (c) => c.connector_type !== 'folder_watch' && c.connector_type !== 'viber_db',
      ),
    [connections],
  )

  const folderConnections = useMemo(
    () => connections.filter((c) => c.connector_type === 'folder_watch'),
    [connections],
  )

  const filteredRuns = useMemo(() => {
    if (!historyFilterConnId) return runs
    const idNum = Number(historyFilterConnId)
    return runs.filter((r) => r.connection_id === idNum)
  }, [runs, historyFilterConnId])

  const enabledCount = useMemo(() => connections.filter((c) => c.enabled).length, [connections])

  function openCreateDrawer(connectorType: string | null = null) {
    setDrawerMode('create')
    setEditingConn(null)
    setDrawerInitialType(connectorType)
    setDrawerOpen(true)
  }

  function openEditDrawer(conn: ConnectionDTO) {
    setDrawerMode('edit')
    setEditingConn(conn)
    setDrawerInitialType(conn.connector_type)
    setDrawerOpen(true)
  }

  async function handleControlScheduler(action: 'pause' | 'resume' | 'sync_all') {
    if (schedulerBusy) return
    setSchedulerBusy(true)
    try {
      const res = await api.controlScheduler(action)
      setSchedulerPaused(Boolean(res.paused))
      if (action === 'sync_all') {
        const count = res.triggered_ids?.length ?? enabledCount
        onNotify(
          count > 0
            ? `Запущена синхронизация (${count})`
            : 'Нет активных подключений для синхронизации',
          'info',
        )
      } else {
        onNotify(
          res.paused ? 'Планировщик автобэкапа поставлен на паузу' : 'Планировщик автобэкапа возобновлён',
          'info',
        )
      }
      await refreshAll(true)
      onConnectionsChanged?.()
    } catch (err) {
      onNotify((err as Error).message || 'Не удалось изменить состояние планировщика', 'error')
    } finally {
      setSchedulerBusy(false)
    }
  }

  async function handleSyncOne(conn: ConnectionDTO) {
    if (syncingIds.has(conn.id)) return
    setSyncingIds((prev) => new Set(prev).add(conn.id))
    try {
      await api.syncConnection(conn.id)
      onNotify(`Запущена синхронизация «${conn.name}»`, 'info')
      await refreshAll(true)
      onConnectionsChanged?.()
    } catch (err) {
      onNotify((err as Error).message || 'Не удалось запустить синхронизацию', 'error')
    } finally {
      setSyncingIds((prev) => {
        const next = new Set(prev)
        next.delete(conn.id)
        return next
      })
    }
  }

  async function handleToggleEnabled(conn: ConnectionDTO) {
    try {
      await api.updateConnection(conn.id, { enabled: !conn.enabled })
      onNotify(
        conn.enabled ? `Подключение «${conn.name}» на паузе` : `Подключение «${conn.name}» включено`,
        'info',
      )
      await refreshAll(true)
      onConnectionsChanged?.()
    } catch (err) {
      onNotify((err as Error).message || 'Не удалось обновить подключение', 'error')
    }
  }

  async function handleTestOne(conn: ConnectionDTO) {
    if (testingIds.has(conn.id)) return
    setTestingIds((prev) => new Set(prev).add(conn.id))
    try {
      const res = await api.testConnection(conn.id)
      if (res.ok) {
        onNotify(
          `«${conn.name}»: ${typeof res.account_info === 'string' ? res.account_info : res.message || 'подключение работает'}`,
          'success',
        )
      } else {
        onNotify(`«${conn.name}»: ${res.error || 'ошибка проверки'}`, 'error')
      }
    } catch (err) {
      onNotify((err as Error).message || 'Ошибка проверки подключения', 'error')
    } finally {
      setTestingIds((prev) => {
        const next = new Set(prev)
        next.delete(conn.id)
        return next
      })
    }
  }

  async function handleDeleteConn(conn: ConnectionDTO) {
    try {
      await api.deleteConnection(conn.id)
      setConfirmDeleteConnId(null)
      onNotify(`Подключение «${conn.name}» удалено`, 'info')
      await refreshAll(true)
      onConnectionsChanged?.()
    } catch (err) {
      onNotify((err as Error).message || 'Не удалось удалить подключение', 'error')
    }
  }

  async function handleQuickAddFolder(e: React.FormEvent) {
    e.preventDefault()
    const cleanPath = folderPath.trim()
    if (!cleanPath || folderAdding) return
    setFolderAdding(true)
    try {
      const derivedName =
        folderName.trim() ||
        cleanPath.split(/[\\/]/).filter(Boolean).pop() ||
        'Наблюдаемая папка'
      await api.createConnection({
        platform: folderHint || 'generic',
        connector_type: 'folder_watch',
        name: derivedName,
        enabled: true,
        schedule_minutes: folderSchedule,
        config: {
          watch_dir: cleanPath,
          source_hint: folderHint,
          recursive: folderRecursive,
        },
      })
      setFolderPath('')
      setFolderName('')
      setFolderHint('')
      onNotify(`Папка «${derivedName}» добавлена под наблюдение`, 'success')
      await refreshAll(true)
      onConnectionsChanged?.()
    } catch (err) {
      onNotify((err as Error).message || 'Не удалось добавить наблюдаемую папку', 'error')
    } finally {
      setFolderAdding(false)
    }
  }

  async function handleCreateVaultTarget(e: React.FormEvent) {
    e.preventDefault()
    const cleanDir = vaultDestDir.trim()
    if (!cleanDir || vaultSubmitting) return
    setVaultSubmitting(true)
    try {
      const cleanName =
        vaultName.trim() ||
        cleanDir.split(/[\\/]/).filter(Boolean).pop() ||
        'Резервная копия архива'
      await api.createVaultTarget({
        name: cleanName,
        dest_dir: cleanDir,
        enabled: true,
        schedule_minutes: vaultSchedule,
        include_media: vaultIncludeMedia,
        keep_snapshots: Math.max(1, Math.min(100, Number(vaultKeepSnapshots) || 5)),
      })
      setVaultName('')
      setVaultDestDir('')
      onNotify(`Хранилище копий «${cleanName}» настроено`, 'success')
      await refreshAll(true)
    } catch (err) {
      onNotify((err as Error).message || 'Не удалось создать задачу копирования', 'error')
    } finally {
      setVaultSubmitting(false)
    }
  }

  async function handleRunVault(target: VaultTargetDTO) {
    if (vaultBusyId === target.id) return
    setVaultBusyId(target.id)
    try {
      await api.runVaultTarget(target.id)
      onNotify(`Создаём копию архива в «${target.name}»…`, 'info')
      await refreshAll(true)
    } catch (err) {
      onNotify((err as Error).message || 'Не удалось запустить копирование архива', 'error')
    } finally {
      setVaultBusyId(null)
    }
  }

  async function handleToggleVault(target: VaultTargetDTO) {
    try {
      await api.updateVaultTarget(target.id, { enabled: !target.enabled })
      await refreshAll(true)
    } catch (err) {
      onNotify((err as Error).message || 'Не удалось обновить расписание копирования', 'error')
    }
  }

  async function handleDeleteVault(target: VaultTargetDTO) {
    try {
      await api.deleteVaultTarget(target.id)
      setConfirmDeleteVaultId(null)
      onNotify(`Задача «${target.name}» удалена (созданные копии на диске сохранены)`, 'info')
      await refreshAll(true)
    } catch (err) {
      onNotify((err as Error).message || 'Не удалось удалить задачу', 'error')
    }
  }

  async function handleOpenFolder(pathStr: string) {
    if (!pathStr) return
    try {
      const res = await api.openSystemFolder(pathStr)
      if (!res.ok && res.error) onNotify(res.error, 'error')
    } catch (err) {
      onNotify((err as Error).message || 'Не удалось открыть папку', 'error')
    }
  }

  return (
    <div className="scroll-thin min-h-0 flex-1 overflow-y-auto">
      <PageHead
        title="Подключения и автобэкап"
        lead="Подключайте аккаунты, ботов, локальные базы и папки облачных дисков для автоматического пополнения архива. Токены шифруются локально (Windows DPAPI) и не покидают компьютер."
        aside={
          <div className="flex flex-wrap items-center gap-2">
            {connections.length > 0 && (
              <>
                <Button
                  variant="quiet"
                  size="sm"
                  disabled={schedulerBusy}
                  onClick={() => void handleControlScheduler(schedulerPaused ? 'resume' : 'pause')}
                >
                  {schedulerPaused ? <Play size={14} /> : <Pause size={14} />}
                  {schedulerPaused ? 'Возобновить' : 'Пауза'}
                </Button>
                <Button
                  variant="line"
                  size="sm"
                  disabled={schedulerBusy || enabledCount === 0}
                  onClick={() => void handleControlScheduler('sync_all')}
                >
                  <RefreshCw size={14} className={anyRunning ? 'animate-spin' : ''} />
                  Синхронизировать всё
                </Button>
              </>
            )}
            <Button
              size="sm"
              data-testid="btn-add-connection"
              onClick={() => openCreateDrawer(null)}
            >
              <Plus size={15} /> Добавить подключение
            </Button>
          </div>
        }
      />

      {/* Подвкладки */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-rule px-5 sm:px-8 lg:px-10">
        <div role="tablist" className="flex gap-6 overflow-x-auto">
          {HUB_TABS.map((t) => {
            const count =
              t.id === 'connections'
                ? connections.length
                : t.id === 'folders'
                  ? folderConnections.length
                  : t.id === 'vault'
                    ? vaultTargets.length
                    : runs.length
            return (
              <button
                key={t.id}
                role="tab"
                type="button"
                aria-selected={tab === t.id}
                onClick={() => setTab(t.id)}
                className={`-mb-px shrink-0 cursor-pointer border-b-2 py-3 text-[14px] whitespace-nowrap transition-colors duration-150 ${
                  tab === t.id ? 'border-accent font-medium text-ink' : 'border-transparent text-ink-2 hover:text-ink'
                }`}
              >
                {t.label}
                {count > 0 && <span className="ml-1.5 text-[12px] text-ink-3">{count}</span>}
              </button>
            )
          })}
        </div>

        <div className="hidden items-center gap-2 py-2 text-[12px] text-ink-3 sm:flex">
          <ShieldCheck size={14} className="text-ok" />
          <span>
            Хранилище секретов: <strong className="font-medium text-ink-2">{secretBackend.toUpperCase()}</strong>
          </span>
          {anyRunning && (
            <span className="ml-2 inline-flex items-center gap-1.5 rounded-full bg-accent-soft px-2.5 py-0.5 text-accent">
              <span className="cbk-pulse-dot size-1.5 rounded-full bg-current" />
              Идёт синхронизация
            </span>
          )}
        </div>
      </div>

      <div className="mx-auto max-w-[1040px] px-5 py-8 sm:px-8 lg:px-10">
        {loading ? (
          <div className="py-16 text-center text-[14px] text-ink-3">Загрузка подключений…</div>
        ) : loadError ? (
          <div className="rounded-2xl border border-accent/40 bg-accent-soft p-6">
            <div className="flex items-start gap-3">
              <AlertTriangle size={19} className="mt-0.5 shrink-0 text-accent" />
              <div>
                <p className="font-serif text-[18px]">Сервер подключений пока недоступен</p>
                <p className="mt-1 text-[13.5px] text-ink-2">{loadError}</p>
                <Button variant="line" size="sm" className="mt-4" onClick={() => void refreshAll(false)}>
                  Попробовать снова
                </Button>
              </div>
            </div>
          </div>
        ) : tab === 'connections' ? (
          connections.length === 0 ? (
            /* Пустое состояние — быстрое подключение в 2 клика */
            <div>
              <div className="max-w-xl">
                <h2 className="font-serif text-[26px] leading-snug font-medium">
                  Настройте первый источник автобэкапа
                </h2>
                <p className="mt-2 text-[14.5px] leading-relaxed text-ink-2">
                  Пока ни одно подключение не активно — приложение работает полностью офлайн. Выберите папку
                  облачного диска, локальную базу мессенджера или подключите API нужной платформы.
                </p>
              </div>

              <div className="mt-7 grid gap-4 sm:grid-cols-2">
                <QuickConnectCard
                  icon={FolderOpen}
                  badge="Универсально · офлайн"
                  title="Папка или облачный диск"
                  desc="Автоматически импортирует экспорты WhatsApp, Telegram, VK, Discord, Instagram и др., попадающие в выбранную папку."
                  onClick={() => openCreateDrawer('folder_watch')}
                />
                <QuickConnectCard
                  icon={Plug}
                  badge="Telegram Bot / MTProto"
                  title="Telegram"
                  desc="Автосохранение групп и каналов через Bot API без сторонних пакетов либо личных чатов через опциональный MTProto."
                  onClick={() => openCreateDrawer('telegram_bot')}
                />
                <QuickConnectCard
                  icon={Globe}
                  badge="Discord · VK · Slack"
                  title="Соцсети и рабочие чаты"
                  desc="Инкрементальный сбор истории по курсору из ВКонтакте, Discord и Slack с защищённым локальным хранением токенов."
                  onClick={() => openCreateDrawer(null)}
                />
                <QuickConnectCard
                  icon={Database}
                  badge="Локально · только чтение"
                  title="Viber Desktop (viber.db)"
                  desc="Считывает локальную базу Viber Desktop на компьютере и аккуратно догружает новые сообщения по расписанию."
                  onClick={() => openCreateDrawer('viber_db')}
                />
              </div>
            </div>
          ) : (
            <div className="space-y-9">
              {localConnections.length > 0 && (
                <section>
                  <h2 className="mb-3 font-serif text-[19px] font-medium">Локальные источники</h2>
                  <div className="space-y-3">
                    {localConnections.map((conn) => (
                      <ConnectionCard
                        key={conn.id}
                        conn={conn}
                        customPlatforms={customPlatforms}
                        syncing={syncingIds.has(conn.id)}
                        testing={testingIds.has(conn.id)}
                        confirmDelete={confirmDeleteConnId === conn.id}
                        onSync={() => void handleSyncOne(conn)}
                        onToggle={() => void handleToggleEnabled(conn)}
                        onTest={() => void handleTestOne(conn)}
                        onEdit={() => openEditDrawer(conn)}
                        onRequestDelete={() => setConfirmDeleteConnId(conn.id)}
                        onCancelDelete={() => setConfirmDeleteConnId(null)}
                        onConfirmDelete={() => void handleDeleteConn(conn)}
                      />
                    ))}
                  </div>
                </section>
              )}

              {apiConnections.length > 0 && (
                <section>
                  <h2 className="mb-3 font-serif text-[19px] font-medium">Аккаунты, боты и API</h2>
                  <div className="space-y-3">
                    {apiConnections.map((conn) => (
                      <ConnectionCard
                        key={conn.id}
                        conn={conn}
                        customPlatforms={customPlatforms}
                        syncing={syncingIds.has(conn.id)}
                        testing={testingIds.has(conn.id)}
                        confirmDelete={confirmDeleteConnId === conn.id}
                        onSync={() => void handleSyncOne(conn)}
                        onToggle={() => void handleToggleEnabled(conn)}
                        onTest={() => void handleTestOne(conn)}
                        onEdit={() => openEditDrawer(conn)}
                        onRequestDelete={() => setConfirmDeleteConnId(conn.id)}
                        onCancelDelete={() => setConfirmDeleteConnId(null)}
                        onConfirmDelete={() => void handleDeleteConn(conn)}
                      />
                    ))}
                  </div>
                </section>
              )}
            </div>
          )
        ) : tab === 'folders' ? (
          /* Вкладка: Наблюдаемые папки */
          <div className="grid gap-10 lg:grid-cols-[1fr_340px]">
            <div className="min-w-0">
              <h2 className="font-serif text-[20px] font-medium">Активные папки наблюдения</h2>
              <p className="mt-1 text-[13.5px] text-ink-2">
                Любой экспорт (.zip, .txt, .json, .html, .csv), положенный в эти папки, автоматически попадёт в
                архив без дубликатов.
              </p>

              {folderConnections.length === 0 ? (
                <div className="mt-6 rounded-2xl border border-dashed border-rule-2 bg-sheet px-6 py-10 text-center">
                  <FolderOpen size={28} strokeWidth={1.5} className="mx-auto text-ink-3" />
                  <p className="mt-3 font-serif text-[18px]">Пока нет наблюдаемых папок</p>
                  <p className="mt-1 text-[13px] text-ink-2">
                    Укажите папку справа — например, папку синхронизации Яндекс Диска, Google Диска или OneDrive.
                  </p>
                </div>
              ) : (
                <ul className="mt-5 space-y-3">
                  {folderConnections.map((fc) => {
                    const watchDir = String(fc.config?.watch_dir || '')
                    const recursive = Boolean(fc.config?.recursive ?? true)
                    const busy = syncingIds.has(fc.id) || Boolean(fc.is_running)
                    return (
                      <li
                        key={fc.id}
                        className="rounded-xl border border-rule bg-sheet p-4 shadow-[0_1px_0_var(--rule)]"
                      >
                        <div className="flex flex-wrap items-start justify-between gap-3">
                          <div className="min-w-0 flex-1">
                            <div className="flex flex-wrap items-center gap-2">
                              <span className="text-[14.5px] font-medium">{fc.name}</span>
                              <SourceMark
                                source={String(fc.config?.source_hint || fc.platform || 'generic')}
                                customPlatforms={customPlatforms}
                                variant="pill"
                                compact
                              />
                              {recursive && (
                                <span className="rounded bg-sheet-2 px-1.5 py-0.5 text-[11px] text-ink-3">
                                  + подпапки
                                </span>
                              )}
                            </div>
                            <div className="mt-1 truncate font-mono text-[12.5px] text-ink-2" title={watchDir}>
                              {watchDir || 'Путь не указан'}
                            </div>
                            <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px] text-ink-3">
                              <span>{formatSchedule(fc.schedule_minutes)}</span>
                              {fc.last_success_at && (
                                <span>· Проверено: {formatIsoDateTime(fc.last_success_at)}</span>
                              )}
                              {(fc.total_synced_messages ?? 0) > 0 && (
                                <span>· Сохранено: {formatMessagesCount(fc.total_synced_messages ?? 0)}</span>
                              )}
                            </div>
                          </div>
                          <div className="flex flex-wrap items-center gap-1.5">
                            <Button
                              variant="line"
                              size="sm"
                              disabled={busy}
                              onClick={() => void handleSyncOne(fc)}
                            >
                              <RefreshCw size={13} className={busy ? 'animate-spin' : ''} />
                              Проверить сейчас
                            </Button>
                            {watchDir && (
                              <Button
                                variant="quiet"
                                size="sm"
                                onClick={() => void handleOpenFolder(watchDir)}
                              >
                                <FolderOpen size={13} /> Открыть
                              </Button>
                            )}
                            <Button variant="quiet" size="sm" onClick={() => openEditDrawer(fc)}>
                              <Settings size={13} />
                            </Button>
                          </div>
                        </div>
                      </li>
                    )
                  })}
                </ul>
              )}
            </div>

            {/* Быстрая форма добавления папки */}
            <aside className="self-start rounded-2xl border border-rule bg-sheet p-5">
              <h3 className="font-serif text-[18px] font-medium">Добавить папку</h3>
              <form onSubmit={handleQuickAddFolder} className="mt-4 space-y-3.5">
                <label className="block">
                  <span className="text-[12px] text-ink-3">Путь к папке *</span>
                  <input
                    value={folderPath}
                    onChange={(e) => setFolderPath(e.target.value)}
                    placeholder="C:\Users\Name\OneDrive\Exports"
                    className="mt-1 h-9 w-full rounded-lg border border-rule bg-paper px-2.5 font-mono text-[12.5px] text-ink outline-none focus:border-accent placeholder:font-sans placeholder:text-ink-3"
                  />
                </label>
                <label className="block">
                  <span className="text-[12px] text-ink-3">Название (опц.)</span>
                  <input
                    value={folderName}
                    onChange={(e) => setFolderName(e.target.value)}
                    placeholder="Экспорты с телефона"
                    className="mt-1 h-9 w-full rounded-lg border border-rule bg-paper px-2.5 text-[13px] text-ink outline-none focus:border-accent placeholder:text-ink-3"
                  />
                </label>
                <label className="block">
                  <span className="text-[12px] text-ink-3">Платформа</span>
                  <select
                    value={folderHint}
                    onChange={(e) => setFolderHint(e.target.value)}
                    className="mt-1 h-9 w-full rounded-lg border border-rule bg-paper px-2.5 text-[13px] text-ink outline-none focus:border-accent"
                  >
                    <option value="">Определять автоматически</option>
                    <option value="whatsapp">WhatsApp</option>
                    <option value="telegram">Telegram</option>
                    <option value="vk">ВКонтакте</option>
                    <option value="discord">Discord</option>
                    <option value="instagram">Instagram</option>
                    <option value="facebook">Messenger</option>
                    <option value="viber">Viber</option>
                    <option value="signal">Signal</option>
                    <option value="twitter">X (Twitter)</option>
                    <option value="slack">Slack</option>
                    <option value="ok">Одноклассники</option>
                  </select>
                </label>
                <label className="block">
                  <span className="text-[12px] text-ink-3">Интервал проверки</span>
                  <select
                    value={folderSchedule}
                    onChange={(e) => setFolderSchedule(Number(e.target.value))}
                    className="mt-1 h-9 w-full rounded-lg border border-rule bg-paper px-2.5 text-[13px] text-ink outline-none focus:border-accent"
                  >
                    <option value={15}>Каждые 15 минут</option>
                    <option value={60}>Каждый час</option>
                    <option value={360}>Каждые 6 часов</option>
                    <option value={1440}>Раз в сутки</option>
                    <option value={0}>Только вручную</option>
                  </select>
                </label>
                <label className="flex cursor-pointer items-center gap-2 text-[13px] text-ink-2">
                  <input
                    type="checkbox"
                    checked={folderRecursive}
                    onChange={(e) => setFolderRecursive(e.target.checked)}
                    className="size-4 accent-[var(--accent)]"
                  />
                  <span>Сканировать вложенные папки</span>
                </label>
                <Button type="submit" className="w-full" disabled={folderAdding || !folderPath.trim()}>
                  <Plus size={15} /> {folderAdding ? 'Добавляем…' : 'Добавить папку'}
                </Button>
              </form>
            </aside>
          </div>
        ) : tab === 'vault' ? (
          /* Вкладка: Резервная копия архива (Local Archive Vault) */
          <div className="space-y-10">
            <div className="grid gap-10 lg:grid-cols-[1fr_360px]">
              <div className="min-w-0">
                <h2 className="font-serif text-[20px] font-medium">Хранилища резервных копий</h2>
                <p className="mt-1 text-[13.5px] text-ink-2">
                  Регулярные WAL-безопасные снимки базы <code className="msg-inline-code">archive.db</code> и
                  инкрементальное зеркало медиафайлов на внешний диск, NAS или в синхронизируемую папку.
                </p>

                {vaultTargets.length === 0 ? (
                  <div className="mt-6 rounded-2xl border border-dashed border-rule-2 bg-sheet px-6 py-10 text-center">
                    <HardDrive size={28} strokeWidth={1.5} className="mx-auto text-ink-3" />
                    <p className="mt-3 font-serif text-[18px]">Автокопирование архива ещё не настроено</p>
                    <p className="mt-1 text-[13px] text-ink-2">
                      Добавьте целевую папку справа — копируются только новые медиафайлы, старые снимки ротируются
                      автоматически.
                    </p>
                  </div>
                ) : (
                  <ul className="mt-5 space-y-3">
                    {vaultTargets.map((t) => {
                      const running = vaultBusyId === t.id || Boolean(t.is_running)
                      return (
                        <li
                          key={t.id}
                          className="rounded-xl border border-rule bg-sheet p-4 shadow-[0_1px_0_var(--rule)]"
                        >
                          <div className="flex flex-wrap items-start justify-between gap-3">
                            <div className="min-w-0 flex-1">
                              <div className="flex flex-wrap items-center gap-2">
                                <span className="text-[15px] font-medium">{t.name}</span>
                                <span
                                  className={`rounded-full px-2 py-0.5 text-[11px] font-medium ${
                                    !t.enabled
                                      ? 'bg-sheet-2 text-ink-3'
                                      : t.last_status === 'error'
                                        ? 'bg-accent-soft text-accent'
                                        : 'bg-wa-soft text-ok'
                                  }`}
                                >
                                  {!t.enabled
                                    ? 'На паузе'
                                    : running
                                      ? 'Копирование…'
                                      : t.last_status === 'error'
                                        ? 'Ошибка'
                                        : 'Активно'}
                                </span>
                              </div>
                              <div className="mt-1 truncate font-mono text-[12.5px] text-ink-2" title={t.dest_dir}>
                                {t.dest_dir}
                              </div>
                              <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px] text-ink-3">
                                <span>{formatSchedule(t.schedule_minutes)}</span>
                                <span>· Хранить: {t.keep_snapshots} снимк.</span>
                                <span>· {t.include_media ? 'База + медиа' : 'Только база'}</span>
                                {t.last_run_at && (
                                  <span>· Последняя: {formatIsoDateTime(t.last_run_at)}</span>
                                )}
                                {t.last_size_bytes != null && t.last_size_bytes > 0 && (
                                  <span>· {formatBytes(t.last_size_bytes)}</span>
                                )}
                              </div>
                              {t.last_error && (
                                <p className="mt-2 text-[12.5px] text-accent">{t.last_error}</p>
                              )}
                            </div>

                            <div className="flex flex-wrap items-center gap-1.5">
                              <Button
                                variant="line"
                                size="sm"
                                disabled={running}
                                onClick={() => void handleRunVault(t)}
                              >
                                <RefreshCw size={13} className={running ? 'animate-spin' : ''} />
                                Создать копию сейчас
                              </Button>
                              <Button
                                variant="quiet"
                                size="sm"
                                onClick={() => void handleOpenFolder(t.dest_dir)}
                              >
                                <FolderOpen size={13} />
                              </Button>
                              <Button
                                variant="quiet"
                                size="sm"
                                title={t.enabled ? 'Поставить на паузу' : 'Включить'}
                                onClick={() => void handleToggleVault(t)}
                              >
                                {t.enabled ? <Pause size={13} /> : <Play size={13} />}
                              </Button>
                              {confirmDeleteVaultId === t.id ? (
                                <div className="flex items-center gap-1">
                                  <Button
                                    size="sm"
                                    onClick={() => void handleDeleteVault(t)}
                                  >
                                    Удалить
                                  </Button>
                                  <Button
                                    variant="quiet"
                                    size="sm"
                                    onClick={() => setConfirmDeleteVaultId(null)}
                                  >
                                    Нет
                                  </Button>
                                </div>
                              ) : (
                                <Button
                                  variant="quiet"
                                  size="sm"
                                  aria-label="Удалить задачу копирования"
                                  onClick={() => setConfirmDeleteVaultId(t.id)}
                                >
                                  <Trash2 size={13} />
                                </Button>
                              )}
                            </div>
                          </div>
                        </li>
                      )
                    })}
                  </ul>
                )}
              </div>

              <aside className="self-start rounded-2xl border border-rule bg-sheet p-5">
                <h3 className="font-serif text-[18px] font-medium">Новое хранилище копий</h3>
                <form onSubmit={handleCreateVaultTarget} className="mt-4 space-y-3.5">
                  <label className="block">
                    <span className="text-[12px] text-ink-3">Название</span>
                    <input
                      value={vaultName}
                      onChange={(e) => setVaultName(e.target.value)}
                      placeholder="Внешний диск / Облачная папка"
                      className="mt-1 h-9 w-full rounded-lg border border-rule bg-paper px-2.5 text-[13px] text-ink outline-none focus:border-accent placeholder:text-ink-3"
                    />
                  </label>
                  <label className="block">
                    <span className="text-[12px] text-ink-3">Папка назначения *</span>
                    <input
                      value={vaultDestDir}
                      onChange={(e) => setVaultDestDir(e.target.value)}
                      placeholder="E:\Backups\ChatBK_Vault"
                      className="mt-1 h-9 w-full rounded-lg border border-rule bg-paper px-2.5 font-mono text-[12.5px] text-ink outline-none focus:border-accent placeholder:font-sans placeholder:text-ink-3"
                    />
                  </label>
                  <div className="grid grid-cols-2 gap-3">
                    <label className="block">
                      <span className="text-[12px] text-ink-3">Расписание</span>
                      <select
                        value={vaultSchedule}
                        onChange={(e) => setVaultSchedule(Number(e.target.value))}
                        className="mt-1 h-9 w-full rounded-lg border border-rule bg-paper px-2 text-[13px] text-ink outline-none focus:border-accent"
                      >
                        {VAULT_SCHEDULES.map((s) => (
                          <option key={s.value} value={s.value}>
                            {s.label}
                          </option>
                        ))}
                      </select>
                    </label>
                    <label className="block">
                      <span className="text-[12px] text-ink-3">Хранить копий</span>
                      <input
                        type="number"
                        min={1}
                        max={100}
                        value={vaultKeepSnapshots}
                        onChange={(e) => setVaultKeepSnapshots(Number(e.target.value))}
                        className="mt-1 h-9 w-full rounded-lg border border-rule bg-paper px-2.5 text-[13px] text-ink outline-none focus:border-accent"
                      />
                    </label>
                  </div>
                  <label className="flex cursor-pointer items-center gap-2 text-[13px] text-ink-2">
                    <input
                      type="checkbox"
                      checked={vaultIncludeMedia}
                      onChange={(e) => setVaultIncludeMedia(e.target.checked)}
                      className="size-4 accent-[var(--accent)]"
                    />
                    <span>Включать медиафайлы (инкрементально)</span>
                  </label>
                  <Button
                    type="submit"
                    className="w-full"
                    disabled={vaultSubmitting || !vaultDestDir.trim()}
                  >
                    <HardDrive size={15} /> {vaultSubmitting ? 'Сохраняем…' : 'Сохранить хранилище'}
                  </Button>
                </form>
              </aside>
            </div>

            {vaultRuns.length > 0 && (
              <section>
                <h3 className="border-b border-rule pb-2 font-serif text-[18px] font-medium">
                  Последние снимки архива
                </h3>
                <table className="w-full text-left text-[13px]">
                  <thead className="text-[12px] text-ink-3">
                    <tr className="border-b border-rule">
                      <th className="py-2 font-normal">Когда</th>
                      <th className="py-2 font-normal">Хранилище</th>
                      <th className="py-2 font-normal">Статус</th>
                      <th className="hidden py-2 text-right font-normal sm:table-cell">База</th>
                      <th className="py-2 text-right font-normal">Медиа</th>
                    </tr>
                  </thead>
                  <tbody>
                    {vaultRuns.map((vr) => (
                      <tr key={vr.id} className="border-b border-rule">
                        <td className="py-2.5 pr-3 whitespace-nowrap text-ink-2">
                          {formatIsoDateTime(vr.started_at)}
                        </td>
                        <td className="py-2.5 pr-3 font-medium">
                          <div>{vr.target_name || `Хранилище #${vr.target_id}`}</div>
                          {vr.error_message && (
                            <div className="text-[12px] font-normal text-accent">{vr.error_message}</div>
                          )}
                        </td>
                        <td className="py-2.5 pr-3">
                          <RunStatusBadge status={vr.status} />
                        </td>
                        <td className="hidden py-2.5 pr-3 text-right whitespace-nowrap text-ink-2 sm:table-cell">
                          {formatBytes(vr.db_bytes)}
                        </td>
                        <td className="py-2.5 text-right whitespace-nowrap text-ink-2">
                          +{formatNumber(vr.media_files_copied)} / проп. {formatNumber(vr.media_files_skipped)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </section>
            )}
          </div>
        ) : (
          /* Вкладка: Журнал синхронизаций */
          <div>
            <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-center gap-2">
                <select
                  value={historyFilterConnId}
                  onChange={(e) => setHistoryFilterConnId(e.target.value)}
                  aria-label="Фильтр журнала по подключению"
                  className="h-9 rounded-lg border border-rule bg-sheet px-3 text-[13px] text-ink outline-none focus:border-accent"
                >
                  <option value="">Все подключения</option>
                  {connections.map((c) => (
                    <option key={c.id} value={String(c.id)}>
                      {c.name}
                    </option>
                  ))}
                </select>
              </div>
              <Button variant="quiet" size="sm" onClick={() => void refreshAll(true)}>
                <RefreshCw size={14} /> Обновить
              </Button>
            </div>

            {filteredRuns.length === 0 ? (
              <p className="py-10 text-[14px] text-ink-3">Журнал синхронизаций пока пуст.</p>
            ) : (
              <table className="w-full text-left text-[13.5px]">
                <thead className="text-[12px] text-ink-3">
                  <tr className="border-b border-rule">
                    <th className="py-2 font-normal">Когда</th>
                    <th className="py-2 font-normal">Подключение</th>
                    <th className="hidden py-2 font-normal md:table-cell">Платформа</th>
                    <th className="py-2 font-normal">Статус</th>
                    <th className="py-2 text-right font-normal">Итог</th>
                    <th className="py-2 text-right font-normal" />
                  </tr>
                </thead>
                <tbody>
                  {filteredRuns.map((r) => {
                    const connObj = connections.find((c) => c.id === r.connection_id)
                    return (
                      <tr key={r.id} className="border-b border-rule align-top">
                        <td className="py-3 pr-3 whitespace-nowrap text-ink-2">
                          {formatIsoDateTime(r.started_at)}
                        </td>
                        <td className="py-3 pr-3">
                          <div className="font-medium">
                            {r.connection_name || connObj?.name || `Подключение #${r.connection_id}`}
                          </div>
                          {r.error_message && (
                            <details className="mt-1 text-[12px]">
                              <summary className="cursor-pointer text-accent">Подробнее об ошибке</summary>
                              <p className="mt-1 max-w-md font-mono text-[11.5px] text-ink-2">
                                {r.error_message}
                              </p>
                            </details>
                          )}
                        </td>
                        <td className="hidden py-3 pr-3 md:table-cell">
                          <SourceMark
                            source={r.platform || connObj?.platform || 'generic'}
                            customPlatforms={customPlatforms}
                            showDot
                          />
                        </td>
                        <td className="py-3 pr-3 whitespace-nowrap">
                          <RunStatusBadge status={r.status} />
                        </td>
                        <td className="py-3 pr-3 text-right text-[12.5px] whitespace-nowrap text-ink-2">
                          +{formatNumber(r.added_messages)} сообщ.
                          <div className="text-[11.5px] text-ink-3">
                            дубл. {formatNumber(r.skipped_duplicates)} · медиа {formatNumber(r.media_saved)}
                          </div>
                        </td>
                        <td className="py-3 text-right">
                          {connObj && (
                            <button
                              type="button"
                              onClick={() => void handleSyncOne(connObj)}
                              title="Повторить синхронизацию"
                              className="inline-flex cursor-pointer items-center gap-1 rounded-md px-2 py-1 text-[12px] text-ink-2 hover:bg-sheet-2 hover:text-accent"
                            >
                              <RotateCcw size={12} /> Повторить
                            </button>
                          )}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            )}
          </div>
        )}
      </div>

      <ConnectorDrawer
        open={drawerOpen}
        mode={drawerMode}
        capabilities={capabilities}
        initialConnectorType={drawerInitialType}
        editingConnection={editingConn}
        customPlatforms={customPlatforms}
        onClose={() => setDrawerOpen(false)}
        onSaved={() => {
          void refreshAll(true)
          onConnectionsChanged?.()
        }}
        onNotify={onNotify}
      />
    </div>
  )
}

function QuickConnectCard({
  icon: Icon,
  badge,
  title,
  desc,
  onClick,
}: {
  icon: React.ElementType
  badge: string
  title: string
  desc: string
  onClick: () => void
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className="flex cursor-pointer flex-col items-start rounded-2xl border border-rule bg-sheet p-5 text-left transition-colors duration-150 hover:border-accent"
    >
      <div className="flex w-full items-center justify-between gap-2">
        <span className="grid size-9 place-items-center rounded-lg bg-accent-soft text-accent">
          <Icon size={18} strokeWidth={1.7} />
        </span>
        <span className="rounded-full bg-sheet-2 px-2.5 py-0.5 text-[11px] text-ink-3">{badge}</span>
      </div>
      <h3 className="mt-4 font-serif text-[19px] font-medium text-ink">{title}</h3>
      <p className="mt-1.5 text-[13px] leading-relaxed text-ink-2">{desc}</p>
      <span className="mt-4 text-[13px] font-medium text-accent">Настроить →</span>
    </button>
  )
}

function ConnectionCard({
  conn,
  customPlatforms,
  syncing,
  testing,
  confirmDelete,
  onSync,
  onToggle,
  onTest,
  onEdit,
  onRequestDelete,
  onCancelDelete,
  onConfirmDelete,
}: {
  conn: ConnectionDTO
  customPlatforms: PlatformMeta[]
  syncing: boolean
  testing: boolean
  confirmDelete: boolean
  onSync: () => void
  onToggle: () => void
  onTest: () => void
  onEdit: () => void
  onRequestDelete: () => void
  onCancelDelete: () => void
  onConfirmDelete: () => void
}) {
  const isBusy = syncing || Boolean(conn.is_running)
  const pathPreview = String(conn.config?.watch_dir || conn.config?.db_path || conn.config?.feed_url || '')

  return (
    <article className="rounded-xl border border-rule bg-sheet p-4 shadow-[0_1px_0_var(--rule)] sm:p-5">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <SourceMark source={conn.platform} customPlatforms={customPlatforms} variant="pill" showDot />
            <h3 className="truncate text-[15.5px] font-medium text-ink">{conn.name}</h3>
            {isBusy ? (
              <span className="inline-flex items-center gap-1.5 rounded-full bg-accent-soft px-2 py-0.5 text-[11px] font-medium text-accent">
                <span className="cbk-pulse-dot size-1.5 rounded-full bg-current" />
                Синхронизация…
              </span>
            ) : !conn.enabled ? (
              <span className="rounded-full bg-sheet-2 px-2 py-0.5 text-[11px] text-ink-3">На паузе</span>
            ) : conn.last_error ? (
              <span className="rounded-full bg-accent-soft px-2 py-0.5 text-[11px] font-medium text-accent">
                Требует внимания
              </span>
            ) : (
              <span className="inline-flex items-center gap-1 rounded-full bg-wa-soft px-2 py-0.5 text-[11px] font-medium text-ok">
                <Check size={11} strokeWidth={2.4} /> Активно
              </span>
            )}
          </div>

          <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[12.5px] text-ink-3">
            <span className="inline-flex items-center gap-1">
              <Clock size={12} /> {formatSchedule(conn.schedule_minutes)}
            </span>
            {conn.has_secret && (
              <span className="inline-flex items-center gap-1 text-ink-2">
                <KeyRound size={12} className="text-ok" />
                Токен защищён ({conn.secret_backend?.toUpperCase() || 'DPAPI'}
                {conn.secret_hint ? ` · ${conn.secret_hint}` : ''})
              </span>
            )}
            {pathPreview && (
              <span className="max-w-[300px] truncate font-mono text-[12px] text-ink-2" title={pathPreview}>
                {pathPreview}
              </span>
            )}
          </div>

          <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px] text-ink-3">
            {conn.last_success_at ? (
              <span>Последний синк: {formatIsoDateTime(conn.last_success_at)}</span>
            ) : (
              <span>Ещё не синхронизировалось</span>
            )}
            {(conn.total_synced_messages ?? 0) > 0 && (
              <span>· Всего: {formatMessagesCount(conn.total_synced_messages ?? 0)}</span>
            )}
            {conn.next_run_at && conn.enabled && conn.schedule_minutes > 0 && (
              <span>· Следующий: {formatIsoDateTime(conn.next_run_at)}</span>
            )}
          </div>

          {isBusy && (
            <div className="mt-3 h-1 max-w-sm overflow-hidden rounded-full bg-sheet-2">
              <div className="progress-indeterminate h-full rounded-full bg-accent" />
            </div>
          )}

          {conn.last_error && (
            <div className="mt-2.5 flex items-start gap-1.5 text-[12.5px] text-accent">
              <AlertTriangle size={14} className="mt-0.5 shrink-0" />
              <span>{conn.last_error}</span>
            </div>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          <Button variant="line" size="sm" disabled={isBusy} onClick={onSync}>
            <RefreshCw size={13} className={isBusy ? 'animate-spin' : ''} />
            Синхронизировать
          </Button>
          <Button variant="quiet" size="sm" onClick={onToggle} title={conn.enabled ? 'Пауза' : 'Включить'}>
            {conn.enabled ? <Pause size={14} /> : <Play size={14} />}
          </Button>
          <Button variant="quiet" size="sm" disabled={testing} onClick={onTest}>
            {testing ? 'Тест…' : 'Тест'}
          </Button>
          <Button variant="quiet" size="sm" onClick={onEdit} aria-label="Настроить подключение">
            <Settings size={14} />
          </Button>
          {confirmDelete ? (
            <div className="flex items-center gap-1">
              <Button size="sm" onClick={onConfirmDelete}>
                Удалить
              </Button>
              <Button variant="quiet" size="sm" onClick={onCancelDelete}>
                Отмена
              </Button>
            </div>
          ) : (
            <Button
              variant="quiet"
              size="sm"
              onClick={onRequestDelete}
              aria-label="Удалить подключение"
            >
              <Trash2 size={14} />
            </Button>
          )}
        </div>
      </div>
    </article>
  )
}

function RunStatusBadge({ status }: { status: string }) {
  if (status === 'success') {
    return (
      <span className="inline-flex items-center gap-1 rounded-full bg-wa-soft px-2 py-0.5 text-[11.5px] font-medium text-ok">
        <Check size={11} strokeWidth={2.4} /> Успешно
      </span>
    )
  }
  if (status === 'running') {
    return (
      <span className="inline-flex items-center gap-1.5 rounded-full bg-accent-soft px-2 py-0.5 text-[11.5px] font-medium text-accent">
        <span className="cbk-pulse-dot size-1.5 rounded-full bg-current" /> Выполняется
      </span>
    )
  }
  if (status === 'partial') {
    return (
      <span className="inline-flex items-center gap-1 rounded-full bg-sheet-2 px-2 py-0.5 text-[11.5px] font-medium text-ink-2">
        Частично
      </span>
    )
  }
  return (
    <span className="inline-flex items-center gap-1 rounded-full bg-accent-soft px-2 py-0.5 text-[11.5px] font-medium text-accent">
      <AlertTriangle size={11} /> Ошибка
    </span>
  )
}
