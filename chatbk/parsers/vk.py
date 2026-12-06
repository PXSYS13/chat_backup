"""VK (ВКонтакте) archive parser: official HTML export (cp1251/utf-8) & VK JSON dumps."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path, PurePosixPath
import re
from typing import Any, BinaryIO, Callable, Iterator
import zipfile

from chatbk.core.models import (
    ChatInfo,
    MediaItem,
    Message,
    MessageType,
    ParsedChat,
    ParseWarning,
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
    format_utc_offset,
    is_junk_zip_entry,
    parse_flexible_datetime,
    parse_tz_offset_minutes,
    safe_fs_path,
)

_VK_SOURCE = "vk"

_VK_RU_MONTHS: dict[str, int] = {
    "янв": 1, "января": 1, "jan": 1, "january": 1,
    "фев": 2, "февраля": 2, "feb": 2, "february": 2,
    "мар": 3, "марта": 3, "mar": 3, "march": 3,
    "апр": 4, "апреля": 4, "apr": 4, "april": 4,
    "май": 5, "мая": 5, "may": 5,
    "июн": 6, "июня": 6, "jun": 6, "june": 6,
    "июл": 7, "июля": 7, "jul": 7, "july": 7,
    "авг": 8, "августа": 8, "aug": 8, "august": 8,
    "сен": 9, "сент": 9, "сентября": 9, "sep": 9, "sept": 9, "september": 9,
    "окт": 10, "октября": 10, "oct": 10, "october": 10,
    "ноя": 11, "ноября": 11, "nov": 11, "november": 11,
    "дек": 12, "декабря": 12, "dec": 12, "december": 12,
}

_VK_PAGE_RE = re.compile(r"^messages(\d*)\.html?$", re.IGNORECASE)
_VK_DATE_TEXT_RE = re.compile(
    r"(\d{1,2})\s+([A-Za-zА-Яа-яЁё]+)\.?\s+(\d{4})\s+(?:в|at)\s+(\d{1,2}):(\d{2})(?::(\d{2}))?",
    re.IGNORECASE,
)
_VK_EDITED_RE = re.compile(r"\((?:ред\.?|edited)\)", re.IGNORECASE)
_CHARSET_RE = re.compile(rb"charset\s*=\s*['\"]?([A-Za-z0-9_-]+)", re.IGNORECASE)


def _decode_vk_html(raw: bytes) -> str:
    """Decode VK HTML bytes (Windows-1251 in official Russian archives, or UTF-8)."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    m = _CHARSET_RE.search(raw[:4096])
    declared = m.group(1).decode("ascii", errors="ignore").lower() if m else ""
    if declared in ("windows-1251", "cp1251"):
        try:
            # Verify it's not actually UTF-8 re-saved with old meta tag
            raw.decode("utf-8")
            # If ASCII-only or valid UTF-8 with Cyrillic UTF-8 sequences, prefer UTF-8
            if any(b >= 0x80 for b in raw):
                return raw.decode("utf-8")
        except UnicodeDecodeError:
            pass
        return raw.decode("cp1251", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1251", errors="replace")


def _parse_vk_date(
    raw_text: str,
    tz_offset_minutes: int | None = None,
) -> tuple[datetime | None, str | None]:
    m = _VK_DATE_TEXT_RE.search(raw_text)
    if m:
        day_s, mon_s, year_s, hh_s, mm_s, ss_s = m.groups()
        mon = _VK_RU_MONTHS.get(mon_s.lower().rstrip("."))
        if mon is not None:
            try:
                naive = datetime(
                    int(year_s),
                    mon,
                    int(day_s),
                    int(hh_s),
                    int(mm_s),
                    int(ss_s or "0"),
                )
            except ValueError:
                return None, None
            if tz_offset_minutes is not None:
                dt = naive.replace(tzinfo=timezone.utc) - timedelta(minutes=tz_offset_minutes)
                return dt, format_utc_offset(tz_offset_minutes)
            return naive.replace(tzinfo=timezone.utc), None
    return parse_flexible_datetime(raw_text, tz_offset_minutes=tz_offset_minutes)


def _looks_like_vk_html(raw: bytes) -> bool:
    text = _decode_vk_html(raw[:65536])
    low = text.lower()
    if 'class="message__header"' in low and ("vk.com" in low or 'class="kludges"' in low or 'class="ui_crumb"' in low or 'class="item"' in low):
        return True
    if 'class="message-peer--id"' in low or "index-messages.html" in low:
        return True
    return False


def _looks_like_vk_json(raw: bytes) -> bool:
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    if str(data.get("source") or "").lower() == "vk":
        return True
    if "response" in data and isinstance(data["response"], dict):
        data = data["response"]
    if "conversations" in data and isinstance(data["conversations"], list):
        convs = data["conversations"]
        if not convs:
            return "profiles" in data or "groups" in data
        first = convs[0]
        if isinstance(first, dict) and ("peer_id" in first or "peer" in first or "conversation" in first):
            return True
    items = data.get("items") or data.get("messages")
    if isinstance(items, list) and items:
        first = items[0]
        if isinstance(first, dict):
            vk_keys = {"peer_id", "conversation_message_id", "fwd_messages", "from_id"}
            if len(vk_keys & set(first.keys())) >= 2:
                return True
            if "from_id" in first and isinstance(first["from_id"], int) and "date" in first and isinstance(first["date"], int):
                return True
    return False


class _VKIndexParser(HTMLParser):
    """Parse VK archive ``messages/index-messages.html`` to map peer_id -> dialog title."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.peers: dict[str, str] = {}
        self._cur_href: str | None = None
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() == "a":
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            href = attr_map.get("href", "").strip()
            if "messages0.html" in href or re.search(r"^-?\d+/messages\d*\.html?", href):
                self._cur_href = href
                self._buf = []

    def handle_data(self, data: str) -> None:
        if self._cur_href is not None:
            self._buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._cur_href is not None:
            title = " ".join("".join(self._buf).split()).strip()
            href_norm = self._cur_href.replace("\\", "/").lstrip("./")
            parts = [p for p in href_norm.split("/") if p]
            if len(parts) >= 2 and title:
                peer_id = parts[-2]
                self.peers.setdefault(peer_id, title)
            self._cur_href = None
            self._buf = []


class _VKPageParser(HTMLParser):
    """Parse one VK archive HTML page (``messages0.html``, ``messages50.html``, ...)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.crumbs: list[str] = []
        self.messages: list[dict[str, Any]] = []

        self._stack: list[tuple[str, set[str]]] = []
        self._in_crumb = False
        self._crumb_depth = -1
        self._crumb_buf: list[str] = []

        self._cur_msg: dict[str, Any] | None = None
        self._msg_depth = -1

        self._in_header = False
        self._header_depth = -1
        self._header_buf: list[str] = []

        self._in_body = False
        self._body_depth = -1
        self._body_buf: list[str] = []

        self._in_kludges = False
        self._kludges_depth = -1

        self._in_att = False
        self._att_depth = -1
        self._cur_att: dict[str, str] | None = None
        self._att_desc_depth = -1
        self._att_desc_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        cls_set = set(attr_map.get("class", "").split())
        is_void = tag in ("br", "img", "hr", "meta", "link", "input")

        if not is_void:
            self._stack.append((tag, cls_set))
        depth = len(self._stack)

        if "ui_crumb" in cls_set and not is_void:
            self._in_crumb = True
            self._crumb_depth = depth
            self._crumb_buf = []
            return

        if tag == "div" and "message" in cls_set and self._cur_msg is None:
            self._cur_msg = {
                "data_id": attr_map.get("data-id", "").strip(),
                "header": "",
                "author_href": "",
                "body": "",
                "attachments": [],
            }
            self._msg_depth = depth
            return

        if self._cur_msg is None:
            return

        if tag == "div" and "message__header" in cls_set:
            self._in_header = True
            self._header_depth = depth
            self._header_buf = []
            return

        if self._in_header and tag == "a":
            href = attr_map.get("href", "").strip()
            if href and not self._cur_msg["author_href"]:
                self._cur_msg["author_href"] = href
            return

        if tag == "div" and "kludges" in cls_set:
            self._in_kludges = True
            self._kludges_depth = depth
            return

        if self._in_kludges:
            if tag == "div" and "attachment" in cls_set:
                self._in_att = True
                self._att_depth = depth
                self._cur_att = {"desc": "", "href": ""}
                return
            if self._in_att and self._cur_att is not None:
                if "attachment__description" in cls_set and not is_void:
                    self._att_desc_depth = depth
                    self._att_desc_buf = []
                    return
                if tag == "a" and ("attachment__link" in cls_set or attr_map.get("href")):
                    href = attr_map.get("href", "").strip()
                    if href and not self._cur_att["href"]:
                        self._cur_att["href"] = href
                    return
            return

        # Body <div> is the direct child <div> inside .message after .message__header
        if (
            tag == "div"
            and depth == self._msg_depth + 1
            and not self._in_header
            and "message__header" not in cls_set
            and "kludges" not in cls_set
            and not self._in_body
        ):
            self._in_body = True
            self._body_depth = depth
            self._body_buf = []
            return

        if self._in_body and tag == "br":
            self._body_buf.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_crumb:
            self._crumb_buf.append(data)
            return
        if self._in_header:
            self._header_buf.append(data)
            return
        if self._att_desc_depth != -1:
            self._att_desc_buf.append(data)
            return
        if self._in_body and not self._in_kludges:
            self._body_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("br", "img", "hr", "meta", "link", "input"):
            return
        if not self._stack:
            return
        depth = len(self._stack)
        self._stack.pop()

        if self._in_crumb and depth == self._crumb_depth:
            txt = " ".join("".join(self._crumb_buf).split()).strip()
            if txt:
                self.crumbs.append(txt)
            self._in_crumb = False
            self._crumb_depth = -1
            return

        if self._in_header and depth == self._header_depth:
            if self._cur_msg is not None:
                self._cur_msg["header"] = " ".join("".join(self._header_buf).split()).strip()
            self._in_header = False
            self._header_depth = -1
            return

        if self._att_desc_depth != -1 and depth == self._att_desc_depth:
            if self._cur_att is not None:
                self._cur_att["desc"] = " ".join("".join(self._att_desc_buf).split()).strip()
            self._att_desc_depth = -1
            return

        if self._in_att and depth == self._att_depth:
            if self._cur_msg is not None and self._cur_att is not None:
                if self._cur_att["desc"] or self._cur_att["href"]:
                    self._cur_msg["attachments"].append(self._cur_att)
            self._in_att = False
            self._att_depth = -1
            self._cur_att = None
            return

        if self._in_kludges and depth == self._kludges_depth:
            self._in_kludges = False
            self._kludges_depth = -1
            return

        if self._in_body and depth == self._body_depth:
            if self._cur_msg is not None:
                raw_body = "".join(self._body_buf)
                lines = [ln.strip() for ln in raw_body.splitlines()]
                while lines and not lines[0]:
                    lines.pop(0)
                while lines and not lines[-1]:
                    lines.pop()
                self._cur_msg["body"] = "\n".join(lines)
            self._in_body = False
            self._body_depth = -1
            return

        if self._cur_msg is not None and depth == self._msg_depth:
            self.messages.append(self._cur_msg)
            self._cur_msg = None
            self._msg_depth = -1


def _vk_att_kind_from_desc(desc: str, href: str) -> str:
    low = (desc or "").lower()
    if any(w in low for w in ("фото", "photo", "изображ")):
        return "photo"
    if any(w in low for w in ("видео", "video")):
        return "video"
    if any(w in low for w in ("голосов", "voice", "audio_message")):
        return "voice"
    if any(w in low for w in ("аудио", "audio")):
        return "audio"
    if any(w in low for w in ("стикер", "sticker")):
        return "sticker"
    if href and not href.startswith(("http://", "https://")):
        kind, _ = classify_media_kind(href)
        return kind
    return "document"


def _page_num_sort_key(filename: str) -> tuple[int, str]:
    m = _VK_PAGE_RE.match(filename)
    if not m:
        return (10**9, filename.lower())
    return (int(m.group(1)) if m.group(1) else 0, filename.lower())


def _parse_vk_html_peer(
    peer_id: str,
    known_title: str | None,
    page_openers: list[Callable[[], BinaryIO]],
    media_resolver: DirMediaResolver | ZipMediaResolver | None,
    tz_offset_minutes: int | None,
) -> ParsedChat:
    crumbs_title = ""
    raw_msgs: list[dict[str, Any]] = []
    for open_fn in page_openers:
        with open_fn() as fp:
            html_str = _decode_vk_html(fp.read())
        parser = _VKPageParser()
        parser.feed(html_str)
        parser.close()
        if not crumbs_title and parser.crumbs:
            # Breadcrumbs typically: ["Архив", "Сообщения", "Иван Иванов"]
            crumbs_title = parser.crumbs[-1]
        raw_msgs.extend(parser.messages)

    title = (known_title or "").strip() or crumbs_title or f"VK {peer_id}"
    ext_id = f"vk:{peer_id}"
    participants: list[str] = []
    seen_parts: set[str] = set()
    warnings: list[ParseWarning] = []
    out_msgs: list[Message] = []

    for idx, item in enumerate(raw_msgs):
        header = item.get("header") or ""
        edited = bool(_VK_EDITED_RE.search(header))
        clean_header = _VK_EDITED_RE.sub("", header).strip()

        author = ""
        date_part = clean_header
        if "," in clean_header:
            author_cand, rest = clean_header.split(",", 1)
            author = author_cand.strip()
            date_part = rest.strip()

        dt_utc, src_tz = _parse_vk_date(date_part, tz_offset_minutes=tz_offset_minutes)
        if dt_utc is None:
            dt_utc = datetime(1970, 1, 1, tzinfo=timezone.utc)
            warnings.append(
                ParseWarning(
                    code="invalid_timestamp",
                    message="Не удалось разобрать дату сообщения VK.",
                    context=header[:120],
                )
            )

        if author and author not in seen_parts and len(seen_parts) < 200:
            seen_parts.add(author)
            participants.append(author)

        text = item.get("body") or ""
        extra: dict[str, Any] = {}
        media_items: list[MediaItem] = []
        link_notes: list[str] = []

        for att in item.get("attachments") or []:
            desc = att.get("desc") or ""
            href = att.get("href") or ""
            kind = _vk_att_kind_from_desc(desc, href)
            if href and not href.startswith(("http://", "https://")) and media_resolver is not None:
                exists, rel, sz = media_resolver.resolve(href)
                fname = PurePosixPath((rel or href).replace("\\", "/")).name
                _, mime = classify_media_kind(fname)
                media_items.append(
                    MediaItem(
                        kind=kind,
                        filename=fname,
                        source_path=rel if exists else None,
                        mime_type=mime,
                        missing=not exists,
                        missing_reason=None if exists else "файл не найден в экспорте",
                        size_bytes=sz,
                    )
                )
            elif href.startswith(("http://", "https://")):
                extra.setdefault("attachment_links", []).append({"kind": kind, "description": desc, "url": href})
                if kind in ("photo", "video", "voice", "audio", "sticker", "document"):
                    fname = PurePosixPath(href.split("?", 1)[0]).name or desc or kind
                    _, mime = classify_media_kind(fname)
                    media_items.append(
                        MediaItem(
                            kind=kind,
                            filename=fname,
                            source_path=None,
                            mime_type=mime,
                            missing=True,
                            missing_reason="внешняя ссылка VK (медиа не скачано в архив)",
                        )
                    )
                else:
                    link_notes.append(f"{desc}: {href}" if desc else href)
            elif desc:
                link_notes.append(f"[{desc}]")

        if link_notes:
            text = (text + "\n" + "\n".join(link_notes)).strip() if text else "\n".join(link_notes)

        msg_type = MessageType.TEXT
        if any(m.kind == "sticker" for m in media_items):
            msg_type = MessageType.STICKER
        elif media_items:
            msg_type = MessageType.MEDIA

        msg_id = item.get("data_id") or f"vk_{peer_id}_{idx}"
        author_id: str | None = None
        if item.get("author_href"):
            m_uid = re.search(r"vk\.com/([A-Za-z0-9_.]+)", item["author_href"])
            if m_uid:
                author_id = m_uid.group(1)

        out_msgs.append(
            Message(
                source=_VK_SOURCE,
                chat_id=ext_id,
                msg_id=str(msg_id),
                timestamp_utc=dt_utc,
                source_tz=src_tz,
                author=author,
                author_id=author_id,
                text=text,
                entities=extract_url_entities(text),
                type=msg_type,
                media=media_items,
                edited=dt_utc if edited else None,
                extra=extra,
            )
        )

    # VK HTML pages store newest messages first -> sort chronologically
    out_msgs.sort(key=lambda m: (m.timestamp_utc, m.msg_id))
    chat_type = "group" if (peer_id.isdigit() and int(peer_id) >= 2_000_000_000) or len(participants) > 2 else "personal"
    chat_info = ChatInfo(
        source=_VK_SOURCE,
        external_id=ext_id,
        title=title,
        chat_type=chat_type,
        participants=participants,
    )
    return ParsedChat(
        chat=chat_info,
        messages=iter(out_msgs),
        media_opener=media_resolver.open if media_resolver is not None else None,
        warnings=warnings,
    )


def _parse_vk_json_payload(
    data: dict[str, Any],
    fallback_title: str,
    media_resolver: DirMediaResolver | ZipMediaResolver | None,
) -> list[ParsedChat]:
    if "response" in data and isinstance(data["response"], dict):
        data = data["response"]

    # Build user/group name lookup
    names: dict[int, str] = {}
    for prof in data.get("profiles") or []:
        if isinstance(prof, dict) and prof.get("id") is not None:
            uid = int(prof["id"])
            full = f"{prof.get('first_name', '')} {prof.get('last_name', '')}".strip()
            names[uid] = full or prof.get("screen_name") or f"id{uid}"
    for grp in data.get("groups") or []:
        if isinstance(grp, dict) and grp.get("id") is not None:
            gid = int(grp["id"])
            names[-abs(gid)] = str(grp.get("name") or f"club{abs(gid)}")

    convs_raw: list[dict[str, Any]] = []
    if isinstance(data.get("conversations"), list):
        convs_raw = [c for c in data["conversations"] if isinstance(c, dict)]
    elif isinstance(data.get("dialogs"), list):
        convs_raw = [c for c in data["dialogs"] if isinstance(c, dict)]
    else:
        convs_raw = [data]

    results: list[ParsedChat] = []
    for c_idx, conv in enumerate(convs_raw):
        conv_meta = conv.get("conversation") if isinstance(conv.get("conversation"), dict) else conv
        peer_obj = conv_meta.get("peer") if isinstance(conv_meta.get("peer"), dict) else {}
        raw_peer_id = conv.get("peer_id") or peer_obj.get("id") or conv.get("id") or f"json_{c_idx}"
        peer_id = str(raw_peer_id)
        ext_id = f"vk:{peer_id}"

        chat_settings = conv_meta.get("chat_settings") if isinstance(conv_meta.get("chat_settings"), dict) else {}
        title = (
            str(chat_settings.get("title") or conv.get("title") or conv.get("chat_title") or "").strip()
            or (names.get(int(peer_id)) if re.fullmatch(r"-?\d+", peer_id) else None)
            or fallback_title
            or f"VK {peer_id}"
        )
        peer_type = str(peer_obj.get("type") or "").lower()
        chat_type = "group" if peer_type in ("chat", "group") or (peer_id.isdigit() and int(peer_id) >= 2_000_000_000) else "personal"

        # Merge local profiles if nested per conversation
        local_names = dict(names)
        for prof in conv.get("profiles") or []:
            if isinstance(prof, dict) and prof.get("id") is not None:
                uid = int(prof["id"])
                local_names[uid] = f"{prof.get('first_name', '')} {prof.get('last_name', '')}".strip() or f"id{uid}"

        raw_items = conv.get("items") or conv.get("messages") or []
        msgs: list[Message] = []
        participants: list[str] = []
        seen_parts: set[str] = set()

        for m_idx, m in enumerate(raw_items):
            if not isinstance(m, dict):
                continue
            mid = str(m.get("id") or m.get("conversation_message_id") or f"vkj_{m_idx}")
            raw_from_id = m.get("from_id")
            if isinstance(raw_from_id, int):
                author = str(m.get("author") or local_names.get(raw_from_id) or (f"id{raw_from_id}" if raw_from_id > 0 else f"club{abs(raw_from_id)}"))
                author_id: str | None = str(raw_from_id)
            else:
                author = str(m.get("author") or m.get("from") or "")
                author_id = str(raw_from_id) if raw_from_id is not None else None

            if author and author not in seen_parts and len(seen_parts) < 200:
                seen_parts.add(author)
                participants.append(author)

            raw_date = m.get("date") or m.get("timestamp")
            dt_utc = datetime_from_unix_safe(raw_date) if isinstance(raw_date, (int, float)) else None
            if dt_utc is None:
                dt_utc, _ = parse_flexible_datetime(raw_date)
            if dt_utc is None:
                dt_utc = datetime(1970, 1, 1, tzinfo=timezone.utc)

            text = str(m.get("text") or "")
            media_items: list[MediaItem] = []
            extra: dict[str, Any] = {}
            msg_type = MessageType.TEXT

            for att in m.get("attachments") or []:
                if not isinstance(att, dict):
                    continue
                atype = str(att.get("type") or "").lower()
                payload = att.get(atype) if isinstance(att.get(atype), dict) else att
                if atype == "photo":
                    fname = str(payload.get("local_path") or f"photo_{payload.get('id', m_idx)}.jpg")
                    resolved_ok, rel, sz = media_resolver.resolve(fname) if media_resolver else (False, None, None)
                    media_items.append(
                        MediaItem(
                            kind="photo",
                            filename=PurePosixPath(fname.replace("\\", "/")).name,
                            source_path=rel if resolved_ok else None,
                            mime_type="image/jpeg",
                            missing=not resolved_ok,
                            missing_reason=None if resolved_ok else "внешняя ссылка VK (файл не включён)",
                            size_bytes=sz,
                        )
                    )
                elif atype == "audio_message":
                    fname = str(payload.get("local_path") or f"voice_{payload.get('id', m_idx)}.ogg")
                    resolved_ok, rel, sz = media_resolver.resolve(fname) if media_resolver else (False, None, None)
                    media_items.append(
                        MediaItem(
                            kind="voice",
                            filename=PurePosixPath(fname.replace("\\", "/")).name,
                            source_path=rel if resolved_ok else None,
                            mime_type="audio/ogg",
                            duration_sec=float(payload["duration"]) if payload.get("duration") else None,
                            missing=not resolved_ok,
                            missing_reason=None if resolved_ok else "внешняя ссылка VK",
                            size_bytes=sz,
                        )
                    )
                elif atype == "sticker":
                    msg_type = MessageType.STICKER
                    media_items.append(
                        MediaItem(
                            kind="sticker",
                            filename=f"sticker_{payload.get('sticker_id', m_idx)}.png",
                            missing=True,
                            missing_reason="стикер VK",
                        )
                    )
                elif atype in ("doc", "video", "audio"):
                    kind = "document" if atype == "doc" else atype
                    fname = str(payload.get("local_path") or payload.get("title") or f"{atype}_{payload.get('id', m_idx)}")
                    resolved_ok, rel, sz = media_resolver.resolve(fname) if media_resolver else (False, None, None)
                    _, mime = classify_media_kind(fname)
                    media_items.append(
                        MediaItem(
                            kind=kind,
                            filename=PurePosixPath(fname.replace("\\", "/")).name,
                            source_path=rel if resolved_ok else None,
                            mime_type=mime,
                            missing=not resolved_ok,
                            missing_reason=None if resolved_ok else "внешняя ссылка VK",
                            size_bytes=sz,
                        )
                    )
                elif atype == "link" and payload.get("url"):
                    url = str(payload["url"])
                    if url not in text:
                        text = f"{text}\n{url}".strip() if text else url

            if msg_type == MessageType.TEXT and media_items:
                msg_type = MessageType.MEDIA

            if m.get("action") and isinstance(m["action"], dict):
                msg_type = MessageType.SYSTEM
                extra["action"] = m["action"]
                if not text:
                    text = str(m["action"].get("type") or "Системное событие VK")

            reply_to: str | None = None
            if isinstance(m.get("reply_message"), dict) and m["reply_message"].get("id") is not None:
                reply_to = str(m["reply_message"]["id"])
            if m.get("fwd_messages"):
                extra["fwd_count"] = len(m["fwd_messages"])

            edited_dt = datetime_from_unix_safe(m["update_time"]) if m.get("update_time") else None

            msgs.append(
                Message(
                    source=_VK_SOURCE,
                    chat_id=ext_id,
                    msg_id=mid,
                    timestamp_utc=dt_utc,
                    author=author,
                    author_id=author_id,
                    text=text,
                    entities=extract_url_entities(text),
                    type=msg_type,
                    reply_to=reply_to,
                    media=media_items,
                    edited=edited_dt,
                    extra=extra,
                )
            )

        msgs.sort(key=lambda item: (item.timestamp_utc, item.msg_id))
        chat_info = ChatInfo(
            source=_VK_SOURCE,
            external_id=ext_id,
            title=title,
            chat_type=chat_type,
            participants=participants,
        )
        results.append(
            ParsedChat(
                chat=chat_info,
                messages=iter(msgs),
                media_opener=media_resolver.open if media_resolver is not None else None,
            )
        )
    return results


def _find_vk_html_in_dir(root: Path) -> tuple[dict[str, str], dict[str, list[Path]]]:
    peer_titles: dict[str, str] = {}
    peer_pages: dict[str, list[Path]] = {}
    safe_root = safe_fs_path(root)

    for dirpath, dirs, files in os.walk(os.fspath(safe_root)):
        dirs[:] = [d for d in dirs if d != "__MACOSX"]
        cur = Path(dirpath)
        try:
            rel_parts = cur.relative_to(safe_root).parts
        except ValueError:
            rel_parts = ()
        if len(rel_parts) > 4:
            dirs[:] = []
            continue
        for fname in files:
            low = fname.lower()
            fpath = cur / fname
            if low == "index-messages.html":
                try:
                    idx_p = _VKIndexParser()
                    idx_p.feed(_decode_vk_html(fpath.read_bytes()))
                    idx_p.close()
                    peer_titles.update(idx_p.peers)
                except OSError:
                    pass
            elif _VK_PAGE_RE.match(fname):
                peer_id = cur.name or "vk_chat"
                peer_pages.setdefault(peer_id, []).append(fpath)

    # Filter out non-VK messages.html (e.g. Telegram HTML)
    verified: dict[str, list[Path]] = {}
    for pid, pages in peer_pages.items():
        pages.sort(key=lambda p: _page_num_sort_key(p.name))
        try:
            with open(safe_fs_path(pages[0]), "rb") as fp:
                if _looks_like_vk_html(fp.read(65536)):
                    verified[pid] = pages
        except OSError:
            continue
    return peer_titles, verified


def _find_vk_html_in_zip(zf: zipfile.ZipFile) -> tuple[dict[str, str], dict[str, list[zipfile.ZipInfo]]]:
    peer_titles: dict[str, str] = {}
    peer_pages: dict[str, list[tuple[str, zipfile.ZipInfo]]] = {}
    for info in zf.infolist():
        if info.is_dir():
            continue
        variants = decode_zip_name_variants(info)
        if any(is_junk_zip_entry(v) for v in variants):
            continue
        posix = variants[0].replace("\\", "/").lstrip("/")
        parts = [p for p in posix.split("/") if p]
        if not parts:
            continue
        fname = parts[-1]
        if fname.lower() == "index-messages.html":
            try:
                idx_p = _VKIndexParser()
                idx_p.feed(_decode_vk_html(zf.read(info)))
                idx_p.close()
                peer_titles.update(idx_p.peers)
            except (OSError, KeyError, zipfile.BadZipFile):
                pass
        elif _VK_PAGE_RE.match(fname):
            peer_id = parts[-2] if len(parts) >= 2 else "vk_chat"
            peer_pages.setdefault(peer_id, []).append((fname, info))

    verified: dict[str, list[zipfile.ZipInfo]] = {}
    for pid, pairs in peer_pages.items():
        pairs.sort(key=lambda pair: _page_num_sort_key(pair[0]))
        try:
            with zf.open(pairs[0][1], "r") as fp:
                if _looks_like_vk_html(fp.read(65536)):
                    verified[pid] = [zi for _, zi in pairs]
        except (OSError, KeyError, zipfile.BadZipFile):
            continue
    return peer_titles, verified


class VKParser(BaseParser):
    """Parser for official VK HTML archives (Windows-1251/UTF-8) and VK JSON exports."""

    name = _VK_SOURCE
    display_name = "ВКонтакте"
    priority = 15

    def can_parse(self, path: Path) -> bool:
        target = Path(path)
        sf = safe_fs_path(target)
        if not sf.exists():
            return False

        if sf.is_dir():
            _titles, verified = _find_vk_html_in_dir(target)
            if verified:
                return True
            for child in sorted(sf.iterdir()):
                if child.is_file() and child.suffix.lower() == ".json":
                    try:
                        if _looks_like_vk_json(child.read_bytes()[:262144]):
                            return True
                    except OSError:
                        pass
            return False

        suffix = target.suffix.lower()
        if suffix == ".zip":
            try:
                with zipfile.ZipFile(sf, "r") as zf:
                    _titles, verified = _find_vk_html_in_zip(zf)
                    if verified:
                        return True
                    for info in zf.infolist():
                        if not info.is_dir() and info.filename.lower().endswith(".json"):
                            with zf.open(info, "r") as fp:
                                if _looks_like_vk_json(fp.read(262144)):
                                    return True
            except (OSError, zipfile.BadZipFile):
                return False
            return False

        if suffix in (".html", ".htm"):
            try:
                with open(sf, "rb") as fp:
                    return _looks_like_vk_html(fp.read(65536))
            except OSError:
                return False

        if suffix == ".json":
            try:
                return _looks_like_vk_json(sf.read_bytes()[:262144])
            except OSError:
                return False

        return False

    def parse(
        self,
        path: Path,
        progress_cb: Callable[[int, int | None, str], None] | None = None,
        options: dict[str, Any] | None = None,
    ) -> ParseSession:
        target = Path(path)
        sf = safe_fs_path(target)
        if not sf.exists():
            raise ExportFormatError(
                f"Файл или папка архива ВКонтакте не найдены: {target}",
                source_hint=_VK_SOURCE,
                guide_key=_VK_SOURCE,
            )

        tz_offset = parse_tz_offset_minutes(options)
        stack = ExitStack()
        try:
            chats: list[ParsedChat] = []

            if sf.is_dir():
                peer_titles, verified = _find_vk_html_in_dir(target)
                resolver = DirMediaResolver(target)
                if verified:
                    total = len(verified)
                    for idx, (pid, pages) in enumerate(sorted(verified.items()), start=1):
                        if progress_cb:
                            progress_cb(idx, total, f"Разбор ВКонтакте: диалог {idx}/{total}")
                        openers = [(lambda p=pp: open(safe_fs_path(p), "rb")) for pp in pages]
                        chats.append(_parse_vk_html_peer(pid, peer_titles.get(pid), openers, resolver, tz_offset))
                else:
                    for child in sorted(sf.iterdir()):
                        if child.is_file() and child.suffix.lower() == ".json":
                            raw = child.read_bytes()
                            if _looks_like_vk_json(raw):
                                chats.extend(_parse_vk_json_payload(json.loads(raw.decode("utf-8-sig")), child.stem, resolver))

            elif target.suffix.lower() == ".zip":
                try:
                    zf = stack.enter_context(zipfile.ZipFile(sf, "r"))
                except (OSError, zipfile.BadZipFile) as exc:
                    raise ExportFormatError(
                        "ZIP-архив ВКонтакте повреждён или не открывается.",
                        source_hint=_VK_SOURCE,
                        guide_key=_VK_SOURCE,
                    ) from exc

                resolver_z = ZipMediaResolver(zf)
                peer_titles, verified_z = _find_vk_html_in_zip(zf)
                if verified_z:
                    total = len(verified_z)
                    for idx, (pid, infos) in enumerate(sorted(verified_z.items()), start=1):
                        if progress_cb:
                            progress_cb(idx, total, f"Разбор ВКонтакте: диалог {idx}/{total}")
                        openers = [(lambda zi=zinfo: zf.open(zi, "r")) for zinfo in infos]
                        chats.append(_parse_vk_html_peer(pid, peer_titles.get(pid), openers, resolver_z, tz_offset))
                else:
                    for info in zf.infolist():
                        if info.is_dir() or not info.filename.lower().endswith(".json"):
                            continue
                        raw = zf.read(info)
                        if _looks_like_vk_json(raw):
                            chats.extend(
                                _parse_vk_json_payload(
                                    json.loads(raw.decode("utf-8-sig")),
                                    PurePosixPath(info.filename).stem,
                                    resolver_z,
                                )
                            )

            elif target.suffix.lower() in (".html", ".htm"):
                raw = sf.read_bytes()
                if not _looks_like_vk_html(raw):
                    raise ExportFormatError(
                        "Этот HTML-файл не похож на выгрузку сообщений ВКонтакте.",
                        source_hint=_VK_SOURCE,
                        guide_key=_VK_SOURCE,
                    )
                resolver = DirMediaResolver(target.parent)
                peer_id = target.parent.name or hashlib.sha1(target.name.encode("utf-8")).hexdigest()[:10]
                chats.append(
                    _parse_vk_html_peer(
                        peer_id,
                        None,
                        [lambda: open(sf, "rb")],
                        resolver,
                        tz_offset,
                    )
                )

            elif target.suffix.lower() == ".json":
                try:
                    payload = json.loads(sf.read_bytes().decode("utf-8-sig"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ExportFormatError(
                        f"Некорректный JSON-файл ВКонтакте: {exc}",
                        source_hint=_VK_SOURCE,
                        guide_key=_VK_SOURCE,
                    ) from exc
                if not isinstance(payload, dict):
                    raise ExportFormatError(
                        "Этот JSON-файл не похож на экспорт переписок ВКонтакте.",
                        source_hint=_VK_SOURCE,
                        guide_key=_VK_SOURCE,
                    )
                chats = _parse_vk_json_payload(payload, target.stem, DirMediaResolver(target.parent))

            if not chats:
                raise ExportFormatError(
                    "В выбранном источнике не найдено переписок ВКонтакте. "
                    "Укажите архив данных VK (messages/index-messages.html) или JSON-экспорт VK.",
                    source_hint=_VK_SOURCE,
                    guide_key=_VK_SOURCE,
                )

            return ParseSession(iter(chats), close_cb=stack.close)
        except Exception:
            stack.close()
            raise
