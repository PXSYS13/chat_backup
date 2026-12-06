"""Discord export parser: DiscordChatExporter JSON and official Discord Data Package."""

from __future__ import annotations

from contextlib import ExitStack
import csv
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path, PurePosixPath
from typing import Any, Callable
import zipfile

from chatbk.core.models import (
    ChatInfo,
    MediaItem,
    Message,
    MessageType,
    ParsedChat,
    Reaction,
)
from chatbk.parsers.base import (
    BaseParser,
    DirMediaResolver,
    ExportFormatError,
    ParseSession,
    ZipMediaResolver,
    classify_media_kind,
    decode_zip_name_variants,
    extract_url_entities,
    is_junk_zip_entry,
    parse_flexible_datetime,
    safe_fs_path,
)

_DISCORD_SOURCE = "discord"


def _looks_like_dce_json_bytes(raw: bytes) -> bool:
    """Detect DiscordChatExporter JSON (contains guild + channel + messages)."""
    try:
        text = raw[:65536].decode("utf-8-sig", errors="ignore")
    except Exception:
        return False
    return '"guild"' in text and '"channel"' in text and '"messages"' in text


def _is_dce_dict(obj: Any) -> bool:
    return (
        isinstance(obj, dict)
        and isinstance(obj.get("channel"), dict)
        and isinstance(obj.get("messages"), list)
        and ("guild" in obj or "exportedAt" in obj)
    )


def _parse_dce_chat(
    data: dict[str, Any],
    media_resolver: DirMediaResolver | ZipMediaResolver | None,
) -> ParsedChat:
    guild = data.get("guild") if isinstance(data.get("guild"), dict) else {}
    channel = data.get("channel") if isinstance(data.get("channel"), dict) else {}

    ch_id = str(channel.get("id") or "unknown")
    ch_name = str(channel.get("name") or f"channel-{ch_id}").strip()
    ch_type_raw = str(channel.get("type") or "").strip().lower()
    guild_name = str(guild.get("name") or "").strip()

    if "directmessage" in ch_type_raw and "group" not in ch_type_raw:
        chat_type = "personal"
        title = ch_name
    elif "directmessagegroup" in ch_type_raw:
        chat_type = "group"
        title = ch_name
    else:
        chat_type = "group"
        if guild_name and guild_name.lower() != "direct messages":
            title = f"{guild_name} — #{ch_name}"
        else:
            title = f"#{ch_name}"

    ext_id = f"dc:{ch_id}"
    participants: list[str] = []
    seen_parts: set[str] = set()
    messages_out: list[Message] = []

    for idx, raw_msg in enumerate(data.get("messages") or []):
        if not isinstance(raw_msg, dict):
            continue
        msg_id = str(raw_msg.get("id") or f"dc_{idx}")
        raw_type = str(raw_msg.get("type") or "Default").strip()
        ts_utc, src_tz = parse_flexible_datetime(raw_msg.get("timestamp"))
        if ts_utc is None:
            ts_utc = datetime(1970, 1, 1, tzinfo=timezone.utc)
        edited_utc, _ = parse_flexible_datetime(raw_msg.get("timestampEdited"))

        author_obj = raw_msg.get("author") if isinstance(raw_msg.get("author"), dict) else {}
        author = str(author_obj.get("nickname") or author_obj.get("name") or "").strip()
        author_id = str(author_obj["id"]) if author_obj.get("id") is not None else None
        if author and author not in seen_parts and len(seen_parts) < 200:
            seen_parts.add(author)
            participants.append(author)

        content = str(raw_msg.get("content") or "")
        extra: dict[str, Any] = {}
        if guild_name:
            extra["guild"] = guild_name
        if ch_name:
            extra["channel"] = ch_name

        ref = raw_msg.get("reference")
        reply_to = str(ref["messageId"]) if isinstance(ref, dict) and ref.get("messageId") else None

        # Attachments (resolve local exported media if available, otherwise mark remote)
        media_items: list[MediaItem] = []
        for att in raw_msg.get("attachments") or []:
            if not isinstance(att, dict):
                continue
            url = str(att.get("url") or "").strip()
            fname = str(att.get("fileName") or PurePosixPath(url.split("?", 1)[0]).name or "attachment")
            size_b = int(att["fileSizeBytes"]) if isinstance(att.get("fileSizeBytes"), (int, float)) else None
            kind, mime = classify_media_kind(fname)

            resolved_ok = False
            rel_path: str | None = None
            actual_sz: int | None = None
            if media_resolver is not None:
                if url and not url.startswith(("http://", "https://")):
                    resolved_ok, rel_path, actual_sz = media_resolver.resolve(url)
                if not resolved_ok:
                    resolved_ok, rel_path, actual_sz = media_resolver.resolve(fname)

            if url.startswith(("http://", "https://")):
                extra.setdefault("attachment_urls", []).append(url)

            media_items.append(
                MediaItem(
                    kind=kind,
                    filename=fname,
                    source_path=rel_path if resolved_ok else None,
                    mime_type=mime,
                    missing=not resolved_ok,
                    missing_reason=None if resolved_ok else "внешний файл Discord (не скачан локально)",
                    size_bytes=actual_sz if actual_sz is not None else size_b,
                )
            )

        # Stickers
        for stk in raw_msg.get("stickers") or []:
            if not isinstance(stk, dict):
                continue
            sname = str(stk.get("name") or "sticker")
            surl = str(stk.get("sourceUrl") or "")
            resolved_ok, rel_path, actual_sz = (
                media_resolver.resolve(surl)
                if (media_resolver is not None and surl and not surl.startswith(("http://", "https://")))
                else (False, None, None)
            )
            media_items.append(
                MediaItem(
                    kind="sticker",
                    filename=sname,
                    source_path=rel_path if resolved_ok else None,
                    mime_type="image/png",
                    missing=not resolved_ok,
                    missing_reason=None if resolved_ok else "стикер Discord",
                    size_bytes=actual_sz,
                )
            )

        # Embeds
        raw_embeds = raw_msg.get("embeds")
        if isinstance(raw_embeds, list) and raw_embeds:
            compact_embeds: list[dict[str, Any]] = []
            embed_lines: list[str] = []
            for emb in raw_embeds:
                if not isinstance(emb, dict):
                    continue
                etitle = str(emb.get("title") or "").strip()
                edesc = str(emb.get("description") or "").strip()
                eurl = str(emb.get("url") or "").strip()
                compact_embeds.append({"title": etitle, "description": edesc, "url": eurl})
                if not content:
                    parts = [p for p in (etitle, edesc, eurl) if p]
                    if parts:
                        embed_lines.append(" — ".join(parts))
            if compact_embeds:
                extra["embeds"] = compact_embeds
            if not content and embed_lines:
                content = "\n".join(embed_lines)

        # Reactions
        reactions: list[Reaction] = []
        for react in raw_msg.get("reactions") or []:
            if not isinstance(react, dict):
                continue
            emo_obj = react.get("emoji")
            emoji = str(emo_obj.get("name") or "") if isinstance(emo_obj, dict) else str(emo_obj or "")
            if not emoji:
                continue
            cnt = int(react.get("count") or 1)
            users = [
                str(u.get("nickname") or u.get("name") or "")
                for u in (react.get("users") or [])
                if isinstance(u, dict) and (u.get("nickname") or u.get("name"))
            ]
            reactions.append(Reaction(emoji=emoji, count=max(1, cnt), authors=users))

        # Message type mapping
        low_t = raw_type.lower()
        if low_t == "call":
            msg_type = MessageType.CALL
            if not content:
                content = "Звонок Discord"
        elif low_t in ("channelpinnedmessage", "guildmemberjoin", "recipientadd", "recipientremove", "channelnamechange", "channeliconchange", "threadcreated"):
            msg_type = MessageType.SYSTEM
            extra["discord_type"] = raw_type
            if not content:
                content = f"{author}: {raw_type}" if author else raw_type
        elif any(m.kind == "sticker" for m in media_items) and not content:
            msg_type = MessageType.STICKER
        elif media_items:
            msg_type = MessageType.MEDIA
        else:
            msg_type = MessageType.TEXT

        messages_out.append(
            Message(
                source=_DISCORD_SOURCE,
                chat_id=ext_id,
                msg_id=msg_id,
                timestamp_utc=ts_utc,
                source_tz=src_tz,
                author=author,
                author_id=author_id,
                text=content,
                entities=extract_url_entities(content),
                type=msg_type,
                reply_to=reply_to,
                media=media_items,
                edited=edited_utc,
                reactions=reactions,
                extra=extra,
            )
        )

    messages_out.sort(key=lambda m: (m.timestamp_utc, m.msg_id))
    chat_info = ChatInfo(
        source=_DISCORD_SOURCE,
        external_id=ext_id,
        title=title,
        chat_type=chat_type,
        participants=participants,
    )
    return ParsedChat(
        chat=chat_info,
        messages=iter(messages_out),
        media_opener=media_resolver.open if media_resolver is not None else None,
    )


def _build_package_chat(
    channel_id: str,
    title: str,
    chat_type: str,
    self_author: str,
    self_id: str | None,
    rows: list[dict[str, Any]],
) -> ParsedChat:
    ext_id = f"dc:{channel_id}"
    messages_out: list[Message] = []
    for idx, row in enumerate(rows):
        msg_id = str(row.get("ID") or row.get("id") or f"dcp_{idx}")
        ts_utc, src_tz = parse_flexible_datetime(row.get("Timestamp") or row.get("timestamp"))
        if ts_utc is None:
            ts_utc = datetime(1970, 1, 1, tzinfo=timezone.utc)
        text = str(row.get("Contents") or row.get("contents") or "")
        raw_att = str(row.get("Attachments") or row.get("attachments") or "").strip()

        media_items: list[MediaItem] = []
        extra: dict[str, Any] = {}
        if raw_att:
            for url in raw_att.split():
                clean_u = url.strip()
                if not clean_u:
                    continue
                fname = PurePosixPath(clean_u.split("?", 1)[0]).name or "attachment"
                kind, mime = classify_media_kind(fname)
                extra.setdefault("attachment_urls", []).append(clean_u)
                media_items.append(
                    MediaItem(
                        kind=kind,
                        filename=fname,
                        source_path=None,
                        mime_type=mime,
                        missing=True,
                        missing_reason="внешняя ссылка Discord Data Package",
                    )
                )

        msg_type = MessageType.MEDIA if media_items else MessageType.TEXT
        messages_out.append(
            Message(
                source=_DISCORD_SOURCE,
                chat_id=ext_id,
                msg_id=msg_id,
                timestamp_utc=ts_utc,
                source_tz=src_tz,
                author=self_author,
                author_id=self_id,
                text=text,
                entities=extract_url_entities(text),
                type=msg_type,
                media=media_items,
                extra=extra,
            )
        )

    messages_out.sort(key=lambda m: (m.timestamp_utc, m.msg_id))
    chat_info = ChatInfo(
        source=_DISCORD_SOURCE,
        external_id=ext_id,
        title=title or f"Discord {channel_id}",
        chat_type=chat_type,
        participants=[self_author] if self_author else [],
    )
    return ParsedChat(chat=chat_info, messages=iter(messages_out))


def _resolve_package_channel_meta(
    channel_id: str,
    index_map: dict[str, Any],
    channel_json: dict[str, Any] | None,
) -> tuple[str, str]:
    title = ""
    chat_type = "personal"
    if isinstance(channel_json, dict):
        ch_type = str(channel_json.get("type") or "").upper()
        if ch_type in ("DM", "1"):
            chat_type = "personal"
        elif ch_type:
            chat_type = "group"
        ch_name = str(channel_json.get("name") or "").strip()
        guild_obj = channel_json.get("guild")
        guild_name = str(guild_obj.get("name") or "").strip() if isinstance(guild_obj, dict) else ""
        if guild_name and ch_name:
            title = f"{guild_name} — #{ch_name}"
        elif ch_name:
            title = ch_name
    idx_title = index_map.get(channel_id)
    if not title and isinstance(idx_title, str) and idx_title.strip():
        title = idx_title.strip()
        if title.lower().startswith("direct message with "):
            title = title[len("direct message with ") :].strip()
            chat_type = "personal"
    return title or f"Discord {channel_id}", chat_type


def _find_discord_package_dir(root: Path) -> Path | None:
    """Return the `messages` folder inside an official Discord Data Package directory."""
    candidates = [root / "messages", root]
    try:
        for child in sorted(safe_fs_path(root).iterdir()):
            if child.is_dir():
                candidates.append(child / "messages")
    except OSError:
        pass
    for cand in candidates:
        sc = safe_fs_path(cand)
        if not sc.is_dir():
            continue
        if (sc / "index.json").is_file():
            try:
                for sub in sc.iterdir():
                    if sub.is_dir() and ((sub / "messages.csv").is_file() or (sub / "messages.json").is_file()):
                        return cand
            except OSError:
                continue
    return None


def _parse_discord_package_dir(
    root: Path,
    messages_dir: Path,
    progress_cb: Callable[[int, int | None, str], None] | None,
) -> list[ParsedChat]:
    self_author = "Я"
    self_id: str | None = None
    for user_cand in (messages_dir.parent / "account" / "user.json", root / "account" / "user.json"):
        su = safe_fs_path(user_cand)
        if su.is_file():
            try:
                uobj = json.loads(su.read_bytes().decode("utf-8-sig"))
                if isinstance(uobj, dict):
                    self_author = str(uobj.get("global_name") or uobj.get("username") or "Я")
                    if uobj.get("id") is not None:
                        self_id = str(uobj["id"])
                    break
            except (OSError, json.JSONDecodeError):
                pass

    index_map: dict[str, Any] = {}
    try:
        idx_obj = json.loads(safe_fs_path(messages_dir / "index.json").read_bytes().decode("utf-8-sig"))
        if isinstance(idx_obj, dict):
            index_map = idx_obj
    except (OSError, json.JSONDecodeError):
        pass

    ch_dirs = sorted(
        [d for d in safe_fs_path(messages_dir).iterdir() if d.is_dir()],
        key=lambda p: p.name,
    )
    chats: list[ParsedChat] = []
    for idx, cdir in enumerate(ch_dirs, start=1):
        csv_f = cdir / "messages.csv"
        json_f = cdir / "messages.json"
        if not csv_f.is_file() and not json_f.is_file():
            continue
        ch_json: dict[str, Any] | None = None
        if (cdir / "channel.json").is_file():
            try:
                ch_json = json.loads((cdir / "channel.json").read_bytes().decode("utf-8-sig"))
            except (OSError, json.JSONDecodeError):
                ch_json = None

        raw_cid = str(ch_json["id"]) if isinstance(ch_json, dict) and ch_json.get("id") else cdir.name.lstrip("c")
        title, chat_type = _resolve_package_channel_meta(raw_cid, index_map, ch_json)

        rows: list[dict[str, Any]] = []
        if json_f.is_file():
            try:
                parsed_rows = json.loads(json_f.read_bytes().decode("utf-8-sig"))
                if isinstance(parsed_rows, list):
                    rows = [r for r in parsed_rows if isinstance(r, dict)]
            except (OSError, json.JSONDecodeError):
                rows = []
        elif csv_f.is_file():
            try:
                with open(csv_f, "r", encoding="utf-8-sig", errors="replace", newline="") as fp:
                    rows = list(csv.DictReader(fp))
            except OSError:
                rows = []

        if progress_cb:
            progress_cb(idx, len(ch_dirs), f"Разбор Discord Data Package: {idx}/{len(ch_dirs)}")
        chats.append(_build_package_chat(raw_cid, title, chat_type, self_author, self_id, rows))
    return chats


def _parse_discord_package_zip(
    zf: zipfile.ZipFile,
    progress_cb: Callable[[int, int | None, str], None] | None,
) -> list[ParsedChat]:
    entries: dict[str, zipfile.ZipInfo] = {}
    for info in zf.infolist():
        if info.is_dir():
            continue
        variants = decode_zip_name_variants(info)
        if any(is_junk_zip_entry(v) for v in variants):
            continue
        posix = variants[0].replace("\\", "/").lstrip("/")
        entries[posix] = info

    index_key = next((k for k in entries if k.lower().endswith("messages/index.json") or k.lower() == "index.json"), None)
    if index_key is None:
        return []
    msg_prefix = index_key[: -len("index.json")]

    # User profile
    self_author = "Я"
    self_id: str | None = None
    user_key = next((k for k in entries if k.lower().endswith("account/user.json")), None)
    if user_key:
        try:
            uobj = json.loads(zf.read(entries[user_key]).decode("utf-8-sig"))
            if isinstance(uobj, dict):
                self_author = str(uobj.get("global_name") or uobj.get("username") or "Я")
                if uobj.get("id") is not None:
                    self_id = str(uobj["id"])
        except (OSError, json.JSONDecodeError):
            pass

    index_map: dict[str, Any] = {}
    try:
        obj = json.loads(zf.read(entries[index_key]).decode("utf-8-sig"))
        if isinstance(obj, dict):
            index_map = obj
    except (OSError, json.JSONDecodeError):
        pass

    # Group files by channel subdir under msg_prefix
    by_ch: dict[str, dict[str, zipfile.ZipInfo]] = {}
    for key, info in entries.items():
        if not key.startswith(msg_prefix):
            continue
        rel = key[len(msg_prefix) :]
        parts = [p for p in rel.split("/") if p]
        if len(parts) == 2 and parts[1].lower() in ("messages.csv", "messages.json", "channel.json"):
            by_ch.setdefault(parts[0], {})[parts[1].lower()] = info

    chats: list[ParsedChat] = []
    sorted_chs = sorted(by_ch.items())
    for idx, (folder_name, files_map) in enumerate(sorted_chs, start=1):
        if "messages.csv" not in files_map and "messages.json" not in files_map:
            continue
        ch_json: dict[str, Any] | None = None
        if "channel.json" in files_map:
            try:
                ch_json = json.loads(zf.read(files_map["channel.json"]).decode("utf-8-sig"))
            except (OSError, json.JSONDecodeError):
                ch_json = None
        raw_cid = str(ch_json["id"]) if isinstance(ch_json, dict) and ch_json.get("id") else folder_name.lstrip("c")
        title, chat_type = _resolve_package_channel_meta(raw_cid, index_map, ch_json)

        rows: list[dict[str, Any]] = []
        if "messages.json" in files_map:
            try:
                parsed_rows = json.loads(zf.read(files_map["messages.json"]).decode("utf-8-sig"))
                if isinstance(parsed_rows, list):
                    rows = [r for r in parsed_rows if isinstance(r, dict)]
            except (OSError, json.JSONDecodeError):
                rows = []
        elif "messages.csv" in files_map:
            text_csv = zf.read(files_map["messages.csv"]).decode("utf-8-sig", errors="replace")
            rows = list(csv.DictReader(io.StringIO(text_csv)))

        if progress_cb:
            progress_cb(idx, len(sorted_chs), f"Разбор Discord Data Package: {idx}/{len(sorted_chs)}")
        chats.append(_build_package_chat(raw_cid, title, chat_type, self_author, self_id, rows))
    return chats


class DiscordParser(BaseParser):
    """Parser for DiscordChatExporter JSON and official Discord Data Package archives."""

    name = _DISCORD_SOURCE
    display_name = "Discord"
    priority = 15

    def can_parse(self, path: Path) -> bool:
        target = Path(path)
        sf = safe_fs_path(target)
        if not sf.exists():
            return False

        if sf.is_file():
            suffix = target.suffix.lower()
            if suffix == ".json":
                try:
                    with open(sf, "rb") as fp:
                        return _looks_like_dce_json_bytes(fp.read(65536))
                except OSError:
                    return False
            if suffix == ".zip":
                try:
                    with zipfile.ZipFile(sf, "r") as zf:
                        names = [
                            decode_zip_name_variants(i)[0].replace("\\", "/").lstrip("/").lower()
                            for i in zf.infolist()
                            if not i.is_dir()
                        ]
                        has_pkg = any(n.endswith("messages/index.json") or n == "index.json" for n in names) and any(
                            n.endswith(("/messages.csv", "/messages.json")) for n in names
                        )
                        if has_pkg:
                            return True
                        for info in zf.infolist():
                            if not info.is_dir() and info.filename.lower().endswith(".json"):
                                with zf.open(info, "r") as fp:
                                    if _looks_like_dce_json_bytes(fp.read(65536)):
                                        return True
                except (OSError, zipfile.BadZipFile):
                    return False
            return False

        if sf.is_dir():
            if _find_discord_package_dir(target) is not None:
                return True
            try:
                for child in sorted(sf.iterdir()):
                    if child.is_file() and child.suffix.lower() == ".json":
                        with open(safe_fs_path(child), "rb") as fp:
                            if _looks_like_dce_json_bytes(fp.read(65536)):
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
        _ = options
        target = Path(path)
        sf = safe_fs_path(target)
        if not sf.exists():
            raise ExportFormatError(
                f"Файл или папка экспорта Discord не найдены: {target}",
                source_hint=_DISCORD_SOURCE,
                guide_key=_DISCORD_SOURCE,
            )

        stack = ExitStack()
        try:
            chats: list[ParsedChat] = []

            if sf.is_file() and target.suffix.lower() == ".json":
                try:
                    data = json.loads(sf.read_bytes().decode("utf-8-sig"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ExportFormatError(
                        f"Повреждённый JSON-файл Discord: {exc}",
                        source_hint=_DISCORD_SOURCE,
                        guide_key=_DISCORD_SOURCE,
                    ) from exc
                if not _is_dce_dict(data):
                    raise ExportFormatError(
                        "Этот JSON-файл не похож на экспорт DiscordChatExporter (ожидаются поля guild, channel, messages).",
                        source_hint=_DISCORD_SOURCE,
                        guide_key=_DISCORD_SOURCE,
                    )
                chats.append(_parse_dce_chat(data, DirMediaResolver(target.parent)))

            elif sf.is_file() and target.suffix.lower() == ".zip":
                try:
                    zf = stack.enter_context(zipfile.ZipFile(sf, "r"))
                except (OSError, zipfile.BadZipFile) as exc:
                    raise ExportFormatError(
                        "ZIP-архив Discord повреждён или не открывается.",
                        source_hint=_DISCORD_SOURCE,
                        guide_key=_DISCORD_SOURCE,
                    ) from exc

                pkg_chats = _parse_discord_package_zip(zf, progress_cb)
                if pkg_chats:
                    chats.extend(pkg_chats)
                else:
                    z_res = ZipMediaResolver(zf)
                    for info in zf.infolist():
                        if info.is_dir() or not info.filename.lower().endswith(".json"):
                            continue
                        raw = zf.read(info)
                        if not _looks_like_dce_json_bytes(raw):
                            continue
                        try:
                            obj = json.loads(raw.decode("utf-8-sig"))
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            continue
                        if _is_dce_dict(obj):
                            chats.append(_parse_dce_chat(obj, z_res))

            elif sf.is_dir():
                pkg_dir = _find_discord_package_dir(target)
                if pkg_dir is not None:
                    chats.extend(_parse_discord_package_dir(target, pkg_dir, progress_cb))
                else:
                    d_res = DirMediaResolver(target)
                    for root_str, dirs, files in os.walk(os.fspath(sf)):
                        dirs[:] = [d for d in dirs if d != "__MACOSX"]
                        for fname in sorted(files):
                            if not fname.lower().endswith(".json"):
                                continue
                            fpath = Path(root_str) / fname
                            try:
                                raw = safe_fs_path(fpath).read_bytes()
                                if not _looks_like_dce_json_bytes(raw):
                                    continue
                                obj = json.loads(raw.decode("utf-8-sig"))
                            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                                continue
                            if _is_dce_dict(obj):
                                chats.append(_parse_dce_chat(obj, d_res))

            if not chats:
                raise ExportFormatError(
                    "В выбранном источнике не найдено переписок Discord. "
                    "Поддерживаются DiscordChatExporter JSON и официальный Discord Data Package (.zip или папка).",
                    source_hint=_DISCORD_SOURCE,
                    guide_key=_DISCORD_SOURCE,
                )

            return ParseSession(iter(chats), close_cb=stack.close)
        except Exception:
            stack.close()
            raise
