export type Section =
  | 'home'
  | 'archive'
  | 'media'
  | 'favorites'
  | 'search'
  | 'stats'
  | 'year'
  | 'import'
  | 'phone'
  | 'connections'
  | 'merge'
  | 'export'

export type Theme = 'light' | 'dark'

export type BuiltinPlatformSlug =
  | 'whatsapp'
  | 'telegram'
  | 'vk'
  | 'discord'
  | 'instagram'
  | 'facebook'
  | 'viber'
  | 'signal'
  | 'twitter'
  | 'slack'
  | 'ok'
  | 'generic'

export type SourceKind = BuiltinPlatformSlug | 'merged' | (string & {})

export interface PlatformMeta {
  slug: string
  display_name: string
  short_label: string
  color_light: string
  color_dark: string
  soft_light?: string
  soft_dark?: string
  category?: 'messenger' | 'social' | 'work' | 'generic' | 'custom' | string
  is_custom?: boolean
  created_at?: string | null
}

export interface CreatePlatformPayload {
  slug?: string
  display_name: string
  short_label?: string
  color_light?: string
  color_dark?: string
  category?: string
}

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
  first_timestamp_utc?: number | null
  last_timestamp_utc: number | null
  last_timestamp_iso: string | null
  last_preview: string
  member_chat_ids: number[]
  connection_id?: number | null
  account_label?: string | null
  last_synced_at?: string | null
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
  connection_id?: number | null
  sync_run_id?: number | null
  warnings: Array<{ code?: string; message?: string; context?: string | null } | string>
}

export interface SyncOverviewSummary {
  running?: boolean
  paused: boolean
  active_connections: number
  enabled_connections: number
  active_runs: number
  error_connections?: number
  last_sync_at?: string | null
  next_run_at?: string | null
}

export interface AppStatus {
  version: string
  data_dir: string
  offline: boolean
  platforms_count?: number
  sync?: SyncOverviewSummary | null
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
  source?: string
}

export interface StaleChatItem extends StaleWhatsApp {
  source: string
}

export interface PlatformCountItem {
  source: string
  label?: string
  chats: number
  messages: number
}

export interface HomeOverview {
  today_label: string
  memories: HomeMemory[]
  other_years: HomeOtherYear[]
  stale_whatsapp: StaleWhatsApp[]
  stale_chats?: StaleChatItem[]
  platform_counts?: PlatformCountItem[] | Record<string, number>
  sync_summary?: SyncOverviewSummary | null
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

export interface TimelineDay {
  date: string
  count: number
  first_msg_id: number
}

export interface TimelineYear {
  year: number
  count: number
  months: TimelineMonth[]
  days?: TimelineDay[]
}

export interface ChatTimelineResponse {
  target_id: string
  years: TimelineYear[]
  year_list?: number[]
  year?: number | null
  total_messages?: number
  months?: TimelineMonth[]
  days?: TimelineDay[]
}

export type TimelineResponse = ChatTimelineResponse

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

export interface FavoriteCollection {
  id: number
  name: string
  count?: number
  created_at?: string | null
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
  collection_id?: number | null
  collection_name?: string | null
  saved_at: string
}

export interface FavoritesResponse {
  total: number
  offset: number
  limit: number
  collections?: FavoriteCollection[]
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

export interface SourceStatsEntry {
  source: string
  label: string
  messages: number
  chats: number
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
  by_source?: SourceStatsEntry[]
  top_words: Array<{ word: string; count: number }>
  svg?: {
    authors?: string
    daily?: string
    hourly?: string
  }
}

export type StatsData = ChatStatsResponse

export interface CsvJsonColumnMapping {
  date?: string
  author?: string
  text?: string
  chat?: string
  media?: string
  date_format?: string
  tz_offset_minutes?: number | null
  delimiter?: string
  source_slug?: string
}

export interface ImportOptions {
  tz_offset_minutes?: number | null
  custom_source?: string | null
  chat_title?: string | null
  csv_mapping?: CsvJsonColumnMapping | null
}

export interface ImportPreviewResult {
  format: 'csv' | 'tsv' | 'json' | 'jsonl' | string
  delimiter?: string | null
  columns: string[]
  sample_rows: Array<Record<string, unknown>>
  suggested_mapping: CsvJsonColumnMapping
  row_count_estimate?: number | null
}

export interface ImportJobStatus {
  job_id: string
  stage: string
  current: number
  total: number | null
  message: string
  done: boolean
  error: string | null
  error_code?: string | null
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
  first_timestamp_utc?: number | null
  last_timestamp_utc?: number | null
}

export interface ConnectorFieldSpec {
  key: string
  label: string
  type: 'text' | 'password' | 'path' | 'number' | 'select' | 'checkbox' | 'textarea' | string
  required?: boolean
  secret?: boolean
  placeholder?: string
  help?: string
  default?: unknown
  options?: Array<{ value: string; label: string }>
}

export interface ConnectorCapability {
  connector_type: string
  platform: string
  display_name: string
  description: string
  category: 'api' | 'local' | 'webhook' | string
  available: boolean
  missing_dependency?: string | null
  supports_auth_flow?: boolean
  supports_schedule?: boolean
  requires_secret?: boolean
  fields?: ConnectorFieldSpec[]
}

export interface ConnectionDTO {
  id: number
  platform: string
  connector_type: string
  name: string
  enabled: boolean
  schedule_minutes: number
  config: Record<string, unknown>
  has_secret: boolean
  secret_hint?: string | null
  secret_backend?: string | null
  auth_state?: string | null
  is_running?: boolean
  last_run_at?: string | null
  last_success_at?: string | null
  last_error?: string | null
  next_run_at?: string | null
  consecutive_failures?: number
  total_synced_messages?: number
  webhook_url?: string | null
  created_at?: string
  updated_at?: string
}

export interface CreateConnectionPayload {
  platform: string
  connector_type: string
  name: string
  enabled?: boolean
  schedule_minutes?: number
  config?: Record<string, unknown>
  secrets?: Record<string, unknown>
}

export interface UpdateConnectionPayload {
  name?: string
  enabled?: boolean
  schedule_minutes?: number
  config?: Record<string, unknown>
  secrets?: Record<string, unknown>
}

export interface ConnectionAuthPayload {
  action: 'send_code' | 'verify_code' | 'verify_2fa' | 'logout' | string
  phone?: string
  code?: string
  password?: string
}

export interface SyncRunDTO {
  id: number
  connection_id: number
  connection_name?: string
  platform?: string
  connector_type?: string
  trigger: 'manual' | 'schedule' | 'webhook' | string
  status: 'running' | 'success' | 'partial' | 'error' | 'cancelled' | string
  started_at: string
  finished_at?: string | null
  chats_touched: number
  added_messages: number
  skipped_duplicates: number
  media_saved: number
  error_message?: string | null
  details?: Record<string, unknown>
}

export interface ConnectionsResponse {
  scheduler: {
    paused: boolean
    active_runs: number
    running?: boolean
    secret_backend?: string
  }
  connections: ConnectionDTO[]
}

export interface VaultTargetDTO {
  id: number
  name: string
  dest_dir: string
  enabled: boolean
  schedule_minutes: number
  include_media: boolean
  keep_snapshots: number
  is_running?: boolean
  last_run_at?: string | null
  last_status?: string | null
  last_error?: string | null
  last_size_bytes?: number | null
  next_run_at?: string | null
  created_at?: string
  updated_at?: string
}

export interface CreateVaultTargetPayload {
  name: string
  dest_dir: string
  enabled?: boolean
  schedule_minutes?: number
  include_media?: boolean
  keep_snapshots?: number
}

export interface UpdateVaultTargetPayload {
  name?: string
  dest_dir?: string
  enabled?: boolean
  schedule_minutes?: number
  include_media?: boolean
  keep_snapshots?: number
}

export interface VaultRunDTO {
  id: number
  target_id: number
  target_name?: string
  started_at: string
  finished_at?: string | null
  status: 'running' | 'success' | 'error' | string
  snapshot_path?: string | null
  db_bytes: number
  media_files_copied: number
  media_files_skipped: number
  error_message?: string | null
}

export interface VaultTargetsResponse {
  targets: VaultTargetDTO[]
  recent_runs: VaultRunDTO[]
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
