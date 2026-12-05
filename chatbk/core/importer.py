"""Unified streaming importer connecting parsers, MediaStore, DedupHasher, and ArchiveDB."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from chatbk.core.db import ArchiveDB
from chatbk.core.dedup import DedupHasher
from chatbk.core.media import MediaStore, safe_fs_path
from chatbk.core.models import Message, ParseWarning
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


def import_export(
    db: ArchiveDB,
    media_store: MediaStore,
    input_path: Path,
    source_hint: str | None = None,
    progress_cb: Callable[[ImportProgress], None] | None = None,
    registry: ParserRegistry | None = None,
) -> dict[str, Any]:
    """Detect format, stream chats/messages in batches, deduplicate, store media, and persist.

    Returns summary dict:
        ``{"source", "chats", "added", "duplicates", "media_saved", "warnings", "chat_ids"}``.
    """
    path = Path(input_path)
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
        parser = None
        if source_hint:
            hint_key = source_hint.strip().lower()
            parser = active_registry.get(hint_key)
            if parser is None:
                raise ExportFormatError(
                    "Это не похоже на экспорт WhatsApp или Telegram — выберите экспорт "
                    "в формате WhatsApp (.zip / .txt) или Telegram Desktop (result.json / папка / .zip).",
                    source_hint=hint_key,
                    guide_key="general",
                )
        else:
            parser = active_registry.detect(path)

        if parser is None:
            raise ExportFormatError(
                "Это не похоже на экспорт WhatsApp или Telegram — вот как его сделать: "
                "в WhatsApp выберите «Экспорт чата» (.zip или .txt), "
                "а в Telegram Desktop — «Экспорт данных Telegram» в формате JSON (result.json).",
                source_hint=source_hint,
                guide_key=source_hint or "general",
            )

        def _parser_progress(current: int, total: int | None, msg: str) -> None:
            _emit(
                progress_cb,
                ImportProgress(
                    stage="parse",
                    current=current,
                    total=total,
                    message=msg,
                ),
            )

        chats_count = 0
        total_added = 0
        total_duplicates = 0
        media_saved = 0
        all_warnings: list[dict[str, Any]] = []
        chat_ids: list[int] = []
        hashers_by_chat: dict[int, DedupHasher] = {}

        with parser.parse(path, progress_cb=_parser_progress) as session:
            for parsed_chat in session:
                chats_count += 1
                chat_db_id = db.upsert_chat(parsed_chat.chat)
                if chat_db_id not in chat_ids:
                    chat_ids.append(chat_db_id)

                hasher = hashers_by_chat.setdefault(chat_db_id, DedupHasher())
                media_cache: dict[str, tuple[str, str, int]] = {}
                batch: list[tuple[Message, str]] = []
                chat_title = parsed_chat.chat.title or parsed_chat.chat.external_id
                chat_warnings: list[dict[str, Any]] = []

                def _flush_batch(items: list[tuple[Message, str]]) -> None:
                    nonlocal total_added, total_duplicates, media_saved
                    if not items:
                        return

                    # Skip extracting/hashing media for messages already stored in the archive.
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

                    inserted, skipped = db.insert_messages_batch(chat_db_id, items)
                    total_added += inserted
                    total_duplicates += skipped

                for msg in parsed_chat.messages:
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

        if chats_count == 0:
            raise ExportFormatError(
                "В выбранном экспорте не найдено ни одного чата. "
                "Проверьте, что файл действительно является экспортом WhatsApp или Telegram.",
                source_hint=parser.name,
                guide_key=parser.name,
            )

        db.record_import(
            source=parser.name,
            input_name=path.name,
            chats_count=chats_count,
            added_messages=total_added,
            skipped_duplicates=total_duplicates,
            media_saved=media_saved,
            warnings=all_warnings,
        )

        result: dict[str, Any] = {
            "source": parser.name,
            "chats": chats_count,
            "added": total_added,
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
