"""Chat merge suggestions, cross-messenger merging, author alias mapping, and unmerging."""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any

from chatbk.core.db import ArchiveDB
from chatbk.core.dedup import normalize_ru
from chatbk.core.platforms import format_source_label

_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)
_GENERIC_SELF_NAMES = frozenset({"you", "me", "вы", "я", "saved messages", "избранное"})


def _clean_tokens(text: str) -> list[str]:
    norm = normalize_ru(text)
    return _WORD_RE.findall(norm)


def _clean_text(text: str) -> str:
    return " ".join(_clean_tokens(text))


def _text_similarity(a: str, b: str) -> float:
    clean_a = _clean_text(a)
    clean_b = _clean_text(b)
    if not clean_a or not clean_b:
        return 0.0
    if clean_a == clean_b:
        return 1.0

    seq_ratio = SequenceMatcher(None, clean_a, clean_b).ratio()

    tokens_a = set(clean_a.split())
    tokens_b = set(clean_b.split())
    shared = tokens_a & tokens_b
    token_score = 0.0
    if shared:
        jaccard = len(shared) / len(tokens_a | tokens_b)
        min_len = min(len(tokens_a), len(tokens_b))
        containment = len(shared) / min_len
        meaningful_shared = [t for t in shared if len(t) >= 3]
        if containment == 1.0 and meaningful_shared:
            token_score = max(jaccard, 0.8)
        else:
            token_score = jaccard * 0.9

    return max(seq_ratio, token_score)


def _pick_suggested_title(chat_a: dict[str, Any], chat_b: dict[str, Any]) -> str:
    title_a = str(chat_a.get("title") or "").strip()
    title_b = str(chat_b.get("title") or "").strip()
    if not title_a:
        return title_b
    if not title_b:
        return title_a

    # Prefer a human-readable title with letters over a phone-number-only title.
    a_has_alpha = any(ch.isalpha() for ch in title_a)
    b_has_alpha = any(ch.isalpha() for ch in title_b)
    if a_has_alpha and not b_has_alpha:
        return title_a
    if b_has_alpha and not a_has_alpha:
        return title_b

    # Otherwise prefer the slightly more descriptive (longer) title.
    return title_a if len(title_a) >= len(title_b) else title_b


def _best_title_vs_authors_similarity(title: str, authors: set[str]) -> float:
    if not title or not authors:
        return 0.0
    best = 0.0
    for auth in authors:
        sim = _text_similarity(title, auth)
        if sim > best:
            best = sim
    return best


def _participant_similarity(authors_a: set[str], authors_b: set[str]) -> float:
    if not authors_a or not authors_b:
        return 0.0
    matched = 0
    used_b: set[str] = set()
    for a in authors_a:
        best_b: str | None = None
        best_sim = 0.0
        for b in authors_b:
            if b in used_b:
                continue
            sim = _text_similarity(a, b)
            if sim > best_sim:
                best_sim = sim
                best_b = b
        if best_b is not None and best_sim >= 0.82:
            matched += 1
            used_b.add(best_b)
    if matched == 0:
        return 0.0
    return (2.0 * matched) / (len(authors_a) + len(authors_b))


def _compute_time_bounds(
    chat_a: dict[str, Any],
    chat_b: dict[str, Any],
) -> tuple[int | None, int | None, int | None, int | None]:
    a_first = chat_a.get("first_timestamp_utc")
    a_last = chat_a.get("last_timestamp_utc")
    b_first = chat_b.get("first_timestamp_utc")
    b_last = chat_b.get("last_timestamp_utc")

    firsts = [int(t) for t in (a_first, b_first) if t is not None]
    lasts = [int(t) for t in (a_last, b_last) if t is not None]
    combined_first = min(firsts) if firsts else None
    combined_last = max(lasts) if lasts else None

    overlap_start: int | None = None
    overlap_end: int | None = None
    if a_first is not None and a_last is not None and b_first is not None and b_last is not None:
        o_start = max(int(a_first), int(b_first))
        o_end = min(int(a_last), int(b_last))
        if o_start <= o_end:
            overlap_start = o_start
            overlap_end = o_end

    return combined_first, combined_last, overlap_start, overlap_end


def suggest_merges(db: ArchiveDB) -> list[dict[str, Any]]:
    """Suggest candidate chat pairs for merging based on normalized title & participants."""
    raw_chats = db.list_raw_chats()
    unmerged = [c for c in raw_chats if c.get("merged_group_id") is None]
    if len(unmerged) < 2:
        return []

    custom_map = db.get_custom_platform_map()

    # Single batched SQL query eliminates the N+1 per-chat author lookup bottleneck.
    unmerged_ids = [int(c["id"]) for c in unmerged]
    raw_authors_map = db.list_authors_by_chat(unmerged_ids)

    authors_by_chat: dict[int, set[str]] = {}
    author_chat_freq: dict[str, int] = {}
    for cid in unmerged_ids:
        clean_set: set[str] = set()
        for raw_auth in raw_authors_map.get(cid, ()):
            cleaned = _clean_text(str(raw_auth or ""))
            if cleaned and cleaned not in _GENERIC_SELF_NAMES:
                clean_set.add(cleaned)
        authors_by_chat[cid] = clean_set
        for auth in clean_set:
            author_chat_freq[auth] = author_chat_freq.get(auth, 0) + 1

    # Ignore the archive owner's own name when it appears across most chats
    # (require >= 3 chats so a peer shared across 2 cross-platform chats is never filtered out).
    frequent_self: set[str] = set()
    if len(unmerged) >= 3:
        threshold = max(3, int(len(unmerged) * 0.6 + 0.999))
        for auth, freq in author_chat_freq.items():
            if freq >= threshold:
                frequent_self.add(auth)

    distinctive_authors: dict[int, set[str]] = {
        cid: {a for a in auths if a not in frequent_self}
        for cid, auths in authors_by_chat.items()
    }

    suggestions: list[dict[str, Any]] = []
    n = len(unmerged)
    for i in range(n):
        chat_a = unmerged[i]
        id_a = int(chat_a["id"])
        src_a = str(chat_a["source"])
        title_a = str(chat_a["title"])
        auth_a = distinctive_authors[id_a]

        for j in range(i + 1, n):
            chat_b = unmerged[j]
            id_b = int(chat_b["id"])
            src_b = str(chat_b["source"])
            title_b = str(chat_b["title"])
            auth_b = distinctive_authors[id_b]

            cross_source = src_a != src_b
            title_sim = _text_similarity(title_a, title_b)
            part_sim = _participant_similarity(auth_a, auth_b)
            cross_title_auth = max(
                _best_title_vs_authors_similarity(title_a, auth_b),
                _best_title_vs_authors_similarity(title_b, auth_a),
            )

            if cross_source:
                combined = max(
                    title_sim,
                    cross_title_auth * 0.92,
                    title_sim * 0.65 + part_sim * 0.35,
                    part_sim * 0.85 if part_sim >= 0.5 else 0.0,
                )
                min_score = 0.62
            else:
                # Same-source suggestions require strong title similarity to avoid noise.
                combined = title_sim if title_sim >= 0.85 else 0.0
                min_score = 0.85

            if combined < min_score:
                continue

            src_names = format_source_label((src_a, src_b), custom_map, sep=" и ")
            if title_sim >= 0.99:
                reason = f"Одинаковое название чата ({src_names})"
            elif title_sim >= 0.72 and part_sim >= 0.4:
                reason = f"Похожее название и общие участники ({src_names})"
            elif title_sim >= 0.62 and title_sim >= cross_title_auth * 0.92:
                reason = f"Похожее название чата ({src_names})"
            elif cross_title_auth >= 0.75:
                reason = f"Имя участника совпадает с названием чата ({src_names})"
            else:
                reason = f"Совпадающие участники переписки ({src_names})"

            first_ts, last_ts, overlap_start, overlap_end = _compute_time_bounds(chat_a, chat_b)

            suggestions.append(
                {
                    "chat_ids": [id_a, id_b],
                    "suggested_title": _pick_suggested_title(chat_a, chat_b),
                    "score": round(min(1.0, combined), 3),
                    "reason": reason,
                    "first_timestamp_utc": first_ts,
                    "last_timestamp_utc": last_ts,
                    "overlap_start_utc": overlap_start,
                    "overlap_end_utc": overlap_end,
                    "chats": [chat_a, chat_b],
                }
            )

    suggestions.sort(
        key=lambda item: (item["score"], item["chat_ids"][0], item["chat_ids"][1]),
        reverse=True,
    )
    return suggestions


def merge_chats(
    db: ArchiveDB,
    chat_ids: list[int],
    title: str,
    author_mapping: list[dict[str, str]] | None = None,
) -> int:
    """Create a merged group from ``chat_ids`` with optional author alias mappings."""
    return db.create_merged_group(
        chat_ids=chat_ids,
        title=title,
        author_mapping=author_mapping,
    )


def unmerge_group(db: ArchiveDB, group_id: int) -> None:
    """Dissolve a merged group while preserving all underlying chats and messages."""
    db.delete_merged_group(group_id)
