"""Comprehensive unit & integration tests for all multi-platform parsers and upgrades."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import unicodedata
import zipfile

import pytest

from chatbk.core.models import MessageType
from chatbk.parsers import (
    DiscordParser,
    ExportFormatError,
    FacebookParser,
    GenericParser,
    InstagramParser,
    OKParser,
    SignalParser,
    SlackParser,
    TelegramParser,
    TwitterParser,
    ViberParser,
    VKParser,
    WhatsAppParser,
    build_default_registry,
    fix_meta_mojibake,
    parse_viber_sqlite,
    preview_tabular_or_json,
)


def _collect_all(parser, path: Path, options: dict | None = None):
    """Consume a ParseSession cleanly and return list[(ParsedChat, list[Message], dict[str, bytes])]."""
    out = []
    kwargs = {"options": options} if options is not None else {}
    with parser.parse(path, **kwargs) as session:
        for pchat in session:
            msgs = list(pchat.messages)
            opened_media: dict[str, bytes] = {}
            if pchat.media_opener is not None:
                for m in msgs:
                    for item in m.media:
                        if item.source_path and not item.missing:
                            fh = pchat.media_opener(item.source_path)
                            if fh is not None:
                                with fh:
                                    opened_media[item.source_path] = fh.read()
            out.append((pchat, msgs, opened_media))
    return out


# ---------------------------------------------------------------------------
# 1. Registry priority, aliases & listing
# ---------------------------------------------------------------------------


def test_registry_priority_aliases_and_list():
    reg = build_default_registry()
    parsers = reg.list_parsers()
    names = [p.name for p in parsers]
    assert names == [
        "telegram",
        "vk",
        "discord",
        "instagram",
        "facebook",
        "viber",
        "signal",
        "twitter",
        "slack",
        "ok",
        "whatsapp",
        "generic",
    ]
    priorities = [p.priority for p in parsers]
    assert priorities == sorted(priorities)

    assert isinstance(reg.get_by_source("x"), TwitterParser)
    assert isinstance(reg.get_by_source("vkontakte"), VKParser)
    assert isinstance(reg.get_by_source("messenger"), FacebookParser)
    assert isinstance(reg.get_by_source("odnoklassniki"), OKParser)
    assert isinstance(reg.get_by_source("custom:my_crm"), GenericParser)


# ---------------------------------------------------------------------------
# 2. Telegram HTML export + stub rejection + non-collision with Meta/Discord
# ---------------------------------------------------------------------------


def _build_tg_html_dir(root: Path) -> Path:
    (root / "photos").mkdir(parents=True, exist_ok=True)
    (root / "voice_messages").mkdir(parents=True, exist_ok=True)
    (root / "photos" / "pic1.jpg").write_bytes(b"TG_JPG_BYTES")
    (root / "voice_messages" / "v1.ogg").write_bytes(b"TG_OGG_BYTES")

    page1 = """<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Exported Data</title></head>
<body>
<div class="page_wrap">
  <div class="page_header"><div class="content"><div class="text bold">Семья Чат</div></div></div>
  <div class="page_body chat_page">
    <div class="history">
      <div class="message service" id="message-1">
        <div class="body details">15 May 2024</div>
      </div>
      <div class="message default clearfix" id="message101">
        <div class="body">
          <div class="pull_right date details" title="15.05.2024 10:15:30 UTC+03:00">10:15</div>
          <div class="from_name">Мама</div>
          <div class="text">Привет <strong>всем</strong>, смотрите <a href="https://example.org/x">фото</a> и <span class="spoiler">секрет</span>!</div>
          <div class="media_wrap clearfix">
            <a class="photo_wrap clearfix pull_left" href="photos/pic1.jpg"><img class="photo" src="photos/pic1.jpg"></a>
          </div>
          <div class="reactions"><span class="reaction"><span class="emoji">❤️</span><span class="count">2</span></span></div>
        </div>
      </div>
      <div class="message default clearfix joined" id="message102">
        <div class="body">
          <div class="pull_right date details" title="15.05.2024 10:16:00 UTC+03:00">10:16</div>
          <div class="text">И вот голосовое</div>
          <div class="media_wrap clearfix">
            <a class="media clearfix pull_left block_link media_voice_message" href="voice_messages/v1.ogg">
              <div class="body"><div class="title bold">Voice message</div><div class="status details">00:12, 12 KB</div></div>
            </a>
          </div>
        </div>
      </div>
    </div>
  </div>
</div>
</body></html>
"""
    page2 = """<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Exported Data</title></head>
<body>
<div class="page_wrap">
  <div class="page_header"><div class="content"><div class="text bold">Семья Чат</div></div></div>
  <div class="page_body chat_page">
    <div class="history">
      <div class="message default clearfix" id="message103">
        <div class="body">
          <div class="pull_right date details" title="15.05.2024 11:00:00 UTC+03:00">11:00</div>
          <div class="from_name">Папа</div>
          <div class="reply_to details">In reply to <a href="#go_to_message101">this message</a></div>
          <div class="forwarded body">
            <div class="from_name">Дядя <span class="date details" title="14.05.2024 09:00:00 UTC+03:00">14.05.2024 09:00</span></div>
            <div class="text">Пересланный текст</div>
          </div>
          <div class="text">Отлично!</div>
          <div class="media_wrap clearfix">
            <div class="media_poll">
              <div class="question bold">Куда едем?</div>
              <div class="answer">- На дачу</div>
              <div class="answer">- На море</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</div>
</body></html>
"""
    (root / "messages.html").write_text(page1, encoding="utf-8")
    (root / "messages2.html").write_text(page2, encoding="utf-8")
    return root


def test_telegram_html_single_chat_multipage_dir_and_zip(tmp_path: Path):
    export_dir = _build_tg_html_dir(tmp_path / "tg_html")
    reg = build_default_registry()
    detected = reg.detect(export_dir)
    assert isinstance(detected, TelegramParser)

    zip_path = tmp_path / "tg_html.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        for f in sorted(export_dir.rglob("*")):
            if f.is_file():
                zf.write(f, f.relative_to(export_dir).as_posix())
    assert isinstance(reg.detect(zip_path), TelegramParser)

    for target in (export_dir, zip_path):
        results = _collect_all(TelegramParser(), target)
        assert len(results) == 1
        pchat, msgs, opened = results[0]
        assert pchat.chat.source == "telegram"
        assert pchat.chat.title == "Семья Чат"

        user_msgs = [m for m in msgs if m.type != MessageType.SYSTEM]
        assert len(user_msgs) == 3

        m1, m2, m3 = user_msgs
        assert m1.msg_id == "101"
        assert m1.author == "Мама"
        assert m1.timestamp_utc == datetime(2024, 5, 15, 7, 15, 30, tzinfo=timezone.utc)
        assert m1.source_tz == "+03:00"
        assert "всем" in m1.text and "секрет" in m1.text
        ent_types = {e.type for e in m1.entities}
        assert {"bold", "text_link", "spoiler"} <= ent_types
        assert len(m1.media) == 1 and m1.media[0].kind == "photo"
        assert opened[m1.media[0].source_path] == b"TG_JPG_BYTES"
        assert len(m1.reactions) == 1 and m1.reactions[0].emoji == "❤️" and m1.reactions[0].count == 2

        # Joined message inherits previous author
        assert m2.msg_id == "102"
        assert m2.author == "Мама"
        assert len(m2.media) == 1 and m2.media[0].kind == "voice"
        assert opened[m2.media[0].source_path] == b"TG_OGG_BYTES"

        # Page 2: reply + forward + poll
        assert m3.msg_id == "103"
        assert m3.author == "Папа"
        assert m3.reply_to == "101"
        assert m3.forwarded_from == "Дядя"
        assert "Куда едем?" in m3.text or "Отлично!" in m3.text


def test_telegram_stub_html_and_json_non_collision(tmp_path: Path):
    # Fake stub messages.html MUST still raise ExportFormatError containing "HTML"
    stub_dir = tmp_path / "stub_tg"
    stub_dir.mkdir()
    (stub_dir / "messages.html").write_text("<html><body>Telegram HTML</body></html>", encoding="utf-8")
    tg = TelegramParser()
    assert not tg.can_parse(stub_dir)
    with pytest.raises(ExportFormatError) as exc_info:
        tg.parse(stub_dir)
    assert "HTML" in exc_info.value.user_message
    assert exc_info.value.guide_key == "telegram"

    # Meta JSON & Discord JSON must NOT trigger TelegramParser
    meta_json = tmp_path / "message_1.json"
    meta_json.write_text(
        json.dumps(
            {
                "participants": [{"name": "Alice"}, {"name": "Bob"}],
                "title": "Alice",
                "thread_path": "inbox/alice_1",
                "messages": [
                    {"sender_name": "Alice", "timestamp_ms": 1715760000000, "content": "Hello"}
                ],
            }
        ),
        encoding="utf-8",
    )
    assert not tg.can_parse(meta_json)
    assert isinstance(build_default_registry().detect(meta_json), FacebookParser)

    discord_json = tmp_path / "discord_export.json"
    discord_json.write_text(
        json.dumps(
            {
                "guild": {"id": "1", "name": "Dev Guild"},
                "channel": {"id": "2", "name": "general", "type": "GuildTextChat"},
                "messages": [
                    {
                        "id": "10",
                        "type": "Default",
                        "timestamp": "2024-05-15T10:00:00+00:00",
                        "author": {"id": "u1", "name": "dev"},
                        "content": "Hi Discord",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert not tg.can_parse(discord_json)
    assert isinstance(build_default_registry().detect(discord_json), DiscordParser)


# ---------------------------------------------------------------------------
# 3. WhatsApp upgrades: timezone offset, dot time, non-ASCII digits, CJK/spaced AM/PM, CP1251 ZIP
# ---------------------------------------------------------------------------


def test_whatsapp_tz_offset_dot_time_unicode_digits_and_multilingual(tmp_path: Path):
    chat_txt = tmp_path / "WhatsApp Chat with Global.txt"
    chat_txt.write_text(
        "\n".join(
            [
                "15.05.2024, 14.05 - Alice: Dot time HH.MM works",
                "15.05.2024, 14.05.33 - Bob: Dot time with seconds",
                "\u061c١٥/٠٥/٢٠٢٤، ١٤:٣٠ - Omar: الرقم ١٢٣ stay Arabic in body",
                "۱۵/۰۵/۲۰۲۴، ۱۴:۴۵ - Reza: عدد ۴۵۶",
                "15/05/2024, 2:30 p. m. - Maria: Esta mensaje fue eliminado",
                "15/05/2024, 2:35 p. m. - Maria: Este mensaje fue eliminado.",
                "2024. 5. 15. 오후 3:10 - Minji: 안녕하세요",
                "2024/5/15 上午 9:15 - Wei: 早上好",
                "15.05.2024, 16:00 - Hans: Diese Nachricht wurde gelöscht.",
                "15.05.2024, 16:05 - Olena: Це повідомлення було видалено",
                "15.05.2024, 16:10 - Claire: Ce message a été supprimé",
                "15.05.2024, 16:15 - Ali: Bu mesaj silindi",
                "15.05.2024, 16:20 - Alice: Пропущенный голосовой звонок",
            ]
        ),
        encoding="utf-8",
    )

    wa = WhatsAppParser()
    assert wa.can_parse(chat_txt)

    res_plus3 = _collect_all(wa, chat_txt, options={"tz_offset_minutes": 180})
    _, msgs, _ = res_plus3[0]
    assert len(msgs) >= 12

    # 14.05 UTC+03:00 -> 11:05 UTC
    assert msgs[0].timestamp_utc == datetime(2024, 5, 15, 11, 5, 0, tzinfo=timezone.utc)
    assert msgs[0].source_tz == "UTC+03:00"
    assert msgs[1].timestamp_utc == datetime(2024, 5, 15, 11, 5, 33, tzinfo=timezone.utc)

    # Arabic-Indic & Persian digits parsed in timestamp, preserved in body
    omar = next(m for m in msgs if m.author == "Omar")
    assert omar.timestamp_utc == datetime(2024, 5, 15, 11, 30, 0, tzinfo=timezone.utc)
    assert "١٢٣" in omar.text

    reza = next(m for m in msgs if m.author == "Reza")
    assert reza.timestamp_utc == datetime(2024, 5, 15, 11, 45, 0, tzinfo=timezone.utc)
    assert "۴۵۶" in reza.text

    # Spaced p. m. -> 14:35 local -> 11:35 UTC + ES deleted
    maria_del = next(m for m in msgs if m.author == "Maria" and m.type == MessageType.DELETED)
    assert maria_del.timestamp_utc == datetime(2024, 5, 15, 11, 35, 0, tzinfo=timezone.utc)

    # Korean prefix 오후 3:10 -> 15:10 local -> 12:10 UTC
    minji = next(m for m in msgs if m.author == "Minji")
    assert minji.timestamp_utc == datetime(2024, 5, 15, 12, 10, 0, tzinfo=timezone.utc)

    # Chinese prefix 上午 9:15 -> 09:15 local -> 06:15 UTC
    wei = next(m for m in msgs if m.author == "Wei")
    assert wei.timestamp_utc == datetime(2024, 5, 15, 6, 15, 0, tzinfo=timezone.utc)

    # Multilingual deleted phrases (DE, UK, FR, TR)
    for author_name in ("Hans", "Olena", "Claire", "Ali"):
        dm = next(m for m in msgs if m.author == author_name)
        assert dm.type == MessageType.DELETED

    # Missed call stays MessageType.SYSTEM
    missed = next(m for m in msgs if "Пропущенный голосовой звонок" in m.text)
    assert missed.type == MessageType.SYSTEM

    # Negative timezone offset check (UTC-05:00)
    res_minus5 = _collect_all(wa, chat_txt, options={"tz_offset_minutes": -300})
    _, msgs_m5, _ = res_minus5[0]
    assert msgs_m5[0].timestamp_utc == datetime(2024, 5, 15, 19, 5, 0, tzinfo=timezone.utc)
    assert msgs_m5[0].source_tz == "UTC-05:00"


def test_whatsapp_cp1251_zip_and_nfd_title_normalization(tmp_path: Path):
    class _RawBytesZipInfo(zipfile.ZipInfo):
        def __init__(self, raw_name_bytes: bytes) -> None:
            super().__init__(raw_name_bytes.decode("cp437"))
            self._raw_name_bytes = raw_name_bytes

        def _encodeFilenameFlags(self):
            return self._raw_name_bytes, self.flag_bits & ~0x800

    zip_path = tmp_path / "wa_cp1251.zip"
    chat_body = (
        "15.05.2024, 12:00 - Мама: Фото_отпуск.jpg (файл добавлен)\n"
        "15.05.2024, 12:01 - Я: Супер!\n"
    ).encode("utf-8")

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(_RawBytesZipInfo("Чат WhatsApp с Мамой.txt".encode("cp1251")), chat_body)
        zf.writestr(_RawBytesZipInfo("Фото_отпуск.jpg".encode("cp1251")), b"WA_CP1251_PHOTO")

    wa = WhatsAppParser()
    assert wa.can_parse(zip_path)
    results = _collect_all(wa, zip_path)
    assert len(results) == 1
    pchat, msgs, opened = results[0]
    assert unicodedata.is_normalized("NFC", pchat.chat.title)
    assert "Мамой" in pchat.chat.title
    assert len(msgs) == 2
    assert len(msgs[0].media) == 1 and not msgs[0].media[0].missing
    assert opened[msgs[0].media[0].source_path] == b"WA_CP1251_PHOTO"

    # Also verify NFD-decomposed Cyrillic filename normalizes chat_title to NFC
    nfd_name = unicodedata.normalize("NFD", "Чат WhatsApp с Йогой.txt")
    nfd_file = tmp_path / nfd_name
    nfd_file.write_text("15.05.2024, 12:00 - Тренер: Привет!\n", encoding="utf-8")
    nfd_res = _collect_all(wa, nfd_file)
    assert unicodedata.is_normalized("NFC", nfd_res[0][0].chat.title)
    assert nfd_res[0][0].chat.title == unicodedata.normalize("NFC", "Йогой")


# ---------------------------------------------------------------------------
# 4. VK HTML (CP1251, folder & ZIP) + VK JSON
# ---------------------------------------------------------------------------


def test_vk_html_cp1251_dir_and_zip_plus_json(tmp_path: Path):
    vk_dir = tmp_path / "vk_archive"
    peer_dir = vk_dir / "messages" / "12345"
    peer_dir.mkdir(parents=True)

    index_html = """<!DOCTYPE html><html><head><meta charset="windows-1251"><title>VK</title></head>
<body><div class="item"><a href="12345/messages0.html">Иван Петров</a></div></body></html>"""
    # VK archives are reverse-chronological: messages0.html = newest, messages50.html = older
    page0 = """<!DOCTYPE html><html><head><meta charset="windows-1251"><title>VK — Иван Петров</title></head>
<body>
<div class="item"><div class="message">
  <div class="message__header"><a href="https://vk.com/id12345">Иван Петров</a>, 15 мая 2024 в 12:30:00</div>
  <div>Второе сообщение<div class="kludges"><div class="attachment"><div class="attachment__description">Фотография</div><a class="attachment__link" href="https://sun9.userapi.com/p1.jpg">https://sun9.userapi.com/p1.jpg</a></div></div></div>
</div></div>
</body></html>"""
    page50 = """<!DOCTYPE html><html><head><meta charset="windows-1251"><title>VK — Иван Петров</title></head>
<body>
<div class="item"><div class="message">
  <div class="message__header">Вы, 14 мая 2024 в 09:00:00</div>
  <div>Первое сообщение</div>
</div></div>
</body></html>"""

    (vk_dir / "messages" / "index-messages.html").write_bytes(index_html.encode("cp1251"))
    (peer_dir / "messages0.html").write_bytes(page0.encode("cp1251"))
    (peer_dir / "messages50.html").write_bytes(page50.encode("cp1251"))

    reg = build_default_registry()
    assert isinstance(reg.detect(vk_dir), VKParser)

    vk_zip = tmp_path / "vk_archive.zip"
    with zipfile.ZipFile(vk_zip, "w") as zf:
        for f in sorted(vk_dir.rglob("*")):
            if f.is_file():
                zf.write(f, f.relative_to(vk_dir).as_posix())
    assert isinstance(reg.detect(vk_zip), VKParser)

    for target in (vk_dir, vk_zip):
        results = _collect_all(VKParser(), target)
        assert len(results) == 1
        pchat, msgs, _ = results[0]
        assert pchat.chat.source == "vk"
        assert pchat.chat.title == "Иван Петров"
        assert [m.text.splitlines()[0] for m in msgs] == ["Первое сообщение", "Второе сообщение"]
        assert msgs[0].timestamp_utc < msgs[1].timestamp_utc

    # VK JSON export
    vk_json = tmp_path / "vk_dump.json"
    vk_json.write_text(
        json.dumps(
            {
                "profiles": [{"id": 77, "first_name": "Ольга", "last_name": "Смирнова"}],
                "items": [
                    {
                        "id": 500,
                        "peer_id": 77,
                        "from_id": 77,
                        "date": 1715760000,
                        "text": "Привет из VK JSON!",
                        "conversation_message_id": 1,
                    },
                    {
                        "id": 501,
                        "peer_id": 77,
                        "from_id": 77,
                        "date": 1715760060,
                        "text": "Ответ",
                        "reply_message": {"id": 500},
                        "conversation_message_id": 2,
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert isinstance(reg.detect(vk_json), VKParser)
    res_json = _collect_all(VKParser(), vk_json)
    assert len(res_json) == 1
    pchat_j, msgs_j, _ = res_json[0]
    assert pchat_j.chat.source == "vk"
    assert len(msgs_j) == 2
    assert msgs_j[0].author == "Ольга Смирнова"
    assert msgs_j[1].reply_to == "500"


# ---------------------------------------------------------------------------
# 5. Discord (DiscordChatExporter JSON + Official Data Package ZIP)
# ---------------------------------------------------------------------------


def test_discord_exporter_json_and_official_data_package_zip(tmp_path: Path):
    dce_dir = tmp_path / "dce"
    dce_dir.mkdir()
    (dce_dir / "shot.png").write_bytes(b"DISCORD_PNG")
    dce_file = dce_dir / "general.json"
    dce_file.write_text(
        json.dumps(
            {
                "guild": {"id": "900", "name": "GameDev"},
                "channel": {"id": "901", "name": "general", "type": "GuildTextChat"},
                "messages": [
                    {
                        "id": "m1",
                        "type": "Default",
                        "timestamp": "2024-05-15T10:00:00+00:00",
                        "author": {"id": "u1", "name": "alex", "nickname": "Alex"},
                        "content": "Смотрите скрин",
                        "attachments": [
                            {"id": "a1", "url": "shot.png", "fileName": "shot.png", "fileSizeBytes": 11}
                        ],
                        "reactions": [{"emoji": {"name": "🔥"}, "count": 3}],
                    },
                    {
                        "id": "m2",
                        "type": "Reply",
                        "timestamp": "2024-05-15T10:01:00+00:00",
                        "author": {"id": "u2", "name": "kate"},
                        "content": "Огонь!",
                        "reference": {"messageId": "m1"},
                        "embeds": [{"title": "Docs", "url": "https://docs.example.com"}],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    reg = build_default_registry()
    assert isinstance(reg.detect(dce_file), DiscordParser)
    res = _collect_all(DiscordParser(), dce_file)
    assert len(res) == 1
    pchat, msgs, opened = res[0]
    assert pchat.chat.source == "discord"
    assert "GameDev" in pchat.chat.title and "general" in pchat.chat.title
    assert len(msgs) == 2
    assert msgs[0].author == "Alex"
    assert msgs[0].reactions[0].emoji == "🔥" and msgs[0].reactions[0].count == 3
    assert opened[msgs[0].media[0].source_path] == b"DISCORD_PNG"
    assert msgs[1].reply_to == "m1"
    assert msgs[1].extra["embeds"][0]["title"] == "Docs"

    # Official Discord Data Package ZIP
    pkg_zip = tmp_path / "discord_package.zip"
    with zipfile.ZipFile(pkg_zip, "w") as zf:
        zf.writestr("account/user.json", json.dumps({"id": "42", "username": "myuser", "global_name": "My User"}))
        zf.writestr("messages/index.json", json.dumps({"100": "Direct Message with Sam", "200": "dev-chat in Guild"}))
        zf.writestr("messages/c100/channel.json", json.dumps({"id": "100", "type": 1}))
        zf.writestr(
            "messages/c100/messages.csv",
            "ID,Timestamp,Contents,Attachments\n1,2024-05-15 12:00:00,Hey Sam!,\n2,2024-05-15 12:05:00,Check pic,https://cdn.discordapp.com/pic.png\n",
        )
        zf.writestr("messages/c200/channel.json", json.dumps({"id": "200", "type": 0, "name": "dev-chat"}))
        zf.writestr(
            "messages/c200/messages.json",
            json.dumps([{"ID": "10", "Timestamp": "2024-05-16 08:00:00", "Contents": "Hello from JSON", "Attachments": ""}]),
        )

    assert isinstance(reg.detect(pkg_zip), DiscordParser)
    pkg_res = _collect_all(DiscordParser(), pkg_zip)
    assert len(pkg_res) == 2
    titles = {c.chat.title for c, _, _ in pkg_res}
    assert any("Sam" in t for t in titles)
    assert any("dev-chat" in t for t in titles)
    total_msgs = sum(len(ms) for _, ms, _ in pkg_res)
    assert total_msgs == 3


# ---------------------------------------------------------------------------
# 6. Meta: Instagram & Facebook Messenger (mojibake, multi-part, media, disambiguation)
# ---------------------------------------------------------------------------


def _encode_meta_mojibake(text: str) -> str:
    """Replicate Meta's UTF-8 bytes escaped as Latin-1 code points."""
    return text.encode("utf-8").decode("latin-1")


def test_meta_instagram_and_facebook_mojibake_multipart_and_media(tmp_path: Path):
    raw_ru = "Привет, друг! 🔥"
    assert fix_meta_mojibake(_encode_meta_mojibake(raw_ru)) == raw_ru
    assert fix_meta_mojibake("Already UTF-8 Привет") == "Already UTF-8 Привет"

    # Instagram ZIP with multi-part message_1.json (newer) & message_2.json (older) + photo
    ig_zip = tmp_path / "instagram_export.zip"
    m1 = {
        "participants": [{"name": _encode_meta_mojibake("Анна")}, {"name": _encode_meta_mojibake("Я")}],
        "title": _encode_meta_mojibake("Анна"),
        "thread_path": "inbox/anna_1",
        "messages": [
            {
                "sender_name": _encode_meta_mojibake("Анна"),
                "timestamp_ms": 1715760120000,
                "content": _encode_meta_mojibake("Смотри фото! 🔥"),
                "photos": [{"uri": "your_instagram_activity/messages/inbox/anna_1/photos/p1.jpg"}],
                "reactions": [{"reaction": _encode_meta_mojibake("❤️"), "actor": _encode_meta_mojibake("Я")}],
            },
            {
                "sender_name": _encode_meta_mojibake("Я"),
                "timestamp_ms": 1715760180000,
                "is_unsent": True,
            },
        ],
    }
    m2 = {
        "participants": [{"name": _encode_meta_mojibake("Анна")}, {"name": _encode_meta_mojibake("Я")}],
        "title": _encode_meta_mojibake("Анна"),
        "thread_path": "inbox/anna_1",
        "messages": [
            {
                "sender_name": _encode_meta_mojibake("Я"),
                "timestamp_ms": 1715760000000,
                "content": _encode_meta_mojibake("Первое сообщение"),
                "share": {"link": "https://www.instagram.com/p/abc123/"},
            }
        ],
    }
    with zipfile.ZipFile(ig_zip, "w") as zf:
        zf.writestr("your_instagram_activity/messages/inbox/anna_1/message_1.json", json.dumps(m1))
        zf.writestr("your_instagram_activity/messages/inbox/anna_1/message_2.json", json.dumps(m2))
        zf.writestr("your_instagram_activity/messages/inbox/anna_1/photos/p1.jpg", b"IG_PHOTO_DATA")

    reg = build_default_registry()
    assert isinstance(reg.detect(ig_zip), InstagramParser)
    ig_res = _collect_all(InstagramParser(), ig_zip)
    assert len(ig_res) == 1
    pchat_ig, msgs_ig, opened_ig = ig_res[0]
    assert pchat_ig.chat.source == "instagram"
    assert pchat_ig.chat.title == "Анна"
    assert len(msgs_ig) == 3
    assert msgs_ig[0].text.startswith("Первое сообщение")
    assert "instagram.com/p/abc123" in msgs_ig[0].text
    assert msgs_ig[1].text == "Смотри фото! 🔥"
    assert msgs_ig[1].reactions[0].emoji == "❤️"
    assert opened_ig[msgs_ig[1].media[0].source_path] == b"IG_PHOTO_DATA"
    assert msgs_ig[2].type == MessageType.DELETED

    # Facebook folder
    fb_dir = tmp_path / "facebook_export"
    fb_thread = fb_dir / "your_facebook_activity" / "messages" / "inbox" / "ivan_2"
    (fb_thread / "photos").mkdir(parents=True)
    (fb_thread / "photos" / "fb.jpg").write_bytes(b"FB_PHOTO_DATA")
    (fb_thread / "message_1.json").write_text(
        json.dumps(
            {
                "participants": [{"name": _encode_meta_mojibake("Иван")}],
                "title": _encode_meta_mojibake("Иван"),
                "thread_path": "inbox/ivan_2",
                "messages": [
                    {
                        "sender_name": _encode_meta_mojibake("Иван"),
                        "timestamp_ms": 1715760000000,
                        "content": _encode_meta_mojibake("Привет из Мессенджера"),
                        "photos": [{"uri": "your_facebook_activity/messages/inbox/ivan_2/photos/fb.jpg"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert isinstance(reg.detect(fb_dir), FacebookParser)
    fb_res = _collect_all(FacebookParser(), fb_dir)
    assert len(fb_res) == 1
    pchat_fb, msgs_fb, opened_fb = fb_res[0]
    assert pchat_fb.chat.source == "facebook"
    assert pchat_fb.chat.title == "Иван"
    assert msgs_fb[0].text == "Привет из Мессенджера"
    assert opened_fb[msgs_fb[0].media[0].source_path] == b"FB_PHOTO_DATA"


# ---------------------------------------------------------------------------
# 7. Viber (CSV/ZIP + read-only Desktop SQLite viber.db)
# ---------------------------------------------------------------------------


def test_viber_csv_zip_and_desktop_sqlite_readonly(tmp_path: Path):
    viber_csv = tmp_path / "Мама_Viber.csv"
    viber_csv.write_text(
        "Date,Time,Sender,Message\n"
        "15/05/2024,10:00:00,Мама,Привет в Viber!\n"
        "15/05/2024,10:05:00,Я,Все отлично!\n",
        encoding="utf-8",
    )
    viber_zip = tmp_path / "viber_backup.zip"
    with zipfile.ZipFile(viber_zip, "w") as zf:
        zf.write(viber_csv, "Мама.csv")

    reg = build_default_registry()
    assert isinstance(reg.detect(viber_csv), ViberParser)
    assert isinstance(reg.detect(viber_zip), ViberParser)
    res_zip = _collect_all(ViberParser(), viber_zip)
    assert len(res_zip) == 1
    assert res_zip[0][0].chat.source == "viber"
    assert len(res_zip[0][1]) == 2
    assert res_zip[0][1][0].text == "Привет в Viber!"

    # Synthetic Viber Desktop viber.db
    db_path = tmp_path / "viber.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE Contact (ContactID INTEGER PRIMARY KEY, Name TEXT, ClientName TEXT, Number TEXT);
            CREATE TABLE ChatInfo (ChatID INTEGER PRIMARY KEY, Name TEXT, Flags INTEGER);
            CREATE TABLE Events (
                EventID INTEGER PRIMARY KEY,
                ChatID INTEGER,
                ContactID INTEGER,
                TimeStamp INTEGER,
                Direction INTEGER,
                Type INTEGER
            );
            CREATE TABLE MessageInfo (
                EventID INTEGER PRIMARY KEY,
                Body TEXT,
                PayloadPath TEXT
            );
            INSERT INTO Contact VALUES (1, 'Сергей', 'Сергей', '+79990001122');
            INSERT INTO ChatInfo VALUES (10, 'Сергей Чат', 0);
            INSERT INTO Events VALUES (101, 10, 1, 1715760000000, 0, 1);
            INSERT INTO MessageInfo VALUES (101, 'Первое из viber.db', NULL);
            INSERT INTO Events VALUES (102, 10, 1, 1715760060000, 1, 1);
            INSERT INTO MessageInfo VALUES (102, 'Второе исходящее', NULL);
            """
        )
        conn.commit()
    finally:
        conn.close()

    assert isinstance(reg.detect(db_path), ViberParser)
    db_res = _collect_all(ViberParser(), db_path)
    assert len(db_res) == 1
    assert db_res[0][0].chat.title == "Сергей Чат"
    assert len(db_res[0][1]) == 2
    assert db_res[0][1][0].text == "Первое из viber.db"
    assert db_res[0][1][1].text == "Второе исходящее"

    # Incremental cursor watermark test via parse_viber_sqlite
    inc_chats, max_eid = parse_viber_sqlite(db_path, min_event_id=101)
    assert max_eid == 102
    assert len(inc_chats) == 1
    inc_msgs = list(inc_chats[0].messages)
    assert len(inc_msgs) == 1 and inc_msgs[0].text == "Второе исходящее"


# ---------------------------------------------------------------------------
# 8. Signal (JSON, JSONL, CSV, plaintext + no WhatsApp hijack)
# ---------------------------------------------------------------------------


def test_signal_formats_and_no_whatsapp_hijack(tmp_path: Path):
    sig_dir = tmp_path / "sig_export"
    (sig_dir / "media").mkdir(parents=True)
    (sig_dir / "media" / "pic.jpg").write_bytes(b"SIGNAL_IMG")

    sig_json = sig_dir / "signal_messages.json"
    sig_json.write_text(
        json.dumps(
            {
                "conversation": {"id": "c1", "name": "Денис"},
                "messages": [
                    {
                        "id": "s1",
                        "conversationId": "c1",
                        "type": "incoming",
                        "sent_at": 1715760000000,
                        "source": "Денис",
                        "body": "Привет в Signal!",
                        "attachments": [{"path": "media/pic.jpg", "fileName": "pic.jpg", "contentType": "image/jpeg"}],
                        "reactions": [{"emoji": "👍", "fromId": "me"}],
                    },
                    {
                        "id": "s2",
                        "conversationId": "c1",
                        "type": "outgoing",
                        "sent_at": 1715760060000,
                        "body": "Отвечаю!",
                        "quote": {"id": "s1"},
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    reg = build_default_registry()
    assert isinstance(reg.detect(sig_json), SignalParser)
    res = _collect_all(SignalParser(), sig_json)
    assert len(res) == 1
    pchat, msgs, opened = res[0]
    assert pchat.chat.source == "signal"
    assert len(msgs) == 2
    assert opened[msgs[0].media[0].source_path] == b"SIGNAL_IMG"
    assert msgs[0].reactions[0].emoji == "👍"
    assert msgs[1].reply_to == "s1"

    # Signal plaintext
    sig_txt = tmp_path / "signal_chat.txt"
    sig_txt.write_text(
        "[2024-05-15 10:00] Denis: Hello from signal-export\n"
        "[2024-05-15 10:02] Me: Got it!\n",
        encoding="utf-8",
    )
    assert isinstance(reg.detect(sig_txt), SignalParser)
    res_txt = _collect_all(SignalParser(), sig_txt)
    assert len(res_txt[0][1]) == 2

    # Ensure Signal does NOT hijack WhatsApp ISO TXT!
    wa_iso = tmp_path / "wa_iso.txt"
    wa_iso.write_text(
        "2026-03-01, 08:00 - Alice: First\n"
        "2026-03-01, 08:05 - Bob: Second\n",
        encoding="utf-8",
    )
    assert not SignalParser().can_parse(wa_iso)
    assert isinstance(reg.detect(wa_iso), WhatsAppParser)


# ---------------------------------------------------------------------------
# 9. Twitter / X DM archive (JS prefix, group DM, media inside ZIP)
# ---------------------------------------------------------------------------


def test_twitter_dm_archive_zip_with_media(tmp_path: Path):
    tw_zip = tmp_path / "x_archive.zip"
    account_js = 'window.YTD.account.part0 = [{"account": {"accountId": "100", "username": "myhandle", "accountDisplayName": "My Name"}}]'
    dm_js = 'window.YTD.direct_messages.part0 = ' + json.dumps(
        [
            {
                "dmConversation": {
                    "conversationId": "100-200",
                    "messages": [
                        {
                            "messageCreate": {
                                "id": "9002",
                                "senderId": "200",
                                "recipientId": "100",
                                "createdAt": "2024-05-15T12:05:00.000Z",
                                "text": "Look https://t.co/abc",
                                "urls": [{"url": "https://t.co/abc", "expanded": "https://example.org/full"}],
                                "mediaUrls": ["https://ton.twitter.com/dm/photo.jpg"],
                                "reactions": [{"reactionKey": "heart", "senderId": "100"}],
                            }
                        },
                        {
                            "messageCreate": {
                                "id": "9001",
                                "senderId": "100",
                                "recipientId": "200",
                                "createdAt": "2024-05-15T12:00:00.000Z",
                                "text": "First DM",
                            }
                        },
                    ],
                }
            }
        ]
    )
    with zipfile.ZipFile(tw_zip, "w") as zf:
        zf.writestr("data/account.js", account_js)
        zf.writestr("data/direct-messages.js", dm_js)
        zf.writestr("data/direct_messages_media/9002-photo.jpg", b"TWITTER_DM_JPG")

    reg = build_default_registry()
    assert isinstance(reg.detect(tw_zip), TwitterParser)
    res = _collect_all(TwitterParser(), tw_zip)
    assert len(res) == 1
    pchat, msgs, opened = res[0]
    assert pchat.chat.source == "twitter"
    assert len(msgs) == 2
    assert msgs[0].msg_id == "9001" and msgs[0].author == "My Name"
    assert msgs[1].msg_id == "9002" and "https://example.org/full" in msgs[1].text
    assert len(msgs[1].media) == 1 and not msgs[1].media[0].missing
    assert opened[msgs[1].media[0].source_path] == b"TWITTER_DM_JPG"
    assert len(msgs[1].reactions) == 1


# ---------------------------------------------------------------------------
# 10. Slack workspace export ZIP
# ---------------------------------------------------------------------------


def test_slack_workspace_zip_mentions_threads_files_and_reactions(tmp_path: Path):
    slack_zip = tmp_path / "slack_workspace.zip"
    users = [
        {"id": "U1", "name": "alice", "real_name": "Alice Smith", "profile": {"display_name": "Alice"}},
        {"id": "U2", "name": "bob", "real_name": "Bob Jones", "profile": {"display_name": "Bob"}},
    ]
    channels = [{"id": "C1", "name": "general", "members": ["U1", "U2"], "topic": {"value": "Main"}}]
    dms = [{"id": "D1", "members": ["U1", "U2"]}]
    general_day = [
        {
            "type": "message",
            "subtype": "channel_join",
            "user": "U1",
            "ts": "1715760000.000100",
            "text": "<@U1> has joined the channel",
        },
        {
            "type": "message",
            "user": "U1",
            "ts": "1715760010.000200",
            "thread_ts": "1715760010.000200",
            "reply_count": 1,
            "text": "Привет <@U2>, посмотри <https://example.com/spec|ТЗ> &amp; отпишись!",
            "edited": {"user": "U1", "ts": "1715760020.000000"},
            "reactions": [{"name": "thumbsup", "count": 2, "users": ["U1", "U2"]}],
            "files": [
                {"id": "F1", "name": "spec.pdf", "mimetype": "application/pdf", "size": 12},
                {"id": "F2", "name": "missing.png", "mimetype": "image/png", "size": 99},
            ],
        },
        {
            "type": "message",
            "user": "U2",
            "ts": "1715760060.000300",
            "thread_ts": "1715760010.000200",
            "text": "Принято, <@U1>!",
        },
        {
            "type": "message",
            "subtype": "tombstone",
            "user": "U2",
            "ts": "1715760090.000400",
            "text": "This message was deleted.",
        },
    ]
    dm_day = [
        {"type": "message", "user": "U2", "ts": "1715760200.000100", "text": "Direct hello"}
    ]

    with zipfile.ZipFile(slack_zip, "w") as zf:
        zf.writestr("ws/users.json", json.dumps(users))
        zf.writestr("ws/channels.json", json.dumps(channels))
        zf.writestr("ws/dms.json", json.dumps(dms))
        zf.writestr("ws/general/2024-05-15.json", json.dumps(general_day))
        zf.writestr("ws/general/spec.pdf", b"%PDF-1.4-DOC")
        zf.writestr("ws/D1/2024-05-15.json", json.dumps(dm_day))

    reg = build_default_registry()
    assert isinstance(reg.detect(slack_zip), SlackParser)
    res = _collect_all(SlackParser(), slack_zip)
    assert len(res) == 2

    by_title = {c.chat.title: (c, ms, op) for c, ms, op in res}
    assert "#general" in by_title
    gen_chat, gen_msgs, gen_opened = by_title["#general"]
    assert gen_chat.chat.source == "slack"
    assert gen_chat.chat.chat_type == "channel"
    assert len(gen_msgs) == 4
    assert gen_msgs[0].type == MessageType.SYSTEM
    assert "@Alice" in gen_msgs[0].text

    m_root = gen_msgs[1]
    assert m_root.author == "Alice"
    assert m_root.text == "Привет @Bob, посмотри ТЗ & отпишись!"
    assert m_root.edited is not None
    assert any(e.type == "mention" for e in m_root.entities)
    assert any(e.type == "text_link" and e.extra.get("href") == "https://example.com/spec" for e in m_root.entities)
    assert m_root.reactions[0].emoji == "👍" and m_root.reactions[0].count == 2
    assert len(m_root.media) == 2
    assert not m_root.media[0].missing and gen_opened[m_root.media[0].source_path] == b"%PDF-1.4-DOC"
    assert m_root.media[1].missing

    m_reply = gen_msgs[2]
    assert m_reply.author == "Bob"
    assert m_reply.reply_to == "1715760010.000200"
    assert gen_msgs[3].type == MessageType.DELETED


# ---------------------------------------------------------------------------
# 11. OK.ru (CP1251 HTML + JSON)
# ---------------------------------------------------------------------------


def test_ok_ru_html_cp1251_and_json(tmp_path: Path):
    ok_dir = tmp_path / "ok_archive"
    ok_dir.mkdir()
    (ok_dir / "photo1.jpg").write_bytes(b"OK_PHOTO")
    ok_html = ok_dir / "dialog.html"
    ok_html.write_bytes(
        """<!DOCTYPE html><html><head><meta charset="windows-1251"><title>Одноклассники — Тётя Лена</title></head>
<body>
<h1>Одноклассники — Тётя Лена</h1>
<div class="msg_b" id="ok1">
  <span class="msg_author">Тётя Лена</span>
  <span class="msg_date">12 мая 2024 в 15:30</span>
  <div class="msg_text">С праздником!<br>Вот открытка</div>
  <img src="photo1.jpg" alt="card.jpg">
</div>
</body></html>""".encode("cp1251")
    )

    reg = build_default_registry()
    assert isinstance(reg.detect(ok_html), OKParser)
    res_html = _collect_all(OKParser(), ok_html)
    assert len(res_html) == 1
    pchat_h, msgs_h, opened_h = res_html[0]
    assert pchat_h.chat.source == "ok"
    assert pchat_h.chat.title == "Тётя Лена"
    assert len(msgs_h) == 1
    assert "С праздником!\nВот открытка" == msgs_h[0].text
    assert msgs_h[0].timestamp_utc == datetime(2024, 5, 12, 15, 30, 0, tzinfo=timezone.utc)
    assert opened_h[msgs_h[0].media[0].source_path] == b"OK_PHOTO"

    ok_json = tmp_path / "ok_export.json"
    ok_json.write_text(
        json.dumps(
            {
                "source": "ok",
                "dialogs": [
                    {
                        "id": "d42",
                        "title": "Одноклассники 9Б",
                        "is_group": True,
                        "messages": [
                            {"id": "1", "author": "Олег", "date": "2024-05-15T10:00:00Z", "text": "Встреча выпускников!"}
                        ],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert isinstance(reg.detect(ok_json), OKParser)
    res_json = _collect_all(OKParser(), ok_json)
    assert len(res_json) == 1
    assert res_json[0][0].chat.title == "Одноклассники 9Б"
    assert res_json[0][0].chat.chat_type == "group"
    assert res_json[0][1][0].text == "Встреча выпускников!"


# ---------------------------------------------------------------------------
# 12. Generic CSV/TSV/JSON/JSONL: preview, explicit mapping, canonical autodetect, strict rejection
# ---------------------------------------------------------------------------


def test_generic_preview_mapping_autodetect_and_strict_rejection(tmp_path: Path):
    reg = build_default_registry()

    # 1) Preview semicolon CSV with non-standard headers + explicit mapping + custom source + sibling media
    (tmp_path / "invoice.pdf").write_bytes(b"CRM_PDF")
    crm_csv = tmp_path / "crm_export.csv"
    crm_csv.write_text(
        "when;who;room;body_txt;att\n"
        "15/05/2024 14.30;Менеджер;Клиент А;Отправил счёт;invoice.pdf\n"
        "15/05/2024 14.35;Клиент;Клиент А;Спасибо, оплатил;\n"
        "16/05/2024 09.00;Менеджер;Клиент Б;Добрый день!;\n",
        encoding="utf-8",
    )
    prev = preview_tabular_or_json(crm_csv, max_rows=2)
    assert prev["format"] == "csv"
    assert prev["delimiter"] == ";"
    assert prev["columns"] == ["when", "who", "room", "body_txt", "att"]
    assert len(prev["sample_rows"]) == 2
    assert prev["row_count_estimate"] == 3

    # Non-standard columns must NOT auto-detect without explicit mapping
    assert reg.detect(crm_csv) is None

    opts = {
        "csv_mapping": {
            "date": "when",
            "author": "who",
            "text": "body_txt",
            "chat": "room",
            "media": "att",
            "date_format": "%d/%m/%Y %H.%M",
            "tz_offset_minutes": 180,
            "source_slug": "custom:crm",
        }
    }
    assert isinstance(reg.detect(crm_csv, options=opts), GenericParser)
    res_crm = _collect_all(GenericParser(), crm_csv, options=opts)
    assert len(res_crm) == 2
    c_a, msgs_a, opened_a = res_crm[0]
    assert c_a.chat.source == "custom:crm"
    assert c_a.chat.title == "Клиент А"
    assert msgs_a[0].timestamp_utc == datetime(2024, 5, 15, 11, 30, 0, tzinfo=timezone.utc)
    assert msgs_a[0].source_tz == "UTC+03:00"
    assert opened_a[msgs_a[0].media[0].source_path] == b"CRM_PDF"
    assert res_crm[1][0].chat.title == "Клиент Б"

    # 2) Preview JSONL & canonical ChatBK CSV auto-detect
    jl_file = tmp_path / "feed.jsonl"
    jl_file.write_text(
        json.dumps({"timestamp": "2024-05-15T10:00:00Z", "author": "A", "text": "Line 1"}) + "\n"
        + json.dumps({"timestamp": "2024-05-15T10:01:00Z", "author": "B", "text": "Line 2"}) + "\n",
        encoding="utf-8",
    )
    prev_jl = preview_tabular_or_json(jl_file)
    assert prev_jl["format"] == "jsonl"
    assert prev_jl["suggested_mapping"]["date"] == "timestamp"
    assert isinstance(reg.detect(jl_file), GenericParser)

    chatbk_csv = tmp_path / "chatbk_export.csv"
    chatbk_csv.write_text(
        "timestamp_iso,source,author,type,text\n"
        "2024-05-15T10:00:00+00:00,generic,Алиса,text,Реимпорт из CSV\n",
        encoding="utf-8",
    )
    assert isinstance(reg.detect(chatbk_csv), GenericParser)
    res_re = _collect_all(GenericParser(), chatbk_csv)
    assert len(res_re) == 1 and res_re[0][1][0].text == "Реимпорт из CSV"

    # 3) Strict rejection of broken / arbitrary files (must preserve ExportFormatError in importer/web)
    bad_bin = tmp_path / "notes.bin"
    bad_bin.write_bytes(b"\x00\x01\x02not a chat")
    bad_json = tmp_path / "invalid_broken.json"
    bad_json.write_text("{broken json", encoding="utf-8")
    non_chat_json = tmp_path / "invalid_not_telegram.json"
    non_chat_json.write_text(
        json.dumps({"hello": "world", "numbers": [1, 2, 3], "nested": {"ok": True}}),
        encoding="utf-8",
    )
    non_wa_txt = tmp_path / "invalid_not_whatsapp.txt"
    non_wa_txt.write_text("Just random text\nNot a chat export at all\n", encoding="utf-8")

    for bad_file in (bad_bin, bad_json, non_chat_json, non_wa_txt):
        assert reg.detect(bad_file) is None, f"Unexpectedly matched {bad_file.name}"
