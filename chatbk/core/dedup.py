"""Russian text normalization, safe FTS5 query builder, and message deduplication hashing."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata

from chatbk.core.models import Message, Source

# Invisible bidi controls, zero-width spaces, BOM, soft hyphen.
_INVISIBLE_CHARS_RE = re.compile(
    r"[\u00ad\u200b-\u200f\u202a-\u202e\u2060\u2066-\u2069\ufeff]"
)
# Matches Unicode word tokens (letters & digits, excluding underscores/punctuation)
# matching SQLite FTS5 unicode61 default tokenization.
_FTS_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


def normalize_ru(text: str) -> str:
    """Normalize text for Russian search and comparison: NFKC, strip bidi, lowercase, ё -> е."""
    if not text:
        return ""
    normalized = unicodedata.normalize("NFKC", text)
    normalized = _INVISIBLE_CHARS_RE.sub("", normalized)
    return normalized.lower().replace("ё", "е")


def build_fts_query(raw_query: str) -> tuple[str, list[str]]:
    """Safely convert user input into an FTS5 MATCH expression and match terms list.

    Punctuation and FTS5 boolean operators (AND/OR/NOT/NEAR, quotes, wildcards) are
    tokenized and double-quoted so they can never raise ``sqlite3.OperationalError``.
    Returns ``(fts_expr, match_terms)``.
    """
    normalized = normalize_ru(raw_query)
    if not normalized.strip():
        return "", []

    tokens = _FTS_TOKEN_RE.findall(normalized)
    if not tokens:
        return "", []

    unique_terms = list(dict.fromkeys(tokens))
    # Quoting each token with trailing '*' provides prefix matching while
    # neutralizing reserved FTS5 operators like AND, OR, NOT, NEAR.
    fts_expr = " ".join(f'"{term}"*' for term in unique_terms)
    return fts_expr, unique_terms


def _base_dedup_tuple(msg: Message) -> tuple[str, str, int, str, str, str]:
    source = msg.source.value if isinstance(msg.source, Source) else str(msg.source)
    chat_id = str(msg.chat_id)
    ts_sec = int(msg.timestamp_utc.timestamp())
    author = (msg.author or "").strip()
    text = msg.text or ""
    media_sig = ",".join(sorted((item.filename or "") for item in msg.media))
    return (source, chat_id, ts_sec, author, text, media_sig)


def compute_dedup_hash(msg: Message, occurrence: int = 0) -> str:
    """Statelessly compute deterministic SHA-256 deduplication hash for a message."""
    base = _base_dedup_tuple(msg)
    payload = json.dumps(
        [base[0], base[1], base[2], base[3], base[4], base[5], int(occurrence)],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class DedupHasher:
    """Stateful per-chat-import message hasher handling identical messages within one import.

    Two genuine identical messages in the same timestamp second/minute receive distinct
    occurrence indices ``0`` and ``1``. Re-importing the same chat later reproduces the
    exact same sequence ``0`` and ``1``, so both messages deduplicate cleanly without loss.
    """

    def __init__(self) -> None:
        self._counts: dict[tuple[str, str, int, str, str, str], int] = {}

    def hash_message(self, msg: Message) -> str:
        base = _base_dedup_tuple(msg)
        occurrence = self._counts.get(base, 0)
        self._counts[base] = occurrence + 1
        payload = json.dumps(
            [base[0], base[1], base[2], base[3], base[4], base[5], occurrence],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def reset(self) -> None:
        self._counts.clear()
