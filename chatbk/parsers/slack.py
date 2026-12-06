"""Slack workspace export parser (folder or ZIP, pure stdlib).

Supports official Slack workspace exports containing ``users.json``,
``channels.json`` / ``groups.json`` / ``dms.json`` / ``mpims.json``, and
per-channel ``<channel>/<YYYY-MM-DD>.json`` daily message files, as well as
single-channel folders with Slack daily JSON files.
"""

from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime
import html as html_lib
import json
from pathlib import Path, PurePosixPath
import re
import unicodedata
from typing import Any, Callable, Iterator
import zipfile

from chatbk.core.models import (
    ChatInfo,
    MediaItem,
    Message,
    MessageType,
    ParsedChat,
    Reaction,
    TextEntity,
)
from chatbk.parsers.base import (
    BaseParser,
    DirMediaResolver,
    ExportFormatError,
    ParseSession,
    ZipMediaResolver,
    classify_media_kind,
    datetime_from_unix_safe,
    decode_zip_name_variants,
    extract_url_entities,
    is_junk_zip_entry,
    safe_fs_path,
)

SOURCE_SLACK = "slack"

_DAY_FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\.json$", re.IGNORECASE)
_SLACK_TS_RE = re.compile(r"^\d{9,11}(?:\.\d+)?$")
_SLACK_TOKEN_RE = re.compile(r"<([^<>]+)>")

_CHANNEL_META_FILES = ("channels.json", "groups.json", "dms.json", "mpims.json")

_SYSTEM_SUBTYPES = frozenset({
    "channel_join",
    "channel_leave",
    "channel_topic",
    "channel_purpose",
    "channel_name",
    "channel_archive",
    "channel_unarchive",
    "group_join",
    "group_leave",
    "group_topic",
    "group_purpose",
    "group_name",
    "group_archive",
    "group_unarchive",
    "pinned_item",
    "unpinned_item",
    "channel_convert_to_private",
    "channel_convert_to_public",
})

_DELETED_SUBTYPES = frozenset({"tombstone", "message_deleted"})

_SLACK_EMOJI_MAP: dict[str, str] = {
    "+1": "👍",
    "thumbsup": "👍",
    "-1": "👎",
    "thumbsdown": "👎",
    "heart": "❤️",
    "red_heart": "❤️",
    "fire": "🔥",
    "joy": "😂",
    "laughing": "😆",
    "smile": "😄",
    "slightly_smiling_face": "🙂",
    "wink": "😉",
    "sob": "😭",
    "cry": "😢",
    "tada": "🎉",
    "clap": "👏",
    "pray": "🙏",
    "eyes": "👀",
    "rocket": "🚀",
    "100": "💯",
    "white_check_mark": "✅",
    "heavy_check_mark": "✔️",
    "x": "❌",
    "ok_hand": "👌",
    "thinking_face": "🤔",
    "wave": "👋",
    "star": "⭐",
    "sparkles": "✨",
    "raised_hands": "🙌",
}


def _decode_json_bytes(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def _read_json_file(path: Path) -> Any:
    try:
        with open(safe_fs_path(path), "rb") as fh:
            return _decode_json_bytes(fh.read())
    except OSError:
        return None


def _looks_like_slack_day_messages(obj: Any) -> bool:
    if not isinstance(obj, list) or not obj:
        return False
    checked = 0
    matched = 0
    for item in obj[:15]:
        if not isinstance(item, dict):
            continue
        checked += 1
        ts = item.get("ts")
        if (
            item.get("type") == "message"
            and isinstance(ts, str)
            and _SLACK_TS_RE.match(ts.strip())
        ):
            matched += 1
    return checked > 0 and matched > 0


def _looks_like_slack_users(obj: Any) -> bool:
    if not isinstance(obj, list) or not obj:
        return False
    first = obj[0]
    if not isinstance(first, dict):
        return False
    uid = first.get("id")
    return isinstance(uid, str) and (
        "profile" in first or "team_id" in first or "real_name" in first or "is_bot" in first
    )


def _find_zip_workspace_root(zf: zipfile.ZipFile) -> tuple[str, dict[str, zipfile.ZipInfo]] | None:
    """Locate Slack workspace root prefix and map normalized relative paths to ZipInfo."""
    entries: list[tuple[str, zipfile.ZipInfo]] = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        variants = decode_zip_name_variants(info)
        if any(is_junk_zip_entry(v) for v in variants):
            continue
        posix = variants[0].replace("\\", "/").lstrip("/")
        entries.append((posix, info))

    if not entries:
        return None

    candidate_roots: list[str] = [""]
    for posix, _ in entries:
        parts = PurePosixPath(posix).parts
        if parts and parts[-1].lower() in ("users.json", *_CHANNEL_META_FILES):
            prefix = "/".join(parts[:-1])
            if prefix not in candidate_roots:
                candidate_roots.append(prefix)

    top_dirs = {PurePosixPath(p).parts[0] for p, _ in entries if len(PurePosixPath(p).parts) >= 2}
    if len(top_dirs) == 1:
        only_top = next(iter(top_dirs))
        if only_top not in candidate_roots:
            candidate_roots.append(only_top)

    prepared: list[tuple[str, dict[str, zipfile.ZipInfo]]] = []
    for prefix in candidate_roots:
        slash = f"{prefix}/" if prefix else ""
        rel_map: dict[str, zipfile.ZipInfo] = {}
        for posix, info in entries:
            if slash:
                if not posix.startswith(slash):
                    continue
                rel = posix[len(slash) :]
            else:
                rel = posix
            rel_map[rel] = info
        prepared.append((prefix, rel_map))

    # Pass 1: prefer prefixes that contain workspace metadata (users.json)
    for prefix, rel_map in prepared:
        lower_to_info = {k.lower(): v for k, v in rel_map.items()}
        has_users = "users.json" in lower_to_info
        has_chan_meta = any(name in lower_to_info for name in _CHANNEL_META_FILES)
        day_files = [
            (rel, info)
            for rel, info in rel_map.items()
            if _DAY_FILE_RE.match(PurePosixPath(rel).name)
        ]
        if has_users and (has_chan_meta or day_files):
            users_obj = _decode_json_bytes(zf.read(lower_to_info["users.json"]))
            if _looks_like_slack_users(users_obj):
                return prefix, rel_map

    # Pass 2: fallback to single-channel or metadata-less daily JSON layout
    for prefix, rel_map in prepared:
        day_files = [
            (rel, info)
            for rel, info in rel_map.items()
            if _DAY_FILE_RE.match(PurePosixPath(rel).name)
        ]
        if day_files:
            _, sample_info = sorted(day_files, key=lambda kv: kv[0])[0]
            try:
                sample_obj = _decode_json_bytes(zf.read(sample_info))
            except (OSError, zipfile.BadZipFile, RuntimeError):
                sample_obj = None
            if _looks_like_slack_day_messages(sample_obj):
                return prefix, rel_map

    return None


def _parse_users_map(users_obj: Any) -> dict[str, str]:
    users: dict[str, str] = {}
    if not isinstance(users_obj, list):
        return users
    for item in users_obj:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("id") or "").strip()
        if not uid:
            continue
        profile = item.get("profile") if isinstance(item.get("profile"), dict) else {}
        name = (
            str(profile.get("display_name") or "").strip()
            or str(profile.get("real_name") or "").strip()
            or str(item.get("real_name") or "").strip()
            or str(item.get("name") or "").strip()
            or uid
        )
        users[uid] = unicodedata.normalize("NFC", name)
    return users


def _parse_channel_metadata(
    raw_meta: dict[str, Any],
    users_map: dict[str, str],
) -> dict[str, dict[str, Any]]:
    """Map channel folder name / ID -> metadata dict ({id, title, chat_type, topic, members})."""
    by_folder: dict[str, dict[str, Any]] = {}

    for meta_kind, entries in raw_meta.items():
        if not isinstance(entries, list):
            continue
        for item in entries:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("id") or "").strip()
            cname = str(item.get("name") or "").strip()
            members_raw = item.get("members") if isinstance(item.get("members"), list) else []
            member_names = [users_map.get(str(m), str(m)) for m in members_raw if m]

            if meta_kind == "dms.json":
                chat_type = "group" if len(member_names) > 2 else "personal"
                title = ", ".join(member_names) if member_names else (cid or "Slack DM")
                folder_keys = [k for k in (cid, cname) if k]
            elif meta_kind == "mpims.json":
                chat_type = "group"
                title = ", ".join(member_names) if member_names else (cname or cid or "Slack Group DM")
                folder_keys = [k for k in (cname, cid) if k]
            else:
                chat_type = "channel"
                title = f"#{cname}" if cname else (cid or "Slack Channel")
                folder_keys = [k for k in (cname, cid) if k]

            purpose = item.get("purpose") if isinstance(item.get("purpose"), dict) else {}
            topic = item.get("topic") if isinstance(item.get("topic"), dict) else {}
            info_dict = {
                "id": cid or cname,
                "title": unicodedata.normalize("NFC", title),
                "chat_type": chat_type,
                "members": member_names,
                "topic": str(topic.get("value") or purpose.get("value") or "").strip() or None,
                "kind": meta_kind.replace(".json", ""),
            }
            for fk in folder_keys:
                by_folder[fk] = info_dict
                by_folder[fk.lower()] = info_dict
    return by_folder


def _extract_blocks_fallback_text(blocks: Any) -> str:
    if not isinstance(blocks, list):
        return ""
    parts: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            ntype = node.get("type")
            if ntype == "text" and isinstance(node.get("text"), str):
                parts.append(node["text"])
            elif ntype == "user" and node.get("user_id"):
                parts.append(f"<@{node['user_id']}>")
            elif ntype == "link" and node.get("url"):
                label = node.get("text") or node["url"]
                parts.append(f"<{node['url']}|{label}>")
            elif ntype == "emoji" and node.get("name"):
                parts.append(_format_slack_emoji(str(node["name"])))
            else:
                for key in ("text", "elements", "fields"):
                    if key in node:
                        _walk(node[key])
        elif isinstance(node, list):
            for child in node:
                _walk(child)

    _walk(blocks)
    return "".join(parts).strip()


def _format_slack_emoji(name: str) -> str:
    clean = name.strip().strip(":")
    base = clean.split("::", 1)[0]
    return _SLACK_EMOJI_MAP.get(base, f":{clean}:")


def _format_slack_mrkdwn(
    raw_text: str,
    users_map: dict[str, str],
    channels_by_id: dict[str, str],
) -> tuple[str, list[TextEntity]]:
    """Resolve Slack <@U...>, <#C...>, <!here>, and <url|label> tokens into clean text & entities."""
    if not raw_text:
        return "", []

    out_chunks: list[str] = []
    entities: list[TextEntity] = []
    cursor = 0
    out_len = 0

    for match in _SLACK_TOKEN_RE.finditer(raw_text):
        before = html_lib.unescape(raw_text[cursor : match.start()])
        if before:
            out_chunks.append(before)
            out_len += len(before)

        inner = match.group(1)
        if "|" in inner:
            target, label = inner.split("|", 1)
        else:
            target, label = inner, ""

        target = target.strip()
        label = html_lib.unescape(label.strip()) if label else ""

        if target.startswith("@"):
            uid = target[1:]
            display = users_map.get(uid) or label or uid
            rep = f"@{display}"
            entities.append(
                TextEntity(type="mention", offset=out_len, length=len(rep), extra={"user_id": uid})
            )
        elif target.startswith("#"):
            cid = target[1:]
            cname = label or channels_by_id.get(cid) or cid
            rep = cname if cname.startswith("#") else f"#{cname}"
        elif target.startswith("!"):
            cmd = target[1:]
            if cmd.startswith("subteam^"):
                rep = label if label.startswith("@") else f"@{label or 'group'}"
            elif cmd in ("here", "channel", "everyone"):
                rep = f"@{cmd}"
            elif label:
                rep = label
            else:
                rep = f"@{cmd}"
            entities.append(TextEntity(type="mention", offset=out_len, length=len(rep)))
        elif target.startswith(("http://", "https://")):
            url = html_lib.unescape(target)
            if label and label != url:
                rep = label
                entities.append(
                    TextEntity(type="text_link", offset=out_len, length=len(rep), extra={"href": url})
                )
            else:
                rep = url
                entities.append(
                    TextEntity(type="link", offset=out_len, length=len(rep), extra={"href": url})
                )
        elif target.startswith("mailto:"):
            addr = html_lib.unescape(target[7:])
            rep = label or addr
            entities.append(
                TextEntity(type="email", offset=out_len, length=len(rep), extra={"href": target})
            )
        else:
            rep = html_lib.unescape(match.group(0))

        out_chunks.append(rep)
        out_len += len(rep)
        cursor = match.end()

    tail = html_lib.unescape(raw_text[cursor:])
    if tail:
        out_chunks.append(tail)

    text = "".join(out_chunks)
    if not entities and "http" in text:
        entities = extract_url_entities(text)
    return text, entities


def _resolve_author(msg: dict[str, Any], users_map: dict[str, str]) -> tuple[str, str | None]:
    uid = msg.get("user")
    author_id = uid.strip() if isinstance(uid, str) and uid.strip() else None
    if author_id and author_id in users_map:
        return users_map[author_id], author_id
    up = msg.get("user_profile")
    if isinstance(up, dict):
        for key in ("display_name", "real_name", "name"):
            val = str(up.get(key) or "").strip()
            if val:
                return unicodedata.normalize("NFC", val), author_id
    bot_profile = msg.get("bot_profile")
    if isinstance(bot_profile, dict):
        bname = str(bot_profile.get("name") or "").strip()
        if bname:
            return unicodedata.normalize("NFC", bname), author_id or str(msg.get("bot_id") or "") or None
    username = str(msg.get("username") or "").strip()
    if username:
        return unicodedata.normalize("NFC", username), author_id
    if author_id:
        return author_id, author_id
    bot_id = str(msg.get("bot_id") or "").strip()
    if bot_id:
        return f"Bot ({bot_id})", bot_id
    return "Slack", None


def _parse_slack_channel_messages(
    raw_messages: list[dict[str, Any]],
    *,
    chat_ext_id: str,
    channel_folder: str,
    users_map: dict[str, str],
    channels_by_id: dict[str, str],
    resolver: DirMediaResolver | ZipMediaResolver,
) -> Iterator[Message]:
    def _sort_key(pair: tuple[int, dict[str, Any]]) -> tuple[float, int]:
        idx, m = pair
        try:
            return float(str(m.get("ts") or "0")), idx
        except ValueError:
            return 0.0, idx

    indexed = sorted(enumerate(raw_messages), key=_sort_key)
    for _, msg in indexed:
        if not isinstance(msg, dict):
            continue
        if msg.get("type") not in (None, "message"):
            continue
        raw_ts = str(msg.get("ts") or "").strip()
        if not raw_ts:
            continue
        try:
            ts_val = float(raw_ts)
        except ValueError:
            continue
        dt = datetime_from_unix_safe(ts_val)
        if dt is None:
            continue

        subtype = str(msg.get("subtype") or "").strip().lower()
        author, author_id = _resolve_author(msg, users_map)

        raw_text = msg.get("text")
        if not isinstance(raw_text, str):
            raw_text = ""
        if not raw_text.strip() and msg.get("blocks"):
            raw_text = _extract_blocks_fallback_text(msg.get("blocks"))

        text, entities = _format_slack_mrkdwn(raw_text, users_map, channels_by_id)

        # Append legacy Slack link/bot attachments summary
        legacy_atts = msg.get("attachments")
        if isinstance(legacy_atts, list) and legacy_atts:
            att_lines: list[str] = []
            for att in legacy_atts:
                if not isinstance(att, dict):
                    continue
                pieces: list[str] = []
                for field in ("pretext", "title", "text"):
                    val = str(att.get(field) or "").strip()
                    if val:
                        clean_val, _ = _format_slack_mrkdwn(val, users_map, channels_by_id)
                        pieces.append(clean_val)
                if not pieces and att.get("fallback"):
                    clean_fb, _ = _format_slack_mrkdwn(str(att["fallback"]), users_map, channels_by_id)
                    pieces.append(clean_fb)
                link = str(att.get("title_link") or att.get("from_url") or "").strip()
                if link and link not in " ".join(pieces):
                    pieces.append(link)
                if pieces:
                    att_lines.append(" — ".join(pieces))
            if att_lines:
                joined = "\n".join(att_lines)
                text = f"{text}\n{joined}".strip() if text else joined

        # Resolve attached files
        media_items: list[MediaItem] = []
        raw_files = msg.get("files")
        if isinstance(raw_files, list):
            for fobj in raw_files:
                if not isinstance(fobj, dict):
                    continue
                fid = str(fobj.get("id") or "").strip()
                fname = str(fobj.get("name") or fobj.get("title") or fid or "file").strip()
                explicit_mime = fobj.get("mimetype") if isinstance(fobj.get("mimetype"), str) else None
                kind, mime = classify_media_kind(fname, explicit_mime)
                size_bytes = fobj.get("size") if isinstance(fobj.get("size"), int) else None

                candidates = [
                    f"{channel_folder}/{fname}" if channel_folder else fname,
                    f"files/{fid}_{fname}" if fid else "",
                    f"files/{fname}",
                    f"{fid}_{fname}" if fid else "",
                    fname,
                ]
                found = False
                resolved_rel: str | None = None
                resolved_size = size_bytes
                for cand in candidates:
                    if not cand:
                        continue
                    ok, rel, sz = resolver.resolve(cand, fallback_basename=True)
                    if ok:
                        found = True
                        resolved_rel = rel
                        if sz is not None:
                            resolved_size = sz
                        break

                media_items.append(
                    MediaItem(
                        kind=kind,
                        filename=fname,
                        source_path=resolved_rel if found else None,
                        mime_type=mime,
                        width=fobj.get("original_w") if isinstance(fobj.get("original_w"), int) else None,
                        height=fobj.get("original_h") if isinstance(fobj.get("original_h"), int) else None,
                        size_bytes=resolved_size,
                        missing=not found,
                        missing_reason=None if found else "file_not_in_export",
                    )
                )

        # Reply / thread linkage
        reply_to: str | None = None
        thread_ts = str(msg.get("thread_ts") or "").strip()
        if thread_ts and thread_ts != raw_ts:
            reply_to = thread_ts

        # Edited timestamp
        edited_at: datetime | None = None
        edited = msg.get("edited")
        if isinstance(edited, dict) and edited.get("ts"):
            try:
                edited_at = datetime_from_unix_safe(float(str(edited["ts"])))
            except ValueError:
                edited_at = None

        # Reactions
        reactions: list[Reaction] = []
        raw_reactions = msg.get("reactions")
        if isinstance(raw_reactions, list) and raw_reactions:
            for rx in raw_reactions:
                if not isinstance(rx, dict) or not rx.get("name"):
                    continue
                raw_users = rx.get("users") if isinstance(rx.get("users"), list) else []
                rx_authors = [users_map.get(str(u), str(u)) for u in raw_users if u]
                cnt = rx.get("count") if isinstance(rx.get("count"), int) else (len(rx_authors) or 1)
                reactions.append(
                    Reaction(
                        emoji=_format_slack_emoji(str(rx["name"])),
                        count=cnt,
                        authors=rx_authors,
                    )
                )

        extra: dict[str, Any] = {}
        if thread_ts and thread_ts == raw_ts and isinstance(msg.get("reply_count"), int):
            extra["reply_count"] = msg["reply_count"]
        if subtype:
            extra["subtype"] = subtype

        if subtype in _DELETED_SUBTYPES:
            msg_type = MessageType.DELETED
        elif subtype in _SYSTEM_SUBTYPES:
            msg_type = MessageType.SYSTEM
        elif media_items and not text.strip():
            msg_type = MessageType.STICKER if media_items[0].kind == "sticker" else MessageType.MEDIA
        else:
            msg_type = MessageType.TEXT

        if not text and not media_items and msg_type == MessageType.TEXT:
            continue

        yield Message(
            source=SOURCE_SLACK,
            chat_id=chat_ext_id,
            msg_id=raw_ts,
            timestamp_utc=dt,
            author=author,
            author_id=author_id,
            text=text,
            entities=entities,
            type=msg_type,
            reply_to=reply_to,
            media=media_items,
            edited=edited_at,
            reactions=reactions,
            extra=extra,
        )


class SlackParser(BaseParser):
    """Parser for official Slack workspace export folders and ZIP archives."""

    name = SOURCE_SLACK
    display_name = "Slack"
    priority = 20

    def can_parse(self, path: Path) -> bool:
        target = Path(path)
        safe = safe_fs_path(target)
        if not safe.exists():
            return False

        if safe.is_dir():
            return self._detect_dir(target) is not None

        if safe.is_file() and target.suffix.lower() == ".zip":
            try:
                with zipfile.ZipFile(safe, "r") as zf:
                    return _find_zip_workspace_root(zf) is not None
            except (OSError, zipfile.BadZipFile, RuntimeError):
                return False

        return False

    def _detect_dir(self, root: Path) -> tuple[Path, str] | None:
        safe = safe_fs_path(root)
        users_file = root / "users.json"
        has_chan_meta = any(safe_fs_path(root / f).is_file() for f in _CHANNEL_META_FILES)

        if safe_fs_path(users_file).is_file():
            users_obj = _read_json_file(users_file)
            if _looks_like_slack_users(users_obj):
                if has_chan_meta:
                    return root, "workspace"
                try:
                    for child in safe.iterdir():
                        if child.is_dir() and any(_DAY_FILE_RE.match(p.name) for p in child.iterdir() if p.is_file()):
                            return root, "workspace"
                except OSError:
                    pass

        try:
            day_files = sorted(
                p for p in safe.iterdir() if p.is_file() and _DAY_FILE_RE.match(p.name)
            )
        except OSError:
            day_files = []
        if day_files:
            sample = _read_json_file(day_files[0])
            if _looks_like_slack_day_messages(sample):
                return root, "single_channel"

        return None

    def parse(
        self,
        path: Path,
        progress_cb: Callable[[int, int | None, str], None] | None = None,
        options: dict[str, Any] | None = None,
    ) -> ParseSession:
        target = Path(path)
        safe = safe_fs_path(target)
        if not safe.exists():
            raise ExportFormatError(
                f"Файл или папка экспорта Slack не найдены: {target}",
                source_hint=SOURCE_SLACK,
                guide_key="slack",
            )

        if safe.is_dir():
            return self._parse_dir(target, progress_cb)
        if safe.is_file() and target.suffix.lower() == ".zip":
            return self._parse_zip(target, progress_cb)

        raise ExportFormatError(
            "Поддерживаются только папка или ZIP-архив экспорта рабочего пространства Slack.",
            source_hint=SOURCE_SLACK,
            guide_key="slack",
        )

    def _parse_dir(
        self,
        root: Path,
        progress_cb: Callable[[int, int | None, str], None] | None,
    ) -> ParseSession:
        detected = self._detect_dir(root)
        if detected is None:
            raise ExportFormatError(
                "Папка не похожа на экспорт Slack (ожидаются users.json, channels.json и дневные JSON-файлы).",
                source_hint=SOURCE_SLACK,
                guide_key="slack",
            )
        ws_root, mode = detected
        resolver = DirMediaResolver(ws_root)

        users_map = _parse_users_map(_read_json_file(ws_root / "users.json"))
        raw_meta = {fname: _read_json_file(ws_root / fname) for fname in _CHANNEL_META_FILES}
        channel_meta = _parse_channel_metadata(raw_meta, users_map)
        channels_by_id = {info["id"]: info["title"] for info in channel_meta.values() if info.get("id")}

        channel_jobs: list[tuple[str, list[Path]]] = []
        if mode == "single_channel":
            day_files = sorted(
                p for p in safe_fs_path(ws_root).iterdir() if p.is_file() and _DAY_FILE_RE.match(p.name)
            )
            if day_files:
                channel_jobs.append((ws_root.name, day_files))
        else:
            for child in sorted(safe_fs_path(ws_root).iterdir(), key=lambda p: p.name.lower()):
                if not child.is_dir() or child.name in ("__MACOSX", "files"):
                    continue
                day_files = sorted(
                    p for p in child.iterdir() if p.is_file() and _DAY_FILE_RE.match(p.name)
                )
                if day_files:
                    channel_jobs.append((child.name, day_files))

        if not channel_jobs:
            raise ExportFormatError(
                "В экспорте Slack не найдено ни одного канала с сообщениями.",
                source_hint=SOURCE_SLACK,
                guide_key="slack",
            )

        def _gen() -> Iterator[ParsedChat]:
            total = len(channel_jobs)
            for idx, (folder_name, day_files) in enumerate(channel_jobs, start=1):
                if progress_cb:
                    progress_cb(idx, total, f"Slack: #{folder_name}")
                meta = channel_meta.get(folder_name) or channel_meta.get(folder_name.lower()) or {}
                title = meta.get("title") or unicodedata.normalize("NFC", f"#{folder_name}")
                chat_type = str(meta.get("chat_type") or "channel")
                ext_id = f"slack:{meta.get('id') or folder_name}"

                all_msgs: list[dict[str, Any]] = []
                for df in day_files:
                    arr = _read_json_file(df)
                    if isinstance(arr, list):
                        all_msgs.extend(m for m in arr if isinstance(m, dict))

                if not all_msgs:
                    continue

                chat_info = ChatInfo(
                    source=SOURCE_SLACK,
                    external_id=ext_id,
                    title=title,
                    chat_type=chat_type,
                    participants=list(meta.get("members") or []),
                    meta={
                        "channel_folder": folder_name,
                        "topic": meta.get("topic"),
                    },
                )

                yield ParsedChat(
                    chat=chat_info,
                    messages=_parse_slack_channel_messages(
                        all_msgs,
                        chat_ext_id=ext_id,
                        channel_folder="" if mode == "single_channel" else folder_name,
                        users_map=users_map,
                        channels_by_id=channels_by_id,
                        resolver=resolver,
                    ),
                    media_opener=resolver.open,
                )

        return ParseSession(_gen())

    def _parse_zip(
        self,
        zip_path: Path,
        progress_cb: Callable[[int, int | None, str], None] | None,
    ) -> ParseSession:
        stack = ExitStack()
        try:
            zf = stack.enter_context(zipfile.ZipFile(safe_fs_path(zip_path), "r"))
            found = _find_zip_workspace_root(zf)
            if found is None:
                stack.close()
                raise ExportFormatError(
                    "ZIP-архив не похож на экспорт рабочего пространства Slack.",
                    source_hint=SOURCE_SLACK,
                    guide_key="slack",
                )
            prefix, rel_map = found
            resolver = ZipMediaResolver(zf, base_prefixes=[prefix, ""])
            lower_map = {k.lower(): v for k, v in rel_map.items()}

            users_map: dict[str, str] = {}
            if "users.json" in lower_map:
                users_map = _parse_users_map(_decode_json_bytes(zf.read(lower_map["users.json"])))

            raw_meta: dict[str, Any] = {}
            for fname in _CHANNEL_META_FILES:
                if fname in lower_map:
                    raw_meta[fname] = _decode_json_bytes(zf.read(lower_map[fname]))
            channel_meta = _parse_channel_metadata(raw_meta, users_map)
            channels_by_id = {info["id"]: info["title"] for info in channel_meta.values() if info.get("id")}

            by_channel: dict[str, list[tuple[str, zipfile.ZipInfo]]] = {}
            for rel, info in rel_map.items():
                parts = PurePosixPath(rel).parts
                if not parts or not _DAY_FILE_RE.match(parts[-1]):
                    continue
                cname = zip_path.stem if len(parts) == 1 else parts[0]
                by_channel.setdefault(cname, []).append((parts[-1], info))

            if not by_channel:
                stack.close()
                raise ExportFormatError(
                    "В ZIP-архиве Slack не найдено файлов сообщений по дням.",
                    source_hint=SOURCE_SLACK,
                    guide_key="slack",
                )

            channel_names = sorted(by_channel.keys(), key=str.lower)

            def _gen() -> Iterator[ParsedChat]:
                total = len(channel_names)
                for idx, folder_name in enumerate(channel_names, start=1):
                    if progress_cb:
                        progress_cb(idx, total, f"Slack: #{folder_name}")
                    meta = channel_meta.get(folder_name) or channel_meta.get(folder_name.lower()) or {}
                    title = meta.get("title") or unicodedata.normalize("NFC", f"#{folder_name}")
                    chat_type = str(meta.get("chat_type") or "channel")
                    ext_id = f"slack:{meta.get('id') or folder_name}"

                    day_infos = sorted(by_channel[folder_name], key=lambda kv: kv[0])
                    all_msgs: list[dict[str, Any]] = []
                    for _, info in day_infos:
                        arr = _decode_json_bytes(zf.read(info))
                        if isinstance(arr, list):
                            all_msgs.extend(m for m in arr if isinstance(m, dict))

                    if not all_msgs:
                        continue

                    chat_info = ChatInfo(
                        source=SOURCE_SLACK,
                        external_id=ext_id,
                        title=title,
                        chat_type=chat_type,
                        participants=list(meta.get("members") or []),
                        meta={
                            "channel_folder": folder_name,
                            "topic": meta.get("topic"),
                        },
                    )

                    yield ParsedChat(
                        chat=chat_info,
                        messages=_parse_slack_channel_messages(
                            all_msgs,
                            chat_ext_id=ext_id,
                            channel_folder=folder_name,
                            users_map=users_map,
                            channels_by_id=channels_by_id,
                            resolver=resolver,
                        ),
                        media_opener=resolver.open,
                    )

            return ParseSession(_gen(), close_cb=stack.close)
        except Exception:
            stack.close()
            raise
