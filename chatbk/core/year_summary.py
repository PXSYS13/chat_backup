"""Итоги года в переписках: цифры для карточек.

Модуль не знает ни о сервере, ни об интерфейсе: на входе база, на выходе словарь.
Имена и названия чатов попадают в ответ только по явной просьбе, телефоны не попадают никогда.
"""

from __future__ import annotations

import calendar
import json
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any

from chatbk.core.db import ArchiveDB
from chatbk.core.platforms import get_platform_meta

# Эти источники пишут в файл время с часов человека. Без указанного пояса оно лежит в базе
# как есть, и переводить его ещё раз в местное нельзя: сообщение в 23:30 уехало бы в новый год.
WALL_CLOCK_SOURCES: tuple[str, ...] = ("whatsapp", "vk", "viber", "ok", "generic")
# Служебные строки, удалённые сообщения и звонки перепиской не считаем.
SKIPPED_TYPES: tuple[str, ...] = ("system", "deleted", "call")

FIRST_YEAR = 1996  # раньше мессенджеров не было, такие даты бывают только от сбоя
CHARS_PER_PAGE = 1800
TOP_PEOPLE = 5
TOP_EMOJI = 5
_OFFSET_STEP = 900  # смещение часового пояса меняется не чаще, чем раз в четверть часа

_PHONE_RE = re.compile(r"\+?\d(?:[\s().\-\u2010-\u2015\u00a0]*\d){6,}")
# WhatsApp называет файл «Чат WhatsApp с Дашей», на карточке нужно только имя.
_TITLE_PREFIX_RE = re.compile(
    r"^(?:чат\s+whatsapp\s+с|whatsapp\s+chat\s+with|переписка\s+с|диалог\s+с|чат\s+с|chat\s+with)\s+",
    re.IGNORECASE,
)
_SKIN_TONES = re.compile("[\U0001f3fb-\U0001f3ff]")
_EMOJI_UNIT = "(?:[\U0001f000-\U0001f1e5\U0001f300-\U0001f3fa\U0001f400-\U0001faff\u231a\u231b\u23e9-\u23f3\u2600-\u27bf\u2b50\u2b55]\ufe0f?)"
_EMOJI_RE = re.compile(f"[\U0001f1e6-\U0001f1ff]{{2}}|{_EMOJI_UNIT}(?:\u200d{_EMOJI_UNIT})*")
_TEXT_STYLE_EMOJI = re.compile("^[\u2600-\u27bf]$")


def _local_day_start(year: int, tz: tzinfo | None) -> int:
    naive = datetime(year, 1, 1)
    aware = naive.replace(tzinfo=tz) if tz is not None else naive.astimezone()
    return int(aware.timestamp())


def _year_bounds(year: int, tz: tzinfo | None) -> tuple[tuple[int, int], tuple[int, int]]:
    """Границы года для настоящих моментов времени и для времени «с часов»."""
    real = (_local_day_start(year, tz), _local_day_start(year + 1, tz))
    wall = (_local_day_start(year, timezone.utc), _local_day_start(year + 1, timezone.utc))
    return real, wall


class _LocalClock:
    def __init__(self, tz: tzinfo | None) -> None:
        self._tz = tz
        self._offsets: dict[int, int] = {}

    def offset(self, ts: int) -> int:
        slot = ts // _OFFSET_STEP
        found = self._offsets.get(slot)
        if found is None:
            moment = datetime.fromtimestamp(slot * _OFFSET_STEP, tz=timezone.utc).astimezone(self._tz)
            delta = moment.utcoffset()
            found = int(delta.total_seconds()) if delta is not None else 0
            self._offsets[slot] = found
        return found


def public_title(title: str | None) -> str | None:
    """Название чата без номера телефона. ``None``, если кроме номера ничего нет."""
    cleaned = " ".join(_PHONE_RE.sub(" ", _TITLE_PREFIX_RE.sub("", (title or "").strip())).split()).strip(" ()-–—,;:·")
    return cleaned if any(ch.isalpha() for ch in cleaned) else None


def _count_emoji(text: str, counter: Counter[str]) -> None:
    for raw in _EMOJI_RE.findall(_SKIN_TONES.sub("", text)):
        counter[raw + "\ufe0f" if _TEXT_STYLE_EMOJI.match(raw) else raw] += 1


def _longest_streak(days: list[int]) -> tuple[int, int]:
    """Длина самой долгой серии дней с перепиской и номер её первого дня."""
    best = best_start = run = 0
    for index, count in enumerate(days):
        run = run + 1 if count else 0
        if run > best:
            best, best_start = run, index - run + 1
    return best, best_start


def available_years(db: ArchiveDB, *, tz: tzinfo | None = None) -> list[dict[str, int]]:
    """Годы, за которые есть переписка, от новых к старым."""
    span = db.get_message_time_span(_local_day_start(FIRST_YEAR, timezone.utc))
    if span is None:
        return []
    first = datetime.fromtimestamp(span[0], tz=timezone.utc).year - 1
    # Сообщения «из будущего» бывают только от битой даты, они не должны ломать остальные годы.
    this_year = date.today().year
    last = this_year + 1 if span[1] > _local_day_start(this_year + 1, timezone.utc) else (
        datetime.fromtimestamp(span[1], tz=timezone.utc).year + 1
    )
    years = []
    for year in range(last, max(first, FIRST_YEAR) - 1, -1):
        real, wall = _year_bounds(year, tz)
        count = db.count_messages_between(
            real, wall, wall_sources=WALL_CLOCK_SOURCES, skipped_types=SKIPPED_TYPES
        )
        if count:
            years.append({"year": year, "messages": count})
    return years


def default_year(years: list[dict[str, int]], today: date | None = None) -> int | None:
    """В декабре подводим итоги этого года, в остальное время прошедшего."""
    if not years:
        return None
    today = today or date.today()
    newest_wanted = today.year if today.month == 12 else today.year - 1
    past = [item["year"] for item in years if item["year"] <= newest_wanted]
    return past[0] if past else years[-1]["year"]


def compute_year_summary(
    db: ArchiveDB,
    year: int,
    *,
    include_names: bool = False,
    tz: tzinfo | None = None,
) -> dict[str, Any]:
    clock = _LocalClock(tz)
    real, wall = _year_bounds(year, tz)
    year_start = date(year, 1, 1)
    year_start_sec = _local_day_start(year, timezone.utc)
    days = [0] * (366 if calendar.isleap(year) else 365)
    hours = [0] * 24
    chats: Counter[int] = Counter()
    sources: Counter[str] = Counter()
    media: Counter[str] = Counter()
    emoji: Counter[str] = Counter()
    characters = 0

    for chat_id, ts, source, is_wall, media_json, text in db.iter_messages_between(
        real, wall, wall_sources=WALL_CLOCK_SOURCES, skipped_types=SKIPPED_TYPES
    ):
        seconds = ts - year_start_sec + (0 if is_wall else clock.offset(ts))
        days[seconds // 86400] += 1
        hours[seconds % 86400 // 3600] += 1
        chats[chat_id] += 1
        sources[source] += 1
        if media_json:
            media.update(str(item.get("kind") or "other") for item in json.loads(media_json))
        if text:
            characters += len(text)
            if not text.isascii():
                _count_emoji(text, emoji)

    total = sum(days)
    streak, streak_start = _longest_streak(days)
    peak = max(range(len(days)), key=days.__getitem__) if total else None

    months = [0] * 12
    weekdays = [0] * 7
    for index, count in enumerate(days):
        day = year_start + timedelta(days=index)
        months[day.month - 1] += count
        weekdays[day.weekday()] += count

    # Объединённые чаты одного человека считаем одной перепиской.
    groups: Counter[str] = Counter()
    info: dict[str, tuple[str | None, str]] = {}
    chat_info = db.get_chat_group_info()
    for chat_id, count in chats.items():
        key, title, kind = chat_info.get(chat_id, (f"c:{chat_id}", None, "personal"))
        groups[key] += count
        info[key] = (title, kind)
    people = [
        {
            "messages": count,
            "share": round(count / total, 4),
            "is_group": info[key][1] != "personal",
            "name": public_title(info[key][0]) if include_names else None,
        }
        for key, count in sorted(groups.items(), key=lambda item: (-item[1], item[0]))[:TOP_PEOPLE]
    ]

    custom = db.get_custom_platform_map()
    previous_real, previous_wall = _year_bounds(year - 1, tz)
    return {
        "year": year,
        "total": total,
        "previous_total": db.count_messages_between(
            previous_real, previous_wall, wall_sources=WALL_CLOCK_SOURCES, skipped_types=SKIPPED_TYPES
        ),
        "days": days,
        "active_days": sum(1 for count in days if count),
        "months": months,
        "weekdays": weekdays,
        "hours": hours,
        "peak_day": {
            "date": (year_start + timedelta(days=peak)).isoformat(),
            "messages": days[peak],
        }
        if peak is not None
        else None,
        "streak": {
            "days": streak,
            "from": (year_start + timedelta(days=streak_start)).isoformat(),
            "to": (year_start + timedelta(days=streak_start + streak - 1)).isoformat(),
        }
        if streak
        else None,
        "chats": len(groups),
        "people": people,
        "names_included": bool(include_names),
        "media": dict(media.most_common()),
        "emoji": [
            {"emoji": symbol, "count": count}
            for symbol, count in sorted(emoji.items(), key=lambda item: (-item[1], item[0]))[:TOP_EMOJI]
        ],
        "characters": characters,
        "book_pages": -(-characters // CHARS_PER_PAGE),
        "sources": [
            {"label": get_platform_meta(source, custom).display_name, "messages": count}
            for source, count in sources.most_common()
        ],
    }
