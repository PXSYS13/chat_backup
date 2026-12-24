import React, { useCallback, useEffect, useRef, useState } from 'react'
import { Check, FolderDown, X } from 'lucide-react'
import { api } from './api'
import type {
  AppStatus,
  ChatSummary,
  DroppedFileEntry,
  HomeOverview,
  PhoneStatus,
  PlatformMeta,
  RawChat,
  Section,
  Theme,
  ToastItem,
} from './types'
import { collectDroppedEntries, formatMessagesCount } from './utils'
import { Shell, type SidebarSyncStatus } from './components/Shell'
import { Lightbox, type LightboxEntry } from './components/Lightbox'
import { SupportModal } from './components/SupportModal'
import {
  canShowSupportPrompt,
  disableSupportPromptForever,
  readSupportPromptState,
  recordSupportVisit,
  SNOOZE_LATER_DAYS,
  SNOOZE_SUPPORTED_DAYS,
  snoozeSupportPrompt,
  SupportPrompt,
  type SupportPromptReason,
  writeSupportPromptState,
} from './components/SupportPrompt'
import { HomeScreen } from './screens/HomeScreen'
import { ArchiveScreen } from './screens/ArchiveScreen'
import { MediaScreen } from './screens/MediaScreen'
import { FavoritesScreen } from './screens/FavoritesScreen'
import { SearchScreen } from './screens/SearchScreen'
import { StatsScreen } from './screens/StatsScreen'
import { YearScreen } from './screens/YearScreen'
import { ImportScreen, type ImportTab } from './screens/ImportScreen'
import { PhoneScreen } from './screens/PhoneScreen'
import { ConnectionsScreen } from './screens/ConnectionsScreen'
import { MergeScreen } from './screens/MergeScreen'
import { ExportScreen } from './screens/ExportScreen'

let visitRecordedInPage = false

function readInitialTheme(): Theme {
  try {
    const saved = localStorage.getItem('chatbk_theme')
    if (saved === 'dark' || saved === 'light') return saved
    if (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) {
      return 'dark'
    }
  } catch {
    // ignore storage errors
  }
  return 'light'
}

export default function App() {
  const [section, setSection] = useState<Section>('home')
  const [theme, setTheme] = useState<Theme>(readInitialTheme)

  const [status, setStatus] = useState<AppStatus | null>(null)
  const [chats, setChats] = useState<ChatSummary[]>([])
  const [rawChats, setRawChats] = useState<RawChat[]>([])
  const [home, setHome] = useState<HomeOverview | null>(null)
  const [customPlatforms, setCustomPlatforms] = useState<PlatformMeta[]>([])
  const [syncStatus, setSyncStatus] = useState<SidebarSyncStatus | null>(null)
  const [initialLoading, setInitialLoading] = useState(true)

  const [activeTargetId, setActiveTargetId] = useState<string | null>(null)
  const [jumpRequest, setJumpRequest] = useState<{ targetId: string; msgId: number; seq: number } | null>(null)
  const [statsTargetId, setStatsTargetId] = useState<string | null>(null)
  const [exportTargetId, setExportTargetId] = useState<string | null>(null)
  const [searchInitialQuery, setSearchInitialQuery] = useState<string>('')
  const [importInitialTab, setImportInitialTab] = useState<ImportTab>('upload')
  const [pendingDropEntries, setPendingDropEntries] = useState<DroppedFileEntry[] | null>(null)

  // Phone transfer global state
  const [phoneStatus, setPhoneStatus] = useState<PhoneStatus | null>(null)
  const [phoneExpiresIn, setPhoneExpiresIn] = useState<number>(0)
  const handledPhoneUploadsRef = useRef<Set<string>>(new Set())
  const phoneWasActiveRef = useRef<boolean>(false)

  // Global drag-and-drop overlay
  const [globalDragActive, setGlobalDragActive] = useState(false)
  const dragDepthRef = useRef(0)

  // Global lightbox (for Archive & Favorites photos)
  const [lightboxEntry, setLightboxEntry] = useState<LightboxEntry | null>(null)

  // Toast notifications
  const [toasts, setToasts] = useState<ToastItem[]>([])

  // Support modal & non-intrusive local in-app support prompt
  const [supportModalOpen, setSupportModalOpen] = useState(false)
  const [supportPrompt, setSupportPrompt] = useState<{
    visible: boolean
    reason: SupportPromptReason
  }>({ visible: false, reason: 'visits' })
  const visitCountRef = useRef<number>(0)
  const shownSupportInTabRef = useRef<boolean>(false)
  const supportModalOpenRef = useRef<boolean>(false)
  const supportPromptTimerRef = useRef<number | null>(null)

  supportModalOpenRef.current = supportModalOpen

  const cancelSupportPromptTimer = useCallback(() => {
    if (supportPromptTimerRef.current != null) {
      window.clearTimeout(supportPromptTimerRef.current)
      supportPromptTimerRef.current = null
    }
  }, [])

  const scheduleSupportPrompt = useCallback(
    (reason: SupportPromptReason) => {
      if (shownSupportInTabRef.current || supportModalOpenRef.current) return
      if (!canShowSupportPrompt()) return
      cancelSupportPromptTimer()
      supportPromptTimerRef.current = window.setTimeout(() => {
        supportPromptTimerRef.current = null
        if (shownSupportInTabRef.current || supportModalOpenRef.current) return
        if (!canShowSupportPrompt()) return
        shownSupportInTabRef.current = true
        writeSupportPromptState({ lastShownAt: Date.now() })
        setSupportPrompt({ visible: true, reason })
      }, 1200)
    },
    [cancelSupportPromptTimer],
  )

  useEffect(() => {
    if (!visitRecordedInPage) {
      visitRecordedInPage = true
      const next = recordSupportVisit()
      visitCountRef.current = next.sessions ?? 1
    } else if (visitCountRef.current === 0) {
      visitCountRef.current = readSupportPromptState().sessions ?? 1
    }
    return () => cancelSupportPromptTimer()
  }, [cancelSupportPromptTimer])

  useEffect(() => {
    if (initialLoading || chats.length === 0) return
    if (visitCountRef.current >= 3) {
      scheduleSupportPrompt('visits')
    }
  }, [initialLoading, chats.length, scheduleSupportPrompt])

  const notify = useCallback(
    (text: string, kind: 'info' | 'success' | 'error' = 'info', action?: { label: string; onClick: () => void }) => {
      const id = `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`
      setToasts((prev) => [
        ...prev.slice(-2),
        { id, text, kind, actionLabel: action?.label, onAction: action?.onClick },
      ])
      window.setTimeout(() => {
        setToasts((prev) => prev.filter((t) => t.id !== id))
      }, 4500)
    },
    [],
  )

  // Sync theme to documentElement + localStorage (instantaneous without mid-transition button flash)
  useEffect(() => {
    const root = document.documentElement
    root.classList.add('no-theme-transition')
    root.classList.toggle('dark', theme === 'dark')
    root.setAttribute('data-theme', theme)
    void root.offsetHeight
    root.classList.remove('no-theme-transition')
    try {
      localStorage.setItem('chatbk_theme', theme)
    } catch {
      // ignore
    }
  }, [theme])

  const refreshHome = useCallback(async () => {
    try {
      const data = await api.getHome()
      setHome(data)
    } catch {
      // ignore if backend not ready
    }
  }, [])

  const refreshConnectionsMeta = useCallback(async () => {
    try {
      const res = await api.fetchConnections()
      const list = res.connections || []
      const enabledConns = list.filter((c) => c.enabled)
      const runningCount = Math.max(
        Number(res.scheduler?.active_runs || 0),
        list.filter((c) => c.is_running).length,
      )
      setSyncStatus({
        activeConnections: enabledConns.length,
        activeRuns: runningCount,
        hasError: enabledConns.some((c) => Boolean(c.last_error)),
        paused: Boolean(res.scheduler?.paused),
      })
    } catch {
      // Silently tolerate older backend without /api/connections
    }
  }, [])

  const refreshAll = useCallback(
    async (preferTargetId?: string | null) => {
      try {
        const [st, ch, hm, platRes, connRes] = await Promise.all([
          api.getStatus().catch(() => null),
          api.getChats().catch(() => null),
          api.getHome().catch(() => null),
          api.fetchPlatforms().catch(() => null),
          api.fetchConnections().catch(() => null),
        ])
        if (st) setStatus(st)
        if (ch) {
          setChats(ch.chats || [])
          setRawChats(ch.raw_chats || [])
          setActiveTargetId((prev) => {
            if (preferTargetId && ch.chats.some((c) => c.target_id === preferTargetId)) {
              return preferTargetId
            }
            if (prev && ch.chats.some((c) => c.target_id === prev)) {
              return prev
            }
            return ch.chats[0]?.target_id ?? null
          })
        }
        if (hm) setHome(hm)
        if (platRes && Array.isArray(platRes.platforms)) {
          setCustomPlatforms(platRes.platforms)
        }
        if (connRes) {
          const list = connRes.connections || []
          const enabledConns = list.filter((c) => c.enabled)
          setSyncStatus({
            activeConnections: enabledConns.length,
            activeRuns: Math.max(
              Number(connRes.scheduler?.active_runs || 0),
              list.filter((c) => c.is_running).length,
            ),
            hasError: enabledConns.some((c) => Boolean(c.last_error)),
            paused: Boolean(connRes.scheduler?.paused),
          })
        } else if (st?.sync) {
          setSyncStatus({
            activeConnections: st.sync.enabled_connections ?? st.sync.active_connections ?? 0,
            activeRuns: st.sync.active_runs ?? 0,
            hasError: Boolean(st.sync.error_connections && st.sync.error_connections > 0),
            paused: Boolean(st.sync.paused),
          })
        }
      } finally {
        setInitialLoading(false)
      }
    },
    [],
  )

  useEffect(() => {
    void refreshAll()
  }, [refreshAll])

  // Phone status initial load & live polling while active
  const applyPhoneStatus = useCallback(
    (next: PhoneStatus) => {
      const wasActive = phoneWasActiveRef.current
      phoneWasActiveRef.current = Boolean(next.active)
      setPhoneStatus(next)
      setPhoneExpiresIn(Number(next.expires_in_sec || 0))

      if (wasActive && !next.active) {
        notify('Время приёма с телефона истекло — сервер остановлен', 'info')
      }

      let anyNewImport = false
      let lastAdded = 0
      let lastFilename = ''
      for (const u of next.uploads || []) {
        if (u.done && !u.error && !handledPhoneUploadsRef.current.has(u.upload_id)) {
          handledPhoneUploadsRef.current.add(u.upload_id)
          anyNewImport = true
          lastAdded += Number(u.result?.added ?? 0)
          lastFilename = u.filename
        }
      }
      if (anyNewImport) {
        void refreshAll()
        notify(
          `С телефона получен «${lastFilename}»: ${formatMessagesCount(lastAdded)}`,
          'success',
          {
            label: 'Открыть',
            onClick: () => setSection('archive'),
          },
        )
      }
    },
    [notify, refreshAll],
  )

  useEffect(() => {
    api
      .getPhoneStatus()
      .then((st) => {
        // Mark pre-existing completed uploads so we don't fire stale toasts on page reload
        for (const u of st.uploads || []) {
          if (u.done) handledPhoneUploadsRef.current.add(u.upload_id)
        }
        phoneWasActiveRef.current = Boolean(st.active)
        setPhoneStatus(st)
        setPhoneExpiresIn(Number(st.expires_in_sec || 0))
      })
      .catch(() => {})
  }, [])

  useEffect(() => {
    if (!phoneStatus?.active) return
    const pollId = window.setInterval(() => {
      api
        .getPhoneStatus()
        .then(applyPhoneStatus)
        .catch(() => {})
    }, 1500)
    const tickId = window.setInterval(() => {
      setPhoneExpiresIn((s) => (s > 0 ? s - 1 : 0))
    }, 1000)
    return () => {
      window.clearInterval(pollId)
      window.clearInterval(tickId)
    }
  }, [phoneStatus?.active, applyPhoneStatus])

  // Global keyboard shortcuts (Ctrl+K -> Search)
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault()
        setSection('search')
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  // Global drag-and-drop overlay anywhere on window
  useEffect(() => {
    const hasFiles = (e: DragEvent) =>
      Boolean(e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files'))

    const onDragEnter = (e: DragEvent) => {
      if (!hasFiles(e)) return
      e.preventDefault()
      dragDepthRef.current += 1
      setGlobalDragActive(true)
    }
    const onDragOver = (e: DragEvent) => {
      if (!hasFiles(e)) return
      e.preventDefault()
      if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy'
    }
    const onDragLeave = (e: DragEvent) => {
      if (dragDepthRef.current > 0) {
        dragDepthRef.current -= 1
        if (dragDepthRef.current === 0) {
          setGlobalDragActive(false)
        }
      }
    }
    const onDrop = async (e: DragEvent) => {
      if (!hasFiles(e)) return
      e.preventDefault()
      dragDepthRef.current = 0
      setGlobalDragActive(false)
      if (!e.dataTransfer) return
      const entries = await collectDroppedEntries(e.dataTransfer)
      if (entries.length > 0) {
        setPendingDropEntries(entries)
        setImportInitialTab('upload')
        setSection('import')
      }
    }

    window.addEventListener('dragenter', onDragEnter)
    window.addEventListener('dragover', onDragOver)
    window.addEventListener('dragleave', onDragLeave)
    window.addEventListener('drop', onDrop)
    return () => {
      window.removeEventListener('dragenter', onDragEnter)
      window.removeEventListener('dragover', onDragOver)
      window.removeEventListener('dragleave', onDragLeave)
      window.removeEventListener('drop', onDrop)
    }
  }, [])

  // Helpers to navigate directly to chat/message/stats/export/guide
  const openChat = useCallback((targetId: string) => {
    setActiveTargetId(targetId)
    setJumpRequest(null)
    setSection('archive')
  }, [])

  const openMessage = useCallback((targetId: string, msgId: number) => {
    setActiveTargetId(targetId)
    setJumpRequest((prev) => ({
      targetId,
      msgId,
      seq: (prev?.seq ?? 0) + 1,
    }))
    setSection('archive')
  }, [])

  const handleToggleFavorite = useCallback(
    async (msgId: number, currentFav: boolean) => {
      if (currentFav) {
        await api.removeFavorite(msgId)
        notify('Убрано из избранного', 'info')
      } else {
        await api.addFavorite(msgId)
        notify('Добавлено в избранное', 'success', {
          label: 'Открыть',
          onClick: () => setSection('favorites'),
        })
      }
      void refreshHome()
    },
    [notify, refreshHome],
  )

  const sidebarMeta = {
    chatsCount: home?.summary?.chats_count ?? status?.stats?.chats_count ?? chats.length,
    messagesCount: home?.summary?.messages_count ?? status?.stats?.messages_count ?? 0,
    favoritesCount: home?.summary?.favorites_count ?? 0,
    dataDir: home?.summary?.data_dir || status?.data_dir || '',
    diskBytes: home?.summary?.disk_bytes ?? null,
  }

  return (
    <Shell
      section={section}
      theme={theme}
      phoneActive={Boolean(phoneStatus?.active)}
      phoneExpiresIn={phoneExpiresIn}
      meta={sidebarMeta}
      syncStatus={syncStatus}
      onNavigate={(s) => {
        if (s === 'import') setImportInitialTab('upload')
        setSection(s)
      }}
      onToggleTheme={() => setTheme((t) => (t === 'dark' ? 'light' : 'dark'))}
      onOpenSupport={() => {
        cancelSupportPromptTimer()
        setSupportPrompt((p) => (p.visible ? { ...p, visible: false } : p))
        setSupportModalOpen(true)
      }}
    >
      {section === 'home' && (
        <HomeScreen
          home={home}
          chats={chats}
          loading={initialLoading}
          customPlatforms={customPlatforms}
          onNavigate={setSection}
          onOpenChat={openChat}
          onOpenMessage={openMessage}
          onOpenGuide={() => {
            setImportInitialTab('guide')
            setSection('import')
          }}
          onToggleFavorite={handleToggleFavorite}
          onRefreshHome={refreshHome}
        />
      )}

      {section === 'archive' && (
        <ArchiveScreen
          chats={chats}
          activeTargetId={activeTargetId}
          jumpRequest={jumpRequest}
          customPlatforms={customPlatforms}
          onSelectChat={(id) => {
            setActiveTargetId(id)
            setJumpRequest(null)
          }}
          onNavigate={setSection}
          onOpenStats={(id) => {
            setStatsTargetId(id)
            setSection('stats')
          }}
          onOpenExport={(id) => {
            setExportTargetId(id)
            setSection('export')
          }}
          onOpenGuide={() => {
            setImportInitialTab('guide')
            setSection('import')
          }}
          onToggleFavorite={handleToggleFavorite}
          onOpenLightbox={(entry) => setLightboxEntry(entry)}
        />
      )}

      {section === 'media' && (
        <MediaScreen
          chats={chats}
          customPlatforms={customPlatforms}
          onOpenMessage={openMessage}
          onToggleFavorite={handleToggleFavorite}
        />
      )}

      {section === 'favorites' && (
        <FavoritesScreen
          customPlatforms={customPlatforms}
          onNavigate={setSection}
          onOpenMessage={openMessage}
          onFavoritesChanged={() => void refreshHome()}
          onOpenLightbox={(entry) => setLightboxEntry(entry)}
        />
      )}

      {section === 'search' && (
        <SearchScreen
          chats={chats}
          initialQuery={searchInitialQuery}
          activeTargetId={activeTargetId}
          customPlatforms={customPlatforms}
          onOpenMessage={openMessage}
        />
      )}

      {section === 'stats' && (
        <StatsScreen
          chats={chats}
          initialTargetId={statsTargetId}
          customPlatforms={customPlatforms}
          onSearchWord={(w) => {
            setSearchInitialQuery(w)
            setSection('search')
          }}
        />
      )}

      {section === 'year' && <YearScreen onOpenImport={() => setSection('import')} />}

      {section === 'import' && (
        <ImportScreen
          initialTab={importInitialTab}
          pendingEntries={pendingDropEntries}
          importsHistory={status?.imports || []}
          customPlatforms={customPlatforms}
          onPlatformCreated={(platform) => {
            setCustomPlatforms((prev) => [
              ...prev.filter((p) => p.slug !== platform.slug),
              platform,
            ])
            notify(`Создан источник «${platform.display_name}»`, 'success')
          }}
          onClearPendingEntries={() => setPendingDropEntries(null)}
          onImportComplete={async (firstTarget) => {
            await refreshAll(firstTarget)
            notify('Импорт завершён', 'success')
            scheduleSupportPrompt('import')
          }}
          onNavigate={setSection}
          onOpenChat={openChat}
        />
      )}

      {section === 'phone' && (
        <PhoneScreen
          phoneStatus={phoneStatus}
          expiresIn={phoneExpiresIn}
          onStatusUpdate={applyPhoneStatus}
          onNotify={notify}
        />
      )}

      {section === 'connections' && (
        <ConnectionsScreen
          customPlatforms={customPlatforms}
          onConnectionsChanged={() => void refreshConnectionsMeta()}
          onDataChanged={() => refreshAll()}
          onNotify={notify}
        />
      )}

      {section === 'merge' && (
        <MergeScreen
          chats={chats}
          rawChats={rawChats}
          customPlatforms={customPlatforms}
          onMerged={async (targetId, title) => {
            await refreshAll(targetId)
            notify(`Переписка «${title}» объединена`, 'success', {
              label: 'Открыть',
              onClick: () => openChat(targetId),
            })
          }}
          onUnmerged={async () => {
            await refreshAll()
          }}
          onNotify={notify}
        />
      )}

      {section === 'export' && (
        <ExportScreen
          chats={chats}
          initialTargetId={exportTargetId}
          customPlatforms={customPlatforms}
          diskBytes={home?.summary?.disk_bytes ?? null}
          onExported={() => scheduleSupportPrompt('export')}
          onNotify={notify}
        />
      )}

      {/* Глобальный просмотрщик фото для Переписок и Избранного */}
      <Lightbox
        items={lightboxEntry ? [lightboxEntry] : []}
        index={lightboxEntry ? 0 : null}
        onClose={() => setLightboxEntry(null)}
        onOpenMessage={openMessage}
        onToggleFavorite={(msgId, fav) => {
          void handleToggleFavorite(msgId, fav).then(() => {
            setLightboxEntry((prev) => (prev && prev.msgId === msgId ? { ...prev, isFavorite: !fav } : prev))
          })
        }}
      />

      {/* Глобальный оверлей перетаскивания файла/папки */}
      {globalDragActive && (
        <div className="cbk-fade-in fixed inset-0 z-50 grid place-items-center bg-paper/85 p-6 backdrop-blur-sm">
          <div className="cbk-zoom-in flex w-full max-w-[560px] flex-col items-center rounded-3xl border-2 border-dashed border-accent bg-sheet px-8 py-14 text-center shadow-print">
            <FolderDown size={36} strokeWidth={1.4} className="text-accent" />
            <p className="mt-4 font-serif text-[24px] leading-snug">
              Отпустите, чтобы добавить в архив
            </p>
            <p className="mt-2 text-[13.5px] text-ink-2">
              Поддерживаются .zip, .txt, .json, .html, .csv, .js, viber.db и папки экспорта из любых мессенджеров и
              соцсетей — всё остаётся на этом компьютере.
            </p>
          </div>
        </div>
      )}

      {/* Модальное окно «Поддержать проект» (DaLink, 100% локально) */}
      <SupportModal
        open={supportModalOpen}
        onClose={() => setSupportModalOpen(false)}
        onStateChange={(next) => {
          if (next.never || !canShowSupportPrompt(next)) {
            cancelSupportPromptTimer()
            setSupportPrompt((p) => (p.visible ? { ...p, visible: false } : p))
          }
        }}
      />

      {/* Мягкое локальное напоминание о поддержке (правый нижний угол) */}
      <SupportPrompt
        visible={supportPrompt.visible && !supportModalOpen}
        reason={supportPrompt.reason}
        onSupported={() => {
          snoozeSupportPrompt(SNOOZE_SUPPORTED_DAYS)
          setSupportPrompt((p) => ({ ...p, visible: false }))
        }}
        onLater={() => {
          snoozeSupportPrompt(SNOOZE_LATER_DAYS)
          setSupportPrompt((p) => ({ ...p, visible: false }))
        }}
        onNever={() => {
          disableSupportPromptForever(true)
          setSupportPrompt((p) => ({ ...p, visible: false }))
        }}
        onOpenModal={() => {
          setSupportPrompt((p) => ({ ...p, visible: false }))
          setSupportModalOpen(true)
        }}
      />

      {/* Уведомления (toast) */}
      {toasts.length > 0 && (
        <div
          aria-live="polite"
          className="pointer-events-none fixed right-0 bottom-5 left-0 z-40 flex flex-col items-center gap-2 px-4"
        >
          {toasts.map((t) => (
            <div
              key={t.id}
              role="status"
              className="cbk-toast-in pointer-events-auto flex w-[min(92vw,460px)] items-center gap-3 rounded-xl bg-ink px-4 py-3 text-paper shadow-print"
            >
              <Check size={16} strokeWidth={2.2} className="shrink-0" />
              <span className="min-w-0 flex-1 text-[13.5px]">{t.text}</span>
              {t.actionLabel && t.onAction && (
                <button
                  type="button"
                  onClick={() => {
                    t.onAction?.()
                    setToasts((prev) => prev.filter((x) => x.id !== t.id))
                  }}
                  className="shrink-0 cursor-pointer text-[13px] font-medium underline-offset-4 hover:underline"
                >
                  {t.actionLabel}
                </button>
              )}
              <button
                type="button"
                aria-label="Закрыть"
                onClick={() => setToasts((prev) => prev.filter((x) => x.id !== t.id))}
                className="shrink-0 cursor-pointer opacity-70 hover:opacity-100"
              >
                <X size={15} />
              </button>
            </div>
          ))}
        </div>
      )}
    </Shell>
  )
}
