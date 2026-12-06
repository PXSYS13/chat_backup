"""Folder / Cloud-Drive Watch connector for universal automatic backup of any messenger export."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import threading
import time
from typing import Any, Mapping

from chatbk.connectors.base import (
    BaseConnector,
    ConnectorCapability,
    ConnectorFieldSpec,
    ConnectorSyncResult,
    ConnectorTestResult,
    HttpClient,
)
from chatbk.core.db import ArchiveDB
from chatbk.core.importer import import_export
from chatbk.core.media import MediaStore, safe_fs_path
from chatbk.parsers.base import ExportFormatError

_SUPPORTED_EXTENSIONS = frozenset(
    {
        ".zip",
        ".txt",
        ".json",
        ".jsonl",
        ".ndjson",
        ".html",
        ".htm",
        ".csv",
        ".tsv",
        ".js",
        ".db",
        ".sqlite",
        ".sqlite3",
    }
)

_IGNORED_SUFFIXES = (".tmp", ".part", ".crdownload", ".download", ".partial")
_IGNORED_DIR_NAMES = frozenset({"__macosx", ".git", ".chatbk", "node_modules", ".trash", "$recycle.bin"})

_EXPORT_DIR_MARKERS = (
    "result.json",
    "messages.html",
    "channels.json",
    "message_1.json",
    "direct-messages.js",
)


def _resolve_watch_dir(config: Mapping[str, Any]) -> str:
    return str(config.get("watch_dir") or config.get("path") or "").strip()


def _resolve_source_hint(config: Mapping[str, Any]) -> str | None:
    raw = str(config.get("source_hint") or config.get("platform") or "").strip().lower()
    if not raw or raw in ("auto", "generic", "all"):
        return None
    return raw


def _is_ignored_file(path: Path) -> bool:
    name = path.name
    low = name.lower()
    if name.startswith(".") or name.startswith("~$"):
        return True
    if low.endswith(_IGNORED_SUFFIXES):
        return True
    if low in ("thumbs.db", "desktop.ini", ".ds_store"):
        return True
    return False


def _looks_like_export_directory(directory: Path) -> bool:
    """Detect unpacked export directories so they are imported as one unit rather than per-file."""
    sf = safe_fs_path(directory)
    for marker in _EXPORT_DIR_MARKERS:
        if (sf / marker).is_file():
            return True
    if (sf / "messages" / "index-messages.html").is_file():
        return True
    if (sf / "messages" / "index.json").is_file() and (sf / "account" / "user.json").is_file():
        return True
    if (sf / "data" / "direct-messages.js").is_file():
        return True
    return False


def _fingerprint_file(path: Path) -> tuple[dict[str, int], float]:
    st = safe_fs_path(path).stat()
    return (
        {"mtime_ns": int(st.st_mtime_ns), "size": int(st.st_size)},
        float(st.st_mtime),
    )


def _fingerprint_directory(directory: Path) -> tuple[dict[str, Any], float]:
    h = hashlib.sha256()
    total_size = 0
    file_count = 0
    newest_mtime = 0.0
    sf_root = safe_fs_path(directory)
    entries: list[tuple[str, int, int]] = []
    for root, dirs, files in os.walk(sf_root):
        dirs[:] = sorted(d for d in dirs if d.lower() not in _IGNORED_DIR_NAMES and not d.startswith("."))
        for fname in sorted(files):
            fp = Path(root) / fname
            if _is_ignored_file(fp):
                continue
            try:
                st = fp.stat()
            except OSError:
                continue
            rel = os.path.relpath(fp, sf_root).replace("\\", "/")
            entries.append((rel, int(st.st_size), int(st.st_mtime_ns)))
            total_size += int(st.st_size)
            file_count += 1
            if st.st_mtime > newest_mtime:
                newest_mtime = float(st.st_mtime)
    for rel, sz, mt in entries:
        h.update(f"{rel}|{sz}|{mt}\n".encode("utf-8", errors="replace"))
    return (
        {"dir_hash": h.hexdigest()[:24], "size": total_size, "files": file_count},
        newest_mtime,
    )


def _discover_candidates(root_dir: Path, recursive: bool) -> list[tuple[str, Path, bool]]:
    """Return sorted list of ``(rel_key, path, is_dir_export)`` under ``root_dir``."""
    sf_root = safe_fs_path(root_dir)
    if _looks_like_export_directory(root_dir):
        return [(".", root_dir, True)]

    candidates: list[tuple[str, Path, bool]] = []

    def _scan_dir(current: Path, depth: int) -> None:
        try:
            children = sorted(safe_fs_path(current).iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return

        for child in children:
            name = child.name
            if name.startswith(".") or name.lower() in _IGNORED_DIR_NAMES:
                continue
            orig_child = current / name
            if child.is_dir():
                if not recursive:
                    continue
                if _looks_like_export_directory(orig_child):
                    rel = os.path.relpath(orig_child, root_dir).replace("\\", "/")
                    candidates.append((rel, orig_child, True))
                elif depth < 6:
                    _scan_dir(orig_child, depth + 1)
            elif child.is_file():
                if _is_ignored_file(orig_child):
                    continue
                if orig_child.suffix.lower() not in _SUPPORTED_EXTENSIONS:
                    continue
                rel = os.path.relpath(orig_child, root_dir).replace("\\", "/")
                candidates.append((rel, orig_child, False))

    _scan_dir(root_dir, 0)
    candidates.sort(key=lambda item: item[0].lower())
    return candidates


class FolderWatchConnector(BaseConnector):
    """Watches any local or cloud-synced directory and auto-imports new/changed exports."""

    connector_type = "folder_watch"
    platform = "generic"

    def capability(self) -> ConnectorCapability:
        return ConnectorCapability(
            connector_type=self.connector_type,
            platform=self.platform,
            display_name="Наблюдение за папкой / облачным диском",
            description=(
                "Автоматически подхватывает новые экспорты WhatsApp, Telegram, VK, Discord, "
                "Instagram и др., сохранённые в выбранную папку (Яндекс Диск, Google Диск, OneDrive, Загрузки)."
            ),
            category="local",
            available=True,
            supports_auth_flow=False,
            supports_schedule=True,
            requires_secret=False,
            fields=(
                ConnectorFieldSpec(
                    key="watch_dir",
                    label="Путь к папке на диске",
                    type="path",
                    required=True,
                    placeholder=r"C:\Users\Name\OneDrive\ChatExports",
                ),
                ConnectorFieldSpec(
                    key="source_hint",
                    label="Платформа по умолчанию",
                    type="select",
                    default="",
                    options=(
                        {"value": "", "label": "Определять автоматически"},
                        {"value": "whatsapp", "label": "WhatsApp"},
                        {"value": "telegram", "label": "Telegram"},
                        {"value": "vk", "label": "ВКонтакте"},
                        {"value": "discord", "label": "Discord"},
                        {"value": "instagram", "label": "Instagram"},
                        {"value": "facebook", "label": "Messenger"},
                        {"value": "viber", "label": "Viber"},
                        {"value": "signal", "label": "Signal"},
                        {"value": "twitter", "label": "X (Twitter)"},
                        {"value": "slack", "label": "Slack"},
                        {"value": "ok", "label": "Одноклассники"},
                    ),
                ),
                ConnectorFieldSpec(
                    key="recursive",
                    label="Сканировать вложенные папки",
                    type="checkbox",
                    default=True,
                ),
            ),
        )

    def test_connection(
        self,
        config: Mapping[str, Any],
        secrets: Mapping[str, Any],
        *,
        data_dir: Any = None,
        http_client: HttpClient | None = None,
    ) -> ConnectorTestResult:
        raw_dir = _resolve_watch_dir(config)
        if not raw_dir:
            return ConnectorTestResult(ok=False, error="Укажите путь к наблюдаемой папке.")
        watch_path = Path(raw_dir)
        sf = safe_fs_path(watch_path)
        if not sf.exists():
            return ConnectorTestResult(ok=False, error=f"Папка не найдена: {watch_path}")
        if not sf.is_dir():
            return ConnectorTestResult(ok=False, error=f"Указанный путь не является папкой: {watch_path}")
        recursive = bool(config.get("recursive", True))
        candidates = _discover_candidates(watch_path, recursive=recursive)
        return ConnectorTestResult(
            ok=True,
            account_info=f"Папка доступна ({len(candidates)} подходящих объектов)",
            message=f"Папка доступна: найдено {len(candidates)} потенциальных файлов/папок экспорта.",
        )

    def sync(
        self,
        db: ArchiveDB,
        media_store: MediaStore,
        connection: Mapping[str, Any],
        secrets: Mapping[str, Any],
        *,
        sync_run_id: int | None = None,
        data_dir: Any = None,
        http_client: HttpClient | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ConnectorSyncResult:
        config = connection.get("config") or {}
        cursor = dict(connection.get("cursor") or {})
        raw_dir = _resolve_watch_dir(config)
        if not raw_dir:
            return ConnectorSyncResult(
                status="error",
                error_message="Не указан путь к наблюдаемой папке (watch_dir).",
            )

        watch_path = Path(raw_dir)
        sf = safe_fs_path(watch_path)
        if not sf.is_dir():
            return ConnectorSyncResult(
                status="error",
                error_message=f"Наблюдаемая папка не найдена или недоступна: {watch_path}",
            )

        recursive = bool(config.get("recursive", True))
        source_hint = _resolve_source_hint(config)
        min_age = max(0.0, float(config.get("min_age_seconds") or 0.0))
        import_options: dict[str, Any] = {}
        if config.get("tz_offset_minutes") not in (None, ""):
            import_options["tz_offset_minutes"] = config.get("tz_offset_minutes")
        if config.get("custom_source"):
            import_options["custom_source"] = str(config["custom_source"])

        prev_files = cursor.get("files")
        tracked: dict[str, dict[str, Any]] = (
            {str(k): dict(v) for k, v in prev_files.items() if isinstance(v, Mapping)}
            if isinstance(prev_files, Mapping)
            else {}
        )

        candidates = _discover_candidates(watch_path, recursive=recursive)
        now_ts = time.time()
        conn_id = int(connection["id"])

        total_added = 0
        total_dups = 0
        total_media = 0
        touched_chat_ids: set[int] = set()
        imported_items: list[str] = []
        skipped_unchanged = 0
        skipped_unrecognized: list[str] = []
        errors: list[str] = []

        for rel_key, target_path, is_dir_export in candidates:
            if cancel_event is not None and cancel_event.is_set():
                return ConnectorSyncResult(
                    status="cancelled",
                    chats_touched=len(touched_chat_ids),
                    added_messages=total_added,
                    skipped_duplicates=total_dups,
                    media_saved=total_media,
                    new_cursor={"files": tracked, "processed_files_count": len(tracked)},
                    details={"imported_files": imported_items, "skipped_unchanged": skipped_unchanged},
                )

            try:
                fp_meta, newest_mtime = (
                    _fingerprint_directory(target_path)
                    if is_dir_export
                    else _fingerprint_file(target_path)
                )
            except OSError:
                continue

            if min_age > 0 and (now_ts - newest_mtime) < min_age:
                continue

            if tracked.get(rel_key) == fp_meta:
                skipped_unchanged += 1
                continue

            try:
                res = import_export(
                    db,
                    media_store,
                    target_path,
                    source_hint=source_hint,
                    options=import_options or None,
                    connection_id=conn_id,
                    sync_run_id=sync_run_id,
                )
            except ExportFormatError as exc:
                # In auto-detect mode, ignore unrelated files sitting in a shared folder (e.g. Downloads).
                if source_hint is None:
                    skipped_unrecognized.append(f"{rel_key}: {exc.user_message}")
                    tracked[rel_key] = fp_meta
                    continue
                errors.append(f"{rel_key}: {exc.user_message}")
                continue
            except Exception as exc:
                errors.append(f"{rel_key}: {exc}")
                continue

            total_added += int(res.get("added", 0))
            total_dups += int(res.get("duplicates", 0))
            total_media += int(res.get("media_saved", 0))
            for cid in res.get("chat_ids") or []:
                touched_chat_ids.add(int(cid))
            imported_items.append(rel_key)
            tracked[rel_key] = fp_meta

        new_cursor = {
            "files": tracked,
            "processed_files_count": len(tracked),
        }
        status = "success"
        err_msg: str | None = None
        if errors:
            status = "partial" if imported_items or skipped_unchanged else "error"
            err_msg = "; ".join(errors[:5])

        return ConnectorSyncResult(
            status=status,
            chats_touched=len(touched_chat_ids),
            added_messages=total_added,
            skipped_duplicates=total_dups,
            media_saved=total_media,
            new_cursor=new_cursor,
            error_message=err_msg,
            details={
                "watch_dir": str(watch_path),
                "processed_files_count": len(tracked),
                "imported_files": imported_items,
                "skipped_unchanged": skipped_unchanged,
                "skipped_unrecognized": skipped_unrecognized[:10],
                "errors": errors[:10],
            },
        )
