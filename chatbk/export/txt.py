"""Readable UTF-8 TXT and Excel-compatible UTF-8-SIG CSV chat exporters."""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from chatbk.core.db import ArchiveDB
from chatbk.core.media import safe_fs_path
from chatbk.core.platforms import (
    BUILTIN_PLATFORMS,
    format_source_label,
    get_platform_meta,
)

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)

# Maintained from centralized platforms registry for backward-compatible imports.
_SOURCE_NAMES: dict[str, str] = {p.slug: p.display_name for p in BUILTIN_PLATFORMS}
_SOURCE_SHORT: dict[str, str] = {p.slug: p.short_label for p in BUILTIN_PLATFORMS}

_MEDIA_KIND_RU: dict[str, str] = {
    "photo": "Фото",
    "video": "Видео",
    "voice": "Голосовое",
    "round_video": "Кружок",
    "audio": "Аудио",
    "document": "Файл",
    "sticker": "Стикер",
    "contact": "Контакт",
    "other": "Вложение",
}


def _unix_sec_to_dt(ts: int) -> datetime:
    return _EPOCH_UTC + timedelta(seconds=int(ts))


def _format_media_summary(media: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for item in media:
        kind = str(item.get("kind") or "other")
        label = _MEDIA_KIND_RU.get(kind, "Вложение")
        fname = str(item.get("filename") or "").strip()
        if item.get("missing"):
            reason = str(item.get("missing_reason") or "медиа не экспортировано")
            if fname:
                parts.append(f"[{label}: {fname} — {reason}]")
            else:
                parts.append(f"[{label}: {reason}]")
        else:
            if fname:
                parts.append(f"[{label}: {fname}]")
            else:
                parts.append(f"[{label}]")
    return "; ".join(parts)


def _format_reactions_summary(reactions: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for react in reactions:
        emoji = str(react.get("emoji") or "").strip()
        count = int(react.get("count") or 1)
        if emoji:
            parts.append(f"{emoji} {count}")
    return ", ".join(parts)


def export_chat_txt(db: ArchiveDB, target_id: str, output_path: Path) -> Path:
    """Export a single chat or merged group to a readable Russian UTF-8 TXT transcript."""
    chat = db.get_chat(target_id)
    if chat is None:
        raise ValueError(f"Чат не найден: {target_id}")

    out = Path(output_path)
    safe_fs_path(out.parent).mkdir(parents=True, exist_ok=True)

    custom_map = db.get_custom_platform_map()
    sources = chat.get("sources") or []
    sources_str = format_source_label(sources, custom_map, sep=", ") or "Неизвестно"
    multi_source = len(sources) > 1

    with open(safe_fs_path(out), "w", encoding="utf-8", newline="\n") as fp:
        fp.write(f"Чат: {chat['title']}\n")
        fp.write(f"Источники: {sources_str}\n")
        fp.write(f"Сообщений: {chat.get('message_count', 0)}\n")
        fp.write("Создано в Чат БК (локальный архив)\n")
        fp.write("=" * 60 + "\n")

        current_day: str | None = None
        for msg in db.iter_all_messages(target_id):
            ts = int(msg["timestamp_utc"])
            dt = _unix_sec_to_dt(ts)
            day_str = dt.strftime("%d.%m.%Y")
            time_str = dt.strftime("%H:%M:%S")

            if day_str != current_day:
                current_day = day_str
                fp.write(f"\n========== {day_str} ==========\n\n")

            author = (msg.get("author") or "").strip()
            msg_type = str(msg.get("type") or "text")
            if not author:
                author = "Система" if msg_type == "system" else "Без имени"

            src_short = get_platform_meta(str(msg.get("source") or ""), custom_map).short_label
            src_tag = f" [{src_short}]" if multi_source else ""
            edited_tag = " (изменено)" if msg.get("edited") else ""

            fp.write(f"[{time_str}]{src_tag} {author}{edited_tag}:\n")

            reply_preview = msg.get("reply_preview")
            if isinstance(reply_preview, dict):
                rep_author = reply_preview.get("author") or "сообщение"
                rep_text = (reply_preview.get("text") or "").replace("\n", " ")
                fp.write(f"  ↳ Ответ на {rep_author}: {rep_text}\n")
            elif msg.get("reply_to"):
                fp.write(f"  ↳ Ответ на сообщение #{msg['reply_to']}\n")

            if msg.get("forwarded_from"):
                fp.write(f"  ↪ Переслано от: {msg['forwarded_from']}\n")

            text = (msg.get("text") or "").strip()
            if msg_type == "deleted" and not text:
                fp.write("  [Сообщение удалено]\n")
            elif text:
                for line in text.splitlines():
                    fp.write(f"  {line}\n")

            extra = msg.get("extra") or {}
            if msg_type == "poll" and isinstance(extra.get("poll"), dict):
                poll = extra["poll"]
                opts = poll.get("options") or poll.get("answers") or []
                if not text:
                    fp.write(f"  [Опрос] {poll.get('question', '')}\n")
                already_has_opts = bool(text) and bool(opts) and all(
                    str(opt.get("text") or "") and str(opt.get("text")) in text
                    for opt in opts
                    if isinstance(opt, dict)
                )
                if opts and not already_has_opts:
                    for opt in opts:
                        if not isinstance(opt, dict):
                            continue
                        votes = opt.get("voters") if opt.get("voters") is not None else opt.get("votes", 0)
                        fp.write(f"    • {opt.get('text', '')} ({votes})\n")
            elif msg_type == "location" and isinstance(extra.get("location"), dict):
                loc = extra["location"]
                if not text:
                    lat = loc.get("latitude")
                    lon = loc.get("longitude")
                    url = loc.get("url") or ""
                    if lat is not None and lon is not None:
                        fp.write(f"  [Геолокация: {lat}, {lon}] {url}\n".rstrip() + "\n")
                    elif url:
                        fp.write(f"  [Геолокация: {url}]\n")
            elif msg_type == "contact" and isinstance(extra.get("contact"), dict) and not msg.get("media"):
                c = extra["contact"]
                name = c.get("name") or f"{c.get('first_name', '')} {c.get('last_name', '')}".strip()
                phone = c.get("phone_number") or ""
                fp.write(f"  [Контакт: {name} {phone}]\n".replace(" ]", "]"))

            media_list = msg.get("media") or []
            if media_list:
                fp.write(f"  {_format_media_summary(media_list)}\n")

            reactions = msg.get("reactions") or []
            if reactions:
                fp.write(f"  Реакции: {_format_reactions_summary(reactions)}\n")

            fp.write("\n")

    return out


def export_chat_csv(db: ArchiveDB, target_id: str, output_path: Path) -> Path:
    """Export a chat or merged group to UTF-8-SIG CSV (Excel-friendly Cyrillic)."""
    chat = db.get_chat(target_id)
    if chat is None:
        raise ValueError(f"Чат не найден: {target_id}")

    out = Path(output_path)
    safe_fs_path(out.parent).mkdir(parents=True, exist_ok=True)

    with open(safe_fs_path(out), "w", encoding="utf-8-sig", newline="") as fp:
        writer = csv.writer(fp)
        writer.writerow(
            [
                "timestamp_iso",
                "source",
                "author",
                "type",
                "text",
                "reply_to",
                "forwarded_from",
                "media",
                "reactions",
            ]
        )
        for msg in db.iter_all_messages(target_id):
            media_summary = _format_media_summary(msg.get("media") or [])
            reactions_summary = _format_reactions_summary(msg.get("reactions") or [])
            writer.writerow(
                [
                    msg.get("timestamp_iso") or "",
                    msg.get("source") or "",
                    msg.get("author") or "",
                    msg.get("type") or "text",
                    msg.get("text") or "",
                    msg.get("reply_to") or "",
                    msg.get("forwarded_from") or "",
                    media_summary,
                    reactions_summary,
                ]
            )

    return out
