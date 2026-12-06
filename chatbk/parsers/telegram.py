"""Streaming Telegram Desktop JSON export parser for Чат БК."""

from __future__ import annotations

from collections import deque
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import hashlib
from html.parser import HTMLParser
import io
import json
import mimetypes
import os
from pathlib import Path, PurePosixPath
import re
import unicodedata
from typing import Any, BinaryIO, Callable, Iterator
import zipfile

from chatbk.core.models import (
    ChatInfo,
    MediaItem,
    Message,
    MessageType,
    ParsedChat,
    ParseWarning,
    Reaction,
    Source,
    TextEntity,
)
from chatbk.parsers.base import BaseParser, ExportFormatError, ParseSession

try:
    import ijson  # type: ignore[import-untyped]

    HAS_IJSON = True
except ImportError:  # pragma: no cover - exercised when ijson is absent
    ijson = None  # type: ignore[assignment]
    HAS_IJSON = False


_UTF8_BOM = b"\xef\xbb\xbf"

_CHAT_TYPE_MAP: dict[str, str] = {
    "personal_chat": "personal",
    "saved_messages": "saved_messages",
    "bot_chat": "bot",
    "private_group": "group",
    "public_group": "group",
    "private_supergroup": "group",
    "public_supergroup": "group",
    "private_channel": "channel",
    "public_channel": "channel",
}

_MEDIA_TYPE_MAP: dict[str, str] = {
    "voice_message": "voice",
    "video_message": "round_video",
    "video_file": "video",
    "animation": "video",
    "audio_file": "audio",
    "sticker": "sticker",
}

_EXTRA_MIME_MAP: dict[str, str] = {
    ".webp": "image/webp",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/opus",
    ".tgs": "application/x-tgsticker",
    ".webm": "video/webm",
    ".mp4": "video/mp4",
    ".vcf": "text/vcard",
}

_OMITTED_MEDIA_MARKERS: tuple[str, ...] = (
    "file not included",
    "file exceeds maximum size",
    "file unavailable",
    "change data exporting settings",
    "файл не включён",
    "файл не включен",
    "превышает максимальный размер",
    "измените настройки экспорта",
    "недоступен",
)

_ENTITY_EXTRA_KEYS: tuple[str, ...] = (
    "href",
    "language",
    "user_id",
    "document_id",
    "collapsed",
)

_WS_RE = re.compile(r"[ \t\r\n]+")
_PRIM_DELIM_RE = re.compile(r"[ \t\r\n,}\]]")
_SKIP_STRUCT_RE = re.compile(r'["{}\[\]]')
_SKIP_STR_RE = re.compile(r'["\\]')


class _JsonStreamError(ValueError):
    """Internal error raised when incremental JSON streaming encounters syntax issues."""


def _safe_fs_path(path: Path) -> Path:
    """Return a filesystem path safe for Windows long paths (>= 240 chars)."""
    resolved = path.resolve()
    if os.name == "nt":
        raw = str(resolved)
        if not raw.startswith("\\\\?\\") and len(raw) >= 240:
            if raw.startswith("\\\\"):
                return Path("\\\\?\\UNC\\" + raw[2:])
            return Path("\\\\?\\" + raw)
    return resolved


def _normalize_rel_path(raw_path: str) -> str | None:
    """Normalize a relative export media path to POSIX form, rejecting traversal."""
    cleaned = raw_path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        return None
    parts = PurePosixPath(cleaned).parts
    if not parts or any(part in ("..", "") for part in parts):
        return None
    return "/".join(parts)


def _norm_lookup_key(rel_path: str) -> str:
    """Casefolded NFC lookup key for cross-platform/macOS/Windows filename matching."""
    return unicodedata.normalize("NFC", rel_path).casefold()


def _is_omitted_media_placeholder(value: str) -> bool:
    """Return True if a Telegram photo/file string is an omitted-media placeholder."""
    stripped = value.strip()
    if not (stripped.startswith("(") and stripped.endswith(")")):
        return False
    lowered = stripped.casefold()
    return any(marker in lowered for marker in _OMITTED_MEDIA_MARKERS)


def _guess_mime(filename: str, explicit_mime: str | None = None) -> str | None:
    if explicit_mime and isinstance(explicit_mime, str) and explicit_mime.strip():
        return explicit_mime.strip()
    if not filename:
        return None
    ext = PurePosixPath(filename).suffix.lower()
    if ext in _EXTRA_MIME_MAP:
        return _EXTRA_MIME_MAP[ext]
    guessed, _ = mimetypes.guess_type(filename)
    return guessed


def _safe_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (ValueError, TypeError):
        return None


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _format_tz_offset(delta: timedelta) -> str | None:
    total_sec = round(delta.total_seconds())
    if abs(total_sec) > 14 * 3600:
        return None
    offset_min = round(total_sec / 60)
    sign = "+" if offset_min >= 0 else "-"
    abs_min = abs(offset_min)
    hours, minutes = divmod(abs_min, 60)
    return f"{sign}{hours:02d}:{minutes:02d}"


def _parse_tz_offset(tz_str: str | None) -> timezone | None:
    if not tz_str or len(tz_str) != 6 or tz_str[0] not in "+-" or tz_str[3] != ":":
        return None
    try:
        sign = 1 if tz_str[0] == "+" else -1
        hours = int(tz_str[1:3])
        minutes = int(tz_str[4:6])
        return timezone(timedelta(minutes=sign * (hours * 60 + minutes)))
    except ValueError:
        return None


def _parse_iso_datetime(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _parse_timestamps(
    raw_msg: dict[str, Any],
    warnings: list[ParseWarning],
    msg_id: str,
) -> tuple[datetime, str | None, datetime | None]:
    """Parse message timestamp_utc, source_tz, and optional edited timestamp."""
    raw_unix = raw_msg.get("date_unixtime")
    raw_date = raw_msg.get("date")

    ts_utc: datetime | None = None
    source_tz: str | None = None

    unix_int = _safe_int(raw_unix)
    dt_iso = _parse_iso_datetime(raw_date) if isinstance(raw_date, str) else None

    if unix_int is not None:
        try:
            ts_utc = datetime.fromtimestamp(unix_int, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            ts_utc = None

    if ts_utc is not None and dt_iso is not None:
        if dt_iso.tzinfo is not None:
            offset = dt_iso.utcoffset()
            if offset is not None:
                source_tz = _format_tz_offset(offset)
        else:
            delta = dt_iso.replace(tzinfo=timezone.utc) - ts_utc
            source_tz = _format_tz_offset(delta)
    elif ts_utc is None and dt_iso is not None:
        if dt_iso.tzinfo is not None:
            offset = dt_iso.utcoffset()
            if offset is not None:
                source_tz = _format_tz_offset(offset)
            ts_utc = dt_iso.astimezone(timezone.utc)
        else:
            ts_utc = dt_iso.replace(tzinfo=timezone.utc)

    if ts_utc is None:
        warnings.append(
            ParseWarning(
                code="invalid_timestamp",
                message="Не удалось разобрать дату сообщения Telegram, использована эпоха UTC.",
                context=f"msg_id={msg_id}",
            )
        )
        ts_utc = datetime(1970, 1, 1, tzinfo=timezone.utc)

    edited_utc: datetime | None = None
    edited_unix = _safe_int(raw_msg.get("edited_unixtime"))
    if edited_unix is not None:
        try:
            edited_utc = datetime.fromtimestamp(edited_unix, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            edited_utc = None
    if edited_utc is None and isinstance(raw_msg.get("edited"), str):
        dt_edited = _parse_iso_datetime(raw_msg["edited"])
        if dt_edited is not None:
            if dt_edited.tzinfo is not None:
                edited_utc = dt_edited.astimezone(timezone.utc)
            else:
                tz_obj = _parse_tz_offset(source_tz) or timezone.utc
                edited_utc = dt_edited.replace(tzinfo=tz_obj).astimezone(timezone.utc)

    return ts_utc, source_tz, edited_utc


def _extract_entity_extra(item: dict[str, Any]) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    for key in _ENTITY_EXTRA_KEYS:
        if key not in item:
            continue
        val = item[key]
        if val is None:
            continue
        if key == "language" and val == "":
            continue
        if key in ("href", "document_id") and val == "":
            continue
        extra[key] = val
    for key, val in item.items():
        if key in ("type", "text") or key in _ENTITY_EXTRA_KEYS or val is None:
            continue
        extra[key] = val
    return extra


def _flatten_segment_list(segments: list[Any]) -> tuple[str, list[TextEntity]]:
    parts: list[str] = []
    entities: list[TextEntity] = []
    offset = 0

    for item in segments:
        if isinstance(item, str):
            parts.append(item)
            offset += len(item)
        elif isinstance(item, dict):
            seg_text = item.get("text")
            if not isinstance(seg_text, str):
                seg_text = "" if seg_text is None else str(seg_text)
            seg_len = len(seg_text)
            ent_type = item.get("type")
            if isinstance(ent_type, str) and ent_type and ent_type != "plain" and seg_len > 0:
                entities.append(
                    TextEntity(
                        type=ent_type,
                        offset=offset,
                        length=seg_len,
                        extra=_extract_entity_extra(item),
                    )
                )
            parts.append(seg_text)
            offset += seg_len
        elif item is not None:
            as_str = str(item)
            parts.append(as_str)
            offset += len(as_str)

    return "".join(parts), entities


def _parse_text_and_entities(raw_msg: dict[str, Any]) -> tuple[str, list[TextEntity]]:
    """Extract clean flattened text and exact character-offset TextEntity objects."""
    raw_text = raw_msg.get("text")
    raw_entities = raw_msg.get("text_entities")

    if isinstance(raw_text, list):
        text, entities = _flatten_segment_list(raw_text)
        if not entities and isinstance(raw_entities, list) and raw_entities:
            ent_text, ent_list = _flatten_segment_list(raw_entities)
            if ent_list and ent_text == text:
                return text, ent_list
        return text, entities

    if isinstance(raw_text, str):
        if isinstance(raw_entities, list) and raw_entities:
            ent_text, ent_list = _flatten_segment_list(raw_entities)
            if ent_text == raw_text:
                return raw_text, ent_list
            if raw_text == "" and ent_text:
                return ent_text, ent_list
            # Fallback: align non-plain entity segments sequentially within raw_text.
            aligned: list[TextEntity] = []
            cursor = 0
            for item in raw_entities:
                if not isinstance(item, dict):
                    continue
                seg_text = item.get("text")
                if not isinstance(seg_text, str) or not seg_text:
                    continue
                ent_type = item.get("type")
                found = raw_text.find(seg_text, cursor)
                if found == -1:
                    continue
                if isinstance(ent_type, str) and ent_type and ent_type != "plain":
                    aligned.append(
                        TextEntity(
                            type=ent_type,
                            offset=found,
                            length=len(seg_text),
                            extra=_extract_entity_extra(item),
                        )
                    )
                cursor = found + len(seg_text)
            return raw_text, aligned
        return raw_text, []

    if isinstance(raw_entities, list) and raw_entities:
        return _flatten_segment_list(raw_entities)

    return "", []


def _format_duration_ru(seconds: int | float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _format_service_message(
    raw_msg: dict[str, Any],
    fallback_text: str,
) -> tuple[MessageType, str, dict[str, Any], str | None]:
    """Convert a Telegram service message into MessageType, Russian text, extra, and optional reply_to."""
    action = str(raw_msg.get("action") or "").strip()
    actor = str(raw_msg.get("actor") or raw_msg.get("from") or "").strip()
    members_raw = raw_msg.get("members")
    members = [str(m) for m in members_raw if m is not None] if isinstance(members_raw, list) else []
    title = str(raw_msg.get("title") or "").strip()
    duration = _safe_float(raw_msg.get("duration_seconds"))
    discard_reason = raw_msg.get("discard_reason")
    pinned_id = raw_msg.get("message_id")
    reply_to: str | None = None

    extra: dict[str, Any] = {}
    if action:
        extra["action"] = action
    if members:
        extra["members"] = members
    if title:
        extra["title"] = title
    if duration is not None:
        extra["duration_seconds"] = duration
    if discard_reason is not None:
        extra["discard_reason"] = str(discard_reason)
    if pinned_id is not None:
        extra["message_id"] = str(pinned_id)
    if raw_msg.get("inviter"):
        extra["inviter"] = str(raw_msg["inviter"])

    if action == "phone_call":
        reason = str(discard_reason or "").strip().lower()
        if reason == "missed":
            text = f"{actor}: пропущенный звонок" if actor else "Пропущенный звонок"
        elif reason == "busy":
            text = f"{actor}: звонок отклонён (занято)" if actor else "Звонок отклонён (занято)"
        elif duration is not None and duration > 0:
            dur_str = _format_duration_ru(duration)
            text = f"{actor}: звонок ({dur_str})" if actor else f"Звонок ({dur_str})"
        else:
            text = f"{actor}: звонок" if actor else "Звонок"
        return MessageType.CALL, text, extra, None

    if action == "group_call":
        if duration is not None and duration > 0:
            dur_str = _format_duration_ru(duration)
            text = f"Групповой звонок ({dur_str})"
        else:
            text = f"{actor} начал(а) групповой звонок" if actor else "Групповой звонок"
        return MessageType.CALL, text, extra, None

    if action == "invite_to_group_call":
        who = ", ".join(members)
        if actor and who:
            text = f"{actor} пригласил(а) в групповой звонок: {who}"
        elif who:
            text = f"Приглашение в групповой звонок: {who}"
        else:
            text = "Приглашение в групповой звонок"
        return MessageType.CALL, text, extra, None

    if action == "invite_members":
        who = ", ".join(members)
        if actor and who:
            text = f"{actor} добавил(а): {who}"
        elif who:
            text = f"Добавлены участники: {who}"
        else:
            text = f"{actor} добавил(а) участников" if actor else "Добавлены участники"
    elif action == "remove_members":
        who = ", ".join(members)
        if actor and len(members) == 1 and members[0] == actor:
            text = f"{actor} покинул(а) группу"
        elif actor and who:
            text = f"{actor} удалил(а): {who}"
        elif who:
            text = f"Удалены участники: {who}"
        else:
            text = f"{actor} покинул(а) группу" if actor else "Участник покинул группу"
    elif action == "join_group_by_link":
        inviter = str(raw_msg.get("inviter") or "").strip()
        if actor and inviter:
            text = f"{actor} присоединился(лась) по ссылке от {inviter}"
        elif actor:
            text = f"{actor} присоединился(лась) по ссылке"
        else:
            text = "Участник присоединился по ссылке"
    elif action == "join_group_by_request":
        text = f"{actor} присоединился(лась) по заявке" if actor else "Участник присоединился по заявке"
    elif action == "create_group":
        if actor and title:
            text = f"{actor} создал(а) группу «{title}»"
        elif title:
            text = f"Создана группа «{title}»"
        else:
            text = f"{actor} создал(а) группу" if actor else "Создана группа"
    elif action == "create_channel":
        if actor and title:
            text = f"{actor} создал(а) канал «{title}»"
        elif title:
            text = f"Создан канал «{title}»"
        else:
            text = "Создан канал"
    elif action == "edit_group_title":
        if actor and title:
            text = f"{actor} изменил(а) название на «{title}»"
        elif title:
            text = f"Название изменено на «{title}»"
        else:
            text = "Название группы изменено"
    elif action == "edit_group_photo":
        text = f"{actor} обновил(а) фото группы" if actor else "Фото группы обновлено"
    elif action == "delete_group_photo":
        text = f"{actor} удалил(а) фото группы" if actor else "Фото группы удалено"
    elif action == "pin_message":
        if pinned_id is not None:
            reply_to = str(pinned_id)
        text = f"{actor} закрепил(а) сообщение" if actor else "Закреплено сообщение"
    elif action == "migrate_from_group":
        text = (
            f"Группа «{title}» преобразована в супергруппу"
            if title
            else "Группа преобразована в супергруппу"
        )
    elif action == "migrate_to_supergroup":
        text = "Группа преобразована в супергруппу"
    elif action == "clear_history":
        text = "История чата очищена"
    elif action == "set_messages_ttl":
        period = _safe_int(raw_msg.get("period"))
        if period is not None:
            extra["period"] = period
            text = (
                f"{actor} установил(а) автоудаление сообщений ({period} сек.)"
                if actor
                else f"Установлено автоудаление сообщений ({period} сек.)"
            )
        else:
            text = "Изменены настройки автоудаления сообщений"
    elif action == "topic_created":
        text = f"{actor} создал(а) тему «{title}»" if actor and title else f"Создана тема «{title}»"
    elif action == "topic_edit":
        text = f"{actor} изменил(а) тему «{title}»" if actor and title else f"Изменена тема «{title}»"
    elif fallback_text:
        text = fallback_text
    elif action:
        text = f"{actor}: {action}" if actor else action
    else:
        text = "Системное сообщение"

    return MessageType.SYSTEM, text, extra, reply_to


class _MediaSource:
    """Abstract media lookup and opener backed by a directory or ZipFile."""

    def resolve(self, raw_rel_path: str) -> tuple[bool, str | None, int | None]:
        raise NotImplementedError

    def open(self, rel_path: str) -> BinaryIO | None:
        raise NotImplementedError


class _DirMediaSource(_MediaSource):
    """Media lookup/opener for an unpacked export folder (or result.json parent)."""

    def __init__(self, root: Path) -> None:
        self._root = root.resolve()
        self._root_str = str(self._root)
        self._norm_index: dict[str, tuple[str, Path]] | None = None

    def _is_within_root(self, candidate: Path) -> bool:
        try:
            candidate.resolve().relative_to(self._root)
            return True
        except ValueError:
            return False

    def _ensure_index(self) -> dict[str, tuple[str, Path]]:
        if self._norm_index is None:
            index: dict[str, tuple[str, Path]] = {}
            if self._root.is_dir():
                for dirpath, _dirnames, filenames in os.walk(self._root_str):
                    for fname in filenames:
                        full = Path(dirpath) / fname
                        try:
                            rel = full.relative_to(self._root).as_posix()
                        except ValueError:
                            continue
                        index.setdefault(_norm_lookup_key(rel), (rel, full))
            self._norm_index = index
        return self._norm_index

    def resolve(self, raw_rel_path: str) -> tuple[bool, str | None, int | None]:
        norm = _normalize_rel_path(raw_rel_path)
        if norm is None:
            return False, None, None
        direct = self._root.joinpath(*norm.split("/"))
        if self._is_within_root(direct):
            safe_direct = _safe_fs_path(direct)
            if safe_direct.is_file():
                try:
                    return True, norm, safe_direct.stat().st_size
                except OSError:
                    return True, norm, None
        # Fallback for case or Unicode NFC/NFD mismatch.
        hit = self._ensure_index().get(_norm_lookup_key(norm))
        if hit is not None:
            canonical_rel, full_path = hit
            safe_full = _safe_fs_path(full_path)
            if safe_full.is_file():
                try:
                    return True, canonical_rel, safe_full.stat().st_size
                except OSError:
                    return True, canonical_rel, None
        return False, norm, None

    def open(self, rel_path: str) -> BinaryIO | None:
        norm = _normalize_rel_path(rel_path)
        if norm is None:
            return None
        direct = self._root.joinpath(*norm.split("/"))
        if self._is_within_root(direct):
            safe_direct = _safe_fs_path(direct)
            if safe_direct.is_file():
                try:
                    return open(safe_direct, "rb")
                except OSError:
                    return None
        hit = self._ensure_index().get(_norm_lookup_key(norm))
        if hit is not None:
            _, full_path = hit
            safe_full = _safe_fs_path(full_path)
            if safe_full.is_file():
                try:
                    return open(safe_full, "rb")
                except OSError:
                    return None
        return None


def _decode_zip_name_variants(info: zipfile.ZipInfo) -> list[str]:
    """Return candidate decoded paths for a ZipInfo entry (handling non-UTF8 Cyrillic zips)."""
    names = [info.filename]
    if not (info.flag_bits & 0x800):
        try:
            raw_bytes = info.filename.encode("cp437")
        except UnicodeEncodeError:
            raw_bytes = b""
        if raw_bytes:
            for enc in ("utf-8", "cp866", "cp1251"):
                try:
                    decoded = raw_bytes.decode(enc)
                except UnicodeDecodeError:
                    continue
                if decoded not in names:
                    names.append(decoded)
    return names


class _ZipMediaSource(_MediaSource):
    """Media lookup/opener for a .zip export archive."""

    def __init__(self, zf: zipfile.ZipFile, base_prefixes: list[str] | str) -> None:
        self._zf = zf
        self._exact: dict[str, tuple[str, zipfile.ZipInfo]] = {}
        self._norm: dict[str, tuple[str, zipfile.ZipInfo]] = {}
        raw_prefixes = [base_prefixes] if isinstance(base_prefixes, str) else list(base_prefixes)
        prefix_slashes: list[str] = []
        for p in raw_prefixes:
            cleaned = p.strip("/")
            slash = f"{cleaned}/" if cleaned else ""
            if slash not in prefix_slashes:
                prefix_slashes.append(slash)
        if not prefix_slashes:
            prefix_slashes = [""]

        for info in zf.infolist():
            if info.is_dir():
                continue
            for candidate in _decode_zip_name_variants(info):
                posix = candidate.replace("\\", "/").lstrip("/")
                for prefix_slash in prefix_slashes:
                    if prefix_slash:
                        if not posix.startswith(prefix_slash):
                            continue
                        rel = posix[len(prefix_slash) :]
                    else:
                        rel = posix
                    norm_rel = _normalize_rel_path(rel)
                    if norm_rel is None:
                        continue
                    self._exact.setdefault(norm_rel, (norm_rel, info))
                    self._norm.setdefault(_norm_lookup_key(norm_rel), (norm_rel, info))

    def _lookup(self, raw_rel_path: str) -> tuple[str, zipfile.ZipInfo] | None:
        norm = _normalize_rel_path(raw_rel_path)
        if norm is None:
            return None
        hit = self._exact.get(norm)
        if hit is not None:
            return hit
        return self._norm.get(_norm_lookup_key(norm))

    def resolve(self, raw_rel_path: str) -> tuple[bool, str | None, int | None]:
        norm = _normalize_rel_path(raw_rel_path)
        if norm is None:
            return False, None, None
        hit = self._lookup(norm)
        if hit is not None:
            canonical_rel, info = hit
            return True, canonical_rel, info.file_size
        return False, norm, None

    def open(self, rel_path: str) -> BinaryIO | None:
        hit = self._lookup(rel_path)
        if hit is None:
            return None
        _, info = hit
        try:
            return self._zf.open(info, "r")
        except (KeyError, OSError, RuntimeError, zipfile.BadZipFile):
            return None


class _BomCountingStream(io.RawIOBase):
    """Binary stream wrapper that strips an optional leading UTF-8 BOM and counts bytes read."""

    def __init__(self, inner: BinaryIO) -> None:
        self._inner = inner
        self._started = False
        self._prefix = b""
        self.bytes_read = 0

    def readable(self) -> bool:
        return True

    def _prime_bom(self) -> None:
        self._started = True
        head = self._inner.read(3)
        if not head:
            return
        self.bytes_read += len(head)
        if head == _UTF8_BOM:
            self._prefix = b""
        else:
            self._prefix = head

    def read(self, size: int = -1) -> bytes:
        if not self._started:
            self._prime_bom()
        if size == 0:
            return b""
        if size is None or size < 0:
            rest = self._inner.read()
            self.bytes_read += len(rest)
            if self._prefix:
                out = self._prefix + rest
                self._prefix = b""
                return out
            return rest
        chunks: list[bytes] = []
        remaining = size
        if self._prefix:
            take = self._prefix[:remaining]
            self._prefix = self._prefix[len(take) :]
            chunks.append(take)
            remaining -= len(take)
        if remaining > 0:
            data = self._inner.read(remaining)
            self.bytes_read += len(data)
            if data:
                chunks.append(data)
        return b"".join(chunks)

    def readinto(self, b: bytearray | memoryview) -> int:
        data = self.read(len(b))
        n = len(data)
        b[:n] = data
        return n

    def read1(self, size: int = -1) -> bytes:
        return self.read(size)


class _IncrementalJsonReader:
    """Zero-dependency streaming JSON reader built on chunked raw_decode and O(1) skipping."""

    def __init__(self, text_stream: io.TextIOBase, chunk_size: int = 65536) -> None:
        self._stream = text_stream
        self._chunk_size = max(16, int(chunk_size))
        self._buf = ""
        self._pos = 0
        self._eof = False
        self._decoder = json.JSONDecoder()

    def _fill_more(self) -> bool:
        if self._eof:
            return False
        if self._pos > 0:
            self._buf = self._buf[self._pos :]
            self._pos = 0
        chunk = self._stream.read(self._chunk_size)
        if not chunk:
            self._eof = True
            return False
        self._buf += chunk
        return True

    def _ensure_non_empty(self) -> bool:
        while self._pos >= len(self._buf):
            if not self._fill_more():
                return False
        return True

    def skip_ws(self) -> None:
        while True:
            if not self._ensure_non_empty():
                return
            match = _WS_RE.match(self._buf, self._pos)
            if match is not None:
                self._pos = match.end()
                if self._pos >= len(self._buf):
                    continue
            return

    def peek(self) -> str:
        self.skip_ws()
        if self._pos >= len(self._buf):
            return ""
        return self._buf[self._pos]

    def expect(self, ch: str) -> None:
        actual = self.peek()
        if actual != ch:
            raise _JsonStreamError(f"Expected {ch!r}, got {actual!r}")
        self._pos += 1

    def read_string(self) -> str:
        if self.peek() != '"':
            raise _JsonStreamError(f"Expected JSON string key, got {self.peek()!r}")
        val = self.read_value()
        if not isinstance(val, str):
            raise _JsonStreamError("Decoded key is not a string")
        return val

    def read_value(self) -> Any:
        ch = self.peek()
        if not ch:
            raise _JsonStreamError("Unexpected end of JSON input")

        if ch in '{["':
            while True:
                try:
                    val, end = self._decoder.raw_decode(self._buf, self._pos)
                    self._pos = end
                    return val
                except json.JSONDecodeError as err:
                    if self._eof:
                        raise _JsonStreamError(str(err)) from err
                    if "Unterminated" in err.msg or err.pos >= len(self._buf) - 12:
                        if not self._fill_more():
                            raise _JsonStreamError(str(err)) from err
                        continue
                    raise _JsonStreamError(str(err)) from err

        # Primitive value (number, true, false, null): wait for delimiter or EOF
        # so numbers/keywords split across chunk boundaries are never truncated.
        while True:
            if _PRIM_DELIM_RE.search(self._buf, self._pos) is not None or self._eof:
                break
            if not self._fill_more():
                break
        try:
            val, end = self._decoder.raw_decode(self._buf, self._pos)
        except json.JSONDecodeError as err:
            raise _JsonStreamError(str(err)) from err
        if end < len(self._buf) and self._buf[end] not in " \t\r\n,}]":
            raise _JsonStreamError(f"Invalid trailing token after primitive: {self._buf[end]!r}")
        self._pos = end
        return val

    def _skip_string(self) -> None:
        self.expect('"')
        while True:
            if not self._ensure_non_empty():
                raise _JsonStreamError("Unterminated string while skipping JSON value")
            match = _SKIP_STR_RE.search(self._buf, self._pos)
            if match is None:
                self._buf = ""
                self._pos = 0
                continue
            found = match.group(0)
            if found == '"':
                self._pos = match.end()
                return
            # Backslash escape: skip the escaped character even across a chunk boundary.
            self._pos = match.end()
            if not self._ensure_non_empty():
                raise _JsonStreamError("Unterminated escape sequence in string")
            self._pos += 1

    def skip_value(self) -> None:
        ch = self.peek()
        if not ch:
            raise _JsonStreamError("Unexpected end of JSON while skipping value")
        if ch == '"':
            self._skip_string()
            return
        if ch not in "{[":
            self.read_value()
            return

        stack: list[str] = ["}" if ch == "{" else "]"]
        self._pos += 1
        while stack:
            if not self._ensure_non_empty():
                raise _JsonStreamError("Unexpected end of JSON inside nested container")
            match = _SKIP_STRUCT_RE.search(self._buf, self._pos)
            if match is None:
                self._buf = ""
                self._pos = 0
                continue
            token = match.group(0)
            self._pos = match.start()
            if token == '"':
                self._skip_string()
            elif token == "{":
                stack.append("}")
                self._pos += 1
            elif token == "[":
                stack.append("]")
                self._pos += 1
            else:
                expected = stack.pop()
                if token != expected:
                    raise _JsonStreamError(f"Mismatched closing token {token!r}, expected {expected!r}")
                self._pos += 1

    def expect_eof(self) -> None:
        self.skip_ws()
        if self._pos < len(self._buf) or self._fill_more():
            self.skip_ws()
            if self._pos < len(self._buf):
                raise _JsonStreamError(f"Unexpected trailing data in JSON: {self._buf[self._pos]!r}")


class _DrainableStream:
    """Wraps a forward-only per-chat message iterator so premature chat advances don't drop data."""

    def __init__(self, source_iter: Iterator[Message]) -> None:
        self._source: Iterator[Message] | None = source_iter
        self._buffer: deque[Message] = deque()
        self.exhausted = False

    def drain_to_buffer(self) -> None:
        if self.exhausted or self._source is None:
            return
        src = self._source
        self._source = None
        self.exhausted = True
        for item in src:
            self._buffer.append(item)

    def __iter__(self) -> Iterator[Message]:
        return self

    def __next__(self) -> Message:
        if self._buffer:
            return self._buffer.popleft()
        if self._source is None:
            raise StopIteration
        try:
            return next(self._source)
        except StopIteration:
            self._source = None
            self.exhausted = True
            raise


def _resolve_media_item(
    raw_path: str,
    kind: str,
    media_source: _MediaSource,
    *,
    explicit_filename: str | None = None,
    explicit_mime: str | None = None,
    width: int | None = None,
    height: int | None = None,
    duration_sec: float | None = None,
    json_size_bytes: int | None = None,
) -> MediaItem:
    """Resolve a Telegram photo/file/vcard path into a MediaItem with missing detection."""
    if _is_omitted_media_placeholder(raw_path):
        fname = (explicit_filename or "").strip()
        return MediaItem(
            kind=kind,
            filename=fname,
            source_path=None,
            mime_type=_guess_mime(fname, explicit_mime),
            width=width,
            height=height,
            duration_sec=duration_sec,
            missing=True,
            missing_reason="медиа не экспортировано",
            size_bytes=json_size_bytes,
        )

    exists, resolved_rel, actual_size = media_source.resolve(raw_path)
    base_name = PurePosixPath(resolved_rel).name if resolved_rel else PurePosixPath(raw_path.replace("\\", "/")).name
    fname = (explicit_filename or "").strip() or base_name
    mime = _guess_mime(fname or base_name, explicit_mime)
    size_bytes = actual_size if actual_size is not None else json_size_bytes

    if not exists:
        return MediaItem(
            kind=kind,
            filename=fname,
            source_path=resolved_rel,
            mime_type=mime,
            width=width,
            height=height,
            duration_sec=duration_sec,
            missing=True,
            missing_reason="файл не найден в экспорте",
            size_bytes=size_bytes,
        )

    return MediaItem(
        kind=kind,
        filename=fname,
        source_path=resolved_rel,
        mime_type=mime,
        width=width,
        height=height,
        duration_sec=duration_sec,
        missing=False,
        missing_reason=None,
        size_bytes=size_bytes,
    )


def _convert_raw_message(
    raw_msg: dict[str, Any],
    chat_external_id: str,
    index: int,
    media_source: _MediaSource,
    warnings: list[ParseWarning],
) -> Message:
    """Convert one Telegram raw message dict into a canonical Message."""
    raw_id = raw_msg.get("id")
    if raw_id is not None:
        msg_id = str(raw_id)
    else:
        msg_id = f"idx_{index}"
        warnings.append(
            ParseWarning(
                code="missing_message_id",
                message="У сообщения отсутствует поле id, назначен синтетический идентификатор.",
                context=f"chat_id={chat_external_id}, index={index}",
            )
        )

    ts_utc, source_tz, edited_utc = _parse_timestamps(raw_msg, warnings, msg_id)
    text, entities = _parse_text_and_entities(raw_msg)
    raw_type = str(raw_msg.get("type") or "message").strip().lower()

    extra: dict[str, Any] = {}
    media_items: list[MediaItem] = []

    raw_reply = raw_msg.get("reply_to_message_id")
    reply_to = str(raw_reply) if raw_reply is not None else None
    if raw_msg.get("reply_to_peer_id") is not None:
        extra["reply_to_peer_id"] = str(raw_msg["reply_to_peer_id"])

    raw_fwd = raw_msg.get("forwarded_from")
    forwarded_from = str(raw_fwd) if isinstance(raw_fwd, str) and raw_fwd else (str(raw_fwd) if raw_fwd is not None else None)
    if raw_msg.get("forwarded_from_id") is not None:
        extra["forwarded_from_id"] = str(raw_msg["forwarded_from_id"])
    if raw_msg.get("saved_from") is not None:
        extra["saved_from"] = str(raw_msg["saved_from"])
    if raw_msg.get("via_bot"):
        extra["via_bot"] = str(raw_msg["via_bot"])

    # Reactions
    reactions: list[Reaction] = []
    raw_reactions = raw_msg.get("reactions")
    if isinstance(raw_reactions, list):
        for r_item in raw_reactions:
            if not isinstance(r_item, dict):
                continue
            r_type = str(r_item.get("type") or "emoji")
            if r_type == "paid":
                emoji = "⭐"
            else:
                raw_emoji = r_item.get("emoji") or r_item.get("document_id")
                if not raw_emoji:
                    continue
                emoji = str(raw_emoji)
            count = _safe_int(r_item.get("count"))
            if count is None or count < 1:
                count = 1
            authors: list[str] = []
            recent = r_item.get("recent")
            if isinstance(recent, list):
                for rec in recent:
                    if isinstance(rec, dict) and rec.get("from"):
                        authors.append(str(rec["from"]))
            reactions.append(Reaction(emoji=emoji, count=count, authors=authors))

    # Service message branch
    if raw_type == "service":
        author = str(raw_msg.get("actor") or raw_msg.get("from") or "")
        raw_aid = raw_msg.get("actor_id") if raw_msg.get("actor_id") is not None else raw_msg.get("from_id")
        author_id = str(raw_aid) if raw_aid is not None else None
        msg_type, svc_text, svc_extra, svc_reply = _format_service_message(raw_msg, text)
        extra.update(svc_extra)
        if reply_to is None and svc_reply is not None:
            reply_to = svc_reply
        # Service actions like edit_group_photo may also attach a photo.
        raw_photo = raw_msg.get("photo")
        if isinstance(raw_photo, str) and raw_photo.strip():
            media_items.append(
                _resolve_media_item(
                    raw_photo,
                    "photo",
                    media_source,
                    width=_safe_int(raw_msg.get("width")),
                    height=_safe_int(raw_msg.get("height")),
                    json_size_bytes=_safe_int(raw_msg.get("photo_file_size")),
                )
            )
        return Message(
            source=Source.TELEGRAM.value,
            chat_id=chat_external_id,
            msg_id=msg_id,
            timestamp_utc=ts_utc,
            source_tz=source_tz,
            author=author,
            author_id=author_id,
            text=svc_text,
            entities=entities,
            type=msg_type,
            reply_to=reply_to,
            forwarded_from=forwarded_from,
            media=media_items,
            edited=edited_utc,
            reactions=reactions,
            extra=extra,
        )

    # Normal message author
    raw_from = raw_msg.get("from")
    author = str(raw_from) if raw_from is not None else ""
    raw_from_id = raw_msg.get("from_id")
    author_id = str(raw_from_id) if raw_from_id is not None else None

    width = _safe_int(raw_msg.get("width"))
    height = _safe_int(raw_msg.get("height"))
    duration = _safe_float(raw_msg.get("duration_seconds"))
    raw_media_type = str(raw_msg.get("media_type") or "").strip().lower()

    # Photo field
    raw_photo = raw_msg.get("photo")
    if isinstance(raw_photo, str) and raw_photo.strip():
        media_items.append(
            _resolve_media_item(
                raw_photo,
                "photo",
                media_source,
                width=width,
                height=height,
                json_size_bytes=_safe_int(raw_msg.get("photo_file_size")),
            )
        )

    # File field (video, voice, round_video, animation, audio, sticker, generic document)
    raw_file = raw_msg.get("file")
    if isinstance(raw_file, str) and raw_file.strip():
        file_kind = _MEDIA_TYPE_MAP.get(raw_media_type, "document")
        if raw_media_type == "animation":
            extra["animation"] = True
        media_items.append(
            _resolve_media_item(
                raw_file,
                file_kind,
                media_source,
                explicit_filename=raw_msg.get("file_name") if isinstance(raw_msg.get("file_name"), str) else None,
                explicit_mime=raw_msg.get("mime_type") if isinstance(raw_msg.get("mime_type"), str) else None,
                width=width,
                height=height,
                duration_sec=duration,
                json_size_bytes=_safe_int(raw_msg.get("file_size")),
            )
        )

    if raw_msg.get("performer"):
        extra["performer"] = str(raw_msg["performer"])
    if raw_msg.get("title") and raw_media_type == "audio_file":
        extra["audio_title"] = str(raw_msg["title"])

    # Thumbnail resolution (stored in extra so it doesn't duplicate the primary video/sticker attachment)
    raw_thumb = raw_msg.get("thumbnail")
    if isinstance(raw_thumb, str) and raw_thumb.strip():
        if _is_omitted_media_placeholder(raw_thumb):
            extra["thumbnail"] = None
            extra["thumbnail_missing"] = True
            extra["thumbnail_missing_reason"] = "медиа не экспортировано"
        else:
            t_exists, t_rel, _t_size = media_source.resolve(raw_thumb)
            extra["thumbnail"] = t_rel
            if not t_exists:
                extra["thumbnail_missing"] = True
                extra["thumbnail_missing_reason"] = "файл не найден в экспорте"

    # Contact vCard file
    raw_vcard = raw_msg.get("contact_vcard")
    if isinstance(raw_vcard, str) and raw_vcard.strip():
        media_items.append(
            _resolve_media_item(
                raw_vcard,
                "contact",
                media_source,
                explicit_mime="text/vcard",
                json_size_bytes=_safe_int(raw_msg.get("contact_vcard_file_size")),
            )
        )

    # Special structured types: poll, location, contact, sticker
    msg_type = MessageType.TEXT

    raw_poll = raw_msg.get("poll")
    raw_loc = raw_msg.get("location_information")
    raw_contact = raw_msg.get("contact_information")

    if isinstance(raw_poll, dict):
        msg_type = MessageType.POLL
        question = str(raw_poll.get("question") or "")
        answers_out: list[dict[str, Any]] = []
        for ans in raw_poll.get("answers") or []:
            if isinstance(ans, dict):
                answers_out.append(
                    {
                        "text": str(ans.get("text") or ""),
                        "voters": _safe_int(ans.get("voters")) or 0,
                        "chosen": bool(ans.get("chosen", False)),
                    }
                )
        extra["poll"] = {
            "question": question,
            "closed": bool(raw_poll.get("closed", False)),
            "total_voters": _safe_int(raw_poll.get("total_voters")) or 0,
            "answers": answers_out,
        }
        if not text:
            text = f"Опрос: {question}" if question else "Опрос"

    elif isinstance(raw_loc, dict):
        msg_type = MessageType.LOCATION
        lat = _safe_float(raw_loc.get("latitude"))
        lon = _safe_float(raw_loc.get("longitude"))
        loc_info: dict[str, Any] = {"latitude": lat, "longitude": lon}
        if raw_msg.get("place_name"):
            loc_info["place_name"] = str(raw_msg["place_name"])
        if raw_msg.get("address"):
            loc_info["address"] = str(raw_msg["address"])
        live_period = _safe_int(raw_msg.get("live_location_period_seconds"))
        if live_period is not None:
            loc_info["live_location_period_seconds"] = live_period
        extra["location"] = loc_info
        if not text:
            label = loc_info.get("place_name") or ""
            coords = f"{lat}, {lon}" if lat is not None and lon is not None else ""
            if label and coords:
                text = f"Геолокация: {label} ({coords})"
            elif coords:
                text = f"Геолокация: {coords}"
            else:
                text = "Геолокация"

    elif isinstance(raw_contact, dict) or (isinstance(raw_vcard, str) and raw_vcard.strip()):
        msg_type = MessageType.CONTACT
        first_name = str(raw_contact.get("first_name") or "") if isinstance(raw_contact, dict) else ""
        last_name = str(raw_contact.get("last_name") or "") if isinstance(raw_contact, dict) else ""
        phone = str(raw_contact.get("phone_number") or "") if isinstance(raw_contact, dict) else ""
        extra["contact"] = {
            "first_name": first_name,
            "last_name": last_name,
            "phone_number": phone,
        }
        if not text:
            full_name = " ".join(p for p in (first_name, last_name) if p).strip()
            if full_name and phone:
                text = f"Контакт: {full_name} ({phone})"
            elif full_name:
                text = f"Контакт: {full_name}"
            elif phone:
                text = f"Контакт: {phone}"
            else:
                text = "Контакт"

    elif raw_media_type == "sticker" or any(m.kind == "sticker" for m in media_items):
        msg_type = MessageType.STICKER
        sticker_emoji = raw_msg.get("sticker_emoji")
        if isinstance(sticker_emoji, str) and sticker_emoji:
            extra["emoji"] = sticker_emoji
            extra["sticker_emoji"] = sticker_emoji

    elif media_items:
        msg_type = MessageType.MEDIA

    return Message(
        source=Source.TELEGRAM.value,
        chat_id=chat_external_id,
        msg_id=msg_id,
        timestamp_utc=ts_utc,
        source_tz=source_tz,
        author=author,
        author_id=author_id,
        text=text,
        entities=entities,
        type=msg_type,
        reply_to=reply_to,
        forwarded_from=forwarded_from,
        media=media_items,
        edited=edited_utc,
        reactions=reactions,
        extra=extra,
    )


def _build_chat_info(meta: dict[str, Any], fallback_seed: str) -> ChatInfo:
    raw_type = str(meta.get("type") or "").strip().lower()
    chat_type = _CHAT_TYPE_MAP.get(raw_type, raw_type or "personal")

    raw_id = meta.get("id")
    if raw_id is not None and str(raw_id).strip():
        external_id = str(raw_id).strip()
    else:
        digest = hashlib.sha256(fallback_seed.encode("utf-8", errors="replace")).hexdigest()[:16]
        external_id = f"tg_{digest}"

    raw_name = meta.get("name")
    if isinstance(raw_name, str) and raw_name.strip():
        title = raw_name.strip()
    elif raw_type == "saved_messages":
        title = "Избранное"
    else:
        title = f"Telegram чат {external_id}"

    return ChatInfo(
        source=Source.TELEGRAM.value,
        external_id=external_id,
        title=title,
        chat_type=chat_type,
        participants=[],
    )


def _wrap_chat_stream(
    chat_info: ChatInfo,
    raw_messages: Iterator[dict[str, Any]],
    media_source: _MediaSource,
    counting_stream: _BomCountingStream,
    total_bytes: int | None,
    progress_cb: Callable[[int, int | None, str], None] | None,
) -> tuple[ParsedChat, _DrainableStream]:
    warnings: list[ParseWarning] = []
    seen_participants: set[str] = set()

    def _msg_gen() -> Iterator[Message]:
        count = 0
        for idx, raw_msg in enumerate(raw_messages):
            if not isinstance(raw_msg, dict):
                warnings.append(
                    ParseWarning(
                        code="invalid_message_item",
                        message="Пропущен некорректный элемент в массиве messages.",
                        context=f"chat_id={chat_info.external_id}, index={idx}",
                    )
                )
                continue
            msg = _convert_raw_message(raw_msg, chat_info.external_id, idx, media_source, warnings)
            if msg.author and msg.author not in seen_participants and len(seen_participants) < 200:
                seen_participants.add(msg.author)
                chat_info.participants.append(msg.author)
            count += 1
            if progress_cb is not None and count % 250 == 0:
                progress_cb(
                    counting_stream.bytes_read,
                    total_bytes,
                    f"Чтение Telegram: {chat_info.title} ({count} сообщ.)",
                )
            yield msg

    drainable = _DrainableStream(_msg_gen())
    parsed = ParsedChat(
        chat=chat_info,
        messages=drainable,
        media_opener=media_source.open,
        warnings=warnings,
    )
    return parsed, drainable


def _invalid_json_error(detail: str | None = None) -> ExportFormatError:
    msg = (
        "Файл result.json повреждён или содержит некорректный JSON. "
        "Выгрузите историю из Telegram Desktop заново в формате «Машиночитаемый JSON»."
    )
    if detail:
        msg = f"{msg} ({detail})"
    return ExportFormatError(msg, source_hint="telegram", guide_key="telegram")


def _not_telegram_structure_error() -> ExportFormatError:
    return ExportFormatError(
        "Этот JSON-файл не похож на экспорт чатов Telegram (не найдены разделы «messages» или «chats»). "
        "Убедитесь, что выбран файл result.json из экспорта Telegram Desktop.",
        source_hint="telegram",
        guide_key="telegram",
    )


def _stream_chats_ijson(
    counting_stream: _BomCountingStream,
    media_source: _MediaSource,
    source_label: str,
    total_bytes: int | None,
    progress_cb: Callable[[int, int | None, str], None] | None,
) -> Iterator[ParsedChat]:
    """Stream ParsedChat objects using ijson.parse (one message dict in RAM at a time)."""
    if not HAS_IJSON or ijson is None:  # pragma: no cover
        raise RuntimeError("ijson backend requested, but ijson is not installed.")

    events = iter(ijson.parse(counting_stream, use_float=True))
    found_structure = False
    chat_index = 0

    def _next_event() -> tuple[str, str, Any] | None:
        try:
            return next(events)
        except StopIteration:
            return None
        except Exception as err:
            if isinstance(err, ijson.JSONError):
                raise _invalid_json_error(str(err)) from err
            raise

    def _iter_ijson_messages(array_prefix: str) -> Iterator[dict[str, Any]]:
        while True:
            ev = _next_event()
            if ev is None:
                raise _invalid_json_error("неожиданный конец файла внутри списка сообщений")
            prefix, event, value = ev
            if prefix == array_prefix and event == "end_array":
                return
            if event == "start_map":
                builder = ijson.ObjectBuilder()
                builder.event(event, value)
                depth = 1
                while depth > 0:
                    sub = _next_event()
                    if sub is None:
                        raise _invalid_json_error("неожиданный конец файла внутри сообщения")
                    _, sub_ev, sub_val = sub
                    builder.event(sub_ev, sub_val)
                    if sub_ev in ("start_map", "start_array"):
                        depth += 1
                    elif sub_ev in ("end_map", "end_array"):
                        depth -= 1
                if isinstance(builder.value, dict):
                    yield builder.value
            elif event == "start_array":
                depth = 1
                while depth > 0:
                    sub = _next_event()
                    if sub is None:
                        raise _invalid_json_error("неожиданный конец файла")
                    _, sub_ev, _ = sub
                    if sub_ev in ("start_map", "start_array"):
                        depth += 1
                    elif sub_ev in ("end_map", "end_array"):
                        depth -= 1
            # Primitive unexpected item inside messages array is skipped cleanly.

    first = _next_event()
    if first is None or first[0] != "" or first[1] != "start_map":
        raise _not_telegram_structure_error()

    single_meta: dict[str, Any] = {}
    in_chat_item = False
    chat_item_prefix = ""
    chat_meta: dict[str, Any] = {}
    chat_yielded = False

    while True:
        ev = _next_event()
        if ev is None:
            break
        prefix, event, value = ev

        # Single-chat top-level metadata
        if prefix in ("name", "type", "id") and event in ("string", "number", "null"):
            single_meta[prefix] = value
            continue

        # Single-chat messages array
        if prefix == "messages" and event == "start_array":
            found_structure = True
            chat_index += 1
            chat_info = _build_chat_info(single_meta, f"{source_label}:{chat_index}")
            if progress_cb is not None:
                progress_cb(counting_stream.bytes_read, total_bytes, f"Открыт чат Telegram: {chat_info.title}")
            parsed, drainable = _wrap_chat_stream(
                chat_info,
                _iter_ijson_messages("messages"),
                media_source,
                counting_stream,
                total_bytes,
                progress_cb,
            )
            yield parsed
            drainable.drain_to_buffer()
            continue

        # Full-account export lists (chats.list and left_chats.list)
        if prefix in ("chats.list", "left_chats.list") and event == "start_array":
            found_structure = True
            continue

        if prefix in ("chats.list.item", "left_chats.list.item"):
            if event == "start_map":
                in_chat_item = True
                chat_item_prefix = prefix
                chat_meta = {}
                chat_yielded = False
                continue
            if event == "end_map" and in_chat_item:
                if not chat_yielded:
                    chat_index += 1
                    chat_info = _build_chat_info(chat_meta, f"{source_label}:{chat_index}")
                    parsed, _ = _wrap_chat_stream(
                        chat_info,
                        iter(()),
                        media_source,
                        counting_stream,
                        total_bytes,
                        progress_cb,
                    )
                    yield parsed
                in_chat_item = False
                chat_item_prefix = ""
                chat_meta = {}
                continue

        if in_chat_item:
            if prefix == f"{chat_item_prefix}.name" and event in ("string", "null"):
                chat_meta["name"] = value
                continue
            if prefix == f"{chat_item_prefix}.type" and event in ("string", "null"):
                chat_meta["type"] = value
                continue
            if prefix == f"{chat_item_prefix}.id" and event in ("number", "string", "null"):
                chat_meta["id"] = value
                continue
            if prefix == f"{chat_item_prefix}.messages" and event == "start_array":
                chat_yielded = True
                chat_index += 1
                chat_info = _build_chat_info(chat_meta, f"{source_label}:{chat_index}")
                if progress_cb is not None:
                    progress_cb(counting_stream.bytes_read, total_bytes, f"Открыт чат Telegram: {chat_info.title}")
                parsed, drainable = _wrap_chat_stream(
                    chat_info,
                    _iter_ijson_messages(f"{chat_item_prefix}.messages"),
                    media_source,
                    counting_stream,
                    total_bytes,
                    progress_cb,
                )
                yield parsed
                drainable.drain_to_buffer()
                continue

    if not found_structure:
        raise _not_telegram_structure_error()

    if progress_cb is not None:
        progress_cb(counting_stream.bytes_read, total_bytes, "Чтение экспорта Telegram завершено")


def _stream_chats_python(
    counting_stream: _BomCountingStream,
    media_source: _MediaSource,
    source_label: str,
    total_bytes: int | None,
    progress_cb: Callable[[int, int | None, str], None] | None,
    chunk_size: int = 65536,
) -> Iterator[ParsedChat]:
    """Zero-dependency pure-Python streaming backend yielding one message at a time."""
    text_stream = io.TextIOWrapper(counting_stream, encoding="utf-8", errors="replace")
    reader = _IncrementalJsonReader(text_stream, chunk_size=chunk_size)
    found_structure = False
    chat_index = 0

    def _iter_python_messages() -> Iterator[dict[str, Any]]:
        try:
            reader.expect("[")
            if reader.peek() == "]":
                reader.expect("]")
                return
            while True:
                item = reader.read_value()
                if isinstance(item, dict):
                    yield item
                nxt = reader.peek()
                if nxt == ",":
                    reader.expect(",")
                    continue
                if nxt == "]":
                    reader.expect("]")
                    return
                raise _JsonStreamError(f"Expected ',' or ']' in messages array, got {nxt!r}")
        except _JsonStreamError as err:
            raise _invalid_json_error(str(err)) from err

    try:
        if reader.peek() != "{":
            raise _not_telegram_structure_error()
        reader.expect("{")

        single_meta: dict[str, Any] = {}

        if reader.peek() != "}":
            while True:
                key = reader.read_string()
                reader.expect(":")

                if key in ("name", "type", "id"):
                    single_meta[key] = reader.read_value()
                elif key == "messages":
                    if reader.peek() != "[":
                        raise _not_telegram_structure_error()
                    found_structure = True
                    chat_index += 1
                    chat_info = _build_chat_info(single_meta, f"{source_label}:{chat_index}")
                    if progress_cb is not None:
                        progress_cb(
                            counting_stream.bytes_read,
                            total_bytes,
                            f"Открыт чат Telegram: {chat_info.title}",
                        )
                    parsed, drainable = _wrap_chat_stream(
                        chat_info,
                        _iter_python_messages(),
                        media_source,
                        counting_stream,
                        total_bytes,
                        progress_cb,
                    )
                    yield parsed
                    drainable.drain_to_buffer()
                elif key in ("chats", "left_chats"):
                    if reader.peek() != "{":
                        reader.skip_value()
                    else:
                        reader.expect("{")
                        if reader.peek() != "}":
                            while True:
                                subkey = reader.read_string()
                                reader.expect(":")
                                if subkey == "list" and reader.peek() == "[":
                                    found_structure = True
                                    reader.expect("[")
                                    if reader.peek() != "]":
                                        while True:
                                            if reader.peek() != "{":
                                                reader.skip_value()
                                            else:
                                                reader.expect("{")
                                                chat_meta: dict[str, Any] = {}
                                                chat_yielded = False
                                                if reader.peek() != "}":
                                                    while True:
                                                        ckey = reader.read_string()
                                                        reader.expect(":")
                                                        if ckey in ("name", "type", "id"):
                                                            chat_meta[ckey] = reader.read_value()
                                                        elif ckey == "messages" and reader.peek() == "[":
                                                            chat_yielded = True
                                                            chat_index += 1
                                                            chat_info = _build_chat_info(
                                                                chat_meta, f"{source_label}:{chat_index}"
                                                            )
                                                            if progress_cb is not None:
                                                                progress_cb(
                                                                    counting_stream.bytes_read,
                                                                    total_bytes,
                                                                    f"Открыт чат Telegram: {chat_info.title}",
                                                                )
                                                            parsed, drainable = _wrap_chat_stream(
                                                                chat_info,
                                                                _iter_python_messages(),
                                                                media_source,
                                                                counting_stream,
                                                                total_bytes,
                                                                progress_cb,
                                                            )
                                                            yield parsed
                                                            drainable.drain_to_buffer()
                                                        else:
                                                            reader.skip_value()
                                                        cnxt = reader.peek()
                                                        if cnxt == ",":
                                                            reader.expect(",")
                                                            continue
                                                        if cnxt == "}":
                                                            break
                                                        raise _JsonStreamError(
                                                            f"Expected ',' or '}}' in chat object, got {cnxt!r}"
                                                        )
                                                reader.expect("}")
                                                if not chat_yielded:
                                                    chat_index += 1
                                                    chat_info = _build_chat_info(
                                                        chat_meta, f"{source_label}:{chat_index}"
                                                    )
                                                    parsed, _ = _wrap_chat_stream(
                                                        chat_info,
                                                        iter(()),
                                                        media_source,
                                                        counting_stream,
                                                        total_bytes,
                                                        progress_cb,
                                                    )
                                                    yield parsed
                                            lnxt = reader.peek()
                                            if lnxt == ",":
                                                reader.expect(",")
                                                continue
                                            if lnxt == "]":
                                                break
                                            raise _JsonStreamError(
                                                f"Expected ',' or ']' in chats.list, got {lnxt!r}"
                                            )
                                    reader.expect("]")
                                else:
                                    reader.skip_value()
                                snxt = reader.peek()
                                if snxt == ",":
                                    reader.expect(",")
                                    continue
                                if snxt == "}":
                                    break
                                raise _JsonStreamError(
                                    f"Expected ',' or '}}' in {key} object, got {snxt!r}"
                                )
                        reader.expect("}")
                else:
                    reader.skip_value()

                nxt = reader.peek()
                if nxt == ",":
                    reader.expect(",")
                    continue
                if nxt == "}":
                    break
                raise _JsonStreamError(f"Expected ',' or '}}' at top level, got {nxt!r}")

        reader.expect("}")
        reader.expect_eof()
    except _JsonStreamError as err:
        raise _invalid_json_error(str(err)) from err
    finally:
        # Detach so closing TextIOWrapper doesn't double-close underlying stream early.
        try:
            text_stream.detach()
        except Exception:
            pass

    if not found_structure:
        raise _not_telegram_structure_error()

    if progress_cb is not None:
        progress_cb(counting_stream.bytes_read, total_bytes, "Чтение экспорта Telegram завершено")


def _peek_top_level_keys(sample: bytes) -> tuple[bool, set[str]]:
    """Fast O(1)-memory sniff of top-level JSON keys from the beginning of a file."""
    if sample.startswith(_UTF8_BOM):
        sample = sample[len(_UTF8_BOM) :]
    try:
        text = sample.decode("utf-8", errors="ignore")
    except Exception:
        return False, set()

    stripped = text.lstrip()
    if not stripped.startswith("{"):
        return False, set()

    keys: set[str] = set()
    decoder = json.JSONDecoder()
    pos = text.find("{") + 1
    length = len(text)
    depth = 1

    while pos < length and depth >= 1:
        ws = _WS_RE.match(text, pos)
        if ws:
            pos = ws.end()
        if pos >= length:
            break
        ch = text[pos]
        if depth == 1 and ch == '"':
            try:
                key, end = decoder.raw_decode(text, pos)
            except json.JSONDecodeError:
                break
            pos = end
            ws = _WS_RE.match(text, pos)
            if ws:
                pos = ws.end()
            if pos < length and text[pos] == ":":
                keys.add(key)
                pos += 1
                # Skip simple value or enter nested structure
                ws = _WS_RE.match(text, pos)
                if ws:
                    pos = ws.end()
                if pos >= length:
                    break
                vch = text[pos]
                if vch in "{[":
                    depth += 1
                    pos += 1
                elif vch == '"':
                    try:
                        _, pos = decoder.raw_decode(text, pos)
                    except json.JSONDecodeError:
                        break
                else:
                    m = _PRIM_DELIM_RE.search(text, pos)
                    pos = m.start() if m else length
            continue

        if ch == '"':
            # Skip string inside nested container
            pos += 1
            while pos < length:
                m = _SKIP_STR_RE.search(text, pos)
                if m is None:
                    pos = length
                    break
                if m.group(0) == '"':
                    pos = m.end()
                    break
                pos = m.end() + 1
        elif ch in "{[":
            depth += 1
            pos += 1
        elif ch in "}]":
            depth -= 1
            pos += 1
        else:
            pos += 1

    return True, keys


_NON_TG_JSON_KEYS: frozenset[str] = frozenset({
    "guild",
    "channel",
    "exportedAt",
    "participants",
    "thread_path",
    "is_still_participant",
    "magic_words",
    "dmConversation",
    "peer_id",
    "conversation_message_id",
    "dialogs",
})

_TG_HTML_DATE_RE = re.compile(
    r"(\d{2})\.(\d{2})\.(\d{4})\s+(\d{2}):(\d{2}):(\d{2})(?:\s*UTC([+-]\d{2}:\d{2}))?"
)
_TG_HTML_ISO_RE = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[T\s](\d{2}):(\d{2})(?::(\d{2}))?(?:Z|([+-]\d{2}:?\d{2}))?"
)
_TG_HTML_PAGE_NUM_RE = re.compile(r"^messages(\d*)\.html?$", re.IGNORECASE)
_TG_HTML_MSG_ID_RE = re.compile(r"^message(-?\d+)$")
_TG_HTML_REPLY_HREF_RE = re.compile(r"#go_to_message(\d+)")
_TG_HTML_DATE_DIVIDER_RE = re.compile(
    r"^\d{1,2}\s+[A-Za-zА-Яа-яЁё]+\s+\d{4}$"
)


def _looks_like_telegram_json(sample: bytes) -> bool:
    """Return True if leading bytes look like a Telegram Desktop JSON export."""
    is_obj, keys = _peek_top_level_keys(sample)
    if not is_obj or not keys:
        return False
    if keys & _NON_TG_JSON_KEYS:
        return False

    if "left_chats" in keys or "personal_information" in keys:
        return True
    if "about" in keys and (keys & {"contacts", "frequent_contacts", "profile_pictures", "stories", "chats"}):
        return True

    text_sample = sample.decode("utf-8", errors="ignore")
    if "chats" in keys:
        if '"list"' in text_sample or '"type"' in text_sample:
            return True
        return False

    if "messages" in keys:
        has_tg_msg_marker = any(
            marker in text_sample
            for marker in (
                '"date_unixtime"',
                '"from_id"',
                '"text_entities"',
                '"type": "message"',
                '"type":"message"',
                '"type": "service"',
                '"type":"service"',
            )
        )
        has_tg_chat_type = any(f'"{ct}"' in text_sample for ct in _CHAT_TYPE_MAP)
        if keys & {"name", "type", "id"}:
            if has_tg_chat_type or has_tg_msg_marker:
                return True
            if '"messages": []' in text_sample or '"messages":[]' in text_sample:
                return True
            return False
        return has_tg_msg_marker

    return False


def _looks_like_telegram_html(sample: bytes) -> bool:
    """Return True ONLY for genuine Telegram Desktop HTML exports (not stub HTML files)."""
    text = sample.decode("utf-8", errors="ignore")
    if 'class="history"' in text and 'class="message' in text:
        return True
    if 'class="page_wrap"' in text and 'class="message ' in text:
        return True
    if 'class="message default' in text and ('class="from_name"' in text or 'class="pull_right date' in text):
        return True
    return False


def _html_page_sort_key(filename: str) -> tuple[int, str]:
    m = _TG_HTML_PAGE_NUM_RE.match(filename)
    if not m:
        return (10**9, filename.lower())
    num = int(m.group(1)) if m.group(1) else 1
    return (num, filename.lower())


def _find_tg_html_groups_in_dir(directory: Path) -> list[tuple[Path, list[Path]]]:
    """Locate genuine Telegram Desktop HTML export chat page groups in a directory."""
    groups: list[tuple[Path, list[Path]]] = []

    def _collect_in_folder(folder: Path) -> list[Path]:
        pages: list[Path] = []
        try:
            for child in folder.iterdir():
                if child.is_file() and _TG_HTML_PAGE_NUM_RE.match(child.name):
                    pages.append(child)
        except OSError:
            return []
        pages.sort(key=lambda p: _html_page_sort_key(p.name))
        if not pages:
            return []
        try:
            with open(_safe_fs_path(pages[0]), "rb") as fp:
                if not _looks_like_telegram_html(fp.read(65536)):
                    return []
        except OSError:
            return []
        return pages

    # 1. Direct folder
    direct_pages = _collect_in_folder(directory)
    if direct_pages:
        return [(directory, direct_pages)]

    # 2. Full-account HTML export: chats/chat_*/messages.html or <wrapper>/chats/chat_*/messages.html
    search_roots = [directory]
    try:
        for child in sorted(directory.iterdir()):
            if child.is_dir() and child.name != "__MACOSX":
                search_roots.append(child)
    except OSError:
        pass

    for root in search_roots:
        sub_pages = _collect_in_folder(root)
        if sub_pages and root != directory:
            groups.append((root, sub_pages))
        chats_dir = root / "chats"
        if _safe_fs_path(chats_dir).is_dir():
            try:
                for cdir in sorted(chats_dir.iterdir()):
                    if cdir.is_dir():
                        cpages = _collect_in_folder(cdir)
                        if cpages:
                            groups.append((cdir, cpages))
            except OSError:
                pass
        if groups:
            break

    return groups


def _find_tg_html_groups_in_zip(zf: zipfile.ZipFile) -> list[tuple[str, list[zipfile.ZipInfo]]]:
    """Locate genuine Telegram Desktop HTML chat page groups inside a ZipFile."""
    by_parent: dict[str, list[tuple[str, zipfile.ZipInfo]]] = {}
    for info in zf.infolist():
        if info.is_dir():
            continue
        variants = _decode_zip_name_variants(info)
        posix = variants[0].replace("\\", "/").lstrip("/")
        parts = PurePosixPath(posix).parts
        if not parts or parts[0] == "__MACOSX":
            continue
        fname = parts[-1]
        if _TG_HTML_PAGE_NUM_RE.match(fname):
            parent = "/".join(parts[:-1])
            by_parent.setdefault(parent, []).append((fname, info))

    groups: list[tuple[str, list[zipfile.ZipInfo]]] = []
    for parent in sorted(by_parent.keys()):
        items = sorted(by_parent[parent], key=lambda pair: _html_page_sort_key(pair[0]))
        first_info = items[0][1]
        try:
            with zf.open(first_info, "r") as fp:
                if not _looks_like_telegram_html(fp.read(65536)):
                    continue
        except (OSError, KeyError, zipfile.BadZipFile):
            continue
        groups.append((parent, [info for _, info in items]))
    return groups


def _parse_tg_html_datetime(raw: str) -> tuple[datetime | None, str | None]:
    text = (raw or "").strip()
    if not text:
        return None, None
    m = _TG_HTML_DATE_RE.search(text)
    if m:
        day, mon, year, hh, mm, ss, tz_str = m.groups()
        try:
            naive = datetime(int(year), int(mon), int(day), int(hh), int(mm), int(ss))
        except ValueError:
            return None, None
        tz_obj = _parse_tz_offset(tz_str) if tz_str else None
        if tz_obj is not None:
            return naive.replace(tzinfo=tz_obj).astimezone(timezone.utc), tz_str
        return naive.replace(tzinfo=timezone.utc), None
    m2 = _TG_HTML_ISO_RE.search(text)
    if m2:
        year, mon, day, hh, mm, ss, tz_str = m2.groups()
        try:
            naive = datetime(int(year), int(mon), int(day), int(hh), int(mm), int(ss or "0"))
        except ValueError:
            return None, None
        if tz_str:
            norm_tz = tz_str if ":" in tz_str else f"{tz_str[:3]}:{tz_str[3:]}"
            tz_obj = _parse_tz_offset(norm_tz)
            if tz_obj is not None:
                return naive.replace(tzinfo=tz_obj).astimezone(timezone.utc), norm_tz
        return naive.replace(tzinfo=timezone.utc), None
    return None, None


class _TelegramHtmlDocParser(HTMLParser):
    """Stdlib HTMLParser extracting Telegram Desktop messages.html chats & rich entities."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.chat_title: str = ""
        self.raw_messages: list[dict[str, Any]] = []

        self._stack: list[tuple[str, set[str]]] = []
        self._in_page_header = False
        self._title_depth: int | None = None
        self._title_parts: list[str] = []

        self._cur_msg: dict[str, Any] | None = None
        self._msg_depth: int = -1

        self._capture_target: str | None = None
        self._capture_depth: int = -1
        self._capture_buf: list[str] = []

        # Rich text entity tracking inside <div class="text">
        self._in_text = False
        self._text_depth = -1
        self._text_parts: list[str] = []
        self._text_len = 0
        self._text_entities: list[TextEntity] = []
        self._entity_stack: list[tuple[int, str, int, dict[str, Any]]] = []

        # Forwarded block state
        self._fwd_depth: int = -1

        # Reactions
        self._in_reaction = False
        self._reaction_depth = -1
        self._cur_reaction: dict[str, Any] | None = None

        # Poll
        self._in_poll = False
        self._poll_depth = -1
        self._cur_poll: dict[str, Any] | None = None

    def _classes(self, attrs: list[tuple[str, str | None]]) -> tuple[dict[str, str], set[str]]:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        cls_set = set(attr_map.get("class", "").split())
        return attr_map, cls_set

    def _append_text(self, s: str) -> None:
        if not s:
            return
        self._text_parts.append(s)
        self._text_len += len(s)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map, cls_set = self._classes(attrs)
        is_void = tag in ("br", "img", "hr", "meta", "link", "input", "source")

        if not is_void:
            self._stack.append((tag, cls_set))
        depth = len(self._stack)

        if tag == "div" and "page_header" in cls_set:
            self._in_page_header = True
            return
        if self._in_page_header and not self.chat_title and "text" in cls_set and "bold" in cls_set:
            self._title_depth = depth
            self._title_parts = []
            return

        # Start of a message container
        if tag == "div" and "message" in cls_set and self._cur_msg is None:
            msg_id_raw = attr_map.get("id", "")
            m_id = _TG_HTML_MSG_ID_RE.match(msg_id_raw)
            parsed_id = m_id.group(1) if m_id else ""
            is_service = "service" in cls_set
            is_joined = "joined" in cls_set
            self._cur_msg = {
                "id": parsed_id,
                "is_service": is_service,
                "is_joined": is_joined,
                "date_title": "",
                "from_name": "",
                "forwarded_from": None,
                "reply_to": None,
                "text": "",
                "entities": [],
                "media": [],
                "reactions": [],
                "edited_title": None,
                "poll": None,
                "service_text": "",
                "call_text": "",
            }
            self._msg_depth = depth
            return

        if self._cur_msg is None:
            return

        # Inside rich <div class="text">
        if self._in_text:
            if tag == "br":
                self._append_text("\n")
                return
            ent_type: str | None = None
            ent_extra: dict[str, Any] = {}
            if tag in ("b", "strong"):
                ent_type = "bold"
            elif tag in ("i", "em"):
                ent_type = "italic"
            elif tag == "u":
                ent_type = "underline"
            elif tag in ("s", "del", "strike"):
                ent_type = "strikethrough"
            elif tag == "code":
                ent_type = "code"
            elif tag == "pre":
                ent_type = "pre"
            elif tag == "blockquote":
                ent_type = "blockquote"
            elif tag == "span" and "spoiler" in cls_set:
                ent_type = "spoiler"
            elif tag == "a":
                href = attr_map.get("href", "").strip()
                if href.startswith(("http://", "https://")):
                    ent_type = "text_link"
                    ent_extra["href"] = href
                elif href.startswith("mailto:"):
                    ent_type = "email"
            if ent_type and not is_void:
                self._entity_stack.append((depth, ent_type, self._text_len, ent_extra))
            return

        # Service message body
        if self._cur_msg["is_service"] and tag == "div" and "body" in cls_set:
            self._capture_target = "service_text"
            self._capture_depth = depth
            self._capture_buf = []
            return

        # Forwarded wrapper
        if tag == "div" and "forwarded" in cls_set and "body" in cls_set:
            self._fwd_depth = depth
            return

        # Timestamp element
        if tag == "div" and "date" in cls_set and "details" in cls_set:
            title_val = attr_map.get("title", "").strip()
            if title_val and not self._cur_msg["date_title"] and self._fwd_depth == -1:
                self._cur_msg["date_title"] = title_val
            return

        # Edited element
        if tag == "div" and "edited" in cls_set:
            self._cur_msg["edited_title"] = attr_map.get("title", "").strip() or "edited"
            return

        # Author or forwarded-from author
        if tag == "div" and "from_name" in cls_set:
            self._capture_target = "forwarded_from" if self._fwd_depth != -1 else "from_name"
            self._capture_depth = depth
            self._capture_buf = []
            return

        # Reply link
        if tag == "div" and "reply_to" in cls_set:
            self._capture_target = "reply_to"
            self._capture_depth = depth
            return
        if self._capture_target == "reply_to" and tag == "a":
            href = attr_map.get("href", "")
            rm = _TG_HTML_REPLY_HREF_RE.search(href)
            if rm and not self._cur_msg["reply_to"]:
                self._cur_msg["reply_to"] = rm.group(1)
            return

        # Message text container
        if tag == "div" and "text" in cls_set and not self._in_poll:
            self._in_text = True
            self._text_depth = depth
            self._text_parts = []
            self._text_len = 0
            self._text_entities = []
            self._entity_stack = []
            return

        # Poll container
        if tag == "div" and "media_poll" in cls_set:
            self._in_poll = True
            self._poll_depth = depth
            self._cur_poll = {"question": "", "answers": [], "total_voters": 0, "closed": False}
            return
        if self._in_poll and self._cur_poll is not None:
            if "question" in cls_set:
                self._capture_target = "poll_question"
                self._capture_depth = depth
                self._capture_buf = []
                return
            if "answer" in cls_set:
                self._capture_target = "poll_answer"
                self._capture_depth = depth
                self._capture_buf = []
                return

        # Call block inside media_wrap
        if tag == "div" and "media_call" in cls_set:
            self._capture_target = "call_text"
            self._capture_depth = depth
            self._capture_buf = []
            return

        # Media links inside message
        if tag == "a":
            href = attr_map.get("href", "").strip()
            if href and not href.startswith(("#", "http://", "https://", "mailto:", "javascript:")):
                kind = self._classify_html_media_link(cls_set, href)
                if kind is not None:
                    self._cur_msg["media"].append({"kind": kind, "href": href})
            return

        # Reactions
        if tag == "span" and "reaction" in cls_set and "reactions" not in cls_set:
            self._in_reaction = True
            self._reaction_depth = depth
            self._cur_reaction = {"emoji": "", "count": 1}
            return
        if self._in_reaction and self._cur_reaction is not None:
            if "emoji" in cls_set:
                self._capture_target = "reaction_emoji"
                self._capture_depth = depth
                self._capture_buf = []
            elif "count" in cls_set:
                self._capture_target = "reaction_count"
                self._capture_depth = depth
                self._capture_buf = []

    @staticmethod
    def _classify_html_media_link(cls_set: set[str], href: str) -> str | None:
        if "photo_wrap" in cls_set or "media_photo" in cls_set:
            return "photo"
        if "sticker_wrap" in cls_set:
            return "sticker"
        if "media_voice_message" in cls_set:
            return "voice"
        if "media_video_message" in cls_set:
            return "round_video"
        if "video_file_wrap" in cls_set or "animated_wrap" in cls_set or "media_video" in cls_set:
            return "video"
        if "media_audio_file" in cls_set:
            return "audio"
        if "media_contact" in cls_set:
            return "contact"
        if "media_file" in cls_set or "block_link" in cls_set:
            low = href.lower()
            if low.startswith("photos/"):
                return "photo"
            if low.startswith("voice_messages/"):
                return "voice"
            if low.startswith("round_video_messages/"):
                return "round_video"
            if low.startswith("video_files/"):
                return "video"
            if low.startswith("stickers/"):
                return "sticker"
            if low.startswith("contacts/") or low.endswith(".vcf"):
                return "contact"
            return "document"
        return None

    def handle_data(self, data: str) -> None:
        if self._title_depth is not None:
            self._title_parts.append(data)
            return
        if self._in_text:
            self._append_text(data)
            return
        if self._capture_target is not None and self._capture_target != "reply_to":
            self._capture_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("br", "img", "hr", "meta", "link", "input", "source"):
            return
        if not self._stack:
            return
        depth = len(self._stack)
        _pop_tag, pop_cls = self._stack.pop()

        if self._title_depth is not None and depth == self._title_depth:
            self.chat_title = "".join(self._title_parts).strip()
            self._title_depth = None
            return
        if self._in_page_header and "page_header" in pop_cls:
            self._in_page_header = False
            return

        if self._in_text:
            while self._entity_stack and self._entity_stack[-1][0] >= depth:
                _edepth, etype, start_off, eextra = self._entity_stack.pop()
                seg_len = self._text_len - start_off
                if seg_len > 0:
                    self._text_entities.append(
                        TextEntity(type=etype, offset=start_off, length=seg_len, extra=eextra)
                    )
            if depth == self._text_depth and self._cur_msg is not None:
                raw_joined = "".join(self._text_parts)
                # Strip leading/trailing whitespace introduced by HTML indentation while adjusting entity offsets
                lead_ws = len(raw_joined) - len(raw_joined.lstrip())
                cleaned = raw_joined.strip()
                adjusted: list[TextEntity] = []
                for ent in self._text_entities:
                    new_off = ent.offset - lead_ws
                    new_end = min(len(cleaned), new_off + ent.length)
                    new_off = max(0, new_off)
                    if new_end > new_off:
                        adjusted.append(
                            TextEntity(
                                type=ent.type,
                                offset=new_off,
                                length=new_end - new_off,
                                extra=ent.extra,
                            )
                        )
                if self._cur_msg["text"]:
                    self._cur_msg["text"] += "\n" + cleaned
                else:
                    self._cur_msg["text"] = cleaned
                    self._cur_msg["entities"] = adjusted
                self._in_text = False
                self._text_depth = -1
            return

        if self._capture_target is not None and depth == self._capture_depth:
            captured = " ".join("".join(self._capture_buf).split()).strip()
            target = self._capture_target
            self._capture_target = None
            self._capture_depth = -1
            self._capture_buf = []
            if self._cur_msg is not None:
                if target == "service_text":
                    self._cur_msg["service_text"] = captured
                elif target == "from_name" and not self._cur_msg["from_name"]:
                    self._cur_msg["from_name"] = captured
                elif target == "forwarded_from" and not self._cur_msg["forwarded_from"]:
                    # Strip trailing timestamp (with or without seconds) placed inside forwarded from_name
                    self._cur_msg["forwarded_from"] = re.sub(
                        r"\s+\d{2}\.\d{2}\.\d{4}\s+\d{2}:\d{2}(?::\d{2})?.*$", "", captured
                    ).strip()
                elif target == "poll_question" and self._cur_poll is not None:
                    self._cur_poll["question"] = captured
                elif target == "poll_answer" and self._cur_poll is not None and captured:
                    # e.g. "- Option text (3)" or "Option text"
                    cleaned_ans = captured.lstrip("-• ").strip()
                    vm = re.search(r"\((\d+)\)\s*$", cleaned_ans)
                    voters = int(vm.group(1)) if vm else 0
                    ans_text = cleaned_ans[: vm.start()].strip() if vm else cleaned_ans
                    self._cur_poll["answers"].append({"text": ans_text, "voters": voters, "chosen": False})
                    self._cur_poll["total_voters"] += voters
                elif target == "call_text":
                    self._cur_msg["call_text"] = captured
                elif target == "reaction_emoji" and self._cur_reaction is not None:
                    self._cur_reaction["emoji"] = captured
                elif target == "reaction_count" and self._cur_reaction is not None:
                    c_int = _safe_int(captured)
                    if c_int and c_int > 0:
                        self._cur_reaction["count"] = c_int
            return

        if self._in_poll and depth == self._poll_depth:
            if self._cur_msg is not None and self._cur_poll is not None:
                self._cur_msg["poll"] = self._cur_poll
            self._in_poll = False
            self._poll_depth = -1
            self._cur_poll = None
            return

        if self._in_reaction and depth == self._reaction_depth:
            if self._cur_msg is not None and self._cur_reaction and self._cur_reaction.get("emoji"):
                self._cur_msg["reactions"].append(self._cur_reaction)
            self._in_reaction = False
            self._reaction_depth = -1
            self._cur_reaction = None
            return

        if self._fwd_depth != -1 and depth == self._fwd_depth:
            self._fwd_depth = -1
            return

        if self._cur_msg is not None and depth == self._msg_depth:
            self.raw_messages.append(self._cur_msg)
            self._cur_msg = None
            self._msg_depth = -1


def _stream_telegram_html_chat(
    pages: list[Callable[[], BinaryIO]],
    media_source: _MediaSource,
    fallback_title: str,
    seed: str,
    progress_cb: Callable[[int, int | None, str], None] | None,
) -> ParsedChat:
    """Parse one or more Telegram Desktop messages*.html files into a ParsedChat."""
    chat_title = ""
    raw_items: list[dict[str, Any]] = []
    for idx, open_fn in enumerate(pages):
        doc = _TelegramHtmlDocParser()
        with open_fn() as fp:
            html_text = fp.read().decode("utf-8", errors="replace")
        doc.feed(html_text)
        doc.close()
        if not chat_title and doc.chat_title:
            chat_title = doc.chat_title
        raw_items.extend(doc.raw_messages)
        if progress_cb is not None:
            progress_cb(idx + 1, len(pages), f"Чтение Telegram HTML: страница {idx + 1}/{len(pages)}")

    final_title = chat_title or fallback_title or "Telegram чат"
    digest = hashlib.sha256(f"tg_html:{seed}:{final_title}".encode("utf-8", errors="replace")).hexdigest()[:16]
    external_id = f"tg_html_{digest}"
    warnings: list[ParseWarning] = []
    participants: list[str] = []
    seen_participants: set[str] = set()

    messages_out: list[Message] = []
    last_author = ""
    last_ts = datetime(1970, 1, 1, tzinfo=timezone.utc)
    last_tz: str | None = None

    for idx, item in enumerate(raw_items):
        raw_id = item.get("id") or ""
        if item["is_service"]:
            svc_text = (item.get("service_text") or "").strip()
            # Skip pure date-divider banners (negative id like message-1 with date text)
            if raw_id.startswith("-") and (not svc_text or _TG_HTML_DATE_DIVIDER_RE.match(svc_text)):
                continue
            if not svc_text:
                continue
            msg_id = raw_id or f"html_svc_{idx}"
            ts_utc, src_tz = _parse_tg_html_datetime(item.get("date_title", ""))
            if ts_utc is None:
                ts_utc, src_tz = last_ts, last_tz
            else:
                last_ts, last_tz = ts_utc, src_tz
            messages_out.append(
                Message(
                    source=Source.TELEGRAM.value,
                    chat_id=external_id,
                    msg_id=msg_id,
                    timestamp_utc=ts_utc,
                    source_tz=src_tz,
                    author="",
                    text=svc_text,
                    type=MessageType.SYSTEM,
                )
            )
            continue

        msg_id = raw_id or f"html_{idx}"
        ts_utc, src_tz = _parse_tg_html_datetime(item.get("date_title", ""))
        if ts_utc is None:
            ts_utc, src_tz = last_ts, last_tz
            warnings.append(
                ParseWarning(
                    code="invalid_timestamp",
                    message="Не удалось разобрать дату сообщения Telegram HTML.",
                    context=f"msg_id={msg_id}",
                )
            )
        else:
            last_ts, last_tz = ts_utc, src_tz

        author = (item.get("from_name") or "").strip()
        if not author and item.get("is_joined"):
            author = last_author
        if author:
            last_author = author
            if author not in seen_participants and len(seen_participants) < 200:
                seen_participants.add(author)
                participants.append(author)

        edited_dt: datetime | None = None
        if item.get("edited_title"):
            ed, _ = _parse_tg_html_datetime(str(item["edited_title"]))
            edited_dt = ed or ts_utc

        media_items: list[MediaItem] = []
        seen_hrefs: set[str] = set()
        for m_entry in item.get("media") or []:
            href = m_entry["href"]
            if href in seen_hrefs:
                continue
            seen_hrefs.add(href)
            media_items.append(_resolve_media_item(href, m_entry["kind"], media_source))

        reactions = [
            Reaction(emoji=str(r["emoji"]), count=int(r.get("count") or 1))
            for r in (item.get("reactions") or [])
        ]

        text = item.get("text") or ""
        entities: list[TextEntity] = list(item.get("entities") or [])
        extra: dict[str, Any] = {}
        msg_type = MessageType.TEXT

        if item.get("poll"):
            msg_type = MessageType.POLL
            extra["poll"] = item["poll"]
            if not text:
                q = item["poll"].get("question") or ""
                text = f"Опрос: {q}" if q else "Опрос"
        elif item.get("call_text"):
            msg_type = MessageType.CALL
            if not text:
                text = item["call_text"]
        elif any(m.kind == "sticker" for m in media_items):
            msg_type = MessageType.STICKER
        elif any(m.kind == "contact" for m in media_items):
            msg_type = MessageType.CONTACT
        elif media_items:
            msg_type = MessageType.MEDIA

        messages_out.append(
            Message(
                source=Source.TELEGRAM.value,
                chat_id=external_id,
                msg_id=msg_id,
                timestamp_utc=ts_utc,
                source_tz=src_tz,
                author=author,
                text=text,
                entities=entities,
                type=msg_type,
                reply_to=item.get("reply_to"),
                forwarded_from=item.get("forwarded_from"),
                media=media_items,
                edited=edited_dt,
                reactions=reactions,
                extra=extra,
            )
        )

    chat_type = "group" if len(participants) > 2 else "personal"
    chat_info = ChatInfo(
        source=Source.TELEGRAM.value,
        external_id=external_id,
        title=final_title,
        chat_type=chat_type,
        participants=participants,
    )
    return ParsedChat(
        chat=chat_info,
        messages=iter(messages_out),
        media_opener=media_source.open,
        warnings=warnings,
    )


def _find_result_json_in_dir(directory: Path) -> tuple[Path | None, bool]:
    """Locate result.json inside a directory (root or single nested subfolder).

    Returns (json_path_or_None, looks_like_html_export).
    """
    direct = _safe_fs_path(directory / "result.json")
    if direct.is_file():
        return directory / "result.json", False

    has_html = _safe_fs_path(directory / "messages.html").is_file()

    # Check one level down (e.g. unzipped ChatExport_YYYY-MM-DD/result.json)
    candidates: list[Path] = []
    try:
        for child in sorted(directory.iterdir()):
            if child.is_dir():
                sub = _safe_fs_path(child / "result.json")
                if sub.is_file():
                    candidates.append(child / "result.json")
                elif _safe_fs_path(child / "messages.html").is_file():
                    has_html = True
    except OSError:
        return None, has_html

    if len(candidates) == 1:
        return candidates[0], False
    if candidates:
        return candidates[0], False
    return None, has_html


def _find_result_json_in_zip(zf: zipfile.ZipFile) -> tuple[zipfile.ZipInfo | None, list[str], bool]:
    """Locate result.json inside a ZipFile. Returns (info_or_None, prefix_variants, looks_like_html)."""
    candidates: list[tuple[int, str, zipfile.ZipInfo]] = []
    has_html = False

    for info in zf.infolist():
        if info.is_dir():
            continue
        posix = info.filename.replace("\\", "/").lstrip("/")
        parts = PurePosixPath(posix).parts
        if not parts:
            continue
        if parts[0] == "__MACOSX":
            continue
        fname_lower = parts[-1].lower()
        if fname_lower == "result.json":
            prefix = "/".join(parts[:-1])
            candidates.append((len(parts), prefix, info))
        elif fname_lower == "messages.html":
            has_html = True

    if not candidates:
        return None, [""], has_html

    candidates.sort(key=lambda item: (item[0], item[1]))
    _, _, chosen = candidates[0]
    prefix_variants: list[str] = []
    for variant in _decode_zip_name_variants(chosen):
        v_parts = PurePosixPath(variant.replace("\\", "/").lstrip("/")).parts
        v_prefix = "/".join(v_parts[:-1])
        if v_prefix not in prefix_variants:
            prefix_variants.append(v_prefix)
    return chosen, prefix_variants or [""], False


def _prime_chat_iterator(gen: Iterator[ParsedChat]) -> Iterator[ParsedChat]:
    """Eagerly advance to the first chat (or EOF) so invalid files fail inside parse()."""
    try:
        first_chat = next(gen)
    except StopIteration:
        return iter(())

    def _chained() -> Iterator[ParsedChat]:
        yield first_chat
        yield from gen

    return _chained()


class TelegramParser(BaseParser):
    """Streaming parser for Telegram Desktop JSON & HTML exports (single chat & full account)."""

    name = "telegram"
    display_name = "Telegram"
    priority = 10

    def __init__(self, backend: str = "auto", chunk_size: int = 65536) -> None:
        if backend not in ("auto", "ijson", "python"):
            raise ValueError(f"Unsupported backend {backend!r}; expected 'auto', 'ijson', or 'python'.")
        self.backend = backend
        self.chunk_size = chunk_size

    @property
    def resolved_backend(self) -> str:
        if self.backend == "auto":
            return "ijson" if HAS_IJSON else "python"
        if self.backend == "ijson" and not HAS_IJSON:
            raise RuntimeError("ijson backend requested, but package 'ijson' is not installed.")
        return self.backend

    def can_parse(self, path: Path) -> bool:
        target = Path(path)
        safe_target = _safe_fs_path(target)
        if not safe_target.exists():
            return False

        if safe_target.is_dir():
            json_path, _ = _find_result_json_in_dir(target)
            if json_path is not None:
                try:
                    with open(_safe_fs_path(json_path), "rb") as fp:
                        return _looks_like_telegram_json(fp.read(65536))
                except OSError:
                    return False
            return bool(_find_tg_html_groups_in_dir(target))

        suffix = target.suffix.lower()
        if suffix == ".zip":
            try:
                with zipfile.ZipFile(safe_target, "r") as zf:
                    info, _, _ = _find_result_json_in_zip(zf)
                    if info is not None:
                        with zf.open(info, "r") as fp:
                            return _looks_like_telegram_json(fp.read(65536))
                    return bool(_find_tg_html_groups_in_zip(zf))
            except (OSError, zipfile.BadZipFile):
                return False

        if suffix == ".json":
            try:
                with open(safe_target, "rb") as fp:
                    return _looks_like_telegram_json(fp.read(65536))
            except OSError:
                return False

        if suffix in (".html", ".htm"):
            try:
                with open(safe_target, "rb") as fp:
                    return _looks_like_telegram_html(fp.read(65536))
            except OSError:
                return False

        return False

    def parse(
        self,
        path: Path,
        progress_cb: Callable[[int, int | None, str], None] | None = None,
        options: dict[str, Any] | None = None,
    ) -> ParseSession:
        _ = options  # reserved for future Telegram options
        target = Path(path)
        safe_target = _safe_fs_path(target)
        if not safe_target.exists():
            raise ExportFormatError(
                f"Файл или папка экспорта Telegram не найдены: {target}",
                source_hint="telegram",
                guide_key="telegram",
            )

        stack = ExitStack()
        try:
            raw_stream: BinaryIO
            media_source: _MediaSource
            total_bytes: int | None
            source_label = target.name

            if safe_target.is_dir():
                json_path, has_html = _find_result_json_in_dir(target)
                if json_path is None:
                    html_groups = _find_tg_html_groups_in_dir(target)
                    if html_groups:
                        def _dir_html_iter() -> Iterator[ParsedChat]:
                            for chat_dir, page_paths in html_groups:
                                ms = _DirMediaSource(chat_dir)
                                openers = [
                                    (lambda p=pp: open(_safe_fs_path(p), "rb"))
                                    for pp in page_paths
                                ]
                                yield _stream_telegram_html_chat(
                                    openers,
                                    ms,
                                    chat_dir.name,
                                    f"{target.name}/{chat_dir.name}",
                                    progress_cb,
                                )

                        return ParseSession(_prime_chat_iterator(_dir_html_iter()), close_cb=stack.close)

                    if has_html:
                        raise ExportFormatError(
                            "Похоже, это HTML-экспорт Telegram (messages.html), но структура сообщений Telegram не распознана. "
                            "Для импорта выберите формат «Машиночитаемый JSON» в Telegram Desktop, "
                            "чтобы получить файл result.json.",
                            source_hint="telegram",
                            guide_key="telegram",
                        )
                    raise ExportFormatError(
                        "В выбранной папке не найден файл result.json из экспорта Telegram Desktop. "
                        "Экспортируйте чат в формате JSON (или полный HTML-экспорт Telegram Desktop).",
                        source_hint="telegram",
                        guide_key="telegram",
                    )
                safe_json = _safe_fs_path(json_path)
                total_bytes = safe_json.stat().st_size
                raw_stream = stack.enter_context(open(safe_json, "rb"))
                media_source = _DirMediaSource(json_path.parent)
                source_label = json_path.parent.name or json_path.name

            elif target.suffix.lower() == ".zip":
                try:
                    zf = stack.enter_context(zipfile.ZipFile(safe_target, "r"))
                except (zipfile.BadZipFile, OSError) as err:
                    raise ExportFormatError(
                        "ZIP-архив повреждён или не может быть открыт как экспорт Telegram.",
                        source_hint="telegram",
                        guide_key="telegram",
                    ) from err

                info, prefix, has_html = _find_result_json_in_zip(zf)
                if info is None:
                    html_groups = _find_tg_html_groups_in_zip(zf)
                    if html_groups:
                        def _zip_html_iter() -> Iterator[ParsedChat]:
                            for parent_prefix, infos in html_groups:
                                ms = _ZipMediaSource(zf, [parent_prefix, ""])
                                openers = [(lambda zi=zinfo: zf.open(zi, "r")) for zinfo in infos]
                                fallback_t = parent_prefix.rsplit("/", 1)[-1] if parent_prefix else target.stem
                                yield _stream_telegram_html_chat(
                                    openers,
                                    ms,
                                    fallback_t,
                                    f"{target.name}/{parent_prefix}",
                                    progress_cb,
                                )

                        return ParseSession(_prime_chat_iterator(_zip_html_iter()), close_cb=stack.close)

                    if has_html:
                        raise ExportFormatError(
                            "Внутри архива найден HTML-файл (messages.html), но структура экспорта Telegram не распознана. "
                            "Для импорта используйте формат «Машиночитаемый JSON» (файл result.json).",
                            source_hint="telegram",
                            guide_key="telegram",
                        )
                    raise ExportFormatError(
                        "Внутри ZIP-архива не найден файл result.json из экспорта Telegram Desktop.",
                        source_hint="telegram",
                        guide_key="telegram",
                    )
                total_bytes = info.file_size
                raw_stream = stack.enter_context(zf.open(info, "r"))
                media_source = _ZipMediaSource(zf, prefix)

            elif target.suffix.lower() in (".html", ".htm"):
                with open(safe_target, "rb") as fp:
                    is_real_tg_html = _looks_like_telegram_html(fp.read(65536))
                if is_real_tg_html:
                    ms = _DirMediaSource(target.parent)
                    # Include sibling messages2.html, messages3.html when selecting messages.html
                    sibling_pages = [target]
                    if _TG_HTML_PAGE_NUM_RE.match(target.name) and target.name.lower() in ("messages.html", "messages.htm"):
                        sibs = [
                            p for p in target.parent.iterdir()
                            if p.is_file() and _TG_HTML_PAGE_NUM_RE.match(p.name)
                        ]
                        sibs.sort(key=lambda p: _html_page_sort_key(p.name))
                        if sibs:
                            sibling_pages = sibs
                    openers = [(lambda p=pp: open(_safe_fs_path(p), "rb")) for pp in sibling_pages]
                    pc = _stream_telegram_html_chat(
                        openers,
                        ms,
                        target.parent.name or target.stem,
                        str(target.name),
                        progress_cb,
                    )
                    return ParseSession(iter([pc]), close_cb=stack.close)

                raise ExportFormatError(
                    "Выбран HTML-файл вместо JSON-экспорта Telegram. "
                    "В Telegram Desktop выберите формат «Машиночитаемый JSON» (файл result.json).",
                    source_hint="telegram",
                    guide_key="telegram",
                )

            else:
                if target.suffix.lower() != ".json":
                    raise ExportFormatError(
                        f"Неподдерживаемый файл для экспорта Telegram: {target.name}. "
                        "Укажите файл result.json, messages.html, папку экспорта или ZIP-архив.",
                        source_hint="telegram",
                        guide_key="telegram",
                    )
                total_bytes = safe_target.stat().st_size
                raw_stream = stack.enter_context(open(safe_target, "rb"))
                media_source = _DirMediaSource(target.parent)

            counting_stream = _BomCountingStream(raw_stream)
            backend_name = self.resolved_backend

            if backend_name == "ijson":
                chat_iter = _stream_chats_ijson(
                    counting_stream,
                    media_source,
                    source_label,
                    total_bytes,
                    progress_cb,
                )
            else:
                chat_iter = _stream_chats_python(
                    counting_stream,
                    media_source,
                    source_label,
                    total_bytes,
                    progress_cb,
                    chunk_size=self.chunk_size,
                )

            primed = _prime_chat_iterator(chat_iter)
            return ParseSession(primed, close_cb=stack.close)
        except Exception:
            stack.close()
            raise
