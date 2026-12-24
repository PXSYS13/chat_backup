"""Thread-safe SQLite + FTS5 archive database for Чат БК."""

from __future__ import annotations

import calendar
import json
import os
import re
import sqlite3
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import TracebackType
from typing import Any, Iterator, Sequence

from chatbk.core.dedup import build_fts_query, is_real_ext_msg_id, normalize_ru
from chatbk.core.media import safe_fs_path
from chatbk.core.models import ChatInfo, Message, MessageType, ParseWarning, Source
from chatbk.core.platforms import (
    PlatformMeta,
    get_platform_meta,
    list_builtin_platforms,
    normalize_platform_slug,
    sanitize_hex_color,
    validate_custom_slug,
)

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
_UNSET: Any = object()
SCHEMA_VERSION = 2

_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")

_MEDIA_KIND_LABELS: dict[str, str] = {
    "photo": "[Фото]",
    "video": "[Видео]",
    "voice": "[Голосовое сообщение]",
    "round_video": "[Видеосообщение]",
    "audio": "[Аудио]",
    "document": "[Файл]",
    "sticker": "[Стикер]",
    "contact": "[Контакт]",
    "other": "[Вложение]",
}

_MSG_TYPE_LABELS: dict[str, str] = {
    "poll": "[Опрос]",
    "location": "[Геолокация]",
    "contact": "[Контакт]",
    "sticker": "[Стикер]",
    "call": "[Звонок]",
    "deleted": "[Сообщение удалено]",
    "system": "[Системное сообщение]",
    "media": "[Медиа]",
}

_RU_WEEKDAYS: tuple[str, ...] = (
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
)

_RU_MONTHS_GEN: tuple[str, ...] = (
    "",
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)

_GALLERY_COUNT_KINDS: tuple[str, ...] = (
    "photo",
    "video",
    "voice",
    "round_video",
    "document",
)

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS merged_groups (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chats (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT NOT NULL,
    chat_type TEXT NOT NULL DEFAULT 'personal',
    merged_group_id INTEGER REFERENCES merged_groups(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(source, external_id)
);

CREATE TABLE IF NOT EXISTS author_aliases (
    id INTEGER PRIMARY KEY,
    merged_group_id INTEGER NOT NULL REFERENCES merged_groups(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    original_author TEXT NOT NULL,
    canonical_author TEXT NOT NULL,
    UNIQUE(merged_group_id, source, original_author)
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    ext_msg_id TEXT NOT NULL,
    dedup_hash TEXT NOT NULL UNIQUE,
    timestamp_utc INTEGER NOT NULL,
    timestamp_iso TEXT NOT NULL,
    source_tz TEXT,
    author TEXT NOT NULL,
    author_id TEXT,
    text TEXT NOT NULL,
    entities_json TEXT NOT NULL,
    msg_type TEXT NOT NULL,
    reply_to_ext_id TEXT,
    forwarded_from TEXT,
    media_json TEXT NOT NULL,
    edited_iso TEXT,
    reactions_json TEXT NOT NULL,
    extra_json TEXT NOT NULL,
    has_link INTEGER NOT NULL DEFAULT 0,
    media_kinds TEXT NOT NULL DEFAULT ''
);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    norm_text,
    norm_author,
    content='',
    tokenize='unicode61'
);

CREATE TABLE IF NOT EXISTS imports (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    input_name TEXT NOT NULL,
    imported_at TEXT NOT NULL,
    chats_count INTEGER NOT NULL,
    added_messages INTEGER NOT NULL,
    skipped_duplicates INTEGER NOT NULL,
    media_saved INTEGER NOT NULL,
    warnings_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS favorites (
    msg_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_chat_ts_id
    ON messages(chat_id, timestamp_utc, id);
CREATE INDEX IF NOT EXISTS idx_messages_ts_id
    ON messages(timestamp_utc, id);
CREATE INDEX IF NOT EXISTS idx_messages_chat_ext_id
    ON messages(chat_id, ext_msg_id);
CREATE INDEX IF NOT EXISTS idx_messages_chat_author
    ON messages(chat_id, author);
CREATE INDEX IF NOT EXISTS idx_messages_chat_type
    ON messages(chat_id, msg_type);
CREATE INDEX IF NOT EXISTS idx_chats_merged_group
    ON chats(merged_group_id);
CREATE INDEX IF NOT EXISTS idx_favorites_created_at
    ON favorites(created_at DESC);
"""

_SCHEMA_V2_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS custom_platforms (
    slug TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    short_label TEXT NOT NULL,
    color_light TEXT NOT NULL DEFAULT '#5b5f66',
    color_dark TEXT NOT NULL DEFAULT '#b0b4bc',
    category TEXT NOT NULL DEFAULT 'other',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS favorite_collections (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS connections (
    id INTEGER PRIMARY KEY,
    platform TEXT NOT NULL,
    connector_type TEXT NOT NULL,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    schedule_minutes INTEGER NOT NULL DEFAULT 60,
    config_json TEXT NOT NULL DEFAULT '{}',
    secret_ref TEXT,
    cursor_json TEXT NOT NULL DEFAULT '{}',
    auth_state TEXT NOT NULL DEFAULT 'ready',
    last_run_at TEXT,
    last_success_at TEXT,
    last_error TEXT,
    next_run_at TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    total_synced_messages INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY,
    connection_id INTEGER NOT NULL REFERENCES connections(id) ON DELETE CASCADE,
    trigger TEXT NOT NULL DEFAULT 'manual',
    status TEXT NOT NULL DEFAULT 'running',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    chats_touched INTEGER NOT NULL DEFAULT 0,
    added_messages INTEGER NOT NULL DEFAULT 0,
    skipped_duplicates INTEGER NOT NULL DEFAULT 0,
    media_saved INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    details_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS vault_targets (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    dest_dir TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    schedule_minutes INTEGER NOT NULL DEFAULT 1440,
    include_media INTEGER NOT NULL DEFAULT 1,
    keep_snapshots INTEGER NOT NULL DEFAULT 5,
    last_run_at TEXT,
    last_status TEXT,
    last_error TEXT,
    last_size_bytes INTEGER NOT NULL DEFAULT 0,
    next_run_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vault_runs (
    id INTEGER PRIMARY KEY,
    target_id INTEGER NOT NULL REFERENCES vault_targets(id) ON DELETE CASCADE,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    snapshot_path TEXT,
    db_bytes INTEGER NOT NULL DEFAULT 0,
    media_files_copied INTEGER NOT NULL DEFAULT 0,
    media_files_skipped INTEGER NOT NULL DEFAULT 0,
    error_message TEXT
);
"""

_SCHEMA_V2_INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_chats_source
    ON chats(source);
CREATE INDEX IF NOT EXISTS idx_chats_connection
    ON chats(connection_id);
CREATE INDEX IF NOT EXISTS idx_messages_source_ts
    ON messages(source, timestamp_utc DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_messages_has_media_ts
    ON messages(timestamp_utc DESC, id DESC) WHERE media_kinds != '';
CREATE INDEX IF NOT EXISTS idx_messages_chat_media_ts
    ON messages(chat_id, timestamp_utc DESC, id DESC) WHERE media_kinds != '';
CREATE INDEX IF NOT EXISTS idx_sync_runs_conn_started
    ON sync_runs(connection_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_vault_runs_target_started
    ON vault_runs(target_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_favorites_collection
    ON favorites(collection_id);
"""

_INSERT_MSG_SQL = """
INSERT OR IGNORE INTO messages (
    chat_id,
    source,
    ext_msg_id,
    dedup_hash,
    timestamp_utc,
    timestamp_iso,
    source_tz,
    author,
    author_id,
    text,
    entities_json,
    msg_type,
    reply_to_ext_id,
    forwarded_from,
    media_json,
    edited_iso,
    reactions_json,
    extra_json,
    has_link,
    media_kinds
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

_INSERT_FTS_SQL = (
    "INSERT INTO messages_fts(rowid, norm_text, norm_author) VALUES (?, ?, ?)"
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dt_to_unix_sec(dt: datetime) -> int:
    """Convert datetime to Unix seconds safely on all OSes (including pre-1970 on Windows)."""
    utc_dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return int((utc_dt - _EPOCH_UTC).total_seconds())


def _unix_sec_to_dt(ts: int) -> datetime:
    """Convert Unix seconds to aware UTC datetime safely (including negative timestamps on Windows)."""
    return _EPOCH_UTC + timedelta(seconds=int(ts))


def _to_utc_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).isoformat()
    return dt.astimezone(timezone.utc).isoformat()


def _ensure_utc_dt(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_source_filter(source: str | None) -> str | None:
    if source is None:
        return None
    cleaned = str(source).strip()
    if not cleaned or cleaned.lower() == "all":
        return None
    return normalize_platform_slug(cleaned)


def _ru_plural(n: int, form1: str, form2: str, form5: str) -> str:
    n_abs = abs(int(n))
    mod100 = n_abs % 100
    mod10 = n_abs % 10
    if 11 <= mod100 <= 14:
        return form5
    if mod10 == 1:
        return form1
    if 2 <= mod10 <= 4:
        return form2
    return form5


def _format_ru_today_label(dt: datetime) -> str:
    return f"{_RU_WEEKDAYS[dt.weekday()]}, {dt.day} {_RU_MONTHS_GEN[dt.month]} {dt.year}"


def _format_ru_memory_date(dt: datetime) -> str:
    return f"{dt.day} {_RU_MONTHS_GEN[dt.month]} {dt.year}, {dt.hour:02d}:{dt.minute:02d}"


def _format_ru_years_ago(years_diff: int) -> str:
    if years_diff <= 1:
        return "Год назад"
    return f"{years_diff} {_ru_plural(years_diff, 'год', 'года', 'лет')} назад"


def _format_ru_stale_duration(days_ago: int) -> str:
    if days_ago >= 365:
        years = max(1, days_ago // 365)
        return f"{years} {_ru_plural(years, 'год', 'года', 'лет')}"
    months = min(11, max(2, round(days_ago / 30)))
    return f"{months} {_ru_plural(months, 'месяц', 'месяца', 'месяцев')}"


def _safe_dir_size_bytes(root: Path | None) -> int:
    if root is None:
        return 0
    total = 0
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(safe_fs_path(current)) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _first_valid_photo_url(media_list: Sequence[Any]) -> str | None:
    for item in media_list:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "").strip().lower()
        if kind != "photo":
            continue
        if bool(item.get("missing")):
            continue
        rel = str(item.get("stored_relpath") or "").strip().lstrip("/")
        if rel:
            return f"/media/{rel}"
    return None


def _memory_quality_score(
    text: str,
    photo_url: str | None,
    timestamp_utc: int,
) -> tuple[int, int, int]:
    cleaned = _WS_RE.sub(" ", (text or "").strip())
    text_len = len(cleaned)
    has_photo = photo_url is not None
    if has_photo and text_len >= 8:
        tier = 4
    elif has_photo and text_len > 0:
        tier = 3
    elif has_photo:
        tier = 2
    elif text_len >= 12:
        tier = 1
    elif text_len > 0:
        tier = 0
    else:
        tier = -1
    # Prefer informative captions/messages up to ~220 chars, then newer timestamps.
    text_score = min(text_len, 220)
    return (tier, text_score, int(timestamp_utc))


def _has_link(msg: Message) -> int:
    for ent in msg.entities:
        if ent.type in ("link", "text_link", "url"):
            return 1
    if msg.text and _URL_RE.search(msg.text):
        return 1
    return 0


def _media_kinds_str(msg: Message) -> str:
    kinds = sorted({item.kind.strip().lower() for item in msg.media if item.kind})
    return ",".join(kinds)


def _serialize_warning(item: Any) -> dict[str, Any]:
    if isinstance(item, ParseWarning):
        return item.to_dict()
    if isinstance(item, dict):
        return dict(item)
    return {"code": "warning", "message": str(item), "context": None}


def _preview_text(
    text: str,
    msg_type: str,
    media: list[dict[str, Any]],
    max_len: int = 120,
) -> str:
    compact = _WS_RE.sub(" ", (text or "").strip())
    if compact:
        if len(compact) <= max_len:
            return compact
        return compact[: max_len - 1].rstrip() + "…"

    if media:
        first_kind = str(media[0].get("kind", "other"))
        label = _MEDIA_KIND_LABELS.get(first_kind, "[Медиа]")
        fname = str(media[0].get("filename") or "").strip()
        if fname and first_kind in ("document", "audio", "other"):
            full = f"{label} {fname}"
            return full if len(full) <= max_len else full[: max_len - 1].rstrip() + "…"
        return label

    return _MSG_TYPE_LABELS.get(msg_type, "")


def _build_snippet(
    text: str,
    msg_type: str,
    media: list[dict[str, Any]],
    match_terms: list[str],
    max_len: int = 160,
) -> str:
    compact = _WS_RE.sub(" ", (text or "").strip())
    if not compact:
        return _preview_text("", msg_type, media, max_len=max_len)

    if len(compact) <= max_len or not match_terms:
        if len(compact) <= max_len:
            return compact
        return compact[: max_len - 1].rstrip() + "…"

    # Simple 1-to-1 lowercase + ё->е shadow string preserves character indices in compact.
    shadow = compact.lower().replace("ё", "е")
    hit_pos = -1
    for term in match_terms:
        if not term:
            continue
        idx = shadow.find(term)
        if idx != -1 and (hit_pos == -1 or idx < hit_pos):
            hit_pos = idx

    if hit_pos == -1:
        return compact[: max_len - 1].rstrip() + "…"

    half = max_len // 2
    start = max(0, hit_pos - half // 2)
    end = min(len(compact), start + max_len)
    if end - start < max_len:
        start = max(0, end - max_len)

    # Nudge start/end to nearby word boundaries for cleaner readability.
    if start > 0:
        space_pos = compact.find(" ", start, min(len(compact), start + 16))
        if space_pos != -1 and space_pos < hit_pos:
            start = space_pos + 1
    if end < len(compact):
        rspace = compact.rfind(" ", max(start, end - 16), end)
        if rspace != -1 and rspace > hit_pos:
            end = rspace

    piece = compact[start:end].strip()
    if start > 0:
        piece = "…" + piece
    if end < len(compact):
        piece = piece + "…"
    return piece


def _parse_target_id(target_id: str) -> tuple[str, int] | None:
    if not target_id or ":" not in target_id:
        return None
    prefix, raw_id = target_id.split(":", 1)
    if prefix not in ("c", "g"):
        return None
    try:
        numeric_id = int(raw_id)
    except ValueError:
        return None
    if numeric_id <= 0:
        return None
    return ("chat" if prefix == "c" else "group", numeric_id)


def _filter_type_sql(filter_type: str) -> tuple[str, list[Any]] | None:
    ft = filter_type.strip().lower()
    if not ft or ft == "all":
        return None
    if ft == "photo":
        return ("(',' || m.media_kinds || ',') LIKE '%,photo,%'", [])
    if ft == "video":
        return ("(',' || m.media_kinds || ',') LIKE '%,video,%'", [])
    if ft == "voice":
        return ("(',' || m.media_kinds || ',') LIKE '%,voice,%'", [])
    if ft == "round_video":
        return ("(',' || m.media_kinds || ',') LIKE '%,round_video,%'", [])
    if ft == "audio":
        return ("(',' || m.media_kinds || ',') LIKE '%,audio,%'", [])
    if ft == "link":
        return ("m.has_link = 1", [])
    if ft == "file":
        return (
            "((',' || m.media_kinds || ',') LIKE '%,document,%'"
            " OR (',' || m.media_kinds || ',') LIKE '%,file,%'"
            " OR (',' || m.media_kinds || ',') LIKE '%,audio,%'"
            " OR (',' || m.media_kinds || ',') LIKE '%,other,%')",
            [],
        )
    if ft == "sticker":
        return (
            "(m.msg_type = 'sticker' OR (',' || m.media_kinds || ',') LIKE '%,sticker,%')",
            [],
        )
    if ft == "poll":
        return ("m.msg_type = 'poll'", [])
    if ft == "location":
        return ("m.msg_type = 'location'", [])
    if ft == "contact":
        return (
            "(m.msg_type = 'contact' OR (',' || m.media_kinds || ',') LIKE '%,contact,%')",
            [],
        )
    if ft == "call":
        return ("m.msg_type = 'call'", [])
    if ft == "system":
        return ("m.msg_type = 'system'", [])
    if ft == "deleted":
        return ("m.msg_type = 'deleted'", [])
    if ft == "media":
        return ("m.media_kinds != ''", [])
    # Unknown filter type matches nothing rather than throwing SQL errors.
    return ("1 = 0", [])


class ArchiveDB:
    """Thread-safe SQLite + FTS5 storage engine for imported chats, merges, and search."""

    def __init__(self, db_path: Path | str) -> None:
        self._lock = threading.RLock()
        self._closed = False
        self._is_memory = str(db_path) == ":memory:"
        if self._is_memory:
            self.db_path = Path(":memory:")
            connect_target = ":memory:"
        else:
            self.db_path = Path(os.path.abspath(os.fspath(Path(db_path))))
            safe_fs_path(self.db_path.parent).mkdir(parents=True, exist_ok=True)
            connect_target = os.fspath(safe_fs_path(self.db_path))

        self._conn = sqlite3.connect(
            connect_target,
            check_same_thread=False,
            timeout=30.0,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.create_function("norm_ru", 1, normalize_ru, deterministic=True)
        self._init_pragmas_and_schema()

    def _init_pragmas_and_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            if not self._is_memory:
                cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.execute("PRAGMA temp_store=MEMORY;")
            cur.execute("PRAGMA cache_size=-64000;")
            cur.execute("PRAGMA busy_timeout=10000;")
            self._conn.executescript(_SCHEMA_SQL)
            self._run_migrations_locked()
            self._conn.commit()

    def _ensure_column_locked(self, table: str, col_name: str, col_def: str) -> None:
        existing = {
            str(row[1]).lower()
            for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if col_name.lower() not in existing:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")

    def _run_migrations_locked(self) -> None:
        """Idempotent schema migration runner advancing ``PRAGMA user_version`` to v2."""
        current_ver = int(self._conn.execute("PRAGMA user_version").fetchone()[0])

        # Create v2 tables first so subsequent ALTER TABLE FK references resolve cleanly.
        self._conn.executescript(_SCHEMA_V2_TABLES_SQL)

        # Additive columns on v1 tables (safe & idempotent on any existing archive.db).
        self._ensure_column_locked(
            "chats",
            "connection_id",
            "INTEGER REFERENCES connections(id) ON DELETE SET NULL",
        )
        self._ensure_column_locked("chats", "account_label", "TEXT")
        self._ensure_column_locked("chats", "meta_json", "TEXT NOT NULL DEFAULT '{}'")
        self._ensure_column_locked("chats", "last_synced_at", "TEXT")

        self._ensure_column_locked(
            "imports",
            "connection_id",
            "INTEGER REFERENCES connections(id) ON DELETE SET NULL",
        )
        self._ensure_column_locked(
            "imports",
            "sync_run_id",
            "INTEGER REFERENCES sync_runs(id) ON DELETE SET NULL",
        )
        self._ensure_column_locked("imports", "options_json", "TEXT NOT NULL DEFAULT '{}'")

        self._ensure_column_locked(
            "favorites",
            "collection_id",
            "INTEGER REFERENCES favorite_collections(id) ON DELETE SET NULL",
        )

        self._conn.executescript(_SCHEMA_V2_INDEXES_SQL)

        if current_ver < SCHEMA_VERSION:
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def schema_version(self) -> int:
        with self._lock:
            return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    def backup_to_file(self, dest_path: Path | str) -> int:
        """Create a WAL-safe online SQLite snapshot at ``dest_path`` and return its byte size."""
        out = Path(os.path.abspath(os.fspath(Path(dest_path))))
        safe_parent = safe_fs_path(out.parent)
        safe_parent.mkdir(parents=True, exist_ok=True)

        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=os.fspath(safe_parent),
                prefix=".tmp_vault_db_",
                suffix=".db",
                delete=False,
            ) as tmp_fp:
                tmp_path = tmp_fp.name

            dst_conn = sqlite3.connect(tmp_path)
            try:
                with self._lock:
                    self._conn.backup(dst_conn, pages=256)
                dst_conn.commit()
            finally:
                dst_conn.close()

            safe_dest = safe_fs_path(out)
            os.replace(tmp_path, os.fspath(safe_dest))
            tmp_path = None
            return int(safe_dest.stat().st_size)
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def __enter__(self) -> ArchiveDB:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()

    # ------------------------------------------------------------------
    # Write operations
    # ------------------------------------------------------------------

    def upsert_chat(
        self,
        chat: ChatInfo,
        *,
        connection_id: int | None = None,
        account_label: str | None = None,
        meta: dict[str, Any] | None = None,
        last_synced_at: str | None = None,
    ) -> int:
        """Insert or update a chat by (source, external_id) and return its DB id."""
        source = chat.source.value if isinstance(chat.source, Source) else str(chat.source)
        external_id = str(chat.external_id)
        title = (chat.title or "").strip() or external_id
        chat_type = (chat.chat_type or "personal").strip() or "personal"
        now_iso = _utc_now_iso()

        merged_meta: dict[str, Any] = {}
        chat_meta = getattr(chat, "meta", None)
        if isinstance(chat_meta, dict):
            merged_meta.update(chat_meta)
        if isinstance(meta, dict):
            merged_meta.update(meta)

        with self._lock:
            cur = self._conn.cursor()
            row = cur.execute(
                """
                SELECT id, title, chat_type, connection_id, account_label, meta_json, last_synced_at
                FROM chats
                WHERE source = ? AND external_id = ?
                """,
                (source, external_id),
            ).fetchone()
            if row is not None:
                chat_db_id = int(row["id"])
                new_title = title or row["title"]
                new_type = chat_type or row["chat_type"]
                new_conn_id = connection_id if connection_id is not None else row["connection_id"]
                new_acct = account_label if account_label is not None else row["account_label"]
                new_synced = last_synced_at if last_synced_at is not None else row["last_synced_at"]
                existing_meta: dict[str, Any] = {}
                if row["meta_json"]:
                    try:
                        parsed_meta = json.loads(row["meta_json"])
                        if isinstance(parsed_meta, dict):
                            existing_meta = parsed_meta
                    except json.JSONDecodeError:
                        existing_meta = {}
                if merged_meta:
                    existing_meta.update(merged_meta)
                new_meta_json = json.dumps(existing_meta, ensure_ascii=False, separators=(",", ":"))
                cur.execute(
                    """
                    UPDATE chats
                    SET title = ?, chat_type = ?, connection_id = ?, account_label = ?,
                        meta_json = ?, last_synced_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        new_title,
                        new_type,
                        new_conn_id,
                        new_acct,
                        new_meta_json,
                        new_synced,
                        now_iso,
                        chat_db_id,
                    ),
                )
                self._conn.commit()
                return chat_db_id

            meta_json = json.dumps(merged_meta, ensure_ascii=False, separators=(",", ":"))
            cur.execute(
                """
                INSERT INTO chats (
                    source, external_id, title, chat_type, merged_group_id,
                    connection_id, account_label, meta_json, last_synced_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source,
                    external_id,
                    title,
                    chat_type,
                    connection_id,
                    account_label,
                    meta_json,
                    last_synced_at,
                    now_iso,
                    now_iso,
                ),
            )
            chat_db_id = int(cur.lastrowid)
            self._conn.commit()
            return chat_db_id

    def existing_hashes(self, hashes: Sequence[str]) -> set[str]:
        """Return the subset of ``dedup_hash`` values already present in ``messages``."""
        if not hashes:
            return set()
        unique = list(dict.fromkeys(hashes))
        found: set[str] = set()
        chunk_size = 900
        with self._lock:
            cur = self._conn.cursor()
            for idx in range(0, len(unique), chunk_size):
                chunk = unique[idx : idx + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = cur.execute(
                    f"SELECT dedup_hash FROM messages WHERE dedup_hash IN ({placeholders})",
                    chunk,
                ).fetchall()
                for row in rows:
                    found.add(row[0])
        return found

    def _fts_delete_row_locked(self, rowid: int, old_text: str, old_author: str) -> None:
        """Remove an entry from the contentless FTS5 index using the exact indexed tokens."""
        self._conn.execute(
            "INSERT INTO messages_fts(messages_fts, rowid, norm_text, norm_author) "
            "VALUES ('delete', ?, ?, ?)",
            (int(rowid), normalize_ru(old_text), normalize_ru(old_author)),
        )

    @staticmethod
    def _prepare_message_row(
        chat_db_id: int,
        msg: Message,
        dedup_hash: str,
    ) -> tuple[tuple[Any, ...], str, str]:
        source = msg.source.value if isinstance(msg.source, Source) else str(msg.source)
        msg_type = msg.type.value if isinstance(msg.type, MessageType) else str(msg.type)
        ts_utc = _dt_to_unix_sec(msg.timestamp_utc)
        ts_iso = _to_utc_iso(msg.timestamp_utc)
        author = msg.author or ""
        text = msg.text or ""
        entities_json = json.dumps(
            [e.to_dict() if hasattr(e, "to_dict") else dict(e) for e in msg.entities],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        media_json = json.dumps(
            [m.to_dict() if hasattr(m, "to_dict") else dict(m) for m in msg.media],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        edited_iso = _to_utc_iso(msg.edited) if msg.edited is not None else None
        reactions_json = json.dumps(
            [r.to_dict() if hasattr(r, "to_dict") else dict(r) for r in msg.reactions],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        extra_json = json.dumps(
            msg.extra or {},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        has_link = _has_link(msg)
        media_kinds = _media_kinds_str(msg)

        row_params = (
            chat_db_id,
            source,
            str(msg.msg_id),
            dedup_hash,
            ts_utc,
            ts_iso,
            msg.source_tz,
            author,
            msg.author_id,
            text,
            entities_json,
            msg_type,
            msg.reply_to,
            msg.forwarded_from,
            media_json,
            edited_iso,
            reactions_json,
            extra_json,
            has_link,
            media_kinds,
        )
        return (row_params, normalize_ru(text), normalize_ru(author))

    def _upsert_by_ext_id_locked(
        self,
        cur: sqlite3.Cursor,
        row_params: tuple[Any, ...],
        norm_text: str,
        norm_author: str,
    ) -> str:
        """Insert or update a message using ``(chat_id, ext_msg_id)`` when ``ext_msg_id`` is real.

        Returns ``'inserted'``, ``'updated'``, or ``'skipped'``.
        """
        (
            chat_db_id,
            _source,
            ext_msg_id,
            dedup_hash,
            ts_utc,
            ts_iso,
            source_tz,
            author,
            author_id,
            text,
            entities_json,
            msg_type,
            reply_to,
            forwarded_from,
            media_json,
            edited_iso,
            reactions_json,
            extra_json,
            has_link,
            media_kinds,
        ) = row_params

        if is_real_ext_msg_id(ext_msg_id):
            existing = cur.execute(
                """
                SELECT id, author, text, entities_json, msg_type, reply_to_ext_id,
                       forwarded_from, media_json, edited_iso, reactions_json, extra_json,
                       has_link, media_kinds, dedup_hash
                FROM messages
                WHERE chat_id = ? AND ext_msg_id = ?
                LIMIT 1
                """,
                (chat_db_id, ext_msg_id),
            ).fetchone()
            if existing is not None:
                unchanged = (
                    existing["author"] == author
                    and existing["text"] == text
                    and existing["entities_json"] == entities_json
                    and existing["msg_type"] == msg_type
                    and existing["reply_to_ext_id"] == reply_to
                    and existing["forwarded_from"] == forwarded_from
                    and existing["media_json"] == media_json
                    and existing["edited_iso"] == edited_iso
                    and existing["reactions_json"] == reactions_json
                    and existing["extra_json"] == extra_json
                )
                if unchanged:
                    return "skipped"

                row_id = int(existing["id"])
                # Avoid UNIQUE collision if another message already holds the new dedup_hash.
                new_hash = dedup_hash
                if new_hash != existing["dedup_hash"]:
                    collision = cur.execute(
                        "SELECT id FROM messages WHERE dedup_hash = ? AND id != ?",
                        (new_hash, row_id),
                    ).fetchone()
                    if collision is not None:
                        new_hash = existing["dedup_hash"]

                self._fts_delete_row_locked(row_id, existing["text"], existing["author"])
                cur.execute(
                    """
                    UPDATE messages
                    SET dedup_hash = ?, timestamp_utc = ?, timestamp_iso = ?, source_tz = ?,
                        author = ?, author_id = ?, text = ?, entities_json = ?, msg_type = ?,
                        reply_to_ext_id = ?, forwarded_from = ?, media_json = ?, edited_iso = ?,
                        reactions_json = ?, extra_json = ?, has_link = ?, media_kinds = ?
                    WHERE id = ?
                    """,
                    (
                        new_hash,
                        ts_utc,
                        ts_iso,
                        source_tz,
                        author,
                        author_id,
                        text,
                        entities_json,
                        msg_type,
                        reply_to,
                        forwarded_from,
                        media_json,
                        edited_iso,
                        reactions_json,
                        extra_json,
                        has_link,
                        media_kinds,
                        row_id,
                    ),
                )
                cur.execute(_INSERT_FTS_SQL, (row_id, norm_text, norm_author))
                return "updated"

        cur.execute(_INSERT_MSG_SQL, row_params)
        if cur.rowcount == 1:
            cur.execute(_INSERT_FTS_SQL, (int(cur.lastrowid), norm_text, norm_author))
            return "inserted"
        return "skipped"

    def upsert_message_by_ext_id(
        self,
        chat_db_id: int,
        msg: Message,
        dedup_hash: str,
    ) -> str:
        """Atomically insert or update a single message by ``(chat_id, ext_msg_id)`` with FTS5 sync.

        Returns ``'inserted'``, ``'updated'``, or ``'skipped'``.
        """
        row_params, norm_text, norm_author = self._prepare_message_row(
            chat_db_id, msg, dedup_hash
        )
        with self._lock:
            cur = self._conn.cursor()
            with self._conn:
                outcome = self._upsert_by_ext_id_locked(cur, row_params, norm_text, norm_author)
                if outcome in ("inserted", "updated"):
                    cur.execute(
                        "UPDATE chats SET updated_at = ? WHERE id = ?",
                        (_utc_now_iso(), chat_db_id),
                    )
        return outcome

    def insert_messages_batch_detailed(
        self,
        chat_db_id: int,
        items: Sequence[tuple[Message, str]],
        *,
        upsert_by_ext_id: bool = False,
    ) -> tuple[int, int, int]:
        """Batch-insert ``(Message, dedup_hash)`` pairs with FTS5 sync.

        Returns ``(inserted_count, updated_count, skipped_duplicates_count)``.
        """
        if not items:
            return (0, 0, 0)

        prepared = [
            self._prepare_message_row(chat_db_id, msg, dedup_hash)
            for msg, dedup_hash in items
        ]

        inserted = 0
        updated = 0
        skipped = 0
        fts_rows: list[tuple[int, str, str]] = []

        with self._lock:
            cur = self._conn.cursor()
            with self._conn:
                if upsert_by_ext_id:
                    for row_params, norm_text, norm_author in prepared:
                        outcome = self._upsert_by_ext_id_locked(
                            cur, row_params, norm_text, norm_author
                        )
                        if outcome == "inserted":
                            inserted += 1
                        elif outcome == "updated":
                            updated += 1
                        else:
                            skipped += 1
                else:
                    for row_params, norm_text, norm_author in prepared:
                        cur.execute(_INSERT_MSG_SQL, row_params)
                        if cur.rowcount == 1:
                            inserted += 1
                            fts_rows.append((int(cur.lastrowid), norm_text, norm_author))
                        else:
                            skipped += 1
                    if fts_rows:
                        cur.executemany(_INSERT_FTS_SQL, fts_rows)

                if inserted > 0 or updated > 0:
                    cur.execute(
                        "UPDATE chats SET updated_at = ? WHERE id = ?",
                        (_utc_now_iso(), chat_db_id),
                    )

        return (inserted, updated, skipped)

    def insert_messages_batch(
        self,
        chat_db_id: int,
        items: Sequence[tuple[Message, str]],
        *,
        upsert_by_ext_id: bool = False,
    ) -> tuple[int, int]:
        """Batch-insert ``(Message, dedup_hash)`` pairs in one transaction with FTS5 sync.

        Returns ``(inserted_count, skipped_duplicates_count)``.
        """
        inserted, updated, skipped = self.insert_messages_batch_detailed(
            chat_db_id,
            items,
            upsert_by_ext_id=upsert_by_ext_id,
        )
        return (inserted + updated, skipped)

    def record_import(
        self,
        source: str,
        input_name: str,
        chats_count: int,
        added_messages: int,
        skipped_duplicates: int,
        media_saved: int,
        warnings: Sequence[Any] = (),
        *,
        connection_id: int | None = None,
        sync_run_id: int | None = None,
        options: dict[str, Any] | None = None,
    ) -> int:
        """Record an import summary row in ``imports`` and return its id."""
        warnings_json = json.dumps(
            [_serialize_warning(w) for w in warnings],
            ensure_ascii=False,
        )
        options_json = json.dumps(
            options or {},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        now_iso = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            with self._conn:
                cur.execute(
                    """
                    INSERT INTO imports (
                        source, input_name, imported_at, chats_count,
                        added_messages, skipped_duplicates, media_saved, warnings_json,
                        connection_id, sync_run_id, options_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(source),
                        str(input_name),
                        now_iso,
                        int(chats_count),
                        int(added_messages),
                        int(skipped_duplicates),
                        int(media_saved),
                        warnings_json,
                        connection_id,
                        sync_run_id,
                        options_json,
                    ),
                )
            return int(cur.lastrowid)

    # ------------------------------------------------------------------
    # Merge primitives (used by chatbk.core.merge)
    # ------------------------------------------------------------------

    def create_merged_group(
        self,
        chat_ids: Sequence[int],
        title: str,
        author_mapping: Sequence[dict[str, str]] | None = None,
    ) -> int:
        """Atomically create a merged group, link member chats, and save author aliases."""
        unique_ids = list(dict.fromkeys(int(cid) for cid in chat_ids))
        if len(unique_ids) < 2:
            raise ValueError("Для склейки нужно выбрать минимум два разных чата.")

        now_iso = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            placeholders = ",".join("?" for _ in unique_ids)
            existing_rows = cur.execute(
                f"SELECT id, title FROM chats WHERE id IN ({placeholders})",
                unique_ids,
            ).fetchall()
            existing_map = {int(r["id"]): r["title"] for r in existing_rows}
            missing_ids = [cid for cid in unique_ids if cid not in existing_map]
            if missing_ids:
                raise ValueError(f"Чаты с ID {missing_ids} не найдены в архиве.")

            clean_title = (title or "").strip() or existing_map[unique_ids[0]]

            with self._conn:
                cur.execute(
                    "INSERT INTO merged_groups (title, created_at) VALUES (?, ?)",
                    (clean_title, now_iso),
                )
                group_id = int(cur.lastrowid)

                cur.execute(
                    f"UPDATE chats SET merged_group_id = ?, updated_at = ? WHERE id IN ({placeholders})",
                    [group_id, now_iso, *unique_ids],
                )

                # Dissolve any other merged group left with fewer than 2 chats,
                # then remove empty merged_groups rows.
                cur.execute(
                    """
                    UPDATE chats
                    SET merged_group_id = NULL, updated_at = ?
                    WHERE merged_group_id IN (
                        SELECT merged_group_id
                        FROM chats
                        WHERE merged_group_id IS NOT NULL
                        GROUP BY merged_group_id
                        HAVING COUNT(*) < 2
                    )
                    """,
                    (now_iso,),
                )
                cur.execute(
                    """
                    DELETE FROM merged_groups
                    WHERE id NOT IN (
                        SELECT DISTINCT merged_group_id
                        FROM chats
                        WHERE merged_group_id IS NOT NULL
                    )
                    """
                )

                if author_mapping:
                    alias_rows: list[tuple[int, str, str, str]] = []
                    for entry in author_mapping:
                        src = str(entry.get("source") or "").strip()
                        orig = str(entry.get("original_author") or "").strip()
                        canon = str(entry.get("canonical_author") or "").strip()
                        if src and orig and canon:
                            alias_rows.append((group_id, src, orig, canon))
                    if alias_rows:
                        cur.executemany(
                            """
                            INSERT OR REPLACE INTO author_aliases (
                                merged_group_id, source, original_author, canonical_author
                            ) VALUES (?, ?, ?, ?)
                            """,
                            alias_rows,
                        )

            return group_id

    def delete_merged_group(self, group_id: int) -> None:
        """Unlink member chats and delete the merged group along with its author aliases."""
        now_iso = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            with self._conn:
                cur.execute(
                    "UPDATE chats SET merged_group_id = NULL, updated_at = ? WHERE merged_group_id = ?",
                    (now_iso, int(group_id)),
                )
                cur.execute(
                    "DELETE FROM author_aliases WHERE merged_group_id = ?",
                    (int(group_id),),
                )
                cur.execute(
                    "DELETE FROM merged_groups WHERE id = ?",
                    (int(group_id),),
                )

    def get_group_aliases(self, group_id: int) -> dict[tuple[str, str], str]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT source, original_author, canonical_author
                FROM author_aliases
                WHERE merged_group_id = ?
                """,
                (int(group_id),),
            ).fetchall()
        return {(row["source"], row["original_author"]): row["canonical_author"] for row in rows}

    # ------------------------------------------------------------------
    # Read operations: chats, messages, search, authors, stats, history
    # ------------------------------------------------------------------

    def _chat_stats_map(self, chat_ids: Sequence[int]) -> dict[int, dict[str, Any]]:
        """Fast per-chat message count, earliest timestamp, and latest preview using the composite index."""
        if not chat_ids:
            return {}
        stats: dict[int, dict[str, Any]] = {
            cid: {
                "message_count": 0,
                "first_timestamp_utc": None,
                "last_timestamp_utc": None,
                "last_timestamp_iso": None,
                "last_preview": "",
                "last_msg_id": 0,
            }
            for cid in chat_ids
        }
        cur = self._conn.cursor()
        # Index-only grouped counts + earliest timestamp per chat.
        for idx in range(0, len(chat_ids), 900):
            chunk = list(chat_ids[idx : idx + 900])
            placeholders = ",".join("?" for _ in chunk)
            for row in cur.execute(
                f"SELECT chat_id, COUNT(*) AS cnt, MIN(timestamp_utc) AS first_ts "
                f"FROM messages WHERE chat_id IN ({placeholders}) GROUP BY chat_id",
                chunk,
            ):
                cid = int(row["chat_id"])
                stats[cid]["message_count"] = int(row["cnt"])
                if row["first_ts"] is not None:
                    stats[cid]["first_timestamp_utc"] = int(row["first_ts"])

        # One B-tree seek per non-empty chat for latest message metadata.
        for cid in chat_ids:
            if stats[cid]["message_count"] == 0:
                continue
            latest = cur.execute(
                """
                SELECT id, timestamp_utc, timestamp_iso, text, msg_type, media_json
                FROM messages
                WHERE chat_id = ?
                ORDER BY timestamp_utc DESC, id DESC
                LIMIT 1
                """,
                (cid,),
            ).fetchone()
            if latest is not None:
                media_list = json.loads(latest["media_json"]) if latest["media_json"] else []
                stats[cid]["last_timestamp_utc"] = int(latest["timestamp_utc"])
                stats[cid]["last_timestamp_iso"] = latest["timestamp_iso"]
                stats[cid]["last_preview"] = _preview_text(
                    latest["text"], latest["msg_type"], media_list
                )
                stats[cid]["last_msg_id"] = int(latest["id"])
        return stats

    def list_raw_chats(self, source: str | None = None) -> list[dict[str, Any]]:
        """Return every individual row from ``chats`` enriched with counts, bounds, and last preview."""
        norm_source = _normalize_source_filter(source)
        with self._lock:
            if norm_source is not None:
                rows = self._conn.execute(
                    """
                    SELECT id, source, external_id, title, chat_type,
                           merged_group_id, connection_id, account_label, last_synced_at,
                           created_at, updated_at
                    FROM chats
                    WHERE source = ?
                    ORDER BY id ASC
                    """,
                    (norm_source,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, source, external_id, title, chat_type,
                           merged_group_id, connection_id, account_label, last_synced_at,
                           created_at, updated_at
                    FROM chats
                    ORDER BY id ASC
                    """
                ).fetchall()
            chat_ids = [int(r["id"]) for r in rows]
            stats_map = self._chat_stats_map(chat_ids)

        result: list[dict[str, Any]] = []
        for row in rows:
            cid = int(row["id"])
            st = stats_map[cid]
            result.append(
                {
                    "id": cid,
                    "target_id": f"c:{cid}",
                    "kind": "chat",
                    "source": row["source"],
                    "sources": [row["source"]],
                    "external_id": row["external_id"],
                    "title": row["title"],
                    "chat_type": row["chat_type"],
                    "merged_group_id": row["merged_group_id"],
                    "connection_id": row["connection_id"],
                    "account_label": row["account_label"],
                    "last_synced_at": row["last_synced_at"],
                    "message_count": st["message_count"],
                    "first_timestamp_utc": st["first_timestamp_utc"],
                    "last_timestamp_utc": st["last_timestamp_utc"],
                    "last_timestamp_iso": st["last_timestamp_iso"],
                    "last_preview": st["last_preview"],
                    "member_chat_ids": [cid],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }
            )

        result.sort(
            key=lambda item: (
                item["last_timestamp_utc"] is not None,
                item["last_timestamp_utc"] if item["last_timestamp_utc"] is not None else -1,
                item["id"],
            ),
            reverse=True,
        )
        return result

    def list_chats(
        self,
        include_standalone_in_groups: bool = False,
        source: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return sidebar chat list (merged groups + standalone chats) sorted by latest activity."""
        norm_source = _normalize_source_filter(source)
        with self._lock:
            chat_rows = self._conn.execute(
                """
                SELECT id, source, external_id, title, chat_type, merged_group_id,
                       connection_id, account_label, last_synced_at
                FROM chats
                ORDER BY id ASC
                """
            ).fetchall()
            group_rows = self._conn.execute(
                "SELECT id, title, created_at FROM merged_groups ORDER BY id ASC"
            ).fetchall()
            chat_ids = [int(r["id"]) for r in chat_rows]
            stats_map = self._chat_stats_map(chat_ids)

        members_by_group: dict[int, list[sqlite3.Row]] = {}
        items: list[dict[str, Any]] = []

        for row in chat_rows:
            cid = int(row["id"])
            gid = row["merged_group_id"]
            if gid is not None:
                members_by_group.setdefault(int(gid), []).append(row)
                if not include_standalone_in_groups:
                    continue

            if norm_source is not None and row["source"] != norm_source:
                continue

            st = stats_map[cid]
            items.append(
                {
                    "target_id": f"c:{cid}",
                    "kind": "chat",
                    "id": cid,
                    "title": row["title"],
                    "sources": [row["source"]],
                    "chat_type": row["chat_type"],
                    "message_count": st["message_count"],
                    "first_timestamp_utc": st["first_timestamp_utc"],
                    "last_timestamp_utc": st["last_timestamp_utc"],
                    "last_timestamp_iso": st["last_timestamp_iso"],
                    "last_preview": st["last_preview"],
                    "member_chat_ids": [cid],
                    "connection_id": row["connection_id"],
                    "account_label": row["account_label"],
                    "last_synced_at": row["last_synced_at"],
                }
            )

        for grow in group_rows:
            gid = int(grow["id"])
            members = members_by_group.get(gid, [])
            if not members:
                continue
            member_ids = [int(m["id"]) for m in members]
            sources = list(dict.fromkeys(m["source"] for m in members))
            if norm_source is not None and norm_source not in sources:
                continue
            total_msgs = sum(stats_map[mid]["message_count"] for mid in member_ids)
            member_types = [m["chat_type"] for m in members]
            chat_type = (
                "group"
                if any(t in ("group", "supergroup", "channel") for t in member_types)
                else (member_types[0] if member_types else "personal")
            )

            first_ts_candidates = [
                stats_map[mid]["first_timestamp_utc"]
                for mid in member_ids
                if stats_map[mid]["first_timestamp_utc"] is not None
            ]
            first_ts: int | None = min(first_ts_candidates) if first_ts_candidates else None

            best_ts: int | None = None
            best_msg_id = -1
            best_iso: str | None = None
            best_preview = ""
            for mid in member_ids:
                st = stats_map[mid]
                ts = st["last_timestamp_utc"]
                if ts is not None and (
                    best_ts is None
                    or ts > best_ts
                    or (ts == best_ts and st["last_msg_id"] > best_msg_id)
                ):
                    best_ts = ts
                    best_msg_id = st["last_msg_id"]
                    best_iso = st["last_timestamp_iso"]
                    best_preview = st["last_preview"]

            items.append(
                {
                    "target_id": f"g:{gid}",
                    "kind": "group",
                    "id": gid,
                    "title": grow["title"],
                    "sources": sources,
                    "chat_type": chat_type,
                    "message_count": total_msgs,
                    "first_timestamp_utc": first_ts,
                    "last_timestamp_utc": best_ts,
                    "last_timestamp_iso": best_iso,
                    "last_preview": best_preview,
                    "member_chat_ids": member_ids,
                }
            )

        items.sort(
            key=lambda item: (
                item["last_timestamp_utc"] is not None,
                item["last_timestamp_utc"] if item["last_timestamp_utc"] is not None else -1,
                item["id"],
            ),
            reverse=True,
        )
        return items

    def get_chat(self, target_id: str) -> dict[str, Any] | None:
        """Return chat or merged group metadata matching ``target_id`` (``c:<id>`` or ``g:<id>``)."""
        parsed = _parse_target_id(target_id)
        if parsed is None:
            return None
        kind, numeric_id = parsed

        with self._lock:
            if kind == "chat":
                row = self._conn.execute(
                    """
                    SELECT id, source, external_id, title, chat_type, merged_group_id,
                           connection_id, account_label, last_synced_at
                    FROM chats
                    WHERE id = ?
                    """,
                    (numeric_id,),
                ).fetchone()
                if row is None:
                    return None
                st = self._chat_stats_map([numeric_id])[numeric_id]
                return {
                    "target_id": f"c:{numeric_id}",
                    "kind": "chat",
                    "id": numeric_id,
                    "title": row["title"],
                    "sources": [row["source"]],
                    "chat_type": row["chat_type"],
                    "message_count": st["message_count"],
                    "first_timestamp_utc": st["first_timestamp_utc"],
                    "last_timestamp_utc": st["last_timestamp_utc"],
                    "last_timestamp_iso": st["last_timestamp_iso"],
                    "last_preview": st["last_preview"],
                    "member_chat_ids": [numeric_id],
                    "merged_group_id": row["merged_group_id"],
                    "connection_id": row["connection_id"],
                    "account_label": row["account_label"],
                    "last_synced_at": row["last_synced_at"],
                }

            grow = self._conn.execute(
                "SELECT id, title, created_at FROM merged_groups WHERE id = ?",
                (numeric_id,),
            ).fetchone()
            if grow is None:
                return None
            members = self._conn.execute(
                "SELECT id, source, title, chat_type FROM chats WHERE merged_group_id = ? ORDER BY id ASC",
                (numeric_id,),
            ).fetchall()
            member_ids = [int(m["id"]) for m in members]
            stats_map = self._chat_stats_map(member_ids)
            sources = list(dict.fromkeys(m["source"] for m in members))
            total_msgs = sum(stats_map[mid]["message_count"] for mid in member_ids)
            member_types = [m["chat_type"] for m in members]
            chat_type = (
                "group"
                if any(t in ("group", "supergroup", "channel") for t in member_types)
                else (member_types[0] if member_types else "personal")
            )
            first_ts_candidates = [
                stats_map[mid]["first_timestamp_utc"]
                for mid in member_ids
                if stats_map[mid]["first_timestamp_utc"] is not None
            ]
            first_ts: int | None = min(first_ts_candidates) if first_ts_candidates else None

            best_ts: int | None = None
            best_msg_id = -1
            best_iso: str | None = None
            best_preview = ""
            for mid in member_ids:
                st = stats_map[mid]
                ts = st["last_timestamp_utc"]
                if ts is not None and (
                    best_ts is None
                    or ts > best_ts
                    or (ts == best_ts and st["last_msg_id"] > best_msg_id)
                ):
                    best_ts = ts
                    best_msg_id = st["last_msg_id"]
                    best_iso = st["last_timestamp_iso"]
                    best_preview = st["last_preview"]

            return {
                "target_id": f"g:{numeric_id}",
                "kind": "group",
                "id": numeric_id,
                "title": grow["title"],
                "sources": sources,
                "chat_type": chat_type,
                "message_count": total_msgs,
                "first_timestamp_utc": first_ts,
                "last_timestamp_utc": best_ts,
                "last_timestamp_iso": best_iso,
                "last_preview": best_preview,
                "member_chat_ids": member_ids,
            }

    def list_authors_by_chat(self, chat_ids: Sequence[int]) -> dict[int, list[str]]:
        """Batch-fetch distinct non-empty author names for many chats in one query."""
        result: dict[int, list[str]] = {int(cid): [] for cid in chat_ids}
        unique_ids = list(result.keys())
        if not unique_ids:
            return result
        with self._lock:
            for idx in range(0, len(unique_ids), 900):
                chunk = unique_ids[idx : idx + 900]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"""
                    SELECT DISTINCT chat_id, author
                    FROM messages
                    WHERE chat_id IN ({placeholders}) AND author != ''
                    """,
                    chunk,
                ).fetchall()
                for row in rows:
                    result[int(row["chat_id"])].append(str(row["author"]))
        return result

    def _resolve_target_locked(
        self, target_id: str
    ) -> tuple[str, int, list[int], dict[tuple[str, str], str]] | None:
        parsed = _parse_target_id(target_id)
        if parsed is None:
            return None
        kind, numeric_id = parsed
        if kind == "chat":
            row = self._conn.execute(
                "SELECT id FROM chats WHERE id = ?", (numeric_id,)
            ).fetchone()
            if row is None:
                return None
            return ("chat", numeric_id, [numeric_id], {})

        grow = self._conn.execute(
            "SELECT id FROM merged_groups WHERE id = ?", (numeric_id,)
        ).fetchone()
        if grow is None:
            return None
        members = self._conn.execute(
            "SELECT id FROM chats WHERE merged_group_id = ? ORDER BY id ASC",
            (numeric_id,),
        ).fetchall()
        member_ids = [int(r["id"]) for r in members]
        alias_rows = self._conn.execute(
            """
            SELECT source, original_author, canonical_author
            FROM author_aliases
            WHERE merged_group_id = ?
            """,
            (numeric_id,),
        ).fetchall()
        aliases = {
            (r["source"], r["original_author"]): r["canonical_author"]
            for r in alias_rows
        }
        return ("group", numeric_id, member_ids, aliases)

    def _resolve_reply_previews_locked(
        self,
        rows: Sequence[sqlite3.Row],
        aliases: dict[tuple[str, str], str],
    ) -> dict[tuple[int, str], dict[str, Any]]:
        refs_by_chat: dict[int, set[str]] = {}
        for row in rows:
            rep = row["reply_to_ext_id"]
            if rep:
                refs_by_chat.setdefault(int(row["chat_id"]), set()).add(str(rep))
        if not refs_by_chat:
            return {}

        previews: dict[tuple[int, str], dict[str, Any]] = {}
        cur = self._conn.cursor()
        for cid, ext_ids in refs_by_chat.items():
            ext_list = list(ext_ids)
            for idx in range(0, len(ext_list), 900):
                chunk = ext_list[idx : idx + 900]
                placeholders = ",".join("?" for _ in chunk)
                ref_rows = cur.execute(
                    f"""
                    SELECT id, chat_id, source, ext_msg_id, author, text, msg_type, media_json
                    FROM messages
                    WHERE chat_id = ? AND ext_msg_id IN ({placeholders})
                    """,
                    [cid, *chunk],
                ).fetchall()
                for ref in ref_rows:
                    src = ref["source"]
                    orig_author = ref["author"]
                    resolved_author = aliases.get((src, orig_author), orig_author)
                    ref_media = json.loads(ref["media_json"]) if ref["media_json"] else []
                    previews[(cid, ref["ext_msg_id"])] = {
                        "id": int(ref["id"]),
                        "author": resolved_author,
                        "text": _preview_text(
                            ref["text"], ref["msg_type"], ref_media, max_len=140
                        ),
                    }
        return previews

    def _fetch_favorite_ids_locked(self, msg_ids: Sequence[int]) -> set[int]:
        if not msg_ids:
            return set()
        found: set[int] = set()
        for idx in range(0, len(msg_ids), 900):
            chunk = list(msg_ids[idx : idx + 900])
            placeholders = ",".join("?" for _ in chunk)
            for frow in self._conn.execute(
                f"SELECT msg_id FROM favorites WHERE msg_id IN ({placeholders})",
                chunk,
            ):
                found.add(int(frow[0]))
        return found

    @staticmethod
    def _row_to_message_dict(
        row: sqlite3.Row,
        aliases: dict[tuple[str, str], str],
        reply_previews: dict[tuple[int, str], dict[str, Any]],
        favorite_ids: set[int] | None = None,
    ) -> dict[str, Any]:
        msg_id = int(row["id"])
        source = row["source"]
        original_author = row["author"]
        resolved_author = aliases.get((source, original_author), original_author)
        rep_ext = row["reply_to_ext_id"]
        reply_preview = (
            reply_previews.get((int(row["chat_id"]), str(rep_ext)))
            if rep_ext
            else None
        )
        return {
            "id": msg_id,
            "chat_id": int(row["chat_id"]),
            "source": source,
            "ext_msg_id": row["ext_msg_id"],
            "timestamp_utc": int(row["timestamp_utc"]),
            "timestamp_iso": row["timestamp_iso"],
            "source_tz": row["source_tz"],
            "author": resolved_author,
            "original_author": original_author,
            "author_id": row["author_id"],
            "text": row["text"],
            "entities": json.loads(row["entities_json"]) if row["entities_json"] else [],
            "type": row["msg_type"],
            "reply_to": rep_ext,
            "reply_preview": reply_preview,
            "forwarded_from": row["forwarded_from"],
            "media": json.loads(row["media_json"]) if row["media_json"] else [],
            "edited": row["edited_iso"],
            "reactions": json.loads(row["reactions_json"]) if row["reactions_json"] else [],
            "extra": json.loads(row["extra_json"]) if row["extra_json"] else {},
            "is_favorite": bool(msg_id in favorite_ids) if favorite_ids is not None else False,
        }

    def get_messages(
        self,
        target_id: str,
        offset: int = 0,
        limit: int = 100,
        around_msg_id: int | None = None,
    ) -> dict[str, Any]:
        """Fetch paginated chronological messages for a chat or merged group."""
        safe_offset = max(0, int(offset))
        safe_limit = max(0, int(limit))

        with self._lock:
            resolved = self._resolve_target_locked(target_id)
            if resolved is None:
                return {
                    "total": 0,
                    "offset": safe_offset,
                    "limit": safe_limit,
                    "highlight_index": None,
                    "messages": [],
                }
            _kind, _num_id, member_ids, aliases = resolved
            if not member_ids:
                return {
                    "total": 0,
                    "offset": safe_offset,
                    "limit": safe_limit,
                    "highlight_index": None,
                    "messages": [],
                }

            placeholders = ",".join("?" for _ in member_ids)
            total = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM messages WHERE chat_id IN ({placeholders})",
                    member_ids,
                ).fetchone()[0]
            )

            highlight_target_id: int | None = None
            if around_msg_id is not None and safe_limit > 0:
                target_row = self._conn.execute(
                    f"""
                    SELECT id, timestamp_utc
                    FROM messages
                    WHERE id = ? AND chat_id IN ({placeholders})
                    """,
                    [int(around_msg_id), *member_ids],
                ).fetchone()
                if target_row is not None:
                    highlight_target_id = int(target_row["id"])
                    target_ts = int(target_row["timestamp_utc"])
                    pos = int(
                        self._conn.execute(
                            f"""
                            SELECT COUNT(*) FROM messages
                            WHERE chat_id IN ({placeholders})
                              AND (timestamp_utc < ? OR (timestamp_utc = ? AND id < ?))
                            """,
                            [*member_ids, target_ts, target_ts, highlight_target_id],
                        ).fetchone()[0]
                    )
                    max_offset = max(0, total - safe_limit)
                    safe_offset = max(0, min(pos - safe_limit // 2, max_offset))

            rows = self._conn.execute(
                f"""
                SELECT *
                FROM messages
                WHERE chat_id IN ({placeholders})
                ORDER BY timestamp_utc ASC, id ASC
                LIMIT ? OFFSET ?
                """,
                [*member_ids, safe_limit, safe_offset],
            ).fetchall()

            reply_previews = self._resolve_reply_previews_locked(rows, aliases)
            favorite_ids = self._fetch_favorite_ids_locked([int(row["id"]) for row in rows])

        messages = [
            self._row_to_message_dict(row, aliases, reply_previews, favorite_ids)
            for row in rows
        ]
        highlight_index: int | None = None
        if highlight_target_id is not None:
            for idx, msg_dict in enumerate(messages):
                if msg_dict["id"] == highlight_target_id:
                    highlight_index = idx
                    break

        return {
            "total": total,
            "offset": safe_offset,
            "limit": safe_limit,
            "highlight_index": highlight_index,
            "messages": messages,
        }

    def iter_all_archive_messages(
        self,
        batch_size: int = 2000,
        *,
        include_reply_previews: bool = True,
        source: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Stream all messages across the entire archive chronologically using keyset pagination."""
        step = max(1, int(batch_size))
        norm_source = _normalize_source_filter(source)
        with self._lock:
            chat_ctx, aliases_by_group = self._load_chat_context_locked()

        last_ts: int | None = None
        last_id: int = -1

        while True:
            with self._lock:
                conds: list[str] = []
                params: list[Any] = []
                if norm_source is not None:
                    conds.append("source = ?")
                    params.append(norm_source)
                if last_ts is not None:
                    conds.append("(timestamp_utc > ? OR (timestamp_utc = ? AND id > ?))")
                    params.extend([last_ts, last_ts, last_id])
                where_sql = ("WHERE " + " AND ".join(conds)) if conds else ""
                rows = self._conn.execute(
                    f"""
                    SELECT *
                    FROM messages
                    {where_sql}
                    ORDER BY timestamp_utc ASC, id ASC
                    LIMIT ?
                    """,
                    [*params, step],
                ).fetchall()

                if not rows:
                    break

                reply_previews: dict[tuple[int, str], dict[str, Any]] = {}
                if include_reply_previews:
                    rows_by_gid: dict[int | None, list[sqlite3.Row]] = {}
                    for row in rows:
                        gid = chat_ctx.get(int(row["chat_id"]), {}).get("merged_group_id")
                        rows_by_gid.setdefault(gid, []).append(row)

                    for gid, gid_rows in rows_by_gid.items():
                        grp_aliases = aliases_by_group.get(gid, {}) if gid is not None else {}
                        reply_previews.update(
                            self._resolve_reply_previews_locked(gid_rows, grp_aliases)
                        )

                batch_dicts: list[dict[str, Any]] = []
                for row in rows:
                    gid = chat_ctx.get(int(row["chat_id"]), {}).get("merged_group_id")
                    grp_aliases = aliases_by_group.get(gid, {}) if gid is not None else {}
                    batch_dicts.append(
                        self._row_to_message_dict(row, grp_aliases, reply_previews)
                    )
                last_ts = int(rows[-1]["timestamp_utc"])
                last_id = int(rows[-1]["id"])

            for msg_dict in batch_dicts:
                yield msg_dict

            if len(batch_dicts) < step:
                break

    def iter_all_messages(
        self,
        target_id: str,
        batch_size: int = 2000,
        *,
        include_reply_previews: bool = True,
        source: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Stream all messages of a chat, merged group, or entire archive (``all``) chronologically."""
        if (target_id or "").strip().lower() == "all":
            yield from self.iter_all_archive_messages(
                batch_size=batch_size,
                include_reply_previews=include_reply_previews,
                source=source,
            )
            return

        step = max(1, int(batch_size))
        norm_source = _normalize_source_filter(source)
        with self._lock:
            resolved = self._resolve_target_locked(target_id)
            if resolved is None:
                return
            _kind, _num_id, member_ids, aliases = resolved
            if not member_ids:
                return

        placeholders = ",".join("?" for _ in member_ids)
        last_ts: int | None = None
        last_id: int = -1

        while True:
            with self._lock:
                conds: list[str] = [f"chat_id IN ({placeholders})"]
                params: list[Any] = list(member_ids)
                if norm_source is not None:
                    conds.append("source = ?")
                    params.append(norm_source)
                if last_ts is not None:
                    conds.append("(timestamp_utc > ? OR (timestamp_utc = ? AND id > ?))")
                    params.extend([last_ts, last_ts, last_id])
                where_sql = "WHERE " + " AND ".join(conds)
                rows = self._conn.execute(
                    f"""
                    SELECT *
                    FROM messages
                    {where_sql}
                    ORDER BY timestamp_utc ASC, id ASC
                    LIMIT ?
                    """,
                    [*params, step],
                ).fetchall()

                if not rows:
                    break
                reply_previews = (
                    self._resolve_reply_previews_locked(rows, aliases)
                    if include_reply_previews
                    else {}
                )
                batch_dicts = [
                    self._row_to_message_dict(row, aliases, reply_previews)
                    for row in rows
                ]
                last_ts = int(rows[-1]["timestamp_utc"])
                last_id = int(rows[-1]["id"])

            for msg_dict in batch_dicts:
                yield msg_dict

            if len(batch_dicts) < step:
                break

    def _load_chat_context_locked(
        self,
    ) -> tuple[dict[int, dict[str, Any]], dict[int, dict[tuple[str, str], str]]]:
        """Return chat metadata map and per-group alias map for search enrichment."""
        groups: dict[int, str] = {}
        for grow in self._conn.execute("SELECT id, title FROM merged_groups"):
            groups[int(grow["id"])] = grow["title"]

        chat_ctx: dict[int, dict[str, Any]] = {}
        for row in self._conn.execute(
            "SELECT id, source, title, merged_group_id FROM chats"
        ):
            cid = int(row["id"])
            gid = int(row["merged_group_id"]) if row["merged_group_id"] is not None else None
            chat_ctx[cid] = {
                "id": cid,
                "source": row["source"],
                "title": row["title"],
                "merged_group_id": gid,
                "group_title": groups.get(gid) if gid is not None else None,
            }

        aliases_by_group: dict[int, dict[tuple[str, str], str]] = {}
        for arow in self._conn.execute(
            "SELECT merged_group_id, source, original_author, canonical_author FROM author_aliases"
        ):
            gid = int(arow["merged_group_id"])
            aliases_by_group.setdefault(gid, {})[
                (arow["source"], arow["original_author"])
            ] = arow["canonical_author"]

        return chat_ctx, aliases_by_group

    def search_messages(
        self,
        query: str = "",
        target_id: str | None = None,
        author: str | None = None,
        date_from: int | None = None,
        date_to: int | None = None,
        filter_type: str | None = None,
        offset: int = 0,
        limit: int = 50,
        source: str | None = None,
    ) -> dict[str, Any]:
        """Full-text Russian search (case-insensitive + ё==е) with composable filters."""
        raw_query = query or ""
        normalized_query = normalize_ru(raw_query)
        fts_expr, match_terms = build_fts_query(raw_query)
        safe_offset = max(0, int(offset))
        safe_limit = max(0, int(limit))
        norm_source = _normalize_source_filter(source)

        with self._lock:
            explicit_raw_chat = False
            scoped_chat_ids: list[int] | None = None
            scoped_group_id: int | None = None

            if target_id:
                resolved = self._resolve_target_locked(target_id)
                if resolved is None or not resolved[2]:
                    return {
                        "total": 0,
                        "offset": safe_offset,
                        "limit": safe_limit,
                        "query": raw_query,
                        "normalized_query": normalized_query,
                        "items": [],
                    }
                kind, num_id, scoped_chat_ids, _ = resolved
                if kind == "chat":
                    explicit_raw_chat = True
                else:
                    scoped_group_id = num_id

            chat_ctx, aliases_by_group = self._load_chat_context_locked()

            conditions: list[str] = []
            params: list[Any] = []

            if fts_expr:
                # CROSS JOIN forces SQLite's query planner to drive from the FTS5 virtual
                # table first and probe messages by INTEGER PRIMARY KEY, preventing older
                # SQLite planners from scanning idx_messages_chat_ts_id and evaluating
                # FTS5 MATCH once per row.
                from_sql = "FROM messages_fts f CROSS JOIN messages m ON m.id = f.rowid"
                conditions.append("messages_fts MATCH ?")
                params.append(fts_expr)
            else:
                from_sql = "FROM messages m"
                if raw_query.strip():
                    # Punctuation/emoji-only query with no FTS tokens: fall back to substring scan.
                    needle = normalized_query.strip()
                    conditions.append("INSTR(norm_ru(m.text), ?) > 0")
                    params.append(needle)
                    match_terms = [needle]

            if scoped_chat_ids is not None:
                placeholders = ",".join("?" for _ in scoped_chat_ids)
                conditions.append(f"m.chat_id IN ({placeholders})")
                params.extend(scoped_chat_ids)

            if norm_source is not None:
                conditions.append("m.source = ?")
                params.append(norm_source)

            if author is not None and author.strip():
                norm_target_author = normalize_ru(author.strip())
                # Collect exact raw author names matching either directly or via canonical aliases.
                if scoped_chat_ids is not None:
                    placeholders = ",".join("?" for _ in scoped_chat_ids)
                    distinct_rows = self._conn.execute(
                        f"SELECT DISTINCT chat_id, source, author FROM messages WHERE chat_id IN ({placeholders})",
                        scoped_chat_ids,
                    ).fetchall()
                else:
                    distinct_rows = self._conn.execute(
                        "SELECT DISTINCT chat_id, source, author FROM messages"
                    ).fetchall()

                direct_authors: set[str] = set()
                alias_pairs: set[tuple[int, str]] = set()
                for drow in distinct_rows:
                    cid = int(drow["chat_id"])
                    src = drow["source"]
                    raw_auth = drow["author"]
                    if normalize_ru(raw_auth) == norm_target_author:
                        direct_authors.add(raw_auth)
                        continue
                    gid = scoped_group_id if scoped_group_id is not None else chat_ctx.get(cid, {}).get("merged_group_id")
                    if gid is not None and not explicit_raw_chat:
                        canon = aliases_by_group.get(gid, {}).get((src, raw_auth))
                        if canon and normalize_ru(canon) == norm_target_author:
                            alias_pairs.add((cid, raw_auth))

                if not direct_authors and not alias_pairs:
                    return {
                        "total": 0,
                        "offset": safe_offset,
                        "limit": safe_limit,
                        "query": raw_query,
                        "normalized_query": normalized_query,
                        "items": [],
                    }

                author_clauses: list[str] = []
                if direct_authors:
                    sorted_direct = sorted(direct_authors)
                    d_placeholders = ",".join("?" for _ in sorted_direct)
                    author_clauses.append(f"m.author IN ({d_placeholders})")
                    params.extend(sorted_direct)
                for cid, raw_auth in sorted(alias_pairs):
                    author_clauses.append("(m.chat_id = ? AND m.author = ?)")
                    params.extend([cid, raw_auth])
                conditions.append("(" + " OR ".join(author_clauses) + ")")

            if date_from is not None:
                conditions.append("m.timestamp_utc >= ?")
                params.append(int(date_from))
            if date_to is not None:
                conditions.append("m.timestamp_utc <= ?")
                params.append(int(date_to))

            if filter_type:
                ft_cond = _filter_type_sql(filter_type)
                if ft_cond is not None:
                    conditions.append(ft_cond[0])
                    params.extend(ft_cond[1])

            where_sql = ("WHERE " + " AND ".join(conditions)) if conditions else ""

            total = int(
                self._conn.execute(
                    f"SELECT COUNT(*) {from_sql} {where_sql}",
                    params,
                ).fetchone()[0]
            )

            rows = self._conn.execute(
                f"""
                SELECT m.id, m.chat_id, m.source, m.timestamp_utc, m.timestamp_iso,
                       m.author, m.text, m.msg_type, m.media_json
                {from_sql}
                {where_sql}
                ORDER BY m.timestamp_utc DESC, m.id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, safe_limit, safe_offset],
            ).fetchall()

        items: list[dict[str, Any]] = []
        for row in rows:
            cid = int(row["chat_id"])
            ctx = chat_ctx.get(cid, {})
            gid = ctx.get("merged_group_id")
            if gid is not None and not explicit_raw_chat:
                res_target_id = f"g:{gid}"
                chat_title = ctx.get("group_title") or ctx.get("title") or ""
                resolved_author = aliases_by_group.get(gid, {}).get(
                    (row["source"], row["author"]), row["author"]
                )
            else:
                res_target_id = f"c:{cid}"
                chat_title = ctx.get("title") or ""
                resolved_author = row["author"]

            media_list = json.loads(row["media_json"]) if row["media_json"] else []
            snippet = _build_snippet(
                row["text"], row["msg_type"], media_list, match_terms
            )
            items.append(
                {
                    "msg_id": int(row["id"]),
                    "chat_id": cid,
                    "target_id": res_target_id,
                    "chat_title": chat_title,
                    "source": row["source"],
                    "timestamp_utc": int(row["timestamp_utc"]),
                    "timestamp_iso": row["timestamp_iso"],
                    "author": resolved_author,
                    "text": row["text"],
                    "type": row["msg_type"],
                    "media": media_list,
                    "snippet": snippet,
                    "match_terms": list(match_terms),
                }
            )

        return {
            "total": total,
            "offset": safe_offset,
            "limit": safe_limit,
            "query": raw_query,
            "normalized_query": normalized_query,
            "items": items,
        }

    def list_authors(self, target_id: str | None = None) -> list[dict[str, Any]]:
        """List authors with source, canonical alias (if merged), and message counts."""
        with self._lock:
            aliases: dict[tuple[str, str], str] = {}
            if target_id is not None:
                resolved = self._resolve_target_locked(target_id)
                if resolved is None or not resolved[2]:
                    return []
                kind, _num_id, member_ids, group_aliases = resolved
                aliases = group_aliases
                if kind == "chat":
                    # If the standalone chat belongs to a merged group, surface its group aliases too.
                    gid_row = self._conn.execute(
                        "SELECT merged_group_id FROM chats WHERE id = ?",
                        (member_ids[0],),
                    ).fetchone()
                    if gid_row is not None and gid_row["merged_group_id"] is not None:
                        aliases = self.get_group_aliases(int(gid_row["merged_group_id"]))

                placeholders = ",".join("?" for _ in member_ids)
                rows = self._conn.execute(
                    f"""
                    SELECT source, author, COUNT(*) AS cnt
                    FROM messages
                    WHERE chat_id IN ({placeholders}) AND author != ''
                    GROUP BY source, author
                    ORDER BY cnt DESC, author ASC
                    """,
                    member_ids,
                ).fetchall()
                return [
                    {
                        "source": row["source"],
                        "author": row["author"],
                        "canonical_author": aliases.get(
                            (row["source"], row["author"]), row["author"]
                        ),
                        "count": int(row["cnt"]),
                    }
                    for row in rows
                ]

            # Global author list across all chats.
            chat_ctx, aliases_by_group = self._load_chat_context_locked()
            rows = self._conn.execute(
                """
                SELECT chat_id, source, author, COUNT(*) AS cnt
                FROM messages
                WHERE author != ''
                GROUP BY chat_id, source, author
                """
            ).fetchall()

        aggregated: dict[tuple[str, str, str], int] = {}
        for row in rows:
            cid = int(row["chat_id"])
            src = row["source"]
            raw_author = row["author"]
            gid = chat_ctx.get(cid, {}).get("merged_group_id")
            canon = (
                aliases_by_group.get(gid, {}).get((src, raw_author), raw_author)
                if gid is not None
                else raw_author
            )
            key = (src, raw_author, canon)
            aggregated[key] = aggregated.get(key, 0) + int(row["cnt"])

        result = [
            {
                "source": src,
                "author": raw_author,
                "canonical_author": canon,
                "count": cnt,
            }
            for (src, raw_author, canon), cnt in aggregated.items()
        ]
        result.sort(key=lambda item: (-item["count"], item["author"]))
        return result

    def get_imports_history(self) -> list[dict[str, Any]]:
        """Return import log entries ordered newest first."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, source, input_name, imported_at, chats_count,
                       added_messages, skipped_duplicates, media_saved,
                       connection_id, sync_run_id, warnings_json
                FROM imports
                ORDER BY id DESC
                """
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "source": row["source"],
                "input_name": row["input_name"],
                "imported_at": row["imported_at"],
                "chats_count": int(row["chats_count"]),
                "added_messages": int(row["added_messages"]),
                "skipped_duplicates": int(row["skipped_duplicates"]),
                "media_saved": int(row["media_saved"]),
                "connection_id": row["connection_id"],
                "sync_run_id": row["sync_run_id"],
                "warnings": json.loads(row["warnings_json"]) if row["warnings_json"] else [],
            }
            for row in rows
        ]

    def get_overview_stats(self) -> dict[str, int]:
        """Return high-level archive counts."""
        with self._lock:
            chats_count = int(
                self._conn.execute("SELECT COUNT(*) FROM chats").fetchone()[0]
            )
            groups_count = int(
                self._conn.execute("SELECT COUNT(*) FROM merged_groups").fetchone()[0]
            )
            messages_count = int(
                self._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            )
            media_count = int(
                self._conn.execute(
                    """
                    SELECT COALESCE(SUM(json_array_length(media_json)), 0)
                    FROM messages
                    WHERE media_kinds != ''
                    """
                ).fetchone()[0]
            )
            favorites_count = int(
                self._conn.execute("SELECT COUNT(*) FROM favorites").fetchone()[0]
            )
        return {
            "chats_count": chats_count,
            "groups_count": groups_count,
            "messages_count": messages_count,
            "media_count": media_count,
            "favorites_count": favorites_count,
        }

    # ------------------------------------------------------------------
    # Favorites, Timeline (DateJump), Media Gallery, and Home Overview
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_row_target_and_author(
        cid: int,
        source: str,
        raw_author: str,
        chat_ctx: dict[int, dict[str, Any]],
        aliases_by_group: dict[int, dict[tuple[str, str], str]],
        explicit_raw_chat: bool = False,
    ) -> tuple[str, str, str]:
        ctx = chat_ctx.get(cid, {})
        gid = ctx.get("merged_group_id")
        if gid is not None and not explicit_raw_chat:
            res_target_id = f"g:{gid}"
            chat_title = ctx.get("group_title") or ctx.get("title") or ""
            resolved_author = aliases_by_group.get(gid, {}).get(
                (source, raw_author), raw_author
            )
        else:
            res_target_id = f"c:{cid}"
            chat_title = ctx.get("title") or ""
            resolved_author = raw_author
        return res_target_id, chat_title, resolved_author

    def list_favorite_collections(self) -> list[dict[str, Any]]:
        """List user-created favorite collections with item counts."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT fc.id, fc.name, fc.created_at,
                       COUNT(f.msg_id) AS count
                FROM favorite_collections fc
                LEFT JOIN favorites f ON f.collection_id = fc.id
                GROUP BY fc.id
                ORDER BY fc.name COLLATE NOCASE ASC, fc.id ASC
                """
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "name": str(r["name"]),
                "count": int(r["count"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    def create_favorite_collection(self, name: str) -> dict[str, Any]:
        """Create a named favorite collection (idempotent on duplicate name, case-trimmed)."""
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("Укажите название подборки.")
        if len(clean_name) > 80:
            raise ValueError("Название подборки не должно превышать 80 символов.")
        now_iso = _utc_now_iso()
        with self._lock:
            existing = self._conn.execute(
                "SELECT id, name, created_at FROM favorite_collections WHERE name = ?",
                (clean_name,),
            ).fetchone()
            if existing is not None:
                cid = int(existing["id"])
                cnt = int(
                    self._conn.execute(
                        "SELECT COUNT(*) FROM favorites WHERE collection_id = ?",
                        (cid,),
                    ).fetchone()[0]
                )
                return {
                    "id": cid,
                    "name": str(existing["name"]),
                    "count": cnt,
                    "created_at": str(existing["created_at"]),
                }
            with self._conn:
                cur = self._conn.execute(
                    "INSERT INTO favorite_collections (name, created_at) VALUES (?, ?)",
                    (clean_name, now_iso),
                )
                cid = int(cur.lastrowid)
        return {
            "id": cid,
            "name": clean_name,
            "count": 0,
            "created_at": now_iso,
        }

    def delete_favorite_collection(self, collection_id: int) -> bool:
        """Delete a favorite collection (keeping its favorited messages intact with NULL collection)."""
        try:
            cid = int(collection_id)
        except (TypeError, ValueError):
            return False
        if cid <= 0:
            return False
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "DELETE FROM favorite_collections WHERE id = ?",
                    (cid,),
                )
                return cur.rowcount > 0

    def _validate_collection_id_locked(self, collection_id: int | None) -> int | None:
        if collection_id is None:
            return None
        try:
            cid = int(collection_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("Некорректный ID подборки.") from exc
        if cid <= 0:
            raise ValueError("Некорректный ID подборки.")
        row = self._conn.execute(
            "SELECT 1 FROM favorite_collections WHERE id = ?",
            (cid,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Подборка с ID {cid} не найдена.")
        return cid

    def add_favorite(
        self,
        msg_id: int,
        note: str = "",
        collection_id: int | None = _UNSET,
    ) -> bool:
        """Bookmark a message in ``favorites``; returns False if the message does not exist."""
        try:
            mid = int(msg_id)
        except (TypeError, ValueError):
            return False
        if mid <= 0:
            return False

        clean_note = str(note or "")
        now_iso = _utc_now_iso()
        with self._lock:
            exists = self._conn.execute(
                "SELECT 1 FROM messages WHERE id = ?",
                (mid,),
            ).fetchone()
            if exists is None:
                return False
            has_explicit_coll = collection_id is not _UNSET
            valid_cid = (
                self._validate_collection_id_locked(collection_id)
                if has_explicit_coll
                else None
            )
            with self._conn:
                if has_explicit_coll:
                    self._conn.execute(
                        """
                        INSERT INTO favorites (msg_id, note, collection_id, created_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(msg_id) DO UPDATE SET
                            note = excluded.note,
                            collection_id = excluded.collection_id,
                            created_at = excluded.created_at
                        """,
                        (mid, clean_note, valid_cid, now_iso),
                    )
                else:
                    self._conn.execute(
                        """
                        INSERT INTO favorites (msg_id, note, collection_id, created_at)
                        VALUES (?, ?, NULL, ?)
                        ON CONFLICT(msg_id) DO UPDATE SET
                            note = excluded.note,
                            created_at = excluded.created_at
                        """,
                        (mid, clean_note, now_iso),
                    )
        return True

    def update_favorite(
        self,
        msg_id: int,
        *,
        note: str | None = _UNSET,
        collection_id: int | None = _UNSET,
    ) -> bool:
        """Update note and/or collection_id of an existing favorite."""
        try:
            mid = int(msg_id)
        except (TypeError, ValueError):
            return False
        if mid <= 0:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT msg_id, note, collection_id FROM favorites WHERE msg_id = ?",
                (mid,),
            ).fetchone()
            if row is None:
                return False
            new_note = row["note"] if note is _UNSET else str(note or "")
            new_cid = (
                row["collection_id"]
                if collection_id is _UNSET
                else self._validate_collection_id_locked(collection_id)
            )
            with self._conn:
                self._conn.execute(
                    "UPDATE favorites SET note = ?, collection_id = ? WHERE msg_id = ?",
                    (new_note, new_cid, mid),
                )
        return True

    def remove_favorite(self, msg_id: int) -> bool:
        """Remove a message from ``favorites``; returns True if a row was deleted."""
        try:
            mid = int(msg_id)
        except (TypeError, ValueError):
            return False
        if mid <= 0:
            return False
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "DELETE FROM favorites WHERE msg_id = ?",
                    (mid,),
                )
                return cur.rowcount > 0

    def list_favorites(
        self,
        offset: int = 0,
        limit: int = 100,
        collection_id: int | None = None,
    ) -> dict[str, Any]:
        """Return paginated favorited messages enriched with merged target_id, author, and collection."""
        safe_offset = max(0, int(offset))
        safe_limit = max(0, int(limit))
        coll_filter: int | None = None
        if collection_id is not None:
            coll_filter = int(collection_id)

        with self._lock:
            chat_ctx, aliases_by_group = self._load_chat_context_locked()
            where_sql = ""
            params: list[Any] = []
            if coll_filter is not None:
                where_sql = "WHERE f.collection_id = ?"
                params.append(coll_filter)

            total = int(
                self._conn.execute(
                    f"""
                    SELECT COUNT(*)
                    FROM favorites f
                    JOIN messages m ON m.id = f.msg_id
                    {where_sql}
                    """,
                    params,
                ).fetchone()[0]
            )
            rows = self._conn.execute(
                f"""
                SELECT m.id, m.chat_id, m.source, m.author, m.timestamp_utc, m.timestamp_iso,
                       m.text, m.entities_json, m.msg_type, m.media_json,
                       f.note, f.collection_id, f.created_at AS saved_at,
                       fc.name AS collection_name
                FROM favorites f
                JOIN messages m ON m.id = f.msg_id
                LEFT JOIN favorite_collections fc ON fc.id = f.collection_id
                {where_sql}
                ORDER BY f.created_at DESC, m.timestamp_utc DESC, m.id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, safe_limit, safe_offset],
            ).fetchall()

        items: list[dict[str, Any]] = []
        for row in rows:
            cid = int(row["chat_id"])
            res_target_id, chat_title, resolved_author = self._resolve_row_target_and_author(
                cid, row["source"], row["author"], chat_ctx, aliases_by_group
            )
            items.append(
                {
                    "msg_id": int(row["id"]),
                    "target_id": res_target_id,
                    "chat_title": chat_title,
                    "source": row["source"],
                    "author": resolved_author,
                    "timestamp_utc": int(row["timestamp_utc"]),
                    "timestamp_iso": row["timestamp_iso"],
                    "text": row["text"],
                    "entities": json.loads(row["entities_json"]) if row["entities_json"] else [],
                    "type": row["msg_type"],
                    "media": json.loads(row["media_json"]) if row["media_json"] else [],
                    "note": row["note"],
                    "collection_id": int(row["collection_id"]) if row["collection_id"] is not None else None,
                    "collection_name": row["collection_name"],
                    "saved_at": row["saved_at"],
                }
            )

        return {
            "total": total,
            "offset": safe_offset,
            "limit": safe_limit,
            "items": items,
        }

    def get_chat_timeline(
        self,
        target_id: str,
        year: int | None = None,
        include_days: bool = False,
    ) -> dict[str, Any]:
        """Return per-year/per-month counts plus per-day heatmap data with each period's first msg_id."""
        clean_target = (target_id or "").strip()
        is_all = clean_target.lower() == "all"
        req_year = int(year) if year is not None else None

        with self._lock:
            member_ids: list[int] | None = None
            if not is_all:
                resolved = self._resolve_target_locked(clean_target)
                if resolved is None or not resolved[2]:
                    if req_year is None and not include_days:
                        return {"target_id": clean_target, "years": []}
                    return {
                        "target_id": clean_target,
                        "years": [],
                        "year_list": [],
                        "available_years": [],
                        "total_messages": 0,
                        "year": req_year,
                        "months": [],
                        "days": [],
                    }
                member_ids = resolved[2]

            if is_all:
                rows = self._conn.execute(
                    """
                    SELECT
                        CAST(strftime('%Y', timestamp_utc, 'unixepoch') AS INTEGER) AS y,
                        CAST(strftime('%m', timestamp_utc, 'unixepoch') AS INTEGER) AS m,
                        COUNT(*) AS cnt,
                        MIN(printf('%015d:%015d', timestamp_utc + 100000000000, id)) AS first_key
                    FROM messages
                    GROUP BY y, m
                    ORDER BY y DESC, m ASC
                    """
                ).fetchall()
            else:
                assert member_ids is not None
                placeholders = ",".join("?" for _ in member_ids)
                rows = self._conn.execute(
                    f"""
                    SELECT
                        CAST(strftime('%Y', timestamp_utc, 'unixepoch') AS INTEGER) AS y,
                        CAST(strftime('%m', timestamp_utc, 'unixepoch') AS INTEGER) AS m,
                        COUNT(*) AS cnt,
                        MIN(printf('%015d:%015d', timestamp_utc + 100000000000, id)) AS first_key
                    FROM messages
                    WHERE chat_id IN ({placeholders})
                    GROUP BY y, m
                    ORDER BY y DESC, m ASC
                    """,
                    member_ids,
                ).fetchall()

            years_map: dict[int, dict[str, Any]] = {}
            years_list: list[dict[str, Any]] = []
            total_messages = 0
            for row in rows:
                if row["y"] is None or row["m"] is None or not row["first_key"]:
                    continue
                year_val = int(row["y"])
                month_val = int(row["m"])
                cnt = int(row["cnt"])
                first_msg_id = int(str(row["first_key"]).split(":", 1)[1])
                total_messages += cnt

                year_entry = years_map.get(year_val)
                if year_entry is None:
                    year_entry = {"year": year_val, "count": 0, "months": []}
                    years_map[year_val] = year_entry
                    years_list.append(year_entry)
                year_entry["count"] += cnt
                year_entry["months"].append(
                    {
                        "month": month_val,
                        "count": cnt,
                        "first_msg_id": first_msg_id,
                    }
                )

            available_years = [int(y["year"]) for y in years_list]

            # Build per-day heatmap rows:
            # - if `year` is explicitly passed: days for that exact year
            # - else if `include_days` is True: days across all years
            # - else: days for the latest available year (so initial heatmap loads in 1 request)
            day_target_year: int | None = None
            if req_year is not None:
                day_target_year = req_year
            elif not include_days and available_years:
                day_target_year = available_years[0]

            days_list: list[dict[str, Any]] = []
            if available_years or req_year is not None:
                day_conds: list[str] = []
                day_params: list[Any] = []
                if member_ids is not None:
                    placeholders = ",".join("?" for _ in member_ids)
                    day_conds.append(f"chat_id IN ({placeholders})")
                    day_params.extend(member_ids)
                if day_target_year is not None:
                    y_start = _dt_to_unix_sec(datetime(day_target_year, 1, 1, tzinfo=timezone.utc))
                    y_end = _dt_to_unix_sec(datetime(day_target_year + 1, 1, 1, tzinfo=timezone.utc))
                    day_conds.append("timestamp_utc >= ? AND timestamp_utc < ?")
                    day_params.extend([y_start, y_end])
                day_where = ("WHERE " + " AND ".join(day_conds)) if day_conds else ""
                day_rows = self._conn.execute(
                    f"""
                    SELECT
                        strftime('%Y-%m-%d', timestamp_utc, 'unixepoch') AS d,
                        COUNT(*) AS cnt,
                        MIN(printf('%015d:%015d', timestamp_utc + 100000000000, id)) AS first_key
                    FROM messages
                    {day_where}
                    GROUP BY d
                    ORDER BY d ASC
                    """,
                    day_params,
                ).fetchall()
                for drow in day_rows:
                    if not drow["d"] or not drow["first_key"]:
                        continue
                    days_list.append(
                        {
                            "date": str(drow["d"]),
                            "count": int(drow["cnt"]),
                            "first_msg_id": int(str(drow["first_key"]).split(":", 1)[1]),
                        }
                    )

        active_year_months: list[dict[str, Any]] = []
        if day_target_year is not None and day_target_year in years_map:
            active_year_months = list(years_map[day_target_year]["months"])
        elif years_list:
            active_year_months = list(years_list[0]["months"])

        return {
            "target_id": clean_target,
            "years": years_list,
            "year_list": available_years,
            "available_years": available_years,
            "total_messages": total_messages,
            "year": day_target_year,
            "months": active_year_months,
            "days": days_list,
        }

    def get_media_gallery(
        self,
        target_id: str | None = None,
        kind: str = "all",
        offset: int = 0,
        limit: int = 60,
        source: str | None = None,
    ) -> dict[str, Any]:
        """Stream stored non-missing media items ordered newest first with per-kind counts."""
        safe_offset = max(0, int(offset))
        safe_limit = max(0, int(limit))
        norm_kind = (kind or "all").strip().lower() or "all"
        if norm_kind == "round":
            norm_kind = "round_video"
        norm_source = _normalize_source_filter(source)

        counts: dict[str, int] = {"all": 0}
        for k in _GALLERY_COUNT_KINDS:
            counts[k] = 0

        clean_target = (target_id or "").strip()
        if clean_target.lower() == "all":
            clean_target = ""

        with self._lock:
            explicit_raw_chat = False
            scoped_chat_ids: list[int] | None = None
            if clean_target:
                resolved = self._resolve_target_locked(clean_target)
                if resolved is None or not resolved[2]:
                    return {
                        "total": 0,
                        "offset": safe_offset,
                        "limit": safe_limit,
                        "counts": counts,
                        "items": [],
                    }
                resolved_kind, _num_id, scoped_chat_ids, _aliases = resolved
                if resolved_kind == "chat":
                    explicit_raw_chat = True

            chat_ctx, aliases_by_group = self._load_chat_context_locked()

            conds: list[str] = ["media_kinds != ''"]
            params: list[Any] = []
            if scoped_chat_ids is not None:
                placeholders = ",".join("?" for _ in scoped_chat_ids)
                conds.append(f"chat_id IN ({placeholders})")
                params.extend(scoped_chat_ids)
            if norm_source is not None:
                conds.append("source = ?")
                params.append(norm_source)

            where_sql = "WHERE " + " AND ".join(conds)
            cur = self._conn.execute(
                f"""
                SELECT id, chat_id, source, author, timestamp_utc, timestamp_iso, text, media_json
                FROM messages
                {where_sql}
                ORDER BY timestamp_utc DESC, id DESC
                """,
                params,
            )

            total = 0
            items: list[dict[str, Any]] = []
            page_end = safe_offset + safe_limit

            while True:
                batch = cur.fetchmany(1000)
                if not batch:
                    break
                for row in batch:
                    raw_media = row["media_json"]
                    if not raw_media or raw_media == "[]":
                        continue
                    try:
                        media_list = json.loads(raw_media)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(media_list, list):
                        continue

                    cid = int(row["chat_id"])
                    resolved_meta: tuple[str, str, str] | None = None

                    for mi in media_list:
                        if not isinstance(mi, dict):
                            continue
                        if bool(mi.get("missing")):
                            continue
                        rel = str(mi.get("stored_relpath") or "").strip().lstrip("/")
                        if not rel:
                            continue

                        item_kind = str(mi.get("kind") or "other").strip().lower() or "other"
                        counts["all"] += 1
                        if item_kind in counts and item_kind != "all":
                            counts[item_kind] += 1

                        if norm_kind != "all" and item_kind != norm_kind:
                            continue

                        match_idx = total
                        total += 1
                        if safe_offset <= match_idx < page_end:
                            if resolved_meta is None:
                                resolved_meta = self._resolve_row_target_and_author(
                                    cid,
                                    row["source"],
                                    row["author"],
                                    chat_ctx,
                                    aliases_by_group,
                                    explicit_raw_chat=explicit_raw_chat,
                                )
                            res_target_id, chat_title, resolved_author = resolved_meta
                            items.append(
                                {
                                    "msg_id": int(row["id"]),
                                    "target_id": res_target_id,
                                    "chat_title": chat_title,
                                    "source": row["source"],
                                    "author": resolved_author,
                                    "timestamp_utc": int(row["timestamp_utc"]),
                                    "timestamp_iso": row["timestamp_iso"],
                                    "caption": row["text"] or "",
                                    "kind": item_kind,
                                    "filename": str(mi.get("filename") or ""),
                                    "stored_relpath": rel,
                                    "url": f"/media/{rel}",
                                    "mime_type": mi.get("mime_type"),
                                    "duration_sec": mi.get("duration_sec"),
                                    "width": mi.get("width"),
                                    "height": mi.get("height"),
                                    "size_bytes": mi.get("size_bytes"),
                                }
                            )

        return {
            "total": total,
            "offset": safe_offset,
            "limit": safe_limit,
            "counts": counts,
            "items": items,
        }

    list_media_gallery = get_media_gallery

    def get_home_overview(
        self,
        data_dir: Path | None = None,
        today_utc: datetime | None = None,
        scheduler_status: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Compute real archive overview data for the Home / «В этот день» screen."""
        today = _ensure_utc_dt(today_utc)
        today_label = _format_ru_today_label(today)

        with self._lock:
            chat_ctx, aliases_by_group = self._load_chat_context_locked()

            # Discover archive timestamp bounds in O(log N) via idx_messages_ts_id.
            bounds_row = self._conn.execute(
                "SELECT MIN(timestamp_utc) AS min_ts, MAX(timestamp_utc) AS max_ts FROM messages"
            ).fetchone()
            min_ts = int(bounds_row["min_ts"]) if bounds_row and bounds_row["min_ts"] is not None else None
            max_ts = int(bounds_row["max_ts"]) if bounds_row and bounds_row["max_ts"] is not None else None

            # 1. Exact same-day memories from earlier years via indexed per-year UTC day windows.
            same_day_rows: list[sqlite3.Row] = []
            if min_ts is not None and max_ts is not None:
                min_year = _unix_sec_to_dt(min_ts).year
                max_year_bound = min(_unix_sec_to_dt(max_ts).year, today.year - 1)
                for yr in range(max_year_bound, min_year - 1, -1):
                    if today.month == 2 and today.day == 29 and not calendar.isleap(yr):
                        continue
                    d_start = _dt_to_unix_sec(datetime(yr, today.month, today.day, tzinfo=timezone.utc))
                    d_end = d_start + 86400
                    yr_day_rows = self._conn.execute(
                        """
                        SELECT id, chat_id, source, author, timestamp_utc, timestamp_iso,
                               text, msg_type, media_json
                        FROM messages
                        WHERE timestamp_utc >= ? AND timestamp_utc < ?
                          AND msg_type NOT IN ('system', 'deleted')
                        ORDER BY timestamp_utc DESC, id DESC
                        """,
                        (d_start, d_end),
                    ).fetchall()
                    if yr_day_rows:
                        same_day_rows.extend(yr_day_rows)

            same_day_by_year: dict[int, list[tuple[tuple[int, int, int], sqlite3.Row, str | None, list[dict[str, Any]]]]] = {}
            same_day_all_count_by_year: dict[int, int] = {}
            for row in same_day_rows:
                dt = _unix_sec_to_dt(int(row["timestamp_utc"]))
                yr = dt.year
                same_day_all_count_by_year[yr] = same_day_all_count_by_year.get(yr, 0) + 1
                media_list = json.loads(row["media_json"]) if row["media_json"] else []
                photo_url = _first_valid_photo_url(media_list)
                score = _memory_quality_score(row["text"], photo_url, int(row["timestamp_utc"]))
                if score[0] >= 0:
                    same_day_by_year.setdefault(yr, []).append((score, row, photo_url, media_list))

            for yr in same_day_by_year:
                same_day_by_year[yr].sort(key=lambda item: item[0], reverse=True)

            selected_memories_raw: list[tuple[sqlite3.Row, str | None, str]] = []
            used_memory_ids: set[int] = set()

            if same_day_by_year:
                for yr in sorted(same_day_by_year.keys(), reverse=True):
                    _sc, row, photo_url, _ml = same_day_by_year[yr][0]
                    mid = int(row["id"])
                    used_memory_ids.add(mid)
                    ago = _format_ru_years_ago(today.year - yr)
                    selected_memories_raw.append((row, photo_url, ago))
                    if len(selected_memories_raw) >= 6:
                        break
                if len(selected_memories_raw) < 3:
                    extra_pool: list[tuple[tuple[int, int, int], int, sqlite3.Row, str | None]] = []
                    for yr, entries in same_day_by_year.items():
                        for sc, row, photo_url, _ml in entries[1:]:
                            if int(row["id"]) not in used_memory_ids:
                                extra_pool.append((sc, yr, row, photo_url))
                    extra_pool.sort(key=lambda item: item[0], reverse=True)
                    for _sc, yr, row, photo_url in extra_pool:
                        if len(selected_memories_raw) >= 3:
                            break
                        used_memory_ids.add(int(row["id"]))
                        selected_memories_raw.append(
                            (row, photo_url, _format_ru_years_ago(today.year - yr))
                        )
            else:
                photo_rows = self._conn.execute(
                    """
                    SELECT id, chat_id, source, author, timestamp_utc, timestamp_iso,
                           text, msg_type, media_json
                    FROM messages
                    WHERE media_kinds != ''
                      AND (',' || media_kinds || ',') LIKE '%,photo,%'
                      AND msg_type NOT IN ('system', 'deleted')
                    ORDER BY timestamp_utc DESC, id DESC
                    LIMIT 200
                    """
                ).fetchall()
                text_rows = self._conn.execute(
                    """
                    SELECT id, chat_id, source, author, timestamp_utc, timestamp_iso,
                           text, msg_type, media_json
                    FROM messages
                    WHERE text != ''
                      AND msg_type NOT IN ('system', 'deleted')
                    ORDER BY timestamp_utc DESC, id DESC
                    LIMIT 200
                    """
                ).fetchall()

                seen_candidates: set[int] = set()
                fallback_candidates: list[tuple[tuple[int, int, int], sqlite3.Row, str | None]] = []
                for row in (*photo_rows, *text_rows):
                    mid = int(row["id"])
                    if mid in seen_candidates:
                        continue
                    seen_candidates.add(mid)
                    media_list = json.loads(row["media_json"]) if row["media_json"] else []
                    photo_url = _first_valid_photo_url(media_list)
                    score = _memory_quality_score(row["text"], photo_url, int(row["timestamp_utc"]))
                    if score[0] >= 0:
                        fallback_candidates.append((score, row, photo_url))

                fallback_candidates.sort(key=lambda item: item[0], reverse=True)
                chosen_chats: set[str] = set()
                deferred: list[tuple[sqlite3.Row, str | None]] = []
                for _sc, row, photo_url in fallback_candidates:
                    if len(selected_memories_raw) >= 5:
                        break
                    tid, _ct, _au = self._resolve_row_target_and_author(
                        int(row["chat_id"]), row["source"], row["author"], chat_ctx, aliases_by_group
                    )
                    if tid not in chosen_chats:
                        chosen_chats.add(tid)
                        selected_memories_raw.append((row, photo_url, "Из архива"))
                    else:
                        deferred.append((row, photo_url))
                for row, photo_url in deferred:
                    if len(selected_memories_raw) >= 5:
                        break
                    selected_memories_raw.append((row, photo_url, "Из архива"))

            memory_fav_ids = self._fetch_favorite_ids_locked(
                [int(row["id"]) for row, _photo, _ago in selected_memories_raw]
            )

            memories: list[dict[str, Any]] = []
            for row, photo_url, ago_label in selected_memories_raw:
                mid = int(row["id"])
                ts = int(row["timestamp_utc"])
                dt = _unix_sec_to_dt(ts)
                tid, chat_title, resolved_author = self._resolve_row_target_and_author(
                    int(row["chat_id"]), row["source"], row["author"], chat_ctx, aliases_by_group
                )
                memories.append(
                    {
                        "msg_id": mid,
                        "target_id": tid,
                        "chat_title": chat_title,
                        "source": row["source"],
                        "author": resolved_author,
                        "text": row["text"],
                        "timestamp_utc": ts,
                        "timestamp_iso": row["timestamp_iso"],
                        "date_label": _format_ru_memory_date(dt),
                        "ago_label": ago_label,
                        "photo_url": photo_url,
                        "is_favorite": mid in memory_fav_ids,
                    }
                )

            # 2. Other years: up to 5 representative memories from distinct years (indexed range counts).
            year_totals: list[tuple[int, int]] = []
            if min_ts is not None and max_ts is not None:
                min_yr = _unix_sec_to_dt(min_ts).year
                max_yr = _unix_sec_to_dt(max_ts).year
                if max_yr - min_yr <= 120:
                    for yr in range(max_yr, min_yr - 1, -1):
                        ys = _dt_to_unix_sec(datetime(yr, 1, 1, tzinfo=timezone.utc))
                        ye = _dt_to_unix_sec(datetime(yr + 1, 1, 1, tzinfo=timezone.utc))
                        cnt = int(
                            self._conn.execute(
                                "SELECT COUNT(*) FROM messages WHERE timestamp_utc >= ? AND timestamp_utc < ?",
                                (ys, ye),
                            ).fetchone()[0]
                        )
                        if cnt > 0:
                            year_totals.append((yr, cnt))
                else:
                    year_count_rows = self._conn.execute(
                        """
                        SELECT
                            CAST(strftime('%Y', timestamp_utc, 'unixepoch') AS INTEGER) AS y,
                            COUNT(*) AS cnt
                        FROM messages
                        GROUP BY y
                        ORDER BY y DESC
                        """
                    ).fetchall()
                    year_totals = [
                        (int(r["y"]), int(r["cnt"]))
                        for r in year_count_rows
                        if r["y"] is not None
                    ]

            earlier_years = [(y, cnt) for y, cnt in year_totals if y < today.year]
            chosen_years = earlier_years[:5] if earlier_years else year_totals[:5]

            other_years: list[dict[str, Any]] = []
            for yr, total_in_year in chosen_years:
                rep_row: sqlite3.Row | None = None
                rep_media: list[dict[str, Any]] = []
                yr_count = total_in_year

                if yr in same_day_by_year and same_day_by_year[yr]:
                    _sc, rep_row, _photo, rep_media = same_day_by_year[yr][0]
                    yr_count = same_day_all_count_by_year.get(yr, len(same_day_by_year[yr]))
                else:
                    y_start = _dt_to_unix_sec(datetime(yr, 1, 1, tzinfo=timezone.utc))
                    y_end = _dt_to_unix_sec(datetime(yr + 1, 1, 1, tzinfo=timezone.utc))
                    yr_rows = self._conn.execute(
                        """
                        SELECT id, chat_id, source, author, timestamp_utc, timestamp_iso,
                               text, msg_type, media_json
                        FROM messages
                        WHERE timestamp_utc >= ? AND timestamp_utc < ?
                          AND msg_type NOT IN ('system', 'deleted')
                        ORDER BY timestamp_utc DESC, id DESC
                        LIMIT 50
                        """,
                        (y_start, y_end),
                    ).fetchall()
                    best_score: tuple[int, int, int] | None = None
                    for cand in yr_rows:
                        c_media = json.loads(cand["media_json"]) if cand["media_json"] else []
                        c_photo = _first_valid_photo_url(c_media)
                        c_score = _memory_quality_score(
                            cand["text"], c_photo, int(cand["timestamp_utc"])
                        )
                        if best_score is None or c_score > best_score:
                            best_score = c_score
                            rep_row = cand
                            rep_media = c_media
                    if rep_row is None:
                        fallback_row = self._conn.execute(
                            """
                            SELECT id, chat_id, source, author, timestamp_utc, timestamp_iso,
                                   text, msg_type, media_json
                            FROM messages
                            WHERE timestamp_utc >= ? AND timestamp_utc < ?
                            ORDER BY timestamp_utc DESC, id DESC
                            LIMIT 1
                            """,
                            (y_start, y_end),
                        ).fetchone()
                        if fallback_row is not None:
                            rep_row = fallback_row
                            rep_media = (
                                json.loads(fallback_row["media_json"])
                                if fallback_row["media_json"]
                                else []
                            )

                if rep_row is None:
                    continue
                tid, chat_title, _resolved_author = self._resolve_row_target_and_author(
                    int(rep_row["chat_id"]),
                    rep_row["source"],
                    rep_row["author"],
                    chat_ctx,
                    aliases_by_group,
                )
                other_years.append(
                    {
                        "year": yr,
                        "msg_id": int(rep_row["id"]),
                        "target_id": tid,
                        "chat_title": chat_title,
                        "text": _preview_text(
                            rep_row["text"], rep_row["msg_type"], rep_media, max_len=140
                        ),
                        "count": yr_count,
                    }
                )

            # 3. Summary stats, platform counts, and sync summary.
            first_msg_row = self._conn.execute(
                "SELECT timestamp_iso FROM messages ORDER BY timestamp_utc ASC, id ASC LIMIT 1"
            ).fetchone()
            first_timestamp_iso = str(first_msg_row["timestamp_iso"]) if first_msg_row is not None else None

            last_import_row = self._conn.execute(
                "SELECT imported_at FROM imports ORDER BY id DESC LIMIT 1"
            ).fetchone()
            last_import_iso = str(last_import_row["imported_at"]) if last_import_row is not None else None

            custom_rows_home = self._conn.execute(
                "SELECT slug, display_name, short_label, color_light, color_dark, category FROM custom_platforms"
            ).fetchall()
            custom_map_home = {str(r["slug"]): dict(r) for r in custom_rows_home}
            platform_counts_raw: dict[str, dict[str, int]] = {}
            for prow in self._conn.execute("SELECT source, COUNT(*) AS cnt FROM chats GROUP BY source"):
                src = str(prow["source"])
                platform_counts_raw[src] = {"chats": int(prow["cnt"]), "messages": 0}
            for mrow in self._conn.execute("SELECT source, COUNT(*) AS cnt FROM messages GROUP BY source"):
                src = str(mrow["source"])
                entry = platform_counts_raw.setdefault(src, {"chats": 0, "messages": 0})
                entry["messages"] = int(mrow["cnt"])
            platform_counts: list[dict[str, Any]] = []
            for src, counts_dict in platform_counts_raw.items():
                meta = get_platform_meta(src, custom_map_home)
                platform_counts.append(
                    {
                        "source": src,
                        "label": meta.display_name,
                        "chats": counts_dict["chats"],
                        "messages": counts_dict["messages"],
                    }
                )
            platform_counts.sort(key=lambda item: (-item["messages"], -item["chats"], item["source"]))

            enabled_conn_ids = {
                int(r["id"])
                for r in self._conn.execute("SELECT id FROM connections WHERE enabled = 1").fetchall()
            }
            conn_total = int(self._conn.execute("SELECT COUNT(*) FROM connections").fetchone()[0])
            conn_errors = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM connections WHERE enabled = 1 AND last_error IS NOT NULL AND last_error != ''"
                ).fetchone()[0]
            )
            last_sync_row = self._conn.execute(
                "SELECT MAX(last_success_at) AS ts FROM connections"
            ).fetchone()
            last_sync_at = str(last_sync_row["ts"]) if last_sync_row and last_sync_row["ts"] else None
            next_run_row = self._conn.execute(
                "SELECT MIN(next_run_at) AS ts FROM connections WHERE enabled = 1 AND next_run_at IS NOT NULL AND next_run_at != ''"
            ).fetchone()
            next_run_at = str(next_run_row["ts"]) if next_run_row and next_run_row["ts"] else None
            last_vault_row = self._conn.execute(
                "SELECT MAX(finished_at) AS ts FROM vault_runs WHERE status = 'success'"
            ).fetchone()
            last_vault_backup_at = (
                str(last_vault_row["ts"]) if last_vault_row and last_vault_row["ts"] else None
            )
            db_running_runs = int(
                self._conn.execute("SELECT COUNT(*) FROM sync_runs WHERE status = 'running'").fetchone()[0]
            )

        sched = scheduler_status if isinstance(scheduler_status, dict) else {}
        active_runs_cnt = int(sched.get("active_runs", db_running_runs))
        enabled_cnt = len(enabled_conn_ids)
        sync_summary = {
            "running": bool(sched.get("running", True)),
            "paused": bool(sched.get("paused", False)),
            "active_connections": enabled_cnt,
            "enabled_connections": enabled_cnt,
            "active_runs": active_runs_cnt,
            "error_connections": conn_errors,
            "next_run_at": sched.get("next_run_at", next_run_at),
            "connections_count": conn_total,
            "enabled_count": enabled_cnt,
            "running_count": active_runs_cnt,
            "errors_count": conn_errors,
            "last_sync_at": last_sync_at,
            "last_vault_backup_at": last_vault_backup_at,
        }

        # 4. Stale WhatsApp chats (backward compatible) AND generalized stale_chats (> 60 days).
        raw_chats = self.list_raw_chats()
        wa_by_target: dict[str, tuple[str, int, str]] = {}
        stale_all_by_target: dict[str, tuple[str, str, int, str]] = {}
        for rc in raw_chats:
            last_ts = rc["last_timestamp_utc"]
            last_iso = rc["last_timestamp_iso"]
            if last_ts is None or not last_iso:
                continue
            gid = rc["merged_group_id"]
            if gid is not None:
                tid = f"g:{gid}"
                title = chat_ctx.get(int(rc["id"]), {}).get("group_title") or rc["title"]
            else:
                tid = f"c:{rc['id']}"
                title = rc["title"]

            if rc["source"] == "whatsapp":
                prev = wa_by_target.get(tid)
                if prev is None or int(last_ts) > prev[1]:
                    wa_by_target[tid] = (title, int(last_ts), str(last_iso))

            # For generalized stale_chats, exclude chats actively managed by an enabled auto-sync connection.
            rc_conn_id = rc.get("connection_id")
            if rc_conn_id is None or int(rc_conn_id) not in enabled_conn_ids:
                prev_all = stale_all_by_target.get(tid)
                if prev_all is None or int(last_ts) > prev_all[2]:
                    stale_all_by_target[tid] = (title, str(rc["source"]), int(last_ts), str(last_iso))

        stale_whatsapp: list[dict[str, Any]] = []
        for tid, (title, last_ts, last_iso) in wa_by_target.items():
            last_dt = _unix_sec_to_dt(last_ts)
            days_ago = (today - last_dt).days
            if days_ago > 60:
                stale_whatsapp.append(
                    {
                        "target_id": tid,
                        "title": title,
                        "days_ago": days_ago,
                        "label": _format_ru_stale_duration(days_ago),
                        "last_timestamp_iso": last_iso,
                    }
                )
        stale_whatsapp.sort(key=lambda item: (-item["days_ago"], item["title"]))
        stale_whatsapp = stale_whatsapp[:3]

        stale_chats: list[dict[str, Any]] = []
        for tid, (title, src, last_ts, last_iso) in stale_all_by_target.items():
            last_dt = _unix_sec_to_dt(last_ts)
            days_ago = (today - last_dt).days
            if days_ago > 60:
                stale_chats.append(
                    {
                        "target_id": tid,
                        "title": title,
                        "source": src,
                        "days_ago": days_ago,
                        "label": _format_ru_stale_duration(days_ago),
                        "last_timestamp_iso": last_iso,
                    }
                )
        stale_chats.sort(key=lambda item: (-item["days_ago"], item["title"]))
        stale_chats = stale_chats[:5]

        # 5. Recent chats and storage summary.
        recent_chats = self.list_chats()[:4]
        overview = self.get_overview_stats()
        effective_data_dir: Path | None = (
            Path(data_dir)
            if data_dir is not None
            else (None if self._is_memory else self.db_path.parent)
        )
        summary = {
            "chats_count": overview["chats_count"],
            "groups_count": overview["groups_count"],
            "messages_count": overview["messages_count"],
            "media_count": overview["media_count"],
            "favorites_count": overview["favorites_count"],
            "first_timestamp_iso": first_timestamp_iso,
            "last_import_iso": last_import_iso,
            "data_dir": str(effective_data_dir) if effective_data_dir is not None else "",
            "disk_bytes": _safe_dir_size_bytes(effective_data_dir),
        }

        return {
            "today_label": today_label,
            "memories": memories,
            "other_years": other_years,
            "stale_whatsapp": stale_whatsapp,
            "stale_chats": stale_chats,
            "platform_counts": platform_counts,
            "sync_summary": sync_summary,
            "recent_chats": recent_chats,
            "summary": summary,
        }

    # ------------------------------------------------------------------
    # Custom Platforms CRUD
    # ------------------------------------------------------------------

    def list_custom_platforms(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT slug, display_name, short_label, color_light, color_dark, category, created_at
                FROM custom_platforms
                ORDER BY display_name COLLATE NOCASE ASC, slug ASC
                """
            ).fetchall()
        return [
            {
                "slug": str(r["slug"]),
                "display_name": str(r["display_name"]),
                "short_label": str(r["short_label"]),
                "color_light": str(r["color_light"]),
                "color_dark": str(r["color_dark"]),
                "category": str(r["category"]),
                "builtin": False,
                "is_custom": True,
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    # --- Итоги года -------------------------------------------------------

    def get_message_time_span(self, not_before: int) -> tuple[int, int] | None:
        """Время первого и последнего сообщения, не считая дат раньше ``not_before``."""
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(timestamp_utc), MAX(timestamp_utc) FROM messages WHERE timestamp_utc >= ?",
                (int(not_before),),
            ).fetchone()
        return None if row is None or row[0] is None else (int(row[0]), int(row[1]))

    @staticmethod
    def _between_sql(
        real: tuple[int, int],
        wall: tuple[int, int],
        wall_sources: Sequence[str],
        skipped_types: Sequence[str],
    ) -> tuple[str, str, list[Any]]:
        """Условие «сообщение внутри периода» для двух видов времени.

        ``real`` это границы для точных моментов, ``wall`` для времени, записанного с часов
        человека без часового пояса. Возвращает выражение вида времени, условие и параметры.
        """
        marks = ",".join("?" for _ in wall_sources)
        is_wall = f"(source_tz IS NULL AND source IN ({marks}))"
        skipped = ",".join("?" for _ in skipped_types)
        where = (
            "timestamp_utc >= ? AND timestamp_utc < ? "
            f"AND msg_type NOT IN ({skipped}) "
            f"AND CASE WHEN {is_wall} THEN timestamp_utc >= ? AND timestamp_utc < ? "
            "ELSE timestamp_utc >= ? AND timestamp_utc < ? END"
        )
        params: list[Any] = [
            min(real[0], wall[0]), max(real[1], wall[1]), *skipped_types, *wall_sources, *wall, *real,
        ]
        return is_wall, where, params

    def count_messages_between(
        self,
        real: tuple[int, int],
        wall: tuple[int, int],
        *,
        wall_sources: Sequence[str],
        skipped_types: Sequence[str],
    ) -> int:
        _is_wall, where, params = self._between_sql(real, wall, wall_sources, skipped_types)
        with self._lock:
            row = self._conn.execute(f"SELECT COUNT(*) FROM messages WHERE {where}", params).fetchone()
        return int(row[0])

    def iter_messages_between(
        self,
        real: tuple[int, int],
        wall: tuple[int, int],
        *,
        wall_sources: Sequence[str],
        skipped_types: Sequence[str],
        batch_size: int = 5000,
    ) -> Iterator[tuple[int, int, str, bool, str | None, str]]:
        """Лёгкий проход по сообщениям периода: чат, время, источник, вид времени, медиа, текст."""
        is_wall, where, params = self._between_sql(real, wall, wall_sources, skipped_types)
        last_ts, last_id = min(real[0], wall[0]) - 1, -1
        while True:
            # Замок держим только на одну порцию, чтобы импорт и поиск не ждали весь подсчёт.
            with self._lock:
                rows = self._conn.execute(
                    f"""
                    SELECT id, chat_id, timestamp_utc, source, {is_wall},
                           CASE WHEN media_kinds = '' THEN NULL ELSE media_json END, text
                    FROM messages
                    WHERE (timestamp_utc, id) > (?, ?) AND {where}
                    ORDER BY timestamp_utc, id
                    LIMIT ?
                    """,
                    [*wall_sources, last_ts, last_id, *params, int(batch_size)],
                ).fetchall()
            for row in rows:
                yield int(row[1]), int(row[2]), str(row[3]), bool(row[4]), row[5], row[6] or ""
            if len(rows) < batch_size:
                return
            last_ts, last_id = int(rows[-1][2]), int(rows[-1][0])

    def get_chat_group_info(self) -> dict[int, tuple[str, str, str]]:
        """Для каждого чата: ключ (объединённые чаты дают один ключ), название, вид."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT c.id, c.merged_group_id, COALESCE(g.title, c.title), c.chat_type
                FROM chats c LEFT JOIN merged_groups g ON g.id = c.merged_group_id
                """
            ).fetchall()
        return {
            int(r[0]): (f"g:{r[1]}" if r[1] is not None else f"c:{r[0]}", str(r[2]), str(r[3]))
            for r in rows
        }

    def get_custom_platform_map(self) -> dict[str, PlatformMeta]:
        custom_list = self.list_custom_platforms()
        return {
            item["slug"]: get_platform_meta(item["slug"], {item["slug"]: item})
            for item in custom_list
        }

    def upsert_custom_platform(
        self,
        slug: str,
        display_name: str,
        *,
        short_label: str | None = None,
        color_light: str = "#5b5f66",
        color_dark: str = "#b0b4bc",
        category: str = "other",
    ) -> dict[str, Any]:
        canonical_slug = validate_custom_slug(slug)
        clean_name = str(display_name or "").strip()
        if not clean_name:
            raise ValueError("Укажите отображаемое название источника.")
        clean_short = (str(short_label or "").strip() or clean_name[:4].upper())[:8]
        c_light = sanitize_hex_color(color_light, "#5b5f66")
        c_dark = sanitize_hex_color(color_dark, "#b0b4bc")
        clean_cat = str(category or "other").strip().lower() or "other"
        now_iso = _utc_now_iso()

        with self._lock:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO custom_platforms (
                        slug, display_name, short_label, color_light, color_dark, category, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(slug) DO UPDATE SET
                        display_name = excluded.display_name,
                        short_label = excluded.short_label,
                        color_light = excluded.color_light,
                        color_dark = excluded.color_dark,
                        category = excluded.category
                    """,
                    (canonical_slug, clean_name, clean_short, c_light, c_dark, clean_cat, now_iso),
                )
            row = self._conn.execute(
                """
                SELECT slug, display_name, short_label, color_light, color_dark, category, created_at
                FROM custom_platforms
                WHERE slug = ?
                """,
                (canonical_slug,),
            ).fetchone()
        assert row is not None
        meta = get_platform_meta(canonical_slug, {canonical_slug: dict(row)})
        out = meta.to_dict()
        out["created_at"] = str(row["created_at"])
        return out

    def delete_custom_platform(self, slug: str) -> bool:
        raw = str(slug or "").strip().lower()
        if not raw:
            return False
        candidates = [raw]
        if not raw.startswith("custom:"):
            candidates.append(f"custom:{raw}")
        with self._lock:
            with self._conn:
                placeholders = ",".join("?" for _ in candidates)
                cur = self._conn.execute(
                    f"DELETE FROM custom_platforms WHERE slug IN ({placeholders})",
                    candidates,
                )
                return cur.rowcount > 0

    def list_all_platforms(self) -> list[dict[str, Any]]:
        """Return built-in + custom platforms enriched with live chat & message counts."""
        with self._lock:
            chat_counts: dict[str, int] = {
                str(r["source"]): int(r["cnt"])
                for r in self._conn.execute("SELECT source, COUNT(*) AS cnt FROM chats GROUP BY source")
            }
            msg_counts: dict[str, int] = {
                str(r["source"]): int(r["cnt"])
                for r in self._conn.execute("SELECT source, COUNT(*) AS cnt FROM messages GROUP BY source")
            }
            custom_rows = self._conn.execute(
                """
                SELECT slug, display_name, short_label, color_light, color_dark, category, created_at
                FROM custom_platforms
                ORDER BY display_name COLLATE NOCASE ASC, slug ASC
                """
            ).fetchall()

        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for meta in list_builtin_platforms():
            seen.add(meta.slug)
            result.append(
                meta.to_dict(
                    chats_count=chat_counts.get(meta.slug, 0),
                    messages_count=msg_counts.get(meta.slug, 0),
                )
            )
        for row in custom_rows:
            slug = str(row["slug"])
            seen.add(slug)
            meta = get_platform_meta(slug, {slug: dict(row)})
            entry = meta.to_dict(
                chats_count=chat_counts.get(slug, 0),
                messages_count=msg_counts.get(slug, 0),
            )
            entry["created_at"] = str(row["created_at"])
            result.append(entry)

        # Surface any unregistered sources already present in DB so they are never hidden.
        for extra_slug in sorted((set(chat_counts.keys()) | set(msg_counts.keys())) - seen):
            meta = get_platform_meta(extra_slug)
            result.append(
                meta.to_dict(
                    chats_count=chat_counts.get(extra_slug, 0),
                    messages_count=msg_counts.get(extra_slug, 0),
                )
            )
        return result

    # ------------------------------------------------------------------
    # Connections & Sync Runs CRUD
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_connection_dict(row: sqlite3.Row) -> dict[str, Any]:
        try:
            config = json.loads(row["config_json"]) if row["config_json"] else {}
        except json.JSONDecodeError:
            config = {}
        try:
            cursor = json.loads(row["cursor_json"]) if row["cursor_json"] else {}
        except json.JSONDecodeError:
            cursor = {}
        return {
            "id": int(row["id"]),
            "platform": str(row["platform"]),
            "connector_type": str(row["connector_type"]),
            "name": str(row["name"]),
            "enabled": bool(row["enabled"]),
            "schedule_minutes": int(row["schedule_minutes"]),
            "config": config if isinstance(config, dict) else {},
            "secret_ref": row["secret_ref"],
            "has_secret": bool(row["secret_ref"]),
            "cursor": cursor if isinstance(cursor, dict) else {},
            "auth_state": str(row["auth_state"]),
            "last_run_at": row["last_run_at"],
            "last_success_at": row["last_success_at"],
            "last_error": row["last_error"],
            "next_run_at": row["next_run_at"],
            "consecutive_failures": int(row["consecutive_failures"]),
            "total_synced_messages": int(row["total_synced_messages"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def list_connections(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            sql = "SELECT * FROM connections"
            if enabled_only:
                sql += " WHERE enabled = 1"
            sql += " ORDER BY id ASC"
            rows = self._conn.execute(sql).fetchall()
        return [self._row_to_connection_dict(r) for r in rows]

    def get_connection(self, connection_id: int) -> dict[str, Any] | None:
        try:
            cid = int(connection_id)
        except (TypeError, ValueError):
            return None
        with self._lock:
            row = self._conn.execute("SELECT * FROM connections WHERE id = ?", (cid,)).fetchone()
        return self._row_to_connection_dict(row) if row is not None else None

    def create_connection(
        self,
        platform: str,
        connector_type: str,
        name: str,
        *,
        enabled: bool = True,
        schedule_minutes: int = 60,
        config: dict[str, Any] | None = None,
        secret_ref: str | None = None,
        auth_state: str = "ready",
        next_run_at: str | None = None,
    ) -> dict[str, Any]:
        clean_platform = normalize_platform_slug(platform)
        clean_type = str(connector_type or "").strip().lower()
        clean_name = str(name or "").strip()
        if not clean_type:
            raise ValueError("Укажите тип подключения (connector_type).")
        if not clean_name:
            raise ValueError("Укажите название подключения.")
        sched = max(0, int(schedule_minutes))
        now_iso = _utc_now_iso()
        cfg_json = json.dumps(config or {}, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT INTO connections (
                        platform, connector_type, name, enabled, schedule_minutes,
                        config_json, secret_ref, cursor_json, auth_state,
                        next_run_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?, ?)
                    """,
                    (
                        clean_platform,
                        clean_type,
                        clean_name,
                        1 if enabled else 0,
                        sched,
                        cfg_json,
                        secret_ref,
                        str(auth_state or "ready"),
                        next_run_at,
                        now_iso,
                        now_iso,
                    ),
                )
                cid = int(cur.lastrowid)
            row = self._conn.execute("SELECT * FROM connections WHERE id = ?", (cid,)).fetchone()
        assert row is not None
        return self._row_to_connection_dict(row)

    def update_connection(
        self,
        connection_id: int,
        *,
        name: str = _UNSET,
        enabled: bool = _UNSET,
        schedule_minutes: int = _UNSET,
        config: dict[str, Any] = _UNSET,
        secret_ref: str | None = _UNSET,
        cursor: dict[str, Any] = _UNSET,
        auth_state: str = _UNSET,
        next_run_at: str | None = _UNSET,
        last_error: str | None = _UNSET,
        consecutive_failures: int = _UNSET,
    ) -> dict[str, Any] | None:
        try:
            cid = int(connection_id)
        except (TypeError, ValueError):
            return None
        with self._lock:
            row = self._conn.execute("SELECT * FROM connections WHERE id = ?", (cid,)).fetchone()
            if row is None:
                return None

            sets: list[str] = ["updated_at = ?"]
            params: list[Any] = [_utc_now_iso()]

            if name is not _UNSET:
                clean_name = str(name or "").strip()
                if not clean_name:
                    raise ValueError("Название подключения не может быть пустым.")
                sets.append("name = ?")
                params.append(clean_name)
            if enabled is not _UNSET:
                sets.append("enabled = ?")
                params.append(1 if enabled else 0)
            if schedule_minutes is not _UNSET:
                sets.append("schedule_minutes = ?")
                params.append(max(0, int(schedule_minutes)))
            if config is not _UNSET:
                sets.append("config_json = ?")
                params.append(json.dumps(config or {}, ensure_ascii=False, separators=(",", ":")))
            if secret_ref is not _UNSET:
                sets.append("secret_ref = ?")
                params.append(secret_ref)
            if cursor is not _UNSET:
                sets.append("cursor_json = ?")
                params.append(json.dumps(cursor or {}, ensure_ascii=False, separators=(",", ":")))
            if auth_state is not _UNSET:
                sets.append("auth_state = ?")
                params.append(str(auth_state))
            if next_run_at is not _UNSET:
                sets.append("next_run_at = ?")
                params.append(next_run_at)
            if last_error is not _UNSET:
                sets.append("last_error = ?")
                params.append(last_error)
            if consecutive_failures is not _UNSET:
                sets.append("consecutive_failures = ?")
                params.append(max(0, int(consecutive_failures)))

            params.append(cid)
            with self._conn:
                self._conn.execute(
                    f"UPDATE connections SET {', '.join(sets)} WHERE id = ?",
                    params,
                )
            updated_row = self._conn.execute(
                "SELECT * FROM connections WHERE id = ?", (cid,)
            ).fetchone()
        return self._row_to_connection_dict(updated_row) if updated_row is not None else None

    def delete_connection(self, connection_id: int) -> bool:
        try:
            cid = int(connection_id)
        except (TypeError, ValueError):
            return False
        with self._lock:
            with self._conn:
                cur = self._conn.execute("DELETE FROM connections WHERE id = ?", (cid,))
                return cur.rowcount > 0

    def update_connection_cursor(self, connection_id: int, cursor: dict[str, Any]) -> bool:
        updated = self.update_connection(connection_id, cursor=cursor)
        return updated is not None

    def record_connection_result(
        self,
        connection_id: int,
        *,
        status: str,
        added_messages: int = 0,
        error: str | None = None,
        next_run_at: str | None = None,
        cursor: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Update connection run metadata, failure counter, total synced count, and optional cursor."""
        try:
            cid = int(connection_id)
        except (TypeError, ValueError):
            return None
        now_iso = _utc_now_iso()
        is_ok = str(status).lower() in ("success", "partial")
        with self._lock:
            row = self._conn.execute("SELECT * FROM connections WHERE id = ?", (cid,)).fetchone()
            if row is None:
                return None

            new_failures = 0 if is_ok else int(row["consecutive_failures"]) + 1
            new_total = int(row["total_synced_messages"]) + max(0, int(added_messages))
            new_last_success = now_iso if is_ok else row["last_success_at"]
            new_last_error = None if (is_ok and not error) else error
            new_cursor_json = (
                json.dumps(cursor, ensure_ascii=False, separators=(",", ":"))
                if cursor is not None
                else row["cursor_json"]
            )
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE connections
                    SET last_run_at = ?, last_success_at = ?, last_error = ?,
                        next_run_at = ?, consecutive_failures = ?,
                        total_synced_messages = ?, cursor_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        now_iso,
                        new_last_success,
                        new_last_error,
                        next_run_at,
                        new_failures,
                        new_total,
                        new_cursor_json,
                        now_iso,
                        cid,
                    ),
                )
            updated_row = self._conn.execute(
                "SELECT * FROM connections WHERE id = ?", (cid,)
            ).fetchone()
        return self._row_to_connection_dict(updated_row) if updated_row is not None else None

    def create_sync_run(self, connection_id: int, trigger: str = "manual") -> int:
        now_iso = _utc_now_iso()
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT INTO sync_runs (connection_id, trigger, status, started_at)
                    VALUES (?, ?, 'running', ?)
                    """,
                    (int(connection_id), str(trigger or "manual"), now_iso),
                )
                return int(cur.lastrowid)

    def finish_sync_run(
        self,
        run_id: int,
        *,
        status: str,
        chats_touched: int = 0,
        added_messages: int = 0,
        skipped_duplicates: int = 0,
        media_saved: int = 0,
        error_message: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> bool:
        now_iso = _utc_now_iso()
        details_json = json.dumps(details or {}, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    """
                    UPDATE sync_runs
                    SET finished_at = ?, status = ?, chats_touched = ?,
                        added_messages = ?, skipped_duplicates = ?, media_saved = ?,
                        error_message = ?, details_json = ?
                    WHERE id = ?
                    """,
                    (
                        now_iso,
                        str(status),
                        int(chats_touched),
                        int(added_messages),
                        int(skipped_duplicates),
                        int(media_saved),
                        error_message,
                        details_json,
                        int(run_id),
                    ),
                )
                return cur.rowcount > 0

    def list_sync_runs(
        self,
        connection_id: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(500, int(limit)))
        with self._lock:
            if connection_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT r.*, c.name AS connection_name, c.platform, c.connector_type
                    FROM sync_runs r
                    JOIN connections c ON c.id = r.connection_id
                    WHERE r.connection_id = ?
                    ORDER BY r.id DESC
                    LIMIT ?
                    """,
                    (int(connection_id), safe_limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT r.*, c.name AS connection_name, c.platform, c.connector_type
                    FROM sync_runs r
                    JOIN connections c ON c.id = r.connection_id
                    ORDER BY r.id DESC
                    LIMIT ?
                    """,
                    (safe_limit,),
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                details = json.loads(r["details_json"]) if r["details_json"] else {}
            except json.JSONDecodeError:
                details = {}
            out.append(
                {
                    "id": int(r["id"]),
                    "connection_id": int(r["connection_id"]),
                    "connection_name": str(r["connection_name"]),
                    "platform": str(r["platform"]),
                    "connector_type": str(r["connector_type"]),
                    "trigger": str(r["trigger"]),
                    "status": str(r["status"]),
                    "started_at": str(r["started_at"]),
                    "finished_at": r["finished_at"],
                    "chats_touched": int(r["chats_touched"]),
                    "added_messages": int(r["added_messages"]),
                    "skipped_duplicates": int(r["skipped_duplicates"]),
                    "media_saved": int(r["media_saved"]),
                    "error_message": r["error_message"],
                    "details": details if isinstance(details, dict) else {},
                }
            )
        return out

    # ------------------------------------------------------------------
    # Local Archive Vault Targets & Runs CRUD
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_vault_target_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "name": str(row["name"]),
            "dest_dir": str(row["dest_dir"]),
            "enabled": bool(row["enabled"]),
            "schedule_minutes": int(row["schedule_minutes"]),
            "include_media": bool(row["include_media"]),
            "keep_snapshots": int(row["keep_snapshots"]),
            "last_run_at": row["last_run_at"],
            "last_status": row["last_status"],
            "last_error": row["last_error"],
            "last_size_bytes": int(row["last_size_bytes"]),
            "next_run_at": row["next_run_at"],
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def list_vault_targets(self, enabled_only: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            sql = "SELECT * FROM vault_targets"
            if enabled_only:
                sql += " WHERE enabled = 1"
            sql += " ORDER BY id ASC"
            rows = self._conn.execute(sql).fetchall()
        return [self._row_to_vault_target_dict(r) for r in rows]

    def get_vault_target(self, target_id: int) -> dict[str, Any] | None:
        try:
            tid = int(target_id)
        except (TypeError, ValueError):
            return None
        with self._lock:
            row = self._conn.execute("SELECT * FROM vault_targets WHERE id = ?", (tid,)).fetchone()
        return self._row_to_vault_target_dict(row) if row is not None else None

    def create_vault_target(
        self,
        name: str,
        dest_dir: str,
        *,
        enabled: bool = True,
        schedule_minutes: int = 1440,
        include_media: bool = True,
        keep_snapshots: int = 5,
        next_run_at: str | None = None,
    ) -> dict[str, Any]:
        clean_name = str(name or "").strip()
        clean_dest = str(dest_dir or "").strip()
        if not clean_name:
            raise ValueError("Укажите название резервной копии.")
        if not clean_dest:
            raise ValueError("Укажите папку назначения для резервной копии.")
        sched = max(0, int(schedule_minutes))
        keep = max(1, min(100, int(keep_snapshots)))
        now_iso = _utc_now_iso()
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT INTO vault_targets (
                        name, dest_dir, enabled, schedule_minutes,
                        include_media, keep_snapshots, next_run_at,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_name,
                        clean_dest,
                        1 if enabled else 0,
                        sched,
                        1 if include_media else 0,
                        keep,
                        next_run_at,
                        now_iso,
                        now_iso,
                    ),
                )
                tid = int(cur.lastrowid)
            row = self._conn.execute("SELECT * FROM vault_targets WHERE id = ?", (tid,)).fetchone()
        assert row is not None
        return self._row_to_vault_target_dict(row)

    def update_vault_target(
        self,
        target_id: int,
        *,
        name: str = _UNSET,
        dest_dir: str = _UNSET,
        enabled: bool = _UNSET,
        schedule_minutes: int = _UNSET,
        include_media: bool = _UNSET,
        keep_snapshots: int = _UNSET,
        next_run_at: str | None = _UNSET,
    ) -> dict[str, Any] | None:
        try:
            tid = int(target_id)
        except (TypeError, ValueError):
            return None
        with self._lock:
            row = self._conn.execute("SELECT * FROM vault_targets WHERE id = ?", (tid,)).fetchone()
            if row is None:
                return None

            sets: list[str] = ["updated_at = ?"]
            params: list[Any] = [_utc_now_iso()]

            if name is not _UNSET:
                clean_name = str(name or "").strip()
                if not clean_name:
                    raise ValueError("Название резервной копии не может быть пустым.")
                sets.append("name = ?")
                params.append(clean_name)
            if dest_dir is not _UNSET:
                clean_dest = str(dest_dir or "").strip()
                if not clean_dest:
                    raise ValueError("Папка назначения не может быть пустой.")
                sets.append("dest_dir = ?")
                params.append(clean_dest)
            if enabled is not _UNSET:
                sets.append("enabled = ?")
                params.append(1 if enabled else 0)
            if schedule_minutes is not _UNSET:
                sets.append("schedule_minutes = ?")
                params.append(max(0, int(schedule_minutes)))
            if include_media is not _UNSET:
                sets.append("include_media = ?")
                params.append(1 if include_media else 0)
            if keep_snapshots is not _UNSET:
                sets.append("keep_snapshots = ?")
                params.append(max(1, min(100, int(keep_snapshots))))
            if next_run_at is not _UNSET:
                sets.append("next_run_at = ?")
                params.append(next_run_at)

            params.append(tid)
            with self._conn:
                self._conn.execute(
                    f"UPDATE vault_targets SET {', '.join(sets)} WHERE id = ?",
                    params,
                )
            updated_row = self._conn.execute(
                "SELECT * FROM vault_targets WHERE id = ?", (tid,)
            ).fetchone()
        return self._row_to_vault_target_dict(updated_row) if updated_row is not None else None

    def delete_vault_target(self, target_id: int) -> bool:
        try:
            tid = int(target_id)
        except (TypeError, ValueError):
            return False
        with self._lock:
            with self._conn:
                cur = self._conn.execute("DELETE FROM vault_targets WHERE id = ?", (tid,))
                return cur.rowcount > 0

    def create_vault_run(self, target_id: int) -> int:
        now_iso = _utc_now_iso()
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT INTO vault_runs (target_id, started_at, status)
                    VALUES (?, ?, 'running')
                    """,
                    (int(target_id), now_iso),
                )
                return int(cur.lastrowid)

    def finish_vault_run(
        self,
        run_id: int,
        *,
        status: str,
        snapshot_path: str | None = None,
        db_bytes: int = 0,
        media_files_copied: int = 0,
        media_files_skipped: int = 0,
        error_message: str | None = None,
        next_run_at: str | None = _UNSET,
    ) -> bool:
        now_iso = _utc_now_iso()
        with self._lock:
            run_row = self._conn.execute(
                "SELECT target_id FROM vault_runs WHERE id = ?", (int(run_id),)
            ).fetchone()
            if run_row is None:
                return False
            tid = int(run_row["target_id"])
            with self._conn:
                self._conn.execute(
                    """
                    UPDATE vault_runs
                    SET finished_at = ?, status = ?, snapshot_path = ?,
                        db_bytes = ?, media_files_copied = ?, media_files_skipped = ?,
                        error_message = ?
                    WHERE id = ?
                    """,
                    (
                        now_iso,
                        str(status),
                        snapshot_path,
                        int(db_bytes),
                        int(media_files_copied),
                        int(media_files_skipped),
                        error_message,
                        int(run_id),
                    ),
                )
                t_sets = [
                    "last_run_at = ?",
                    "last_status = ?",
                    "last_error = ?",
                    "updated_at = ?",
                ]
                t_params: list[Any] = [now_iso, str(status), error_message, now_iso]
                if int(db_bytes) > 0:
                    t_sets.append("last_size_bytes = ?")
                    t_params.append(int(db_bytes))
                if next_run_at is not _UNSET:
                    t_sets.append("next_run_at = ?")
                    t_params.append(next_run_at)
                t_params.append(tid)
                self._conn.execute(
                    f"UPDATE vault_targets SET {', '.join(t_sets)} WHERE id = ?",
                    t_params,
                )
        return True

    def list_vault_runs(
        self,
        target_id: int | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(200, int(limit)))
        with self._lock:
            if target_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT r.*, t.name AS target_name, t.dest_dir
                    FROM vault_runs r
                    JOIN vault_targets t ON t.id = r.target_id
                    WHERE r.target_id = ?
                    ORDER BY r.id DESC
                    LIMIT ?
                    """,
                    (int(target_id), safe_limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT r.*, t.name AS target_name, t.dest_dir
                    FROM vault_runs r
                    JOIN vault_targets t ON t.id = r.target_id
                    ORDER BY r.id DESC
                    LIMIT ?
                    """,
                    (safe_limit,),
                ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "target_id": int(r["target_id"]),
                "target_name": str(r["target_name"]),
                "dest_dir": str(r["dest_dir"]),
                "started_at": str(r["started_at"]),
                "finished_at": r["finished_at"],
                "status": str(r["status"]),
                "snapshot_path": r["snapshot_path"],
                "db_bytes": int(r["db_bytes"]),
                "media_files_copied": int(r["media_files_copied"]),
                "media_files_skipped": int(r["media_files_skipped"]),
                "error_message": r["error_message"],
            }
            for r in rows
        ]
