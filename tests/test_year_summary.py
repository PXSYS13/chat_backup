"""Итоги года: границы года, местное время, скрытые имена и телефоны."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path

import pytest

from chatbk.core.db import ArchiveDB
from chatbk.core.merge import merge_chats
from chatbk.core.models import ChatInfo, MediaItem, Message, MessageType
from chatbk.core.year_summary import (
    available_years,
    compute_year_summary,
    default_year,
    public_title,
)
from chatbk.web.server import ChatBKServer

MSK = timezone(timedelta(hours=3))
UTC = timezone.utc


class SummerTime(tzinfo):
    """Пояс +1 зимой и +2 с апреля по сентябрь, без системной базы поясов."""

    def utcoffset(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=2 if dt is not None and 4 <= dt.month <= 9 else 1)

    def dst(self, dt: datetime | None) -> timedelta:
        return self.utcoffset(dt) - timedelta(hours=1)

    def tzname(self, dt: datetime | None) -> str:
        return "test"


class Archive:
    def __init__(self, db: ArchiveDB) -> None:
        self.db = db
        self._n = 0

    def chat(self, title: str, source: str = "telegram", kind: str = "personal") -> tuple[int, str]:
        return self.db.upsert_chat(ChatInfo(source=source, external_id=title, title=title, chat_type=kind)), source

    def say(self, chat: tuple[int, str], when: datetime, text: str = "привет", **extra) -> None:
        self._n += 1
        chat_id, source = chat
        msg = Message(
            source=source, chat_id=str(chat_id), msg_id=str(self._n), timestamp_utc=when,
            author=extra.pop("author", "Анна Петрова"), text=text, **extra,
        )
        self.db.insert_messages_batch(chat_id, [(msg, f"h{self._n}")])


@pytest.fixture
def archive(tmp_path: Path):
    db = ArchiveDB(tmp_path / "chatbk.db")
    yield Archive(db)
    db.close()


def test_year_border_follows_local_time(archive: Archive) -> None:
    chat = archive.chat("Мама")
    archive.say(chat, datetime(2025, 12, 31, 20, 59, tzinfo=UTC))  # 23:59 в Москве, ещё 2025
    archive.say(chat, datetime(2025, 12, 31, 21, 0, tzinfo=UTC))  # 00:00, уже 2026
    archive.say(chat, datetime(2026, 12, 31, 20, 59, tzinfo=UTC))  # 23:59, последний миг 2026

    summary = compute_year_summary(archive.db, 2026, tz=MSK)
    assert summary["total"] == 2
    assert (summary["days"][0], summary["days"][-1]) == (1, 1)
    assert (summary["hours"][0], summary["hours"][23]) == (1, 1)
    assert summary["previous_total"] == 1
    assert available_years(archive.db, tz=MSK) == [
        {"year": 2026, "messages": 2},
        {"year": 2025, "messages": 1},
    ]


def test_clock_time_without_zone_is_not_shifted(archive: Archive) -> None:
    """WhatsApp пишет время с часов телефона. Второй перевод увёл бы 23:30 в новый год."""
    chat = archive.chat("Папа", source="whatsapp")
    archive.say(chat, datetime(2026, 12, 31, 23, 30, tzinfo=UTC))
    # Пояс указан при импорте: в базе точный момент, его переводим.
    archive.say(chat, datetime(2026, 6, 1, 9, 0, tzinfo=UTC), source_tz="+03:00")

    summary = compute_year_summary(archive.db, 2026, tz=MSK)
    assert summary["total"] == 2
    assert summary["hours"][23] == 1
    assert summary["hours"][12] == 1
    assert [item["year"] for item in available_years(archive.db, tz=MSK)] == [2026]


def test_broken_dates_do_not_hide_real_years(archive: Archive) -> None:
    chat = archive.chat("Мама")
    archive.say(chat, datetime(1970, 1, 1, tzinfo=UTC))
    archive.say(chat, datetime(2024, 6, 1, tzinfo=UTC))
    archive.say(chat, datetime(9999, 12, 31, 23, 59, tzinfo=UTC))
    assert available_years(archive.db, tz=MSK) == [{"year": 2024, "messages": 1}]


def test_daylight_saving_is_applied_per_day(archive: Archive) -> None:
    chat = archive.chat("Мама")
    archive.say(chat, datetime(2026, 1, 10, 10, 0, tzinfo=UTC))
    archive.say(chat, datetime(2026, 7, 10, 10, 0, tzinfo=UTC))
    hours = compute_year_summary(archive.db, 2026, tz=SummerTime())["hours"]
    assert (hours[11], hours[12]) == (1, 1)


def test_numbers_streak_media_and_emoji(archive: Archive) -> None:
    mama = archive.chat("Мама")
    work = archive.chat("Работа", kind="group")
    for day in (1, 2, 3, 10):
        archive.say(mama, datetime(2024, 2, 27, 12, tzinfo=UTC) + timedelta(days=day), "ок 👍🏽")
    archive.say(work, datetime(2024, 2, 29, 12, tzinfo=UTC), "👍 ❤ ❤️ 👨‍👩‍👧 🇰🇬 (c) 100%")
    photos = [MediaItem(kind="photo", filename=f"{i}.jpg", missing=True) for i in range(3)]
    archive.say(work, datetime(2024, 2, 29, 13, tzinfo=UTC), "", type=MessageType.MEDIA, media=photos)
    archive.say(work, datetime(2024, 2, 29, 14, tzinfo=UTC), "вошёл в чат", type=MessageType.SYSTEM)

    s = compute_year_summary(archive.db, 2024, tz=UTC)
    assert s["total"] == 6 == sum(s["days"]) == sum(s["months"]) == sum(s["hours"]) == sum(s["weekdays"])
    assert len(s["days"]) == 366
    assert s["active_days"] == 4
    assert s["peak_day"] == {"date": "2024-02-29", "messages": 3}
    assert s["streak"] == {"days": 3, "from": "2024-02-28", "to": "2024-03-01"}
    assert s["media"] == {"photo": 3}
    assert s["chats"] == 2
    assert [(p["messages"], p["is_group"]) for p in s["people"]] == [(4, False), (2, True)]
    assert {e["emoji"]: e["count"] for e in s["emoji"]} == {"👍": 5, "❤️": 2, "👨‍👩‍👧": 1, "🇰🇬": 1}


def test_merged_chats_are_one_person(archive: Archive) -> None:
    first, second = archive.chat("Мама"), archive.chat("Мама WhatsApp", source="whatsapp")
    for chat in (first, second):
        archive.say(chat, datetime(2026, 5, 5, 12, tzinfo=UTC))
    merge_chats(archive.db, [first[0], second[0]], "Мама")
    s = compute_year_summary(archive.db, 2026, include_names=True, tz=UTC)
    assert s["chats"] == 1
    assert [(p["name"], p["messages"], p["share"]) for p in s["people"]] == [("Мама", 2, 1.0)]


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Мама", "Мама"),
        ("+7 912 345-67-89", None),
        ("8(912)3456789", None),
        ("+996\u00a0555\u00a0123\u2011456", None),
        ("Сантехник +7 912 345-67-89", "Сантехник"),
        ("Сантехник (89123456789)", "Сантехник"),
        ("Чат WhatsApp с Даша", "Даша"),
        ("Чат WhatsApp с +7 912 345-67-89", None),
        ("Выпуск 2014", "Выпуск 2014"),
        ("", None),
        (None, None),
    ],
)
def test_public_title_never_contains_a_phone(title: str | None, expected: str | None) -> None:
    assert public_title(title) == expected


@pytest.mark.parametrize(
    ("today", "expected"),
    [(date(2026, 12, 1), 2026), (date(2027, 1, 5), 2026), (date(2026, 11, 30), 2025), (date(2020, 3, 1), 2024)],
)
def test_default_year(today: date, expected: int) -> None:
    years = [{"year": y, "messages": 1} for y in (2026, 2025, 2024)]
    assert default_year(years, today) == expected
    assert default_year([], today) is None


def test_api_hides_names_until_asked(tmp_path: Path) -> None:
    server = ChatBKServer(data_dir=tmp_path / "data", host="127.0.0.1", port=0)
    try:
        base = server.start_background()

        def get(query: str = "") -> tuple[int, str]:
            try:
                with urllib.request.urlopen(f"{base}/api/year-summary{query}", timeout=15) as resp:
                    return resp.status, resp.read().decode("utf-8")
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read().decode("utf-8")

        assert json.loads(get()[1]) == {"years": [], "summary": None}

        archive = Archive(server.db)
        for title in ("Анна Петрова", "+7 912 345-67-89", "Сантехник 8 (999) 111-22-33"):
            archive.say(archive.chat(title), datetime(2026, 3, 3, 12, tzinfo=UTC), "Анна, звони +7 912 345-67-89")

        status, body = get("?year=2026")
        assert status == 200
        assert json.loads(body)["summary"]["names_included"] is False
        for secret in ("Анна", "Петрова", "Сантехник", "912", "999", "звони"):
            assert secret not in body

        named = get("?year=2026&names=1")[1]
        assert "Анна Петрова" in named and "Сантехник" in named
        assert "912" not in named and "999" not in named

        assert get("?year=1999")[0] == 404
    finally:
        server.shutdown()
