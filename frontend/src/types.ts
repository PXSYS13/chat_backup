export type Section =
  | 'home'
  | 'archive'
  | 'media'
  | 'favorites'
  | 'search'
  | 'stats'
  | 'import'
  | 'phone'
  | 'merge'
  | 'export'

export type Theme = 'light' | 'dark'

export type SourceKind = 'whatsapp' | 'telegram' | 'merged'

export interface TextEntity {
  type: string
  offset: number
  length: number
  extra?: Record<string, unknown>
}

export interface MediaAttachment {
  kind: string
  filename: string
  source_path?: string | null
  mime_type?: string | null
  width?: number | null
  height?: number | null
  duration_sec?: number | null
  missing?: boolean
  missing_reason?: string | null
  content_hash?: string | null
  stored_relpath?: string | null
  size_bytes?: number | null
}

export interface MessageReaction {
  emoji: string
  count?: number
  authors?: string[]
}

export interface ReplyPreview {
  id: number
  author: string
  text: string
}

export interface ArchiveMessage {
  id: number
  chat_id: number
  source: string
  ext_msg_id: string
  timestamp_utc: number
  timestamp_iso: string
  source_tz?: string | null
  author: string
  original_author?: string
  author_id?: string | null
  text: string
  entities: TextEntity[]
  type: string
  reply_to?: string | null
  reply_preview?: ReplyPreview | null
  forwarded_from?: string | null
  media: MediaAttachment[]
  edited?: string | null
  reactions: MessageReaction[]
  extra: Record<string, unknown>
  is_favorite?: boolean
}

export interface ChatSummary {
  target_id: string
  kind: 'chat' | 'group'
  id: number
  title: string
  sources: string[]
  chat_type: string
  message_count: number
  last_timestamp_utc: number | null
  last_timestamp_iso: string | null
  last_preview: string
  member_chat_ids: number[]
}

export interface RawChat extends ChatSummary {
  source: string
  external_id: string
  merged_group_id: number | null
  created_at: string
  updated_at: string
}

export interface ImportHistoryItem {
  id: number
  source: string
  input_name: string
  imported_at: string
  chats_count: number
  added_messages: number
  skipped_duplicates: number
  media_saved: number
  warnings: Array<{ code?: string; message?: string; context?: string | null } | string>
}

export interface AppStatus {
  version: string
  data_dir: string
  offline: boolean
  stats: {
    chats_count: number
    groups_count: number
    messages_count: number
    media_count: number
  }
  imports: ImportHistoryItem[]
}

export interface HomeMemory {
  msg_id: number
  target_id: string
  chat_title: string
  source: string
  author: string
  text: string
  timestamp_utc: number
  timestamp_iso: string
  date_label: string
  ago_label: string
  photo_url: string | null
  is_favorite: boolean
}

export interface HomeOtherYear {
  year: number
  msg_id: number
  target_id: string
  chat_title: string
  text: string
  count: number
}

export interface StaleWhatsApp {
  target_id: string
  title: string
  days_ago: number
  label: string
  last_timestamp_iso: string | null
}

export interface HomeOverview {
  today_label: string
  memories: HomeMemory[]
  other_years: HomeOtherYear[]
  stale_whatsapp: StaleWhatsApp[]
  recent_chats: ChatSummary[]
  summary: {
    chats_count: number
    groups_count: number
    messages_count: number
    media_count: number
    favorites_count: number
    first_timestamp_iso: string | null
    last_import_iso: string | null
    data_dir: string
    disk_bytes: number
  }
}

export interface MessagesPageResponse {
  total: number
  offset: number
  limit: number
  highlight_index: number | null
  messages: ArchiveMessage[]
}

export interface TimelineMonth {
  month: number
  count: number
  first_msg_id: number
}

export interface TimelineYear {
  year: number
  count: number
  months: TimelineMonth[]
}

export interface ChatTimelineResponse {
  target_id: string
  years: TimelineYear[]
}

export interface MediaGalleryItem {
  msg_id: number
  target_id: string
  chat_title: string
  source: string
  author: string
  timestamp_utc: number
  timestamp_iso: string
  caption: string
  kind: string
  filename: string
  stored_relpath: string
  url: string
  mime_type: string | null
  duration_sec: number | null
  width: number | null
  height: number | null
  size_bytes: number | null
}

export interface MediaGalleryResponse {
  total: number
  offset: number
  limit: number
  counts: {
    all: number
    photo: number
    video: number
    voice: number
    round_video: number
    document: number
    [key: string]: number
  }
  items: MediaGalleryItem[]
}

export interface FavoriteItem {
  msg_id: number
  target_id: string
  chat_title: string
  source: string
  author: string
  timestamp_utc: number
  timestamp_iso: string
  text: string
  entities: TextEntity[]
  type: string
  media: MediaAttachment[]
  note: string
  saved_at: string
}

export interface FavoritesResponse {
  total: number
  offset: number
  limit: number
  items: FavoriteItem[]
}

export interface SearchHit {
  msg_id: number
  chat_id: number
  target_id: string
  chat_title: string
  source: string
  timestamp_utc: number
  timestamp_iso: string
  author: string
  text: string
  type: string
  media: MediaAttachment[]
  snippet: string
  match_terms: string[]
}

export interface SearchResponse {
  total: number
  offset: number
  limit: number
  query: string
  normalized_query: string
  items: SearchHit[]
}

export interface AuthorInfo {
  source: string
  author: string
  canonical_author: string
  count: number
}

export interface ChatStatsResponse {
  total_messages: number
  first_date: string | null
  last_date: string | null
  by_author: Array<{ author: string; count: number; percent: number }>
  by_day: Array<{ date: string; count: number }>
  by_hour: Array<{ hour: number; count: number }>
  by_weekday: Array<{ day: string; count: number }>
  by_media_kind: Record<string, number>
  top_words: Array<{ word: string; count: number }>
  svg?: {
    authors?: string
    daily?: string
    hourly?: string
  }
}

export interface ImportJobStatus {
  job_id: string
  stage: string
  current: number
  total: number | null
  message: string
  done: boolean
  error: string | null
  guide_key: string | null
  result: {
    added?: number
    duplicates?: number
    chats?: number
    media_saved?: number
    chat_ids?: number[]
    warnings?: Array<{ code?: string; message?: string; context?: string | null } | string>
  } | null
}

export interface PhoneInterface {
  ip: string
  interface: string
  is_virtual: boolean
  is_preferred: boolean
}

export interface PhoneUploadItem {
  upload_id: string
  filename: string
  received_bytes: number
  total_bytes: number
  percent: number
  stage: string
  message: string
  done: boolean
  error: string | null
  result: {
    added?: number
    duplicates?: number
    chats?: number
    media_saved?: number
  } | null
}

export interface PhoneStatus {
  active: boolean
  url: string | null
  ip: string | null
  port: number | null
  qr_svg: string | null
  interfaces: PhoneInterface[]
  expires_in_sec: number
  ttl_seconds: number
  uploads: PhoneUploadItem[]
}

export interface MergeSuggestion {
  chat_ids: number[]
  suggested_title: string
  score: number
  reason: string
  chats: RawChat[]
}

export interface DroppedFileEntry {
  file: File
  relPath: string
}

export interface ToastItem {
  id: string
  text: string
  kind?: 'info' | 'success' | 'error'
  actionLabel?: string
  onAction?: () => void
}
