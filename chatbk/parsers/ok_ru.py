"""OK.ru (Одноклассники) message archive parser (HTML & JSON, pure stdlib).

Supports OK.ru data archive HTML dialog exports (UTF-8 / CP1251, folder, ZIP,
or single HTML file) and structured OK.ru JSON message exports.
"""

from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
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
    format_utc_offset,
    is_junk_zip_entry,
    parse_flexible_datetime,
    parse_tz_offset_minutes,
    safe_fs_path,
)

SOURCE_OK = "ok"

_OK_BRAND_RE = re.compile(
    r"(?:ok\.ru|odnoklassniki|одноклассник|data-ok-dialog|ok-message|class=[\"'][^\"']*msg_b)",
    re.IGNORECASE,
)

_RU_MONTHS: dict[str, int] = {
    "янв": 1, "января": 1, "январь": 1,
    "фев": 2, "февраля": 2, "февраль": 2,
    "мар": 3, "марта": 3, "март": 3,
    "апр": 4, "апреля": 4, "апрель": 4,
    "мая": 5, "май": 5,
    "июн": 6, "июня": 6, "июнь": 6,
    "июл": 7, "июля": 7, "июль": 7,
    "авг": 8, "августа": 8, "август": 8,
    "сен": 9, "сент": 9, "сентября": 9, "сентябрь": 9,
    "окт": 10, "октября": 10, "октябрь": 10,
    "ноя": 11, "ноября": 11, "ноябрь": 11,
    "дек": 12, "декабря": 12, "декабрь": 12,
}

_RU_DATE_RE = re.compile(
    r"(\d{1,2})\s+([а-яА-ЯёЁ]+)\.?\s+(\d{4})(?:\s*(?:г\.?|года))?\s*(?:в|,)?\s*(\d{1,2}):(\d{2})(?::(\d{2}))?",
    re.IGNORECASE,
)


def _decode_html_bytes(raw: bytes) -> str:
    head = raw[:2048].decode("ascii", errors="ignore").lower()
    prefer_cp1251 = "windows-1251" in head or "cp1251" in head
    if not prefer_cp1251:
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
    try:
        return raw.decode("cp1251")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def _parse_ok_timestamp(
    raw: Any,
    tz_offset_minutes: int | None = None,
) -> tuple[datetime | None, str | None]:
    dt, src_tz = parse_flexible_datetime(raw, tz_offset_minutes=tz_offset_minutes)
    if dt is not None:
        return dt, src_tz

    text = str(raw or "").strip()
    m = _RU_DATE_RE.search(text)
    if m:
        day = int(m.group(1))
        month_key = m.group(2).lower().rstrip(".")
        month = _RU_MONTHS.get(month_key) or _RU_MONTHS.get(month_key[:3])
        year = int(m.group(3))
        hour = int(m.group(4))
        minute = int(m.group(5))
        second = int(m.group(6) or "0")
        if month is not None:
            try:
                naive = datetime(year, month, day, hour, minute, second)
                if tz_offset_minutes is not None:
                    tz = timezone(timedelta(minutes=tz_offset_minutes))
                    return naive.replace(tzinfo=tz).astimezone(timezone.utc), format_utc_offset(tz_offset_minutes)
                return naive.replace(tzinfo=timezone.utc), None
            except ValueError:
                pass
    return None, None


def _looks_like_ok_html(text: str) -> bool:
    if not text:
        return False
    low = text.lower()
    if 'class="history"' in low and 'class="message ' in low:
        return False
    if 'class="message__header"' in low and "vk.com" in low:
        return False
    if not _OK_BRAND_RE.search(text):
        return False
    return bool(
        re.search(
            r'class=["\'][^"\']*\b(?:msg_b|ok-message|ok_msg|dialog_msg|message_item|message)\b',
            text,
            re.IGNORECASE,
        )
    )


def _looks_like_ok_json(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    if any(k in obj for k in ("guild", "channel", "participants", "thread_path", "dmConversation", "personal_information")):
        return False
    src = str(obj.get("source") or obj.get("platform") or "").strip().lower()
    if src in ("ok", "ok.ru", "odnoklassniki"):
        return isinstance(obj.get("dialogs") or obj.get("chats") or obj.get("messages"), list)
    if "ok_id" in obj or "odnoklassniki" in obj:
        return isinstance(obj.get("dialogs") or obj.get("chats") or obj.get("messages"), list)
    dialogs = obj.get("dialogs")
    if isinstance(dialogs, list) and dialogs:
        first = dialogs[0]
        if isinstance(first, dict) and (
            "ok_id" in first
            or "dialog_id" in first
            or any("ok.ru" in str(v) for v in first.values() if isinstance(v, str))
        ):
            return True
    return False


class _OKHtmlDialogParser(HTMLParser):
    """Stdlib HTML parser for OK.ru exported dialog HTML pages."""

    _MSG_CLASSES = frozenset({"msg_b", "ok-message", "ok_msg", "dialog_msg", "message_item", "message"})
    _AUTHOR_CLASSES = frozenset({"msg_author", "author", "sender", "from_name", "msg_sender", "ok-author"})
    _DATE_CLASSES = frozenset({"msg_date", "date", "time", "timestamp", "msg_time", "ok-date"})
    _TEXT_CLASSES = frozenset({"msg_text", "text", "body", "msg_body", "ok-text", "content"})
    _TITLE_CLASSES = frozenset({"dialog_title", "chat_title", "header_title", "ok-title"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title: str = ""
        self.messages: list[dict[str, Any]] = []

        self._depth = 0
        self._in_title_tag = False
        self._title_buf: list[str] = []
        self._heading_depth: int | None = None
        self._heading_buf: list[str] = []

        self._msg_depth: int | None = None
        self._cur_msg: dict[str, Any] | None = None
        self._field_depth: int | None = None
        self._field_kind: str | None = None
        self._field_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._depth += 1
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = set(attr_map.get("class", "").lower().split())

        if t == "title":
            self._in_title_tag = True
            self._title_buf = []
        elif t in ("h1", "h2") or (classes & self._TITLE_CLASSES):
            if self._msg_depth is None and self._heading_depth is None:
                self._heading_depth = self._depth
                self._heading_buf = []

        if self._msg_depth is None and t in ("div", "article", "li") and (classes & self._MSG_CLASSES):
            self._msg_depth = self._depth
            self._cur_msg = {
                "id": attr_map.get("data-msg-id") or attr_map.get("id") or "",
                "author": attr_map.get("data-author") or "",
                "date": attr_map.get("data-date") or attr_map.get("data-timestamp") or "",
                "text": "",
                "attachments": [],
                "is_from_me": "outgoing" in classes or "from_me" in classes or "mine" in classes,
            }
            return

        if self._msg_depth is not None and self._cur_msg is not None:
            if t == "br" and self._field_kind == "text":
                self._field_buf.append("\n")
                return
            if t == "img":
                src = attr_map.get("src", "").strip()
                if src:
                    self._cur_msg["attachments"].append({"path": src, "name": attr_map.get("alt") or ""})
            elif t == "a":
                href = attr_map.get("href", "").strip()
                if href and not href.startswith(("#", "javascript:")):
                    if not href.startswith(("http://", "https://", "mailto:")) or "attach" in classes:
                        self._cur_msg["attachments"].append({"path": href, "name": ""})
            elif t in ("video", "audio", "source"):
                src = attr_map.get("src", "").strip()
                if src:
                    self._cur_msg["attachments"].append({"path": src, "name": ""})

            if self._field_depth is None:
                if classes & self._AUTHOR_CLASSES:
                    self._field_depth = self._depth
                    self._field_kind = "author"
                    self._field_buf = []
                elif (classes & self._DATE_CLASSES) or t == "time":
                    if attr_map.get("datetime") and not self._cur_msg["date"]:
                        self._cur_msg["date"] = attr_map["datetime"]
                    self._field_depth = self._depth
                    self._field_kind = "date"
                    self._field_buf = []
                elif classes & self._TEXT_CLASSES:
                    self._field_depth = self._depth
                    self._field_kind = "text"
                    self._field_buf = []

    def handle_data(self, data: str) -> None:
        if self._in_title_tag:
            self._title_buf.append(data)
        if self._heading_depth is not None:
            self._heading_buf.append(data)
        if self._field_depth is not None:
            self._field_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "title" and self._in_title_tag:
            self._in_title_tag = False
            raw_t = "".join(self._title_buf).strip()
            if raw_t and not self.title:
                self.title = _clean_ok_title(raw_t)

        if self._heading_depth is not None and self._depth == self._heading_depth:
            raw_h = "".join(self._heading_buf).strip()
            if raw_h:
                self.title = _clean_ok_title(raw_h)
            self._heading_depth = None
            self._heading_buf = []

        if self._field_depth is not None and self._depth == self._field_depth and self._cur_msg is not None:
            val = "".join(self._field_buf).strip()
            if self._field_kind == "author" and val:
                self._cur_msg["author"] = val
            elif self._field_kind == "date" and val and not self._cur_msg["date"]:
                self._cur_msg["date"] = val
            elif self._field_kind == "text" and val:
                if self._cur_msg["text"]:
                    self._cur_msg["text"] += "\n" + val
                else:
                    self._cur_msg["text"] = val
            self._field_depth = None
            self._field_kind = None
            self._field_buf = []

        if self._msg_depth is not None and self._depth == self._msg_depth:
            if self._cur_msg is not None:
                self.messages.append(self._cur_msg)
            self._msg_depth = None
            self._cur_msg = None

        self._depth = max(0, self._depth - 1)


def _clean_ok_title(raw: str) -> str:
    cleaned = re.sub(
        r"^(?:Одноклассники|OK\.RU|OK)\s*[—–\-:|]\s*",
        "",
        raw.strip(),
        flags=re.IGNORECASE,
    ).strip()
    cleaned = re.sub(r"^(?:Диалог с|Переписка с|Чат)\s+", "", cleaned, flags=re.IGNORECASE).strip()
    return unicodedata.normalize("NFC", cleaned or raw.strip())


def _build_media_items(
    raw_atts: list[Any],
    resolver: DirMediaResolver | ZipMediaResolver | None,
    base_dir_rel: str = "",
) -> tuple[list[MediaItem], list[str]]:
    items: list[MediaItem] = []
    extra_urls: list[str] = []
    for att in raw_atts:
        if isinstance(att, str):
            raw_path = att.strip()
            name_hint = ""
            explicit_mime = None
        elif isinstance(att, dict):
            raw_path = str(att.get("path") or att.get("file") or att.get("url") or att.get("src") or "").strip()
            name_hint = str(att.get("name") or att.get("filename") or "").strip()
            explicit_mime = att.get("mime_type") if isinstance(att.get("mime_type"), str) else None
        else:
            continue

        if not raw_path:
            continue
        if raw_path.startswith(("http://", "https://")):
            extra_urls.append(raw_path)
            continue

        fname = name_hint or PurePosixPath(raw_path.replace("\\", "/")).name or "attachment"
        kind, mime = classify_media_kind(fname, explicit_mime)
        found = False
        resolved_rel: str | None = None
        size_bytes: int | None = None
        if resolver is not None:
            candidates = [raw_path]
            if base_dir_rel:
                candidates.insert(0, f"{base_dir_rel.rstrip('/')}/{raw_path.lstrip('/')}")
            for cand in candidates:
                ok, rel, sz = resolver.resolve(cand, fallback_basename=True)
                if ok:
                    found = True
                    resolved_rel = rel
                    size_bytes = sz
                    break
        items.append(
            MediaItem(
                kind=kind,
                filename=fname,
                source_path=resolved_rel if found else None,
                mime_type=mime,
                size_bytes=size_bytes,
                missing=not found,
                missing_reason=None if found else "file_not_in_export",
            )
        )
    return items, extra_urls


def _messages_from_dicts(
    raw_msgs: list[dict[str, Any]],
    *,
    chat_ext_id: str,
    resolver: DirMediaResolver | ZipMediaResolver | None,
    base_dir_rel: str = "",
    tz_offset_minutes: int | None = None,
) -> Iterator[Message]:
    parsed: list[tuple[datetime, int, Message]] = []
    for idx, item in enumerate(raw_msgs, start=1):
        if not isinstance(item, dict):
            continue
        raw_dt = (
            item.get("date")
            or item.get("timestamp")
            or item.get("created_at")
            or item.get("sent_at")
            or item.get("time")
        )
        dt, src_tz = _parse_ok_timestamp(raw_dt, tz_offset_minutes=tz_offset_minutes)
        if dt is None:
            continue
        author = str(
            item.get("author")
            or item.get("sender")
            or item.get("from")
            or item.get("author_name")
            or "Одноклассники"
        ).strip()
        author = unicodedata.normalize("NFC", author)
        text = str(item.get("text") or item.get("body") or item.get("message") or "").strip()

        raw_atts = item.get("attachments") or item.get("media") or []
        if not isinstance(raw_atts, list):
            raw_atts = [raw_atts]
        media_items, extra_urls = _build_media_items(raw_atts, resolver, base_dir_rel=base_dir_rel)
        if extra_urls:
            urls_to_add = [u for u in extra_urls if u not in text]
            if urls_to_add:
                text = f"{text}\n" + "\n".join(urls_to_add) if text else "\n".join(urls_to_add)

        if not text and not media_items:
            continue

        msg_type = MessageType.TEXT
        if item.get("deleted"):
            msg_type = MessageType.DELETED
        elif item.get("system"):
            msg_type = MessageType.SYSTEM
        elif media_items and not text:
            msg_type = MessageType.STICKER if media_items[0].kind == "sticker" else MessageType.MEDIA

        extra: dict[str, Any] = {}
        if item.get("is_from_me") is True or item.get("outgoing") is True:
            extra["is_from_me"] = True

        src_id = str(item.get("id") or item.get("msg_id") or "").strip() or f"ok_{idx}"
        parsed.append(
            (
                dt,
                idx,
                Message(
                    source=SOURCE_OK,
                    chat_id=chat_ext_id,
                    msg_id=src_id,
                    timestamp_utc=dt,
                    source_tz=src_tz,
                    author=author,
                    text=text,
                    entities=extract_url_entities(text),
                    type=msg_type,
                    reply_to=str(item["reply_to"]).strip() if item.get("reply_to") else None,
                    media=media_items,
                    extra=extra,
                ),
            )
        )

    parsed.sort(key=lambda t: (t[0], t[1]))
    for _, _, pm in parsed:
        yield pm


class OKParser(BaseParser):
    """Parser for OK.ru (Одноклассники) HTML and JSON message archives."""

    name = SOURCE_OK
    display_name = "Одноклассники"
    priority = 25

    def can_parse(self, path: Path) -> bool:
        target = Path(path)
        safe = safe_fs_path(target)
        if not safe.exists():
            return False

        if safe.is_file():
            ext = target.suffix.lower()
            if ext in (".html", ".htm"):
                try:
                    with open(safe, "rb") as fh:
                        head = _decode_html_bytes(fh.read(65536))
                    return _looks_like_ok_html(head)
                except OSError:
                    return False
            if ext == ".json":
                try:
                    with open(safe, "rb") as fh:
                        obj = json.loads(fh.read(262144).decode("utf-8-sig"))
                    return _looks_like_ok_json(obj)
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    return False
            if ext == ".zip":
                return self._zip_is_ok(safe)
            return False

        if safe.is_dir():
            return self._dir_has_ok_files(target)

        return False

    def can_parse_with_options(self, path: Path, options: dict[str, Any] | None = None) -> bool:
        if options and str(options.get("source_hint") or "").strip().lower() in ("ok", "ok.ru", "odnoklassniki"):
            target = Path(path)
            safe = safe_fs_path(target)
            if safe.is_dir():
                return True
            if safe.is_file() and target.suffix.lower() in (".html", ".htm", ".json", ".zip"):
                return True
        return self.can_parse(path)

    def _dir_has_ok_files(self, root: Path) -> bool:
        checked = 0
        for p in sorted(safe_fs_path(root).rglob("*")):
            if not p.is_file() or p.name.startswith("._"):
                continue
            ext = p.suffix.lower()
            if ext in (".html", ".htm"):
                checked += 1
                try:
                    with open(p, "rb") as fh:
                        if _looks_like_ok_html(_decode_html_bytes(fh.read(32768))):
                            return True
                except OSError:
                    pass
            elif ext == ".json":
                checked += 1
                try:
                    with open(p, "rb") as fh:
                        obj = json.loads(fh.read(262144).decode("utf-8-sig"))
                    if _looks_like_ok_json(obj):
                        return True
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    pass
            if checked >= 15:
                break
        return False

    def _zip_is_ok(self, safe_zip: Path) -> bool:
        try:
            with zipfile.ZipFile(safe_zip, "r") as zf:
                checked = 0
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    variants = decode_zip_name_variants(info)
                    if any(is_junk_zip_entry(v) for v in variants):
                        continue
                    ext = PurePosixPath(variants[0]).suffix.lower()
                    if ext in (".html", ".htm"):
                        checked += 1
                        with zf.open(info, "r") as fh:
                            if _looks_like_ok_html(_decode_html_bytes(fh.read(32768))):
                                return True
                    elif ext == ".json":
                        checked += 1
                        with zf.open(info, "r") as fh:
                            try:
                                obj = json.loads(fh.read(262144).decode("utf-8-sig"))
                            except (UnicodeDecodeError, json.JSONDecodeError):
                                obj = None
                        if _looks_like_ok_json(obj):
                            return True
                    if checked >= 15:
                        break
        except (OSError, zipfile.BadZipFile, RuntimeError):
            return False
        return False

    def parse(
        self,
        path: Path,
        progress_cb: Callable[[int, int | None, str], None] | None = None,
        options: dict[str, Any] | None = None,
    ) -> ParseSession:
        target = Path(path)
        safe = safe_fs_path(target)
        tz_offset = parse_tz_offset_minutes(options)

        if not safe.exists():
            raise ExportFormatError(
                f"Экспорт Одноклассников не найден: {target}",
                source_hint=SOURCE_OK,
                guide_key="ok",
            )

        if safe.is_file():
            ext = target.suffix.lower()
            if ext in (".html", ".htm"):
                resolver = DirMediaResolver(target.parent)
                with open(safe, "rb") as fh:
                    raw = fh.read()
                chats = [self._parse_html_doc(raw, fallback_title=target.stem, resolver=resolver, tz_offset=tz_offset)]
                return ParseSession(iter(chats))
            if ext == ".json":
                resolver = DirMediaResolver(target.parent)
                with open(safe, "rb") as fh:
                    raw = fh.read()
                chats = self._parse_json_doc(raw, fallback_title=target.stem, resolver=resolver, tz_offset=tz_offset)
                return ParseSession(iter(chats))
            if ext == ".zip":
                return self._parse_zip(target, progress_cb, tz_offset)

        if safe.is_dir():
            return self._parse_dir(target, progress_cb, tz_offset)

        raise ExportFormatError(
            "Поддерживаются HTML, JSON, папка или ZIP-архив экспорта Одноклассников.",
            source_hint=SOURCE_OK,
            guide_key="ok",
        )

    def _parse_html_doc(
        self,
        raw: bytes,
        *,
        fallback_title: str,
        resolver: DirMediaResolver | ZipMediaResolver | None,
        base_dir_rel: str = "",
        tz_offset: int | None = None,
        ext_id: str | None = None,
    ) -> ParsedChat:
        doc = _decode_html_bytes(raw)
        parser = _OKHtmlDialogParser()
        parser.feed(doc)
        parser.close()
        if not parser.messages:
            raise ExportFormatError(
                "В HTML-файле Одноклассников не найдено сообщений.",
                source_hint=SOURCE_OK,
                guide_key="ok",
            )
        title = parser.title or unicodedata.normalize("NFC", fallback_title)
        authors = sorted({m["author"] for m in parser.messages if m.get("author")})
        chat_ext_id = ext_id or f"ok:{title}"
        chat_info = ChatInfo(
            source=SOURCE_OK,
            external_id=chat_ext_id,
            title=title,
            chat_type="group" if len(authors) > 2 else "personal",
            participants=authors,
        )
        return ParsedChat(
            chat=chat_info,
            messages=_messages_from_dicts(
                parser.messages,
                chat_ext_id=chat_ext_id,
                resolver=resolver,
                base_dir_rel=base_dir_rel,
                tz_offset_minutes=tz_offset,
            ),
            media_opener=resolver.open if resolver else None,
        )

    def _parse_json_doc(
        self,
        raw: bytes,
        *,
        fallback_title: str,
        resolver: DirMediaResolver | ZipMediaResolver | None,
        tz_offset: int | None = None,
    ) -> list[ParsedChat]:
        try:
            obj = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ExportFormatError(
                f"Не удалось разобрать JSON-файл Одноклассников: {exc}",
                source_hint=SOURCE_OK,
                guide_key="ok",
            ) from exc

        chats: list[ParsedChat] = []
        if isinstance(obj, dict) and isinstance(obj.get("dialogs") or obj.get("chats"), list):
            dialogs = obj.get("dialogs") or obj.get("chats") or []
            for idx, dlg in enumerate(dialogs, start=1):
                if not isinstance(dlg, dict):
                    continue
                msgs = dlg.get("messages")
                if not isinstance(msgs, list) or not msgs:
                    continue
                title = unicodedata.normalize(
                    "NFC",
                    str(dlg.get("title") or dlg.get("name") or dlg.get("peer") or f"Диалог ОК #{idx}").strip(),
                )
                did = str(dlg.get("id") or dlg.get("ok_id") or dlg.get("dialog_id") or title)
                ext_id = f"ok:{did}"
                participants = [
                    str(p) for p in (dlg.get("participants") or []) if p
                ] if isinstance(dlg.get("participants"), list) else []
                is_group = bool(dlg.get("is_group")) or len(participants) > 2
                chat_info = ChatInfo(
                    source=SOURCE_OK,
                    external_id=ext_id,
                    title=title,
                    chat_type="group" if is_group else "personal",
                    participants=participants,
                )
                chats.append(
                    ParsedChat(
                        chat=chat_info,
                        messages=_messages_from_dicts(
                            msgs,
                            chat_ext_id=ext_id,
                            resolver=resolver,
                            tz_offset_minutes=tz_offset,
                        ),
                        media_opener=resolver.open if resolver else None,
                    )
                )
        elif isinstance(obj, dict) and isinstance(obj.get("messages"), list):
            title = unicodedata.normalize(
                "NFC",
                str(obj.get("title") or obj.get("name") or fallback_title).strip(),
            )
            did = str(obj.get("id") or obj.get("ok_id") or title)
            ext_id = f"ok:{did}"
            chat_info = ChatInfo(
                source=SOURCE_OK,
                external_id=ext_id,
                title=title,
                chat_type="group" if obj.get("is_group") else "personal",
            )
            chats.append(
                ParsedChat(
                    chat=chat_info,
                    messages=_messages_from_dicts(
                        obj["messages"],
                        chat_ext_id=ext_id,
                        resolver=resolver,
                        tz_offset_minutes=tz_offset,
                    ),
                    media_opener=resolver.open if resolver else None,
                )
            )

        if not chats:
            raise ExportFormatError(
                "В JSON-архиве Одноклассников не найдено диалогов с сообщениями.",
                source_hint=SOURCE_OK,
                guide_key="ok",
            )
        return chats

    def _parse_dir(
        self,
        root: Path,
        progress_cb: Callable[[int, int | None, str], None] | None,
        tz_offset: int | None,
    ) -> ParseSession:
        resolver = DirMediaResolver(root)
        files = sorted(
            p for p in safe_fs_path(root).rglob("*")
            if p.is_file() and not p.name.startswith("._") and p.suffix.lower() in (".html", ".htm", ".json")
        )
        chats: list[ParsedChat] = []
        total = len(files)
        for idx, fpath in enumerate(files, start=1):
            if progress_cb:
                progress_cb(idx, total, f"Одноклассники: {fpath.name}")
            try:
                with open(fpath, "rb") as fh:
                    raw = fh.read()
            except OSError:
                continue
            ext = fpath.suffix.lower()
            try:
                rel_parent = fpath.parent.relative_to(safe_fs_path(root)).as_posix()
            except ValueError:
                rel_parent = ""
            if ext in (".html", ".htm"):
                if not _looks_like_ok_html(_decode_html_bytes(raw[:65536])):
                    continue
                try:
                    fallback = fpath.parent.name if fpath.stem.lower() in ("messages", "index", "dialog") else fpath.stem
                    chats.append(
                        self._parse_html_doc(
                            raw,
                            fallback_title=fallback,
                            resolver=resolver,
                            base_dir_rel="" if rel_parent == "." else rel_parent,
                            tz_offset=tz_offset,
                        )
                    )
                except ExportFormatError:
                    continue
            elif ext == ".json":
                try:
                    obj = json.loads(raw.decode("utf-8-sig"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not _looks_like_ok_json(obj):
                    continue
                try:
                    chats.extend(
                        self._parse_json_doc(raw, fallback_title=fpath.stem, resolver=resolver, tz_offset=tz_offset)
                    )
                except ExportFormatError:
                    continue

        if not chats:
            raise ExportFormatError(
                "В папке не найдено диалогов Одноклассников.",
                source_hint=SOURCE_OK,
                guide_key="ok",
            )
        return ParseSession(iter(chats))

    def _parse_zip(
        self,
        zip_path: Path,
        progress_cb: Callable[[int, int | None, str], None] | None,
        tz_offset: int | None,
    ) -> ParseSession:
        stack = ExitStack()
        try:
            zf = stack.enter_context(zipfile.ZipFile(safe_fs_path(zip_path), "r"))
            resolver = ZipMediaResolver(zf)
            entries: list[tuple[str, zipfile.ZipInfo]] = []
            for info in zf.infolist():
                if info.is_dir():
                    continue
                variants = decode_zip_name_variants(info)
                if any(is_junk_zip_entry(v) for v in variants):
                    continue
                posix = variants[0].replace("\\", "/").lstrip("/")
                if PurePosixPath(posix).suffix.lower() in (".html", ".htm", ".json"):
                    entries.append((posix, info))
            entries.sort(key=lambda kv: kv[0])

            chats: list[ParsedChat] = []
            total = len(entries)
            for idx, (posix, info) in enumerate(entries, start=1):
                if progress_cb:
                    progress_cb(idx, total, f"Одноклассники: {PurePosixPath(posix).name}")
                raw = zf.read(info)
                p = PurePosixPath(posix)
                ext = p.suffix.lower()
                parent_rel = p.parent.as_posix() if str(p.parent) != "." else ""
                if ext in (".html", ".htm"):
                    if not _looks_like_ok_html(_decode_html_bytes(raw[:65536])):
                        continue
                    try:
                        fallback = (
                            p.parent.name
                            if p.stem.lower() in ("messages", "index", "dialog") and p.parent.name
                            else p.stem
                        )
                        chats.append(
                            self._parse_html_doc(
                                raw,
                                fallback_title=fallback,
                                resolver=resolver,
                                base_dir_rel=parent_rel,
                                tz_offset=tz_offset,
                            )
                        )
                    except ExportFormatError:
                        continue
                elif ext == ".json":
                    try:
                        obj = json.loads(raw.decode("utf-8-sig"))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        continue
                    if not _looks_like_ok_json(obj):
                        continue
                    try:
                        chats.extend(
                            self._parse_json_doc(raw, fallback_title=p.stem, resolver=resolver, tz_offset=tz_offset)
                        )
                    except ExportFormatError:
                        continue

            if not chats:
                stack.close()
                raise ExportFormatError(
                    "В ZIP-архиве не найдено диалогов Одноклассников.",
                    source_hint=SOURCE_OK,
                    guide_key="ok",
                )
            return ParseSession(iter(chats), close_cb=stack.close)
        except Exception:
            stack.close()
            raise
