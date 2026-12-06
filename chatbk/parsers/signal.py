"""Signal export parser: signal-export / Signal Desktop JSON/JSONL, CSV, and plaintext exports."""

from __future__ import annotations

from contextlib import ExitStack
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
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
    parse_flexible_datetime,
    parse_tz_offset_minutes,
    safe_fs_path,
)

_SIGNAL_SOURCE = "signal"

# Signal plaintext export line: `[2025-05-01, 14:30] Alice: Hello` or `[2025-05-01 14:30] Alice: Hello`
_SIGNAL_TXT_LINE_RE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2})(?:,\s*|\s+)(\d{2}:\d{2}(?::\d{2})?)\]\s+([^:\n]{1,120}):\s*(.*)$"
)
_SIGNAL_JSON_KEYS = frozenset({
    "dateSent",
    "sent_at",
    "conversationId",
    "sourceServiceId",
    "sourceUuid",
    "signal_id",
    "hasAttachments",
})


def _looks_like_signal_record(rec: Any) -> bool:
    if not isinstance(rec, dict):
        return False
    keys = set(rec.keys())
    if keys & _SIGNAL_JSON_KEYS:
        return True
    if "body" in keys and ("date_sent" in keys or ("timestamp" in keys and rec.get("type") in ("incoming", "outgoing"))):
        return True
    return False


def _looks_like_signal_json_bytes(raw: bytes) -> bool:
    try:
        text = raw[:65536].decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    stripped = text.lstrip()
    if not stripped:
        return False
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                if str(obj.get("source") or "").lower() == "signal":
                    return True
                msgs = obj.get("messages") or obj.get("items")
                if isinstance(msgs, list) and msgs:
                    return _looks_like_signal_record(msgs[0])
                return _looks_like_signal_record(obj)
            if isinstance(obj, list) and obj:
                return _looks_like_signal_record(obj[0])
        except json.JSONDecodeError:
            # Might be JSONL or truncated >64KB JSON
            pass
    # Try JSONL first line
    for ln in stripped.splitlines()[:5]:
        ln = ln.strip()
        if not ln:
            continue
        try:
            item = json.loads(ln)
            if _looks_like_signal_record(item):
                return True
        except json.JSONDecodeError:
            break
    # Truncated >64KB JSON snippet heuristic
    return any(f'"{k}"' in text for k in ("dateSent", "conversationId", "sourceServiceId", "sourceUuid"))


def _looks_like_signal_csv_bytes(raw: bytes, filename: str = "") -> bool:
    if b"\x00" in raw[:4096]:
        return False
    try:
        text = raw[:16384].decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    first_line = next((ln for ln in text.splitlines() if ln.strip()), "")
    if not first_line:
        return False
    cols = {c.strip().lower().strip('"') for c in first_line.split(",")}
    if {"date_sent", "body"} <= cols or {"datesent", "body"} <= cols:
        return True
    if "signal" in filename.lower() and ({"timestamp", "body"} <= cols or {"date", "message"} <= cols):
        return True
    return False


def _looks_like_signal_txt_bytes(raw: bytes, filename: str = "") -> bool:
    if b"\x00" in raw[:4096]:
        return False
    low_name = filename.lower()
    if "whatsapp" in low_name or low_name == "_chat.txt":
        return False
    try:
        text = raw[:16384].decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    # Require explicit signal cue in filename/path OR strict ISO-bracketed lines with no seconds
    # (WhatsApp iOS uses DD.MM.YYYY or MM/DD/YYYY with seconds; Android uses ` - `).
    hits = 0
    for ln in text.splitlines()[:40]:
        if _SIGNAL_TXT_LINE_RE.match(ln.strip()):
            hits += 1
    if "signal" in low_name and hits >= 1:
        return True
    return False


def _convert_signal_records(
    records: list[dict[str, Any]],
    fallback_title: str,
    media_resolver: DirMediaResolver | ZipMediaResolver | None,
    tz_offset: int | None,
) -> list[ParsedChat]:
    by_conv: dict[str, list[dict[str, Any]]] = {}
    conv_titles: dict[str, str] = {}

    for rec in records:
        if not isinstance(rec, dict):
            continue
        cid = str(
            rec.get("conversationId")
            or rec.get("thread_id")
            or rec.get("chat_id")
            or rec.get("conversation")
            or fallback_title
            or "signal_chat"
        )
        by_conv.setdefault(cid, []).append(rec)
        if rec.get("conversationName") or rec.get("chat_title"):
            conv_titles[cid] = str(rec.get("conversationName") or rec.get("chat_title")).strip()

    chats: list[ParsedChat] = []
    for cid, items in by_conv.items():
        digest = hashlib.sha1(f"signal:{cid}".encode("utf-8")).hexdigest()[:16]
        ext_id = f"signal:{digest}"
        title = conv_titles.get(cid) or (fallback_title if len(by_conv) == 1 else cid)
        participants: list[str] = []
        seen_parts: set[str] = set()
        msgs_out: list[Message] = []

        for idx, rec in enumerate(items):
            msg_id = str(rec.get("id") or rec.get("guid") or f"sg_{idx}")
            raw_ts = rec.get("dateSent") or rec.get("sent_at") or rec.get("date_sent") or rec.get("timestamp")
            dt_utc = datetime_from_unix_safe(raw_ts) if isinstance(raw_ts, (int, float)) else None
            src_tz: str | None = None
            if dt_utc is None:
                dt_utc, src_tz = parse_flexible_datetime(raw_ts, tz_offset_minutes=tz_offset)
            if dt_utc is None:
                dt_utc = datetime(1970, 1, 1, tzinfo=timezone.utc)

            raw_type = str(rec.get("type") or "").lower()
            author = str(
                rec.get("author")
                or rec.get("sender")
                or rec.get("from")
                or rec.get("sourceName")
                or ("Я" if raw_type == "outgoing" else (rec.get("source") or ""))
            ).strip()
            author_id = str(rec.get("sourceUuid") or rec.get("sourceServiceId") or rec.get("source") or "") or None
            if author and author not in seen_parts and len(seen_parts) < 200:
                seen_parts.add(author)
                participants.append(author)

            text = str(rec.get("body") if rec.get("body") is not None else (rec.get("text") or ""))
            quote = rec.get("quote")
            reply_to = str(quote["id"]) if isinstance(quote, dict) and quote.get("id") is not None else None

            media_items: list[MediaItem] = []
            for att in rec.get("attachments") or []:
                if not isinstance(att, dict):
                    continue
                att_path = str(att.get("path") or att.get("localPath") or att.get("fileName") or "").strip()
                fname = str(att.get("fileName") or PurePosixPath(att_path.replace("\\", "/")).name or "attachment")
                mime_in = att.get("contentType") if isinstance(att.get("contentType"), str) else None
                kind, mime = classify_media_kind(fname, mime_in)
                if att_path and media_resolver is not None:
                    exists, rel, sz = media_resolver.resolve(att_path)
                else:
                    exists, rel, sz = False, None, None
                media_items.append(
                    MediaItem(
                        kind=kind,
                        filename=fname,
                        source_path=rel if exists else None,
                        mime_type=mime,
                        missing=not exists,
                        missing_reason=None if exists else "файл не найден в экспорте Signal",
                        size_bytes=sz if sz is not None else (int(att["size"]) if isinstance(att.get("size"), (int, float)) else None),
                    )
                )

            reactions: list[Reaction] = []
            react_map: dict[str, list[str]] = {}
            for r in rec.get("reactions") or []:
                if isinstance(r, dict) and r.get("emoji"):
                    emo = str(r["emoji"])
                    react_map.setdefault(emo, [])
                    who = str(r.get("fromName") or r.get("fromId") or "").strip()
                    if who:
                        react_map[emo].append(who)
            for emo, who_list in react_map.items():
                reactions.append(Reaction(emoji=emo, count=max(1, len(who_list)), authors=who_list))

            if raw_type in ("call-history", "call"):
                mtype = MessageType.CALL
            elif rec.get("sticker"):
                mtype = MessageType.STICKER
            elif media_items:
                mtype = MessageType.MEDIA
            else:
                mtype = MessageType.TEXT

            msgs_out.append(
                Message(
                    source=_SIGNAL_SOURCE,
                    chat_id=ext_id,
                    msg_id=msg_id,
                    timestamp_utc=dt_utc,
                    source_tz=src_tz,
                    author=author,
                    author_id=author_id,
                    text=text,
                    entities=extract_url_entities(text),
                    type=mtype,
                    reply_to=reply_to,
                    media=media_items,
                    reactions=reactions,
                )
            )

        msgs_out.sort(key=lambda m: (m.timestamp_utc, m.msg_id))
        chat_info = ChatInfo(
            source=_SIGNAL_SOURCE,
            external_id=ext_id,
            title=title,
            chat_type="group" if len(participants) > 2 else "personal",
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


def _parse_signal_txt(
    text: str,
    chat_title: str,
    tz_offset: int | None,
) -> ParsedChat:
    digest = hashlib.sha1(f"signal_txt:{chat_title}".encode("utf-8")).hexdigest()[:16]
    ext_id = f"signal:{digest}"
    msgs: list[Message] = []
    participants: list[str] = []
    seen_parts: set[str] = set()
    cur: dict[str, Any] | None = None

    def _flush(seq: int) -> None:
        if cur is None:
            return
        body = "\n".join(cur["lines"]).strip()
        msgs.append(
            Message(
                source=_SIGNAL_SOURCE,
                chat_id=ext_id,
                msg_id=f"sgt_{seq}",
                timestamp_utc=cur["dt"],
                source_tz=cur["tz"],
                author=cur["author"],
                text=body,
                entities=extract_url_entities(body),
                type=MessageType.TEXT,
            )
        )

    seq = 0
    for raw_line in text.splitlines():
        m = _SIGNAL_TXT_LINE_RE.match(raw_line)
        if m:
            if cur is not None:
                seq += 1
                _flush(seq)
            date_s, time_s, author, body = m.groups()
            dt_utc, src_tz = parse_flexible_datetime(f"{date_s} {time_s}", tz_offset_minutes=tz_offset)
            if dt_utc is None:
                dt_utc = datetime(1970, 1, 1, tzinfo=timezone.utc)
            auth = author.strip()
            if auth and auth not in seen_parts and len(seen_parts) < 200:
                seen_parts.add(auth)
                participants.append(auth)
            cur = {"dt": dt_utc, "tz": src_tz, "author": auth, "lines": [body]}
        elif cur is not None:
            cur["lines"].append(raw_line)

    if cur is not None:
        seq += 1
        _flush(seq)

    chat_info = ChatInfo(
        source=_SIGNAL_SOURCE,
        external_id=ext_id,
        title=chat_title,
        chat_type="group" if len(participants) > 2 else "personal",
        participants=participants,
    )
    return ParsedChat(chat=chat_info, messages=iter(msgs))


def _load_signal_json_or_jsonl(raw: bytes) -> tuple[list[dict[str, Any]], str]:
    text = raw.decode("utf-8-sig", errors="replace").strip()
    if not text:
        return [], ""
    try:
        obj = json.loads(text)
        if isinstance(obj, list):
            return [x for x in obj if isinstance(x, dict)], ""
        if isinstance(obj, dict):
            title = str(obj.get("name") or obj.get("title") or obj.get("conversationName") or "").strip()
            msgs = obj.get("messages") or obj.get("items")
            if isinstance(msgs, list):
                return [x for x in msgs if isinstance(x, dict)], title
            return [obj], title
    except json.JSONDecodeError:
        pass
    out: list[dict[str, Any]] = []
    for ln in text.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            item = json.loads(ln)
            if isinstance(item, dict):
                out.append(item)
        except json.JSONDecodeError:
            continue
    return out, ""


class SignalParser(BaseParser):
    """Parser for Signal JSON/JSONL, CSV, and plaintext exports."""

    name = _SIGNAL_SOURCE
    display_name = "Signal"
    priority = 20

    def can_parse(self, path: Path) -> bool:
        target = Path(path)
        sf = safe_fs_path(target)
        if not sf.exists():
            return False

        if sf.is_file():
            suf = target.suffix.lower()
            try:
                if suf in (".json", ".jsonl", ".ndjson"):
                    return _looks_like_signal_json_bytes(sf.read_bytes()[:65536])
                if suf == ".csv":
                    return _looks_like_signal_csv_bytes(sf.read_bytes()[:16384], target.name)
                if suf == ".txt":
                    return _looks_like_signal_txt_bytes(sf.read_bytes()[:16384], target.name)
                if suf == ".zip":
                    with zipfile.ZipFile(sf, "r") as zf:
                        for info in zf.infolist():
                            if info.is_dir():
                                continue
                            name = decode_zip_name_variants(info)[0]
                            if is_junk_zip_entry(name):
                                continue
                            low = name.lower()
                            if low.endswith((".json", ".jsonl")):
                                if _looks_like_signal_json_bytes(zf.read(info)[:65536]):
                                    return True
                            elif low.endswith(".csv"):
                                if _looks_like_signal_csv_bytes(zf.read(info)[:16384], name):
                                    return True
                            elif low.endswith(".txt"):
                                if _looks_like_signal_txt_bytes(zf.read(info)[:16384], name):
                                    return True
            except (OSError, zipfile.BadZipFile):
                return False
            return False

        if sf.is_dir():
            try:
                for child in sorted(sf.iterdir()):
                    if not child.is_file():
                        continue
                    csuf = child.suffix.lower()
                    if csuf in (".json", ".jsonl") and _looks_like_signal_json_bytes(safe_fs_path(child).read_bytes()[:65536]):
                        return True
                    if csuf == ".csv" and _looks_like_signal_csv_bytes(safe_fs_path(child).read_bytes()[:16384], child.name):
                        return True
                    if csuf == ".txt" and _looks_like_signal_txt_bytes(safe_fs_path(child).read_bytes()[:16384], f"{target.name}/{child.name}"):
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
        target = Path(path)
        sf = safe_fs_path(target)
        if not sf.exists():
            raise ExportFormatError(
                f"Файл или папка экспорта Signal не найдены: {target}",
                source_hint=_SIGNAL_SOURCE,
                guide_key=_SIGNAL_SOURCE,
            )

        tz_offset = parse_tz_offset_minutes(options)
        stack = ExitStack()
        try:
            chats: list[ParsedChat] = []

            def _parse_one_file(name: str, raw: bytes, resolver: DirMediaResolver | ZipMediaResolver | None) -> None:
                low = name.lower()
                stem = PurePosixPath(name.replace("\\", "/")).stem
                if low.endswith((".json", ".jsonl", ".ndjson")):
                    recs, title = _load_signal_json_or_jsonl(raw)
                    if recs:
                        chats.extend(_convert_signal_records(recs, title or stem, resolver, tz_offset))
                elif low.endswith(".csv"):
                    text = raw.decode("utf-8-sig", errors="replace")
                    rows = list(csv.DictReader(io.StringIO(text)))
                    if rows:
                        chats.extend(_convert_signal_records(rows, stem, resolver, tz_offset))
                elif low.endswith(".txt"):
                    text = raw.decode("utf-8-sig", errors="replace")
                    pc = _parse_signal_txt(text, stem, tz_offset)
                    chats.append(pc)

            if sf.is_file() and target.suffix.lower() == ".zip":
                try:
                    zf = stack.enter_context(zipfile.ZipFile(sf, "r"))
                except (OSError, zipfile.BadZipFile) as exc:
                    raise ExportFormatError(
                        "ZIP-архив Signal повреждён или не открывается.",
                        source_hint=_SIGNAL_SOURCE,
                        guide_key=_SIGNAL_SOURCE,
                    ) from exc
                z_res = ZipMediaResolver(zf)
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    name = decode_zip_name_variants(info)[0]
                    if is_junk_zip_entry(name):
                        continue
                    if name.lower().endswith((".json", ".jsonl", ".ndjson", ".csv", ".txt")):
                        raw = zf.read(info)
                        if (
                            (name.lower().endswith((".json", ".jsonl", ".ndjson")) and _looks_like_signal_json_bytes(raw))
                            or (name.lower().endswith(".csv") and _looks_like_signal_csv_bytes(raw, name))
                            or (name.lower().endswith(".txt") and _looks_like_signal_txt_bytes(raw, name))
                        ):
                            _parse_one_file(name, raw, z_res)

            elif sf.is_file():
                _parse_one_file(target.name, sf.read_bytes(), DirMediaResolver(target.parent))

            elif sf.is_dir():
                d_res = DirMediaResolver(target)
                for child in sorted(sf.iterdir()):
                    if not child.is_file():
                        continue
                    raw = safe_fs_path(child).read_bytes()
                    low = child.name.lower()
                    if (
                        (low.endswith((".json", ".jsonl", ".ndjson")) and _looks_like_signal_json_bytes(raw))
                        or (low.endswith(".csv") and _looks_like_signal_csv_bytes(raw, child.name))
                        or (low.endswith(".txt") and _looks_like_signal_txt_bytes(raw, f"{target.name}/{child.name}"))
                    ):
                        _parse_one_file(child.name, raw, d_res)

            if progress_cb and chats:
                progress_cb(len(chats), len(chats), f"Разбор Signal завершён: {len(chats)} чат(ов)")

            if not chats:
                raise ExportFormatError(
                    "В выбранном источнике не найдены переписки Signal (JSON/JSONL, CSV или текстовый экспорт).",
                    source_hint=_SIGNAL_SOURCE,
                    guide_key=_SIGNAL_SOURCE,
                )

            return ParseSession(iter(chats), close_cb=stack.close)
        except Exception:
            stack.close()
            raise
