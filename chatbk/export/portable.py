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

    for chat in chats:
        target_id = str(chat["target_id"])
        safe_id = _safe_chat_id(target_id)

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

            compact_msg: dict[str, Any] = {
                "id": mid,
                "source": msg.get("source") or "",
                "ts": int(msg["timestamp_utc"]),
                "iso": msg.get("timestamp_iso") or "",
                "author": msg.get("author") or "",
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

        authors_raw = db.list_authors(target_id)
        authors_unique = list(
            dict.fromkeys(
                str(a.get("canonical_author") or a.get("author") or "")
                for a in authors_raw
                if (a.get("canonical_author") or a.get("author"))
            )
        )
        stats = compute_chat_stats(db, target_id)

        manifest_chats.append(
            {
                "target_id": target_id,
                "safe_id": safe_id,
                "title": chat.get("title") or target_id,
                "sources": list(chat.get("sources") or []),
                "chat_type": chat.get("chat_type") or "personal",
                "message_count": msg_count,
                "chunk_count": chunk_idx,
                "chunk_size": chunk_size,
                "last_timestamp_utc": chat.get("last_timestamp_utc"),
                "last_preview": chat.get("last_preview") or "",
                "authors": authors_unique,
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
<title>Чат БК — Офлайн-архив переписок</title>
<style>
:root {
  --bg: #f1f5f9;
  --surface: #ffffff;
  --surface-2: #f8fafc;
  --border: #e2e8f0;
  --text: #0f172a;
  --text-muted: #64748b;
  --accent: #2563eb;
  --accent-soft: #eff6ff;
  --bubble-bg: #ffffff;
  --bubble-border: #e2e8f0;
  --pill-bg: #e2e8f0;
  --wa: #16a34a;
  --tg: #0284c7;
  --merged: #7c3aed;
  --warn-bg: #fef3c7;
  --warn-text: #92400e;
  --shadow: 0 2px 10px rgba(15, 23, 42, 0.06);
}
[data-theme="dark"] {
  --bg: #0b1120;
  --surface: #111827;
  --surface-2: #1e293b;
  --border: #263244;
  --text: #f1f5f9;
  --text-muted: #94a3b8;
  --accent: #3b82f6;
  --accent-soft: #1e3a5f;
  --bubble-bg: #1e293b;
  --bubble-border: #334155;
  --pill-bg: #1e293b;
  --warn-bg: #451a03;
  --warn-text: #fde68a;
  --shadow: 0 4px 16px rgba(0, 0, 0, 0.35);
}
* { box-sizing: border-box; }
html, body {
  margin: 0; padding: 0; height: 100%; overflow: hidden;
  font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  background: var(--bg); color: var(--text);
}
.app { display: flex; height: 100vh; width: 100vw; overflow: hidden; }
.sidebar {
  width: 320px; min-width: 260px; max-width: 380px;
  background: var(--surface); border-right: 1px solid var(--border);
  display: flex; flex-direction: column;
}
.brand-box { padding: 14px 16px; border-bottom: 1px solid var(--border); }
.brand-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.brand-title { font-weight: 700; font-size: 17px; letter-spacing: -0.01em; }
.privacy-badge {
  margin-top: 8px; font-size: 11.5px; color: var(--wa);
  background: rgba(22, 163, 74, 0.1); border: 1px solid rgba(22, 163, 74, 0.25);
  border-radius: 999px; padding: 4px 10px; display: inline-flex; align-items: center; gap: 6px;
}
.sidebar-controls { padding: 10px 12px; border-bottom: 1px solid var(--border); display: flex; gap: 8px; }
.input {
  width: 100%; padding: 8px 10px; border-radius: 8px;
  border: 1px solid var(--border); background: var(--surface-2); color: var(--text);
  font-size: 13px; outline: none;
}
.input:focus { border-color: var(--accent); }
.btn {
  padding: 7px 11px; border-radius: 8px; border: 1px solid var(--border);
  background: var(--surface-2); color: var(--text); font-size: 12.5px;
  cursor: pointer; white-space: nowrap; font-weight: 500;
}
.btn:hover { border-color: var(--accent); color: var(--accent); }
.btn-primary { background: var(--accent); color: #fff; border-color: var(--accent); }
.btn-primary:hover { opacity: 0.92; color: #fff; }
.chat-list { flex: 1; overflow-y: auto; padding: 6px; }
.chat-item {
  display: flex; gap: 10px; padding: 10px; border-radius: 10px; cursor: pointer;
  align-items: center; transition: background 0.12s;
}
.chat-item:hover { background: var(--surface-2); }
.chat-item.active { background: var(--accent-soft); }
.avatar {
  width: 40px; height: 40px; border-radius: 50%; flex-shrink: 0;
  display: flex; align-items: center; justify-content: center;
  color: #fff; font-weight: 700; font-size: 14px;
}
.chat-meta { min-width: 0; flex: 1; }
.chat-row1 { display: flex; justify-content: space-between; align-items: center; gap: 6px; }
.chat-name { font-weight: 600; font-size: 13.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chat-count { font-size: 11px; color: var(--text-muted); flex-shrink: 0; }
.chat-row2 { display: flex; align-items: center; gap: 6px; margin-top: 3px; }
.chat-preview { font-size: 12px; color: var(--text-muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; }
.badge {
  font-size: 10px; font-weight: 700; padding: 1px 6px; border-radius: 999px; color: #fff;
  text-transform: uppercase; letter-spacing: 0.02em; flex-shrink: 0;
}
.badge-wa { background: var(--wa); }
.badge-tg { background: var(--tg); }
.badge-merged { background: var(--merged); }

.main { flex: 1; display: flex; flex-direction: column; min-width: 0; position: relative; }
.topbar {
  padding: 12px 18px; background: var(--surface); border-bottom: 1px solid var(--border);
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
}
.topbar-left { min-width: 0; }
.topbar-title { font-size: 16px; font-weight: 700; display: flex; align-items: center; gap: 8px; }
.topbar-sub { font-size: 12px; color: var(--text-muted); margin-top: 2px; }
.topbar-actions { display: flex; gap: 8px; flex-wrap: wrap; }

.timeline {
  flex: 1; overflow-y: auto; padding: 18px 24px 64px;
  display: flex; flex-direction: column; gap: 8px;
}
.chunk-bar {
  display: flex; justify-content: center; gap: 10px; margin: 6px 0;
}
.date-pill {
  align-self: center; background: var(--pill-bg); color: var(--text-muted);
  font-size: 12px; font-weight: 600; padding: 4px 12px; border-radius: 999px;
  margin: 10px 0 4px;
}
.msg-wrap { display: flex; flex-direction: column; align-items: flex-start; max-width: 78%; }
.msg-wrap.system-wrap { align-self: center; align-items: center; max-width: 85%; }
.system-pill {
  background: var(--pill-bg); color: var(--text-muted); font-size: 12px;
  padding: 5px 12px; border-radius: 10px; text-align: center;
}
.bubble {
  background: var(--bubble-bg); border: 1px solid var(--bubble-border);
  border-radius: 12px; padding: 9px 12px; box-shadow: var(--shadow);
  width: fit-content; max-width: 100%; word-break: break-word;
  transition: box-shadow 0.25s, border-color 0.25s;
}
.bubble.highlight { border-color: var(--accent); box-shadow: 0 0 0 3px rgba(37, 99, 235, 0.35); }
.bubble-head { display: flex; align-items: center; gap: 6px; margin-bottom: 4px; flex-wrap: wrap; }
.author-name { font-size: 12.5px; font-weight: 700; }
.msg-time { font-size: 11px; color: var(--text-muted); }
.edited-tag { font-size: 10.5px; color: var(--text-muted); font-style: italic; }
.reply-box {
  border-left: 3px solid var(--accent); background: var(--surface-2);
  padding: 4px 8px; border-radius: 6px; margin-bottom: 6px; cursor: pointer; font-size: 12px;
}
.reply-author { font-weight: 600; color: var(--accent); }
.reply-text { color: var(--text-muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 420px; }
.fwd-label { font-size: 11.5px; color: var(--text-muted); margin-bottom: 4px; font-style: italic; }
.msg-text { font-size: 14px; line-height: 1.45; white-space: pre-wrap; }
.msg-text code { background: var(--surface-2); padding: 1px 5px; border-radius: 4px; font-family: ui-monospace, Consolas, monospace; font-size: 12.5px; }
.msg-text pre { background: var(--surface-2); padding: 8px 10px; border-radius: 8px; overflow-x: auto; font-size: 12.5px; margin: 6px 0; }
.msg-text blockquote { border-left: 3px solid var(--border); margin: 4px 0; padding-left: 8px; color: var(--text-muted); }
.msg-text a { color: var(--accent); text-decoration: underline; }
.spoiler {
  background: var(--text); color: transparent; border-radius: 4px; padding: 0 3px; cursor: pointer;
  user-select: none; transition: background 0.15s, color 0.15s;
}
.spoiler.revealed { background: var(--surface-2); color: var(--text); }
.media-stack { display: flex; flex-direction: column; align-items: flex-start; gap: 6px; margin-top: 6px; }
.media-photo {
  max-width: 340px; max-height: 320px; border-radius: 8px; cursor: zoom-in; display: block;
}
.media-sticker { max-width: 160px; max-height: 160px; display: block; }
.media-video { max-width: 360px; max-height: 320px; border-radius: 8px; background: #000; }
.media-round {
  width: 210px; height: 210px; border-radius: 50%; object-fit: cover;
  border: 2px solid var(--accent); background: #000; cursor: pointer;
}
.voice-card {
  display: flex; flex-direction: column; gap: 4px; background: var(--surface-2);
  border: 1px solid var(--border); border-radius: 10px; padding: 8px 10px;
}
.voice-card audio { max-width: 280px; height: 34px; }
.doc-card {
  display: inline-flex; align-items: center; gap: 8px; padding: 8px 12px;
  background: var(--surface-2); border: 1px solid var(--border); border-radius: 8px;
  color: var(--text); text-decoration: none; font-size: 13px;
}
.doc-card:hover { border-color: var(--accent); }
.missing-badge {
  display: inline-flex; align-items: center; gap: 6px; padding: 5px 9px;
  border-radius: 8px; background: var(--warn-bg); color: var(--warn-text);
  font-size: 12px; font-weight: 500;
}
.card-box {
  background: var(--surface-2); border: 1px solid var(--border);
  border-radius: 8px; padding: 8px 10px; margin-top: 6px; font-size: 13px;
}
.poll-opt { margin-top: 6px; }
.poll-bar-bg { height: 7px; background: var(--border); border-radius: 999px; overflow: hidden; margin-top: 3px; }
.poll-bar-fill { height: 100%; background: var(--accent); border-radius: 999px; }
.reactions { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 6px; }
.react-chip {
  background: var(--surface-2); border: 1px solid var(--border); border-radius: 999px;
  padding: 2px 8px; font-size: 12px;
}
.deleted-text { color: var(--text-muted); font-style: italic; font-size: 13px; }
.empty-state {
  margin: auto; text-align: center; color: var(--text-muted); max-width: 420px; padding: 24px;
}

/* Search Drawer */
.search-drawer {
  width: 380px; max-width: 46vw; background: var(--surface);
  border-left: 1px solid var(--border); display: none; flex-direction: column;
}
.search-drawer.open { display: flex; }
.search-head { padding: 12px 14px; border-bottom: 1px solid var(--border); display: flex; flex-direction: column; gap: 8px; }
.search-row { display: flex; gap: 6px; align-items: center; }
.pills { display: flex; flex-wrap: wrap; gap: 5px; }
.pill {
  padding: 4px 9px; border-radius: 999px; border: 1px solid var(--border);
  background: var(--surface-2); color: var(--text-muted); font-size: 11.5px; cursor: pointer;
}
.pill.active { background: var(--accent); color: #fff; border-color: var(--accent); }
.search-status { padding: 6px 14px; font-size: 12px; color: var(--text-muted); border-bottom: 1px solid var(--border); }
.search-results { flex: 1; overflow-y: auto; padding: 8px; display: flex; flex-direction: column; gap: 6px; }
.search-item {
  padding: 9px 10px; border-radius: 9px; border: 1px solid var(--border);
  background: var(--surface-2); cursor: pointer;
}
.search-item:hover { border-color: var(--accent); }
.search-item-meta { display: flex; justify-content: space-between; gap: 8px; font-size: 11.5px; color: var(--text-muted); margin-bottom: 4px; }
.search-item-snip { font-size: 13px; line-height: 1.35; }
mark { background: #fde047; color: #0f172a; padding: 0 2px; border-radius: 3px; }

/* Modals */
.modal-backdrop {
  position: fixed; inset: 0; background: rgba(15, 23, 42, 0.65);
  display: none; align-items: center; justify-content: center; z-index: 100; padding: 16px;
}
.modal-backdrop.open { display: flex; }
.modal-card {
  background: var(--surface); border: 1px solid var(--border); border-radius: 14px;
  max-width: 780px; width: 100%; max-height: 88vh; display: flex; flex-direction: column; overflow: hidden;
}
.modal-head {
  padding: 14px 18px; border-bottom: 1px solid var(--border);
  display: flex; justify-content: space-between; align-items: center;
}
.modal-body { padding: 16px 18px; overflow-y: auto; display: flex; flex-direction: column; gap: 14px; }
.kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 10px; }
.kpi { background: var(--surface-2); border: 1px solid var(--border); border-radius: 10px; padding: 12px; text-align: center; }
.kpi-val { font-size: 22px; font-weight: 700; color: var(--accent); }
.kpi-lbl { font-size: 12px; color: var(--text-muted); margin-top: 2px; }
.chart-box { background: var(--surface-2); border: 1px solid var(--border); border-radius: 10px; padding: 12px; }
.chart-box h4 { margin: 0 0 8px; font-size: 13.5px; }
.word-cloud { display: flex; flex-wrap: wrap; gap: 6px; }
.word-tag { background: var(--surface); border: 1px solid var(--border); border-radius: 999px; padding: 3px 9px; font-size: 12px; }

.lightbox-img { max-width: 92vw; max-height: 88vh; border-radius: 10px; }

@media (max-width: 820px) {
  .sidebar { width: 220px; min-width: 180px; }
  .search-drawer { position: fixed; right: 0; top: 0; bottom: 0; z-index: 50; width: 92vw; max-width: 400px; }
}
</style>
</head>
<body>
<div class="app">
  <aside class="sidebar">
    <div class="brand-box">
      <div class="brand-top">
        <div class="brand-title">Чат БК</div>
        <button class="btn" id="btnTheme" title="Переключить тему">Тема</button>
      </div>
      <div class="privacy-badge">● Офлайн-архив Чат БК • работает без интернета</div>
    </div>
    <div class="sidebar-controls">
      <input class="input" id="chatFilter" type="search" placeholder="Фильтр чатов...">
    </div>
    <div class="chat-list" id="chatList"></div>
  </aside>

  <main class="main">
    <header class="topbar">
      <div class="topbar-left">
        <div class="topbar-title" id="chatTitle">Выберите чат</div>
        <div class="topbar-sub" id="chatSub">Загрузка архива...</div>
      </div>
      <div class="topbar-actions">
        <button class="btn" id="btnSearchToggle">Поиск</button>
        <button class="btn" id="btnStats">Статистика</button>
        <button class="btn" id="btnTop">В начало</button>
        <button class="btn" id="btnBottom">Вниз</button>
      </div>
    </header>
    <section class="timeline" id="timeline">
      <div class="empty-state">Выберите чат слева для просмотра сохранённой переписки.</div>
    </section>
  </main>

  <aside class="search-drawer" id="searchDrawer">
    <div class="search-head">
      <div class="search-row">
        <input class="input" id="searchQuery" type="search" placeholder="Поиск (учитывает ё и е)...">
        <button class="btn btn-primary" id="btnRunSearch">Найти</button>
        <button class="btn" id="btnCloseSearch">✕</button>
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
        <button class="pill active" data-type="all">Все</button>
        <button class="pill" data-type="photo">Фото</button>
        <button class="pill" data-type="video">Видео</button>
        <button class="pill" data-type="voice">Голосовые</button>
        <button class="pill" data-type="round_video">Кружки</button>
        <button class="pill" data-type="link">Ссылки</button>
        <button class="pill" data-type="file">Файлы</button>
      </div>
    </div>
    <div class="search-status" id="searchStatus">Введите запрос или выберите фильтр</div>
    <div class="search-results" id="searchResults"></div>
  </aside>
</div>

<div class="modal-backdrop" id="statsModal">
  <div class="modal-card">
    <div class="modal-head">
      <strong id="statsTitle">Статистика чата</strong>
      <button class="btn" id="btnCloseStats">Закрыть</button>
    </div>
    <div class="modal-body" id="statsBody"></div>
  </div>
</div>

<div class="modal-backdrop" id="lightboxModal">
  <img class="lightbox-img" id="lightboxImg" alt="Просмотр фото">
</div>

<script>
(function () {
  "use strict";

  var state = {
    manifest: null,
    chatsById: {},
    activeChatId: null,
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

  var AUTHOR_COLORS = [
    "#2563eb", "#0891b2", "#059669", "#7c3aed",
    "#d97706", "#db2777", "#4f46e5", "#0d9488"
  ];
  var RU_MONTHS = [
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря"
  ];

  // JSONP-like local <script> callbacks (works over file:// without any server!)
  window.__CHATBK_MANIFEST__ = function (data) {
    state.manifest = data;
    state.chatsById = {};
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

  function colorForName(name) {
    var h = 0;
    var str = String(name || "?");
    for (var i = 0; i < str.length; i++) { h = ((h << 5) - h + str.charCodeAt(i)) | 0; }
    return AUTHOR_COLORS[Math.abs(h) % AUTHOR_COLORS.length];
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

  function formatDateRu(ts) {
    var d = new Date(ts * 1000);
    return d.getUTCDate() + " " + RU_MONTHS[d.getUTCMonth()] + " " + d.getUTCFullYear();
  }

  function formatTimeUtc(ts) {
    var d = new Date(ts * 1000);
    return String(d.getUTCHours()).padStart(2, "0") + ":" + String(d.getUTCMinutes()).padStart(2, "0");
  }

  function dayKey(ts) {
    var d = new Date(ts * 1000);
    return d.getUTCFullYear() + "-" + String(d.getUTCMonth() + 1).padStart(2, "0") + "-" + String(d.getUTCDate()).padStart(2, "0");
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

  function sourceBadgesHtml(sources) {
    if (!sources || !sources.length) return "";
    if (sources.length > 1) return '<span class="badge badge-merged">Склеенный</span>';
    if (sources[0] === "whatsapp") return '<span class="badge badge-wa">WA</span>';
    if (sources[0] === "telegram") return '<span class="badge badge-tg">TG</span>';
    return '<span class="badge badge-merged">' + escapeHtml(sources[0]) + "</span>";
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
        out += '<div class="missing-badge">⚠ Медиа не экспортировано: ' + escapeHtml(reason + fn) + "</div>";
        continue;
      }
      var src = "media/" + m.stored_relpath;
      var fname = m.filename || m.stored_relpath.split("/").pop();
      if (m.kind === "photo") {
        out += '<img class="media-photo" loading="lazy" src="' + escapeHtml(src) + '" alt="' + escapeHtml(fname) + '" data-lightbox="' + escapeHtml(src) + '">';
      } else if (m.kind === "sticker") {
        out += '<img class="media-sticker" loading="lazy" src="' + escapeHtml(src) + '" alt="Стикер">';
      } else if (m.kind === "round_video") {
        out += '<video class="media-round" controls preload="none" playsinline src="' + escapeHtml(src) + '"></video>';
      } else if (m.kind === "video") {
        out += '<video class="media-video" controls preload="none" src="' + escapeHtml(src) + '"></video>';
      } else if (m.kind === "voice" || m.kind === "audio") {
        out += '<div class="voice-card"><small>' + (m.kind === "voice" ? "Голосовое сообщение" : escapeHtml(fname)) + '</small><audio controls preload="none" src="' + escapeHtml(src) + '"></audio></div>';
      } else {
        out += '<a class="doc-card" href="' + escapeHtml(src) + '" download="' + escapeHtml(fname) + '">📄 ' + escapeHtml(fname) + "</a>";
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
      var maxVotes = opts.reduce(function (acc, o) {
        var v = o.voters != null ? o.voters : (o.votes || 0);
        return Math.max(acc, v);
      }, 1);
      out += '<div class="card-box"><strong>📊 ' + escapeHtml(poll.question || "Опрос") + "</strong>";
      opts.forEach(function (o) {
        var v = o.voters != null ? o.voters : (o.votes || 0);
        var pct = Math.round((v / maxVotes) * 100);
        out += '<div class="poll-opt"><div>' + escapeHtml(o.text || "") + " — <b>" + v + "</b></div>" +
          '<div class="poll-bar-bg"><div class="poll-bar-fill" style="width:' + pct + '%"></div></div></div>';
      });
      out += "</div>";
    }
    if (msg.type === "location" && extra.location) {
      var loc = extra.location;
      var coords = (loc.latitude != null && loc.longitude != null) ? (loc.latitude + ", " + loc.longitude) : "Геопозиция";
      out += '<div class="card-box">📍 Геолокация: ' + escapeHtml(coords) + "</div>";
    }
    if (msg.type === "contact" && extra.contact) {
      var c = extra.contact;
      var cname = c.name || ((c.first_name || "") + " " + (c.last_name || "")).trim() || "Контакт";
      out += '<div class="card-box">👤 Контакт: ' + escapeHtml(cname) + (c.phone_number ? " (" + escapeHtml(c.phone_number) + ")" : "") + "</div>";
    }
    return out;
  }

  function renderChatList(filterText) {
    var listEl = document.getElementById("chatList");
    var q = normRu(filterText || "").trim();
    var chats = (state.manifest && state.manifest.chats) || [];
    if (!chats.length) {
      listEl.innerHTML = '<div class="empty-state">Архив пуст</div>';
      return;
    }
    var html = "";
    for (var i = 0; i < chats.length; i++) {
      var c = chats[i];
      if (q && normRu(c.title).indexOf(q) === -1) continue;
      var active = c.target_id === state.activeChatId ? " active" : "";
      html += '<div class="chat-item' + active + '" data-tid="' + escapeHtml(c.target_id) + '">' +
        '<div class="avatar" style="background:' + colorForName(c.title) + '">' + escapeHtml(initials(c.title)) + "</div>" +
        '<div class="chat-meta">' +
          '<div class="chat-row1"><span class="chat-name">' + escapeHtml(c.title) + '</span><span class="chat-count">' + c.message_count + "</span></div>" +
          '<div class="chat-row2">' + sourceBadgesHtml(c.sources) + '<span class="chat-preview">' + escapeHtml(c.last_preview || "") + "</span></div>" +
        "</div></div>";
    }
    listEl.innerHTML = html || '<div class="empty-state">Ничего не найдено</div>';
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
    var parts = [];

    if (minLoaded > 0) {
      parts.push('<div class="chunk-bar"><button class="btn" id="btnLoadPrev">⬆ Загрузить более ранние сообщения (часть ' + minLoaded + " из " + chat.chunk_count + ")</button></div>");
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
        var srcBadge = multiSrc ? (m.source === "whatsapp" ? '<span class="badge badge-wa">WA</span>' : '<span class="badge badge-tg">TG</span>') : "";
        var edited = m.edited ? '<span class="edited-tag">изменено</span>' : "";
        var replyHtml = "";
        if (m.reply_preview) {
          var rChunk = m.reply_preview.chunk != null ? String(m.reply_preview.chunk) : "";
          replyHtml = '<div class="reply-box" data-jump-msg="' + escapeHtml(m.reply_preview.id) + '" data-jump-chunk="' + escapeHtml(rChunk) + '">' +
            '<div class="reply-author">' + escapeHtml(m.reply_preview.author || "Ответ") + "</div>" +
            '<div class="reply-text">' + escapeHtml(m.reply_preview.text || "") + "</div></div>";
        }
        var fwdHtml = m.forwarded_from ? '<div class="fwd-label">↪ Переслано от: ' + escapeHtml(m.forwarded_from) + "</div>" : "";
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
        parts.push(
          '<div class="msg-wrap" data-msg-id="' + m.id + '">' +
            '<div class="bubble' + hl + '">' +
              '<div class="bubble-head">' +
                '<span class="author-name" style="color:' + colorForName(m.author) + '">' + escapeHtml(m.author || "Участник") + "</span>" +
                srcBadge +
                '<span class="msg-time">' + escapeHtml(formatTimeUtc(m.ts)) + "</span>" +
                edited +
              "</div>" +
              replyHtml + fwdHtml + bodyHtml + renderMediaHtml(m.media) + renderExtraHtml(m) + reactHtml +
            "</div>" +
          "</div>"
        );
      }
    }

    if (maxLoaded < chat.chunk_count - 1) {
      parts.push('<div class="chunk-bar"><button class="btn" id="btnLoadNext">⬇ Загрузить более поздние сообщения</button></div>');
    }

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
    populateSearchAuthors();

    document.getElementById("chatTitle").innerHTML = escapeHtml(chat.title) + " " + sourceBadgesHtml(chat.sources);
    document.getElementById("chatSub").textContent = "Сообщений: " + chat.message_count + " • локальный просмотр";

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
      var tsFrom = dfStr ? Math.floor(Date.parse(dfStr + "T00:00:00Z") / 1000) : null;
      var tsTo = dtStr ? Math.floor(Date.parse(dtStr + "T23:59:59Z") / 1000) : null;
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
      statusEl.textContent = "Найдено сообщений: " + matches.length + (matches.length > shown.length ? " (показаны первые " + shown.length + ")" : "");

      if (!shown.length) {
        resultsEl.innerHTML = '<div class="empty-state">Ничего не найдено по вашему запросу.</div>';
        return;
      }

      resultsEl.innerHTML = shown.map(function (row) {
        var chat = state.chatsById[row[0]];
        var cTitle = chat ? chat.title : row[0];
        var snip = row[10] || "[" + row[7] + "]";
        return '<div class="search-item" data-tid="' + escapeHtml(row[0]) + '" data-chunk="' + row[1] + '" data-mid="' + row[2] + '">' +
          '<div class="search-item-meta"><strong>' + escapeHtml(row[4] || cTitle) + "</strong><span>" + escapeHtml(cTitle + " • " + formatDateRu(row[3])) + "</span></div>" +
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
        '<div class="kpi"><div class="kpi-val">' + (st.total_messages || 0) + '</div><div class="kpi-lbl">Сообщений</div></div>' +
        '<div class="kpi"><div class="kpi-val">' + ((st.by_author || []).length) + '</div><div class="kpi-lbl">Участников</div></div>' +
        '<div class="kpi"><div class="kpi-val">' + totalMedia + '</div><div class="kpi-lbl">Медиафайлов</div></div>' +
        '<div class="kpi"><div class="kpi-val">' + ((st.by_day || []).length) + '</div><div class="kpi-lbl">Активных дней</div></div>' +
      "</div>" +
      '<div class="chart-box"><h4>Сообщения по авторам</h4>' + ((st.svg && st.svg.authors) || "") + "</div>" +
      '<div class="chart-box"><h4>Активность по дням</h4>' + ((st.svg && st.svg.daily) || "") + "</div>" +
      '<div class="chart-box"><h4>Активность по часам (00–23)</h4>' + ((st.svg && st.svg.hourly) || "") + "</div>" +
      '<div class="chart-box"><h4>Частые слова</h4>' + wordsHtml + "</div>";

    document.getElementById("statsModal").classList.add("open");
  }

  function initEvents() {
    // Theme toggle
    try {
      var savedTheme = localStorage.getItem("chatbk_portable_theme");
      if (savedTheme === "dark" || savedTheme === "light") {
        document.documentElement.setAttribute("data-theme", savedTheme);
      }
    } catch (e) {}

    document.getElementById("btnTheme").onclick = function () {
      var cur = document.documentElement.getAttribute("data-theme");
      var next = cur === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      try { localStorage.setItem("chatbk_portable_theme", next); } catch (e) {}
    };

    document.getElementById("chatFilter").oninput = function (e) {
      renderChatList(e.target.value);
    };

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
    document.getElementById("lightboxModal").onclick = function () {
      this.classList.remove("open");
    };
  }

  window.__CHATBK_BOOT__ = function () {
    initEvents();
    if (!state.manifest) {
      document.getElementById("chatSub").textContent = "Не удалось загрузить data/manifest.js";
      return;
    }
    renderChatList("");
    populateSearchAuthors();
    if (state.manifest.chats && state.manifest.chats.length > 0) {
      openChat(state.manifest.chats[0].target_id, null, null);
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
