"""Streaming chat statistics and self-contained inline SVG chart generators."""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from chatbk.core.db import ArchiveDB
from chatbk.core.dedup import normalize_ru
from chatbk.core.platforms import get_platform_meta

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_WORD_RE = re.compile(r"[а-яa-z]{3,}")

_WEEKDAY_LABELS: tuple[str, ...] = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")

# Russian (normalized ё->е) and English grammatical stopwords excluded from top_words.
_STOPWORDS: frozenset[str] = frozenset(
    {
        # Russian
        "что", "как", "это", "так", "все", "она", "они", "его", "или", "при",
        "уже", "для", "вот", "про", "еще", "нет", "если", "меня", "тебя", "там",
        "тут", "где", "когда", "чтобы", "только", "очень", "было", "быть", "будет",
        "можно", "надо", "нужно", "просто", "сейчас", "потом", "тоже", "даже",
        "тебе", "себя", "наш", "наша", "наши", "ваш", "ваша", "ваши", "этот",
        "эта", "эти", "этого", "этом", "этой", "этим", "этих", "был", "была",
        "были", "есть", "может", "могу", "можем", "буду", "будем", "будут",
        "под", "над", "без", "через", "после", "перед", "между", "пока", "теперь",
        "здесь", "туда", "сюда", "куда", "откуда", "почему", "зачем", "какой",
        "какая", "какие", "какое", "который", "которая", "которые", "которое",
        "свой", "своя", "свои", "свое", "весь", "вся", "всех", "всем", "всего",
        "них", "ним", "нами", "вами", "мне", "мной", "нас", "вас", "него", "нее",
        "нему", "ней", "ему", "ими", "сам", "сама", "сами", "кто", "кого", "кому",
        "чем", "чего", "чему", "того", "том", "той", "тем", "тех", "также",
        "лишь", "ведь", "хотя", "раз", "два", "три", "себе", "собой", "эту",
        "один", "одна", "одно", "одни", "другой",
        "такой", "такая", "такие", "такое", "будто", "словно", "именно", "прямо",
        "типа", "вроде", "короче", "ладно", "давай", "потому", "поэтому", "значит",
        "кажется", "вообще", "конечно", "наверное", "кстати", "совсем", "почти",
        "больше", "меньше", "лучше", "хуже", "много", "мало", "всегда", "никогда",
        "ничего", "никто", "нигде", "нибудь", "чтоб", "либо", "зато", "однако",
        # English
        "the", "and", "for", "that", "this", "with", "you", "are", "not", "but",
        "from", "have", "has", "had", "was", "were", "will", "would", "can",
        "could", "should", "what", "when", "where", "who", "why", "how", "all",
        "any", "your", "our", "their", "his", "her", "its", "they", "them",
        "she", "him", "out", "about", "just", "like", "into", "over", "then",
        "than", "too", "very", "also", "been", "more", "some", "such", "only",
        "one", "two", "yes", "yeah", "okay", "don", "doesn", "didn", "won",
        "cant", "isn", "aren", "wasn", "weren", "http", "https", "www", "com",
        "org", "net", "here", "there", "now", "well", "got", "get", "going",
    }
)


def _unix_sec_to_dt(ts: int) -> datetime:
    return _EPOCH_UTC + timedelta(seconds=int(ts))


def _truncate_label(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "…"


def _xml_esc(text: str) -> str:
    return xml_escape(text, {'"': "&quot;", "'": "&#39;"})


def _empty_svg(title: str, width: int = 640, height: int = 120) -> str:
    safe_title = _xml_esc(title)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="100%" role="img" aria-label="{safe_title}">'
        f'<rect x="0" y="0" width="{width}" height="{height}" rx="10" fill="#f8fafc"/>'
        f'<text x="{width // 2}" y="{height // 2 + 5}" text-anchor="middle" '
        f'font-family="system-ui,-apple-system,Segoe UI,sans-serif" font-size="14" fill="#64748b">'
        f"Нет данных для отображения</text></svg>"
    )


def render_authors_svg(by_author: list[dict[str, Any]], max_items: int = 12) -> str:
    """Render horizontal bar chart SVG of message counts per author."""
    items = by_author[:max_items]
    if not items:
        return _empty_svg("Сообщения по авторам")

    width = 640
    row_h = 30
    pad_top = 18
    pad_bottom = 16
    label_w = 170
    value_w = 96
    bar_max_w = width - label_w - value_w - 24
    height = pad_top + len(items) * row_h + pad_bottom
    max_val = max(int(item["count"]) for item in items) or 1

    palette = (
        "#7a2e3b", "#2c7350", "#2d6596", "#6c4b94",
        "#a85d22", "#9e3c63", "#2d6a6a", "#52549c",
    )

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="100%" role="img" aria-label="Сообщения по авторам">',
        '<style>.a-lbl{font:13px system-ui,-apple-system,Segoe UI,sans-serif;fill:#1b1b1f}'
        '.a-val{font:12px system-ui,-apple-system,Segoe UI,sans-serif;fill:#4f5057}</style>',
    ]

    for idx, item in enumerate(items):
        y = pad_top + idx * row_h
        cnt = int(item["count"])
        pct = float(item.get("percent", 0.0))
        bar_w = max(3, int(round((cnt / max_val) * bar_max_w)))
        color = palette[idx % len(palette)]
        name = _xml_esc(_truncate_label(str(item["author"]), 22))
        val_txt = _xml_esc(f"{cnt} ({pct:.1f}%)")
        parts.append(
            f'<text class="a-lbl" x="{label_w - 10}" y="{y + 16}" text-anchor="end">{name}</text>'
        )
        parts.append(
            f'<rect x="{label_w}" y="{y + 4}" width="{bar_max_w}" height="16" rx="4" fill="#e8e8e4"/>'
        )
        parts.append(
            f'<rect x="{label_w}" y="{y + 4}" width="{bar_w}" height="16" rx="4" fill="{color}">'
            f"<title>{name}: {val_txt}</title></rect>"
        )
        parts.append(
            f'<text class="a-val" x="{label_w + bar_max_w + 8}" y="{y + 16}">{val_txt}</text>'
        )

    parts.append("</svg>")
    return "".join(parts)


def render_daily_svg(by_day: list[dict[str, Any]], max_bars: int = 60) -> str:
    """Render vertical bar chart SVG of daily message activity."""
    if not by_day:
        return _empty_svg("Активность по дням")

    items = by_day[-max_bars:]
    width = 640
    height = 200
    pad_left = 42
    pad_right = 16
    pad_top = 18
    pad_bottom = 34
    plot_w = width - pad_left - pad_right
    plot_h = height - pad_top - pad_bottom
    max_val = max(int(item["count"]) for item in items) or 1

    n = len(items)
    slot_w = plot_w / max(n, 1)
    bar_w = max(2.0, min(26.0, slot_w * 0.72))

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="100%" role="img" aria-label="Активность по дням">',
        '<style>.d-ax{font:11px system-ui,-apple-system,Segoe UI,sans-serif;fill:#74757c}'
        '.d-grid{stroke:#e8e8e4;stroke-width:1}</style>',
        f'<line class="d-grid" x1="{pad_left}" y1="{pad_top}" x2="{width - pad_right}" y2="{pad_top}"/>',
        f'<line class="d-grid" x1="{pad_left}" y1="{pad_top + plot_h / 2:.1f}" '
        f'x2="{width - pad_right}" y2="{pad_top + plot_h / 2:.1f}"/>',
        f'<line class="d-grid" x1="{pad_left}" y1="{pad_top + plot_h}" '
        f'x2="{width - pad_right}" y2="{pad_top + plot_h}"/>',
        f'<text class="d-ax" x="{pad_left - 6}" y="{pad_top + 4}" text-anchor="end">{max_val}</text>',
        f'<text class="d-ax" x="{pad_left - 6}" y="{pad_top + plot_h + 4}" text-anchor="end">0</text>',
    ]

    for idx, item in enumerate(items):
        cnt = int(item["count"])
        bh = (cnt / max_val) * plot_h if cnt > 0 else 0.0
        cx = pad_left + idx * slot_w + slot_w / 2.0
        bx = cx - bar_w / 2.0
        by = pad_top + plot_h - bh
        day_lbl = _xml_esc(str(item["date"]))
        if bh > 0:
            parts.append(
                f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{max(1.5, bh):.1f}" '
                f'rx="2" fill="#7a2e3b"><title>{day_lbl}: {cnt}</title></rect>'
            )

    # First, middle, last date labels on X axis
    label_indices = sorted({0, n // 2, n - 1})
    for idx in label_indices:
        cx = pad_left + idx * slot_w + slot_w / 2.0
        anchor = "start" if idx == 0 else ("end" if idx == n - 1 else "middle")
        tx = pad_left if idx == 0 else (width - pad_right if idx == n - 1 else cx)
        day_lbl = _xml_esc(str(items[idx]["date"]))
        parts.append(
            f'<text class="d-ax" x="{tx:.1f}" y="{height - 10}" text-anchor="{anchor}">{day_lbl}</text>'
        )

    parts.append("</svg>")
    return "".join(parts)


def render_hourly_svg(by_hour: list[dict[str, Any]]) -> str:
    """Render 24-hour vertical bar chart SVG (00..23)."""
    if not by_hour or all(int(item["count"]) == 0 for item in by_hour):
        return _empty_svg("Активность по часам суток")

    width = 640
    height = 190
    pad_left = 42
    pad_right = 16
    pad_top = 18
    pad_bottom = 32
    plot_w = width - pad_left - pad_right
    plot_h = height - pad_top - pad_bottom
    max_val = max(int(item["count"]) for item in by_hour) or 1

    slot_w = plot_w / 24.0
    bar_w = slot_w * 0.72

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="100%" role="img" aria-label="Активность по часам суток">',
        '<style>.h-ax{font:11px system-ui,-apple-system,Segoe UI,sans-serif;fill:#74757c}'
        '.h-grid{stroke:#e8e8e4;stroke-width:1}</style>',
        f'<line class="h-grid" x1="{pad_left}" y1="{pad_top}" x2="{width - pad_right}" y2="{pad_top}"/>',
        f'<line class="h-grid" x1="{pad_left}" y1="{pad_top + plot_h}" '
        f'x2="{width - pad_right}" y2="{pad_top + plot_h}"/>',
        f'<text class="h-ax" x="{pad_left - 6}" y="{pad_top + 4}" text-anchor="end">{max_val}</text>',
        f'<text class="h-ax" x="{pad_left - 6}" y="{pad_top + plot_h + 4}" text-anchor="end">0</text>',
    ]

    for item in by_hour:
        hour = int(item["hour"])
        cnt = int(item["count"])
        bh = (cnt / max_val) * plot_h if cnt > 0 else 0.0
        cx = pad_left + hour * slot_w + slot_w / 2.0
        bx = cx - bar_w / 2.0
        by = pad_top + plot_h - bh
        if bh > 0:
            parts.append(
                f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{max(1.5, bh):.1f}" '
                f'rx="2" fill="#2d6596"><title>{hour:02d}:00 — {cnt}</title></rect>'
            )
        if hour % 3 == 0 or hour == 23:
            parts.append(
                f'<text class="h-ax" x="{cx:.1f}" y="{height - 10}" text-anchor="middle">{hour:02d}</text>'
            )

    parts.append("</svg>")
    return "".join(parts)


def compute_chat_stats(
    db: ArchiveDB,
    target_id: str,
    source: str | None = None,
) -> dict[str, Any]:
    """Stream all messages of ``target_id`` (``c:<id>``, ``g:<id>``, or ``all``) and compute stats + SVGs."""
    clean_target = (target_id or "").strip()
    if clean_target.lower() == "all":
        clean_target = "all"

    custom_map = db.get_custom_platform_map()

    total_messages = 0
    first_date: str | None = None
    last_date: str | None = None

    author_counts: Counter[str] = Counter()
    day_counts: Counter[str] = Counter()
    hour_counts: list[int] = [0] * 24
    weekday_counts: list[int] = [0] * 7
    media_kind_counts: Counter[str] = Counter()
    word_counts: Counter[str] = Counter()
    source_counts: Counter[str] = Counter()
    source_chat_ids: dict[str, set[int]] = {}

    for msg in db.iter_all_messages(
        clean_target,
        include_reply_previews=False,
        source=source,
    ):
        total_messages += 1

        ts = int(msg["timestamp_utc"])
        dt = _unix_sec_to_dt(ts)
        day_str = dt.strftime("%Y-%m-%d")

        if first_date is None or day_str < first_date:
            first_date = day_str
        if last_date is None or day_str > last_date:
            last_date = day_str

        day_counts[day_str] += 1
        hour_counts[dt.hour] += 1
        weekday_counts[dt.weekday()] += 1

        src = str(msg.get("source") or "generic")
        source_counts[src] += 1
        cid = msg.get("chat_id")
        if cid is not None:
            source_chat_ids.setdefault(src, set()).add(int(cid))

        author = (msg.get("author") or "").strip()
        if author:
            author_counts[author] += 1

        media_list = msg.get("media") or []
        for item in media_list:
            if isinstance(item, dict):
                kind = str(item.get("kind") or "other").strip().lower() or "other"
                media_kind_counts[kind] += 1

        msg_type = str(msg.get("type") or "text")
        if msg_type not in ("system", "deleted"):
            raw_text = msg.get("text") or ""
            if raw_text:
                cleaned = _URL_RE.sub(" ", raw_text)
                norm = normalize_ru(cleaned)
                for token in _WORD_RE.findall(norm):
                    if token not in _STOPWORDS:
                        word_counts[token] += 1

    by_author = [
        {
            "author": author,
            "count": count,
            "percent": round((count / total_messages) * 100.0, 1) if total_messages > 0 else 0.0,
        }
        for author, count in sorted(author_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    by_day = [{"date": day, "count": day_counts[day]} for day in sorted(day_counts.keys())]
    by_hour = [{"hour": h, "count": hour_counts[h]} for h in range(24)]
    by_weekday = [{"day": _WEEKDAY_LABELS[i], "count": weekday_counts[i]} for i in range(7)]
    by_media_kind = dict(sorted(media_kind_counts.items(), key=lambda kv: (-kv[1], kv[0])))
    top_words = [
        {"word": word, "count": count}
        for word, count in sorted(word_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:30]
    ]
    by_source = [
        {
            "source": src,
            "label": get_platform_meta(src, custom_map).display_name,
            "messages": cnt,
            "count": cnt,
            "chats": len(source_chat_ids.get(src, ())),
            "percent": round((cnt / total_messages) * 100.0, 1) if total_messages > 0 else 0.0,
        }
        for src, cnt in sorted(source_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    return {
        "total_messages": total_messages,
        "first_date": first_date,
        "last_date": last_date,
        "by_author": by_author,
        "by_day": by_day,
        "by_hour": by_hour,
        "by_weekday": by_weekday,
        "by_media_kind": by_media_kind,
        "by_source": by_source,
        "top_words": top_words,
        "svg": {
            "authors": render_authors_svg(by_author),
            "daily": render_daily_svg(by_day),
            "hourly": render_hourly_svg(by_hour),
        },
    }
