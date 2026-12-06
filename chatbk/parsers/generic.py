"""Universal CSV / TSV / JSON / JSONL parser and column-mapping preview helper.

Supports:
1. Strict canonical-header auto-detection (e.g., re-importing ChatBK exported CSVs
   or well-structured message tables with recognized date + author + text columns),
   strictly rejecting arbitrary/broken files so unknown inputs keep raising
   ``ExportFormatError``.
2. Explicit column-mapping imports via ``options["mapping"]`` or
   ``options["csv_mapping"]``, supporting arbitrary custom social networks /
   messengers (including ``source_slug="custom:<slug>"``), custom ``date_format``,
   ``tz_offset_minutes``, multi-chat grouping, and local sibling media resolution.
3. ``preview_tabular_or_json(path, max_rows=8)`` returning format, delimiter,
   columns, sample rows, suggested column mapping, and row count estimate for the
   interactive CsvJsonMapper UI.
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path, PurePosixPath
import re
import unicodedata
from typing import Any, Callable, Iterator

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
    extract_url_entities,
    parse_flexible_datetime,
    parse_tz_offset_minutes,
    safe_fs_path,
)

SOURCE_GENERIC = "generic"

_TABULAR_EXTS = frozenset({".csv", ".tsv"})
_JSON_EXTS = frozenset({".json", ".jsonl", ".ndjson"})
_ALL_MAPPED_EXTS = _TABULAR_EXTS | _JSON_EXTS | frozenset({".txt"})

_DATE_ALIASES: tuple[str, ...] = (
    "timestamp_iso", "timestamp_utc", "timestamp", "datetime", "date_time",
    "sent_at", "created_at", "date", "time", "дата", "время", "дата_время",
)
_AUTHOR_ALIASES: tuple[str, ...] = (
    "author", "author_name", "sender", "sender_name", "from", "from_name",
    "user", "username", "display_name", "автор", "отправитель", "имя",
)
_TEXT_ALIASES: tuple[str, ...] = (
    "text", "message", "message_text", "body", "content", "msg",
    "сообщение", "текст",
)
_CHAT_ALIASES: tuple[str, ...] = (
    "chat", "chat_title", "chat_name", "conversation", "dialog", "channel",
    "thread", "room", "чат", "диалог", "канал",
)
_MEDIA_ALIASES: tuple[str, ...] = (
    "media", "media_files", "media_path", "attachment", "attachments", "file",
    "file_path", "photo", "image", "медиа", "вложение", "файл",
)
_MSG_ID_ALIASES: tuple[str, ...] = ("msg_id", "source_msg_id", "message_id", "id")
_REPLY_ALIASES: tuple[str, ...] = ("reply_to", "reply_to_id", "in_reply_to", "parent_id")
_TYPE_ALIASES: tuple[str, ...] = ("type", "msg_type", "message_type", "kind")
_SOURCE_ALIASES_COLS: tuple[str, ...] = ("source", "platform", "messenger")

# Known platform-specific JSON root keys that GenericParser must NEVER hijack on auto-detect
_FOREIGN_JSON_KEYS = frozenset({
    "chats", "personal_information", "about", "guild", "channel", "exportedAt",
    "participants", "thread_path", "is_still_participant", "magic_words",
    "dmConversation", "dialogs", "ok_id",
})


def _decode_text_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")


def _detect_delimiter(sample_text: str, ext: str) -> str:
    if ext == ".tsv":
        return "\t"
    lines = [ln for ln in sample_text.splitlines() if ln.strip()][:12]
    if not lines:
        return ","

    try:
        dialect = csv.Sniffer().sniff("\n".join(lines), delimiters=",;\t|")
        if dialect.delimiter in (",", ";", "\t", "|"):
            if len(next(csv.reader([lines[0]], delimiter=dialect.delimiter))) >= 2:
                return dialect.delimiter
    except csv.Error:
        pass

    best_delim = ","
    best_score = -1
    for delim in (",", ";", "\t", "|"):
        counts = [len(next(csv.reader([ln], delimiter=delim))) for ln in lines]
        if counts[0] < 2:
            continue
        consistent = sum(1 for c in counts if c == counts[0])
        score = consistent * 10 + counts[0]
        if score > best_score:
            best_score = score
            best_delim = delim
    return best_delim


def _match_column(columns: list[str], aliases: tuple[str, ...]) -> str | None:
    lower_map = {c.strip().lower(): c for c in columns if c and c.strip()}
    for alias in aliases:
        if alias in lower_map:
            return lower_map[alias]
    for alias in aliases:
        if len(alias) < 4:
            continue
        for low, orig in lower_map.items():
            if alias == low or low.endswith("_" + alias) or low.startswith(alias + "_"):
                return orig
    return None


def _suggest_mapping(columns: list[str], delimiter: str | None = None) -> dict[str, Any]:
    mapping: dict[str, Any] = {}
    date_col = _match_column(columns, _DATE_ALIASES)
    author_col = _match_column(columns, _AUTHOR_ALIASES)
    text_col = _match_column(columns, _TEXT_ALIASES)
    chat_col = _match_column(columns, _CHAT_ALIASES)
    media_col = _match_column(columns, _MEDIA_ALIASES)

    if date_col:
        mapping["date"] = date_col
    if author_col:
        mapping["author"] = author_col
    if text_col:
        mapping["text"] = text_col
    if chat_col:
        mapping["chat"] = chat_col
    if media_col:
        mapping["media"] = media_col
    if delimiter is not None:
        mapping["delimiter"] = delimiter
    return mapping


def _stringify_cell(val: Any) -> Any:
    if val is None or isinstance(val, (str, int, float, bool)):
        return val
    if isinstance(val, list):
        if all(isinstance(x, (str, int, float)) for x in val):
            return "; ".join(str(x) for x in val)
        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, dict):
        return json.dumps(val, ensure_ascii=False)
    return str(val)


def _extract_json_rows(obj: Any) -> list[dict[str, Any]] | None:
    if isinstance(obj, list):
        rows = [r for r in obj if isinstance(r, dict)]
        return rows if rows else None

    if isinstance(obj, dict):
        for key in ("messages", "items", "rows", "records", "data", "entries"):
            val = obj.get(key)
            if isinstance(val, list):
                rows = [r for r in val if isinstance(r, dict)]
                if rows:
                    chat_name = obj.get("title") or obj.get("chat") or obj.get("name")
                    if chat_name and not any("chat" in r or "chat_title" in r for r in rows[:3]):
                        return [{**r, "chat": str(chat_name)} for r in rows]
                    return rows
    return None


def _collect_columns_from_dicts(rows: list[dict[str, Any]], limit: int = 50) -> list[str]:
    cols: list[str] = []
    seen: set[str] = set()
    for r in rows[:limit]:
        for k in r.keys():
            ks = str(k)
            if ks not in seen:
                seen.add(ks)
                cols.append(ks)
    return cols


def _normalize_source_slug(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return SOURCE_GENERIC
    if s.startswith("custom:"):
        slug = re.sub(r"[^a-z0-9_-]+", "_", s[7:]).strip("_")
        return f"custom:{slug}" if slug else SOURCE_GENERIC
    clean = re.sub(r"[^a-z0-9_-]+", "_", s).strip("_")
    return clean or SOURCE_GENERIC


def preview_tabular_or_json(
    path: Path,
    max_rows: int = 8,
    *,
    delimiter: str | None = None,
) -> dict[str, Any]:
    """Inspect a CSV, TSV, JSON, or JSONL file and return columns, sample rows & suggested mapping.

    Return shape matches frontend ``ImportPreviewResult``:
    ``{format, delimiter, columns, sample_rows, suggested_mapping, row_count_estimate}``.
    """
    target = Path(path)
    safe = safe_fs_path(target)
    if not safe.is_file():
        raise ExportFormatError(
            f"Файл для предпросмотра не найден: {target}",
            source_hint=SOURCE_GENERIC,
            guide_key="generic",
        )

    ext = target.suffix.lower()
    file_size = safe.stat().st_size
    cap_rows = max(1, min(int(max_rows), 100))

    if ext in _JSON_EXTS:
        with open(safe, "rb") as fh:
            raw = fh.read()
        text = _decode_text_bytes(raw)

        is_jsonl = ext in (".jsonl", ".ndjson")
        rows: list[dict[str, Any]] | None = None
        if not is_jsonl:
            try:
                obj = json.loads(text)
                rows = _extract_json_rows(obj)
            except json.JSONDecodeError:
                is_jsonl = True

        if is_jsonl:
            jl_rows: list[dict[str, Any]] = []
            for ln in text.splitlines():
                s = ln.strip()
                if not s:
                    continue
                try:
                    item = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    jl_rows.append(item)
            rows = jl_rows if jl_rows else None

        if not rows:
            raise ExportFormatError(
                "JSON-файл не содержит списка объектов сообщений для импорта.",
                source_hint=SOURCE_GENERIC,
                guide_key="generic",
            )

        columns = _collect_columns_from_dicts(rows)
        sample_rows = [
            {col: _stringify_cell(r.get(col)) for col in columns}
            for r in rows[:cap_rows]
        ]
        return {
            "format": "jsonl" if is_jsonl else "json",
            "delimiter": None,
            "columns": columns,
            "sample_rows": sample_rows,
            "suggested_mapping": _suggest_mapping(columns),
            "row_count_estimate": len(rows),
        }

    with open(safe, "rb") as fh:
        sample_bytes = fh.read(131072)
    sample_text = _decode_text_bytes(sample_bytes)
    delim = delimiter if delimiter and len(delimiter) == 1 else _detect_delimiter(sample_text, ext)

    reader = csv.reader(io.StringIO(sample_text), delimiter=delim)
    try:
        header = next(reader)
    except StopIteration as exc:
        raise ExportFormatError(
            "CSV/TSV-файл пуст.",
            source_hint=SOURCE_GENERIC,
            guide_key="generic",
        ) from exc

    columns = [c.strip() or f"col_{i + 1}" for i, c in enumerate(header)]
    sample_rows_list: list[dict[str, Any]] = []
    parsed_in_sample = 0
    for row in reader:
        if not any(cell.strip() for cell in row):
            continue
        parsed_in_sample += 1
        if len(sample_rows_list) < cap_rows:
            row_dict = {
                columns[i]: (row[i] if i < len(row) else "")
                for i in range(len(columns))
            }
            sample_rows_list.append(row_dict)

    if file_size <= len(sample_bytes):
        row_est = parsed_in_sample
    elif file_size <= 5 * 1024 * 1024:
        with open(safe, "rb") as fh:
            full_text = _decode_text_bytes(fh.read())
        full_reader = csv.reader(io.StringIO(full_text), delimiter=delim)
        next(full_reader, None)
        row_est = sum(1 for r in full_reader if any(c.strip() for c in r))
    else:
        avg_bytes = max(1.0, len(sample_bytes) / max(1, parsed_in_sample + 1))
        row_est = max(parsed_in_sample, int(file_size / avg_bytes))

    fmt = "tsv" if (ext == ".tsv" or delim == "\t") else "csv"
    return {
        "format": fmt,
        "delimiter": delim,
        "columns": columns,
        "sample_rows": sample_rows_list,
        "suggested_mapping": _suggest_mapping(columns, delimiter=delim),
        "row_count_estimate": row_est,
    }


def _iter_source_rows(
    safe_file: Path,
    ext: str,
    delimiter: str | None = None,
) -> tuple[list[str], Iterator[dict[str, Any]]]:
    if ext in _JSON_EXTS:
        with open(safe_file, "rb") as fh:
            text = _decode_text_bytes(fh.read())
        is_jsonl = ext in (".jsonl", ".ndjson")
        rows: list[dict[str, Any]] | None = None
        if not is_jsonl:
            try:
                obj = json.loads(text)
                rows = _extract_json_rows(obj)
            except json.JSONDecodeError:
                is_jsonl = True
        if is_jsonl:
            rows = []
            for ln in text.splitlines():
                s = ln.strip()
                if not s:
                    continue
                try:
                    item = json.loads(s)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    rows.append(item)
        if not rows:
            return [], iter(())
        cols = _collect_columns_from_dicts(rows)
        return cols, iter(rows)

    with open(safe_file, "rb") as fh:
        raw = fh.read()
    text = _decode_text_bytes(raw)
    delim = delimiter if delimiter and len(delimiter) == 1 else _detect_delimiter(text[:65536], ext)
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    try:
        header = next(reader)
    except StopIteration:
        return [], iter(())
    cols = [c.strip() or f"col_{i + 1}" for i, c in enumerate(header)]

    def _row_iter() -> Iterator[dict[str, Any]]:
        for row in reader:
            if not any(cell.strip() for cell in row):
                continue
            yield {cols[i]: (row[i] if i < len(row) else "") for i in range(len(cols))}

    return cols, _row_iter()


def _extract_mapping_dict(options: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(options, dict):
        return None
    for key in ("mapping", "csv_mapping"):
        m = options.get(key)
        if isinstance(m, dict) and m:
            return m
    return None


class GenericParser(BaseParser):
    """Universal CSV / TSV / JSON / JSONL parser with strict auto-detect and explicit mapping."""

    name = SOURCE_GENERIC
    display_name = "Универсальный CSV / JSON"
    priority = 95

    def can_parse(self, path: Path) -> bool:
        """Strictly detect only well-formed tabular/JSON exports with canonical message columns."""
        target = Path(path)
        safe = safe_fs_path(target)
        if not safe.is_file():
            return False

        ext = target.suffix.lower()
        if ext not in (_TABULAR_EXTS | _JSON_EXTS):
            return False

        if ext == ".json":
            try:
                with open(safe, "rb") as fh:
                    raw = fh.read(262144)
                obj = json.loads(_decode_text_bytes(raw))
            except (OSError, json.JSONDecodeError):
                return False
            if isinstance(obj, dict) and (_FOREIGN_JSON_KEYS & set(obj.keys())):
                return False

        try:
            preview = preview_tabular_or_json(target, max_rows=5)
        except (ExportFormatError, OSError):
            return False

        suggested = preview.get("suggested_mapping") or {}
        date_col = suggested.get("date")
        author_col = suggested.get("author")
        text_col = suggested.get("text")
        if not (date_col and author_col and text_col):
            return False

        sample_rows = preview.get("sample_rows") or []
        if not sample_rows:
            return False

        for row in sample_rows:
            dt, _ = parse_flexible_datetime(row.get(date_col))
            if dt is not None:
                return True
        return False

    def can_parse_with_options(self, path: Path, options: dict[str, Any] | None = None) -> bool:
        mapping = _extract_mapping_dict(options)
        if mapping is not None:
            target = Path(path)
            safe = safe_fs_path(target)
            if safe.is_file() and target.suffix.lower() in _ALL_MAPPED_EXTS:
                return True
        return self.can_parse(path)

    def parse(
        self,
        path: Path,
        progress_cb: Callable[[int, int | None, str], None] | None = None,
        options: dict[str, Any] | None = None,
    ) -> ParseSession:
        target = Path(path)
        safe = safe_fs_path(target)
        if not safe.is_file():
            raise ExportFormatError(
                f"Файл экспорта не найден: {target}",
                source_hint=SOURCE_GENERIC,
                guide_key="generic",
            )

        ext = target.suffix.lower()
        if ext not in _ALL_MAPPED_EXTS:
            raise ExportFormatError(
                "Универсальный парсер поддерживает только файлы CSV, TSV, JSON и JSONL.",
                source_hint=SOURCE_GENERIC,
                guide_key="generic",
            )

        explicit_map = _extract_mapping_dict(options) or {}
        delim_override = explicit_map.get("delimiter")
        if not isinstance(delim_override, str) or len(delim_override) != 1:
            delim_override = None

        columns, row_iter = _iter_source_rows(safe, ext, delimiter=delim_override)
        if not columns:
            raise ExportFormatError(
                "Файл не содержит колонок или записей для импорта.",
                source_hint=SOURCE_GENERIC,
                guide_key="generic",
            )

        suggested = _suggest_mapping(columns, delimiter=delim_override)

        def _pick_col(*keys: str, fallback: str | None = None) -> str | None:
            for k in keys:
                val = explicit_map.get(k)
                if isinstance(val, str) and val.strip():
                    if val in columns:
                        return val
                    low = val.strip().lower()
                    for c in columns:
                        if c.lower() == low:
                            return c
            return fallback

        date_col = _pick_col("date", "timestamp", "datetime", fallback=suggested.get("date"))
        author_col = _pick_col("author", "sender", "from", fallback=suggested.get("author"))
        text_col = _pick_col("text", "message", "body", fallback=suggested.get("text"))
        chat_col = _pick_col("chat", "chat_title", "conversation", fallback=suggested.get("chat"))
        media_col = _pick_col("media", "attachment", "file", fallback=suggested.get("media"))
        msg_id_col = _pick_col("msg_id", "id", "source_msg_id", fallback=_match_column(columns, _MSG_ID_ALIASES))
        reply_col = _pick_col("reply_to", fallback=_match_column(columns, _REPLY_ALIASES))
        type_col = _pick_col("type", "msg_type", fallback=_match_column(columns, _TYPE_ALIASES))
        source_col = _pick_col("source", fallback=_match_column(columns, _SOURCE_ALIASES_COLS))

        if not date_col or (not text_col and not media_col):
            raise ExportFormatError(
                "Укажите как минимум колонку даты и колонку текста (или медиа) для импорта.",
                source_hint=SOURCE_GENERIC,
                guide_key="generic",
            )

        merged_tz_opts = dict(options or {})
        if explicit_map.get("tz_offset_minutes") is not None:
            merged_tz_opts["tz_offset_minutes"] = explicit_map["tz_offset_minutes"]
        tz_offset = parse_tz_offset_minutes(merged_tz_opts)

        date_format = explicit_map.get("date_format")
        if not isinstance(date_format, str) or not date_format.strip():
            date_format = None
        else:
            date_format = date_format.strip()

        raw_source_override = (
            explicit_map.get("source_slug")
            or explicit_map.get("custom_source")
            or (options or {}).get("custom_source")
            or (options or {}).get("source_slug")
        )
        explicit_source = _normalize_source_slug(raw_source_override) if raw_source_override else None

        default_chat_title = unicodedata.normalize(
            "NFC",
            str((options or {}).get("chat_title") or target.stem).strip() or target.stem,
        )

        resolver = DirMediaResolver(target.parent)

        grouped: dict[tuple[str, str], list[tuple[Any, int, Message]]] = {}
        group_order: list[tuple[str, str]] = []
        row_idx = 0

        for row in row_iter:
            row_idx += 1
            if progress_cb and row_idx % 500 == 0:
                progress_cb(row_idx, None, f"Обработано строк: {row_idx}")

            dt, src_tz = parse_flexible_datetime(
                row.get(date_col),
                tz_offset_minutes=tz_offset,
                date_format=date_format,
            )
            if dt is None:
                continue

            raw_author = row.get(author_col) if author_col else None
            author = unicodedata.normalize("NFC", str(raw_author or "").strip() or "Неизвестный")

            raw_text = row.get(text_col) if text_col else ""
            text = "" if raw_text is None else str(raw_text).strip()

            media_items: list[MediaItem] = []
            if media_col and row.get(media_col):
                raw_m = row.get(media_col)
                if isinstance(raw_m, list):
                    m_tokens = [str(x).strip() for x in raw_m if str(x).strip()]
                else:
                    m_tokens = [
                        tok.strip()
                        for tok in re.split(r"[;\n]+", str(raw_m))
                        if tok.strip()
                    ]
                for token in m_tokens:
                    if token.startswith(("http://", "https://")):
                        if token not in text:
                            text = f"{text}\n{token}".strip() if text else token
                        continue
                    fname = PurePosixPath(token.replace("\\", "/")).name or token
                    kind, mime = classify_media_kind(fname)
                    ok, rel, sz = resolver.resolve(token, fallback_basename=True)
                    media_items.append(
                        MediaItem(
                            kind=kind,
                            filename=fname,
                            source_path=rel if ok else None,
                            mime_type=mime,
                            size_bytes=sz,
                            missing=not ok,
                            missing_reason=None if ok else "file_not_in_export",
                        )
                    )

            if not text and not media_items:
                continue

            msg_type = MessageType.TEXT
            if type_col and row.get(type_col):
                raw_t = str(row.get(type_col)).strip().lower()
                for mt in MessageType:
                    if mt.value == raw_t:
                        msg_type = mt
                        break
            elif media_items and not text:
                msg_type = MessageType.STICKER if media_items[0].kind == "sticker" else MessageType.MEDIA

            chat_title = default_chat_title
            if chat_col and row.get(chat_col):
                ct = str(row.get(chat_col)).strip()
                if ct:
                    chat_title = unicodedata.normalize("NFC", ct)

            if explicit_source:
                row_source = explicit_source
            elif source_col and row.get(source_col):
                row_source = _normalize_source_slug(row.get(source_col))
            else:
                row_source = SOURCE_GENERIC

            chat_ext_id = f"{row_source}:{chat_title}"
            src_msg_id = None
            if msg_id_col and row.get(msg_id_col) is not None:
                mid = str(row.get(msg_id_col)).strip()
                if mid:
                    src_msg_id = mid
            if not src_msg_id:
                src_msg_id = f"row_{row_idx}"

            reply_to = None
            if reply_col and row.get(reply_col) is not None:
                rt = str(row.get(reply_col)).strip()
                if rt:
                    reply_to = rt

            pm = Message(
                source=row_source,
                chat_id=chat_ext_id,
                msg_id=src_msg_id,
                timestamp_utc=dt,
                source_tz=src_tz,
                author=author,
                text=text,
                entities=extract_url_entities(text),
                type=msg_type,
                reply_to=reply_to,
                media=media_items,
            )

            key = (row_source, chat_title)
            if key not in grouped:
                grouped[key] = []
                group_order.append(key)
            grouped[key].append((dt, row_idx, pm))

        if not grouped:
            raise ExportFormatError(
                "Не удалось извлечь ни одного сообщения из файла. Проверьте соответствие колонок и формат даты.",
                source_hint=explicit_source or SOURCE_GENERIC,
                guide_key="generic",
            )

        def _gen() -> Iterator[ParsedChat]:
            for row_source, chat_title in group_order:
                items = grouped[(row_source, chat_title)]
                items.sort(key=lambda t: (t[0], t[1]))
                msgs = [t[2] for t in items]
                authors = sorted({m.author for m in msgs if m.author})
                ext_id = f"{row_source}:{chat_title}"
                chat_info = ChatInfo(
                    source=row_source,
                    external_id=ext_id,
                    title=chat_title,
                    chat_type="group" if len(authors) > 2 else "personal",
                    participants=authors,
                )
                yield ParsedChat(
                    chat=chat_info,
                    messages=iter(msgs),
                    media_opener=resolver.open,
                )

        return ParseSession(_gen())
