"""Unified streaming importer connecting parsers, live connectors, MediaStore, DedupHasher, and ArchiveDB."""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from chatbk.core.db import ArchiveDB
from chatbk.core.dedup import DedupHasher
from chatbk.core.media import MediaStore, safe_fs_path
from chatbk.core.models import Message, ParsedChat, ParseWarning
from chatbk.core.platforms import normalize_platform_slug
from chatbk.parsers.base import ExportFormatError, ParserRegistry, get_default_registry

IMPORT_BATCH_SIZE = 2000


@dataclass
class ImportProgress:
    """Live progress snapshot emitted during an import job."""

    stage: str
    current: int
    total: int | None
    message: str
    done: bool = False
    error: str | None = None
    guide_key: str | None = None
    result: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage,
            "current": self.current,
            "total": self.total,
            "message": self.message,
            "done": self.done,
            "error": self.error,
            "guide_key": self.guide_key,
            "result": self.result,
        }


def _emit(
    progress_cb: Callable[[ImportProgress], None] | None,
    progress: ImportProgress,
) -> None:
    if progress_cb is not None:
        progress_cb(progress)


def _warning_to_dict(warning: Any) -> dict[str, Any]:
    if isinstance(warning, ParseWarning):
        return warning.to_dict()
    if isinstance(warning, dict):
        return dict(warning)
    return {"code": "warning", "message": str(warning), "context": None}


def _callable_accepts_kwarg(fn: Any, kwarg_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == kwarg_name and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def import_parsed_chats(
    db: ArchiveDB,
    media_store: MediaStore,
    parsed_chats: Iterable[ParsedChat],
    *,
    source_name: str,
    input_name: str = "",
    progress_cb: Callable[[ImportProgress], None] | None = None,
    options: dict[str, Any] | None = None,
    connection_id: int | None = None,
    sync_run_id: int | None = None,
    account_label: str | None = None,
    upsert_by_ext_id: bool = False,
    record_import_log: bool = True,
    allow_empty: bool = False,
) -> dict[str, Any]:
    """Stream already-parsed chats (from a file parser or live connector) into ArchiveDB & MediaStore.

    Returns summary dict:
        ``{"source", "chats", "added", "updated", "duplicates", "media_saved", "warnings", "chat_ids"}``.
    """
    opts = dict(options or {})
    raw_custom_source = opts.get("custom_source")
    source_override: str | None = None
    if isinstance(raw_custom_source, str) and raw_custom_source.strip():
        source_override = normalize_platform_slug(raw_custom_source)

    raw_title_override = opts.get("chat_title")
    title_override: str | None = (
        raw_title_override.strip()
        if isinstance(raw_title_override, str) and raw_title_override.strip()
        else None
    )

    effective_source = source_override or normalize_platform_slug(source_name)
    synced_iso = datetime.now(timezone.utc).isoformat() if connection_id is not None else None

    total_processed = 0
    chats_count = 0
    total_added = 0
    total_updated = 0
    total_duplicates = 0
    media_saved = 0
    all_warnings: list[dict[str, Any]] = []
    chat_ids: list[int] = []
    hashers_by_chat: dict[int, DedupHasher] = {}

    for parsed_chat in parsed_chats:
        chats_count += 1
        if source_override is not None:
            parsed_chat.chat.source = source_override
        if title_override is not None and (chats_count == 1 or not (parsed_chat.chat.title or "").strip()):
            parsed_chat.chat.title = title_override

        chat_db_id = db.upsert_chat(
            parsed_chat.chat,
            connection_id=connection_id,
            account_label=account_label,
            last_synced_at=synced_iso,
        )
        if chat_db_id not in chat_ids:
            chat_ids.append(chat_db_id)

        hasher = hashers_by_chat.setdefault(chat_db_id, DedupHasher())
        media_cache: dict[str, tuple[str, str, int]] = {}
        batch: list[tuple[Message, str]] = []
        chat_title = parsed_chat.chat.title or parsed_chat.chat.external_id
        chat_warnings: list[dict[str, Any]] = []

        def _flush_batch(items: list[tuple[Message, str]]) -> None:
            nonlocal total_added, total_updated, total_duplicates, media_saved
            if not items:
                return

            # Skip extracting/hashing media for messages already stored identically in the archive.
            existing = db.existing_hashes([h for _, h in items])
            opener = parsed_chat.media_opener

            for msg, dedup_hash in items:
                if dedup_hash in existing:
                    continue
                if not msg.media or opener is None:
                    continue

                for media_item in msg.media:
                    if media_item.missing or not media_item.source_path:
                        continue
                    # Already persisted into MediaStore (e.g. pre-saved by connector)
                    if media_item.stored_relpath and media_item.content_hash:
                        continue
                    src_path = media_item.source_path
                    cached = media_cache.get(src_path)
                    if cached is not None:
                        (
                            media_item.content_hash,
                            media_item.stored_relpath,
                            media_item.size_bytes,
                        ) = cached
                        continue

                    try:
                        stream = opener(src_path)
                    except OSError as exc:
                        media_item.missing = True
                        media_item.missing_reason = "не удалось прочитать файл"
                        chat_warnings.append(
                            {
                                "code": "media_read_error",
                                "message": f"Не удалось прочитать медиафайл «{media_item.filename}»: {exc}",
                                "context": src_path,
                            }
                        )
                        continue

                    if stream is None:
                        media_item.missing = True
                        if not media_item.missing_reason:
                            media_item.missing_reason = "файл не найден в экспорте"
                        continue

                    try:
                        with stream:
                            (
                                content_hash,
                                stored_relpath,
                                size_bytes,
                                was_created,
                            ) = media_store.save_stream_with_status(
                                stream,
                                media_item.filename or src_path,
                            )
                    except OSError as exc:
                        media_item.missing = True
                        media_item.missing_reason = "не удалось сохранить файл"
                        chat_warnings.append(
                            {
                                "code": "media_save_error",
                                "message": f"Ошибка сохранения медиафайла «{media_item.filename}»: {exc}",
                                "context": src_path,
                            }
                        )
                        continue

                    media_item.content_hash = content_hash
                    media_item.stored_relpath = stored_relpath
                    media_item.size_bytes = size_bytes
                    media_cache[src_path] = (
                        content_hash,
                        stored_relpath,
                        size_bytes,
                    )
                    if was_created:
                        media_saved += 1

            inserted, updated, skipped = db.insert_messages_batch_detailed(
                chat_db_id,
                items,
                upsert_by_ext_id=upsert_by_ext_id,
            )
            total_added += inserted
            total_updated += updated
            total_duplicates += skipped

        for msg in parsed_chat.messages:
            if source_override is not None:
                msg.source = source_override
            dedup_hash = hasher.hash_message(msg)
            batch.append((msg, dedup_hash))
            total_processed += 1

            if len(batch) >= IMPORT_BATCH_SIZE:
                _flush_batch(batch)
                batch.clear()
                _emit(
                    progress_cb,
                    ImportProgress(
                        stage="import",
                        current=total_processed,
                        total=None,
                        message=(
                            f"Импортируем «{chat_title}»: "
                            f"обработано {total_processed} сообщений…"
                        ),
                    ),
                )

        if batch:
            _flush_batch(batch)
            batch.clear()
            _emit(
                progress_cb,
                ImportProgress(
                    stage="import",
                    current=total_processed,
                    total=None,
                    message=(
                        f"Импортируем «{chat_title}»: "
                        f"обработано {total_processed} сообщений…"
                    ),
                ),
            )

        for warn in parsed_chat.warnings:
            all_warnings.append(_warning_to_dict(warn))
        all_warnings.extend(chat_warnings)

    if chats_count == 0 and not allow_empty:
        raise ExportFormatError(
            "В выбранном экспорте не найдено ни одного чата. "
            "Проверьте, что файл действительно является экспортом переписки (WhatsApp, Telegram, VK, Discord и др.).",
            source_hint=effective_source,
            guide_key=effective_source,
        )

    if record_import_log:
        db.record_import(
            source=effective_source,
            input_name=input_name or effective_source,
            chats_count=chats_count,
            added_messages=total_added,
            skipped_duplicates=total_duplicates,
            media_saved=media_saved,
            warnings=all_warnings,
            connection_id=connection_id,
            sync_run_id=sync_run_id,
            options=opts,
        )

    result: dict[str, Any] = {
        "source": effective_source,
        "chats": chats_count,
        "added": total_added,
        "updated": total_updated,
        "duplicates": total_duplicates,
        "media_saved": media_saved,
        "warnings": all_warnings,
        "chat_ids": chat_ids,
    }

    _emit(
        progress_cb,
        ImportProgress(
            stage="done",
            current=total_processed,
            total=total_processed,
            message=(
                f"Импорт завершён: добавлено {total_added} сообщений, "
                f"пропущено дублей {total_duplicates}."
            ),
            done=True,
            result=result,
        ),
    )
    return result


def import_export(
    db: ArchiveDB,
    media_store: MediaStore,
    input_path: Path,
    source_hint: str | None = None,
    progress_cb: Callable[[ImportProgress], None] | None = None,
    registry: ParserRegistry | None = None,
    options: dict[str, Any] | None = None,
    connection_id: int | None = None,
    sync_run_id: int | None = None,
) -> dict[str, Any]:
    """Detect format, stream chats/messages in batches, deduplicate, store media, and persist.

    Returns summary dict:
        ``{"source", "chats", "added", "updated", "duplicates", "media_saved", "warnings", "chat_ids"}``.
    """
    path = Path(input_path)
    effective_options = dict(options or {})
    total_processed = 0

    try:
        if not safe_fs_path(path).exists():
            raise ExportFormatError(
                "Выбранный файл или папка не найдены. Проверьте путь и попробуйте снова.",
                source_hint=source_hint,
                guide_key=source_hint or "general",
            )

        _emit(
            progress_cb,
            ImportProgress(
                stage="detect",
                current=0,
                total=None,
                message="Определяем формат экспорта…",
            ),
        )

        active_registry = registry if registry is not None else get_default_registry()
        detect_has_options = _callable_accepts_kwarg(active_registry.detect, "options")

        def _detect(target_path: Path) -> Any:
            if detect_has_options:
                return active_registry.detect(target_path, options=effective_options)
            return active_registry.detect(target_path)

        parser = None
        if source_hint:
            raw_hint = source_hint.strip().lower()
            if raw_hint.startswith("custom:"):
                effective_options.setdefault("custom_source", raw_hint)
                parser = _detect(path) or active_registry.get("generic")
            else:
                norm_hint = normalize_platform_slug(raw_hint)
                parser = active_registry.get(raw_hint) or active_registry.get(norm_hint)
            if parser is None:
                raise ExportFormatError(
                    "Это не похоже на поддерживаемый экспорт переписки (WhatsApp, Telegram, VK, Discord, "
                    "Instagram, Messenger, Viber, Signal, X, Slack, OK или CSV/JSON).",
                    source_hint=raw_hint,
                    guide_key="general",
                )
        else:
            parser = _detect(path)
            if parser is None and effective_options.get("mapping"):
                parser = active_registry.get("generic")

        if parser is None:
            raise ExportFormatError(
                "Это не похоже на экспорт WhatsApp, Telegram или другой поддерживаемой платформы — "
                "вот как сделать экспорт: в WhatsApp выберите «Экспорт чата» (.zip или .txt), "
                "в Telegram Desktop — «Экспорт данных Telegram» (JSON или HTML), "
                "либо используйте универсальный импорт CSV / JSON.",
                source_hint=source_hint,
                guide_key=source_hint or "general",
            )

        def _parser_progress(current: int, total: int | None, msg: str) -> None:
            nonlocal total_processed
            total_processed = max(total_processed, int(current or 0))
            _emit(
                progress_cb,
                ImportProgress(
                    stage="parse",
                    current=current,
                    total=total,
                    message=msg,
                ),
            )

        parse_kwargs: dict[str, Any] = {"progress_cb": _parser_progress}
        if effective_options and _callable_accepts_kwarg(parser.parse, "options"):
            parse_kwargs["options"] = effective_options

        with parser.parse(path, **parse_kwargs) as session:
            return import_parsed_chats(
                db,
                media_store,
                session,
                source_name=parser.name,
                input_name=path.name,
                progress_cb=progress_cb,
                options=effective_options,
                connection_id=connection_id,
                sync_run_id=sync_run_id,
            )

    except ExportFormatError as exc:
        _emit(
            progress_cb,
            ImportProgress(
                stage="error",
                current=total_processed,
                total=None,
                message=exc.user_message,
                done=True,
                error=exc.user_message,
                guide_key=exc.guide_key or exc.source_hint or source_hint or "general",
            ),
        )
        raise
    except Exception as exc:
        err_text = f"Ошибка при импорте: {exc}"
        _emit(
            progress_cb,
            ImportProgress(
                stage="error",
                current=total_processed,
                total=None,
                message=err_text,
                done=True,
                error=str(exc),
                guide_key="general",
            ),
        )
        raise
