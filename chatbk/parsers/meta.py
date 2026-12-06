"""Meta (Instagram & Facebook Messenger) JSON archive parsers with latin1->utf8 mojibake decoding."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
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
    datetime_from_unix_safe,
    decode_zip_name_variants,
    extract_url_entities,
    is_junk_zip_entry,
    safe_fs_path,
)

_META_MSG_FILE_RE = re.compile(r"^message_(\d+)\.json$", re.IGNORECASE)


def fix_meta_mojibake(text: str) -> str:
    """Decode Meta's JSON-escaped UTF-8-as-Latin-1 strings back into clean Unicode (Cyrillic & emoji)."""
    if not text:
        return text
    try:
        raw = text.encode("latin-1")
    except UnicodeEncodeError:
        # String already contains genuine non-Latin-1 Unicode code points.
        return text
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return text


def _fix_obj_strings(val: Any) -> Any:
    if isinstance(val, str):
        return fix_meta_mojibake(val)
    if isinstance(val, list):
        return [_fix_obj_strings(x) for x in val]
    if isinstance(val, dict):
        return {k: _fix_obj_strings(v) for k, v in val.items()}
    return val


def _is_meta_thread_dict(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if not isinstance(obj.get("participants"), list) or not isinstance(obj.get("messages"), list):
        return False
    # Must have at least one Meta-specific thread/message key
    if any(k in obj for k in ("thread_path", "is_still_participant", "magic_words", "thread_type")):
        return True
    msgs = obj.get("messages") or []
    if msgs and isinstance(msgs[0], dict):
        if "sender_name" in msgs[0] and "timestamp_ms" in msgs[0]:
            return True
    return False


def _detect_meta_platform_from_cues(paths: list[str], sample_data: dict[str, Any] | None = None) -> str | None:
    """Distinguish 'instagram' vs 'facebook' from folder names, URIs, and JSON fields."""
    joined = "\n".join(paths).lower()
    if "your_instagram_activity" in joined or "instagram" in joined:
        return "instagram"
    if (
        "your_facebook_activity" in joined
        or "facebook" in joined
        or "e2ee_cutover" in joined
        or "filtered_threads" in joined
        or "archived_threads" in joined
    ):
        return "facebook"

    if isinstance(sample_data, dict):
        if "magic_words" in sample_data and "thread_type" not in sample_data:
            # Inspect URIs inside first few messages
            for m in (sample_data.get("messages") or [])[:25]:
                if not isinstance(m, dict):
                    continue
                for field in ("photos", "videos", "audio_files", "files", "gifs"):
                    for item in m.get(field) or []:
                        if isinstance(item, dict):
                            uri = str(item.get("uri") or "").lower()
                            if "instagram" in uri:
                                return "instagram"
                            if "facebook" in uri or "messages/inbox" in uri and "e2ee" in uri:
                                return "facebook"
        if "thread_type" in sample_data:
            return "facebook"
    return None


def _resolve_meta_media(
    uri: str,
    default_kind: str,
    media_resolver: DirMediaResolver | ZipMediaResolver | None,
) -> MediaItem:
    clean_uri = str(uri or "").strip().replace("\\", "/")
    fname = PurePosixPath(clean_uri).name or default_kind
    guessed_kind, mime = classify_media_kind(fname)
    kind = default_kind if default_kind in ("photo", "video", "voice", "sticker", "document") else guessed_kind

    if clean_uri.startswith(("http://", "https://")):
        return MediaItem(
            kind=kind,
            filename=fname,
            source_path=None,
            mime_type=mime,
            missing=True,
            missing_reason="внешняя ссылка Meta",
        )

    if media_resolver is not None and clean_uri:
        exists, rel, sz = media_resolver.resolve(clean_uri)
        if exists:
            return MediaItem(
                kind=kind,
                filename=fname,
                source_path=rel,
                mime_type=mime,
                missing=False,
                size_bytes=sz,
            )

    return MediaItem(
        kind=kind,
        filename=fname,
        source_path=None,
        mime_type=mime,
        missing=True,
        missing_reason="файл не найден в экспорте",
    )


def _build_meta_parsed_chat(
    source_name: str,
    thread_key: str,
    json_parts: list[dict[str, Any]],
    media_resolver: DirMediaResolver | ZipMediaResolver | None,
) -> ParsedChat:
    fixed_parts = [_fix_obj_strings(p) for p in json_parts]
    head = fixed_parts[0]

    raw_title = str(head.get("title") or "").strip()
    thread_path = str(head.get("thread_path") or thread_key).strip()
    participants = [
        str(p.get("name") or "").strip()
        for p in (head.get("participants") or [])
        if isinstance(p, dict) and str(p.get("name") or "").strip()
    ]
    title = raw_title or (", ".join(participants[:3]) if participants else thread_key)
    chat_type = "group" if len(participants) > 2 or str(head.get("thread_type") or "").lower() == "regulargroup" else "personal"
    digest = hashlib.sha1(f"{source_name}:{thread_path}".encode("utf-8")).hexdigest()[:16]
    ext_id = f"{source_name}:{digest}"

    all_raw_msgs: list[dict[str, Any]] = []
    for part in fixed_parts:
        for m in part.get("messages") or []:
            if isinstance(m, dict):
                all_raw_msgs.append(m)

    # Meta stores newest first; sort chronologically ascending
    all_raw_msgs.sort(key=lambda m: int(m.get("timestamp_ms") or 0))

    messages_out: list[Message] = []
    for idx, m in enumerate(all_raw_msgs):
        ts_ms = m.get("timestamp_ms")
        dt_utc = datetime_from_unix_safe(ts_ms) if isinstance(ts_ms, (int, float)) else None
        if dt_utc is None:
            dt_utc = datetime(1970, 1, 1, tzinfo=timezone.utc)

        author = str(m.get("sender_name") or "").strip()
        if author and author not in participants and len(participants) < 200:
            participants.append(author)

        text = str(m.get("content") or "")
        extra: dict[str, Any] = {}
        media_items: list[MediaItem] = []

        for ph in m.get("photos") or []:
            if isinstance(ph, dict) and ph.get("uri"):
                media_items.append(_resolve_meta_media(str(ph["uri"]), "photo", media_resolver))
        for vd in m.get("videos") or []:
            if isinstance(vd, dict) and vd.get("uri"):
                media_items.append(_resolve_meta_media(str(vd["uri"]), "video", media_resolver))
        for gf in m.get("gifs") or []:
            if isinstance(gf, dict) and gf.get("uri"):
                media_items.append(_resolve_meta_media(str(gf["uri"]), "video", media_resolver))
        for au in m.get("audio_files") or []:
            if isinstance(au, dict) and au.get("uri"):
                media_items.append(_resolve_meta_media(str(au["uri"]), "voice", media_resolver))
        for fl in m.get("files") or []:
            if isinstance(fl, dict) and fl.get("uri"):
                media_items.append(_resolve_meta_media(str(fl["uri"]), "document", media_resolver))
        stk = m.get("sticker")
        if isinstance(stk, dict) and stk.get("uri"):
            media_items.append(_resolve_meta_media(str(stk["uri"]), "sticker", media_resolver))

        share = m.get("share")
        if isinstance(share, dict):
            s_link = str(share.get("link") or "").strip()
            s_text = str(share.get("share_text") or "").strip()
            extra["share"] = {k: v for k, v in (("link", s_link), ("text", s_text)) if v}
            add_parts = [p for p in (s_text, s_link) if p and p not in text]
            if add_parts:
                text = (text + "\n" + "\n".join(add_parts)).strip() if text else "\n".join(add_parts)

        # Group identical emoji reactions
        react_map: dict[str, list[str]] = {}
        for r in m.get("reactions") or []:
            if not isinstance(r, dict) or not r.get("reaction"):
                continue
            emo = str(r["reaction"])
            actor = str(r.get("actor") or "").strip()
            react_map.setdefault(emo, [])
            if actor:
                react_map[emo].append(actor)
        reactions = [
            Reaction(emoji=emo, count=max(1, len(actors)), authors=actors)
            for emo, actors in react_map.items()
        ]

        raw_type = str(m.get("type") or "Generic").strip().lower()
        if m.get("is_unsent"):
            msg_type = MessageType.DELETED
            if not text:
                text = "Сообщение отменено"
        elif m.get("call_duration") is not None or raw_type == "call":
            msg_type = MessageType.CALL
            extra["call_duration"] = m.get("call_duration")
            if not text:
                dur = int(m.get("call_duration") or 0)
                text = f"Звонок ({dur} сек.)" if dur > 0 else "Пропущенный звонок"
        elif raw_type in ("subscribe", "unsubscribe"):
            msg_type = MessageType.SYSTEM
        elif any(mi.kind == "sticker" for mi in media_items) and not text:
            msg_type = MessageType.STICKER
        elif media_items:
            msg_type = MessageType.MEDIA
        else:
            msg_type = MessageType.TEXT

        msg_id = f"{source_name}_{ts_ms or 0}_{idx}"
        messages_out.append(
            Message(
                source=source_name,
                chat_id=ext_id,
                msg_id=msg_id,
                timestamp_utc=dt_utc,
                author=author,
                text=text,
                entities=extract_url_entities(text),
                type=msg_type,
                media=media_items,
                reactions=reactions,
                extra=extra,
            )
        )

    chat_info = ChatInfo(
        source=source_name,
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


def _collect_meta_threads_in_dir(root: Path) -> tuple[list[str], dict[str, list[Path]]]:
    all_paths: list[str] = []
    threads: dict[str, list[tuple[int, Path]]] = {}
    sf = safe_fs_path(root)
    for dirpath, dirs, files in os.walk(os.fspath(sf)):
        dirs[:] = [d for d in dirs if d != "__MACOSX"]
        cur = Path(dirpath)
        try:
            rel_dir = cur.relative_to(sf).as_posix()
        except ValueError:
            rel_dir = cur.name
        all_paths.append(rel_dir)
        for fname in files:
            m = _META_MSG_FILE_RE.match(fname)
            if m:
                fpath = cur / fname
                all_paths.append(f"{rel_dir}/{fname}")
                threads.setdefault(rel_dir, []).append((int(m.group(1)), fpath))

    ordered: dict[str, list[Path]] = {}
    for tkey, pairs in sorted(threads.items()):
        pairs.sort(key=lambda pair: pair[0])
        ordered[tkey] = [p for _, p in pairs]
    return all_paths, ordered


def _collect_meta_threads_in_zip(zf: zipfile.ZipFile) -> tuple[list[str], dict[str, list[zipfile.ZipInfo]]]:
    all_paths: list[str] = []
    threads: dict[str, list[tuple[int, zipfile.ZipInfo]]] = {}
    for info in zf.infolist():
        if info.is_dir():
            continue
        variants = decode_zip_name_variants(info)
        if any(is_junk_zip_entry(v) for v in variants):
            continue
        posix = variants[0].replace("\\", "/").lstrip("/")
        all_paths.append(posix)
        parts = [p for p in posix.split("/") if p]
        if not parts:
            continue
        m = _META_MSG_FILE_RE.match(parts[-1])
        if m:
            parent = "/".join(parts[:-1]) or "thread"
            threads.setdefault(parent, []).append((int(m.group(1)), info))

    ordered: dict[str, list[zipfile.ZipInfo]] = {}
    for tkey, pairs in sorted(threads.items()):
        pairs.sort(key=lambda pair: pair[0])
        ordered[tkey] = [zi for _, zi in pairs]
    return all_paths, ordered


class _MetaArchiveBaseParser(BaseParser):
    """Shared implementation for Instagram and Facebook Messenger Meta JSON archives."""

    platform_slug: str = "instagram"
    accept_ambiguous_meta: bool = False

    def _matches_platform(self, detected: str | None) -> bool:
        if detected == self.platform_slug:
            return True
        if detected is None and self.accept_ambiguous_meta:
            return True
        return False

    def can_parse(self, path: Path) -> bool:
        target = Path(path)
        sf = safe_fs_path(target)
        if not sf.exists():
            return False

        if sf.is_file() and target.suffix.lower() == ".json":
            try:
                obj = json.loads(sf.read_bytes().decode("utf-8-sig"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                return False
            if not _is_meta_thread_dict(obj):
                return False
            detected = _detect_meta_platform_from_cues([str(target)], obj)
            return self._matches_platform(detected)

        if sf.is_file() and target.suffix.lower() == ".zip":
            try:
                with zipfile.ZipFile(sf, "r") as zf:
                    all_paths, threads = _collect_meta_threads_in_zip(zf)
                    if not threads:
                        return False
                    first_info = next(iter(threads.values()))[0]
                    obj = json.loads(zf.read(first_info).decode("utf-8-sig"))
                    if not _is_meta_thread_dict(obj):
                        return False
                    detected = _detect_meta_platform_from_cues([target.name, *all_paths], obj)
                    return self._matches_platform(detected)
            except (OSError, zipfile.BadZipFile, UnicodeDecodeError, json.JSONDecodeError):
                return False

        if sf.is_dir():
            all_paths, threads = _collect_meta_threads_in_dir(target)
            if not threads:
                return False
            first_path = next(iter(threads.values()))[0]
            try:
                obj = json.loads(safe_fs_path(first_path).read_bytes().decode("utf-8-sig"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                return False
            if not _is_meta_thread_dict(obj):
                return False
            detected = _detect_meta_platform_from_cues([target.name, *all_paths], obj)
            return self._matches_platform(detected)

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
                f"Файл или папка архива {self.display_name} не найдены: {target}",
                source_hint=self.name,
                guide_key=self.name,
            )

        stack = ExitStack()
        try:
            chats: list[ParsedChat] = []

            if sf.is_file() and target.suffix.lower() == ".json":
                # Also pick up sibling message_2.json, message_3.json when selecting message_1.json
                part_files = [target]
                if _META_MSG_FILE_RE.match(target.name):
                    sibs: list[tuple[int, Path]] = []
                    for child in target.parent.iterdir():
                        m = _META_MSG_FILE_RE.match(child.name)
                        if child.is_file() and m:
                            sibs.append((int(m.group(1)), child))
                    if sibs:
                        sibs.sort(key=lambda p: p[0])
                        part_files = [p for _, p in sibs]

                parts: list[dict[str, Any]] = []
                for pf in part_files:
                    try:
                        obj = json.loads(safe_fs_path(pf).read_bytes().decode("utf-8-sig"))
                    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise ExportFormatError(
                            f"Повреждённый JSON-файл {self.display_name}: {exc}",
                            source_hint=self.name,
                            guide_key=self.name,
                        ) from exc
                    if _is_meta_thread_dict(obj):
                        parts.append(obj)

                if parts:
                    # Walk up up to 3 parents so archive-root media URIs resolve smoothly
                    resolver = DirMediaResolver(target.parent)
                    chats.append(_build_meta_parsed_chat(self.name, target.parent.name or target.stem, parts, resolver))

            elif sf.is_file() and target.suffix.lower() == ".zip":
                try:
                    zf = stack.enter_context(zipfile.ZipFile(sf, "r"))
                except (OSError, zipfile.BadZipFile) as exc:
                    raise ExportFormatError(
                        f"ZIP-архив {self.display_name} повреждён или не открывается.",
                        source_hint=self.name,
                        guide_key=self.name,
                    ) from exc

                _paths, threads = _collect_meta_threads_in_zip(zf)
                resolver_z = ZipMediaResolver(zf)
                total = len(threads)
                for idx, (tkey, infos) in enumerate(threads.items(), start=1):
                    parts_z: list[dict[str, Any]] = []
                    for zi in infos:
                        try:
                            obj = json.loads(zf.read(zi).decode("utf-8-sig"))
                        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                            continue
                        if _is_meta_thread_dict(obj):
                            parts_z.append(obj)
                    if parts_z:
                        if progress_cb:
                            progress_cb(idx, total, f"Разбор {self.display_name}: диалог {idx}/{total}")
                        chats.append(_build_meta_parsed_chat(self.name, tkey, parts_z, resolver_z))

            elif sf.is_dir():
                _paths, threads = _collect_meta_threads_in_dir(target)
                resolver = DirMediaResolver(target)
                total = len(threads)
                for idx, (tkey, paths_list) in enumerate(threads.items(), start=1):
                    parts_d: list[dict[str, Any]] = []
                    for p in paths_list:
                        try:
                            obj = json.loads(safe_fs_path(p).read_bytes().decode("utf-8-sig"))
                        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                            continue
                        if _is_meta_thread_dict(obj):
                            parts_d.append(obj)
                    if parts_d:
                        if progress_cb:
                            progress_cb(idx, total, f"Разбор {self.display_name}: диалог {idx}/{total}")
                        chats.append(_build_meta_parsed_chat(self.name, tkey, parts_d, resolver))

            if not chats:
                raise ExportFormatError(
                    f"В выбранном источнике не найдены переписки {self.display_name} (файлы message_1.json).",
                    source_hint=self.name,
                    guide_key=self.name,
                )

            return ParseSession(iter(chats), close_cb=stack.close)
        except Exception:
            stack.close()
            raise


class InstagramParser(_MetaArchiveBaseParser):
    """Parser for Instagram Meta JSON exports."""

    name = "instagram"
    display_name = "Instagram"
    platform_slug = "instagram"
    priority = 15
    accept_ambiguous_meta = False


class FacebookParser(_MetaArchiveBaseParser):
    """Parser for Facebook Messenger Meta JSON exports."""

    name = "facebook"
    display_name = "Facebook Messenger"
    platform_slug = "facebook"
    priority = 16
    accept_ambiguous_meta = True
