import type { YearSummaryResponse } from './year/summary'
import type {
  AppStatus,
  AuthorInfo,
  ChatStatsResponse,
  ChatSummary,
  ChatTimelineResponse,
  ConnectionAuthPayload,
  ConnectionDTO,
  ConnectionsResponse,
  ConnectorCapability,
  CreateConnectionPayload,
  CreatePlatformPayload,
  CreateVaultTargetPayload,
  DroppedFileEntry,
  FavoriteCollection,
  FavoritesResponse,
  HomeOverview,
  ImportJobStatus,
  ImportOptions,
  ImportPreviewResult,
  MediaGalleryResponse,
  MergeSuggestion,
  MessagesPageResponse,
  PhoneStatus,
  PlatformMeta,
  RawChat,
  SearchResponse,
  SyncRunDTO,
  UpdateConnectionPayload,
  UpdateVaultTargetPayload,
  VaultRunDTO,
  VaultTargetDTO,
  VaultTargetsResponse,
} from './types'

export class ApiError extends Error {
  status: number
  data: Record<string, unknown>

  constructor(message: string, status: number, data: Record<string, unknown> = {}) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.data = data
  }
}

export async function apiJson<T>(url: string, options: RequestInit = {}): Promise<T> {
  const res = await fetch(url, options)
  let data: unknown = null
  const ct = res.headers.get('content-type') || ''
  if (ct.includes('application/json')) {
    data = await res.json()
  } else {
    const txt = await res.text()
    data = { error: txt || `HTTP ${res.status}` }
  }
  if (!res.ok) {
    const obj = (data && typeof data === 'object' ? data : {}) as Record<string, unknown>
    throw new ApiError(String(obj.error || `Ошибка сервера (${res.status})`), res.status, obj)
  }
  return data as T
}

function isAbortSignal(v: unknown): v is AbortSignal {
  return Boolean(v && typeof v === 'object' && 'aborted' in (v as object))
}

export interface SearchQueryOpts {
  q?: string
  target_id?: string | null
  source?: string | null
  author?: string | null
  date_from?: string | null
  date_to?: string | null
  type?: string | null
  offset?: number
  limit?: number
}

export interface MediaGalleryQueryOpts {
  target_id?: string | null
  source?: string | null
  kind?: string
  offset?: number
  limit?: number
}

export interface TimelineQueryOpts {
  year?: number | null
  include_days?: boolean
  signal?: AbortSignal
}

export interface StatsQueryOpts {
  source?: string | null
  signal?: AbortSignal
}

function fetchChatsImpl(
  opts?: { source?: string | null } | string | null,
  signal?: AbortSignal,
) {
  const source = typeof opts === 'string' ? opts : opts?.source
  const params = new URLSearchParams()
  if (source) params.set('source', source)
  const qs = params.toString()
  return apiJson<{ chats: ChatSummary[]; raw_chats: RawChat[] }>(
    qs ? `/api/chats?${qs}` : '/api/chats',
    { signal },
  )
}

function fetchTimelineImpl(
  targetId: string,
  optsOrSignal?: AbortSignal | TimelineQueryOpts | number | null,
  signalArg?: AbortSignal,
) {
  let year: number | null | undefined
  let includeDays: boolean | undefined
  let signal = signalArg
  if (isAbortSignal(optsOrSignal)) {
    signal = optsOrSignal
  } else if (typeof optsOrSignal === 'number') {
    year = optsOrSignal
    includeDays = true
  } else if (optsOrSignal && typeof optsOrSignal === 'object') {
    year = optsOrSignal.year
    includeDays = optsOrSignal.include_days
    if (optsOrSignal.signal) signal = optsOrSignal.signal
  }
  const params = new URLSearchParams()
  if (year != null && Number.isFinite(year)) params.set('year', String(year))
  if (includeDays) params.set('include_days', '1')
  const qs = params.toString()
  const base = `/api/chats/${encodeURIComponent(targetId)}/timeline`
  return apiJson<ChatTimelineResponse>(qs ? `${base}?${qs}` : base, { signal })
}

function fetchStatsImpl(
  targetId: string,
  optsOrSignal?: AbortSignal | StatsQueryOpts | string | null,
  signalArg?: AbortSignal,
) {
  let source: string | null | undefined
  let signal = signalArg
  if (isAbortSignal(optsOrSignal)) {
    signal = optsOrSignal
  } else if (typeof optsOrSignal === 'string') {
    source = optsOrSignal
  } else if (optsOrSignal && typeof optsOrSignal === 'object') {
    source = optsOrSignal.source
    if (optsOrSignal.signal) signal = optsOrSignal.signal
  }
  const params = new URLSearchParams()
  if (source) params.set('source', source)
  const qs = params.toString()
  const base = `/api/chats/${encodeURIComponent(targetId)}/stats`
  return apiJson<ChatStatsResponse>(qs ? `${base}?${qs}` : base, { signal })
}

function fetchMediaGalleryImpl(opts: MediaGalleryQueryOpts = {}, signal?: AbortSignal) {
  const params = new URLSearchParams()
  if (opts.target_id) params.set('target_id', opts.target_id)
  if (opts.source) params.set('source', opts.source)
  if (opts.kind) params.set('kind', opts.kind)
  if (opts.offset != null) params.set('offset', String(opts.offset))
  if (opts.limit != null) params.set('limit', String(opts.limit))
  return apiJson<MediaGalleryResponse>(`/api/media-gallery?${params.toString()}`, { signal })
}

function searchMessagesImpl(opts: SearchQueryOpts, signal?: AbortSignal) {
  const params = new URLSearchParams()
  if (opts.q) params.set('q', opts.q)
  if (opts.target_id) params.set('target_id', opts.target_id)
  if (opts.source) params.set('source', opts.source)
  if (opts.author) params.set('author', opts.author)
  if (opts.date_from) params.set('date_from', opts.date_from)
  if (opts.date_to) params.set('date_to', opts.date_to)
  if (opts.type) params.set('type', opts.type)
  params.set('offset', String(opts.offset ?? 0))
  params.set('limit', String(opts.limit ?? 50))
  return apiJson<SearchResponse>(`/api/search?${params.toString()}`, { signal })
}

function uploadImportImpl(
  entries: DroppedFileEntry[],
  sourceHint?: string,
  options?: ImportOptions,
) {
  const fd = new FormData()
  if (sourceHint) fd.append('source_hint', sourceHint)
  if (options?.tz_offset_minutes != null && Number.isFinite(options.tz_offset_minutes)) {
    fd.append('tz_offset_minutes', String(options.tz_offset_minutes))
  }
  if (options?.custom_source) {
    fd.append('custom_source', options.custom_source)
  }
  if (options?.chat_title) {
    fd.append('chat_title', options.chat_title)
  }
  if (options?.csv_mapping) {
    fd.append('csv_mapping', JSON.stringify(options.csv_mapping))
  }
  for (const { file, relPath } of entries) {
    fd.append('paths', relPath || file.name)
    fd.append('files', file, file.name)
  }
  return apiJson<{ job_id: string }>('/api/import/upload', { method: 'POST', body: fd })
}

function importFromPathImpl(path: string, sourceHint?: string, options?: ImportOptions) {
  const payload: Record<string, unknown> = {
    path,
    source_hint: sourceHint || null,
  }
  if (options?.tz_offset_minutes != null && Number.isFinite(options.tz_offset_minutes)) {
    payload.tz_offset_minutes = options.tz_offset_minutes
  }
  if (options?.custom_source) {
    payload.custom_source = options.custom_source
  }
  if (options?.chat_title) {
    payload.chat_title = options.chat_title
  }
  if (options?.csv_mapping) {
    payload.csv_mapping = options.csv_mapping
  }
  return apiJson<{ job_id: string }>('/api/import/path', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

export const api = {
  getStatus: () => apiJson<AppStatus>('/api/status'),
  getYearSummary: (opts: { year: number | null; names: boolean }, signal?: AbortSignal) => {
    const params = new URLSearchParams()
    if (opts.year != null) params.set('year', String(opts.year))
    if (opts.names) params.set('names', '1')
    return apiJson<YearSummaryResponse>(`/api/year-summary?${params.toString()}`, { signal })
  },

  getChats: fetchChatsImpl,
  fetchChats: fetchChatsImpl,

  getHome: () => apiJson<HomeOverview>('/api/home'),

  getMessages: (
    targetId: string,
    opts: { offset?: number; limit?: number; around?: number | null } = {},
    signal?: AbortSignal,
  ) => {
    const params = new URLSearchParams()
    if (opts.offset != null) params.set('offset', String(opts.offset))
    if (opts.limit != null) params.set('limit', String(opts.limit))
    if (opts.around != null) params.set('around', String(opts.around))
    return apiJson<MessagesPageResponse>(
      `/api/chats/${encodeURIComponent(targetId)}/messages?${params.toString()}`,
      { signal },
    )
  },

  getChatTimeline: fetchTimelineImpl,
  fetchTimeline: fetchTimelineImpl,

  getAuthors: (targetId?: string | null) => {
    const url = targetId
      ? `/api/chats/${encodeURIComponent(targetId)}/authors`
      : '/api/authors'
    return apiJson<{ authors: AuthorInfo[] }>(url)
  },

  getStats: fetchStatsImpl,
  fetchStats: fetchStatsImpl,

  getMediaGallery: fetchMediaGalleryImpl,
  fetchMediaGallery: fetchMediaGalleryImpl,

  getFavorites: (offset = 0, limit = 100, collectionId?: number | null) => {
    const params = new URLSearchParams()
    params.set('offset', String(offset))
    params.set('limit', String(limit))
    if (collectionId != null) params.set('collection_id', String(collectionId))
    return apiJson<FavoritesResponse>(`/api/favorites?${params.toString()}`)
  },

  addFavorite: (msgId: number, note = '', collectionId?: number | null) =>
    apiJson<{ ok: boolean; msg_id: number; is_favorite: boolean; collection_id?: number | null }>(
      `/api/favorites/${encodeURIComponent(String(msgId))}`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(
          collectionId !== undefined ? { note, collection_id: collectionId } : { note },
        ),
      },
    ),

  removeFavorite: (msgId: number) =>
    apiJson<{ ok: boolean; msg_id: number; is_favorite: boolean }>(
      `/api/favorites/${encodeURIComponent(String(msgId))}`,
      { method: 'DELETE' },
    ),

  fetchFavoriteCollections: () =>
    apiJson<{ collections: FavoriteCollection[] }>('/api/favorites/collections'),

  createFavoriteCollection: (name: string) =>
    apiJson<{ ok: boolean; collection: FavoriteCollection }>('/api/favorites/collections', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name }),
    }),

  deleteFavoriteCollection: (collectionId: number) =>
    apiJson<{ ok: boolean }>(
      `/api/favorites/collections/${encodeURIComponent(String(collectionId))}`,
      { method: 'DELETE' },
    ),

  updateFavoriteCollection: (msgId: number, collectionId: number | null, note?: string) =>
    apiJson<{ ok: boolean; msg_id: number; collection_id: number | null }>(
      `/api/favorites/${encodeURIComponent(String(msgId))}`,
      {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(
          note !== undefined ? { collection_id: collectionId, note } : { collection_id: collectionId },
        ),
      },
    ),

  favoritesPdfUrl: (collectionId?: number | null) => {
    if (collectionId != null) {
      return `/api/export/favorites/pdf?collection_id=${encodeURIComponent(String(collectionId))}`
    }
    return '/api/export/favorites/pdf'
  },

  search: searchMessagesImpl,
  searchMessages: searchMessagesImpl,

  uploadImport: uploadImportImpl,
  importUpload: uploadImportImpl,
  importFromPath: importFromPathImpl,

  previewImportFile: (file: File) => {
    const fd = new FormData()
    fd.append('file', file, file.name)
    return apiJson<ImportPreviewResult>('/api/import/preview', { method: 'POST', body: fd })
  },

  previewImportPath: (path: string) =>
    apiJson<ImportPreviewResult>('/api/import/preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path }),
    }),

  getImportStatus: (jobId: string) =>
    apiJson<ImportJobStatus>(`/api/import/status/${encodeURIComponent(jobId)}`),

  fetchPlatforms: () => apiJson<{ platforms: PlatformMeta[] }>('/api/platforms'),

  createCustomPlatform: (payload: CreatePlatformPayload) =>
    apiJson<{ ok: boolean; platform: PlatformMeta }>('/api/platforms', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),

  deleteCustomPlatform: (slug: string) =>
    apiJson<{ ok: boolean }>(`/api/platforms/${encodeURIComponent(slug)}`, {
      method: 'DELETE',
    }),

  fetchConnectors: () => apiJson<{ connectors: ConnectorCapability[] }>('/api/connectors'),

  fetchConnections: () => apiJson<ConnectionsResponse>('/api/connections'),

  createConnection: (payload: CreateConnectionPayload) =>
    apiJson<{ ok: boolean; connection: ConnectionDTO }>('/api/connections', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),

  updateConnection: (id: number, payload: UpdateConnectionPayload) =>
    apiJson<{ ok: boolean; connection: ConnectionDTO }>(
      `/api/connections/${encodeURIComponent(String(id))}`,
      {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      },
    ),

  deleteConnection: (id: number) =>
    apiJson<{ ok: boolean }>(`/api/connections/${encodeURIComponent(String(id))}`, {
      method: 'DELETE',
    }),

  testConnection: (id: number) =>
    apiJson<{
      ok: boolean
      account_info?: Record<string, unknown> | string
      message?: string
      error?: string
    }>(`/api/connections/${encodeURIComponent(String(id))}/test`, { method: 'POST' }),

  syncConnection: (id: number) =>
    apiJson<{ ok: boolean; run_id: number; connection_id: number }>(
      `/api/connections/${encodeURIComponent(String(id))}/sync`,
      { method: 'POST' },
    ),

  authConnection: (id: number, payload: ConnectionAuthPayload) =>
    apiJson<{ ok: boolean; auth_state: string; message?: string; error?: string }>(
      `/api/connections/${encodeURIComponent(String(id))}/auth`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      },
    ),

  fetchSyncRuns: (opts?: { connection_id?: number; limit?: number }) => {
    const params = new URLSearchParams()
    if (opts?.connection_id != null) params.set('connection_id', String(opts.connection_id))
    if (opts?.limit != null) params.set('limit', String(opts.limit))
    const qs = params.toString()
    return apiJson<{ runs: SyncRunDTO[] }>(qs ? `/api/sync/runs?${qs}` : '/api/sync/runs')
  },

  controlScheduler: (action: 'pause' | 'resume' | 'sync_all') =>
    apiJson<{ ok: boolean; paused: boolean; triggered_ids?: number[] }>('/api/sync/scheduler', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action }),
    }),

  fetchVaultTargets: () => apiJson<VaultTargetsResponse>('/api/vault/targets'),

  createVaultTarget: (payload: CreateVaultTargetPayload) =>
    apiJson<{ ok: boolean; target: VaultTargetDTO }>('/api/vault/targets', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),

  updateVaultTarget: (id: number, payload: UpdateVaultTargetPayload) =>
    apiJson<{ ok: boolean; target: VaultTargetDTO }>(
      `/api/vault/targets/${encodeURIComponent(String(id))}`,
      {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      },
    ),

  deleteVaultTarget: (id: number) =>
    apiJson<{ ok: boolean }>(`/api/vault/targets/${encodeURIComponent(String(id))}`, {
      method: 'DELETE',
    }),

  runVaultTarget: (id: number) =>
    apiJson<{ ok: boolean; run_id: number }>(
      `/api/vault/targets/${encodeURIComponent(String(id))}/run`,
      { method: 'POST' },
    ),

  fetchVaultRuns: (opts?: { target_id?: number; limit?: number }) => {
    const params = new URLSearchParams()
    if (opts?.target_id != null) params.set('target_id', String(opts.target_id))
    if (opts?.limit != null) params.set('limit', String(opts.limit))
    const qs = params.toString()
    return apiJson<{ runs: VaultRunDTO[] }>(qs ? `/api/vault/runs?${qs}` : '/api/vault/runs')
  },

  openSystemFolder: (path: string) =>
    apiJson<{ ok: boolean; error?: string }>('/api/system/open-folder', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path }),
    }),

  getPhoneStatus: () => apiJson<PhoneStatus>('/api/phone/status'),

  startPhone: (ip?: string) =>
    apiJson<PhoneStatus>('/api/phone/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(ip ? { ip } : {}),
    }),

  stopPhone: () =>
    apiJson<PhoneStatus>('/api/phone/stop', {
      method: 'POST',
    }),

  selectPhoneIp: (ip: string) =>
    apiJson<PhoneStatus>('/api/phone/select-ip', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ip }),
    }),

  getMergeSuggestions: () =>
    apiJson<{ suggestions: MergeSuggestion[] }>('/api/merge/suggestions'),

  mergeChats: (payload: {
    chat_ids: number[]
    title: string
    author_mapping: Array<{ source: string; original_author: string; canonical_author: string }>
  }) =>
    apiJson<{ group_id: number; target_id: string }>('/api/merge', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),

  unmergeGroup: (groupId: number | string) =>
    apiJson<{ ok: boolean }>(`/api/merge/${encodeURIComponent(String(groupId))}`, {
      method: 'DELETE',
    }),

  exportPortable: (payload: {
    target_ids: string[] | null
    as_zip: boolean
    output_dir: string | null
  }) =>
    apiJson<{ ok: boolean; download_url?: string; filename?: string; path?: string }>(
      '/api/export/portable',
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      },
    ),
}

// Named re-exports for ergonomic direct imports across screens
export const fetchChats = api.fetchChats
export const fetchTimeline = api.fetchTimeline
export const fetchStats = api.fetchStats
export const fetchMediaGallery = api.fetchMediaGallery
export const searchMessages = api.searchMessages
export const importUpload = api.importUpload
export const importFromPath = api.importFromPath
export const previewImportFile = api.previewImportFile
export const previewImportPath = api.previewImportPath
export const fetchPlatforms = api.fetchPlatforms
export const createCustomPlatform = api.createCustomPlatform
export const deleteCustomPlatform = api.deleteCustomPlatform
export const fetchFavoriteCollections = api.fetchFavoriteCollections
export const createFavoriteCollection = api.createFavoriteCollection
export const deleteFavoriteCollection = api.deleteFavoriteCollection
export const updateFavoriteCollection = api.updateFavoriteCollection
export const favoritesPdfUrl = api.favoritesPdfUrl
export const fetchConnectors = api.fetchConnectors
export const fetchConnections = api.fetchConnections
export const createConnection = api.createConnection
export const updateConnection = api.updateConnection
export const deleteConnection = api.deleteConnection
export const testConnection = api.testConnection
export const syncConnection = api.syncConnection
export const authConnection = api.authConnection
export const fetchSyncRuns = api.fetchSyncRuns
export const controlScheduler = api.controlScheduler
export const fetchVaultTargets = api.fetchVaultTargets
export const createVaultTarget = api.createVaultTarget
export const updateVaultTarget = api.updateVaultTarget
export const deleteVaultTarget = api.deleteVaultTarget
export const runVaultTarget = api.runVaultTarget
export const fetchVaultRuns = api.fetchVaultRuns
export const openSystemFolder = api.openSystemFolder
