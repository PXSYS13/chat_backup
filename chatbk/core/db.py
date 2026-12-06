"""Thread-safe SQLite + FTS5 archive database for Чат БК."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import TracebackType
from typing import Any, Iterator, Sequence

from chatbk.core.dedup import build_fts_query, normalize_ru
from chatbk.core.media import safe_fs_path
from chatbk.core.models import ChatInfo, Message, MessageType, ParseWarning, Source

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
            self._conn.commit()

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

    def upsert_chat(self, chat: ChatInfo) -> int:
        """Insert or update a chat by (source, external_id) and return its DB id."""
        source = chat.source.value if isinstance(chat.source, Source) else str(chat.source)
        external_id = str(chat.external_id)
        title = (chat.title or "").strip() or external_id
        chat_type = (chat.chat_type or "personal").strip() or "personal"
        now_iso = _utc_now_iso()

        with self._lock:
            cur = self._conn.cursor()
            row = cur.execute(
                "SELECT id, title, chat_type FROM chats WHERE source = ? AND external_id = ?",
                (source, external_id),
            ).fetchone()
            if row is not None:
                chat_db_id = int(row["id"])
                new_title = title or row["title"]
                new_type = chat_type or row["chat_type"]
                cur.execute(
                    "UPDATE chats SET title = ?, chat_type = ?, updated_at = ? WHERE id = ?",
                    (new_title, new_type, now_iso, chat_db_id),
                )
                self._conn.commit()
                return chat_db_id

            cur.execute(
                """
                INSERT INTO chats (
                    source, external_id, title, chat_type, merged_group_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, NULL, ?, ?)
                """,
                (source, external_id, title, chat_type, now_iso, now_iso),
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

    def insert_messages_batch(
        self,
        chat_db_id: int,
        items: Sequence[tuple[Message, str]],
    ) -> tuple[int, int]:
        """Batch-insert ``(Message, dedup_hash)`` pairs in one transaction with FTS5 sync.

        Returns ``(inserted_count, skipped_duplicates_count)``.
        """
        if not items:
            return (0, 0)

        # Prepare serialized tuples before taking the DB lock so concurrent readers stay responsive.
        prepared: list[tuple[tuple[Any, ...], str, str]] = []
        for msg, dedup_hash in items:
            source = msg.source.value if isinstance(msg.source, Source) else str(msg.source)
            msg_type = (
                msg.type.value if isinstance(msg.type, MessageType) else str(msg.type)
            )
            ts_utc = int(msg.timestamp_utc.timestamp())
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
            prepared.append((row_params, normalize_ru(text), normalize_ru(author)))

        inserted = 0
        skipped = 0
        fts_rows: list[tuple[int, str, str]] = []

        with self._lock:
            cur = self._conn.cursor()
            with self._conn:
                for row_params, norm_text, norm_author in prepared:
                    cur.execute(_INSERT_MSG_SQL, row_params)
                    if cur.rowcount == 1:
                        inserted += 1
                        fts_rows.append((int(cur.lastrowid), norm_text, norm_author))
                    else:
                        skipped += 1

                if fts_rows:
                    cur.executemany(_INSERT_FTS_SQL, fts_rows)
                    cur.execute(
                        "UPDATE chats SET updated_at = ? WHERE id = ?",
                        (_utc_now_iso(), chat_db_id),
                    )

        return (inserted, skipped)

    def record_import(
        self,
        source: str,
        input_name: str,
        chats_count: int,
        added_messages: int,
        skipped_duplicates: int,
        media_saved: int,
        warnings: Sequence[Any] = (),
    ) -> int:
        """Record an import summary row in ``imports`` and return its id."""
        warnings_json = json.dumps(
            [_serialize_warning(w) for w in warnings],
            ensure_ascii=False,
        )
        now_iso = _utc_now_iso()
        with self._lock:
            cur = self._conn.cursor()
            with self._conn:
                cur.execute(
                    """
                    INSERT INTO imports (
                        source, input_name, imported_at, chats_count,
                        added_messages, skipped_duplicates, media_saved, warnings_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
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
        """Fast per-chat message count and latest message preview using the composite index."""
        if not chat_ids:
            return {}
        stats: dict[int, dict[str, Any]] = {
            cid: {
                "message_count": 0,
                "last_timestamp_utc": None,
                "last_timestamp_iso": None,
                "last_preview": "",
                "last_msg_id": 0,
            }
            for cid in chat_ids
        }
        cur = self._conn.cursor()
        # Index-only grouped counts.
        placeholders = ",".join("?" for _ in chat_ids)
        for row in cur.execute(
            f"SELECT chat_id, COUNT(*) AS cnt FROM messages WHERE chat_id IN ({placeholders}) GROUP BY chat_id",
            list(chat_ids),
        ):
            stats[int(row["chat_id"])]["message_count"] = int(row["cnt"])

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

    def list_raw_chats(self) -> list[dict[str, Any]]:
        """Return every individual row from ``chats`` enriched with counts and last preview."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, source, external_id, title, chat_type,
                       merged_group_id, created_at, updated_at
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
                    "message_count": st["message_count"],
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

    def list_chats(self, include_standalone_in_groups: bool = False) -> list[dict[str, Any]]:
        """Return sidebar chat list (merged groups + standalone chats) sorted by latest activity."""
        with self._lock:
            chat_rows = self._conn.execute(
                """
                SELECT id, source, external_id, title, chat_type, merged_group_id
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
                    "last_timestamp_utc": st["last_timestamp_utc"],
                    "last_timestamp_iso": st["last_timestamp_iso"],
                    "last_preview": st["last_preview"],
                    "member_chat_ids": [cid],
                }
            )

        for grow in group_rows:
            gid = int(grow["id"])
            members = members_by_group.get(gid, [])
            if not members:
                continue
            member_ids = [int(m["id"]) for m in members]
            sources = list(dict.fromkeys(m["source"] for m in members))
            total_msgs = sum(stats_map[mid]["message_count"] for mid in member_ids)
            member_types = [m["chat_type"] for m in members]
            chat_type = (
                "group"
                if any(t in ("group", "supergroup", "channel") for t in member_types)
                else (member_types[0] if member_types else "personal")
            )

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
                    SELECT id, source, external_id, title, chat_type, merged_group_id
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
                    "last_timestamp_utc": st["last_timestamp_utc"],
                    "last_timestamp_iso": st["last_timestamp_iso"],
                    "last_preview": st["last_preview"],
                    "member_chat_ids": [numeric_id],
                    "merged_group_id": row["merged_group_id"],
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
                "last_timestamp_utc": best_ts,
                "last_timestamp_iso": best_iso,
                "last_preview": best_preview,
                "member_chat_ids": member_ids,
            }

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
    ) -> Iterator[dict[str, Any]]:
        """Stream all messages across the entire archive chronologically using keyset pagination."""
        step = max(1, int(batch_size))
        with self._lock:
            chat_ctx, aliases_by_group = self._load_chat_context_locked()

        last_ts: int | None = None
        last_id: int = -1

        while True:
            with self._lock:
                if last_ts is None:
                    rows = self._conn.execute(
                        """
                        SELECT *
                        FROM messages
                        ORDER BY timestamp_utc ASC, id ASC
                        LIMIT ?
                        """,
                        (step,),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        """
                        SELECT *
                        FROM messages
                        WHERE (timestamp_utc > ? OR (timestamp_utc = ? AND id > ?))
                        ORDER BY timestamp_utc ASC, id ASC
                        LIMIT ?
                        """,
                        (last_ts, last_ts, last_id, step),
                    ).fetchall()

                if not rows:
                    break

                # Resolve reply previews grouped by effective alias table.
                rows_by_gid: dict[int | None, list[sqlite3.Row]] = {}
                for row in rows:
                    gid = chat_ctx.get(int(row["chat_id"]), {}).get("merged_group_id")
                    rows_by_gid.setdefault(gid, []).append(row)

                reply_previews: dict[tuple[int, str], dict[str, Any]] = {}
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
    ) -> Iterator[dict[str, Any]]:
        """Stream all messages of a chat, merged group, or entire archive (``all``) chronologically."""
        if (target_id or "").strip().lower() == "all":
            yield from self.iter_all_archive_messages(batch_size=batch_size)
            return

        step = max(1, int(batch_size))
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
                if last_ts is None:
                    rows = self._conn.execute(
                        f"""
                        SELECT *
                        FROM messages
                        WHERE chat_id IN ({placeholders})
                        ORDER BY timestamp_utc ASC, id ASC
                        LIMIT ?
                        """,
                        [*member_ids, step],
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        f"""
                        SELECT *
                        FROM messages
                        WHERE chat_id IN ({placeholders})
                          AND (timestamp_utc > ? OR (timestamp_utc = ? AND id > ?))
                        ORDER BY timestamp_utc ASC, id ASC
                        LIMIT ?
                        """,
                        [*member_ids, last_ts, last_ts, last_id, step],
                    ).fetchall()

                if not rows:
                    break
                reply_previews = self._resolve_reply_previews_locked(rows, aliases)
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
    ) -> dict[str, Any]:
        """Full-text Russian search (case-insensitive + ё==е) with composable filters."""
        raw_query = query or ""
        normalized_query = normalize_ru(raw_query)
        fts_expr, match_terms = build_fts_query(raw_query)
        safe_offset = max(0, int(offset))
        safe_limit = max(0, int(limit))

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
                       added_messages, skipped_duplicates, media_saved, warnings_json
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

    def add_favorite(self, msg_id: int, note: str = "") -> bool:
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
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO favorites (msg_id, note, created_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(msg_id) DO UPDATE SET
                        note = excluded.note,
                        created_at = excluded.created_at
                    """,
                    (mid, clean_note, now_iso),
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

    def list_favorites(self, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        """Return paginated favorited messages enriched with merged target_id and canonical author."""
        safe_offset = max(0, int(offset))
        safe_limit = max(0, int(limit))

        with self._lock:
            chat_ctx, aliases_by_group = self._load_chat_context_locked()
            total = int(
                self._conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM favorites f
                    JOIN messages m ON m.id = f.msg_id
                    """
                ).fetchone()[0]
            )
            rows = self._conn.execute(
                """
                SELECT m.id, m.chat_id, m.source, m.author, m.timestamp_utc, m.timestamp_iso,
                       m.text, m.entities_json, m.msg_type, m.media_json,
                       f.note, f.created_at AS saved_at
                FROM favorites f
                JOIN messages m ON m.id = f.msg_id
                ORDER BY f.created_at DESC, m.timestamp_utc DESC, m.id DESC
                LIMIT ? OFFSET ?
                """,
                (safe_limit, safe_offset),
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
                    "saved_at": row["saved_at"],
                }
            )

        return {
            "total": total,
            "offset": safe_offset,
            "limit": safe_limit,
            "items": items,
        }

    def get_chat_timeline(self, target_id: str) -> dict[str, Any]:
        """Return per-year and per-month message counts with each month's first chronological msg_id."""
        clean_target = (target_id or "").strip()
        is_all = clean_target.lower() == "all"

        with self._lock:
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
                resolved = self._resolve_target_locked(clean_target)
                if resolved is None or not resolved[2]:
                    return {"target_id": clean_target, "years": []}
                member_ids = resolved[2]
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
        for row in rows:
            if row["y"] is None or row["m"] is None or not row["first_key"]:
                continue
            year_val = int(row["y"])
            month_val = int(row["m"])
            cnt = int(row["cnt"])
            first_msg_id = int(str(row["first_key"]).split(":", 1)[1])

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

        return {
            "target_id": clean_target,
            "years": years_list,
        }

    def get_media_gallery(
        self,
        target_id: str | None = None,
        kind: str = "all",
        offset: int = 0,
        limit: int = 60,
    ) -> dict[str, Any]:
        """Stream stored non-missing media items ordered newest first with per-kind counts."""
        safe_offset = max(0, int(offset))
        safe_limit = max(0, int(limit))
        norm_kind = (kind or "all").strip().lower() or "all"
        if norm_kind == "round":
            norm_kind = "round_video"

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

            if scoped_chat_ids is not None:
                placeholders = ",".join("?" for _ in scoped_chat_ids)
                cur = self._conn.execute(
                    f"""
                    SELECT id, chat_id, source, author, timestamp_utc, timestamp_iso, text, media_json
                    FROM messages
                    WHERE chat_id IN ({placeholders})
                      AND media_json != '[]' AND media_json != ''
                    ORDER BY timestamp_utc DESC, id DESC
                    """,
                    scoped_chat_ids,
                )
            else:
                cur = self._conn.execute(
                    """
                    SELECT id, chat_id, source, author, timestamp_utc, timestamp_iso, text, media_json
                    FROM messages
                    WHERE media_json != '[]' AND media_json != ''
                    ORDER BY timestamp_utc DESC, id DESC
                    """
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

    def get_home_overview(
        self,
        data_dir: Path | None = None,
        today_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Compute real archive overview data for the Home / «В этот день» screen."""
        today = _ensure_utc_dt(today_utc)
        today_label = _format_ru_today_label(today)
        month_day = f"{today.month:02d}-{today.day:02d}"

        with self._lock:
            chat_ctx, aliases_by_group = self._load_chat_context_locked()

            # 1. Exact same-day memories from earlier years.
            same_day_rows = self._conn.execute(
                """
                SELECT id, chat_id, source, author, timestamp_utc, timestamp_iso,
                       text, msg_type, media_json
                FROM messages
                WHERE strftime('%m-%d', timestamp_utc, 'unixepoch') = ?
                  AND CAST(strftime('%Y', timestamp_utc, 'unixepoch') AS INTEGER) < ?
                  AND msg_type NOT IN ('system', 'deleted')
                ORDER BY timestamp_utc DESC, id DESC
                """,
                (month_day, today.year),
            ).fetchall()

            same_day_by_year: dict[int, list[tuple[tuple[int, int, int], sqlite3.Row, str | None, list[dict[str, Any]]]]] = {}
            same_day_all_count_by_year: dict[int, int] = {}
            for row in same_day_rows:
                dt = datetime.fromtimestamp(int(row["timestamp_utc"]), tz=timezone.utc)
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
                # One best memory per distinct earlier year (newest earlier year first).
                for yr in sorted(same_day_by_year.keys(), reverse=True):
                    _sc, row, photo_url, _ml = same_day_by_year[yr][0]
                    mid = int(row["id"])
                    used_memory_ids.add(mid)
                    ago = _format_ru_years_ago(today.year - yr)
                    selected_memories_raw.append((row, photo_url, ago))
                    if len(selected_memories_raw) >= 6:
                        break
                # If fewer than 3 memories from distinct years, add up to 3 total highlights from same-day matches.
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
                # Honest fallback: top memorable photo/text highlights from the archive.
                photo_rows = self._conn.execute(
                    """
                    SELECT id, chat_id, source, author, timestamp_utc, timestamp_iso,
                           text, msg_type, media_json
                    FROM messages
                    WHERE (',' || media_kinds || ',') LIKE '%,photo,%'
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
                # Prefer diversity across distinct chats first, then fill up to 5.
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
                dt = datetime.fromtimestamp(ts, tz=timezone.utc)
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

            # 2. Other years: up to 5 representative memories from distinct years.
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
            year_totals: list[tuple[int, int]] = [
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
                    y_start = int(datetime(yr, 1, 1, tzinfo=timezone.utc).timestamp())
                    y_end = int(datetime(yr + 1, 1, 1, tzinfo=timezone.utc).timestamp())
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

            # 3. Summary stats (first message timestamp, last import timestamp, counts).
            first_msg_row = self._conn.execute(
                "SELECT timestamp_iso FROM messages ORDER BY timestamp_utc ASC, id ASC LIMIT 1"
            ).fetchone()
            first_timestamp_iso = str(first_msg_row["timestamp_iso"]) if first_msg_row is not None else None

            last_import_row = self._conn.execute(
                "SELECT imported_at FROM imports ORDER BY id DESC LIMIT 1"
            ).fetchone()
            last_import_iso = str(last_import_row["imported_at"]) if last_import_row is not None else None

        # 4. Stale WhatsApp chats (> 60 days older than today_utc, stalest first, up to 3).
        raw_chats = self.list_raw_chats()
        wa_by_target: dict[str, tuple[str, int, str]] = {}
        for rc in raw_chats:
            if rc["source"] != "whatsapp":
                continue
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
            prev = wa_by_target.get(tid)
            if prev is None or int(last_ts) > prev[1]:
                wa_by_target[tid] = (title, int(last_ts), str(last_iso))

        stale_whatsapp: list[dict[str, Any]] = []
        for tid, (title, last_ts, last_iso) in wa_by_target.items():
            last_dt = datetime.fromtimestamp(last_ts, tz=timezone.utc)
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
            "recent_chats": recent_chats,
            "summary": summary,
        }
