"""Локальный HTTP-сервер «Чат БК» на базе стандартной библиотеки Python.

Работает строго на 127.0.0.1, не делает внешних сетевых запросов,
поддерживает потоковую загрузку многогигабайтных архивов и HTTP Range (206) для медиа.
"""

from __future__ import annotations

import errno
import inspect
import io
import ipaddress
import json
import mimetypes
import os
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, BinaryIO

import chatbk
from chatbk.connectors import (
    WebhookAuthError,
    get_connector,
    has_connector,
    ingest_webhook_payload,
    list_connector_capabilities,
)
from chatbk.core.db import ArchiveDB
from chatbk.core.importer import ImportProgress, import_export
from chatbk.core.media import MediaStore, safe_fs_path
from chatbk.core.merge import merge_chats, suggest_merges, unmerge_group
from chatbk.core.platforms import normalize_platform_slug, slugify_custom_name
from chatbk.core.secrets import SecretStore
from chatbk.parsers.base import ExportFormatError
from chatbk.parsers.generic import preview_tabular_or_json
from chatbk.sync.scheduler import SyncScheduler
from chatbk.web.phone_transfer import PhoneTransferManager

STRICT_CSP = (
    "default-src 'self' 'unsafe-inline' data: blob:; "
    "img-src 'self' data: blob:; "
    "media-src 'self' blob:; "
    "connect-src 'self';"
)

CHUNK_SIZE = 65536
MAX_FIELD_BYTES = 2 * 1024 * 1024  # 2 МБ на текстовые поля формы
MAX_JSON_BODY_BYTES = 10 * 1024 * 1024  # 10 МБ на JSON-запросы

EXTRA_MIME_TYPES: dict[str, str] = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".webp": "image/webp",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".avif": "image/avif",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".m4a": "audio/mp4",
    ".amr": "audio/amr",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".tgs": "application/gzip",
    ".vcf": "text/vcard; charset=utf-8",
    ".pdf": "application/pdf",
    ".txt": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".zip": "application/zip",
}

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_WIN_INVALID_NAME_RE = re.compile(r'[<>:"|?*\x00-\x1f]')


def get_web_resource_dir(subdir: str) -> Path:
    """Возвращает каталог `templates` или `static` с поддержкой PyInstaller (_MEIPASS)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        meipass = Path(getattr(sys, "_MEIPASS"))
        for candidate in (
            meipass / "chatbk" / "web" / subdir,
            meipass / "web" / subdir,
            meipass / subdir,
        ):
            if candidate.is_dir():
                return candidate
    return Path(__file__).resolve().parent / subdir


def guess_mime_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in EXTRA_MIME_TYPES:
        return EXTRA_MIME_TYPES[ext]
    guessed, _ = mimetypes.guess_type(str(path))
    return guessed or "application/octet-stream"


def sanitize_filename(name: str, fallback: str = "export") -> str:
    """Очищает имя файла от недопустимых для Windows/POSIX символов, сохраняя кириллицу."""
    cleaned = _WIN_INVALID_NAME_RE.sub("_", name).strip(" .")
    cleaned = cleaned.replace("/", "_").replace("\\", "_")
    if not cleaned:
        return fallback
    return cleaned[:140]


def sanitize_relative_path(raw_path: str, fallback_name: str) -> Path:
    """Превращает относительный путь из формы в безопасный относительный Path без `..`."""
    normalized = raw_path.replace("\\", "/").strip()
    parts: list[str] = []
    for raw_part in normalized.split("/"):
        part = raw_part.strip()
        if not part or part in (".", ".."):
            continue
        # Отсекаем букву диска Windows вроде "C:"
        if len(part) >= 2 and part[1] == ":":
            continue
        safe_part = _WIN_INVALID_NAME_RE.sub("_", part).strip(" .")
        if safe_part and safe_part not in (".", ".."):
            parts.append(safe_part)
    if not parts:
        return Path(sanitize_filename(fallback_name, "upload.bin"))
    return Path(*parts)


def make_content_disposition(filename: str, disposition: str = "attachment") -> str:
    """Формирует RFC 5987 Content-Disposition с безопасным ASCII fallback и UTF-8 именем."""
    safe_utf8 = sanitize_filename(filename, "download")
    ascii_fallback = "".join(
        ch if 32 <= ord(ch) < 127 and ch not in {'"', "\\", ";"} else "_"
        for ch in safe_utf8
    ).strip(" .") or "download"
    encoded = urllib.parse.quote(safe_utf8, safe="")
    return f'{disposition}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def parse_range_header(header_value: str, file_size: int) -> tuple[int, int] | None:
    """Разбирает заголовок HTTP Range.

    Возвращает `(start, end)` (включительно) или `None`, если диапазон не удовлетворим.
    """
    value = header_value.strip()
    if "," in value:
        # Берём первый запрошенный диапазон
        value = value.split(",", 1)[0].strip()
    match = _RANGE_RE.match(value)
    if not match or file_size <= 0:
        return None
    start_str, end_str = match.group(1), match.group(2)
    if not start_str and not end_str:
        return None
    if not start_str:
        # Суффиксный диапазон: bytes=-500
        suffix = int(end_str)
        if suffix <= 0:
            return None
        start = max(0, file_size - suffix)
        end = file_size - 1
    else:
        start = int(start_str)
        end = int(end_str) if end_str else file_size - 1
        if start >= file_size:
            return None
        end = min(end, file_size - 1)
        if start > end:
            return None
    return start, end


def _parse_int_param(raw: str | None, default: int, minimum: int = 0, maximum: int | None = None) -> int:
    if raw is None or raw == "":
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    if val < minimum:
        val = minimum
    if maximum is not None and val > maximum:
        val = maximum
    return val


def _parse_optional_int(raw: str | None) -> int | None:
    if raw is None or raw.strip() == "":
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


def _parse_source_param(raw: str | None) -> str | None:
    if raw is None:
        return None
    val = raw.strip().lower()
    if not val or val in ("all", "auto", "null"):
        return None
    return val


def _parse_bool_param(raw: str | None, default: bool = False) -> bool:
    if raw is None:
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    return default


def _extract_import_options_from_json(body: dict[str, Any]) -> dict[str, Any] | None:
    opts: dict[str, Any] = {}
    nested = body.get("options")
    if isinstance(nested, dict):
        opts.update(nested)
    if body.get("tz_offset_minutes") not in (None, ""):
        try:
            opts["tz_offset_minutes"] = int(body["tz_offset_minutes"])
        except (TypeError, ValueError):
            raise ValueError("Параметр tz_offset_minutes должен быть целым числом.")
    if body.get("custom_source"):
        opts["custom_source"] = str(body["custom_source"]).strip()
    if body.get("chat_title"):
        opts["chat_title"] = str(body["chat_title"]).strip()
    raw_mapping = body.get("csv_mapping") if "csv_mapping" in body else body.get("mapping")
    if isinstance(raw_mapping, str) and raw_mapping.strip():
        try:
            raw_mapping = json.loads(raw_mapping)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Некорректный JSON в csv_mapping: {exc}") from exc
    if isinstance(raw_mapping, dict) and raw_mapping:
        opts["csv_mapping"] = raw_mapping
    return opts or None


def _extract_import_options_from_fields(fields: dict[str, list[str]]) -> dict[str, Any] | None:
    def _first(name: str) -> str | None:
        vals = fields.get(name)
        return vals[0].strip() if vals and vals[0].strip() else None

    opts: dict[str, Any] = {}
    raw_tz = _first("tz_offset_minutes")
    if raw_tz is not None:
        try:
            opts["tz_offset_minutes"] = int(raw_tz)
        except ValueError:
            raise ValueError("Параметр tz_offset_minutes должен быть целым числом.")
    raw_custom = _first("custom_source")
    if raw_custom:
        opts["custom_source"] = raw_custom
    raw_title = _first("chat_title")
    if raw_title:
        opts["chat_title"] = raw_title
    raw_mapping = _first("csv_mapping") or _first("mapping")
    if raw_mapping:
        try:
            parsed_map = json.loads(raw_mapping)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Некорректный JSON в поле csv_mapping: {exc}") from exc
        if isinstance(parsed_map, dict) and parsed_map:
            opts["csv_mapping"] = parsed_map
    return opts or None


def _classify_import_error_code(exc: BaseException) -> str | None:
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == errno.ENOSPC:
        return "error-space"
    if isinstance(exc, ExportFormatError):
        msg_low = (exc.user_message or "").lower()
        if "html" in msg_low and (exc.guide_key == "telegram" or exc.source_hint == "telegram"):
            return "html-export"
        if "zip" in msg_low and any(tok in msg_low for tok in ("поврежд", "не открыва", "corrupt")):
            return "error-zip"
    return None


def _open_local_folder(target: Path) -> None:
    resolved = target.expanduser().resolve()
    sf = safe_fs_path(resolved)
    if not sf.exists() or not sf.is_dir():
        raise ValueError(f"Папка не найдена на диске: {target}")
    if sys.platform == "win32":
        os.startfile(str(resolved))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(resolved)])
    else:
        subprocess.Popen(["xdg-open", str(resolved)])


def _parse_date_param(raw: str | None, is_end: bool = False) -> int | None:
    """Принимает Unix timestamp (секунды), дату `YYYY-MM-DD` или ISO-дату."""
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        try:
            dt = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            ts = int(dt.timestamp())
            return ts + 86399 if is_end else ts
        except ValueError:
            return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


class _LimitedReader:
    """Обёртка над потоком чтения, ограничивающая чтение строго по Content-Length."""

    def __init__(self, stream: BinaryIO, remaining: int) -> None:
        self._stream = stream
        self._remaining = max(0, remaining)

    @property
    def remaining(self) -> int:
        return self._remaining

    def read(self, size: int = CHUNK_SIZE) -> bytes:
        if self._remaining <= 0:
            return b""
        to_read = min(size, self._remaining)
        data = self._stream.read(to_read)
        if not data:
            self._remaining = 0
            return b""
        self._remaining -= len(data)
        return data


def _extract_boundary(content_type: str) -> bytes | None:
    for part in content_type.split(";"):
        part = part.strip()
        if part.lower().startswith("boundary="):
            boundary = part[9:].strip()
            if len(boundary) >= 2 and boundary[0] == '"' and boundary[-1] == '"':
                boundary = boundary[1:-1]
            if boundary:
                return boundary.encode("latin-1", errors="ignore")
    return None


def _parse_content_disposition(header_val: str) -> tuple[str | None, str | None]:
    """Извлекает (name, filename) из Content-Disposition с поддержкой UTF-8 и RFC 5987."""
    name: str | None = None
    filename: str | None = None
    filename_ext: str | None = None

    for segment in header_val.split(";")[1:]:
        segment = segment.strip()
        if "=" not in segment:
            continue
        key, val = segment.split("=", 1)
        key = key.strip().lower()
        val = val.strip()
        if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
            val = val[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        if key == "name":
            name = val
        elif key == "filename":
            filename = val
        elif key == "filename*":
            # RFC 5987: UTF-8''%D0%BF%D1%80%D0%B8%D0%B2%D0%B5%D1%82.zip
            if "''" in val:
                charset, encoded = val.split("''", 1)
                charset = charset.strip() or "utf-8"
                try:
                    filename_ext = urllib.parse.unquote(encoded, encoding=charset, errors="replace")
                except LookupError:
                    filename_ext = urllib.parse.unquote(encoded, encoding="utf-8", errors="replace")
            else:
                filename_ext = urllib.parse.unquote(val)

    return name, (filename_ext if filename_ext is not None else filename)


def parse_multipart_stream(
    rfile: BinaryIO,
    content_length: int,
    boundary: bytes,
    dest_dir: Path,
) -> tuple[dict[str, list[str]], list[tuple[Path, str]]]:
    """Потоково разбирает `multipart/form-data` и пишет файлы напрямую на диск без загрузки в RAM.

    Возвращает `(fields, saved_parts)`, где `saved_parts` — список `(temp_file_path, original_filename)`.
    """
    reader = _LimitedReader(rfile, content_length)
    dash_boundary = b"--" + boundary
    delim = b"\r\n--" + boundary
    keep_tail = len(delim) + 4

    buf = b""
    fields: dict[str, list[str]] = {}
    saved_parts: list[tuple[Path, str]] = []
    part_counter = 0

    def _fill(min_bytes: int) -> bool:
        nonlocal buf
        while len(buf) < min_bytes:
            chunk = reader.read(CHUNK_SIZE)
            if not chunk:
                return False
            buf += chunk
        return True

    # Пропускаем преамбулу до первого `--boundary`
    while True:
        idx = buf.find(dash_boundary)
        if idx != -1:
            buf = buf[idx + len(dash_boundary):]
            break
        if len(buf) > keep_tail:
            buf = buf[-keep_tail:]
        chunk = reader.read(CHUNK_SIZE)
        if not chunk:
            return fields, saved_parts
        buf += chunk

    while True:
        _fill(2)
        if buf.startswith(b"--"):
            break
        if buf.startswith(b"\r\n"):
            buf = buf[2:]
        elif buf.startswith(b"\n"):
            buf = buf[1:]
        else:
            # Ищем конец строки после boundary (транспортный пропуск пробелов)
            nl = buf.find(b"\n")
            if nl == -1:
                if not _fill(len(buf) + 64):
                    break
                nl = buf.find(b"\n")
                if nl == -1:
                    break
            buf = buf[nl + 1:]

        # Читаем заголовки части до \r\n\r\n
        header_end = -1
        header_sep_len = 4
        while True:
            header_end = buf.find(b"\r\n\r\n")
            if header_end != -1:
                header_sep_len = 4
                break
            alt_end = buf.find(b"\n\n")
            if alt_end != -1:
                header_end = alt_end
                header_sep_len = 2
                break
            if len(buf) > 65536:
                raise ValueError("Слишком большие заголовки части multipart.")
            chunk = reader.read(CHUNK_SIZE)
            if not chunk:
                break
            buf += chunk

        if header_end == -1:
            break

        raw_headers = buf[:header_end].decode("utf-8", errors="replace")
        buf = buf[header_end + header_sep_len:]

        headers: dict[str, str] = {}
        for line in raw_headers.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        disp = headers.get("content-disposition", "")
        field_name, filename = _parse_content_disposition(disp)

        is_file = filename is not None and filename != ""
        out_fp: BinaryIO | None = None
        temp_part_path: Path | None = None
        field_buf = bytearray()

        if is_file:
            part_counter += 1
            temp_part_path = dest_dir / f"__part_{part_counter:06d}.tmp"
            out_fp = open(safe_fs_path(temp_part_path), "wb")

        try:
            while True:
                idx = buf.find(delim)
                if idx != -1:
                    tail = buf[:idx]
                    if out_fp is not None:
                        if tail:
                            out_fp.write(tail)
                    elif field_name is not None:
                        if len(field_buf) + len(tail) <= MAX_FIELD_BYTES:
                            field_buf.extend(tail)
                    buf = buf[idx + len(delim):]
                    break

                if len(buf) > keep_tail:
                    flush_len = len(buf) - keep_tail
                    to_write = buf[:flush_len]
                    if out_fp is not None:
                        out_fp.write(to_write)
                    elif field_name is not None:
                        if len(field_buf) < MAX_FIELD_BYTES:
                            room = MAX_FIELD_BYTES - len(field_buf)
                            field_buf.extend(to_write[:room])
                    buf = buf[flush_len:]

                chunk = reader.read(CHUNK_SIZE)
                if not chunk:
                    # Поток завершился раньше закрывающей границы
                    if out_fp is not None and buf:
                        out_fp.write(buf)
                    elif field_name is not None and buf and len(field_buf) < MAX_FIELD_BYTES:
                        room = MAX_FIELD_BYTES - len(field_buf)
                        field_buf.extend(buf[:room])
                    buf = b""
                    break
                buf += chunk
        finally:
            if out_fp is not None:
                out_fp.close()

        if is_file and temp_part_path is not None and filename is not None:
            saved_parts.append((temp_part_path, filename))
        elif field_name is not None:
            fields.setdefault(field_name, []).append(field_buf.decode("utf-8", errors="replace"))

        if not buf and reader.remaining <= 0:
            break

    return fields, saved_parts


def _assemble_uploaded_tree(
    dest_dir: Path,
    fields: dict[str, list[str]],
    saved_parts: list[tuple[Path, str]],
) -> Path:
    """Раскладывает потоково сохранённые части в итоговое дерево файлов и возвращает путь для импорта."""
    payload_root = dest_dir / "payload"
    payload_root.mkdir(parents=True, exist_ok=True)

    rel_paths_field = fields.get("paths") or fields.get("relative_paths") or []
    placed_files: list[Path] = []

    for idx, (temp_path, orig_filename) in enumerate(saved_parts):
        raw_rel = rel_paths_field[idx] if idx < len(rel_paths_field) and rel_paths_field[idx].strip() else orig_filename
        rel = sanitize_relative_path(raw_rel, f"file_{idx + 1}.bin")
        target = payload_root / rel

        # Гарантируем, что путь строго внутри payload_root
        resolved_root = payload_root.resolve()
        target_parent = target.parent
        target_parent.mkdir(parents=True, exist_ok=True)
        resolved_target = (target_parent.resolve() / target.name)
        try:
            resolved_target.relative_to(resolved_root)
        except ValueError:
            target = payload_root / sanitize_filename(target.name, f"file_{idx + 1}.bin")

        # Предотвращаем коллизию имён при загрузке нескольких файлов без путей
        if target.exists():
            stem = target.stem
            suffix = target.suffix
            counter = 1
            while target.exists():
                target = target.with_name(f"{stem}_{counter}{suffix}")
                counter += 1

        os.replace(safe_fs_path(temp_path), safe_fs_path(target))
        placed_files.append(target)

    if len(placed_files) == 1:
        return placed_files[0]

    # Если все файлы лежат внутри одной корневой папки (например ChatExport_2026/...), передаём её
    top_entries = list(payload_root.iterdir())
    if len(top_entries) == 1 and top_entries[0].is_dir():
        return top_entries[0]

    return payload_root


class ImportJobManager:
    """Потокобезопасный менеджер фоновых задач импорта."""

    MAX_FINISHED_JOBS = 200

    def __init__(self, db: ArchiveDB, media_store: MediaStore) -> None:
        self._db = db
        self._media_store = media_store
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._threads: list[threading.Thread] = []

    def _prune_finished_locked(self) -> None:
        finished = [
            (float(job.get("started_at") or 0.0), jid)
            for jid, job in self._jobs.items()
            if job.get("done")
        ]
        excess = len(finished) - self.MAX_FINISHED_JOBS
        if excess <= 0:
            return
        finished.sort(key=lambda item: item[0])
        for _ts, jid in finished[:excess]:
            self._jobs.pop(jid, None)

    def start_job(
        self,
        input_path: Path,
        source_hint: str | None = None,
        cleanup_dir: Path | None = None,
        options: dict[str, Any] | None = None,
    ) -> str:
        job_id = uuid.uuid4().hex[:12]
        initial = {
            "job_id": job_id,
            "stage": "starting",
            "current": 0,
            "total": None,
            "message": "Подготовка к импорту...",
            "done": False,
            "error": None,
            "error_code": None,
            "guide_key": None,
            "result": None,
            "started_at": time.time(),
        }
        with self._lock:
            self._prune_finished_locked()
            self._jobs[job_id] = initial

        def _on_progress(progress: ImportProgress) -> None:
            data = asdict(progress) if is_dataclass(progress) else dict(progress)  # type: ignore[arg-type]
            # Финальное состояние `done=True` выставляется только в _worker после завершения
            # операции и очистки временной папки, чтобы исключить гонки при опросе статуса.
            if data.get("done"):
                return
            with self._lock:
                job = self._jobs.get(job_id)
                if job is not None:
                    job.update(
                        {
                            "stage": data.get("stage", job["stage"]),
                            "current": data.get("current", job["current"]),
                            "total": data.get("total", job["total"]),
                            "message": data.get("message", job["message"]),
                        }
                    )

        def _worker() -> None:
            final_update: dict[str, Any] = {}
            try:
                summary = import_export(
                    self._db,
                    self._media_store,
                    input_path,
                    source_hint=source_hint or None,
                    progress_cb=_on_progress,
                    options=options,
                )
                added = int(summary.get("added", 0))
                dups = int(summary.get("duplicates", 0))
                chats_n = int(summary.get("chats", 0))
                media_n = int(summary.get("media_saved", 0))
                summary_msg = (
                    f"Готово! Обработано чатов: {chats_n}. "
                    f"Добавлено сообщений: {added}, пропущено дублей: {dups}, "
                    f"сохранено медиа: {media_n}."
                )
                final_update = {
                    "stage": "done",
                    "done": True,
                    "error": None,
                    "error_code": None,
                    "guide_key": None,
                    "result": summary,
                    "message": summary_msg,
                }
            except ExportFormatError as exc:
                final_update = {
                    "stage": "error",
                    "done": True,
                    "error": exc.user_message,
                    "error_code": _classify_import_error_code(exc),
                    "guide_key": exc.guide_key or exc.source_hint or "general",
                    "message": exc.user_message,
                }
            except Exception as exc:
                err_code = _classify_import_error_code(exc)
                err_text = (
                    "Недостаточно свободного места на диске для импорта."
                    if err_code == "error-space"
                    else f"Ошибка при импорте: {exc}"
                )
                final_update = {
                    "stage": "error",
                    "done": True,
                    "error": err_text,
                    "error_code": err_code,
                    "guide_key": "general",
                    "message": err_text,
                }
            finally:
                if cleanup_dir is not None:
                    shutil.rmtree(cleanup_dir, ignore_errors=True)
                with self._lock:
                    job = self._jobs.get(job_id)
                    if job is not None and final_update:
                        job.update(final_update)
                    self._prune_finished_locked()

        thread = threading.Thread(target=_worker, name=f"chatbk-import-{job_id}", daemon=True)
        with self._lock:
            self._threads = [t for t in self._threads if t.is_alive()]
            self._threads.append(thread)
        thread.start()
        return job_id

    def get_status(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            return dict(job)

    def wait_all(self, timeout: float = 5.0) -> None:
        deadline = time.time() + timeout
        with self._lock:
            threads = list(self._threads)
        for thread in threads:
            remaining = max(0.0, deadline - time.time())
            if thread.is_alive():
                thread.join(timeout=remaining)


class DownloadManager:
    """Хранит временные файлы экспорта для скачивания по одноразовому/временному токену."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, tuple[Path, str, Path | None, float]] = {}

    def register(self, file_path: Path, filename: str, cleanup_dir: Path | None = None) -> str:
        token = uuid.uuid4().hex
        with self._lock:
            self._purge_expired_locked()
            self._items[token] = (file_path, filename, cleanup_dir, time.time() + 1800.0)
        return token

    def get(self, token: str) -> tuple[Path, str] | None:
        with self._lock:
            self._purge_expired_locked()
            entry = self._items.get(token)
            if entry is None:
                return None
            file_path, filename, _, _ = entry
            if not file_path.is_file():
                return None
            return file_path, filename

    def _purge_expired_locked(self) -> None:
        now = time.time()
        expired = [tok for tok, (_, _, _, exp) in self._items.items() if exp < now]
        for tok in expired:
            _, _, cleanup_dir, _ = self._items.pop(tok)
            if cleanup_dir is not None:
                shutil.rmtree(cleanup_dir, ignore_errors=True)

    def cleanup_all(self) -> None:
        with self._lock:
            items = list(self._items.values())
            self._items.clear()
        for _, _, cleanup_dir, _ in items:
            if cleanup_dir is not None:
                shutil.rmtree(cleanup_dir, ignore_errors=True)


class _ChatBKHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        app_server: "ChatBKServer",
    ) -> None:
        self.app_server = app_server
        super().__init__(server_address, _ChatBKRequestHandler)

    def server_bind(self) -> None:
        """Bind socket without HTTPServer's blocking socket.getfqdn() DNS lookup."""
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


class _ChatBKRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _ChatBKHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Не засоряем консоль стандартными логами каждого запроса
        return

    @property
    def app(self) -> "ChatBKServer":
        return self.server.app_server

    def _send_bytes(
        self,
        status: int,
        data: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if extra_headers:
            for key, val in extra_headers.items():
                self.send_header(key, val)
        self.end_headers()
        if not head_only and data:
            self.wfile.write(data)

    def _send_json(self, status: int, payload: Any, head_only: bool = False) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(
            status,
            body,
            "application/json; charset=utf-8",
            extra_headers={"Cache-Control": "no-store"},
            head_only=head_only,
        )

    def _read_raw_body(self, max_bytes: int = MAX_JSON_BODY_BYTES) -> bytes:
        length = _parse_int_param(self.headers.get("Content-Length"), 0, minimum=0)
        if length > max_bytes:
            raise ValueError("Слишком большой размер тела запроса.")
        if length == 0:
            return b""
        return self.rfile.read(length)

    def _read_json_body(self) -> dict[str, Any]:
        raw = self._read_raw_body(MAX_JSON_BODY_BYTES)
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Некорректный JSON в теле запроса: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("Ожидался JSON-объект.")
        return data

    def _stream_file(
        self,
        file_path: Path,
        content_type: str | None = None,
        support_range: bool = False,
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        fs_path = safe_fs_path(file_path)
        if not fs_path.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Файл не найден."}, head_only=head_only)
            return

        file_size = fs_path.stat().st_size
        mime = content_type or guess_mime_type(file_path)
        headers: dict[str, str] = {
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        }
        if extra_headers:
            headers.update(extra_headers)

        range_header = self.headers.get("Range") if support_range else None
        if support_range:
            headers["Accept-Ranges"] = "bytes"

        if range_header:
            parsed_range = parse_range_header(range_header, file_size)
            if parsed_range is None:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = parsed_range
            length = end - start + 1
            self.send_response(HTTPStatus.PARTIAL_CONTENT)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            self.send_header("Content-Length", str(length))
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            if head_only:
                return
            with open(fs_path, "rb") as fp:
                fp.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fp.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(file_size))
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        if head_only:
            return
        with open(fs_path, "rb") as fp:
            while True:
                chunk = fp.read(CHUNK_SIZE)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def do_HEAD(self) -> None:
        self._dispatch("HEAD")

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        try:
            self._handle_request(method)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": f"Внутренняя ошибка сервера: {exc}"},
            )

    def _handle_request(self, method: str) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        raw_path = parsed.path
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        head_only = method == "HEAD"

        def qget(name: str, default: str | None = None) -> str | None:
            vals = query.get(name)
            return vals[0] if vals else default

        # --- Страница и статика ---
        if method in ("GET", "HEAD") and raw_path in ("/", "/index.html"):
            index_path = self.app.templates_dir / "index.html"
            if not index_path.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Шаблон index.html не найден."})
                return
            html_bytes = index_path.read_bytes()
            self._send_bytes(
                HTTPStatus.OK,
                html_bytes,
                "text/html; charset=utf-8",
                extra_headers={
                    "Content-Security-Policy": STRICT_CSP,
                    "Cache-Control": "no-store",
                },
                head_only=head_only,
            )
            return

        if method in ("GET", "HEAD") and raw_path.startswith("/static/"):
            rel = urllib.parse.unquote(raw_path[len("/static/"):]).lstrip("/")
            if not rel or "\x00" in rel or "\\" in rel:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Недопустимый путь к статическому файлу."})
                return
            parts = rel.split("/")
            if any(not part or part in (".", "..") or ":" in part for part in parts):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Недопустимый путь к статическому файлу."})
                return
            static_root = self.app.static_dir.resolve()
            candidate = (static_root / Path(*parts)).resolve()
            try:
                candidate.relative_to(static_root)
            except ValueError:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Доступ запрещён."})
                return
            if candidate == static_root:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Доступ запрещён."})
                return
            self._stream_file(
                candidate,
                support_range=False,
                extra_headers={"Cache-Control": "no-cache"},
                head_only=head_only,
            )
            return

        # --- Медиа с поддержкой Range 206 ---
        if method in ("GET", "HEAD") and raw_path.startswith("/media/"):
            relpath = urllib.parse.unquote(raw_path[len("/media/"):]).lstrip("/")
            if not relpath:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Не указан путь к медиафайлу."})
                return
            try:
                resolved = self.app.media_store.resolve_path(relpath)
            except ValueError:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Недопустимый путь к медиафайлу."})
                return
            self._stream_file(
                resolved,
                support_range=True,
                extra_headers={"Cache-Control": "private, max-age=31536000, immutable"},
                head_only=head_only,
            )
            return

        if method in ("GET", "HEAD") and raw_path.startswith("/phone/"):
            accept_hdr = (self.headers.get("Accept") or "").lower()
            if "text/html" in accept_hdr:
                html_bytes = self.app.phone_transfer.render_expired_html().encode("utf-8")
                self._send_bytes(
                    HTTPStatus.FORBIDDEN,
                    html_bytes,
                    "text/html; charset=utf-8",
                    extra_headers={
                        "Content-Security-Policy": STRICT_CSP,
                        "Cache-Control": "no-store",
                    },
                    head_only=head_only,
                )
                return

        # --- API: статус ---
        if method == "GET" and raw_path == "/api/status":
            self._send_json(
                HTTPStatus.OK,
                {
                    "version": getattr(chatbk, "__version__", "0.1.0"),
                    "data_dir": str(self.app.data_dir),
                    "offline": True,
                    "platforms_count": len(self.app.db.list_all_platforms()),
                    "sync": self.app.scheduler.get_status(),
                    "secret_backend": self.app.secret_store.backend_name(),
                    "stats": self.app.db.get_overview_stats(),
                    "imports": self.app.db.get_imports_history(),
                },
            )
            return

        # --- API: главная («В этот день» и обзор архива) ---
        if method == "GET" and raw_path == "/api/home":
            self._send_json(
                HTTPStatus.OK,
                self.app.db.get_home_overview(
                    data_dir=self.app.data_dir,
                    scheduler_status=self.app.scheduler.get_status(),
                ),
            )
            return

        # --- API: платформы (встроенные + пользовательские) ---
        if method == "GET" and raw_path == "/api/platforms":
            self._send_json(
                HTTPStatus.OK,
                {"platforms": self.app.db.list_all_platforms()},
            )
            return

        if method == "POST" and raw_path == "/api/platforms":
            body = self._read_json_body()
            display_name = str(body.get("display_name") or "").strip()
            if not display_name:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Укажите название источника (display_name)."})
                return
            raw_slug = str(body.get("slug") or "").strip() or slugify_custom_name(display_name)
            platform = self.app.db.upsert_custom_platform(
                raw_slug,
                display_name,
                short_label=str(body.get("short_label") or "").strip() or None,
                color_light=str(body.get("color_light") or "#5b5f66"),
                color_dark=str(body.get("color_dark") or "#b0b4bc"),
                category=str(body.get("category") or "other"),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "platform": platform})
            return

        if method == "DELETE" and raw_path.startswith("/api/platforms/"):
            slug = urllib.parse.unquote(raw_path[len("/api/platforms/"):]).strip("/")
            if not slug:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Не указан идентификатор платформы."})
                return
            if not self.app.db.delete_custom_platform(slug):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Пользовательская платформа не найдена."})
                return
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        # --- API: галерея медиа ---
        if method == "GET" and raw_path == "/api/media-gallery":
            target_id = (qget("target_id") or "").strip() or None
            if target_id and target_id.lower() == "all":
                target_id = None
            source = _parse_source_param(qget("source"))
            kind = (qget("kind") or "all").strip().lower() or "all"
            offset = _parse_int_param(qget("offset"), 0, minimum=0)
            limit = _parse_int_param(qget("limit"), 60, minimum=1, maximum=200)
            result = self.app.db.get_media_gallery(
                target_id=target_id,
                kind=kind,
                offset=offset,
                limit=limit,
                source=source,
            )
            self._send_json(HTTPStatus.OK, result)
            return

        # --- API: подборки избранного ---
        if method == "GET" and raw_path == "/api/favorites/collections":
            self._send_json(
                HTTPStatus.OK,
                {"collections": self.app.db.list_favorite_collections()},
            )
            return

        if method == "POST" and raw_path == "/api/favorites/collections":
            body = self._read_json_body()
            name = str(body.get("name") or "").strip()
            if not name:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Укажите название подборки."})
                return
            collection = self.app.db.create_favorite_collection(name)
            self._send_json(HTTPStatus.OK, {"ok": True, "collection": collection})
            return

        if method == "DELETE" and raw_path.startswith("/api/favorites/collections/"):
            raw_cid = urllib.parse.unquote(raw_path[len("/api/favorites/collections/"):]).strip("/")
            try:
                coll_id = int(raw_cid)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный ID подборки."})
                return
            if not self.app.db.delete_favorite_collection(coll_id):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Подборка не найдена."})
                return
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        # --- API: избранные сообщения ---
        if method == "GET" and raw_path == "/api/favorites":
            offset = _parse_int_param(qget("offset"), 0, minimum=0)
            limit = _parse_int_param(qget("limit"), 100, minimum=1, maximum=500)
            collection_id = _parse_optional_int(qget("collection_id"))
            fav_res = self.app.db.list_favorites(
                offset=offset,
                limit=limit,
                collection_id=collection_id,
            )
            fav_res["collections"] = self.app.db.list_favorite_collections()
            self._send_json(HTTPStatus.OK, fav_res)
            return

        if method == "POST" and raw_path == "/api/favorites":
            body = self._read_json_body()
            raw_mid = body.get("msg_id")
            try:
                msg_id = int(raw_mid)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный ID сообщения."})
                return
            if msg_id <= 0:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный ID сообщения."})
                return
            raw_note = body.get("note", "")
            note = "" if raw_note is None else str(raw_note)
            if "collection_id" in body:
                coll_val = body.get("collection_id")
                coll_id = int(coll_val) if coll_val not in (None, "") else None
                ok = self.app.db.add_favorite(msg_id, note=note, collection_id=coll_id)
                resp_doc: dict[str, Any] = {
                    "ok": True,
                    "msg_id": msg_id,
                    "is_favorite": True,
                    "collection_id": coll_id,
                }
            else:
                ok = self.app.db.add_favorite(msg_id, note=note)
                resp_doc = {"ok": True, "msg_id": msg_id, "is_favorite": True}
            if not ok:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Сообщение не найдено."})
                return
            self._send_json(HTTPStatus.OK, resp_doc)
            return

        if method == "POST" and raw_path.startswith("/api/favorites/"):
            raw_mid = urllib.parse.unquote(raw_path[len("/api/favorites/"):]).strip("/")
            try:
                msg_id = int(raw_mid)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный ID сообщения."})
                return
            if msg_id <= 0:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный ID сообщения."})
                return
            body = self._read_json_body()
            raw_note = body.get("note", "")
            note = "" if raw_note is None else str(raw_note)
            if "collection_id" in body:
                coll_val = body.get("collection_id")
                coll_id = int(coll_val) if coll_val not in (None, "") else None
                ok = self.app.db.add_favorite(msg_id, note=note, collection_id=coll_id)
                resp_doc = {
                    "ok": True,
                    "msg_id": msg_id,
                    "is_favorite": True,
                    "collection_id": coll_id,
                }
            else:
                ok = self.app.db.add_favorite(msg_id, note=note)
                resp_doc = {"ok": True, "msg_id": msg_id, "is_favorite": True}
            if not ok:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Сообщение не найдено."})
                return
            self._send_json(HTTPStatus.OK, resp_doc)
            return

        if method in ("PUT", "PATCH") and raw_path.startswith("/api/favorites/"):
            raw_mid = urllib.parse.unquote(raw_path[len("/api/favorites/"):]).strip("/")
            try:
                msg_id = int(raw_mid)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный ID сообщения."})
                return
            if msg_id <= 0:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный ID сообщения."})
                return
            body = self._read_json_body()
            upd_kwargs: dict[str, Any] = {}
            if "note" in body:
                upd_kwargs["note"] = "" if body.get("note") is None else str(body.get("note"))
            coll_id_out: int | None = None
            if "collection_id" in body:
                coll_val = body.get("collection_id")
                coll_id_out = int(coll_val) if coll_val not in (None, "") else None
                upd_kwargs["collection_id"] = coll_id_out
            if not self.app.db.update_favorite(msg_id, **upd_kwargs):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Закладка не найдена."})
                return
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "msg_id": msg_id, "collection_id": coll_id_out},
            )
            return

        if method == "DELETE" and raw_path.startswith("/api/favorites/"):
            raw_mid = urllib.parse.unquote(raw_path[len("/api/favorites/"):]).strip("/")
            try:
                msg_id = int(raw_mid)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный ID сообщения."})
                return
            if msg_id <= 0:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный ID сообщения."})
                return
            self.app.db.remove_favorite(msg_id)
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "msg_id": msg_id, "is_favorite": False},
            )
            return

        # --- API: предпросмотр CSV / TSV / JSON / JSONL перед маппингом ---
        if method == "POST" and raw_path == "/api/import/preview":
            content_type = self.headers.get("Content-Type", "")
            boundary = _extract_boundary(content_type)
            if boundary:
                content_length = _parse_int_param(self.headers.get("Content-Length"), -1, minimum=-1)
                if content_length <= 0:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Пустой запрос предпросмотра."})
                    return
                temp_dir = Path(tempfile.mkdtemp(prefix="chatbk_preview_", dir=self.app.temp_root))
                try:
                    fields, saved_parts = parse_multipart_stream(
                        self.rfile, content_length, boundary, temp_dir
                    )
                    if not saved_parts:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Файл для предпросмотра не передан."})
                        return
                    temp_file, orig_name = saved_parts[0]
                    named_path = temp_dir / sanitize_filename(orig_name, "preview.csv")
                    os.replace(safe_fs_path(temp_file), safe_fs_path(named_path))
                    delim_vals = fields.get("delimiter")
                    delimiter = delim_vals[0] if delim_vals and delim_vals[0] else None
                    preview = preview_tabular_or_json(named_path, delimiter=delimiter)
                except ExportFormatError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": exc.user_message})
                    return
                finally:
                    shutil.rmtree(temp_dir, ignore_errors=True)
                self._send_json(HTTPStatus.OK, preview)
                return

            body = self._read_json_body()
            raw_local_path = str(body.get("path") or "").strip()
            if len(raw_local_path) >= 2 and raw_local_path[0] == raw_local_path[-1] and raw_local_path[0] in ('"', "'"):
                raw_local_path = raw_local_path[1:-1].strip()
            if not raw_local_path:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Укажите путь к файлу для предпросмотра."})
                return
            local_path = Path(raw_local_path).expanduser()
            if not safe_fs_path(local_path).is_file():
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Файл не найден: {raw_local_path}"})
                return
            delimiter = str(body.get("delimiter") or "") or None
            try:
                preview = preview_tabular_or_json(local_path, delimiter=delimiter)
            except ExportFormatError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": exc.user_message})
                return
            self._send_json(HTTPStatus.OK, preview)
            return

        # --- API: импорт загрузкой (multipart streaming) ---
        if method == "POST" and raw_path == "/api/import/upload":
            content_type = self.headers.get("Content-Type", "")
            boundary = _extract_boundary(content_type)
            if not boundary:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {
                        "error": "Ожидался multipart/form-data с файлами экспорта.",
                        "guide_key": "general",
                    },
                )
                return
            content_length = _parse_int_param(self.headers.get("Content-Length"), -1, minimum=-1)
            if content_length <= 0:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {
                        "error": "Пустой запрос загрузки. Выберите файл или папку с экспортом.",
                        "guide_key": "general",
                    },
                )
                return

            temp_dir = Path(tempfile.mkdtemp(prefix="chatbk_upload_", dir=self.app.temp_root))
            try:
                fields, saved_parts = parse_multipart_stream(
                    self.rfile,
                    content_length,
                    boundary,
                    temp_dir,
                )
                if not saved_parts:
                    shutil.rmtree(temp_dir, ignore_errors=True)
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "error": "Не получено ни одного файла для импорта.",
                            "guide_key": "general",
                        },
                    )
                    return

                input_path = _assemble_uploaded_tree(temp_dir, fields, saved_parts)
                source_hint_list = fields.get("source_hint")
                source_hint = source_hint_list[0].strip() if source_hint_list else None
                if source_hint in ("", "auto", "null"):
                    source_hint = None
                import_options = _extract_import_options_from_fields(fields)

                job_id = self.app.jobs.start_job(
                    input_path=input_path,
                    source_hint=source_hint,
                    cleanup_dir=temp_dir,
                    options=import_options,
                )
            except Exception:
                shutil.rmtree(temp_dir, ignore_errors=True)
                raise

            self._send_json(HTTPStatus.OK, {"job_id": job_id})
            return

        # --- API: импорт локального пути (zero-copy) ---
        if method == "POST" and raw_path == "/api/import/path":
            body = self._read_json_body()
            raw_local_path = str(body.get("path") or "").strip()
            # Снимаем обрамляющие кавычки (частый случай после «Копировать как путь» в Windows)
            if len(raw_local_path) >= 2 and raw_local_path[0] == raw_local_path[-1] and raw_local_path[0] in ('"', "'"):
                raw_local_path = raw_local_path[1:-1].strip()
            if not raw_local_path:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "Укажите путь к файлу или папке экспорта.", "guide_key": "general"},
                )
                return
            local_path = Path(raw_local_path).expanduser()
            if not safe_fs_path(local_path).exists():
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {
                        "error": f"Путь не найден на диске: {raw_local_path}",
                        "guide_key": "general",
                    },
                )
                return
            source_hint = body.get("source_hint")
            if isinstance(source_hint, str):
                source_hint = source_hint.strip() or None
                if source_hint in ("auto", "null"):
                    source_hint = None
            else:
                source_hint = None
            import_options = _extract_import_options_from_json(body)

            job_id = self.app.jobs.start_job(
                input_path=local_path,
                source_hint=source_hint,
                cleanup_dir=None,
                options=import_options,
            )
            self._send_json(HTTPStatus.OK, {"job_id": job_id})
            return

        # --- API: статус задачи импорта ---
        if method == "GET" and raw_path.startswith("/api/import/status/"):
            job_id = urllib.parse.unquote(raw_path[len("/api/import/status/"):]).strip("/")
            status_obj = self.app.jobs.get_status(job_id)
            if status_obj is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Задача импорта не найдена."})
                return
            self._send_json(HTTPStatus.OK, status_obj)
            return

        # --- API: приём экспортов с телефона по локальному Wi-Fi (QR) ---
        if method == "GET" and raw_path == "/api/phone/status":
            self._send_json(HTTPStatus.OK, self.app.phone_transfer.get_status())
            return

        if method == "POST" and raw_path == "/api/phone/start":
            body = self._read_json_body()
            raw_ip = body.get("ip")
            ip: str | None = None
            if raw_ip is not None:
                if not isinstance(raw_ip, str):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Поле ip должно быть строкой."})
                    return
                candidate_ip = raw_ip.strip()
                if candidate_ip:
                    try:
                        ip = str(ipaddress.IPv4Address(candidate_ip))
                    except ipaddress.AddressValueError:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"error": f"Некорректный IPv4-адрес: {candidate_ip}"},
                        )
                        return

            raw_ttl = body.get("ttl_seconds")
            ttl_seconds = 900
            if raw_ttl is not None:
                if isinstance(raw_ttl, bool):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректное значение ttl_seconds."})
                    return
                try:
                    ttl_seconds = int(raw_ttl)
                except (TypeError, ValueError):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "Поле ttl_seconds должно быть целым числом."},
                    )
                    return
                if ttl_seconds < 1 or ttl_seconds > 86400:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "Параметр ttl_seconds должен быть от 1 до 86400 секунд."},
                    )
                    return

            status_obj = self.app.phone_transfer.start(ip=ip, ttl_seconds=ttl_seconds)
            self._send_json(HTTPStatus.OK, status_obj)
            return

        if method == "POST" and raw_path == "/api/phone/stop":
            status_obj = self.app.phone_transfer.stop()
            self._send_json(HTTPStatus.OK, status_obj)
            return

        if method == "POST" and raw_path == "/api/phone/select-ip":
            body = self._read_json_body()
            raw_ip = body.get("ip")
            if not isinstance(raw_ip, str) or not raw_ip.strip():
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Укажите IPv4-адрес."})
                return
            candidate_ip = raw_ip.strip()
            try:
                valid_ip = str(ipaddress.IPv4Address(candidate_ip))
            except ipaddress.AddressValueError:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": f"Некорректный IPv4-адрес: {candidate_ip}"},
                )
                return
            status_obj = self.app.phone_transfer.select_ip(valid_ip)
            self._send_json(HTTPStatus.OK, status_obj)
            return

        # --- API: список чатов ---
        if method == "GET" and raw_path == "/api/chats":
            source = _parse_source_param(qget("source"))
            self._send_json(
                HTTPStatus.OK,
                {
                    "chats": self.app.db.list_chats(source=source),
                    "raw_chats": self.app.db.list_raw_chats(source=source),
                },
            )
            return

        # --- API: список авторов по всему архиву или конкретному чату ---
        if method == "GET" and raw_path == "/api/authors":
            target_id = qget("target_id") or None
            self._send_json(HTTPStatus.OK, {"authors": self.app.db.list_authors(target_id)})
            return

        # --- API: подресурсы чата /api/chats/<target_id>/... ---
        if method == "GET" and raw_path.startswith("/api/chats/"):
            tail = raw_path[len("/api/chats/"):]
            parts = tail.split("/")
            if len(parts) == 2:
                target_id = urllib.parse.unquote(parts[0])
                action = parts[1]

                if action == "messages":
                    if self.app.db.get_chat(target_id) is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Чат не найден."})
                        return
                    offset = _parse_int_param(qget("offset"), 0, minimum=0)
                    limit = _parse_int_param(qget("limit"), 100, minimum=1, maximum=500)
                    around = _parse_optional_int(qget("around"))
                    result = self.app.db.get_messages(
                        target_id,
                        offset=offset,
                        limit=limit,
                        around_msg_id=around,
                    )
                    self._send_json(HTTPStatus.OK, result)
                    return

                if action == "authors":
                    if target_id.lower() == "all":
                        self._send_json(HTTPStatus.OK, {"authors": self.app.db.list_authors(None)})
                        return
                    if self.app.db.get_chat(target_id) is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Чат не найден."})
                        return
                    self._send_json(HTTPStatus.OK, {"authors": self.app.db.list_authors(target_id)})
                    return

                if action == "timeline":
                    is_all = target_id.lower() == "all"
                    if not is_all and self.app.db.get_chat(target_id) is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Чат не найден."})
                        return
                    year_param = _parse_optional_int(qget("year"))
                    include_days = _parse_bool_param(qget("include_days"), default=False)
                    self._send_json(
                        HTTPStatus.OK,
                        self.app.db.get_chat_timeline(
                            "all" if is_all else target_id,
                            year=year_param,
                            include_days=include_days,
                        ),
                    )
                    return

                if action == "stats":
                    is_all = target_id.lower() == "all"
                    if not is_all and self.app.db.get_chat(target_id) is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Чат не найден."})
                        return
                    try:
                        from chatbk.core.stats import compute_chat_stats
                    except ImportError:
                        self._send_json(
                            HTTPStatus.NOT_IMPLEMENTED,
                            {"error": "Модуль статистики ещё не подключён."},
                        )
                        return
                    source = _parse_source_param(qget("source"))
                    stats_data = compute_chat_stats(
                        self.app.db,
                        "all" if is_all else target_id,
                        source=source,
                    )
                    self._send_json(HTTPStatus.OK, stats_data)
                    return

        # --- API: итоги года ---
        if method == "GET" and raw_path == "/api/year-summary":
            from chatbk.core.year_summary import available_years, compute_year_summary, default_year

            years = available_years(self.app.db)
            known = {item["year"] for item in years}
            year = _parse_optional_int(qget("year")) or default_year(years)
            if year is not None and year not in known:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"За {year} год переписки нет."})
                return
            summary = None
            if year is not None:
                with_names = _parse_bool_param(qget("names"), default=False)
                summary = compute_year_summary(self.app.db, year, include_names=with_names)
            self._send_json(HTTPStatus.OK, {"years": years, "summary": summary})
            return

        # --- API: полнотекстовый поиск ---
        if method == "GET" and raw_path == "/api/search":
            q = qget("q", "") or ""
            target_id = (qget("target_id") or "").strip() or None
            source = _parse_source_param(qget("source"))
            author = (qget("author") or "").strip() or None
            date_from = _parse_date_param(qget("date_from"), is_end=False)
            date_to = _parse_date_param(qget("date_to"), is_end=True)
            filter_type = (qget("type") or "").strip() or None
            if filter_type == "all":
                filter_type = None
            offset = _parse_int_param(qget("offset"), 0, minimum=0)
            limit = _parse_int_param(qget("limit"), 50, minimum=1, maximum=200)
            result = self.app.db.search_messages(
                query=q,
                target_id=target_id,
                author=author,
                date_from=date_from,
                date_to=date_to,
                filter_type=filter_type,
                offset=offset,
                limit=limit,
                source=source,
            )
            self._send_json(HTTPStatus.OK, result)
            return

        # --- API: склейка чатов ---
        if method == "GET" and raw_path == "/api/merge/suggestions":
            self._send_json(HTTPStatus.OK, {"suggestions": suggest_merges(self.app.db)})
            return

        if method == "POST" and raw_path == "/api/merge":
            body = self._read_json_body()
            raw_ids = body.get("chat_ids")
            title = str(body.get("title") or "").strip()
            author_mapping = body.get("author_mapping")

            if not isinstance(raw_ids, list) or len(raw_ids) < 2:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "Выберите как минимум два чата для объединения."},
                )
                return
            try:
                chat_ids = [int(cid) for cid in raw_ids]
            except (TypeError, ValueError):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректные идентификаторы чатов."})
                return
            if not title:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "Укажите название для объединённого чата."},
                )
                return

            clean_mapping: list[dict[str, str]] | None = None
            if isinstance(author_mapping, list):
                clean_mapping = []
                for item in author_mapping:
                    if not isinstance(item, dict):
                        continue
                    src = str(item.get("source") or "").strip()
                    orig = str(item.get("original_author") or "").strip()
                    canon = str(item.get("canonical_author") or "").strip()
                    if src and orig and canon:
                        clean_mapping.append(
                            {
                                "source": src,
                                "original_author": orig,
                                "canonical_author": canon,
                            }
                        )

            group_id = merge_chats(
                self.app.db,
                chat_ids=chat_ids,
                title=title,
                author_mapping=clean_mapping,
            )
            self._send_json(
                HTTPStatus.OK,
                {"group_id": group_id, "target_id": f"g:{group_id}"},
            )
            return

        if method == "DELETE" and raw_path.startswith("/api/merge/"):
            raw_gid = urllib.parse.unquote(raw_path[len("/api/merge/"):]).strip("/")
            if raw_gid.startswith("g:"):
                raw_gid = raw_gid[2:]
            try:
                group_id = int(raw_gid)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный ID группы."})
                return
            unmerge_group(self.app.db, group_id)
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        # --- API: экспорт портативного архива (Stage 5) ---
        if method == "POST" and raw_path == "/api/export/portable":
            try:
                from chatbk.export.portable import export_portable_archive
            except ImportError:
                self._send_json(
                    HTTPStatus.NOT_IMPLEMENTED,
                    {"error": "Модуль портативного экспорта ещё не подключён."},
                )
                return

            body = self._read_json_body()
            target_ids = body.get("target_ids")
            if target_ids is not None and not isinstance(target_ids, list):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Поле target_ids должно быть списком."})
                return
            as_zip = bool(body.get("as_zip", True))
            raw_out_dir = body.get("output_dir")
            out_dir_str = str(raw_out_dir).strip() if raw_out_dir else ""
            if len(out_dir_str) >= 2 and out_dir_str[0] == out_dir_str[-1] and out_dir_str[0] in ('"', "'"):
                out_dir_str = out_dir_str[1:-1].strip()

            cleanup_dir: Path | None = None
            if out_dir_str:
                out_dir = Path(out_dir_str).expanduser()
                out_dir.mkdir(parents=True, exist_ok=True)
            else:
                cleanup_dir = Path(tempfile.mkdtemp(prefix="chatbk_portable_", dir=self.app.temp_root))
                out_dir = cleanup_dir

            try:
                export_res = export_portable_archive(
                    self.app.db,
                    self.app.media_store,
                    out_dir,
                    target_ids=target_ids,
                    as_zip=as_zip,
                )
            except Exception:
                if cleanup_dir is not None:
                    shutil.rmtree(cleanup_dir, ignore_errors=True)
                raise

            res_path: Path | None = None
            if isinstance(export_res, (str, Path)):
                res_path = Path(export_res)
            elif isinstance(export_res, dict):
                for k in ("zip_path", "path", "output_path", "archive_path"):
                    if export_res.get(k):
                        res_path = Path(export_res[k])
                        break

            if cleanup_dir is not None and res_path is not None and res_path.is_file():
                dl_name = res_path.name if res_path.suffix else "ЧатБК_архив.zip"
                token = self.app.downloads.register(res_path, dl_name, cleanup_dir=cleanup_dir)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "download_url": f"/api/download/{token}",
                        "filename": dl_name,
                        "path": str(res_path),
                    },
                )
                return

            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "path": str(res_path or out_dir),
                    "output_path": str(res_path or out_dir),
                    "result": export_res if isinstance(export_res, dict) else {"path": str(res_path or out_dir)},
                },
            )
            return

        # --- API: скачивание сгенерированного архива по токену ---
        if method in ("GET", "HEAD") and raw_path.startswith("/api/download/"):
            token = urllib.parse.unquote(raw_path[len("/api/download/"):]).strip("/")
            found = self.app.downloads.get(token)
            if found is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Ссылка для скачивания устарела или не найдена."})
                return
            file_path, filename = found
            self._stream_file(
                file_path,
                support_range=False,
                extra_headers={
                    "Content-Disposition": make_content_disposition(filename),
                    "Cache-Control": "no-store",
                },
                head_only=head_only,
            )
            return

        # --- API: экспорт одного чата в TXT / CSV / PDF (Stage 5) ---
        if method == "GET" and raw_path.startswith("/api/export/chat/"):
            target_id = urllib.parse.unquote(raw_path[len("/api/export/chat/"):]).strip("/")
            fmt = (qget("format") or "txt").strip().lower()
            if fmt not in ("txt", "csv", "pdf"):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "Неподдерживаемый формат. Доступны: txt, csv, pdf."},
                )
                return
            chat = self.app.db.get_chat(target_id)
            if chat is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Чат не найден."})
                return

            exporter_fn = self._resolve_chat_exporter(fmt)
            if exporter_fn is None:
                self._send_json(
                    HTTPStatus.NOT_IMPLEMENTED,
                    {"error": f"Модуль экспорта в {fmt.upper()} ещё не подключён."},
                )
                return

            chat_title = sanitize_filename(str(chat.get("title") or "chat"), "chat")
            filename = f"{chat_title}.{fmt}"
            tmp_dir = Path(tempfile.mkdtemp(prefix="chatbk_export_", dir=self.app.temp_root))
            out_path = tmp_dir / filename
            try:
                self._invoke_chat_exporter(exporter_fn, target_id, out_path)
                if not out_path.is_file():
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "Экспортёр не создал итоговый файл."},
                    )
                    return
                self._stream_file(
                    out_path,
                    content_type=EXTRA_MIME_TYPES.get(f".{fmt}"),
                    support_range=False,
                    extra_headers={
                        "Content-Disposition": make_content_disposition(filename),
                        "Cache-Control": "no-store",
                    },
                )
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            return

        # --- API: экспорт избранного в PDF-книгу ---
        if method == "GET" and raw_path == "/api/export/favorites/pdf":
            try:
                from chatbk.export.pdf import export_favorites_pdf
            except ImportError:
                self._send_json(
                    HTTPStatus.NOT_IMPLEMENTED,
                    {"error": "Модуль экспорта избранного в PDF недоступен."},
                )
                return

            collection_id = _parse_optional_int(qget("collection_id"))
            title = (qget("title") or "").strip() or None
            base_name = sanitize_filename(title or "Избранное", "favorites")
            if collection_id is not None and title is None:
                colls = {c["id"]: c["name"] for c in self.app.db.list_favorite_collections()}
                if collection_id in colls:
                    base_name = sanitize_filename(f"Избранное_{colls[collection_id]}", "favorites")
            filename = f"{base_name}.pdf"
            tmp_dir = Path(tempfile.mkdtemp(prefix="chatbk_favpdf_", dir=self.app.temp_root))
            out_path = tmp_dir / filename
            try:
                export_favorites_pdf(
                    self.app.db,
                    out_path,
                    collection_id=collection_id,
                    title=title,
                )
                self._stream_file(
                    out_path,
                    content_type="application/pdf",
                    support_range=False,
                    extra_headers={
                        "Content-Disposition": make_content_disposition(filename),
                        "Cache-Control": "no-store",
                    },
                )
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            return

        # --- API: коннекторы, подключения, планировщик и вебхуки ---
        if method == "GET" and raw_path == "/api/connectors":
            self._send_json(
                HTTPStatus.OK,
                {
                    "connectors": list_connector_capabilities(),
                    "secret_backend": self.app.secret_store.backend_name(),
                },
            )
            return

        if method == "GET" and raw_path == "/api/connections":
            self._send_json(
                HTTPStatus.OK,
                {
                    "scheduler": self.app.scheduler.get_status(),
                    "connections": self.app.scheduler.list_connections_dto(base_url=self.app.url),
                    "secret_backend": self.app.secret_store.backend_name(),
                },
            )
            return

        if method == "POST" and raw_path == "/api/connections":
            body = self._read_json_body()
            connector_type = str(body.get("connector_type") or "").strip().lower()
            if not has_connector(connector_type):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": f"Неизвестный тип подключения: {connector_type or '(пусто)'}."},
                )
                return
            connector = get_connector(connector_type)
            name = str(body.get("name") or "").strip()
            if not name:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Укажите название подключения."})
                return
            platform = normalize_platform_slug(str(body.get("platform") or connector.platform))
            enabled = bool(body.get("enabled", True))
            schedule_minutes = max(0, int(body.get("schedule_minutes") or 0))
            raw_config = body.get("config") if isinstance(body.get("config"), dict) else {}
            safe_config = {
                str(k): v
                for k, v in raw_config.items()
                if not any(tok in str(k).lower() for tok in ("token", "secret", "password", "api_hash"))
            }

            raw_secrets = body.get("secrets") if isinstance(body.get("secrets"), dict) else {}
            clean_secrets = {
                str(k): v
                for k, v in raw_secrets.items()
                if v is not None and str(v).strip() != ""
            }
            secret_ref: str | None = None
            if clean_secrets:
                secret_ref = self.app.secret_store.set_secret(None, clean_secrets)

            auth_state = "unauthenticated" if connector_type == "telegram_mtproto" else "ready"
            next_run_at = (
                (datetime.now(timezone.utc) + timedelta(minutes=schedule_minutes)).isoformat()
                if (enabled and schedule_minutes > 0)
                else None
            )
            row = self.app.db.create_connection(
                platform,
                connector_type,
                name,
                enabled=enabled,
                schedule_minutes=schedule_minutes,
                config=safe_config,
                secret_ref=secret_ref,
                auth_state=auth_state,
                next_run_at=next_run_at,
            )
            dto = self.app.scheduler.get_connection_dto(row["id"], base_url=self.app.url)
            self._send_json(HTTPStatus.OK, {"ok": True, "connection": dto})
            return

        if raw_path.startswith("/api/connections/"):
            tail = raw_path[len("/api/connections/"):].strip("/")
            parts = [urllib.parse.unquote(p) for p in tail.split("/") if p]
            if len(parts) == 1:
                try:
                    conn_id = int(parts[0])
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный ID подключения."})
                    return

                if method in ("PUT", "PATCH"):
                    existing = self.app.db.get_connection(conn_id)
                    if existing is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Подключение не найдено."})
                        return
                    body = self._read_json_body()
                    upd: dict[str, Any] = {}
                    if "name" in body:
                        upd["name"] = str(body.get("name") or "").strip()
                    if "enabled" in body:
                        upd["enabled"] = bool(body.get("enabled"))
                    if "schedule_minutes" in body:
                        upd["schedule_minutes"] = max(0, int(body.get("schedule_minutes") or 0))
                    if "config" in body and isinstance(body.get("config"), dict):
                        upd["config"] = {
                            str(k): v
                            for k, v in body["config"].items()
                            if not any(
                                tok in str(k).lower()
                                for tok in ("token", "secret", "password", "api_hash")
                            )
                        }

                    raw_secrets = body.get("secrets")
                    if isinstance(raw_secrets, dict):
                        non_empty = {
                            str(k): v
                            for k, v in raw_secrets.items()
                            if v is not None and str(v).strip() != ""
                        }
                        if non_empty:
                            prev_ref = existing.get("secret_ref")
                            merged = dict(self.app.secret_store.get_secret(prev_ref) or {})
                            merged.update(non_empty)
                            new_ref = self.app.secret_store.set_secret(prev_ref, merged)
                            upd["secret_ref"] = new_ref

                    eff_enabled = upd.get("enabled", existing["enabled"])
                    eff_sched = upd.get("schedule_minutes", existing["schedule_minutes"])
                    if "enabled" in upd or "schedule_minutes" in upd:
                        upd["next_run_at"] = (
                            (datetime.now(timezone.utc) + timedelta(minutes=int(eff_sched))).isoformat()
                            if (eff_enabled and int(eff_sched) > 0)
                            else None
                        )

                    self.app.db.update_connection(conn_id, **upd)
                    dto = self.app.scheduler.get_connection_dto(conn_id, base_url=self.app.url)
                    self._send_json(HTTPStatus.OK, {"ok": True, "connection": dto})
                    return

                if method == "DELETE":
                    existing = self.app.db.get_connection(conn_id)
                    if existing is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Подключение не найдено."})
                        return
                    if existing.get("secret_ref"):
                        self.app.secret_store.delete_secret(existing["secret_ref"])
                    self.app.db.delete_connection(conn_id)
                    self._send_json(HTTPStatus.OK, {"ok": True})
                    return

            elif len(parts) == 2 and method == "POST":
                try:
                    conn_id = int(parts[0])
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный ID подключения."})
                    return
                action = parts[1].lower()
                if self.app.db.get_connection(conn_id) is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Подключение не найдено."})
                    return

                if action == "test":
                    self._send_json(HTTPStatus.OK, self.app.scheduler.test_connection(conn_id))
                    return
                if action == "sync":
                    run_id = self.app.scheduler.trigger_connection(conn_id, trigger="manual")
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "run_id": run_id, "connection_id": conn_id},
                    )
                    return
                if action == "auth":
                    body = self._read_json_body()
                    self._send_json(HTTPStatus.OK, self.app.scheduler.auth_connection(conn_id, body))
                    return

        if method == "GET" and raw_path == "/api/sync/runs":
            conn_id = _parse_optional_int(qget("connection_id"))
            limit = _parse_int_param(qget("limit"), 50, minimum=1, maximum=500)
            self._send_json(
                HTTPStatus.OK,
                {"runs": self.app.db.list_sync_runs(connection_id=conn_id, limit=limit)},
            )
            return

        if method == "POST" and raw_path == "/api/sync/scheduler":
            body = self._read_json_body()
            action = str(body.get("action") or "").strip().lower()
            if action == "pause":
                self.app.scheduler.pause()
                self._send_json(HTTPStatus.OK, {"ok": True, "paused": True})
                return
            if action == "resume":
                self.app.scheduler.resume()
                self._send_json(HTTPStatus.OK, {"ok": True, "paused": False})
                return
            if action == "sync_all":
                triggered = self.app.scheduler.trigger_all_enabled()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "paused": self.app.scheduler.is_paused(),
                        "triggered_ids": triggered,
                    },
                )
                return
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "Допустимые действия планировщика: pause, resume, sync_all."},
            )
            return

        if method == "POST" and raw_path.startswith("/api/webhooks/"):
            raw_cid = urllib.parse.unquote(raw_path[len("/api/webhooks/"):]).strip("/")
            try:
                conn_id = int(raw_cid)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный ID подключения."})
                return
            if self.app.db.get_connection(conn_id) is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Подключение Webhook не найдено."})
                return
            raw_payload = self._read_raw_body(MAX_JSON_BODY_BYTES)
            token = self.headers.get("X-ChatBK-Token") or self.headers.get("Authorization")
            try:
                res = ingest_webhook_payload(
                    self.app.db,
                    self.app.media_store,
                    self.app.secret_store,
                    conn_id,
                    raw_payload,
                    header_token=token,
                )
            except WebhookAuthError as exc:
                self._send_json(exc.status_code, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, res)
            return

        # --- API: резервные копии локального хранилища (Vault Backup) ---
        if method == "GET" and raw_path == "/api/vault/targets":
            self._send_json(
                HTTPStatus.OK,
                {
                    "targets": self.app.scheduler.list_vault_targets_dto(),
                    "recent_runs": self.app.db.list_vault_runs(limit=30),
                },
            )
            return

        if method == "POST" and raw_path == "/api/vault/targets":
            body = self._read_json_body()
            name = str(body.get("name") or "").strip()
            dest_dir = str(body.get("dest_dir") or "").strip()
            if len(dest_dir) >= 2 and dest_dir[0] == dest_dir[-1] and dest_dir[0] in ('"', "'"):
                dest_dir = dest_dir[1:-1].strip()
            enabled = bool(body.get("enabled", True))
            schedule_minutes = max(0, int(body.get("schedule_minutes") or 0))
            include_media = bool(body.get("include_media", True))
            keep_snapshots = max(1, min(100, int(body.get("keep_snapshots") or 5)))
            next_run_at = (
                (datetime.now(timezone.utc) + timedelta(minutes=schedule_minutes)).isoformat()
                if (enabled and schedule_minutes > 0)
                else None
            )
            created = self.app.db.create_vault_target(
                name,
                dest_dir,
                enabled=enabled,
                schedule_minutes=schedule_minutes,
                include_media=include_media,
                keep_snapshots=keep_snapshots,
                next_run_at=next_run_at,
            )
            created["is_running"] = False
            self._send_json(HTTPStatus.OK, {"ok": True, "target": created})
            return

        if raw_path.startswith("/api/vault/targets/"):
            tail = raw_path[len("/api/vault/targets/"):].strip("/")
            parts = [urllib.parse.unquote(p) for p in tail.split("/") if p]
            if len(parts) == 1:
                try:
                    tid = int(parts[0])
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный ID хранилища."})
                    return

                if method in ("PUT", "PATCH"):
                    existing = self.app.db.get_vault_target(tid)
                    if existing is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Хранилище копий не найдено."})
                        return
                    body = self._read_json_body()
                    upd: dict[str, Any] = {}
                    if "name" in body:
                        upd["name"] = str(body.get("name") or "").strip()
                    if "dest_dir" in body:
                        dd = str(body.get("dest_dir") or "").strip()
                        if len(dd) >= 2 and dd[0] == dd[-1] and dd[0] in ('"', "'"):
                            dd = dd[1:-1].strip()
                        upd["dest_dir"] = dd
                    if "enabled" in body:
                        upd["enabled"] = bool(body.get("enabled"))
                    if "schedule_minutes" in body:
                        upd["schedule_minutes"] = max(0, int(body.get("schedule_minutes") or 0))
                    if "include_media" in body:
                        upd["include_media"] = bool(body.get("include_media"))
                    if "keep_snapshots" in body:
                        upd["keep_snapshots"] = max(1, min(100, int(body.get("keep_snapshots") or 5)))
                    eff_en = upd.get("enabled", existing["enabled"])
                    eff_sc = upd.get("schedule_minutes", existing["schedule_minutes"])
                    if "enabled" in upd or "schedule_minutes" in upd:
                        upd["next_run_at"] = (
                            (datetime.now(timezone.utc) + timedelta(minutes=int(eff_sc))).isoformat()
                            if (eff_en and int(eff_sc) > 0)
                            else None
                        )
                    updated = self.app.db.update_vault_target(tid, **upd)
                    assert updated is not None
                    updated["is_running"] = self.app.scheduler.is_vault_running(tid)
                    self._send_json(HTTPStatus.OK, {"ok": True, "target": updated})
                    return

                if method == "DELETE":
                    if not self.app.db.delete_vault_target(tid):
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Хранилище копий не найдено."})
                        return
                    self._send_json(HTTPStatus.OK, {"ok": True})
                    return

            elif len(parts) == 2 and parts[1].lower() == "run" and method == "POST":
                try:
                    tid = int(parts[0])
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный ID хранилища."})
                    return
                if self.app.db.get_vault_target(tid) is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Хранилище копий не найдено."})
                    return
                run_id = self.app.scheduler.trigger_vault_target(tid)
                self._send_json(HTTPStatus.OK, {"ok": True, "run_id": run_id})
                return

        if method == "GET" and raw_path == "/api/vault/runs":
            tid = _parse_optional_int(qget("target_id"))
            limit = _parse_int_param(qget("limit"), 30, minimum=1, maximum=200)
            self._send_json(
                HTTPStatus.OK,
                {"runs": self.app.db.list_vault_runs(target_id=tid, limit=limit)},
            )
            return

        # --- API: открыть локальную папку в файловом менеджере ---
        if method == "POST" and raw_path == "/api/system/open-folder":
            body = self._read_json_body()
            raw_dir = str(body.get("path") or "").strip()
            if len(raw_dir) >= 2 and raw_dir[0] == raw_dir[-1] and raw_dir[0] in ('"', "'"):
                raw_dir = raw_dir[1:-1].strip()
            if not raw_dir:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Укажите путь к папке."})
                return
            _open_local_folder(Path(raw_dir))
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Ресурс не найден."})

    def _resolve_chat_exporter(self, fmt: str) -> Any:
        try:
            if fmt == "txt":
                from chatbk.export import txt as mod

                return getattr(mod, "export_chat_txt", None)
            if fmt == "csv":
                from chatbk.export import txt as mod

                return getattr(mod, "export_chat_csv", None)
            if fmt == "pdf":
                from chatbk.export import pdf as mod

                return getattr(mod, "export_chat_pdf", None)
        except ImportError:
            return None
        return None

    def _invoke_chat_exporter(self, fn: Any, target_id: str, out_path: Path) -> Any:
        sig = inspect.signature(fn)
        params = list(sig.parameters.keys())
        if "media_store" in params:
            return fn(self.app.db, self.app.media_store, target_id, out_path)
        return fn(self.app.db, target_id, out_path)


class ChatBKServer:
    """Управляемый локальный сервер «Чат БК» (строго 127.0.0.1)."""

    def __init__(
        self,
        data_dir: Path,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        normalized_host = "127.0.0.1" if host == "localhost" else host
        if normalized_host not in ("127.0.0.1", "::1"):
            raise ValueError(
                f"Сервер Чат БК работает только на локальном интерфейсе 127.0.0.1 (передано: {host!r})."
            )

        self.data_dir = Path(data_dir).expanduser().resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.temp_root = self.data_dir / ".tmp"
        self.temp_root.mkdir(parents=True, exist_ok=True)

        self.templates_dir = get_web_resource_dir("templates")
        self.static_dir = get_web_resource_dir("static")

        self.db = ArchiveDB(self.data_dir / "archive.db")
        self.media_store = MediaStore(self.data_dir / "media")
        self.secret_store = SecretStore(self.data_dir)
        self.scheduler = SyncScheduler(
            self.db,
            self.media_store,
            self.secret_store,
            self.data_dir,
        )
        self.jobs = ImportJobManager(self.db, self.media_store)
        self.downloads = DownloadManager()
        self.phone_transfer = PhoneTransferManager(self.db, self.media_store)

        self.httpd = _ChatBKHTTPServer((normalized_host, port), self)
        bound_host, bound_port = self.httpd.server_address[:2]
        self.host = str(bound_host)
        self.port = int(bound_port)
        self._thread: threading.Thread | None = None
        self._serving = False
        self._closed = False

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start_background(self) -> str:
        self.scheduler.start()
        if self._thread is None or not self._thread.is_alive():
            self._serving = True
            self._thread = threading.Thread(
                target=self.httpd.serve_forever,
                kwargs={"poll_interval": 0.15},
                name=f"chatbk-http-{self.port}",
                daemon=True,
            )
            self._thread.start()
        return self.url

    def serve_forever(self) -> None:
        self.scheduler.start()
        self._serving = True
        self.httpd.serve_forever(poll_interval=0.2)

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._serving:
            try:
                self.httpd.shutdown()
            except Exception:
                pass
        try:
            self.httpd.server_close()
        except Exception:
            pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        try:
            self.scheduler.stop(timeout=5.0)
        except Exception:
            pass
        try:
            self.phone_transfer.stop()
        except Exception:
            pass
        self.jobs.wait_all(timeout=5.0)
        self.downloads.cleanup_all()
        try:
            self.db.close()
        except Exception:
            pass
        shutil.rmtree(self.temp_root, ignore_errors=True)

    def __enter__(self) -> "ChatBKServer":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.shutdown()


def create_server(
    data_dir: Path | str,
    host: str = "127.0.0.1",
    port: int = 0,
) -> ChatBKServer:
    """Создаёт настроенный экземпляр локального сервера Чат БК."""
    return ChatBKServer(data_dir=Path(data_dir), host=host, port=port)
