"""Tests for the streaming Telegram JSON parser (Stage 2)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any
import zipfile

import pytest

from chatbk.core.models import Message, MessageType, Source
from chatbk.parsers.base import ExportFormatError, get_default_registry
from chatbk.parsers.telegram import HAS_IJSON, TelegramParser

FIXTURES = Path(__file__).parent / "fixtures" / "telegram"
SINGLE_DIR = FIXTURES / "single_chat_export"
FULL_DIR = FIXTURES / "full_account_export"
ZIP_EXPORT = FIXTURES / "telegram_export_кириллица.zip"
INVALID_BROKEN = FIXTURES / "invalid_broken.json"
INVALID_NOT_TG = FIXTURES / "invalid_not_telegram.json"

BACKENDS = ["ijson", "python"] if HAS_IJSON else ["python"]


def _serialize_message(msg: Message) -> dict[str, Any]:
    return {
        "source": msg.source,
        "chat_id": msg.chat_id,
        "msg_id": msg.msg_id,
        "timestamp_utc": msg.timestamp_utc.isoformat(),
        "source_tz": msg.source_tz,
        "author": msg.author,
        "author_id": msg.author_id,
        "text": msg.text,
        "entities": [e.to_dict() for e in msg.entities],
        "type": msg.type.value,
        "reply_to": msg.reply_to,
        "forwarded_from": msg.forwarded_from,
        "media": [m.to_dict() for m in msg.media],
        "edited": msg.edited.isoformat() if msg.edited else None,
        "reactions": [r.to_dict() for r in msg.reactions],
        "extra": msg.extra,
    }


def _collect_export(parser: TelegramParser, path: Path) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    out: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    with parser.parse(path) as session:
        for parsed_chat in session:
            msgs = [_serialize_message(m) for m in parsed_chat.messages]
            chat_dict = {
                "source": parsed_chat.chat.source,
                "external_id": parsed_chat.chat.external_id,
                "title": parsed_chat.chat.title,
                "chat_type": parsed_chat.chat.chat_type,
                "participants": list(parsed_chat.chat.participants),
            }
            out.append((chat_dict, msgs))
    return out


def test_ijson_installed_and_auto_backend() -> None:
    parser = TelegramParser()
    assert parser.name == "telegram"
    assert parser.display_name == "Telegram"
    if HAS_IJSON:
        assert parser.resolved_backend == "ijson"
    else:
        assert parser.resolved_backend == "python"


def test_can_parse_and_registry_detection(tmp_path: Path) -> None:
    parser = TelegramParser()
    assert parser.can_parse(SINGLE_DIR) is True
    assert parser.can_parse(SINGLE_DIR / "result.json") is True
    assert parser.can_parse(FULL_DIR) is True
    assert parser.can_parse(ZIP_EXPORT) is True

    assert parser.can_parse(INVALID_NOT_TG) is False
    assert parser.can_parse(tmp_path / "does_not_exist.json") is False

    txt_file = tmp_path / "notes.txt"
    txt_file.write_text("06.12.2026, 14:05 - Иван: Привет", encoding="utf-8")
    assert parser.can_parse(txt_file) is False

    registry = get_default_registry()
    assert registry.get("telegram") is not None
    detected = registry.detect(ZIP_EXPORT)
    assert detected is not None and detected.name == "telegram"


@pytest.mark.parametrize("backend", BACKENDS)
@pytest.mark.parametrize("input_path", [SINGLE_DIR, SINGLE_DIR / "result.json", ZIP_EXPORT])
def test_single_chat_all_features(backend: str, input_path: Path) -> None:
    parser = TelegramParser(backend=backend)
    with parser.parse(input_path) as session:
        chats = []
        for parsed_chat in session:
            messages = list(parsed_chat.messages)
            chats.append((parsed_chat, messages))

        assert len(chats) == 1
        parsed_chat, messages = chats[0]
        assert parsed_chat.chat.source == Source.TELEGRAM.value
        assert parsed_chat.chat.external_id == "987654321"
        assert parsed_chat.chat.title == "Алексей Смирнов"
        assert parsed_chat.chat.chat_type == "personal"
        assert "Алексей Смирнов" in parsed_chat.chat.participants
        assert "Дава" in parsed_chat.chat.participants
        assert len(messages) == 22
        assert parsed_chat.media_opener is not None

        by_id = {m.msg_id: m for m in messages}

        # 1: Plain string text + text_entities + UTC timestamp + source_tz (+03:00)
        m1 = by_id["1"]
        assert m1.type == MessageType.TEXT
        assert m1.timestamp_utc == datetime(2024, 5, 1, 12, 34, 56, tzinfo=timezone.utc)
        assert m1.source_tz == "+03:00"
        assert m1.author == "Алексей Смирнов"
        assert m1.author_id == "user987654321"
        assert m1.text == "Привет! Загляни на https://example.org и напиши @ivan_dev"
        assert [(e.type, m1.text[e.offset : e.offset + e.length]) for e in m1.entities] == [
            ("link", "https://example.org"),
            ("mention", "@ivan_dev"),
        ]

        # 2: Mixed list text with rich entities and exact offsets + extras
        m2 = by_id["2"]
        assert m2.type == MessageType.TEXT
        ent_map = {e.type: e for e in m2.entities}
        expected_slices = {
            "bold": "жирный",
            "italic": "курсив",
            "underline": "подчёркнутый",
            "strikethrough": "зачёркнутый",
            "code": "x = 1",
            "pre": "def hi():\n    return 42",
            "spoiler": "секрет",
            "text_link": "Документация",
            "mention_name": "Алексей",
            "hashtag": "#релиз",
            "cashtag": "$USD",
            "bot_command": "/start",
            "email": "test@example.com",
            "phone": "+79991234567",
            "blockquote": "Важная цитата",
            "custom_emoji": "🔥",
        }
        assert set(ent_map.keys()) == set(expected_slices.keys())
        for etype, expected_substr in expected_slices.items():
            ent = ent_map[etype]
            assert m2.text[ent.offset : ent.offset + ent.length] == expected_substr
        assert ent_map["pre"].extra["language"] == "python"
        assert ent_map["text_link"].extra["href"] == "https://docs.example.com/ru"
        assert ent_map["mention_name"].extra["user_id"] == 987654321
        assert ent_map["blockquote"].extra["collapsed"] is True
        assert ent_map["custom_emoji"].extra["document_id"] == "5368324170671202286"

        # 3: Photo with Cyrillic + space, edited, reactions, media_opener
        m3 = by_id["3"]
        assert m3.type == MessageType.MEDIA
        assert m3.text == "Вот фото с поездки!"
        assert m3.edited == datetime(2024, 5, 1, 12, 45, 10, tzinfo=timezone.utc)
        assert len(m3.media) == 1
        photo = m3.media[0]
        assert photo.kind == "photo"
        assert photo.filename == "фото отпуск.jpg"
        assert photo.source_path == "photos/фото отпуск.jpg"
        assert photo.width == 1280 and photo.height == 960
        assert photo.missing is False
        with parsed_chat.media_opener(photo.source_path) as fp:
            assert fp is not None
            data = fp.read()
            assert data.startswith(b"\xff\xd8\xff\xe0")
        assert len(m3.reactions) == 2
        assert m3.reactions[0].emoji == "❤️"
        assert m3.reactions[0].count == 2
        assert m3.reactions[0].authors == ["Дава", "Алексей Смирнов"]
        assert m3.reactions[1].emoji == "🔥"
        assert m3.reactions[1].authors == ["Дава"]

        # 4: Voice message + reply_to
        m4 = by_id["4"]
        assert m4.type == MessageType.MEDIA
        assert m4.reply_to == "3"
        assert m4.media[0].kind == "voice"
        assert m4.media[0].duration_sec == 12.0
        assert m4.media[0].mime_type == "audio/ogg"
        assert m4.media[0].missing is False
        with parsed_chat.media_opener(m4.media[0].source_path) as fp:
            assert fp is not None and fp.read().startswith(b"OggS")

        # 5: Round video + thumbnail
        m5 = by_id["5"]
        assert m5.type == MessageType.MEDIA
        assert m5.media[0].kind == "round_video"
        assert m5.media[0].duration_sec == 8.0
        assert m5.media[0].width == 384 and m5.media[0].height == 384
        assert m5.extra["thumbnail"] == "round_video_messages/circle_1.mp4_thumb.jpg"
        with parsed_chat.media_opener(m5.extra["thumbnail"]) as fp:
            assert fp is not None and b"THUMB_ROUND" in fp.read()

        # 6: Video file + forwarded_from + thumbnail
        m6 = by_id["6"]
        assert m6.type == MessageType.MEDIA
        assert m6.forwarded_from == "Новости Технологий"
        assert m6.media[0].kind == "video"
        assert m6.media[0].duration_sec == 45.0
        assert m6.extra["thumbnail"] == "video_files/clip_1.mp4_thumb.jpg"

        # 7: Animation -> video + extra flag
        m7 = by_id["7"]
        assert m7.type == MessageType.MEDIA
        assert m7.media[0].kind == "video"
        assert m7.extra.get("animation") is True

        # 8: Audio file
        m8 = by_id["8"]
        assert m8.type == MessageType.MEDIA
        assert m8.media[0].kind == "audio"
        assert m8.extra["performer"] == "Кино"
        assert m8.extra["audio_title"] == "Группа крови"

        # 9: Generic document file with Cyrillic filename
        m9 = by_id["9"]
        assert m9.type == MessageType.MEDIA
        assert m9.media[0].kind == "document"
        assert m9.media[0].filename == "Отчёт 2026.pdf"
        assert m9.media[0].source_path == "files/отчёт 2026.pdf"
        assert m9.media[0].missing is False
        with parsed_chat.media_opener(m9.media[0].source_path) as fp:
            assert fp is not None and fp.read().startswith(b"%PDF-1.4")

        # 10: Sticker
        m10 = by_id["10"]
        assert m10.type == MessageType.STICKER
        assert m10.media[0].kind == "sticker"
        assert m10.extra["emoji"] == "😂"
        assert m10.extra["sticker_emoji"] == "😂"
        assert m10.media[0].missing is False

        # 11: Poll
        m11 = by_id["11"]
        assert m11.type == MessageType.POLL
        assert m11.extra["poll"]["question"] == "Куда едем на выходные?"
        assert m11.extra["poll"]["total_voters"] == 5
        assert len(m11.extra["poll"]["answers"]) == 2
        assert m11.extra["poll"]["answers"][0]["chosen"] is True
        assert "Куда едем на выходные?" in m11.text

        # 12: Location
        m12 = by_id["12"]
        assert m12.type == MessageType.LOCATION
        assert m12.extra["location"]["latitude"] == pytest.approx(55.7558)
        assert m12.extra["location"]["longitude"] == pytest.approx(37.6173)
        assert m12.extra["location"]["place_name"] == "Красная площадь"
        assert "Красная площадь" in m12.text

        # 13: Contact + vCard
        m13 = by_id["13"]
        assert m13.type == MessageType.CONTACT
        assert m13.extra["contact"]["first_name"] == "Мария"
        assert m13.extra["contact"]["phone_number"] == "+79990001122"
        assert len(m13.media) == 1
        assert m13.media[0].kind == "contact"
        assert m13.media[0].missing is False
        with parsed_chat.media_opener(m13.media[0].source_path) as fp:
            assert fp is not None and b"BEGIN:VCARD" in fp.read()

        # 14-19: Service messages (calls & system actions)
        m14 = by_id["14"]
        assert m14.type == MessageType.CALL
        assert "пропущенный звонок" in m14.text.lower()

        m15 = by_id["15"]
        assert m15.type == MessageType.CALL
        assert "2:05" in m15.text

        m16 = by_id["16"]
        assert m16.type == MessageType.SYSTEM
        assert m16.reply_to == "2"
        assert "закрепил" in m16.text.lower()

        m17 = by_id["17"]
        assert m17.type == MessageType.SYSTEM
        assert "Мария Иванова" in m17.text and "Пётр Сидоров" in m17.text

        m18 = by_id["18"]
        assert m18.type == MessageType.SYSTEM
        assert "покинул" in m18.text.lower()

        m19 = by_id["19"]
        assert m19.type == MessageType.SYSTEM
        assert "Команда мечты" in m19.text

        # 20-21: Omitted media placeholders
        m20 = by_id["20"]
        assert m20.type == MessageType.MEDIA
        assert m20.media[0].kind == "photo"
        assert m20.media[0].missing is True
        assert m20.media[0].missing_reason == "медиа не экспортировано"
        assert m20.media[0].source_path is None

        m21 = by_id["21"]
        assert m21.type == MessageType.MEDIA
        assert m21.media[0].kind == "video"
        assert m21.media[0].filename == "big_archive.zip"
        assert m21.media[0].missing is True
        assert m21.media[0].missing_reason == "медиа не экспортировано"
        assert m21.media[0].source_path is None

        # 22: Referenced media file missing from folder/zip
        m22 = by_id["22"]
        assert m22.type == MessageType.MEDIA
        assert m22.media[0].kind == "photo"
        assert m22.media[0].missing is True
        assert m22.media[0].missing_reason == "файл не найден в экспорте"
        assert m22.media[0].source_path == "photos/missing_on_disk.jpg"


@pytest.mark.parametrize("backend", BACKENDS)
def test_full_account_export(backend: str) -> None:
    parser = TelegramParser(backend=backend)
    with parser.parse(FULL_DIR) as session:
        collected: list[tuple[Any, list[Message]]] = []
        for pc in session:
            msgs = list(pc.messages)
            collected.append((pc, msgs))

        assert len(collected) == 5

        # 1: Saved Messages (null name -> Избранное)
        pc0, msgs0 = collected[0]
        assert pc0.chat.external_id == "100001"
        assert pc0.chat.title == "Избранное"
        assert pc0.chat.chat_type == "saved_messages"
        assert len(msgs0) == 1
        assert msgs0[0].extra.get("saved_from") == "Новости"

        # 2: Personal chat with nested relative photo path
        pc1, msgs1 = collected[1]
        assert pc1.chat.external_id == "100002"
        assert pc1.chat.title == "Елена Козлова"
        assert pc1.chat.chat_type == "personal"
        assert len(msgs1) == 2
        assert msgs1[0].media[0].missing is False
        assert msgs1[0].media[0].source_path == "chats/chat_02/photos/pic.jpg"
        assert pc1.media_opener is not None
        with pc1.media_opener(msgs1[0].media[0].source_path) as fp:
            assert fp is not None and b"FULL_ACCOUNT_PHOTO" in fp.read()
        assert msgs1[1].reply_to == "201"

        # 3: Group chat with service messages + entities
        pc2, msgs2 = collected[2]
        assert pc2.chat.external_id == "100003"
        assert pc2.chat.chat_type == "group"
        assert len(msgs2) == 3
        assert msgs2[0].type == MessageType.SYSTEM and "создал" in msgs2[0].text.lower()
        assert msgs2[1].type == MessageType.SYSTEM and "супергруппу" in msgs2[1].text.lower()
        assert msgs2[2].text == "Задача готова!"
        assert msgs2[2].entities[0].type == "bold"
        assert msgs2[2].text[msgs2[2].entities[0].offset : msgs2[2].entities[0].offset + msgs2[2].entities[0].length] == "готова"

        # 4: Empty chat
        pc3, msgs3 = collected[3]
        assert pc3.chat.external_id == "100004"
        assert pc3.chat.title == "Пустой чат"
        assert msgs3 == []

        # 5: Chat from left_chats.list
        pc4, msgs4 = collected[4]
        assert pc4.chat.external_id == "100005"
        assert pc4.chat.title == "Архивная группа"
        assert pc4.chat.chat_type == "group"
        assert len(msgs4) == 1
        assert msgs4[0].text == "С Новым годом!"


@pytest.mark.parametrize("backend", BACKENDS)
def test_full_account_premature_chat_list_materialization(backend: str) -> None:
    """Even if caller collects list(session) before iterating messages, no messages are lost."""
    parser = TelegramParser(backend=backend)
    with parser.parse(FULL_DIR) as session:
        chats = list(session)
        counts = [len(list(c.messages)) for c in chats]
    assert counts == [1, 2, 3, 0, 1]


@pytest.mark.skipif(not HAS_IJSON, reason="ijson is not installed")
@pytest.mark.parametrize("target", [SINGLE_DIR, FULL_DIR, ZIP_EXPORT])
def test_ijson_and_python_backends_identical(target: Path) -> None:
    res_ijson = _collect_export(TelegramParser(backend="ijson"), target)
    res_python = _collect_export(TelegramParser(backend="python"), target)
    # Torture-test pure-Python chunk boundary splitting with tiny prime chunk size
    res_python_tiny = _collect_export(TelegramParser(backend="python", chunk_size=17), target)

    assert res_ijson == res_python
    assert res_ijson == res_python_tiny


@pytest.mark.parametrize("backend", BACKENDS)
def test_utf8_bom_and_iso_only_timestamps(backend: str, tmp_path: Path) -> None:
    payload = {
        "name": "Чат с BOM",
        "type": "personal_chat",
        "id": 777,
        "messages": [
            {
                "id": 1,
                "type": "message",
                "date": "2025-02-15T10:20:30+05:00",
                "edited": "2025-02-15T10:25:00",
                "from": "Анна",
                "text": "Сообщение с UTF-8 BOM",
            },
            {
                "id": 2,
                "type": "message",
                "date": "2025-02-15T10:30:00",
                "from": "Анна",
                "text": "Наивная ISO дата",
            },
        ],
    }
    json_path = tmp_path / "result.json"
    json_path.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    parser = TelegramParser(backend=backend)
    assert parser.can_parse(json_path) is True
    with parser.parse(json_path) as session:
        chats = list(session)
        assert len(chats) == 1
        msgs = list(chats[0].messages)

    assert msgs[0].timestamp_utc == datetime(2025, 2, 15, 5, 20, 30, tzinfo=timezone.utc)
    assert msgs[0].source_tz == "+05:00"
    assert msgs[0].edited == datetime(2025, 2, 15, 5, 25, 0, tzinfo=timezone.utc)

    assert msgs[1].timestamp_utc == datetime(2025, 2, 15, 10, 30, 0, tzinfo=timezone.utc)
    assert msgs[1].source_tz is None


@pytest.mark.parametrize("backend", BACKENDS)
def test_invalid_inputs_raise_friendly_russian_errors(backend: str, tmp_path: Path) -> None:
    parser = TelegramParser(backend=backend)

    # 1. Corrupted JSON
    with pytest.raises(ExportFormatError) as exc_broken:
        with parser.parse(INVALID_BROKEN) as session:
            for c in session:
                list(c.messages)
    assert exc_broken.value.guide_key == "telegram"
    assert exc_broken.value.user_message

    # 2. Valid JSON, not Telegram schema
    with pytest.raises(ExportFormatError) as exc_not_tg:
        with parser.parse(INVALID_NOT_TG) as session:
            for c in session:
                list(c.messages)
    assert exc_not_tg.value.guide_key == "telegram"
    assert "result.json" in exc_not_tg.value.user_message

    # 3. HTML export folder (messages.html instead of result.json)
    html_dir = tmp_path / "html_export"
    html_dir.mkdir()
    (html_dir / "messages.html").write_text("<html><body>Telegram HTML</body></html>", encoding="utf-8")
    with pytest.raises(ExportFormatError) as exc_html:
        parser.parse(html_dir)
    assert exc_html.value.guide_key == "telegram"
    assert "HTML" in exc_html.value.user_message

    # 4. Corrupted zip
    bad_zip = tmp_path / "corrupt.zip"
    bad_zip.write_bytes(b"NOT_A_ZIP")
    with pytest.raises(ExportFormatError) as exc_zip:
        parser.parse(bad_zip)
    assert exc_zip.value.guide_key == "telegram"

    # 5. Zip without result.json
    empty_zip = tmp_path / "empty.zip"
    with zipfile.ZipFile(empty_zip, "w") as zf:
        zf.writestr("readme.txt", "nothing here")
    with pytest.raises(ExportFormatError) as exc_no_res:
        parser.parse(empty_zip)
    assert exc_no_res.value.guide_key == "telegram"

    # 6. Nonexistent path
    with pytest.raises(ExportFormatError) as exc_missing:
        parser.parse(tmp_path / "missing.json")
    assert exc_missing.value.guide_key == "telegram"


@pytest.mark.parametrize("backend", BACKENDS)
def test_streaming_multi_thousand_messages_no_json_load(
    backend: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify true streaming over 4,000 messages without json.load and with lazy partial consumption."""
    total_msgs = 4000
    export_path = tmp_path / "big_result.json"
    with open(export_path, "w", encoding="utf-8") as fp:
        fp.write('{"name": "Большой чат", "type": "private_supergroup", "id": 555777, "messages": [\n')
        base_ts = 1700000000
        for i in range(1, total_msgs + 1):
            ts = base_ts + i * 10
            comma = "," if i < total_msgs else ""
            rec = {
                "id": i,
                "type": "message",
                "date": "2023-11-14T22:13:20",
                "date_unixtime": str(ts),
                "from": f"Участник {i % 7}",
                "from_id": f"user{i % 7}",
                "text": [f"Сообщение №{i} ", {"type": "bold", "text": "поток"}],
            }
            fp.write(json.dumps(rec, ensure_ascii=False) + comma + "\n")
        fp.write("]}\n")

    # Guarantee json.load / json.loads are never used to slurp the whole file
    def _forbid_json_load(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("json.load must never be called by streaming TelegramParser")

    monkeypatch.setattr(json, "load", _forbid_json_load)

    parser = TelegramParser(backend=backend)
    progress_events: list[tuple[int, int | None, str]] = []

    # 1. Partial lazy read: stop after 5 messages and verify we didn't read the full file
    file_size = export_path.stat().st_size
    first_five: list[Message] = []
    with parser.parse(export_path, progress_cb=lambda c, t, m: progress_events.append((c, t, m))) as session:
        chat = next(session)
        for idx, msg in enumerate(chat.messages):
            first_five.append(msg)
            if idx == 4:
                break

    assert len(first_five) == 5
    assert [m.msg_id for m in first_five] == ["1", "2", "3", "4", "5"]
    assert progress_events
    assert progress_events[-1][0] < file_size // 2

    # 2. Full streaming read of all 4,000 messages
    progress_events.clear()
    count = 0
    last_msg: Message | None = None
    with parser.parse(export_path, progress_cb=lambda c, t, m: progress_events.append((c, t, m))) as session:
        for chat in session:
            assert chat.chat.title == "Большой чат"
            for msg in chat.messages:
                count += 1
                last_msg = msg

    assert count == total_msgs
    assert last_msg is not None
    assert last_msg.msg_id == str(total_msgs)
    assert last_msg.text == f"Сообщение №{total_msgs} поток"
    assert last_msg.entities[0].type == "bold"
    assert len(progress_events) >= 10
    assert progress_events[-1][0] == file_size
    assert progress_events[-1][1] == file_size


@pytest.mark.parametrize("backend", BACKENDS)
def test_edge_cases_nested_folder_traversal_warnings_and_empty_chats(
    backend: str,
    tmp_path: Path,
) -> None:
    # 1. Nested subfolder export + path traversal rejection + deleted author + bad date + surrogate escape
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("TOP SECRET", encoding="utf-8")

    outer = tmp_path / "unzipped_wrapper"
    inner = outer / "ChatExport 2026 Кириллица"
    (inner / "photos").mkdir(parents=True)
    (inner / "photos" / "ok.jpg").write_bytes(b"\xff\xd8OK\xff\xd9")

    raw_json = (
        '{"name": "Тест границ", "type": "personal_chat", "id": 4242, "messages": ['
        '{"id": 1, "type": "message", "date_unixtime": "1714566896", "from": null, '
        '"text": ["\\uD83D\\uDE00 ", {"type": "bold", "text": "смайл"}], "photo": "../../secret.txt"},'
        '{"type": "message", "date": "not-a-date", "from": "Гость", "text": "Без id", "photo": "photos/ok.jpg"}'
        "]}"
    )
    (inner / "result.json").write_text(raw_json, encoding="utf-8")

    parser = TelegramParser(backend=backend)
    assert parser.can_parse(outer) is True
    with parser.parse(outer) as session:
        chats = list(session)
        assert len(chats) == 1
        pc = chats[0]
        msgs = list(pc.messages)
        assert len(msgs) == 2

        # Traversal rejected in both media item and media_opener
        assert msgs[0].author == ""
        assert msgs[0].text == "😀 смайл"
        assert msgs[0].entities[0].type == "bold"
        ent = msgs[0].entities[0]
        assert msgs[0].text[ent.offset : ent.offset + ent.length] == "смайл"
        assert msgs[0].media[0].missing is True
        assert msgs[0].media[0].source_path is None
        assert pc.media_opener is not None
        assert pc.media_opener("../../secret.txt") is None

        # Missing id & invalid timestamp produce warnings, valid media still resolves
        assert msgs[1].msg_id == "idx_1"
        assert msgs[1].timestamp_utc == datetime(1970, 1, 1, tzinfo=timezone.utc)
        assert msgs[1].media[0].missing is False
        with pc.media_opener("photos/ok.jpg") as fp:
            assert fp is not None and fp.read() == b"\xff\xd8OK\xff\xd9"

        warning_codes = {w.code for w in pc.warnings}
        assert "missing_message_id" in warning_codes
        assert "invalid_timestamp" in warning_codes

    # 2. Valid empty full-account export yields 0 chats cleanly
    empty_full = tmp_path / "empty_full.json"
    empty_full.write_text('{"about": "Telegram", "chats": {"list": []}}', encoding="utf-8")
    with parser.parse(empty_full) as session:
        assert list(session) == []


@pytest.mark.parametrize("backend", BACKENDS)
def test_large_skipped_contacts_and_full_account_streaming(
    backend: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Skip >150KB contacts block containing quotes/braces/backslashes and stream 3,000 messages across 3 chats."""
    export_path = tmp_path / "full_large.json"
    with open(export_path, "w", encoding="utf-8") as fp:
        fp.write('{"about": "Telegram export", "contacts": {"list": [\n')
        for i in range(1500):
            comma = "," if i < 1499 else ""
            contact = {
                "first_name": f'Имя "{i}" {{[\\]}}',
                "last_name": "Фамилия\\" + str(i),
                "phone_number": f"+7900{i:07d}",
            }
            fp.write(json.dumps(contact, ensure_ascii=False) + comma + "\n")
        fp.write(']}, "chats": {"list": [\n')
        for c_idx in range(3):
            fp.write(f'{{"name": "Чат {c_idx}", "type": "personal_chat", "id": {2000 + c_idx}, "messages": [\n')
            for m_idx in range(1000):
                comma = "," if m_idx < 999 else ""
                rec = {
                    "id": m_idx + 1,
                    "type": "message",
                    "date_unixtime": str(1710000000 + c_idx * 100000 + m_idx),
                    "from": "Пользователь",
                    "text": f"c{c_idx}-m{m_idx}",
                }
                fp.write(json.dumps(rec, ensure_ascii=False) + comma + "\n")
            c_comma = "," if c_idx < 2 else ""
            fp.write("]}" + c_comma + "\n")
        fp.write("]}}\n")

    def _forbid_json_load(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("json.load must not be called")

    monkeypatch.setattr(json, "load", _forbid_json_load)

    parser = TelegramParser(backend=backend, chunk_size=31)
    assert parser.can_parse(export_path) is True
    chat_counts: list[tuple[str, int]] = []
    with parser.parse(export_path) as session:
        for pc in session:
            n = sum(1 for _ in pc.messages)
            chat_counts.append((pc.chat.title, n))

    assert chat_counts == [("Чат 0", 1000), ("Чат 1", 1000), ("Чат 2", 1000)]

