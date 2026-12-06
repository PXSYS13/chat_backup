"""X / Twitter official Data Archive DM parser (direct-messages.js / direct-messages-group.js)."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath
import re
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

_TWITTER_SOURCE = "twitter"
_YTD_PREFIX_RE = re.compile(r"^\s*window\.YTD\.[A-Za-z0-9_.]+\s*=\s*")
_DM_FILENAME_RE = re.compile(
    r"^direct[-_]messages(?:[-_]group)?(?:[-_]part\d+)?\.(?:js|json)$",
    re.IGNORECASE,
)


def _strip_ytd_prefix(raw: bytes) -> str:
    text = raw.decode("utf-8-sig", errors="replace").strip()
    text = _YTD_PREFIX_RE.sub("", text, count=1).strip()
    if text.endswith(";"):
        text = text[:-1].strip()
    return text


def _looks_like_twitter_dm_bytes(raw: bytes) -> bool:
    sample = raw[:65536].decode("utf-8-sig", errors="ignore")
    if "window.YTD.direct_messages" in sample or '"dmConversation"' in sample:
        return True
    return False


def _parse_account_js(raw: bytes) -> dict[str, str]:
    """Extract accountId -> @username / display name from data/account.js if available."""
    out: dict[str, str] = {}
    try:
        arr = json.loads(_strip_ytd_prefix(raw))
    except json.JSONDecodeError:
        return out
    if isinstance(arr, list):
        for item in arr:
            if not isinstance(item, dict):
                continue
            acc = item.get("account")
            if isinstance(acc, dict) and acc.get("accountId"):
                aid = str(acc["accountId"])
                label = str(acc.get("accountDisplayName") or acc.get("username") or aid).strip()
                if acc.get("username") and label != f"@{acc['username']}":
                    out[aid] = label
                else:
                    out[aid] = label
    return out


def _parse_twitter_dm_payload(
    raw: bytes,
    account_map: dict[str, str],
    media_resolver: DirMediaResolver | ZipMediaResolver | None,
    is_group_file: bool = False,
) -> list[ParsedChat]:
    cleaned = _strip_ytd_prefix(raw)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ExportFormatError(
            f"Не удалось разобрать файл X / Twitter DM: {exc}",
            source_hint=_TWITTER_SOURCE,
            guide_key=_TWITTER_SOURCE,
        ) from exc

    if isinstance(data, dict) and "dmConversation" in data:
        data = [data]
    if not isinstance(data, list):
        return []

    chats: list[ParsedChat] = []
    self_ids = set(account_map.keys())

    for conv_wrap in data:
        if not isinstance(conv_wrap, dict):
            continue
        conv = conv_wrap.get("dmConversation")
        if not isinstance(conv, dict):
            continue
        conv_id = str(conv.get("conversationId") or "").strip()
        if not conv_id:
            continue
        ext_id = f"tw:{conv_id}"

        group_name = ""
        msgs_out: list[Message] = []
        participants: list[str] = []
        seen_parts: set[str] = set()

        for idx, entry in enumerate(conv.get("messages") or []):
            if not isinstance(entry, dict):
                continue

            if "conversationNameUpdate" in entry and isinstance(entry["conversationNameUpdate"], dict):
                upd = entry["conversationNameUpdate"]
                if upd.get("name"):
                    group_name = str(upd["name"]).strip()
                dt_utc, _ = parse_flexible_datetime(upd.get("createdAt"))
                msgs_out.append(
                    Message(
                        source=_TWITTER_SOURCE,
                        chat_id=ext_id,
                        msg_id=str(upd.get("id") or f"tw_sys_{idx}"),
                        timestamp_utc=dt_utc or datetime(1970, 1, 1, tzinfo=timezone.utc),
                        author="",
                        text=f"Название беседы изменено на «{group_name}»" if group_name else "Изменено название беседы",
                        type=MessageType.SYSTEM,
                    )
                )
                continue

            if "joinConversation" in entry or "participantsJoin" in entry or "participantsLeave" in entry:
                key = next(k for k in ("joinConversation", "participantsJoin", "participantsLeave") if k in entry)
                ev = entry[key] if isinstance(entry[key], dict) else {}
                dt_utc, _ = parse_flexible_datetime(ev.get("createdAt"))
                ev_text = (
                    "Участник покинул беседу"
                    if key == "participantsLeave"
                    else "Участник присоединился к беседе"
                )
                msgs_out.append(
                    Message(
                        source=_TWITTER_SOURCE,
                        chat_id=ext_id,
                        msg_id=str(ev.get("id") or f"tw_ev_{idx}"),
                        timestamp_utc=dt_utc or datetime(1970, 1, 1, tzinfo=timezone.utc),
                        author="",
                        text=ev_text,
                        type=MessageType.SYSTEM,
                    )
                )
                continue

            mc = entry.get("messageCreate")
            if not isinstance(mc, dict):
                continue

            msg_id = str(mc.get("id") or f"tw_{idx}")
            sender_id = str(mc.get("senderId") or "").strip()
            author = account_map.get(sender_id) or (f"user_{sender_id}" if sender_id else "X user")
            if author and author not in seen_parts and len(seen_parts) < 200:
                seen_parts.add(author)
                participants.append(author)

            dt_utc, src_tz = parse_flexible_datetime(mc.get("createdAt"))
            if dt_utc is None:
                dt_utc = datetime(1970, 1, 1, tzinfo=timezone.utc)

            text = str(mc.get("text") or "")
            # Expand t.co URLs if present in mc.urls
            for url_obj in mc.get("urls") or []:
                if isinstance(url_obj, dict) and url_obj.get("url") and url_obj.get("expanded"):
                    text = text.replace(str(url_obj["url"]), str(url_obj["expanded"]))

            media_items: list[MediaItem] = []
            extra: dict[str, Any] = {}
            for murl in mc.get("mediaUrls") or []:
                if not isinstance(murl, str) or not murl.strip():
                    continue
                base = PurePosixPath(murl.split("?", 1)[0]).name or "media"
                kind, mime = classify_media_kind(base)
                resolved_ok = False
                rel_path: str | None = None
                sz: int | None = None
                if media_resolver is not None:
                    # Twitter archives store DM media as <msg_id>-<filename>
                    for cand in (
                        f"data/direct_messages_media/{msg_id}-{base}",
                        f"data/direct_messages_group_media/{msg_id}-{base}",
                        f"direct_messages_media/{msg_id}-{base}",
                        f"{msg_id}-{base}",
                        base,
                    ):
                        resolved_ok, rel_path, sz = media_resolver.resolve(cand)
                        if resolved_ok:
                            break
                extra.setdefault("media_urls", []).append(murl)
                media_items.append(
                    MediaItem(
                        kind=kind,
                        filename=base,
                        source_path=rel_path if resolved_ok else None,
                        mime_type=mime,
                        missing=not resolved_ok,
                        missing_reason=None if resolved_ok else "медиафайл не найден в архиве X",
                        size_bytes=sz,
                    )
                )

            reactions: list[Reaction] = []
            rmap: dict[str, list[str]] = {}
            for react in mc.get("reactions") or []:
                if not isinstance(react, dict):
                    continue
                key_r = str(react.get("reactionKey") or "")
                emo = {
                    "heart": "❤️",
                    "funny": "😂",
                    "surprised": "😮",
                    "sad": "😢",
                    "agree": "👍",
                    "disagree": "👎",
                    "excited": "🔥",
                }.get(key_r.lower(), key_r)
                if not emo:
                    continue
                who_id = str(react.get("senderId") or "")
                who = account_map.get(who_id, f"user_{who_id}" if who_id else "")
                rmap.setdefault(emo, [])
                if who:
                    rmap[emo].append(who)
            for emo, who_list in rmap.items():
                reactions.append(Reaction(emoji=emo, count=max(1, len(who_list)), authors=who_list))

            msg_type = MessageType.MEDIA if media_items else MessageType.TEXT
            msgs_out.append(
                Message(
                    source=_TWITTER_SOURCE,
                    chat_id=ext_id,
                    msg_id=msg_id,
                    timestamp_utc=dt_utc,
                    source_tz=src_tz,
                    author=author,
                    author_id=sender_id or None,
                    text=text,
                    entities=extract_url_entities(text),
                    type=msg_type,
                    media=media_items,
                    reactions=reactions,
                    extra=extra,
                )
            )

        msgs_out.sort(key=lambda m: (m.timestamp_utc, m.msg_id))

        if group_name:
            title = group_name
            chat_type = "group"
        elif is_group_file or len(participants) > 2:
            title = f"Группа X ({conv_id})"
            chat_type = "group"
        else:
            # In 1-on-1 DM, conversationId is "<idA>-<idB>"
            other_id = next((p for p in conv_id.split("-") if p and p not in self_ids), conv_id)
            title = account_map.get(other_id) or f"X DM {other_id}"
            chat_type = "personal"

        chat_info = ChatInfo(
            source=_TWITTER_SOURCE,
            external_id=ext_id,
            title=title,
            chat_type=chat_type,
            participants=participants,
        )
        chats.append(
            ParsedChat(
                chat=chat_info,
                messages=iter(msgs_out),
                media_opener=media_resolver.open if media_resolver is not None else None,
            )
        )
    return chats


class TwitterParser(BaseParser):
    """Parser for X / Twitter official Data Archive DM exports (direct-messages.js / JSON / ZIP)."""

    name = _TWITTER_SOURCE
    display_name = "X (Twitter)"
    priority = 20

    def can_parse(self, path: Path) -> bool:
        target = Path(path)
        sf = safe_fs_path(target)
        if not sf.exists():
            return False

        if sf.is_file():
            suf = target.suffix.lower()
            if suf in (".js", ".json"):
                try:
                    return _looks_like_twitter_dm_bytes(sf.read_bytes()[:65536])
                except OSError:
                    return False
            if suf == ".zip":
                try:
                    with zipfile.ZipFile(sf, "r") as zf:
                        for info in zf.infolist():
                            if info.is_dir():
                                continue
                            name = decode_zip_name_variants(info)[0]
                            base = PurePosixPath(name.replace("\\", "/")).name
                            if _DM_FILENAME_RE.match(base):
                                with zf.open(info, "r") as fp:
                                    if _looks_like_twitter_dm_bytes(fp.read(65536)):
                                        return True
                except (OSError, zipfile.BadZipFile):
                    return False
            return False

        if sf.is_dir():
            for root_str, dirs, files in os.walk(os.fspath(sf)):
                dirs[:] = [d for d in dirs if d != "__MACOSX"]
                for fname in files:
                    if _DM_FILENAME_RE.match(fname):
                        try:
                            if _looks_like_twitter_dm_bytes(safe_fs_path(Path(root_str) / fname).read_bytes()[:65536]):
                                return True
                        except OSError:
                            continue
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
                f"Файл или папка архива X (Twitter) не найдены: {target}",
                source_hint=_TWITTER_SOURCE,
                guide_key=_TWITTER_SOURCE,
            )

        stack = ExitStack()
        try:
            chats: list[ParsedChat] = []
            account_map: dict[str, str] = {}

            if sf.is_file() and target.suffix.lower() in (".js", ".json"):
                acc_path = target.parent / "account.js"
                if safe_fs_path(acc_path).is_file():
                    account_map = _parse_account_js(safe_fs_path(acc_path).read_bytes())
                raw = sf.read_bytes()
                if not _looks_like_twitter_dm_bytes(raw):
                    raise ExportFormatError(
                        "Этот файл не похож на выгрузку личных сообщений X / Twitter (direct-messages.js).",
                        source_hint=_TWITTER_SOURCE,
                        guide_key=_TWITTER_SOURCE,
                    )
                is_grp = "group" in target.name.lower()
                resolver = DirMediaResolver(target.parent)
                chats.extend(_parse_twitter_dm_payload(raw, account_map, resolver, is_group_file=is_grp))

            elif sf.is_file() and target.suffix.lower() == ".zip":
                try:
                    zf = stack.enter_context(zipfile.ZipFile(sf, "r"))
                except (OSError, zipfile.BadZipFile) as exc:
                    raise ExportFormatError(
                        "ZIP-архив X (Twitter) повреждён или не открывается.",
                        source_hint=_TWITTER_SOURCE,
                        guide_key=_TWITTER_SOURCE,
                    ) from exc

                dm_infos: list[tuple[str, zipfile.ZipInfo]] = []
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    name = decode_zip_name_variants(info)[0]
                    if is_junk_zip_entry(name):
                        continue
                    base = PurePosixPath(name.replace("\\", "/")).name
                    if base.lower() == "account.js":
                        account_map.update(_parse_account_js(zf.read(info)))
                    elif _DM_FILENAME_RE.match(base):
                        dm_infos.append((name, info))

                z_res = ZipMediaResolver(zf)
                for idx, (name, info) in enumerate(dm_infos, start=1):
                    raw = zf.read(info)
                    if not _looks_like_twitter_dm_bytes(raw):
                        continue
                    if progress_cb:
                        progress_cb(idx, len(dm_infos), f"Разбор X / Twitter DM: {idx}/{len(dm_infos)}")
                    chats.extend(
                        _parse_twitter_dm_payload(
                            raw,
                            account_map,
                            z_res,
                            is_group_file="group" in name.lower(),
                        )
                    )

            elif sf.is_dir():
                dm_paths: list[Path] = []
                for root_str, dirs, files in os.walk(os.fspath(sf)):
                    dirs[:] = [d for d in dirs if d != "__MACOSX"]
                    for fname in sorted(files):
                        fpath = Path(root_str) / fname
                        if fname.lower() == "account.js":
                            try:
                                account_map.update(_parse_account_js(safe_fs_path(fpath).read_bytes()))
                            except OSError:
                                pass
                        elif _DM_FILENAME_RE.match(fname):
                            dm_paths.append(fpath)

                d_res = DirMediaResolver(target)
                for idx, fpath in enumerate(dm_paths, start=1):
                    raw = safe_fs_path(fpath).read_bytes()
                    if not _looks_like_twitter_dm_bytes(raw):
                        continue
                    if progress_cb:
                        progress_cb(idx, len(dm_paths), f"Разбор X / Twitter DM: {idx}/{len(dm_paths)}")
                    chats.extend(
                        _parse_twitter_dm_payload(
                            raw,
                            account_map,
                            d_res,
                            is_group_file="group" in fpath.name.lower(),
                        )
                    )

            if not chats:
                raise ExportFormatError(
                    "В выбранном источнике не найдены личные сообщения X / Twitter (data/direct-messages.js).",
                    source_hint=_TWITTER_SOURCE,
                    guide_key=_TWITTER_SOURCE,
                )

            return ParseSession(iter(chats), close_cb=stack.close)
        except Exception:
            stack.close()
            raise
