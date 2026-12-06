import type {
  AppStatus,
  AuthorInfo,
  ChatStatsResponse,
  ChatSummary,
  ChatTimelineResponse,
  DroppedFileEntry,
  FavoritesResponse,
  HomeOverview,
  ImportJobStatus,
  MediaGalleryResponse,
  MergeSuggestion,
  MessagesPageResponse,
  PhoneStatus,
  RawChat,
  SearchResponse,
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

export const api = {
  getStatus: () => apiJson<AppStatus>('/api/status'),

  getChats: () => apiJson<{ chats: ChatSummary[]; raw_chats: RawChat[] }>('/api/chats'),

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

  getChatTimeline: (targetId: string, signal?: AbortSignal) =>
    apiJson<ChatTimelineResponse>(
      `/api/chats/${encodeURIComponent(targetId)}/timeline`,
      { signal },
    ),

  getAuthors: (targetId?: string | null) => {
    const url = targetId
      ? `/api/chats/${encodeURIComponent(targetId)}/authors`
      : '/api/authors'
    return apiJson<{ authors: AuthorInfo[] }>(url)
  },

  getStats: (targetId: string, signal?: AbortSignal) =>
    apiJson<ChatStatsResponse>(
      `/api/chats/${encodeURIComponent(targetId)}/stats`,
      { signal },
    ),

  getMediaGallery: (
    opts: { target_id?: string | null; kind?: string; offset?: number; limit?: number } = {},
    signal?: AbortSignal,
  ) => {
    const params = new URLSearchParams()
    if (opts.target_id) params.set('target_id', opts.target_id)
    if (opts.kind) params.set('kind', opts.kind)
    if (opts.offset != null) params.set('offset', String(opts.offset))
    if (opts.limit != null) params.set('limit', String(opts.limit))
    return apiJson<MediaGalleryResponse>(`/api/media-gallery?${params.toString()}`, { signal })
  },

  getFavorites: (offset = 0, limit = 100) =>
    apiJson<FavoritesResponse>(`/api/favorites?offset=${offset}&limit=${limit}`),

  addFavorite: (msgId: number, note = '') =>
    apiJson<{ ok: boolean; msg_id: number; is_favorite: boolean }>(
      `/api/favorites/${encodeURIComponent(String(msgId))}`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ note }),
      },
    ),

  removeFavorite: (msgId: number) =>
    apiJson<{ ok: boolean; msg_id: number; is_favorite: boolean }>(
      `/api/favorites/${encodeURIComponent(String(msgId))}`,
      { method: 'DELETE' },
    ),

  search: (
    opts: {
      q?: string
      target_id?: string | null
      author?: string | null
      date_from?: string | null
      date_to?: string | null
      type?: string | null
      offset?: number
      limit?: number
    },
    signal?: AbortSignal,
  ) => {
    const params = new URLSearchParams()
    if (opts.q) params.set('q', opts.q)
    if (opts.target_id) params.set('target_id', opts.target_id)
    if (opts.author) params.set('author', opts.author)
    if (opts.date_from) params.set('date_from', opts.date_from)
    if (opts.date_to) params.set('date_to', opts.date_to)
    if (opts.type) params.set('type', opts.type)
    params.set('offset', String(opts.offset ?? 0))
    params.set('limit', String(opts.limit ?? 50))
    return apiJson<SearchResponse>(`/api/search?${params.toString()}`, { signal })
  },

  uploadImport: (entries: DroppedFileEntry[], sourceHint?: string) => {
    const fd = new FormData()
    if (sourceHint) fd.append('source_hint', sourceHint)
    for (const { file, relPath } of entries) {
      fd.append('paths', relPath || file.name)
      fd.append('files', file, file.name)
    }
    return apiJson<{ job_id: string }>('/api/import/upload', { method: 'POST', body: fd })
  },

  importFromPath: (path: string, sourceHint?: string) =>
    apiJson<{ job_id: string }>('/api/import/path', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path, source_hint: sourceHint || null }),
    }),

  getImportStatus: (jobId: string) =>
    apiJson<ImportJobStatus>(`/api/import/status/${encodeURIComponent(jobId)}`),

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
