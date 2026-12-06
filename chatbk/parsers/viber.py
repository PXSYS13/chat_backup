"""Viber export parser: Email CSV/ZIP backups and read-only Viber Desktop SQLite (viber.db)."""

from __future__ import annotations

from contextlib import ExitStack
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import tempfile
from typing import Any, BinaryIO, Callable
import urllib.parse
import zipfile

from chatbk.core.models import (
    ChatInfo,
    MediaItem,
    Message,
    MessageType,
    ParsedChat,
)
from chatbk.parsers.base import (
    BaseParser,
    DirMediaResolver,
    ExportFormatError,
    ParseSession,
    classify_media_kind,
    datetime_from_unix_safe,
    decode_zip_name_variants,
    extract_url_entities,
    format_utc_offset,
    is_junk_zip_entry,
    parse_flexible_datetime,
    parse_tz_offset_minutes,
    safe_fs_path,
)

_VIBER_SOURCE = "viber"
_SQLITE_MAGIC = b"SQLite format 3\x00"
_VIBER_DATE_RE = re.compile(r"^\d{1,4}[./-]\d{1,2}[./-]\d{2,4}$")
_VIBER_TIME_RE = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?$")
_VIBER_TITLE_PREFIX_RE = re.compile(
    r"^(?:viber\s+messages\s*[-–—]\s*|чат\s+viber\s+с\s+|viber\s+chat\s+with\s+)",
    re.IGNORECASE,
)

# Viber Desktop MessageInfo.Type / Events.Type heuristics
_VIBER_TYPE_MAP: dict[int, str] = {
    2: "photo",
    3: "video",
    4: "location",
    5: "sticker",
    6: "contact",
    8: "document",
    1009: "voice",
    1010: "video",
}


def _clean_viber_title(stem: str) -> str:
    cleaned = _VIBER_TITLE_PREFIX_RE.sub("", stem).strip()
    return cleaned or "Чат Viber"


def _is_viber_sqlite_file(path: Path) -> bool:
    sf = safe_fs_path(path)
    if not sf.is_file():
        return False
    try:
        with open(sf, "rb") as fp:
            if fp.read(16) != _SQLITE_MAGIC:
                return False
    except OSError:
        return False
    conn = _open_sqlite_readonly(sf)
    if conn is None:
        return False
    try:
        tables = {
            row[0].lower()
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        return "events" in tables and ("chatinfo" in tables or "chatrelation" in tables) and (
            "messageinfo" in tables or "messages" in tables
        )
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def _open_sqlite_readonly(path: Path) -> sqlite3.Connection | None:
    """Open SQLite strictly read-only without mutating the source file or WAL."""
    abs_str = os.path.abspath(os.fspath(path))
    if abs_str.startswith("\\\\?\\"):
        abs_str = abs_str[4:]
    uri_path = urllib.parse.quote(abs_str.replace("\\", "/"), safe="/:")
    for mode_qs in ("mode=ro&immutable=1", "mode=ro"):
        try:
            conn = sqlite3.connect(f"file:{uri_path}?{mode_qs}", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            return conn
        except sqlite3.Error:
            continue
    return None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    try:
        rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
        return {str(r[1]).lower() for r in rows}
    except sqlite3.Error:
        return set()


def _resolve_existing_table(conn: sqlite3.Connection, candidates: tuple[str, ...]) -> str | None:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    by_low = {str(r[0]).lower(): str(r[0]) for r in rows}
    for cand in candidates:
        if cand.lower() in by_low:
            return by_low[cand.lower()]
    return None


def parse_viber_sqlite(
    db_path: Path,
    *,
    min_event_id: int = 0,
    media_root: Path | None = None,
) -> tuple[list[ParsedChat], int]:
    """Read chats and messages from a Viber Desktop ``viber.db`` SQLite file.

    Returns ``(parsed_chats, max_event_id)`` so both manual import and incremental
    local-DB connectors can share the exact same safe reader.
    """
    sf = safe_fs_path(db_path)
    conn = _open_sqlite_readonly(sf)
    tmp_copy: Path | None = None
    if conn is None:
        # Fallback: copy locked DB to temp file and open copy
        tmp_dir = Path(tempfile.mkdtemp(prefix="chatbk_viber_db_"))
        tmp_copy = tmp_dir / "viber_ro.db"
        shutil.copy2(sf, tmp_copy)
        conn = _open_sqlite_readonly(tmp_copy)
        if conn is None:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise ExportFormatError(
                "Не удалось открыть базу данных Viber Desktop (viber.db).",
                source_hint=_VIBER_SOURCE,
                guide_key=_VIBER_SOURCE,
            )

    try:
        events_tbl = _resolve_existing_table(conn, ("Events",))
        msg_tbl = _resolve_existing_table(conn, ("MessageInfo", "Messages"))
        chat_tbl = _resolve_existing_table(conn, ("ChatInfo",))
        contact_tbl = _resolve_existing_table(conn, ("Contact", "Contacts"))
        if not events_tbl or not msg_tbl:
            raise ExportFormatError(
                "Этот SQLite-файл не содержит таблиц сообщений Viber Desktop (Events / MessageInfo).",
                source_hint=_VIBER_SOURCE,
                guide_key=_VIBER_SOURCE,
            )

        # Load contacts map: ContactID -> display name
        contacts: dict[int, str] = {}
        if contact_tbl:
            c_cols = _table_columns(conn, contact_tbl)
            id_col = "ContactID" if "contactid" in c_cols else "id"
            name_exprs = [
                col for col in ("Name", "ClientName", "Number", "MID") if col.lower() in c_cols
            ]
            if name_exprs:
                sel = ", ".join([id_col, *name_exprs])
                for row in conn.execute(f"SELECT {sel} FROM {contact_tbl}"):
                    cid = row[0]
                    if cid is None:
                        continue
                    label = next((str(row[i]).strip() for i in range(1, len(row)) if row[i] and str(row[i]).strip()), "")
                    if label:
                        contacts[int(cid)] = label

        # Load chat metadata: ChatID -> (title, chat_type)
        chats_meta: dict[int, tuple[str, str]] = {}
        if chat_tbl:
            ch_cols = _table_columns(conn, chat_tbl)
            sel_cols = ["ChatID"]
            if "name" in ch_cols:
                sel_cols.append("Name")
            if "token" in ch_cols:
                sel_cols.append("Token")
            if "pgtype" in ch_cols:
                sel_cols.append("PGType")
            for row in conn.execute(f"SELECT {', '.join(sel_cols)} FROM {chat_tbl}"):
                cid = int(row["ChatID"])
                title = str(row["Name"] or "").strip() if "Name" in row.keys() else ""
                pg_type = int(row["PGType"] or 0) if "PGType" in row.keys() and row["PGType"] is not None else 0
                ctype = "group" if pg_type > 0 else "personal"
                chats_meta[cid] = (title, ctype)

        # Inspect Events + MessageInfo columns dynamically
        ev_cols = _table_columns(conn, events_tbl)
        m_cols = _table_columns(conn, msg_tbl)

        body_col = "m.Body" if "body" in m_cols else ("m.Text" if "text" in m_cols else "''")
        payload_col = "m.PayloadPath" if "payloadpath" in m_cols else "NULL"
        mtype_col = "m.Type" if "type" in m_cols else "1"
        dir_col = "e.Direction" if "direction" in ev_cols else "0"
        contact_col = "e.ContactID" if "contactid" in ev_cols else "NULL"
        ts_col = "e.TimeStamp" if "timestamp" in ev_cols else ("e.Date" if "date" in ev_cols else "0")

        sql = f"""
            SELECT e.EventID, e.ChatID, {ts_col} AS ts_raw, {contact_col} AS contact_id,
                   {dir_col} AS direction, {body_col} AS body, {payload_col} AS payload_path,
                   {mtype_col} AS msg_type
            FROM {events_tbl} e
            LEFT JOIN {msg_tbl} m ON m.EventID = e.EventID
            WHERE e.EventID > ?
            ORDER BY e.ChatID ASC, ts_raw ASC, e.EventID ASC
        """

        base_media_dir = media_root or db_path.parent
        dir_resolver = DirMediaResolver(base_media_dir)

        def _viber_media_opener(path_str: str) -> BinaryIO | None:
            p = Path(path_str)
            if p.is_absolute():
                sp = safe_fs_path(p)
                if sp.is_file():
                    try:
                        return open(sp, "rb")
                    except OSError:
                        return None
            return dir_resolver.open(path_str)

        by_chat: dict[int, list[Message]] = {}
        parts_by_chat: dict[int, list[str]] = {}
        seen_parts: dict[int, set[str]] = {}
        max_event_id = int(min_event_id)

        for row in conn.execute(sql, (int(min_event_id),)):
            ev_id = int(row["EventID"])
            if ev_id > max_event_id:
                max_event_id = ev_id
            cid = int(row["ChatID"]) if row["ChatID"] is not None else 0
            ext_id = f"viber_db:{cid}"

            ts_raw = row["ts_raw"]
            dt_utc = datetime_from_unix_safe(ts_raw) if isinstance(ts_raw, (int, float)) else None
            if dt_utc is None:
                dt_utc, _ = parse_flexible_datetime(ts_raw)
            if dt_utc is None:
                dt_utc = datetime(1970, 1, 1, tzinfo=timezone.utc)

            direction = int(row["direction"] or 0)
            contact_id = int(row["contact_id"]) if row["contact_id"] is not None else None
            if direction == 1:
                author = "Я"
            elif contact_id is not None and contact_id in contacts:
                author = contacts[contact_id]
            elif cid in chats_meta and chats_meta[cid][0]:
                author = chats_meta[cid][0]
            else:
                author = f"Viber #{contact_id}" if contact_id is not None else "Собеседник"

            sp = seen_parts.setdefault(cid, set())
            if author and author not in sp and len(sp) < 200:
                sp.add(author)
                parts_by_chat.setdefault(cid, []).append(author)

            text = str(row["body"] or "").strip()
            payload_path = str(row["payload_path"] or "").strip()
            vtype = int(row["msg_type"] or 1) if row["msg_type"] is not None else 1

            media_items: list[MediaItem] = []
            msg_type = MessageType.TEXT
            extra: dict[str, Any] = {}

            if payload_path:
                fname = Path(payload_path.replace("\\", "/")).name or "viber_media"
                kind_hint = _VIBER_TYPE_MAP.get(vtype)
                guessed_kind, mime = classify_media_kind(fname)
                kind = kind_hint or guessed_kind

                p_obj = Path(payload_path)
                if p_obj.is_absolute() and safe_fs_path(p_obj).is_file():
                    sz = safe_fs_path(p_obj).stat().st_size
                    media_items.append(
                        MediaItem(
                            kind=kind,
                            filename=fname,
                            source_path=str(p_obj),
                            mime_type=mime,
                            missing=False,
                            size_bytes=sz,
                        )
                    )
                else:
                    exists, rel, sz = dir_resolver.resolve(payload_path)
                    media_items.append(
                        MediaItem(
                            kind=kind,
                            filename=fname,
                            source_path=rel if exists else None,
                            mime_type=mime,
                            missing=not exists,
                            missing_reason=None if exists else "файл не найден рядом с viber.db",
                            size_bytes=sz,
                        )
                    )

            mapped = _VIBER_TYPE_MAP.get(vtype)
            if mapped == "sticker":
                msg_type = MessageType.STICKER
            elif mapped == "location":
                msg_type = MessageType.LOCATION
            elif mapped == "contact":
                msg_type = MessageType.CONTACT
            elif media_items:
                msg_type = MessageType.MEDIA

            by_chat.setdefault(cid, []).append(
                Message(
                    source=_VIBER_SOURCE,
                    chat_id=ext_id,
                    msg_id=str(ev_id),
                    timestamp_utc=dt_utc,
                    author=author,
                    author_id=str(contact_id) if contact_id is not None else None,
                    text=text,
                    entities=extract_url_entities(text),
                    type=msg_type,
                    media=media_items,
                    extra=extra,
                )
            )

        parsed_chats: list[ParsedChat] = []
        for cid, msgs in by_chat.items():
            title, ctype = chats_meta.get(cid, ("", "personal"))
            parts = parts_by_chat.get(cid, [])
            if not title:
                non_self = [p for p in parts if p != "Я"]
                title = non_self[0] if non_self else f"Viber чат {cid}"
            if len(parts) > 2:
                ctype = "group"
            chat_info = ChatInfo(
                source=_VIBER_SOURCE,
                external_id=f"viber_db:{cid}",
                title=title,
                chat_type=ctype,
                participants=parts,
            )
            parsed_chats.append(
                ParsedChat(
                    chat=chat_info,
                    messages=iter(msgs),
                    media_opener=_viber_media_opener,
                )
            )
        return parsed_chats, max_event_id
    finally:
        conn.close()
        if tmp_copy is not None:
            shutil.rmtree(tmp_copy.parent, ignore_errors=True)


def _sniff_viber_csv_delimiter(sample_text: str) -> str:
    lines = [ln for ln in sample_text.splitlines()[:15] if ln.strip()]
    if not lines:
        return ","
    semi = sum(ln.count(";") for ln in lines)
    comma = sum(ln.count(",") for ln in lines)
    return ";" if semi > comma else ","


def _looks_like_viber_csv(raw: bytes, filename: str = "") -> bool:
    if b"\x00" in raw[:4096]:
        return False
    try:
        text = raw[:32768].decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw[:32768].decode("cp1251", errors="replace")

    delim = _sniff_viber_csv_delimiter(text)
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    valid_rows = 0
    checked = 0
    for row in reader:
        if not row or all(not c.strip() for c in row):
            continue
        checked += 1
        if checked == 1 and len(row) >= 4:
            low_hdr = [c.strip().lower() for c in row[:5]]
            if low_hdr[:2] in (["date", "time"], ["дата", "время"]) and any(
                k in low_hdr for k in ("sender", "name", "phone", "phone number", "message", "отправитель")
            ):
                if "viber" in filename.lower() or len(row) == 5:
                    return True
                continue
        if len(row) >= 4 and _VIBER_DATE_RE.match(row[0].strip()) and _VIBER_TIME_RE.match(row[1].strip()):
            valid_rows += 1
            if valid_rows >= 2 or (valid_rows >= 1 and "viber" in filename.lower()):
                return True
        if checked >= 20:
            break
    return valid_rows >= 2


def _parse_viber_csv_text(
    text: str,
    chat_title: str,
    tz_offset_minutes: int | None,
) -> ParsedChat:
    delim = _sniff_viber_csv_delimiter(text)
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    digest = hashlib.sha1(f"viber:{chat_title.lower()}".encode("utf-8")).hexdigest()[:16]
    ext_id = f"viber:{digest}"

    msgs: list[Message] = []
    participants: list[str] = []
    seen_parts: set[str] = set()
    seq = 0

    for row_idx, row in enumerate(reader):
        if not row or all(not c.strip() for c in row):
            continue
        c0 = row[0].strip()
        c1 = row[1].strip() if len(row) > 1 else ""
        # Skip optional header row
        if row_idx == 0 and c0.lower() in ("date", "дата") and c1.lower() in ("time", "время"):
            continue
        if not _VIBER_DATE_RE.match(c0) or not _VIBER_TIME_RE.match(c1):
            continue

        seq += 1
        dt_utc, src_tz = parse_flexible_datetime(f"{c0} {c1}", tz_offset_minutes=tz_offset_minutes)
        if dt_utc is None:
            dt_utc = datetime(1970, 1, 1, tzinfo=timezone.utc)

        if len(row) >= 5:
            author = row[2].strip() or row[3].strip()
            phone = row[3].strip()
            body = ",".join(row[4:]).strip() if delim == "," and len(row) > 5 else row[4].strip()
        elif len(row) == 4:
            author = row[2].strip()
            phone = ""
            body = row[3].strip()
        else:
            author = ""
            phone = ""
            body = ""

        if author and author not in seen_parts and len(seen_parts) < 200:
            seen_parts.add(author)
            participants.append(author)

        low = body.lower()
        msg_type = MessageType.TEXT
        media_items: list[MediaItem] = []
        if low in ("photo message", "фотосообщение", "фото"):
            msg_type = MessageType.MEDIA
            media_items.append(MediaItem(kind="photo", filename="", missing=True, missing_reason="Viber CSV не включает медиа"))
        elif low in ("video message", "видеосообщение", "видео"):
            msg_type = MessageType.MEDIA
            media_items.append(MediaItem(kind="video", filename="", missing=True, missing_reason="Viber CSV не включает медиа"))
        elif low in ("voice message", "голосовое сообщение"):
            msg_type = MessageType.MEDIA
            media_items.append(MediaItem(kind="voice", filename="", missing=True, missing_reason="Viber CSV не включает медиа"))
        elif low in ("sticker", "стикер"):
            msg_type = MessageType.STICKER
        elif low.startswith(("missed call", "call duration", "пропущенный звонок", "звонок")):
            msg_type = MessageType.CALL

        msgs.append(
            Message(
                source=_VIBER_SOURCE,
                chat_id=ext_id,
                msg_id=f"vb_{seq}",
                timestamp_utc=dt_utc,
                source_tz=src_tz,
                author=author,
                author_id=phone or None,
                text=body,
                entities=extract_url_entities(body),
                type=msg_type,
                media=media_items,
            )
        )

    chat_type = "group" if len(participants) > 2 else "personal"
    chat_info = ChatInfo(
        source=_VIBER_SOURCE,
        external_id=ext_id,
        title=chat_title,
        chat_type=chat_type,
        participants=participants,
    )
    return ParsedChat(chat=chat_info, messages=iter(msgs))


class ViberParser(BaseParser):
    """Parser for Viber email CSV/ZIP backups and Viber Desktop SQLite (viber.db)."""

    name = _VIBER_SOURCE
    display_name = "Viber"
    priority = 20

    def can_parse(self, path: Path) -> bool:
        target = Path(path)
        sf = safe_fs_path(target)
        if not sf.exists():
            return False

        if sf.is_file():
            suffix = target.suffix.lower()
            if suffix in (".db", ".sqlite", ".sqlite3"):
                return _is_viber_sqlite_file(target)
            if suffix == ".csv":
                try:
                    return _looks_like_viber_csv(sf.read_bytes()[:32768], target.name)
                except OSError:
                    return False
            if suffix == ".zip":
                try:
                    with zipfile.ZipFile(sf, "r") as zf:
                        for info in zf.infolist():
                            if info.is_dir():
                                continue
                            name = decode_zip_name_variants(info)[0]
                            if is_junk_zip_entry(name):
                                continue
                            if name.lower().endswith(".csv"):
                                with zf.open(info, "r") as fp:
                                    if _looks_like_viber_csv(fp.read(32768), name):
                                        return True
                except (OSError, zipfile.BadZipFile):
                    return False
            return False

        if sf.is_dir():
            if (sf / "viber.db").is_file() and _is_viber_sqlite_file(target / "viber.db"):
                return True
            try:
                for child in sorted(sf.iterdir()):
                    if child.is_file() and child.suffix.lower() == ".csv":
                        if _looks_like_viber_csv(safe_fs_path(child).read_bytes()[:32768], child.name):
                            return True
            except OSError:
                return False
        return False

    def parse(
        self,
        path: Path,
        progress_cb: Callable[[int, int | None, str], None] | None = None,
        options: dict[str, Any] | None = None,
    ) -> ParseSession:
        target = Path(path)
        sf = safe_fs_path(target)
        if not sf.exists():
            raise ExportFormatError(
                f"Файл или папка экспорта Viber не найдены: {target}",
                source_hint=_VIBER_SOURCE,
                guide_key=_VIBER_SOURCE,
            )

        tz_offset = parse_tz_offset_minutes(options)
        stack = ExitStack()
        try:
            chats: list[ParsedChat] = []

            if sf.is_file() and target.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
                chats, _ = parse_viber_sqlite(target)

            elif sf.is_file() and target.suffix.lower() == ".csv":
                raw = sf.read_bytes()
                if not _looks_like_viber_csv(raw, target.name):
                    raise ExportFormatError(
                        "Этот CSV-файл не похож на резервную копию Viber (ожидается формат Дата,Время,Отправитель,Телефон,Сообщение).",
                        source_hint=_VIBER_SOURCE,
                        guide_key=_VIBER_SOURCE,
                    )
                try:
                    text = raw.decode("utf-8-sig")
                except UnicodeDecodeError:
                    text = raw.decode("cp1251", errors="replace")
                chats.append(_parse_viber_csv_text(text, _clean_viber_title(target.stem), tz_offset))

            elif sf.is_file() and target.suffix.lower() == ".zip":
                try:
                    zf = stack.enter_context(zipfile.ZipFile(sf, "r"))
                except (OSError, zipfile.BadZipFile) as exc:
                    raise ExportFormatError(
                        "ZIP-архив Viber повреждён или не открывается.",
                        source_hint=_VIBER_SOURCE,
                        guide_key=_VIBER_SOURCE,
                    ) from exc

                csv_infos: list[tuple[str, zipfile.ZipInfo]] = []
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    name = decode_zip_name_variants(info)[0]
                    if is_junk_zip_entry(name):
                        continue
                    if name.lower().endswith(".csv"):
                        csv_infos.append((name, info))
                for idx, (name, info) in enumerate(csv_infos, start=1):
                    raw = zf.read(info)
                    if not _looks_like_viber_csv(raw, name):
                        continue
                    try:
                        text = raw.decode("utf-8-sig")
                    except UnicodeDecodeError:
                        text = raw.decode("cp1251", errors="replace")
                    title = _clean_viber_title(PurePosixPath(name.replace("\\", "/")).stem)
                    if progress_cb:
                        progress_cb(idx, len(csv_infos), f"Разбор Viber: {idx}/{len(csv_infos)}")
                    chats.append(_parse_viber_csv_text(text, title, tz_offset))

            elif sf.is_dir():
                if (sf / "viber.db").is_file() and _is_viber_sqlite_file(target / "viber.db"):
                    chats, _ = parse_viber_sqlite(target / "viber.db")
                else:
                    csv_files = sorted(p for p in sf.iterdir() if p.is_file() and p.suffix.lower() == ".csv")
                    for idx, fpath in enumerate(csv_files, start=1):
                        raw = safe_fs_path(fpath).read_bytes()
                        if not _looks_like_viber_csv(raw, fpath.name):
                            continue
                        try:
                            text = raw.decode("utf-8-sig")
                        except UnicodeDecodeError:
                            text = raw.decode("cp1251", errors="replace")
                        if progress_cb:
                            progress_cb(idx, len(csv_files), f"Разбор Viber: {idx}/{len(csv_files)}")
                        chats.append(_parse_viber_csv_text(text, _clean_viber_title(fpath.stem), tz_offset))

            if not chats:
                raise ExportFormatError(
                    "В выбранном источнике не найдены чаты Viber (email-архив CSV/ZIP или база viber.db).",
                    source_hint=_VIBER_SOURCE,
                    guide_key=_VIBER_SOURCE,
                )

            return ParseSession(iter(chats), close_cb=stack.close)
        except Exception:
            stack.close()
            raise
