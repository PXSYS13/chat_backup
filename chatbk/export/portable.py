"""Self-contained static offline HTML archive exporter (works directly via file:// without a server)."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import chatbk
from chatbk.core.db import ArchiveDB
from chatbk.core.dedup import normalize_ru
from chatbk.core.media import MediaStore, safe_fs_path
from chatbk.core.stats import compute_chat_stats

_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_ALREADY_COMPRESSED_EXTS = frozenset(
    {
        ".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".avif",
        ".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi",
        ".mp3", ".ogg", ".oga", ".opus", ".m4a", ".aac", ".flac",
        ".zip", ".gz", ".rar", ".7z", ".pdf",
    }
)

SEARCH_CHUNK_SIZE = 2000

_BUILTIN_PLATFORMS: dict[str, dict[str, str]] = {
    "whatsapp": {
        "slug": "whatsapp",
        "label": "WhatsApp",
        "short": "WA",
        "color_light": "#2c7350",
        "color_dark": "#86c3a1",
    },
    "telegram": {
        "slug": "telegram",
        "label": "Telegram",
        "short": "TG",
        "color_light": "#2d6596",
        "color_dark": "#8fb9e2",
    },
    "vk": {
        "slug": "vk",
        "label": "ВКонтакте",
        "short": "VK",
        "color_light": "#2b5b9e",
        "color_dark": "#85b2ec",
    },
    "discord": {
        "slug": "discord",
        "label": "Discord",
        "short": "DC",
        "color_light": "#52549c",
        "color_dark": "#a6a8e8",
    },
    "instagram": {
        "slug": "instagram",
        "label": "Instagram",
        "short": "IG",
        "color_light": "#9e3c63",
        "color_dark": "#e394b3",
    },
    "facebook": {
        "slug": "facebook",
        "label": "Messenger",
        "short": "FB",
        "color_light": "#34609a",
        "color_dark": "#8cb5e6",
    },
    "viber": {
        "slug": "viber",
        "label": "Viber",
        "short": "VB",
        "color_light": "#6c4b94",
        "color_dark": "#bc9fe0",
    },
    "signal": {
        "slug": "signal",
        "label": "Signal",
        "short": "SG",
        "color_light": "#2d5f9e",
        "color_dark": "#8bb6eb",
    },
    "twitter": {
        "slug": "twitter",
        "label": "X (Twitter)",
        "short": "X",
        "color_light": "#474a52",
        "color_dark": "#b4b7bf",
    },
    "slack": {
        "slug": "slack",
        "label": "Slack",
        "short": "SL",
        "color_light": "#784369",
        "color_dark": "#d298c1",
    },
    "ok": {
        "slug": "ok",
        "label": "Одноклассники",
        "short": "OK",
        "color_light": "#a85d22",
        "color_dark": "#e4a772",
    },
    "generic": {
        "slug": "generic",
        "label": "CSV / JSON",
        "short": "Файл",
        "color_light": "#5b5f66",
        "color_dark": "#b0b4bc",
    },
}

_PLATFORM_ALIASES: dict[str, str] = {
    "x": "twitter",
    "x.com": "twitter",
    "messenger": "facebook",
    "fb": "facebook",
    "vkontakte": "vk",
    "ok.ru": "ok",
    "odnoklassniki": "ok",
    "wa": "whatsapp",
    "tg": "telegram",
    "csv": "generic",
    "json": "generic",
}

_SELF_AUTHOR_NAMES = frozenset({"я", "вы", "you", "me", "self", "saved messages"})

_CHAT_TITLE_PREFIX_RE = re.compile(
    r"^(?:чат\s+whatsapp\s+с\s+|чат\s+whatsapp\s*[-–—:]?\s*|whatsapp\s+chat\s+with\s+|whatsapp\s+chat\s*[-–—:]?\s*|переписка\s+с\s+|чат\s+с\s+)",
    re.IGNORECASE,
)
_CHAT_TITLE_PLATFORM_SUFFIX_RE = re.compile(
    r"\s*\((?:whatsapp|telegram|vk|вк|вконтакте|discord|instagram|facebook|messenger|viber|signal|twitter|x|slack|ok|tg|wa|dc|ig|fb)\)\s*$",
    re.IGNORECASE,
)
_IDENTITY_NON_WORD_RE = re.compile(r"[^\w\s]+", re.UNICODE)


def _normalize_chat_identity(raw: Any) -> str:
    """Normalize a chat title or author name for 1-on-1 DM peer matching."""
    text = str(raw or "").strip()
    if not text:
        return ""
    text = _CHAT_TITLE_PREFIX_RE.sub("", text).strip()
    text = _CHAT_TITLE_PLATFORM_SUFFIX_RE.sub("", text).strip()
    text = text.lower().replace("ё", "е").replace("_", " ")
    text = _IDENTITY_NON_WORD_RE.sub(" ", text)
    return " ".join(text.split())


def _author_matches_title(author_norm: str, title_norm: str) -> bool:
    if not author_norm or not title_norm:
        return False
    if author_norm == title_norm:
        return True
    if len(author_norm) >= 2 and (
        f" {author_norm} " in f" {title_norm} " or f" {title_norm} " in f" {author_norm} "
    ):
        return True
    if len(author_norm) >= 3 and len(title_norm) >= 3:
        return author_norm in title_norm or title_norm in author_norm
    return False


def _resolve_inferred_me_author(chat_title: str, authors: list[str]) -> str | None:
    """Infer outgoing ('me') author for a 1-on-1 chat by matching the peer against chat_title."""
    distinct: list[str] = []
    seen: set[str] = set()
    for raw in authors:
        clean = str(raw or "").strip()
        if clean and clean not in seen:
            seen.add(clean)
            distinct.append(clean)

    # If a standard self-author name is present, prefer it explicitly
    for name in distinct:
        if name.lower() in _SELF_AUTHOR_NAMES:
            return name

    if len(distinct) != 2:
        return None

    title_norm = _normalize_chat_identity(chat_title)
    if not title_norm:
        return None

    matches = [name for name in distinct if _author_matches_title(_normalize_chat_identity(name), title_norm)]
    if len(matches) == 1:
        peer = matches[0]
        return distinct[1] if distinct[0] == peer else distinct[0]
    return None


def _normalize_platform_slug(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    return _PLATFORM_ALIASES.get(s, s)


def _format_custom_platform_label(slug: str) -> str:
    clean = slug[7:] if slug.startswith("custom:") else slug
    clean = clean.replace("_", " ").replace("-", " ").strip()
    if not clean:
        return "Источник"
    return clean[0].upper() + clean[1:]


def _collect_custom_platforms_meta(db: ArchiveDB) -> dict[str, dict[str, str]]:
    """Read custom platform definitions from DB if supported (safe when schema is older)."""
    fn = getattr(db, "list_custom_platforms", None)
    if not callable(fn):
        return {}
    out: dict[str, dict[str, str]] = {}
    try:
        rows = fn()
    except Exception:
        return {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        slug = _normalize_platform_slug(row.get("slug"))
        if not slug:
            continue
        label = str(
            row.get("display_name") or row.get("label") or row.get("name") or _format_custom_platform_label(slug)
        ).strip()
        short = str(row.get("short_label") or row.get("short") or label[:4]).strip()
        entry: dict[str, str] = {"slug": slug, "label": label, "short": short}
        if row.get("color_light"):
            entry["color_light"] = str(row["color_light"])
        if row.get("color_dark"):
            entry["color_dark"] = str(row["color_dark"])
        out[slug] = entry
    return out


def _resolve_platform_meta(slug: str, custom_map: dict[str, dict[str, str]]) -> dict[str, str]:
    norm = _normalize_platform_slug(slug)
    if norm in _BUILTIN_PLATFORMS:
        return dict(_BUILTIN_PLATFORMS[norm])
    if norm in custom_map:
        return dict(custom_map[norm])
    label = _format_custom_platform_label(norm or str(slug))
    return {
        "slug": norm or str(slug),
        "label": label,
        "short": label[:4].upper() if len(label) <= 4 else label[:3],
    }


def _detect_is_from_me(msg: dict[str, Any], *, inferred_me_author: str | None = None) -> bool:
    """Detect whether a message is outgoing ('me') from metadata, self-author labels, or 1-on-1 DM peer match."""
    extra = msg.get("extra")
    if isinstance(extra, dict):
        for key in ("is_from_me", "from_me", "is_outgoing", "outgoing", "out"):
            if key in extra and extra[key] is not None:
                val = extra[key]
                if isinstance(val, bool):
                    return val
                if isinstance(val, (int, float)):
                    return val != 0
                if isinstance(val, str):
                    low = val.strip().lower()
                    if low in ("1", "true", "yes", "me", "out", "outgoing"):
                        return True
                    if low in ("0", "false", "no", "in", "incoming"):
                        return False
        role = str(extra.get("sender_role") or extra.get("direction") or "").strip().lower()
        if role in ("me", "self", "outgoing", "owner", "out"):
            return True
        if role in ("other", "incoming", "peer", "in"):
            return False

    author = str(msg.get("author") or "").strip()
    if author.lower() in _SELF_AUTHOR_NAMES:
        return True
    if inferred_me_author and author == inferred_me_author:
        return True
    return False


def _safe_js_json(obj: Any) -> str:
    """Serialize obj to JSON safe for embedding inside <script> or external .js files."""
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("</", "<\\/")
        .replace("<!--", "<\\!--")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _safe_chat_id(target_id: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", target_id).strip("_")
    return cleaned or "chat"


def _msg_has_link(msg: dict[str, Any]) -> bool:
    for ent in msg.get("entities") or []:
        if isinstance(ent, dict) and ent.get("type") in ("link", "text_link", "url"):
            return True
    text = msg.get("text") or ""
    return bool(text and _URL_RE.search(text))


def _prepare_media_for_archive(
    media_list: list[dict[str, Any]],
    media_store: MediaStore,
    archive_media_dir: Path,
    copied_relpaths: set[str],
) -> list[dict[str, Any]]:
    """Copy referenced media files once (deduplicated) and return normalized archive media dicts."""
    out_media: list[dict[str, Any]] = []
    for item in media_list:
        if not isinstance(item, dict):
            continue
        m = dict(item)
        rel = m.get("stored_relpath")
        if rel and not m.get("missing"):
            norm_rel = str(rel).replace("\\", "/").lstrip("/")
            if norm_rel not in copied_relpaths:
                try:
                    src_path = media_store.resolve_path(norm_rel)
                except ValueError:
                    src_path = None
                if src_path is not None and src_path.is_file():
                    dest_path = archive_media_dir / Path(*norm_rel.split("/"))
                    safe_dest = safe_fs_path(dest_path)
                    safe_dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_path, safe_dest)
                    copied_relpaths.add(norm_rel)
                else:
                    m["missing"] = True
                    m["missing_reason"] = m.get("missing_reason") or "файл не найден в архиве"
                    m["stored_relpath"] = None
            if norm_rel in copied_relpaths:
                m["stored_relpath"] = norm_rel
        out_media.append(m)
    return out_media


def _write_search_chunk(data_dir: Path, idx: int, rows: list[list[Any]]) -> None:
    path = safe_fs_path(data_dir / f"search_{idx}.js")
    payload = f"window.__CHATBK_SEARCH_CHUNK__({idx},{_safe_js_json(rows)});\n"
    with open(path, "w", encoding="utf-8", newline="\n") as fp:
        fp.write(payload)


def _write_chat_chunk(
    data_dir: Path,
    safe_id: str,
    target_id: str,
    chunk_idx: int,
    messages: list[dict[str, Any]],
) -> None:
    path = safe_fs_path(data_dir / f"chat_{safe_id}_c{chunk_idx}.js")
    payload = (
        f"window.__CHATBK_CHUNK__({_safe_js_json(target_id)},"
        f"{chunk_idx},{_safe_js_json(messages)});\n"
    )
    with open(path, "w", encoding="utf-8", newline="\n") as fp:
        fp.write(payload)


def _build_portable_folder(
    db: ArchiveDB,
    media_store: MediaStore,
    archive_dir: Path,
    target_ids: list[str] | None,
    chunk_size: int,
) -> None:
    safe_archive_dir = safe_fs_path(archive_dir)
    data_dir = archive_dir / "data"
    media_dir = archive_dir / "media"
    safe_archive_dir.mkdir(parents=True, exist_ok=True)
    safe_fs_path(data_dir).mkdir(parents=True, exist_ok=True)
    safe_fs_path(media_dir).mkdir(parents=True, exist_ok=True)

    # Resolve chats to include
    if target_ids:
        chats: list[dict[str, Any]] = []
        seen_tids: set[str] = set()
        for tid in target_ids:
            if tid in seen_tids:
                continue
            info = db.get_chat(tid)
            if info is not None:
                seen_tids.add(tid)
                chats.append(info)
    else:
        chats = db.list_chats()

    copied_media: set[str] = set()
    manifest_chats: list[dict[str, Any]] = []
    search_buf: list[list[Any]] = []
    search_chunk_idx = 0
    total_messages = 0
    custom_platforms = _collect_custom_platforms_meta(db)
    platforms_manifest: dict[str, dict[str, str]] = {}

    def _register_platform(raw_slug: Any) -> str:
        norm = _normalize_platform_slug(raw_slug)
        if norm and norm not in platforms_manifest:
            platforms_manifest[norm] = _resolve_platform_meta(norm, custom_platforms)
        return norm

    for chat in chats:
        target_id = str(chat["target_id"])
        safe_id = _safe_chat_id(target_id)
        chat_title = str(chat.get("title") or target_id)
        chat_sources = list(
            dict.fromkeys(
                s for s in (_register_platform(src) for src in (chat.get("sources") or [])) if s
            )
        )
        authors_raw = db.list_authors(target_id)
        authors_unique = list(
            dict.fromkeys(
                str(a.get("canonical_author") or a.get("author") or "")
                for a in authors_raw
                if (a.get("canonical_author") or a.get("author"))
            )
        )
        inferred_me_author = _resolve_inferred_me_author(chat_title, authors_unique)

        chunk_buf: list[dict[str, Any]] = []
        chunk_idx = 0
        msg_count = 0
        msg_id_to_chunk: dict[int, int] = {}

        for msg in db.iter_all_messages(target_id):
            msg_count += 1
            total_messages += 1
            mid = int(msg["id"])
            msg_id_to_chunk[mid] = chunk_idx

            media_items = _prepare_media_for_archive(
                msg.get("media") or [],
                media_store,
                media_dir,
                copied_media,
            )

            reply_preview = msg.get("reply_preview")
            if isinstance(reply_preview, dict):
                rp = dict(reply_preview)
                rep_id = rp.get("id")
                if isinstance(rep_id, int) and rep_id in msg_id_to_chunk:
                    rp["chunk"] = msg_id_to_chunk[rep_id]
            else:
                rp = None

            msg_source = _register_platform(msg.get("source"))
            compact_msg: dict[str, Any] = {
                "id": mid,
                "source": msg_source,
                "ts": int(msg["timestamp_utc"]),
                "iso": msg.get("timestamp_iso") or "",
                "author": msg.get("author") or "",
                "mine": _detect_is_from_me(msg, inferred_me_author=inferred_me_author),
                "text": msg.get("text") or "",
                "entities": msg.get("entities") or [],
                "type": msg.get("type") or "text",
                "reply_to": msg.get("reply_to"),
                "reply_preview": rp,
                "forwarded_from": msg.get("forwarded_from"),
                "media": media_items,
                "edited": msg.get("edited"),
                "reactions": msg.get("reactions") or [],
                "extra": msg.get("extra") or {},
            }
            chunk_buf.append(compact_msg)

            # Compact search record:
            # [target_id, chunk_idx, msg_id, ts_utc, author, norm_text, norm_author, msg_type, media_kinds, has_link, preview]
            text_raw = compact_msg["text"]
            author_raw = compact_msg["author"]
            media_kinds = sorted(
                {str(m.get("kind") or "other") for m in media_items if isinstance(m, dict)}
            )
            has_link = 1 if _msg_has_link(msg) else 0
            preview = text_raw[:240]
            search_buf.append(
                [
                    target_id,
                    chunk_idx,
                    mid,
                    compact_msg["ts"],
                    author_raw,
                    normalize_ru(text_raw),
                    normalize_ru(author_raw),
                    compact_msg["type"],
                    media_kinds,
                    has_link,
                    preview,
                ]
            )
            if len(search_buf) >= SEARCH_CHUNK_SIZE:
                _write_search_chunk(data_dir, search_chunk_idx, search_buf)
                search_chunk_idx += 1
                search_buf = []

            if len(chunk_buf) >= chunk_size:
                _write_chat_chunk(data_dir, safe_id, target_id, chunk_idx, chunk_buf)
                chunk_idx += 1
                chunk_buf = []

        if chunk_buf:
            _write_chat_chunk(data_dir, safe_id, target_id, chunk_idx, chunk_buf)
            chunk_idx += 1

        stats = compute_chat_stats(db, target_id)

        manifest_chats.append(
            {
                "target_id": target_id,
                "safe_id": safe_id,
                "title": chat_title,
                "sources": chat_sources,
                "chat_type": chat.get("chat_type") or "personal",
                "message_count": msg_count,
                "chunk_count": chunk_idx,
                "chunk_size": chunk_size,
                "last_timestamp_utc": chat.get("last_timestamp_utc"),
                "last_preview": chat.get("last_preview") or "",
                "authors": authors_unique,
                "inferred_me_author": inferred_me_author,
                "stats": stats,
            }
        )

    if search_buf:
        _write_search_chunk(data_dir, search_chunk_idx, search_buf)
        search_chunk_idx += 1

    manifest = {
        "version": getattr(chatbk, "__version__", "0.1.0"),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_chats": len(manifest_chats),
        "total_messages": total_messages,
        "total_media": len(copied_media),
        "search_chunks": search_chunk_idx,
        "platforms": platforms_manifest,
        "chats": manifest_chats,
    }
    manifest_path = safe_fs_path(data_dir / "manifest.js")
    with open(manifest_path, "w", encoding="utf-8", newline="\n") as fp:
        fp.write(f"window.__CHATBK_MANIFEST__({_safe_js_json(manifest)});\n")

    index_path = safe_fs_path(archive_dir / "index.html")
    with open(index_path, "w", encoding="utf-8", newline="\n") as fp:
        fp.write(_PORTABLE_INDEX_HTML)


def export_portable_archive(
    db: ArchiveDB,
    media_store: MediaStore,
    output_dir: Path,
    target_ids: list[str] | None = None,
    as_zip: bool = False,
    chunk_size: int = 500,
) -> Path:
    """Export selected chats (or whole archive) as a self-contained offline HTML archive or ZIP.

    Works directly by opening ``index.html`` via ``file://`` without any local HTTP server.
    """
    safe_chunk_size = max(1, int(chunk_size))
    out_path = Path(output_dir)

    if not as_zip:
        _build_portable_folder(db, media_store, out_path, target_ids, safe_chunk_size)
        return out_path

    if out_path.suffix.lower() == ".zip":
        zip_path = out_path
        safe_fs_path(zip_path.parent).mkdir(parents=True, exist_ok=True)
    else:
        safe_fs_path(out_path).mkdir(parents=True, exist_ok=True)
        zip_path = out_path / "ЧатБК_архив.zip"

    with tempfile.TemporaryDirectory(prefix="chatbk_portable_stage_") as tmp_str:
        stage_dir = Path(tmp_str)
        _build_portable_folder(db, media_store, stage_dir, target_ids, safe_chunk_size)

        with zipfile.ZipFile(safe_fs_path(zip_path), "w", allowZip64=True) as zf:
            for root_str, _dirs, files in os.walk(stage_dir):
                root = Path(root_str)
                for fname in sorted(files):
                    fpath = root / fname
                    rel = fpath.relative_to(stage_dir).as_posix()
                    comp = (
                        zipfile.ZIP_STORED
                        if fpath.suffix.lower() in _ALREADY_COMPRESSED_EXTS
                        else zipfile.ZIP_DEFLATED
                    )
                    zf.write(safe_fs_path(fpath), arcname=rel, compress_type=comp)

    return zip_path


# ---------------------------------------------------------------------------
# Self-Contained Offline Messenger HTML/CSS/JS Template
# Zero external URLs, zero network calls, works strictly via file:// + <script>
# ---------------------------------------------------------------------------

_PORTABLE_INDEX_HTML = r"""<!DOCTYPE html>
<html lang="ru" data-theme="light">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta http-equiv="Content-Security-Policy" content="default-src 'self' 'unsafe-inline' data: blob:; img-src 'self' data: blob:; media-src 'self' blob:; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline';">
<title>Офлайн-архив Чат БК — Архив переписок</title>
<style>
/* Палитра «Фарфор и Графит» — полностью автономно, без внешних шрифтов и сетевых запросов */
:root,
[data-theme="light"] {
  color-scheme: light;
  --paper: #f7f7f5;
  --sheet: #ffffff;
  --sheet-2: #f1f1ee;
  --ink: #1b1b1f;
  --ink-2: #4f5057;
  --ink-3: #74757c;
  --rule: #e8e8e4;
  --rule-2: #d5d5d0;

  --binding: #efefeb;
  --binding-hover: #e6e6e1;
  --binding-rule: #e0e0db;
  --binding-ink: #1b1b1f;
  --binding-ink-2: #6b6c73;

  --accent: #7a2e3b;
  --accent-ink: #ffffff;
  --accent-soft: #f5e9eb;

  --mine: #f2e8ea;
  --mine-rule: #e4d1d5;
  --wa: #2c7350;
  --wa-soft: #e5f0ea;
  --tg: #2d6596;
  --tg-soft: #e6eef6;
  --src-whatsapp: #2c7350;
  --src-whatsapp-soft: #e5f0ea;
  --src-telegram: #2d6596;
  --src-telegram-soft: #e6eef6;
  --src-vk: #2b5b9e;
  --src-vk-soft: #e5edf8;
  --src-discord: #52549c;
  --src-discord-soft: #ececf8;
  --src-instagram: #9e3c63;
  --src-instagram-soft: #f8e9ef;
  --src-facebook: #34609a;
  --src-facebook-soft: #e7eef7;
  --src-viber: #6c4b94;
  --src-viber-soft: #efeaf6;
  --src-signal: #2d5f9e;
  --src-signal-soft: #e6eef8;
  --src-twitter: #474a52;
  --src-twitter-soft: #ececef;
  --src-slack: #784369;
  --src-slack-soft: #f3e9f0;
  --src-ok: #a85d22;
  --src-ok-soft: #f8eee5;
  --src-generic: #5b5f66;
  --src-generic-soft: #eeeeef;
  --ok: #2c7350;
  --mark: #fbe3a1;
  --warn-bg: #f7efe2;
  --warn-text: #8a5318;

  --author-0: #7a2e3b;
  --author-1: #2c7350;
  --author-2: #2d6596;
  --author-3: #7b4b2a;
  --author-4: #65457a;
  --author-5: #2d6a6a;

  --print-shadow: 0 1px 2px rgba(20, 20, 30, 0.08), 0 10px 26px -14px rgba(20, 20, 30, 0.28);
  --font-serif: Georgia, "Times New Roman", "Palatino Linotype", "Book Antiqua", serif;
  --font-sans: system-ui, -apple-system, "Segoe UI", Roboto, "Noto Sans", Arial, sans-serif;
  --font-mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}

[data-theme="dark"] {
  color-scheme: dark;
  --paper: #151517;
  --sheet: #1d1d20;
  --sheet-2: #252528;
  --ink: #e9e7e3;
  --ink-2: #b3b1ac;
  --ink-3: #8a8984;
  --rule: #2a2a2e;
  --rule-2: #3a3a3f;

  --binding: #111113;
  --binding-hover: #1c1c1f;
  --binding-rule: #232326;
  --binding-ink: #e9e7e3;
  --binding-ink-2: #8a8984;

  --accent: #e29aa3;
  --accent-ink: #2a0f15;
  --accent-soft: #3a2228;

  --mine: #2f2026;
  --mine-rule: #49303a;
  --wa: #86c3a1;
  --wa-soft: #1f2c25;
  --tg: #8fb9e2;
  --tg-soft: #1e2733;
  --src-whatsapp: #86c3a1;
  --src-whatsapp-soft: #1f2c25;
  --src-telegram: #8fb9e2;
  --src-telegram-soft: #1e2733;
  --src-vk: #85b2ec;
  --src-vk-soft: #1d2738;
  --src-discord: #a6a8e8;
  --src-discord-soft: #242538;
  --src-instagram: #e394b3;
  --src-instagram-soft: #37202b;
  --src-facebook: #8cb5e6;
  --src-facebook-soft: #1e2836;
  --src-viber: #bc9fe0;
  --src-viber-soft: #292135;
  --src-signal: #8bb6eb;
  --src-signal-soft: #1d2736;
  --src-twitter: #b4b7bf;
  --src-twitter-soft: #26272c;
  --src-slack: #d298c1;
  --src-slack-soft: #31212d;
  --src-ok: #e4a772;
  --src-ok-soft: #36261a;
  --src-generic: #b0b4bc;
  --src-generic-soft: #27282d;
  --ok: #86c3a1;
  --mark: #6a5520;
  --warn-bg: #2c2419;
  --warn-text: #e0b878;

  --author-0: #e29aa3;
  --author-1: #86c3a1;
  --author-2: #8fb9e2;
  --author-3: #dfad82;
  --author-4: #c6a4dc;
  --author-5: #84c5c5;

  --print-shadow: 0 1px 2px rgba(0, 0, 0, 0.45), 0 12px 30px -14px rgba(0, 0, 0, 0.7);
}

*, *::before, *::after { box-sizing: border-box; }

.no-theme-transition *,
.no-theme-transition *::before,
.no-theme-transition *::after {
  transition: none !important;
}

html, body {
  margin: 0;
  padding: 0;
  height: 100%;
  overflow: hidden;
  font-family: var(--font-sans);
  background: var(--paper);
  color: var(--ink);
  -webkit-font-smoothing: antialiased;
}

::selection {
  background: var(--accent-soft);
  color: var(--ink);
}

.scroll-thin {
  scrollbar-width: thin;
  scrollbar-color: var(--rule-2) transparent;
}

/* App Shell */
.app {
  display: flex;
  flex-direction: column;
  height: 100vh;
  width: 100vw;
  overflow: hidden;
  background: var(--paper);
}

/* Editorial Archive Header */
.archive-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px 20px;
  padding: 11px 22px;
  border-bottom: 1px solid var(--rule);
  background: var(--paper);
  flex-shrink: 0;
}

.archive-brand {
  min-width: 0;
}

.archive-title {
  font-family: var(--font-serif);
  font-size: 19px;
  font-weight: 500;
  line-height: 1.2;
  letter-spacing: -0.01em;
  color: var(--ink);
}

.archive-meta {
  font-size: 12px;
  color: var(--ink-3);
  margin-top: 2px;
}

.archive-right {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 10px;
}

.offline-badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
  color: var(--ink-3);
  background: var(--sheet-2);
  border: 1px solid var(--rule);
  border-radius: 999px;
  padding: 4px 11px;
  white-space: nowrap;
}

.offline-badge svg {
  color: var(--ok);
  flex-shrink: 0;
}

.icon-btn {
  appearance: none;
  border: 1px solid transparent;
  background: transparent;
  color: var(--ink-2);
  width: 36px;
  height: 36px;
  border-radius: 999px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  padding: 0;
  transition: background-color 0.15s ease, color 0.15s ease, transform 0.12s ease;
}

.icon-btn:hover {
  background: var(--sheet-2);
  color: var(--ink);
}

.icon-btn:active {
  transform: scale(0.95);
}

.icon-sun { display: none; }
.icon-moon { display: block; }
[data-theme="dark"] .icon-sun { display: block; }
[data-theme="dark"] .icon-moon { display: none; }

/* Workspace */
.workspace {
  display: flex;
  flex: 1;
  min-height: 0;
  overflow: hidden;
}

.workspace.single-chat .sidebar {
  display: none;
}

/* Book-Binding Left Sidebar */
.sidebar {
  width: 260px;
  min-width: 232px;
  max-width: 300px;
  background: var(--binding);
  border-right: 1px solid var(--binding-rule);
  color: var(--binding-ink);
  display: flex;
  flex-direction: column;
  flex-shrink: 0;
}

.sidebar[hidden] {
  display: none;
}

.sidebar-controls {
  padding: 14px 12px 10px;
}

.platform-filter {
  display: flex;
  gap: 4px;
  overflow-x: auto;
  margin-top: 9px;
  padding-bottom: 2px;
}

.platform-filter[hidden] {
  display: none;
}

.pf-pill {
  appearance: none;
  border: 1px solid transparent;
  background: transparent;
  color: var(--binding-ink-2);
  font-family: var(--font-sans);
  font-size: 11.5px;
  font-weight: 500;
  padding: 3px 8px;
  border-radius: 7px;
  cursor: pointer;
  white-space: nowrap;
  flex-shrink: 0;
  transition: background-color 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}

.pf-pill:hover {
  background: var(--binding-hover);
  color: var(--binding-ink);
}

.pf-pill.active {
  background: var(--sheet);
  color: var(--ink);
  border-color: var(--binding-rule);
  box-shadow: 0 1px 0 var(--rule);
}

.search-box-wrap {
  display: flex;
  align-items: center;
  gap: 8px;
  height: 36px;
  padding: 0 11px;
  border-radius: 9px;
  background: var(--sheet);
  border: 1px solid var(--binding-rule);
  color: var(--binding-ink-2);
  transition: border-color 0.15s ease;
}

.search-box-wrap:focus-within {
  border-color: var(--accent);
}

.search-box-wrap svg {
  flex-shrink: 0;
}

.search-box-wrap input {
  width: 100%;
  min-width: 0;
  border: 0;
  background: transparent;
  color: var(--ink);
  font-family: var(--font-sans);
  font-size: 13px;
  outline: none;
}

.search-box-wrap input::placeholder {
  color: var(--binding-ink-2);
}

.input {
  width: 100%;
  padding: 7px 10px;
  border-radius: 8px;
  border: 1px solid var(--rule-2);
  background: var(--sheet-2);
  color: var(--ink);
  font-family: var(--font-sans);
  font-size: 13px;
  outline: none;
  transition: border-color 0.15s ease;
}

.input:focus {
  border-color: var(--accent);
}

.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  height: 32px;
  padding: 0 11px;
  border-radius: 8px;
  border: 1px solid var(--rule);
  background: var(--sheet);
  color: var(--ink-2);
  font-family: var(--font-sans);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  white-space: nowrap;
  transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease, transform 0.12s ease;
}

.btn:hover {
  background: var(--sheet-2);
  border-color: var(--rule-2);
  color: var(--ink);
}

.btn:active {
  transform: scale(0.98);
}

.btn-primary {
  background: var(--accent);
  color: var(--accent-ink);
  border-color: var(--accent);
}

.btn-primary:hover {
  background: var(--accent);
  border-color: var(--accent);
  color: var(--accent-ink);
  filter: brightness(1.08);
}

.chat-list {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 4px 8px 16px;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.chat-item {
  display: flex;
  gap: 10px;
  padding: 9px 10px;
  border-radius: 10px;
  cursor: pointer;
  align-items: center;
  transition: background-color 0.14s ease, box-shadow 0.14s ease;
}

.chat-item:hover {
  background: var(--binding-hover);
}

.chat-item.active {
  background: var(--sheet);
  box-shadow: 0 1px 0 var(--rule), 0 0 0 1px var(--rule);
}

.avatar {
  width: 34px;
  height: 34px;
  border-radius: 50%;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  font-family: var(--font-serif);
  font-weight: 500;
  font-size: 12.5px;
  letter-spacing: -0.01em;
}

.avatar-tone-0 { background: var(--accent-soft); color: var(--accent); }
.avatar-tone-1 { background: var(--wa-soft); color: var(--wa); }
.avatar-tone-2 { background: var(--tg-soft); color: var(--tg); }
.avatar-tone-3 { background: var(--sheet-2); color: var(--ink-2); }

.chat-meta { min-width: 0; flex: 1; }

.chat-row1 {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 6px;
}

.chat-name {
  font-weight: 500;
  font-size: 13.5px;
  color: var(--ink);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.chat-count {
  font-size: 11px;
  color: var(--ink-3);
  flex-shrink: 0;
  font-variant-numeric: tabular-nums;
}

.chat-row2 {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 2px;
}

.chat-preview {
  font-size: 11.5px;
  color: var(--ink-3);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  flex: 1;
}

/* Editorial Source Marks (neutral typography instead of loud pills) */
.source-mark {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 11px;
  font-weight: 500;
  white-space: nowrap;
  flex-shrink: 0;
}

.source-wa, .source-plat-whatsapp { color: var(--src-whatsapp); }
.source-tg, .source-plat-telegram { color: var(--src-telegram); }
.source-plat-vk { color: var(--src-vk); }
.source-plat-discord { color: var(--src-discord); }
.source-plat-instagram { color: var(--src-instagram); }
.source-plat-facebook { color: var(--src-facebook); }
.source-plat-viber { color: var(--src-viber); }
.source-plat-signal { color: var(--src-signal); }
.source-plat-twitter { color: var(--src-twitter); }
.source-plat-slack { color: var(--src-slack); }
.source-plat-ok { color: var(--src-ok); }
.source-plat-generic { color: var(--src-generic); }
.source-plat-custom-0 { color: var(--author-0); }
.source-plat-custom-1 { color: var(--author-1); }
.source-plat-custom-2 { color: var(--author-2); }
.source-plat-custom-3 { color: var(--author-3); }
.source-plat-custom-4 { color: var(--author-4); }
.source-plat-custom-5 { color: var(--author-5); }
.source-plat-custom-color { color: var(--plat-light, var(--ink-2)); }
[data-theme="dark"] .source-plat-custom-color { color: var(--plat-dark, var(--plat-light, var(--ink-2))); }
.source-sep { color: var(--ink-3); }

.btn-select {
  height: 32px;
  max-width: 156px;
  padding: 0 9px;
  border-radius: 8px;
  border: 1px solid var(--rule);
  background: var(--sheet);
  color: var(--ink-2);
  font-family: var(--font-sans);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  outline: none;
}

.btn-select:focus {
  border-color: var(--accent);
}

.btn-select[hidden] {
  display: none;
}

/* Main Reading Column */
.main {
  flex: 1;
  display: flex;
  flex-direction: column;
  min-width: 0;
  position: relative;
  background: var(--paper);
}

.topbar {
  padding: 12px 24px;
  background: var(--paper);
  border-bottom: 1px solid var(--rule);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  flex-shrink: 0;
}

.topbar-left {
  min-width: 0;
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px 12px;
}

.topbar-title {
  margin: 0;
  font-family: var(--font-serif);
  font-size: 22px;
  font-weight: 500;
  line-height: 1.25;
  letter-spacing: -0.01em;
  color: var(--ink);
  display: inline-flex;
  align-items: center;
  gap: 10px;
}

.topbar-sub {
  font-size: 12.5px;
  color: var(--ink-3);
}

.topbar-actions {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}

.timeline {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 16px 24px 64px;
}

.timeline-inner {
  max-width: 1120px;
  width: 100%;
  margin: 0 auto;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.chunk-bar {
  display: flex;
  justify-content: center;
  gap: 10px;
  margin: 10px 0;
}

.date-pill {
  position: sticky;
  top: 6px;
  z-index: 2;
  align-self: center;
  background: var(--paper);
  color: var(--ink-2);
  font-family: var(--font-serif);
  font-style: italic;
  font-size: 13.5px;
  font-weight: 400;
  padding: 4px 14px;
  border-radius: 999px;
  box-shadow: 0 0 0 1px var(--rule);
  margin: 14px 0 6px;
}

@supports (background: color-mix(in srgb, red 50%, transparent)) {
  .date-pill {
    background: color-mix(in srgb, var(--paper) 90%, transparent);
    backdrop-filter: blur(6px);
  }
}

.msg-wrap {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  max-width: min(78%, 580px);
  padding: 2px 0;
}

.msg-wrap.mine {
  align-self: flex-end;
  align-items: flex-end;
}

.msg-wrap.mine .bubble {
  background: var(--mine);
  border-color: var(--mine-rule);
  border-radius: 16px 16px 5px 16px;
}

.msg-wrap.mine .bubble.highlight {
  border-color: var(--accent);
}

.msg-wrap.mine .media-stack {
  align-items: flex-end;
}

.msg-wrap.system-wrap {
  align-self: center;
  align-items: center;
  max-width: 88%;
  margin: 4px 0;
}

.system-pill {
  background: var(--sheet-2);
  color: var(--ink-3);
  border: 1px solid var(--rule);
  font-size: 12px;
  padding: 5px 13px;
  border-radius: 999px;
  text-align: center;
}

.bubble {
  background: var(--sheet);
  border: 1px solid var(--rule);
  border-radius: 16px 16px 16px 5px;
  padding: 10px 15px;
  width: fit-content;
  max-width: 100%;
  word-break: break-word;
  transition: box-shadow 0.25s ease, border-color 0.25s ease;
}

.bubble.highlight {
  border-color: var(--accent);
  box-shadow: 0 0 0 3px var(--accent-soft);
}

.bubble-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 4px;
  flex-wrap: wrap;
}

.author-name {
  font-size: 12.5px;
  font-weight: 600;
}

.author-tone-0 { color: var(--author-0); }
.author-tone-1 { color: var(--author-1); }
.author-tone-2 { color: var(--author-2); }
.author-tone-3 { color: var(--author-3); }
.author-tone-4 { color: var(--author-4); }
.author-tone-5 { color: var(--author-5); }

.msg-time {
  font-size: 11.5px;
  color: var(--ink-3);
  font-variant-numeric: tabular-nums;
}

.edited-tag {
  font-size: 11px;
  color: var(--ink-3);
  font-style: italic;
}

.reply-box {
  border-left: 2px solid var(--accent);
  background: var(--sheet-2);
  padding: 5px 10px;
  border-radius: 0 8px 8px 0;
  margin-bottom: 7px;
  cursor: pointer;
  font-size: 12.5px;
  transition: background-color 0.15s ease;
}

.reply-box:hover {
  background: var(--accent-soft);
}

.reply-author {
  font-weight: 600;
  color: var(--accent);
}

.reply-text {
  color: var(--ink-2);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 440px;
}

.fwd-label {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  color: var(--ink-3);
  margin-bottom: 5px;
}

.fwd-label strong {
  color: var(--ink-2);
  font-weight: 500;
}

.msg-text {
  font-size: 14.5px;
  line-height: 1.55;
  white-space: pre-wrap;
  color: var(--ink);
}

.msg-text code {
  background: var(--sheet-2);
  border: 1px solid var(--rule);
  padding: 1px 5px;
  border-radius: 5px;
  font-family: var(--font-mono);
  font-size: 12.5px;
}

.msg-text pre {
  background: var(--sheet-2);
  border: 1px solid var(--rule);
  padding: 9px 11px;
  border-radius: 9px;
  overflow-x: auto;
  font-size: 12.5px;
  margin: 6px 0;
}

.msg-text pre code {
  background: transparent;
  border: 0;
  padding: 0;
}

.msg-text blockquote {
  border-left: 2px solid var(--rule-2);
  margin: 5px 0;
  padding-left: 10px;
  color: var(--ink-2);
}

.msg-text a {
  color: var(--accent);
  text-decoration: underline;
  text-underline-offset: 2px;
}

.spoiler {
  background: var(--ink-2);
  color: transparent;
  border-radius: 4px;
  padding: 0 4px;
  cursor: pointer;
  user-select: none;
  transition: background-color 0.15s ease, color 0.15s ease;
}

.spoiler.revealed {
  background: var(--sheet-2);
  color: var(--ink);
}

/* Media Elements — Printed Photograph Aesthetic */
.media-stack {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 8px;
  margin-top: 8px;
}

.media-photo-frame {
  background: var(--sheet);
  padding: 5px;
  border: 1px solid var(--rule);
  border-radius: 8px;
  box-shadow: var(--print-shadow);
  display: inline-block;
}

.media-photo {
  max-width: 350px;
  max-height: 320px;
  border-radius: 4px;
  cursor: zoom-in;
  display: block;
}

.media-sticker {
  max-width: 160px;
  max-height: 160px;
  display: block;
}

.media-video {
  max-width: 370px;
  max-height: 320px;
  border-radius: 10px;
  background: #0e0e10;
  box-shadow: var(--print-shadow);
}

.media-round {
  width: 204px;
  height: 204px;
  border-radius: 50%;
  object-fit: cover;
  border: 2px solid var(--accent);
  background: #0e0e10;
  box-shadow: var(--print-shadow);
  cursor: pointer;
}

.voice-card {
  display: flex;
  flex-direction: column;
  gap: 5px;
  background: var(--sheet-2);
  border: 1px solid var(--rule);
  border-radius: 12px;
  padding: 9px 12px;
}

.voice-label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  font-weight: 500;
  color: var(--ink-2);
}

.voice-label svg {
  color: var(--accent);
}

.voice-card audio {
  max-width: 280px;
  height: 34px;
}

.doc-card {
  display: inline-flex;
  align-items: center;
  gap: 11px;
  padding: 9px 13px;
  background: var(--paper);
  border: 1px solid var(--rule);
  border-radius: 12px;
  color: var(--ink);
  text-decoration: none;
  font-size: 13.5px;
  font-weight: 500;
  transition: border-color 0.15s ease, background-color 0.15s ease;
}

.doc-card:hover {
  border-color: var(--accent);
  background: var(--sheet-2);
}

.doc-icon {
  width: 34px;
  height: 34px;
  border-radius: 8px;
  background: var(--accent-soft);
  color: var(--accent);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.doc-sub {
  display: block;
  font-size: 11.5px;
  font-weight: 400;
  color: var(--ink-3);
  margin-top: 1px;
}

.missing-badge {
  display: inline-flex;
  align-items: flex-start;
  gap: 9px;
  padding: 9px 12px;
  border-radius: 12px;
  border: 1px dashed var(--rule-2);
  background: var(--paper);
  color: var(--ink-2);
  font-size: 12.5px;
  line-height: 1.45;
}

.missing-badge svg {
  color: var(--ink-3);
  flex-shrink: 0;
  margin-top: 1px;
}

/* Structured Cards: Polls, Location, Contact */
.card-box {
  background: var(--paper);
  border: 1px solid var(--rule);
  border-radius: 12px;
  padding: 11px 14px;
  margin-top: 7px;
  font-size: 13.5px;
  min-width: 240px;
}

.poll-kicker {
  font-size: 11.5px;
  color: var(--ink-3);
  margin-bottom: 3px;
}

.poll-question {
  font-size: 14.5px;
  font-weight: 600;
  color: var(--ink);
}

.poll-opt {
  margin-top: 9px;
}

.poll-opt-row {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  font-size: 13px;
  color: var(--ink);
}

.poll-opt-votes {
  color: var(--ink-3);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.poll-bar-bg {
  height: 6px;
  background: var(--sheet-2);
  border-radius: 999px;
  overflow: hidden;
  margin-top: 4px;
}

.poll-bar-fill {
  height: 100%;
  background: var(--accent);
  border-radius: 999px;
}

.card-inline {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  color: var(--ink);
}

.card-inline svg {
  color: var(--accent);
  flex-shrink: 0;
}

.reactions {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 7px;
}

.react-chip {
  background: var(--sheet-2);
  border: 1px solid var(--rule);
  border-radius: 999px;
  padding: 2px 9px;
  font-size: 12px;
  color: var(--ink-2);
}

.deleted-text {
  color: var(--ink-3);
  font-style: italic;
  font-size: 13.5px;
}

.empty-state {
  margin: auto;
  text-align: center;
  color: var(--ink-3);
  max-width: 420px;
  padding: 36px 24px;
  font-size: 14px;
  line-height: 1.55;
}

/* Search Drawer */
.search-drawer {
  width: 380px;
  max-width: 46vw;
  background: var(--sheet);
  border-left: 1px solid var(--rule);
  display: none;
  flex-direction: column;
  flex-shrink: 0;
}

.search-drawer.open {
  display: flex;
}

.search-head {
  padding: 14px;
  border-bottom: 1px solid var(--rule);
  display: flex;
  flex-direction: column;
  gap: 9px;
}

.search-row {
  display: flex;
  gap: 6px;
  align-items: center;
}

.pills {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}

.pill {
  padding: 4px 10px;
  border-radius: 999px;
  border: 1px solid var(--rule);
  background: var(--sheet-2);
  color: var(--ink-2);
  font-family: var(--font-sans);
  font-size: 11.5px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color 0.14s ease, color 0.14s ease, border-color 0.14s ease;
}

.pill:hover {
  border-color: var(--rule-2);
  color: var(--ink);
}

.pill.active {
  background: var(--accent);
  color: var(--accent-ink);
  border-color: var(--accent);
}

.search-status {
  padding: 7px 14px;
  font-size: 12px;
  color: var(--ink-3);
  border-bottom: 1px solid var(--rule);
  background: var(--paper);
}

.search-results {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 10px;
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.search-item {
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px solid var(--rule);
  background: var(--paper);
  cursor: pointer;
  transition: border-color 0.15s ease, background-color 0.15s ease;
}

.search-item:hover {
  border-color: var(--accent);
  background: var(--sheet-2);
}

.search-item-meta {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  font-size: 11.5px;
  color: var(--ink-3);
  margin-bottom: 4px;
}

.search-item-meta strong {
  color: var(--ink);
  font-weight: 600;
}

.search-item-snip {
  font-size: 13px;
  line-height: 1.42;
  color: var(--ink-2);
}

mark {
  background: var(--mark);
  color: var(--ink);
  padding: 0 2px;
  border-radius: 3px;
}

/* Modals (Stats & Lightbox) */
.modal-backdrop {
  position: fixed;
  inset: 0;
  background: rgba(15, 15, 18, 0.72);
  display: none;
  align-items: center;
  justify-content: center;
  z-index: 100;
  padding: 18px;
}

.modal-backdrop.open {
  display: flex;
}

.modal-card {
  background: var(--sheet);
  border: 1px solid var(--rule);
  border-radius: 16px;
  max-width: 820px;
  width: 100%;
  max-height: 88vh;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  box-shadow: var(--print-shadow);
}

.modal-head {
  padding: 15px 20px;
  border-bottom: 1px solid var(--rule);
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
}

.modal-title {
  font-family: var(--font-serif);
  font-size: 19px;
  font-weight: 500;
  color: var(--ink);
}

.modal-body {
  padding: 18px 20px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 14px;
  background: var(--paper);
}

.kpis {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
  gap: 10px;
}

.kpi {
  background: var(--sheet);
  border: 1px solid var(--rule);
  border-radius: 12px;
  padding: 13px 12px;
  text-align: center;
}

.kpi-val {
  font-family: var(--font-serif);
  font-size: 24px;
  font-weight: 500;
  color: var(--accent);
  line-height: 1.2;
}

.kpi-lbl {
  font-size: 12px;
  color: var(--ink-3);
  margin-top: 3px;
}

.chart-box {
  background: var(--sheet);
  border: 1px solid var(--rule);
  border-radius: 12px;
  padding: 14px 16px;
}

.chart-box h4 {
  margin: 0 0 10px;
  font-family: var(--font-serif);
  font-size: 15px;
  font-weight: 500;
  color: var(--ink);
}

/* Harmonize embedded SVG charts with Porcelain Light & Graphite Dark */
#statsBody svg .a-lbl { fill: var(--ink) !important; }
#statsBody svg .a-val,
#statsBody svg .d-ax,
#statsBody svg .h-ax { fill: var(--ink-3) !important; }
#statsBody svg .d-grid,
#statsBody svg .h-grid { stroke: var(--rule) !important; }
#statsBody svg rect[fill="#e2e8f0"],
#statsBody svg rect[fill="#f8fafc"] { fill: var(--sheet-2) !important; }
#statsBody svg rect[fill="#2563eb"] { fill: var(--accent) !important; }
#statsBody svg rect[fill="#0ea5e9"] { fill: var(--tg) !important; }
#statsBody svg text[fill="#64748b"] { fill: var(--ink-3) !important; }

.word-cloud {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.word-tag {
  background: var(--paper);
  border: 1px solid var(--rule);
  border-radius: 999px;
  padding: 4px 10px;
  font-size: 12.5px;
  color: var(--ink-2);
}

.word-tag b {
  color: var(--accent);
  font-weight: 600;
}

.lightbox-close {
  position: fixed;
  top: 18px;
  right: 20px;
  width: 40px;
  height: 40px;
  border-radius: 999px;
  border: 1px solid rgba(255, 255, 255, 0.2);
  background: rgba(20, 20, 24, 0.72);
  color: #ffffff;
  font-size: 18px;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.lightbox-close:hover {
  background: rgba(20, 20, 24, 0.92);
}

.lightbox-img {
  max-width: 92vw;
  max-height: 88vh;
  border-radius: 8px;
  box-shadow: 0 20px 50px rgba(0, 0, 0, 0.55);
}

@media (max-width: 860px) {
  .sidebar { width: 224px; min-width: 196px; }
  .archive-header { padding: 10px 14px; }
  .topbar { padding: 10px 14px; }
  .timeline { padding: 12px 14px 56px; }
  .search-drawer {
    position: fixed;
    right: 0;
    top: 0;
    bottom: 0;
    z-index: 50;
    width: 92vw;
    max-width: 400px;
    box-shadow: -12px 0 32px rgba(0, 0, 0, 0.25);
  }
}
</style>
</head>
<body>
<div class="app">
  <header class="archive-header">
    <div class="archive-brand">
      <div class="archive-title">Архив переписок</div>
      <div class="archive-meta" id="archiveMeta">Сохранено в Чат БК · только для чтения</div>
    </div>
    <div class="archive-right">
      <span class="offline-badge">
        <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M12 20h.01"/>
          <path d="M8.5 16.429a5 5 0 0 1 7 0"/>
          <path d="M5 12.859a10 10 0 0 1 5.17-2.69"/>
          <path d="M19 12.859a10 10 0 0 0-2.007-1.523"/>
          <path d="M2 8.82a15 15 0 0 1 4.177-2.643"/>
          <path d="M22 8.82a15 15 0 0 0-11.288-3.764"/>
          <path d="m2 2 20 20"/>
        </svg>
        <span>Автономный архив · работает без интернета</span>
      </span>
      <button type="button" class="icon-btn" id="btnTheme" title="Сменить тему" aria-label="Сменить тему">
        <svg class="icon-moon" width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/>
        </svg>
        <svg class="icon-sun" width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <circle cx="12" cy="12" r="4"/>
          <path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>
        </svg>
      </button>
    </div>
  </header>

  <div class="workspace" id="workspace">
    <aside class="sidebar" id="sidebar">
      <div class="sidebar-controls">
        <label class="search-box-wrap">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <circle cx="11" cy="11" r="8"/>
            <path d="m21 21-4.3-4.3"/>
          </svg>
          <input id="chatFilter" type="search" placeholder="Поиск чата...">
        </label>
        <div class="platform-filter scroll-thin" id="platformFilter" aria-label="Фильтр по платформе" hidden></div>
      </div>
      <div class="chat-list scroll-thin" id="chatList"></div>
    </aside>

    <main class="main">
      <header class="topbar">
        <div class="topbar-left">
          <h1 class="topbar-title" id="chatTitle">Выберите чат</h1>
          <div class="topbar-sub" id="chatSub">Загрузка архива...</div>
        </div>
        <div class="topbar-actions">
          <select class="btn-select" id="meAuthorSelect" title="Отметить свои сообщения справа" aria-label="Отметить свои сообщения справа" hidden></select>
          <button type="button" class="btn" id="btnSearchToggle">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <circle cx="11" cy="11" r="8"/>
              <path d="m21 21-4.3-4.3"/>
            </svg>
            <span>Поиск</span>
          </button>
          <button type="button" class="btn" id="btnStats">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M3 3v18h18"/>
              <path d="M18 17V9"/>
              <path d="M13 17V5"/>
              <path d="M8 17v-3"/>
            </svg>
            <span>Статистика</span>
          </button>
          <button type="button" class="btn" id="btnTop">В начало</button>
          <button type="button" class="btn" id="btnBottom">Вниз</button>
        </div>
      </header>
      <section class="timeline scroll-thin" id="timeline">
        <div class="empty-state">Выберите чат слева для просмотра сохранённой переписки.</div>
      </section>
    </main>

    <aside class="search-drawer" id="searchDrawer">
      <div class="search-head">
        <div class="search-row">
          <input class="input" id="searchQuery" type="search" placeholder="Поиск по архиву (учитывает ё и е)...">
          <button type="button" class="btn btn-primary" id="btnRunSearch">Найти</button>
          <button type="button" class="btn" id="btnCloseSearch" aria-label="Закрыть поиск">✕</button>
        </div>
        <div class="search-row">
          <select class="input" id="searchScope">
            <option value="all">Во всех чатах</option>
            <option value="current">Только в текущем чате</option>
          </select>
          <select class="input" id="searchAuthor">
            <option value="">Любой автор</option>
          </select>
        </div>
        <div class="search-row">
          <input class="input" id="searchDateFrom" type="date" title="С даты">
          <input class="input" id="searchDateTo" type="date" title="По дату">
        </div>
        <div class="pills" id="searchTypePills">
          <button type="button" class="pill active" data-type="all">Все</button>
          <button type="button" class="pill" data-type="photo">Фото</button>
          <button type="button" class="pill" data-type="video">Видео</button>
          <button type="button" class="pill" data-type="voice">Голосовые</button>
          <button type="button" class="pill" data-type="round_video">Кружки</button>
          <button type="button" class="pill" data-type="link">Ссылки</button>
          <button type="button" class="pill" data-type="file">Файлы</button>
        </div>
      </div>
      <div class="search-status" id="searchStatus">Введите запрос или выберите фильтр</div>
      <div class="search-results scroll-thin" id="searchResults"></div>
    </aside>
  </div>
</div>

<div class="modal-backdrop" id="statsModal">
  <div class="modal-card">
    <div class="modal-head">
      <strong class="modal-title" id="statsTitle">Статистика чата</strong>
      <button type="button" class="btn" id="btnCloseStats">Закрыть</button>
    </div>
    <div class="modal-body scroll-thin" id="statsBody"></div>
  </div>
</div>

<div class="modal-backdrop" id="lightboxModal">
  <button type="button" class="lightbox-close" id="btnCloseLightbox" aria-label="Закрыть просмотр">✕</button>
  <img class="lightbox-img" id="lightboxImg" alt="Просмотр фото">
</div>

<script>
(function () {
  "use strict";

  var state = {
    manifest: null,
    platforms: {},
    chatsById: {},
    activeChatId: null,
    activePlatformFilter: "all",
    meAuthorByChat: {},
    chunkCache: {},       // key "tid#idx" -> messages[]
    chunkWaiters: {},     // key -> [cb]
    loadedWindow: [],     // sorted chunk indices currently rendered
    searchChunks: {},     // idx -> rows[]
    searchWaiters: {},
    searchLoadedAll: false,
    searchType: "all",
    highlightMsgId: null,
    expanding: false
  };

  var BUILTIN_PLATFORMS = {
    whatsapp:  { slug: "whatsapp",  label: "WhatsApp",      short: "WA" },
    telegram:  { slug: "telegram",  label: "Telegram",      short: "TG" },
    vk:        { slug: "vk",        label: "ВКонтакте",     short: "VK" },
    discord:   { slug: "discord",   label: "Discord",       short: "DC" },
    instagram: { slug: "instagram", label: "Instagram",     short: "IG" },
    facebook:  { slug: "facebook",  label: "Messenger",     short: "FB" },
    viber:     { slug: "viber",     label: "Viber",         short: "VB" },
    signal:    { slug: "signal",    label: "Signal",        short: "SG" },
    twitter:   { slug: "twitter",   label: "X (Twitter)",   short: "X"  },
    slack:     { slug: "slack",     label: "Slack",         short: "SL" },
    ok:        { slug: "ok",        label: "Одноклассники", short: "OK" },
    generic:   { slug: "generic",   label: "CSV / JSON",    short: "Файл" }
  };

  var PLATFORM_ALIASES = {
    x: "twitter",
    "x.com": "twitter",
    messenger: "facebook",
    fb: "facebook",
    vkontakte: "vk",
    "ok.ru": "ok",
    odnoklassniki: "ok",
    wa: "whatsapp",
    tg: "telegram",
    csv: "generic",
    json: "generic"
  };

  var RU_MONTHS = [
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря"
  ];

  // JSONP-like local <script> callbacks (works over file:// without any server!)
  window.__CHATBK_MANIFEST__ = function (data) {
    state.manifest = data;
    state.chatsById = {};
    state.platforms = {};
    var k;
    for (k in BUILTIN_PLATFORMS) {
      if (Object.prototype.hasOwnProperty.call(BUILTIN_PLATFORMS, k)) {
        state.platforms[k] = BUILTIN_PLATFORMS[k];
      }
    }
    var mPlats = (data && data.platforms) || {};
    for (k in mPlats) {
      if (Object.prototype.hasOwnProperty.call(mPlats, k)) {
        state.platforms[normPlatformSlug(k)] = mPlats[k];
      }
    }
    (data.chats || []).forEach(function (c) { state.chatsById[c.target_id] = c; });
  };

  window.__CHATBK_CHUNK__ = function (targetId, chunkIdx, messages) {
    var key = targetId + "#" + chunkIdx;
    state.chunkCache[key] = messages || [];
    var waiters = state.chunkWaiters[key] || [];
    delete state.chunkWaiters[key];
    waiters.forEach(function (fn) { fn(state.chunkCache[key]); });
  };

  window.__CHATBK_SEARCH_CHUNK__ = function (idx, rows) {
    state.searchChunks[idx] = rows || [];
    var waiters = state.searchWaiters[idx] || [];
    delete state.searchWaiters[idx];
    waiters.forEach(function (fn) { fn(state.searchChunks[idx]); });
  };

  function normRu(s) {
    return String(s || "").toLowerCase().replace(/ё/g, "е");
  }

  function escapeHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function hashName(name) {
    var h = 0;
    var str = String(name || "?");
    for (var i = 0; i < str.length; i++) { h = ((h << 5) - h + str.charCodeAt(i)) | 0; }
    return Math.abs(h);
  }

  function authorToneClass(name) {
    return "author-tone-" + (hashName(name) % 6);
  }

  function initials(title) {
    var parts = String(title || "?")
      .trim()
      .split(/\s+/)
      .map(function (p) { return p.replace(/^[^0-9A-Za-zА-Яа-яЁё]+/, ""); })
      .filter(Boolean);
    if (!parts.length) return "?";
    if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
    return (parts[0][0] + parts[1][0]).toUpperCase();
  }

  function formatCountRu(n) {
    var num = Number(n || 0);
    try { return num.toLocaleString("ru-RU"); } catch (e) { return String(num); }
  }

  function pluralRu(n, one, few, many) {
    var abs = Math.abs(Number(n || 0)) % 100;
    var rem = abs % 10;
    if (abs > 10 && abs < 20) return many;
    if (rem === 1) return one;
    if (rem >= 2 && rem <= 4) return few;
    return many;
  }

  function formatDateRu(ts) {
    var d = new Date(ts * 1000);
    return d.getDate() + " " + RU_MONTHS[d.getMonth()] + " " + d.getFullYear();
  }

  function formatIsoDateRu(isoStr) {
    if (!isoStr) return "";
    var ms = Date.parse(isoStr);
    if (isNaN(ms)) return "";
    var d = new Date(ms);
    return d.getDate() + " " + RU_MONTHS[d.getMonth()] + " " + d.getFullYear();
  }

  function formatTimeLocal(ts) {
    var d = new Date(ts * 1000);
    try {
      return d.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit", hour12: false });
    } catch (e) {
      return String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
    }
  }

  function formatFullDateTimeLocal(ts) {
    return formatDateRu(ts) + ", " + formatTimeLocal(ts);
  }

  function dayKey(ts) {
    var d = new Date(ts * 1000);
    return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0");
  }

  function parseLocalDateBoundary(ymdStr, endOfDay) {
    if (!ymdStr) return null;
    var parts = String(ymdStr).split("-");
    if (parts.length !== 3) return null;
    var y = parseInt(parts[0], 10);
    var mo = parseInt(parts[1], 10) - 1;
    var da = parseInt(parts[2], 10);
    if (isNaN(y) || isNaN(mo) || isNaN(da)) return null;
    var dt = endOfDay ? new Date(y, mo, da, 23, 59, 59, 999) : new Date(y, mo, da, 0, 0, 0, 0);
    return Math.floor(dt.getTime() / 1000);
  }

  function normPlatformSlug(raw) {
    var s = String(raw || "").trim().toLowerCase();
    if (!s) return "";
    return PLATFORM_ALIASES[s] || s;
  }

  function isSafeHexColor(val) {
    return typeof val === "string" && /^#[0-9a-fA-F]{3,8}$/.test(val.trim());
  }

  function getPlatformMeta(rawSlug) {
    var slug = normPlatformSlug(rawSlug);
    if (!slug) return { slug: "", label: "", short: "", isBuiltin: false };
    var fromState = state.platforms[slug];
    var isBuiltin = !!BUILTIN_PLATFORMS[slug];
    if (fromState) {
      return {
        slug: slug,
        label: fromState.label || slug,
        short: fromState.short || fromState.label || slug,
        color_light: fromState.color_light || "",
        color_dark: fromState.color_dark || "",
        isBuiltin: isBuiltin
      };
    }
    var clean = slug.indexOf("custom:") === 0 ? slug.slice(7) : slug;
    clean = clean.replace(/[_-]+/g, " ").trim() || "Источник";
    var titled = clean.charAt(0).toUpperCase() + clean.slice(1);
    return {
      slug: slug,
      label: titled,
      short: titled.slice(0, 4),
      color_light: "",
      color_dark: "",
      isBuiltin: false
    };
  }

  function isSelfAuthorName(author) {
    var low = String(author || "").trim().toLowerCase();
    return low === "я" || low === "вы" || low === "you" || low === "me" || low === "self" || low === "saved messages";
  }

  function normalizeChatIdentity(raw) {
    var text = String(raw || "").trim();
    if (!text) return "";
    text = text.replace(/^(?:чат\s+whatsapp\s+с\s+|чат\s+whatsapp\s*[-–—:]?\s*|whatsapp\s+chat\s+with\s+|whatsapp\s+chat\s*[-–—:]?\s*|переписка\s+с\s+|чат\s+с\s+)/i, "").trim();
    text = text.replace(/\s*\((?:whatsapp|telegram|vk|вк|вконтакте|discord|instagram|facebook|messenger|viber|signal|twitter|x|slack|ok|tg|wa|dc|ig|fb)\)\s*$/i, "").trim();
    text = text.toLowerCase().replace(/ё/g, "е").replace(/_/g, " ");
    text = text.replace(/[^0-9a-zа-я\s]+/gi, " ");
    return text.replace(/\s+/g, " ").trim();
  }

  function authorMatchesTitle(authorNorm, titleNorm) {
    if (!authorNorm || !titleNorm) return false;
    if (authorNorm === titleNorm) return true;
    if (authorNorm.length >= 2 && ((" " + titleNorm + " ").indexOf(" " + authorNorm + " ") !== -1 || (" " + authorNorm + " ").indexOf(" " + titleNorm + " ") !== -1)) {
      return true;
    }
    if (authorNorm.length >= 3 && titleNorm.length >= 3) {
      return titleNorm.indexOf(authorNorm) !== -1 || authorNorm.indexOf(titleNorm) !== -1;
    }
    return false;
  }

  function resolveInferredMeAuthor(chat) {
    if (!chat) return null;
    if (chat.inferred_me_author) return chat.inferred_me_author;
    var authors = (chat.authors || []).filter(function (a) { return String(a || "").trim().length > 0; });
    for (var i = 0; i < authors.length; i++) {
      if (isSelfAuthorName(authors[i])) return authors[i];
    }
    if (authors.length !== 2) return null;
    var titleNorm = normalizeChatIdentity(chat.title);
    if (!titleNorm) return null;
    var matches = authors.filter(function (a) { return authorMatchesTitle(normalizeChatIdentity(a), titleNorm); });
    if (matches.length === 1) {
      return authors[0] === matches[0] ? authors[1] : authors[0];
    }
    return null;
  }

  function isMessageMine(m) {
    var override = state.meAuthorByChat[state.activeChatId];
    if (override === "__none__") return false;
    if (override && override !== "__auto__") return String(m.author || "") === override;
    var extra = m.extra || {};
    if (extra.is_from_me === true || extra.from_me === true || extra.outgoing === true || extra.is_outgoing === true || extra.out === 1 || extra.out === true) {
      return true;
    }
    if (extra.is_from_me === false || extra.from_me === false || extra.outgoing === false || extra.is_outgoing === false || extra.out === 0) {
      return false;
    }
    var role = String(extra.sender_role || extra.direction || "").trim().toLowerCase();
    if (role === "me" || role === "self" || role === "outgoing" || role === "owner" || role === "out") return true;
    if (role === "other" || role === "incoming" || role === "peer" || role === "in") return false;
    if (m.mine === true) return true;
    if (isSelfAuthorName(m.author)) return true;
    var activeChat = state.chatsById[state.activeChatId];
    var inferred = resolveInferredMeAuthor(activeChat);
    if (inferred && String(m.author || "").trim() === inferred) return true;
    return false;
  }

  function loadScript(src, onErr) {
    var s = document.createElement("script");
    s.src = src;
    s.async = true;
    s.onload = function () { if (s.parentNode) s.parentNode.removeChild(s); };
    s.onerror = function () {
      if (s.parentNode) s.parentNode.removeChild(s);
      if (onErr) onErr();
    };
    document.head.appendChild(s);
  }

  function loadChatChunk(targetId, chunkIdx, cb) {
    var chat = state.chatsById[targetId];
    if (!chat || chunkIdx < 0 || chunkIdx >= chat.chunk_count) { cb([]); return; }
    var key = targetId + "#" + chunkIdx;
    if (state.chunkCache[key]) { cb(state.chunkCache[key]); return; }
    if (!state.chunkWaiters[key]) {
      state.chunkWaiters[key] = [cb];
      loadScript("data/chat_" + chat.safe_id + "_c" + chunkIdx + ".js", function () {
        window.__CHATBK_CHUNK__(targetId, chunkIdx, []);
      });
    } else {
      state.chunkWaiters[key].push(cb);
    }
  }

  function ensureSearchLoaded(cb) {
    if (state.searchLoadedAll) { cb(); return; }
    var total = (state.manifest && state.manifest.search_chunks) || 0;
    if (total === 0) { state.searchLoadedAll = true; cb(); return; }
    var remaining = total;
    for (var i = 0; i < total; i++) {
      (function (idx) {
        if (state.searchChunks[idx]) {
          remaining--;
          if (remaining === 0) { state.searchLoadedAll = true; cb(); }
          return;
        }
        if (!state.searchWaiters[idx]) {
          state.searchWaiters[idx] = [function () {
            remaining--;
            if (remaining === 0) { state.searchLoadedAll = true; cb(); }
          }];
          loadScript("data/search_" + idx + ".js", function () {
            window.__CHATBK_SEARCH_CHUNK__(idx, []);
          });
        } else {
          state.searchWaiters[idx].push(function () {
            remaining--;
            if (remaining === 0) { state.searchLoadedAll = true; cb(); }
          });
        }
      })(i);
    }
  }

  function singleSourceBadgeHtml(rawSource) {
    var slug = normPlatformSlug(rawSource);
    if (!slug) return "";
    var meta = getPlatformMeta(slug);
    var cls = "source-mark ";
    var styleAttr = "";
    if (meta.isBuiltin) {
      cls += "source-plat-" + slug;
    } else if (isSafeHexColor(meta.color_light)) {
      cls += "source-plat-custom-color";
      var darkHex = isSafeHexColor(meta.color_dark) ? meta.color_dark : meta.color_light;
      styleAttr = ' style="--plat-light:' + meta.color_light + ";--plat-dark:" + darkHex + '"';
    } else {
      cls += "source-plat-custom-" + (hashName(slug) % 6);
    }
    return '<span class="' + cls + '" data-source="' + escapeHtml(slug) + '"' + styleAttr + ">" + escapeHtml(meta.label) + "</span>";
  }

  function sourceBadgesHtml(sources) {
    if (!sources || !sources.length) return "";
    var unique = [];
    var seen = {};
    for (var i = 0; i < sources.length; i++) {
      var s = normPlatformSlug(sources[i]);
      if (s && !seen[s]) {
        seen[s] = true;
        unique.push(s);
      }
    }
    if (!unique.length) return "";
    if (unique.length === 1) {
      return singleSourceBadgeHtml(unique[0]);
    }
    var allLabels = unique.map(function (s) { return getPlatformMeta(s).label; }).join(" + ");
    var shown = unique.slice(0, 2).map(singleSourceBadgeHtml).join('<span class="source-sep">+</span>');
    var extraCount = unique.length > 2 ? '<span class="source-sep">+' + (unique.length - 2) + "</span>" : "";
    return '<span class="source-mark" data-sources="' + escapeHtml(unique.join(",")) + '" title="' + escapeHtml(allLabels) + '">' + shown + extraCount + "</span>";
  }

  function renderRichText(text, entities) {
    if (!text) return "";
    if (!entities || !entities.length) return escapeHtml(text);
    var chars = Array.from(text);
    var sorted = entities.slice().sort(function (a, b) { return a.offset - b.offset; });
    var html = "";
    var cursor = 0;
    for (var i = 0; i < sorted.length; i++) {
      var e = sorted[i];
      var start = Math.max(cursor, e.offset || 0);
      var end = Math.min(chars.length, (e.offset || 0) + (e.length || 0));
      if (end <= start) continue;
      if (start > cursor) html += escapeHtml(chars.slice(cursor, start).join(""));
      var rawSeg = chars.slice(start, end).join("");
      var seg = escapeHtml(rawSeg);
      var t = e.type;
      var extra = e.extra || {};
      if (t === "bold") html += "<strong>" + seg + "</strong>";
      else if (t === "italic") html += "<em>" + seg + "</em>";
      else if (t === "underline") html += "<u>" + seg + "</u>";
      else if (t === "strikethrough") html += "<s>" + seg + "</s>";
      else if (t === "code") html += "<code>" + seg + "</code>";
      else if (t === "pre") html += "<pre><code>" + seg + "</code></pre>";
      else if (t === "blockquote") html += "<blockquote>" + seg + "</blockquote>";
      else if (t === "spoiler") html += '<span class="spoiler" title="Нажмите, чтобы показать">' + seg + "</span>";
      else if (t === "link" || t === "text_link") {
        var href = extra.href || rawSeg;
        if (/^https?:\/\//i.test(href)) {
          html += '<a href="' + escapeHtml(href) + '" target="_blank" rel="noopener noreferrer">' + seg + "</a>";
        } else {
          html += seg;
        }
      } else {
        html += seg;
      }
      cursor = end;
    }
    if (cursor < chars.length) html += escapeHtml(chars.slice(cursor).join(""));
    return html;
  }

  function renderMediaHtml(mediaList) {
    if (!mediaList || !mediaList.length) return "";
    var out = '<div class="media-stack">';
    for (var i = 0; i < mediaList.length; i++) {
      var m = mediaList[i];
      if (m.missing || !m.stored_relpath) {
        var reason = m.missing_reason || "медиа не экспортировано";
        var fn = m.filename ? " (" + m.filename + ")" : "";
        out += '<div class="missing-badge">' +
          '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
            '<line x1="2" x2="22" y1="2" y2="22"/><path d="M10.41 10.41a2 2 0 1 1-2.83-2.83"/><line x1="13.5" x2="6" y1="13.5" y2="21"/><path d="M18 12l3 3"/><path d="M3.59 3.59A1.99 1.99 0 0 0 3 5v14a2 2 0 0 0 2 2h14c.55 0 1.052-.22 1.41-.59"/><path d="M21 15V5a2 2 0 0 0-2-2H9"/>' +
          '</svg>' +
          '<span>Медиа не экспортировано: ' + escapeHtml(reason + fn) + "</span></div>";
        continue;
      }
      var src = "media/" + m.stored_relpath;
      var fname = m.filename || m.stored_relpath.split("/").pop();
      if (m.kind === "photo") {
        out += '<div class="media-photo-frame"><img class="media-photo" loading="lazy" src="' + escapeHtml(src) + '" alt="' + escapeHtml(fname) + '" data-lightbox="' + escapeHtml(src) + '"></div>';
      } else if (m.kind === "sticker") {
        out += '<img class="media-sticker" loading="lazy" src="' + escapeHtml(src) + '" alt="Стикер">';
      } else if (m.kind === "round_video") {
        out += '<video class="media-round" controls preload="none" playsinline src="' + escapeHtml(src) + '"></video>';
      } else if (m.kind === "video") {
        out += '<video class="media-video" controls preload="none" src="' + escapeHtml(src) + '"></video>';
      } else if (m.kind === "voice" || m.kind === "audio") {
        var vLabel = m.kind === "voice" ? "Голосовое сообщение" : escapeHtml(fname);
        out += '<div class="voice-card"><span class="voice-label">' +
          '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
            '<path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" x2="12" y1="19" y2="22"/>' +
          '</svg>' + vLabel + '</span><audio controls preload="none" src="' + escapeHtml(src) + '"></audio></div>';
      } else {
        out += '<a class="doc-card" href="' + escapeHtml(src) + '" download="' + escapeHtml(fname) + '">' +
          '<span class="doc-icon" aria-hidden="true"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">' +
            '<path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z"/><path d="M14 2v4a2 2 0 0 0 2 2h4"/><path d="M10 9H8"/><path d="M16 13H8"/><path d="M16 17H8"/>' +
          '</svg></span>' +
          '<span><span>' + escapeHtml(fname) + '</span><span class="doc-sub">Открыть или сохранить</span></span></a>';
      }
    }
    out += "</div>";
    return out;
  }

  function renderExtraHtml(msg) {
    var extra = msg.extra || {};
    var out = "";
    if (msg.type === "poll" && extra.poll) {
      var poll = extra.poll;
      var opts = poll.options || poll.answers || [];
      var sumVotes = opts.reduce(function (acc, o) {
        var v = o.voters != null ? o.voters : (o.votes || 0);
        return acc + v;
      }, 0);
      var totalVotes = poll.total_voters != null ? poll.total_voters : sumVotes;
      var maxVotes = opts.reduce(function (acc, o) {
        var v = o.voters != null ? o.voters : (o.votes || 0);
        return Math.max(acc, v);
      }, 1);
      out += '<div class="card-box">' +
        '<div class="poll-kicker">Опрос' + (totalVotes > 0 ? " · " + formatCountRu(totalVotes) + " " + pluralRu(totalVotes, "голос", "голоса", "голосов") : "") + "</div>" +
        '<div class="poll-question">' + escapeHtml(poll.question || "Опрос") + "</div>";
      opts.forEach(function (o) {
        var v = o.voters != null ? o.voters : (o.votes || 0);
        var pct = totalVotes > 0 ? Math.round((v / totalVotes) * 100) : Math.round((v / maxVotes) * 100);
        out += '<div class="poll-opt"><div class="poll-opt-row"><span>' + escapeHtml(o.text || "") + '</span><span class="poll-opt-votes">' + v + " (" + pct + '%)</span></div>' +
          '<div class="poll-bar-bg"><div class="poll-bar-fill" style="width:' + pct + '%"></div></div></div>';
      });
      out += "</div>";
    }
    if (msg.type === "location" && extra.location) {
      var loc = extra.location;
      var coords = (loc.latitude != null && loc.longitude != null) ? (loc.latitude + ", " + loc.longitude) : "Геопозиция";
      out += '<div class="card-box"><span class="card-inline">' +
        '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
          '<path d="M20 10c0 6-8 12-8 12s-8-6-8-12a8 8 0 0 1 16 0Z"/><circle cx="12" cy="10" r="3"/>' +
        '</svg><span>Геолокация: ' + escapeHtml(coords) + "</span></span></div>";
    }
    if (msg.type === "contact" && extra.contact) {
      var c = extra.contact;
      var cname = c.name || ((c.first_name || "") + " " + (c.last_name || "")).trim() || "Контакт";
      out += '<div class="card-box"><span class="card-inline">' +
        '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
          '<path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>' +
        '</svg><span>Контакт: ' + escapeHtml(cname) + (c.phone_number ? " (" + escapeHtml(c.phone_number) + ")" : "") + "</span></span></div>";
    }
    return out;
  }

  function renderPlatformFilter() {
    var box = document.getElementById("platformFilter");
    if (!box) return;
    var chats = (state.manifest && state.manifest.chats) || [];
    if (chats.length <= 1) {
      box.hidden = true;
      box.innerHTML = "";
      return;
    }
    var seen = {};
    var order = [];
    var hasMerged = false;
    for (var i = 0; i < chats.length; i++) {
      var srcs = chats[i].sources || [];
      if (srcs.length > 1) hasMerged = true;
      for (var j = 0; j < srcs.length; j++) {
        var slug = normPlatformSlug(srcs[j]);
        if (slug && !seen[slug]) {
          seen[slug] = true;
          order.push(slug);
        }
      }
    }
    if (order.length <= 1 && !hasMerged) {
      box.hidden = true;
      box.innerHTML = "";
      return;
    }
    var pills = [{ id: "all", label: "Все" }];
    for (var k = 0; k < order.length; k++) {
      var meta = getPlatformMeta(order[k]);
      pills.push({ id: order[k], label: meta.short || meta.label });
    }
    if (hasMerged) {
      pills.push({ id: "merged", label: "Склеенные" });
    }
    box.innerHTML = pills.map(function (p) {
      var active = state.activePlatformFilter === p.id ? " active" : "";
      return '<button type="button" class="pf-pill' + active + '" data-pf="' + escapeHtml(p.id) + '">' + escapeHtml(p.label) + "</button>";
    }).join("");
    box.hidden = false;
  }

  function renderChatList(filterText) {
    var listEl = document.getElementById("chatList");
    var q = normRu(filterText || "").trim();
    var pf = state.activePlatformFilter || "all";
    var chats = (state.manifest && state.manifest.chats) || [];
    if (!chats.length) {
      listEl.innerHTML = '<div class="empty-state">Архив пуст</div>';
      return;
    }
    var html = "";
    for (var i = 0; i < chats.length; i++) {
      var c = chats[i];
      if (q && normRu(c.title).indexOf(q) === -1) continue;
      if (pf !== "all") {
        var cSrcs = (c.sources || []).map(normPlatformSlug);
        if (pf === "merged") {
          if (cSrcs.length <= 1) continue;
        } else if (cSrcs.indexOf(pf) === -1) {
          continue;
        }
      }
      var active = c.target_id === state.activeChatId ? " active" : "";
      var tone = i % 4;
      html += '<div class="chat-item' + active + '" data-tid="' + escapeHtml(c.target_id) + '">' +
        '<div class="avatar avatar-tone-' + tone + '">' + escapeHtml(initials(c.title)) + "</div>" +
        '<div class="chat-meta">' +
          '<div class="chat-row1"><span class="chat-name">' + escapeHtml(c.title) + '</span><span class="chat-count">' + formatCountRu(c.message_count) + "</span></div>" +
          '<div class="chat-row2">' + sourceBadgesHtml(c.sources) + '<span class="chat-preview">' + escapeHtml(c.last_preview || "") + "</span></div>" +
        "</div></div>";
    }
    listEl.innerHTML = html || '<div class="empty-state">Ничего не найдено</div>';
  }

  function populateMeAuthorSelect(chat) {
    var sel = document.getElementById("meAuthorSelect");
    if (!sel) return;
    var authors = (chat && chat.authors) || [];
    if (authors.length < 2) {
      sel.hidden = true;
      sel.innerHTML = "";
      return;
    }
    var curVal = state.meAuthorByChat[chat.target_id] || "__auto__";
    var inferred = resolveInferredMeAuthor(chat);
    var autoLabel = inferred ? ("Авто (Я: " + inferred + ")") : "Я: авто";
    var opts = '<option value="__auto__">' + escapeHtml(autoLabel) + '</option><option value="__none__">Все слева</option>';
    for (var i = 0; i < authors.length; i++) {
      opts += '<option value="' + escapeHtml(authors[i]) + '">Я: ' + escapeHtml(authors[i]) + "</option>";
    }
    sel.innerHTML = opts;
    sel.value = curVal;
    sel.hidden = false;
  }

  function renderTimeline() {
    var tl = document.getElementById("timeline");
    var chat = state.chatsById[state.activeChatId];
    if (!chat) return;
    if (chat.chunk_count === 0) {
      tl.innerHTML = '<div class="empty-state">В этом чате пока нет сообщений.</div>';
      return;
    }

    var multiSrc = (chat.sources || []).length > 1;
    var minLoaded = state.loadedWindow[0];
    var maxLoaded = state.loadedWindow[state.loadedWindow.length - 1];
    var parts = ['<div class="timeline-inner">'];

    if (minLoaded > 0) {
      parts.push('<div class="chunk-bar"><button type="button" class="btn" id="btnLoadPrev">↑ Загрузить более ранние сообщения (часть ' + minLoaded + " из " + chat.chunk_count + ")</button></div>");
    }

    var lastDay = "";
    for (var wi = 0; wi < state.loadedWindow.length; wi++) {
      var cIdx = state.loadedWindow[wi];
      var msgs = state.chunkCache[chat.target_id + "#" + cIdx] || [];
      for (var mi = 0; mi < msgs.length; mi++) {
        var m = msgs[mi];
        var dk = dayKey(m.ts);
        if (dk !== lastDay) {
          lastDay = dk;
          parts.push('<div class="date-pill">' + escapeHtml(formatDateRu(m.ts)) + "</div>");
        }
        if (m.type === "system") {
          parts.push('<div class="msg-wrap system-wrap" data-msg-id="' + m.id + '"><div class="system-pill">' + escapeHtml(m.text || "Системное событие") + "</div></div>");
          continue;
        }
        var hl = state.highlightMsgId === m.id ? " highlight" : "";
        var mine = isMessageMine(m);
        var wrapCls = mine ? "msg-wrap mine" : "msg-wrap";
        var srcBadge = multiSrc ? singleSourceBadgeHtml(m.source) : "";
        var edited = m.edited ? '<span class="edited-tag">изменено</span>' : "";
        var replyHtml = "";
        if (m.reply_preview) {
          var rChunk = m.reply_preview.chunk != null ? String(m.reply_preview.chunk) : "";
          replyHtml = '<div class="reply-box" data-jump-msg="' + escapeHtml(m.reply_preview.id) + '" data-jump-chunk="' + escapeHtml(rChunk) + '">' +
            '<div class="reply-author">' + escapeHtml(m.reply_preview.author || "Ответ") + "</div>" +
            '<div class="reply-text">' + escapeHtml(m.reply_preview.text || "") + "</div></div>";
        }
        var fwdHtml = m.forwarded_from
          ? '<div class="fwd-label">↪ Переслано от <strong>' + escapeHtml(m.forwarded_from) + "</strong></div>"
          : "";
        var bodyHtml = "";
        if (m.type === "deleted") {
          bodyHtml = '<div class="deleted-text">' + escapeHtml(m.text || "Сообщение удалено") + "</div>";
        } else if (m.text) {
          bodyHtml = '<div class="msg-text">' + renderRichText(m.text, m.entities) + "</div>";
        }
        var reactHtml = "";
        if (m.reactions && m.reactions.length) {
          reactHtml = '<div class="reactions">' + m.reactions.map(function (r) {
            return '<span class="react-chip">' + escapeHtml(r.emoji) + " " + (r.count || 1) + "</span>";
          }).join("") + "</div>";
        }
        var fullTip = formatFullDateTimeLocal(m.ts);
        parts.push(
          '<div class="' + wrapCls + '" data-msg-id="' + m.id + '">' +
            '<div class="bubble' + hl + '">' +
              '<div class="bubble-head">' +
                '<span class="author-name ' + authorToneClass(m.author) + '">' + escapeHtml(m.author || "Участник") + "</span>" +
                '<span class="msg-time" title="' + escapeHtml(fullTip) + '">' + escapeHtml(formatTimeLocal(m.ts)) + "</span>" +
                edited +
                srcBadge +
              "</div>" +
              replyHtml + fwdHtml + bodyHtml + renderMediaHtml(m.media) + renderExtraHtml(m) + reactHtml +
            "</div>" +
          "</div>"
        );
      }
    }

    if (maxLoaded < chat.chunk_count - 1) {
      parts.push('<div class="chunk-bar"><button type="button" class="btn" id="btnLoadNext">↓ Загрузить более поздние сообщения</button></div>');
    }

    parts.push("</div>");
    tl.innerHTML = parts.join("");

    var btnPrev = document.getElementById("btnLoadPrev");
    if (btnPrev) btnPrev.onclick = function () { expandChunk(minLoaded - 1, true); };
    var btnNext = document.getElementById("btnLoadNext");
    if (btnNext) btnNext.onclick = function () { expandChunk(maxLoaded + 1, false); };
  }

  function expandChunk(newIdx, prepend) {
    if (state.expanding) return;
    var tid = state.activeChatId;
    var tl = document.getElementById("timeline");
    var prevScrollH = tl.scrollHeight;
    state.expanding = true;
    loadChatChunk(tid, newIdx, function () {
      state.expanding = false;
      if (state.activeChatId !== tid) return;
      if (state.loadedWindow.indexOf(newIdx) === -1) {
        if (prepend) {
          state.loadedWindow.unshift(newIdx);
          if (state.loadedWindow.length > 4) state.loadedWindow.pop();
        } else {
          state.loadedWindow.push(newIdx);
          if (state.loadedWindow.length > 4) state.loadedWindow.shift();
        }
      }
      renderTimeline();
      if (prepend) tl.scrollTop = Math.max(0, tl.scrollHeight - prevScrollH);
    });
  }

  function openChat(targetId, chunkIdx, focusMsgId) {
    var chat = state.chatsById[targetId];
    if (!chat) return;
    state.activeChatId = targetId;
    state.highlightMsgId = focusMsgId || null;
    renderChatList(document.getElementById("chatFilter").value);
    populateMeAuthorSelect(chat);
    populateSearchAuthors();

    document.getElementById("chatTitle").innerHTML = escapeHtml(chat.title);
    document.getElementById("chatSub").innerHTML =
      escapeHtml(formatCountRu(chat.message_count) + " " + pluralRu(chat.message_count, "сообщение", "сообщения", "сообщений")) +
      (chat.sources && chat.sources.length ? " · " + sourceBadgesHtml(chat.sources) : "");

    if (chat.chunk_count === 0) {
      state.loadedWindow = [];
      renderTimeline();
      return;
    }

    var targetChunk = (chunkIdx != null && chunkIdx >= 0 && chunkIdx < chat.chunk_count) ? chunkIdx : (chat.chunk_count - 1);
    document.getElementById("timeline").innerHTML = '<div class="empty-state">Загрузка сообщений...</div>';

    loadChatChunk(targetId, targetChunk, function () {
      if (state.activeChatId !== targetId) return;
      state.loadedWindow = [targetChunk];
      renderTimeline();
      var tl = document.getElementById("timeline");
      if (focusMsgId != null) {
        var el = tl.querySelector('[data-msg-id="' + focusMsgId + '"]');
        if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
      } else if (targetChunk === chat.chunk_count - 1) {
        tl.scrollTop = tl.scrollHeight;
      } else {
        tl.scrollTop = 0;
      }
    });
  }

  function populateSearchAuthors() {
    var sel = document.getElementById("searchAuthor");
    var scope = document.getElementById("searchScope").value;
    var prev = sel.value;
    var set = {};
    var chats = (scope === "current" && state.activeChatId && state.chatsById[state.activeChatId])
      ? [state.chatsById[state.activeChatId]]
      : ((state.manifest && state.manifest.chats) || []);
    chats.forEach(function (c) { (c.authors || []).forEach(function (a) { set[a] = true; }); });
    var names = Object.keys(set).sort();
    sel.innerHTML = '<option value="">Любой автор</option>' + names.map(function (n) {
      return '<option value="' + escapeHtml(n) + '">' + escapeHtml(n) + "</option>";
    }).join("");
    if (set[prev]) sel.value = prev;
  }

  function highlightSnippet(text, terms) {
    if (!terms.length) return escapeHtml(text);
    var shadow = normRu(text);
    var ranges = [];
    terms.forEach(function (term) {
      if (!term) return;
      var pos = 0;
      while (true) {
        var idx = shadow.indexOf(term, pos);
        if (idx === -1) break;
        ranges.push([idx, idx + term.length]);
        pos = idx + term.length;
      }
    });
    if (!ranges.length) return escapeHtml(text);
    ranges.sort(function (a, b) { return a[0] - b[0]; });
    var merged = [ranges[0]];
    for (var i = 1; i < ranges.length; i++) {
      var last = merged[merged.length - 1];
      if (ranges[i][0] <= last[1]) last[1] = Math.max(last[1], ranges[i][1]);
      else merged.push(ranges[i]);
    }
    var out = "";
    var cur = 0;
    merged.forEach(function (r) {
      if (r[0] > cur) out += escapeHtml(text.slice(cur, r[0]));
      out += "<mark>" + escapeHtml(text.slice(r[0], r[1])) + "</mark>";
      cur = r[1];
    });
    if (cur < text.length) out += escapeHtml(text.slice(cur));
    return out;
  }

  function matchesTypeFilter(row, ft) {
    if (!ft || ft === "all") return true;
    var msgType = row[7];
    var kinds = row[8] || [];
    var hasLink = row[9];
    if (ft === "link") return !!hasLink;
    if (ft === "file") return kinds.indexOf("document") !== -1 || kinds.indexOf("audio") !== -1 || kinds.indexOf("other") !== -1;
    if (ft === "sticker") return msgType === "sticker" || kinds.indexOf("sticker") !== -1;
    return kinds.indexOf(ft) !== -1 || msgType === ft;
  }

  function runSearch() {
    var statusEl = document.getElementById("searchStatus");
    var resultsEl = document.getElementById("searchResults");
    statusEl.textContent = "Загрузка поискового индекса...";

    ensureSearchLoaded(function () {
      var rawQ = document.getElementById("searchQuery").value.trim();
      var normQ = normRu(rawQ);
      var terms = normQ ? normQ.split(/\s+/).filter(Boolean) : [];
      var scope = document.getElementById("searchScope").value;
      var authorVal = normRu(document.getElementById("searchAuthor").value.trim());
      var dfStr = document.getElementById("searchDateFrom").value;
      var dtStr = document.getElementById("searchDateTo").value;
      var tsFrom = parseLocalDateBoundary(dfStr, false);
      var tsTo = parseLocalDateBoundary(dtStr, true);
      var ft = state.searchType;

      var matches = [];
      var totalChunks = (state.manifest && state.manifest.search_chunks) || 0;
      for (var ci = 0; ci < totalChunks; ci++) {
        var rows = state.searchChunks[ci] || [];
        for (var ri = 0; ri < rows.length; ri++) {
          var row = rows[ri];
          if (scope === "current" && state.activeChatId && row[0] !== state.activeChatId) continue;
          if (authorVal && row[6] !== authorVal) continue;
          if (tsFrom != null && row[3] < tsFrom) continue;
          if (tsTo != null && row[3] > tsTo) continue;
          if (!matchesTypeFilter(row, ft)) continue;
          if (terms.length) {
            var ok = true;
            for (var ti = 0; ti < terms.length; ti++) {
              if (row[5].indexOf(terms[ti]) === -1 && row[6].indexOf(terms[ti]) === -1) {
                ok = false; break;
              }
            }
            if (!ok) continue;
          }
          matches.push(row);
        }
      }

      matches.sort(function (a, b) { return b[3] - a[3]; });
      var shown = matches.slice(0, 120);
      statusEl.textContent = "Найдено сообщений: " + formatCountRu(matches.length) + (matches.length > shown.length ? " (показаны первые " + shown.length + ")" : "");

      if (!shown.length) {
        resultsEl.innerHTML = '<div class="empty-state">Ничего не найдено по вашему запросу.</div>';
        return;
      }

      resultsEl.innerHTML = shown.map(function (row) {
        var chat = state.chatsById[row[0]];
        var cTitle = chat ? chat.title : row[0];
        var snip = row[10] || "[" + row[7] + "]";
        return '<div class="search-item" data-tid="' + escapeHtml(row[0]) + '" data-chunk="' + row[1] + '" data-mid="' + row[2] + '">' +
          '<div class="search-item-meta"><strong>' + escapeHtml(row[4] || cTitle) + "</strong><span>" + escapeHtml(cTitle + " · " + formatDateRu(row[3])) + "</span></div>" +
          '<div class="search-item-snip">' + highlightSnippet(snip, terms) + "</div></div>";
      }).join("");
    });
  }

  function openStatsModal() {
    var chat = state.chatsById[state.activeChatId];
    if (!chat || !chat.stats) return;
    var st = chat.stats;
    document.getElementById("statsTitle").textContent = "Статистика — " + chat.title;
    var totalMedia = Object.keys(st.by_media_kind || {}).reduce(function (acc, k) { return acc + (st.by_media_kind[k] || 0); }, 0);
    var wordsHtml = (st.top_words && st.top_words.length)
      ? '<div class="word-cloud">' + st.top_words.map(function (w) {
          return '<span class="word-tag">' + escapeHtml(w.word) + " <b>" + w.count + "</b></span>";
        }).join("") + "</div>"
      : '<div class="topbar-sub">Недостаточно слов для облака</div>';

    var body = document.getElementById("statsBody");
    body.innerHTML =
      '<div class="topbar-sub">Период: ' + escapeHtml((st.first_date || "—") + " — " + (st.last_date || "—")) + "</div>" +
      '<div class="kpis">' +
        '<div class="kpi"><div class="kpi-val">' + formatCountRu(st.total_messages || 0) + '</div><div class="kpi-lbl">Сообщений</div></div>' +
        '<div class="kpi"><div class="kpi-val">' + formatCountRu((st.by_author || []).length) + '</div><div class="kpi-lbl">Участников</div></div>' +
        '<div class="kpi"><div class="kpi-val">' + formatCountRu(totalMedia) + '</div><div class="kpi-lbl">Медиафайлов</div></div>' +
        '<div class="kpi"><div class="kpi-val">' + formatCountRu((st.by_day || []).length) + '</div><div class="kpi-lbl">Активных дней</div></div>' +
      "</div>" +
      '<div class="chart-box"><h4>Сообщения по авторам</h4>' + ((st.svg && st.svg.authors) || "") + "</div>" +
      '<div class="chart-box"><h4>Активность по дням</h4>' + ((st.svg && st.svg.daily) || "") + "</div>" +
      '<div class="chart-box"><h4>Активность по часам (00–23)</h4>' + ((st.svg && st.svg.hourly) || "") + "</div>" +
      '<div class="chart-box"><h4>Частые слова</h4>' + wordsHtml + "</div>";

    document.getElementById("statsModal").classList.add("open");
  }

  function initEvents() {
    // Theme toggle (Porcelain light / Graphite dark)
    try {
      var savedTheme = localStorage.getItem("chatbk_portable_theme");
      if (savedTheme === "dark" || savedTheme === "light") {
        document.documentElement.setAttribute("data-theme", savedTheme);
      }
    } catch (e) {}

    document.getElementById("btnTheme").onclick = function () {
      var root = document.documentElement;
      var cur = root.getAttribute("data-theme");
      var next = cur === "dark" ? "light" : "dark";
      root.classList.add("no-theme-transition");
      root.setAttribute("data-theme", next);
      void root.offsetHeight;
      root.classList.remove("no-theme-transition");
      try { localStorage.setItem("chatbk_portable_theme", next); } catch (e) {}
    };

    document.getElementById("chatFilter").oninput = function (e) {
      renderChatList(e.target.value);
    };

    var pfEl = document.getElementById("platformFilter");
    if (pfEl) {
      pfEl.onclick = function (e) {
        var btn = e.target.closest(".pf-pill");
        if (!btn) return;
        state.activePlatformFilter = btn.getAttribute("data-pf") || "all";
        renderPlatformFilter();
        renderChatList(document.getElementById("chatFilter").value);
      };
    }

    var meSel = document.getElementById("meAuthorSelect");
    if (meSel) {
      meSel.onchange = function (e) {
        if (state.activeChatId) {
          state.meAuthorByChat[state.activeChatId] = e.target.value;
          renderTimeline();
        }
      };
    }

    document.getElementById("chatList").onclick = function (e) {
      var item = e.target.closest(".chat-item");
      if (item) openChat(item.getAttribute("data-tid"), null, null);
    };

    document.getElementById("btnTop").onclick = function () {
      if (state.activeChatId) openChat(state.activeChatId, 0, null);
    };
    document.getElementById("btnBottom").onclick = function () {
      var chat = state.chatsById[state.activeChatId];
      if (chat) openChat(chat.target_id, Math.max(0, chat.chunk_count - 1), null);
    };

    document.getElementById("btnSearchToggle").onclick = function () {
      document.getElementById("searchDrawer").classList.toggle("open");
      if (document.getElementById("searchDrawer").classList.contains("open")) {
        document.getElementById("searchQuery").focus();
      }
    };
    document.getElementById("btnCloseSearch").onclick = function () {
      document.getElementById("searchDrawer").classList.remove("open");
    };
    document.getElementById("searchScope").onchange = populateSearchAuthors;
    document.getElementById("btnRunSearch").onclick = runSearch;
    document.getElementById("searchQuery").onkeydown = function (e) {
      if (e.key === "Enter") runSearch();
    };
    document.getElementById("searchTypePills").onclick = function (e) {
      var pill = e.target.closest(".pill");
      if (!pill) return;
      document.querySelectorAll("#searchTypePills .pill").forEach(function (p) { p.classList.remove("active"); });
      pill.classList.add("active");
      state.searchType = pill.getAttribute("data-type") || "all";
      runSearch();
    };
    document.getElementById("searchResults").onclick = function (e) {
      var item = e.target.closest(".search-item");
      if (!item) return;
      openChat(item.getAttribute("data-tid"), parseInt(item.getAttribute("data-chunk"), 10), parseInt(item.getAttribute("data-mid"), 10));
    };

    // Timeline auto-load on scroll near boundaries
    var tlEl = document.getElementById("timeline");
    tlEl.addEventListener("scroll", function () {
      var chat = state.chatsById[state.activeChatId];
      if (!chat || !state.loadedWindow.length || state.expanding) return;
      var minL = state.loadedWindow[0];
      var maxL = state.loadedWindow[state.loadedWindow.length - 1];
      if (tlEl.scrollTop < 60 && minL > 0) {
        expandChunk(minL - 1, true);
      } else if (tlEl.scrollHeight - tlEl.scrollTop - tlEl.clientHeight < 60 && maxL < chat.chunk_count - 1) {
        expandChunk(maxL + 1, false);
      }
    });

    // Timeline delegated interactions: lightbox, spoilers, reply jump
    document.getElementById("timeline").onclick = function (e) {
      var sp = e.target.closest(".spoiler");
      if (sp) { sp.classList.toggle("revealed"); return; }
      var img = e.target.closest("[data-lightbox]");
      if (img) {
        document.getElementById("lightboxImg").src = img.getAttribute("data-lightbox");
        document.getElementById("lightboxModal").classList.add("open");
        return;
      }
      var rep = e.target.closest("[data-jump-msg]");
      if (rep) {
        var rMsg = parseInt(rep.getAttribute("data-jump-msg"), 10);
        var rChunkAttr = rep.getAttribute("data-jump-chunk");
        var rChunk = rChunkAttr !== "" ? parseInt(rChunkAttr, 10) : null;
        if (!isNaN(rMsg)) openChat(state.activeChatId, rChunk, rMsg);
      }
    };

    document.getElementById("btnStats").onclick = openStatsModal;
    document.getElementById("btnCloseStats").onclick = function () {
      document.getElementById("statsModal").classList.remove("open");
    };
    document.getElementById("statsModal").onclick = function (e) {
      if (e.target === this) this.classList.remove("open");
    };
    document.getElementById("btnCloseLightbox").onclick = function (e) {
      e.stopPropagation();
      document.getElementById("lightboxModal").classList.remove("open");
    };
    document.getElementById("lightboxModal").onclick = function (e) {
      if (e.target === this || e.target.id === "lightboxImg") {
        this.classList.remove("open");
      }
    };
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") {
        document.getElementById("lightboxModal").classList.remove("open");
        document.getElementById("statsModal").classList.remove("open");
        document.getElementById("searchDrawer").classList.remove("open");
      }
    });
  }

  window.__CHATBK_BOOT__ = function () {
    initEvents();
    if (!state.manifest) {
      document.getElementById("chatSub").textContent = "Не удалось загрузить data/manifest.js";
      return;
    }
    var genDate = formatIsoDateRu(state.manifest.generated_at);
    var metaEl = document.getElementById("archiveMeta");
    if (metaEl) {
      metaEl.textContent = genDate
        ? ("Сохранено в Чат БК " + genDate + " · только для чтения")
        : "Сохранено в Чат БК · только для чтения";
    }
    var chatsList = (state.manifest && state.manifest.chats) || [];
    var wsEl = document.getElementById("workspace");
    var sbEl = document.getElementById("sidebar");
    if (chatsList.length <= 1) {
      if (wsEl) wsEl.classList.add("single-chat");
      if (sbEl) sbEl.hidden = true;
      var scopeEl = document.getElementById("searchScope");
      if (scopeEl) scopeEl.value = "current";
    } else {
      if (wsEl) wsEl.classList.remove("single-chat");
      if (sbEl) sbEl.hidden = false;
    }
    renderPlatformFilter();
    renderChatList("");
    populateSearchAuthors();
    if (chatsList.length > 0) {
      openChat(chatsList[0].target_id, null, null);
    } else {
      document.getElementById("chatSub").textContent = "Чатов в архиве нет";
    }
  };
})();
</script>
<script src="data/manifest.js"></script>
<script>window.__CHATBK_BOOT__();</script>
</body>
</html>
"""
