"""Comprehensive tests for Stage 1: canonical models, base parser, and WhatsAppParser."""

from __future__ import annotations

import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

from chatbk.core.models import (
    ChatInfo,
    MediaItem,
    Message,
    MessageType,
    ParseWarning,
    Reaction,
    Source,
    TextEntity,
)
from chatbk.parsers.base import (
    ExportFormatError,
    ParserRegistry,
    ParseSession,
    get_default_registry,
)
from chatbk.parsers.whatsapp import WhatsAppParser


# ---------------------------------------------------------------------------
# Canonical Models & Base Parser Tests
# ---------------------------------------------------------------------------


def test_models_serialization_roundtrip() -> None:
    ent = TextEntity(type="text_link", offset=0, length=4, extra={"href": "https://example.com"})
    assert TextEntity.from_dict(ent.to_dict()) == ent

    media = MediaItem(
        kind="photo",
        filename="img.jpg",
        source_path="photos/img.jpg",
        mime_type="image/jpeg",
        width=1920,
        height=1080,
        size_bytes=12345,
    )
    assert MediaItem.from_dict(media.to_dict()) == media

    react = Reaction(emoji="🔥", count=2, authors=["Дава", "Мама"])
    assert Reaction.from_dict(react.to_dict()) == react

    assert str(Source.WHATSAPP) == "whatsapp"
    assert str(Source.TELEGRAM) == "telegram"
    assert str(MessageType.MEDIA) == "media"

    naive_dt = datetime(2026, 12, 6, 10, 0, 0)
    msg = Message(
        source=Source.WHATSAPP,
        chat_id="wa:1",
        msg_id="wa-1",
        timestamp_utc=naive_dt,
        type="text",  # type: ignore[arg-type]
    )
    assert msg.source == "whatsapp"
    assert msg.type is MessageType.TEXT
    assert msg.timestamp_utc.tzinfo == timezone.utc


def test_parse_session_calls_close_cb_once() -> None:
    closed_count = 0

    def _close() -> None:
        nonlocal closed_count
        closed_count += 1

    with ParseSession(iter([]), close_cb=_close) as session:
        assert list(session) == []
    session.close()
    assert closed_count == 1


def test_default_registry_detects_whatsapp(wa_android_ru_dir: Path, wa_invalid_txt: Path) -> None:
    registry = get_default_registry()
    assert isinstance(registry, ParserRegistry)
    assert registry.get("whatsapp") is not None
    detected = registry.detect(wa_android_ru_dir)
    assert isinstance(detected, WhatsAppParser)
    assert registry.detect(wa_invalid_txt) is None


# ---------------------------------------------------------------------------
# Android RU Fixture Tests
# ---------------------------------------------------------------------------


def test_android_ru_full_features(wa_android_ru_dir: Path) -> None:
    parser = WhatsAppParser()
    assert parser.can_parse(wa_android_ru_dir) is True

    progress_events: list[tuple[int, int | None, str]] = []
    with parser.parse(
        wa_android_ru_dir,
        progress_cb=lambda cur, tot, msg: progress_events.append((cur, tot, msg)),
    ) as session:
        parsed_chats = list(session)
        assert len(parsed_chats) == 1
        pc = parsed_chats[0]
        assert pc.chat.source == Source.WHATSAPP.value
        assert pc.chat.title == "Мама"
        assert pc.chat.chat_type == "personal"
        assert set(pc.chat.participants) == {"Мама", "Дава"}

        messages = list(pc.messages)
        assert len(messages) == 17
        assert len(progress_events) >= 2

        # 0: Encryption banner (BOM + LRM stripped, system, no author)
        m0 = messages[0]
        assert m0.type is MessageType.SYSTEM
        assert m0.author == ""
        assert m0.timestamp_utc == datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)
        assert "\ufeff" not in m0.text and "\u200e" not in m0.text

        # 1: Multiline with blank line, NBSP normalized, ZWJ emoji preserved
        m1 = messages[1]
        assert m1.type is MessageType.TEXT
        assert m1.author == "Мама"
        assert "\u00a0" not in m1.text
        assert "👨‍👩‍👧‍👦" in m1.text
        assert m1.text == "Привет! Как дела? 👨‍👩‍👧‍👦\nНадеюсь, всё хорошо.\n\nПозвони вечером, пожалуйста!"

        # 2: URL link entity
        m2 = messages[2]
        assert m2.type is MessageType.TEXT
        assert len(m2.entities) == 1
        ent = m2.entities[0]
        assert ent.type == "link"
        assert m2.text[ent.offset : ent.offset + ent.length] == "https://example.com/trip"

        # 3: Photo attachment with multiline caption + readable stream
        m3 = messages[3]
        assert m3.type is MessageType.MEDIA
        assert m3.text == "Вот фото с прогулки\nВторая строка подписи"
        assert len(m3.media) == 1
        photo = m3.media[0]
        assert photo.kind == "photo"
        assert photo.filename == "IMG-20261206-WA0001.jpg"
        assert photo.missing is False
        assert photo.source_path is not None
        assert pc.media_opener is not None
        with pc.media_opener(photo.source_path) as fp:  # type: ignore[union-attr]
            assert fp.read(2) == b"\xff\xd8"

        # 4: Voice message
        m4 = messages[4]
        assert m4.type is MessageType.MEDIA
        assert m4.media[0].kind == "voice"
        assert m4.media[0].missing is False

        # 5: Sticker (.webp)
        m5 = messages[5]
        assert m5.type is MessageType.STICKER
        assert m5.media[0].kind == "sticker"
        assert m5.media[0].missing is False

        # 6 & 7: Omitted media markers
        m6 = messages[6]
        assert m6.type is MessageType.MEDIA
        assert m6.media[0].missing is True
        assert m6.media[0].missing_reason == "медиа не экспортировано"

        m7 = messages[7]
        assert m7.type is MessageType.MEDIA
        assert m7.media[0].kind == "photo"
        assert m7.media[0].missing is True
        assert m7.media[0].missing_reason == "медиа не экспортировано"

        # 8: Referenced file missing from export folder
        m8 = messages[8]
        assert m8.type is MessageType.MEDIA
        assert m8.media[0].kind == "document"
        assert m8.media[0].filename == "DOC-missing.pdf"
        assert m8.media[0].missing is True
        assert m8.media[0].missing_reason == "файл не найден в экспорте"

        # 9 & 10: Deleted messages (both RU variants)
        assert messages[9].type is MessageType.DELETED
        assert messages[10].type is MessageType.DELETED

        # 11: Location
        m11 = messages[11]
        assert m11.type is MessageType.LOCATION
        assert m11.extra["location"]["latitude"] == pytest.approx(55.7558)
        assert m11.extra["location"]["longitude"] == pytest.approx(37.6173)

        # 12: Contact (.vcf)
        m12 = messages[12]
        assert m12.type is MessageType.CONTACT
        assert m12.media[0].kind == "contact"
        assert m12.media[0].missing is False
        assert m12.extra["contact"]["name"] == "Алексей Смирнов"
        with pc.media_opener(m12.media[0].source_path) as fp:  # type: ignore[arg-type,union-attr]
            assert b"BEGIN:VCARD" in fp.read()

        # 13: Poll
        m13 = messages[13]
        assert m13.type is MessageType.POLL
        poll = m13.extra["poll"]
        assert poll["question"] == "Что приготовим на ужин?"
        assert poll["options"] == [
            {"text": "Борщ", "voters": 2},
            {"text": "Плов", "voters": 1},
            {"text": "Салат", "voters": 0},
        ]

        # 14: Missed voice call (system)
        assert messages[14].type is MessageType.SYSTEM
        assert "Пропущенный голосовой звонок" in messages[14].text

        # 15: Edited message marker
        m15 = messages[15]
        assert m15.type is MessageType.TEXT
        assert m15.text == "Жду вас в 19:00"
        assert m15.edited == m15.timestamp_utc
        assert m15.extra.get("edited_marker") is True

        # 16: Disambiguating DMY date (13.12.2026)
        assert messages[16].timestamp_utc == datetime(2026, 12, 13, 18, 30, tzinfo=timezone.utc)


def test_stable_external_id_across_txt_dir_and_zip(wa_android_ru_dir: Path, tmp_path: Path) -> None:
    parser = WhatsAppParser()
    txt_file = wa_android_ru_dir / "Чат WhatsApp с Мама.txt"

    # Build a zip copy of the same chat
    zip_copy = tmp_path / "Чат WhatsApp с Мама.zip"
    with zipfile.ZipFile(zip_copy, "w") as zf:
        zf.write(txt_file, arcname="_chat.txt")

    ids: list[str] = []
    for src in (wa_android_ru_dir, txt_file, zip_copy):
        with parser.parse(src) as session:
            pc = next(iter(session))
            assert pc.chat.title == "Мама"
            ids.append(pc.chat.external_id)

    assert ids[0] == ids[1] == ids[2]
    assert ids[0].startswith("wa:")


# ---------------------------------------------------------------------------
# Android EN Fixture Tests (12h AM/PM + U+202F + Monotonic Ambiguous Dates)
# ---------------------------------------------------------------------------


def test_android_en_monotonic_ambiguous_dates_and_12h(wa_android_en_dir: Path) -> None:
    parser = WhatsAppParser()
    assert parser.can_parse(wa_android_en_dir) is True

    with parser.parse(wa_android_en_dir) as session:
        pc = next(iter(session))
        assert pc.chat.title == "Alice Smith"
        messages = list(pc.messages)
        assert len(messages) == 12

        # All date numbers in android_en are <= 12 (1/10/25..1/12/25 -> 2/1/25).
        # Only MDY is chronologically monotonic; DMY jumps backward from Dec 1 to Jan 2!
        assert messages[0].timestamp_utc == datetime(2025, 1, 10, 0, 15, tzinfo=timezone.utc)
        assert messages[0].type is MessageType.SYSTEM

        # 12:20 a.m. -> 00:20, 9:10 AM -> 09:10, 12:00 PM -> 12:00, 2:30 p.m. -> 14:30
        assert messages[1].timestamp_utc == datetime(2025, 1, 10, 0, 20, tzinfo=timezone.utc)
        assert messages[2].timestamp_utc == datetime(2025, 1, 10, 9, 10, tzinfo=timezone.utc)
        assert messages[3].timestamp_utc == datetime(2025, 1, 10, 12, 0, tzinfo=timezone.utc)
        assert messages[4].timestamp_utc == datetime(2025, 1, 11, 14, 30, tzinfo=timezone.utc)

        # Attachment with multiline caption
        assert messages[4].type is MessageType.MEDIA
        assert messages[4].text == "Check out this view\nLine 2 of caption"
        assert messages[4].media[0].missing is False
        assert pc.media_opener is not None
        with pc.media_opener(messages[4].media[0].source_path) as fp:  # type: ignore[arg-type,union-attr]
            assert fp.read(2) == b"\xff\xd8"

        # Omitted media
        assert messages[5].media[0].missing is True
        assert messages[5].media[0].missing_reason == "медиа не экспортировано"
        assert messages[6].media[0].kind == "video"
        assert messages[6].media[0].missing_reason == "медиа не экспортировано"

        # Deleted, Location, Poll
        assert messages[7].type is MessageType.DELETED
        assert messages[8].type is MessageType.LOCATION
        assert messages[8].extra["location"]["latitude"] == pytest.approx(40.7128)
        assert messages[8].extra["location"]["longitude"] == pytest.approx(-74.0060)
        assert messages[9].type is MessageType.POLL
        assert messages[9].extra["poll"]["question"] == "Coffee or Tea?"
        assert messages[9].extra["poll"]["options"] == [
            {"text": "Coffee", "voters": 3},
            {"text": "Tea", "voters": 1},
        ]

        # Month rollover verified as Feb 1, 2025
        assert messages[10].timestamp_utc == datetime(2025, 2, 1, 8, 45, tzinfo=timezone.utc)
        assert messages[11].type is MessageType.SYSTEM


# ---------------------------------------------------------------------------
# iOS RU ZIP Fixture Tests (Cyrillic, NFD/NFC, U+200E, __MACOSX)
# ---------------------------------------------------------------------------


def test_ios_ru_zip_cyrillic_nfd_and_bidi(wa_ios_ru_zip: Path) -> None:
    parser = WhatsAppParser()
    assert parser.can_parse(wa_ios_ru_zip) is True

    with parser.parse(wa_ios_ru_zip) as session:
        pc = next(iter(session))
        assert pc.chat.title == "Даша"
        assert set(pc.chat.participants) == {"Даша", "Дава"}

        messages = list(pc.messages)
        assert len(messages) == 8

        # Encryption banner prefixed with chat title on iOS -> SYSTEM with author=""
        assert messages[0].type is MessageType.SYSTEM
        assert messages[0].author == ""
        assert messages[0].timestamp_utc == datetime(2026, 12, 6, 14, 0, 0, tzinfo=timezone.utc)

        # NFD + mixed-case Cyrillic filename inside ZIP matched cleanly!
        m1 = messages[1]
        assert m1.type is MessageType.MEDIA
        assert m1.text == "Посмотри на ёлку!"
        assert m1.media[0].kind == "photo"
        assert m1.media[0].missing is False
        assert m1.media[0].source_path is not None
        assert pc.media_opener is not None
        with pc.media_opener(m1.media[0].source_path) as fp:  # type: ignore[union-attr]
            assert b"JFIF-IOS-RU" in fp.read()

        # Case-insensitive Cyrillic PDF matched cleanly!
        m2 = messages[2]
        assert m2.type is MessageType.MEDIA
        assert m2.media[0].kind == "document"
        assert m2.media[0].missing is False
        with pc.media_opener(m2.media[0].source_path) as fp:  # type: ignore[arg-type,union-attr]
            assert fp.read().startswith(b"%PDF-1.4")

        # Missing attachment from zip
        m3 = messages[3]
        assert m3.type is MessageType.MEDIA
        assert m3.media[0].kind == "video"
        assert m3.media[0].missing is True
        assert m3.media[0].missing_reason == "файл не найден в экспорте"

        # Omitted audio & sticker
        assert messages[4].media[0].kind == "voice"
        assert messages[4].media[0].missing_reason == "медиа не экспортировано"
        assert messages[5].type is MessageType.STICKER
        assert messages[5].media[0].kind == "sticker"
        assert messages[5].media[0].missing_reason == "медиа не экспортировано"

        # Multiline text
        assert messages[6].text == "Очень красиво!\nУвидимся завтра."
        assert "\u200e" not in messages[6].text

        # Missed video call with iOS author
        assert messages[7].type is MessageType.SYSTEM


# ---------------------------------------------------------------------------
# iOS EN Fixture Tests
# ---------------------------------------------------------------------------


def test_ios_en_full(wa_ios_en_dir: Path) -> None:
    parser = WhatsAppParser()
    assert parser.can_parse(wa_ios_en_dir) is True

    with parser.parse(wa_ios_en_dir) as session:
        pc = next(iter(session))
        messages = list(pc.messages)
        assert len(messages) == 11

        assert messages[0].type is MessageType.SYSTEM
        assert messages[1].text == "Hello from iOS EN!\nSecond line here."
        assert messages[1].timestamp_utc == datetime(2026, 12, 6, 14, 6, 10, tzinfo=timezone.utc)

        # Attached photo
        assert messages[2].type is MessageType.MEDIA
        assert messages[2].text == "Sunset photo!"
        assert messages[2].media[0].missing is False
        assert pc.media_opener is not None
        with pc.media_opener(messages[2].media[0].source_path) as fp:  # type: ignore[arg-type,union-attr]
            assert fp.read(2) == b"\xff\xd8"

        # All omitted EN media types
        assert messages[3].media[0].kind == "photo"
        assert messages[4].media[0].kind == "video"  # GIF omitted
        assert messages[5].media[0].kind == "document"
        assert messages[6].type is MessageType.STICKER
        assert messages[6].media[0].kind == "sticker"
        assert messages[7].type is MessageType.CONTACT
        assert messages[7].media[0].kind == "contact"
        for idx in range(3, 8):
            assert messages[idx].media[0].missing is True
            assert messages[idx].media[0].missing_reason == "медиа не экспортировано"

        # Deleted, Missed call, Edited + MDY date verification
        assert messages[8].type is MessageType.DELETED
        assert messages[9].type is MessageType.SYSTEM
        assert messages[10].text == "See you next week!"
        assert messages[10].edited == messages[10].timestamp_utc
        assert messages[10].timestamp_utc == datetime(2026, 12, 13, 9, 0, 5, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Date Auto-Detection & Edge Cases
# ---------------------------------------------------------------------------


def test_date_autodetect_iso_ymd(tmp_path: Path) -> None:
    txt = tmp_path / "WhatsApp Chat with ISO.txt"
    txt.write_text(
        "2026-03-01, 08:00 - Alice: First\n"
        "2026-03-02, 09:30:15 - Bob: Second\n",
        encoding="utf-8",
    )
    parser = WhatsAppParser()
    with parser.parse(txt) as session:
        msgs = list(next(iter(session)).messages)
    assert msgs[0].timestamp_utc == datetime(2026, 3, 1, 8, 0, 0, tzinfo=timezone.utc)
    assert msgs[1].timestamp_utc == datetime(2026, 3, 2, 9, 30, 15, tzinfo=timezone.utc)


def test_date_autodetect_dot_tie_breaks_to_dmy(tmp_path: Path) -> None:
    txt = tmp_path / "Чат WhatsApp с Тест.txt"
    txt.write_text(
        "01.02.2026, 10:00 - Иван: Привет\n"
        "01.03.2026, 11:00 - Петя: Через месяц\n",
        encoding="utf-8",
    )
    parser = WhatsAppParser()
    with parser.parse(txt) as session:
        pc = next(iter(session))
        msgs = list(pc.messages)
    assert msgs[0].timestamp_utc == datetime(2026, 2, 1, 10, 0, tzinfo=timezone.utc)
    assert msgs[1].timestamp_utc == datetime(2026, 3, 1, 11, 0, tzinfo=timezone.utc)
    assert any(w.code == "ambiguous_date_format" for w in pc.warnings)


def test_date_autodetect_slash_monotonic_dmy(tmp_path: Path) -> None:
    txt = tmp_path / "WhatsApp Chat with UK.txt"
    txt.write_text(
        "10/01/25, 10:00 - Liam: Day 10\n"
        "11/01/25, 11:00 - Emma: Day 11\n"
        "12/01/25, 12:00 - Liam: Day 12\n"
        "01/02/25, 09:00 - Emma: Feb 1\n",
        encoding="utf-8",
    )
    parser = WhatsAppParser()
    with parser.parse(txt) as session:
        msgs = list(next(iter(session)).messages)
    assert [m.timestamp_utc.date() for m in msgs] == [
        datetime(2025, 1, 10).date(),
        datetime(2025, 1, 11).date(),
        datetime(2025, 1, 12).date(),
        datetime(2025, 2, 1).date(),
    ]


def test_group_chat_detection_and_txt_document_attachment(tmp_path: Path) -> None:
    export_dir = tmp_path / "Семья"
    export_dir.mkdir()
    (export_dir / "notes.txt").write_text("Список дел:\n1. Купить торт\n", encoding="utf-8")
    (export_dir / "_chat.txt").write_text(
        "[06.12.2026, 12:00:00] Иван создал(а) группу «Семья»\n"
        "[06.12.2026, 12:01:00] Иван добавил(а) Машу\n"
        "[06.12.2026, 12:02:00] Иван: <прикреплено: notes.txt>\n"
        "[06.12.2026, 12:03:00] Маша: Спасибо!\n"
        "[06.12.2026, 12:04:00] Петя: Привет всем!\n"
        "[06.12.2026, 12:05:00] Иван изменил(а) тему группы на «Семья 2026»\n"
        "[06.12.2026, 12:06:00] Петя вышел\n",
        encoding="utf-8",
    )
    parser = WhatsAppParser()
    with parser.parse(export_dir) as session:
        pc = next(iter(session))
        assert pc.chat.title == "Семья"
        assert pc.chat.chat_type == "group"
        assert set(pc.chat.participants) == {"Иван", "Маша", "Петя"}
        msgs = list(pc.messages)
        assert msgs[0].type is MessageType.SYSTEM
        assert msgs[1].type is MessageType.SYSTEM
        assert msgs[2].type is MessageType.MEDIA
        assert msgs[2].media[0].filename == "notes.txt"
        assert msgs[2].media[0].missing is False
        assert pc.media_opener is not None
        with pc.media_opener(msgs[2].media[0].source_path) as fp:  # type: ignore[arg-type,union-attr]
            assert "Купить торт".encode("utf-8") in fp.read()
        assert msgs[5].type is MessageType.SYSTEM
        assert msgs[6].type is MessageType.SYSTEM


def test_does_not_hijack_telegram_export_dir(tmp_path: Path) -> None:
    tg_dir = tmp_path / "tg_export"
    (tg_dir / "files").mkdir(parents=True)
    (tg_dir / "result.json").write_text('{"name":"Test","type":"personal_chat","id":1,"messages":[]}', encoding="utf-8")
    (tg_dir / "files" / "random.txt").write_text("06.12.2026, 10:00 - A: hi\n", encoding="utf-8")
    parser = WhatsAppParser()
    assert parser.can_parse(tg_dir) is False


# ---------------------------------------------------------------------------
# Error Handling Tests
# ---------------------------------------------------------------------------


def test_invalid_inputs_raise_russian_export_format_error(
    wa_invalid_txt: Path,
    tmp_path: Path,
) -> None:
    parser = WhatsAppParser()

    # 1. Invalid text file
    assert parser.can_parse(wa_invalid_txt) is False
    with pytest.raises(ExportFormatError) as exc_info:
        parser.parse(wa_invalid_txt)
    assert exc_info.value.guide_key == "whatsapp"
    assert "WhatsApp" in exc_info.value.user_message

    # 2. Corrupt ZIP
    bad_zip = tmp_path / "broken.zip"
    bad_zip.write_bytes(b"not a zip file at all")
    assert parser.can_parse(bad_zip) is False
    with pytest.raises(ExportFormatError) as exc_zip:
        parser.parse(bad_zip)
    assert exc_zip.value.guide_key == "whatsapp"

    # 3. ZIP without .txt
    empty_zip = tmp_path / "empty.zip"
    with zipfile.ZipFile(empty_zip, "w") as zf:
        zf.writestr("photo.jpg", b"\xff\xd8\xff\xd9")
    assert parser.can_parse(empty_zip) is False
    with pytest.raises(ExportFormatError) as exc_empty:
        parser.parse(empty_zip)
    assert exc_empty.value.guide_key == "whatsapp"

    # 4. Non-existent path
    missing = tmp_path / "does_not_exist.txt"
    assert parser.can_parse(missing) is False
    with pytest.raises(ExportFormatError) as exc_missing:
        parser.parse(missing)
    assert exc_missing.value.guide_key == "whatsapp"


def test_nested_zip_and_windows_handle_release(tmp_path: Path) -> None:
    nested_zip = tmp_path / "archive_export.zip"
    with zipfile.ZipFile(nested_zip, "w") as zf:
        zf.writestr(
            "Чат WhatsApp с Коллеги/_chat.txt",
            "[15/03/2026, 10:00:00] Олег: <прикреплено: report.pdf>\nОтчёт готов\n",
        )
        zf.writestr("Чат WhatsApp с Коллеги/report.pdf", b"%PDF-1.7 nested")

    parser = WhatsAppParser()
    with parser.parse(nested_zip) as session:
        pc = next(iter(session))
        assert pc.chat.title == "Коллеги"
        msgs = list(pc.messages)
        assert len(msgs) == 1
        assert msgs[0].timestamp_utc == datetime(2026, 3, 15, 10, 0, 0, tzinfo=timezone.utc)
        assert msgs[0].media[0].missing is False
        assert pc.media_opener is not None
        with pc.media_opener(msgs[0].media[0].source_path) as fp:  # type: ignore[arg-type,union-attr]
            assert fp.read() == b"%PDF-1.7 nested"

    # On Windows, unlinking succeeds only if ParseSession properly closed the ZipFile handle
    nested_zip.unlink()
    assert not nested_zip.exists()


def test_cyrillic_deep_path_and_mm_dd_yyyy(tmp_path: Path) -> None:
    deep = tmp_path / "Архив переписок 2026" / "Экспорт из телефона" / "Чат с другом"
    deep.mkdir(parents=True)
    txt = deep / "WhatsApp Chat with Jordan.txt"
    txt.write_text(
        "03/25/2026, 14:30 - Jordan: Hello with mm/dd/yyyy!\n"
        "03/26/2026, 15:45 - Alex: Confirmed!\n",
        encoding="utf-8",
    )
    parser = WhatsAppParser()
    with parser.parse(deep) as session:
        pc = next(iter(session))
        assert pc.chat.title == "Jordan"
        msgs = list(pc.messages)
    assert msgs[0].timestamp_utc == datetime(2026, 3, 25, 14, 30, tzinfo=timezone.utc)
    assert msgs[1].timestamp_utc == datetime(2026, 3, 26, 15, 45, tzinfo=timezone.utc)

