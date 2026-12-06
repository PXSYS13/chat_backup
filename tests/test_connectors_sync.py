"""100% offline test suite for ChatBK connectors, SyncScheduler, and VaultBackupManager."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import threading
import time
import urllib.parse
from typing import Any

import pytest

from chatbk.connectors import (
    CONNECTOR_REGISTRY,
    HttpClient,
    HttpResponse,
    WebhookAuthError,
    get_connector,
    ingest_webhook_payload,
    list_connector_capabilities,
    serialize_connection_dto,
)
from chatbk.connectors.telegram_conn import TelegramMtprotoConnector
from chatbk.core.db import ArchiveDB
from chatbk.core.media import MediaStore
from chatbk.core.models import ChatInfo, Message, Source
from chatbk.core.secrets import SecretStore
from chatbk.sync.scheduler import SyncScheduler, _compute_next_run_iso
from chatbk.sync.vault import VaultBackupManager


def _json_resp(payload: Any, *, status: int = 200, headers: dict[str, str] | None = None) -> HttpResponse:
    return HttpResponse(
        status=status,
        headers={k.lower(): v for k, v in (headers or {"content-type": "application/json"}).items()},
        body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
    )


def _bytes_resp(data: bytes, *, status: int = 200, headers: dict[str, str] | None = None) -> HttpResponse:
    return HttpResponse(
        status=status,
        headers={k.lower(): v for k, v in (headers or {}).items()},
        body=data,
    )


def _create_synthetic_viber_db(db_path: Path, events: list[tuple[int, int, int, int, int, str]]) -> None:
    """Create or append to a minimal Viber Desktop SQLite database."""
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS Contact (
                ContactID INTEGER PRIMARY KEY,
                Name TEXT,
                Number TEXT
            );
            CREATE TABLE IF NOT EXISTS ChatInfo (
                ChatID INTEGER PRIMARY KEY,
                Name TEXT,
                PGType INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS Events (
                EventID INTEGER PRIMARY KEY,
                ChatID INTEGER,
                TimeStamp INTEGER,
                ContactID INTEGER,
                Direction INTEGER
            );
            CREATE TABLE IF NOT EXISTS MessageInfo (
                EventID INTEGER PRIMARY KEY,
                Body TEXT,
                PayloadPath TEXT,
                Type INTEGER DEFAULT 1
            );
            INSERT OR IGNORE INTO Contact (ContactID, Name, Number) VALUES (10, 'Елена', '+79990001122');
            INSERT OR IGNORE INTO ChatInfo (ChatID, Name, PGType) VALUES (1, 'Елена Viber', 0);
            """
        )
        for ev_id, chat_id, ts, contact_id, direction, body in events:
            conn.execute(
                "INSERT OR REPLACE INTO Events (EventID, ChatID, TimeStamp, ContactID, Direction) VALUES (?, ?, ?, ?, ?)",
                (ev_id, chat_id, ts, contact_id, direction),
            )
            conn.execute(
                "INSERT OR REPLACE INTO MessageInfo (EventID, Body, PayloadPath, Type) VALUES (?, ?, NULL, 1)",
                (ev_id, body),
            )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. Registry, capabilities & secret-masking DTO invariant
# ---------------------------------------------------------------------------


def test_connector_registry_and_secret_masking_dto(tmp_path: Path) -> None:
    caps = list_connector_capabilities()
    types = {c["connector_type"] for c in caps}
    assert types == {
        "folder_watch",
        "viber_db",
        "telegram_bot",
        "telegram_mtproto",
        "discord_bot",
        "vk_api",
        "slack_api",
        "http_feed",
    }
    assert set(CONNECTOR_REGISTRY.keys()) == types
    assert get_connector("folder_watch").connector_type == "folder_watch"
    with pytest.raises(ValueError):
        get_connector("nonexistent_connector")

    db = ArchiveDB(tmp_path / "archive.db")
    secrets = SecretStore(tmp_path)
    try:
        raw_secret = "987654321:SUPER_SECRET_BOT_TOKEN_XYZ"
        ref = secrets.set_secret("conn_sec_1", {"bot_token": raw_secret})
        row = db.create_connection(
            "generic",
            "http_feed",
            "Мой Webhook",
            config={"feed_url": "http://127.0.0.1:9999/feed", "accidental_token": "MUST_BE_STRIPPED"},
            secret_ref=ref,
        )
        dto = serialize_connection_dto(row, secrets, is_running=True, base_url="http://127.0.0.1:8765")
        serialized = json.dumps(dto, ensure_ascii=False)
        assert raw_secret not in serialized
        assert "MUST_BE_STRIPPED" not in serialized
        assert "conn_sec_1" not in serialized
        assert dto["has_secret"] is True
        assert dto["secret_hint"] == "••••••_XYZ"
        assert dto["secret_backend"] == secrets.backend_name()
        assert dto["is_running"] is True
        assert dto["webhook_url"] == f"http://127.0.0.1:8765/api/webhooks/{row['id']}"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 2. Folder Watch Connector (auto-import, skip unchanged, re-import modified)
# ---------------------------------------------------------------------------


def test_folder_watch_auto_import_incremental_skip_and_reimport_modified(tmp_path: Path) -> None:
    watch_dir = tmp_path / "cloud_sync"
    sub_dir = watch_dir / "nested"
    sub_dir.mkdir(parents=True)

    wa_file = watch_dir / "WhatsApp Chat with Мама.txt"
    wa_file.write_text(
        "10.05.2024, 09:00 - Мама: Доброе утро!\n"
        "10.05.2024, 09:05 - Я: Привет, мам!\n",
        encoding="utf-8",
    )
    tg_file = sub_dir / "result.json"
    tg_file.write_text(
        json.dumps(
            {
                "name": "Дача TG",
                "type": "personal_chat",
                "id": 777001,
                "messages": [
                    {
                        "id": 1,
                        "type": "message",
                        "date": "2024-05-11T10:00:00",
                        "date_unixtime": "1715421600",
                        "from": "Папа",
                        "from_id": "user1",
                        "text": "Поехали на дачу",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    # Stray non-export file in shared folder must not break auto-detect sync
    (watch_dir / "README.txt").write_text("Просто заметка, не экспорт чата.", encoding="utf-8")

    db = ArchiveDB(tmp_path / "archive.db")
    media = MediaStore(tmp_path / "media")
    try:
        conn_row = db.create_connection(
            "generic",
            "folder_watch",
            "Облачная папка",
            config={"watch_dir": str(watch_dir), "recursive": True, "source_hint": ""},
        )
        connector = get_connector("folder_watch")

        t_res = connector.test_connection(conn_row["config"], {})
        assert t_res.ok is True

        # First sync: imports both WA txt and nested TG export folder
        res1 = connector.sync(db, media, conn_row, {})
        assert res1.status == "success"
        assert res1.added_messages == 3
        assert res1.chats_touched == 2
        assert res1.new_cursor is not None
        assert res1.new_cursor["processed_files_count"] >= 2

        db.update_connection_cursor(conn_row["id"], res1.new_cursor)
        conn_row = db.get_connection(conn_row["id"])
        assert conn_row is not None

        # Second sync with unchanged files: skips everything, adds 0
        res2 = connector.sync(db, media, conn_row, {})
        assert res2.status == "success"
        assert res2.added_messages == 0
        assert res2.details["skipped_unchanged"] >= 2

        # Modify WA file by appending 1 new message -> re-imports ONLY the 1 new message
        wa_file.write_text(
            "10.05.2024, 09:00 - Мама: Доброе утро!\n"
            "10.05.2024, 09:05 - Я: Привет, мам!\n"
            "10.05.2024, 09:15 - Мама: Купи хлеб по дороге\n",
            encoding="utf-8",
        )
        res3 = connector.sync(db, media, conn_row, {})
        assert res3.status == "success"
        assert res3.added_messages == 1
        assert res3.skipped_duplicates == 2
        assert db.get_overview_stats()["messages_count"] == 4
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 3. Telegram Bot API (pagination, attachment, edit upsert, cursor advance)
# ---------------------------------------------------------------------------


def test_telegram_bot_pagination_edit_upsert_and_media(tmp_path: Path) -> None:
    calls: list[str] = []
    fake_jpg = b"\xff\xd8\xff\xe0" + b"\x00" * 64

    def _transport(method: str, url: str, headers: dict[str, str], data: bytes | None, timeout: float) -> HttpResponse:
        calls.append(url)
        if url.endswith("/getMe"):
            return _json_resp({"ok": True, "result": {"id": 555, "username": "chatbk_test_bot"}})
        if "/getFile?" in url:
            return _json_resp({"ok": True, "result": {"file_path": "photos/file_1.jpg"}})
        if "/file/bot" in url:
            return _bytes_resp(fake_jpg)
        if "/getUpdates?" in url:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            offset = int(qs.get("offset", ["0"])[0])
            if offset == 0:
                return _json_resp(
                    {
                        "ok": True,
                        "result": [
                            {
                                "update_id": 100,
                                "message": {
                                    "message_id": 42,
                                    "date": 1715000000,
                                    "chat": {"id": -100999, "title": "Семья TG", "type": "supergroup"},
                                    "from": {"id": 11, "first_name": "Аня"},
                                    "caption": "Смотрите фото",
                                    "photo": [{"file_id": "fid_1", "width": 800, "height": 600, "file_size": 68}],
                                },
                            },
                            {
                                "update_id": 101,
                                "edited_message": {
                                    "message_id": 42,
                                    "date": 1715000000,
                                    "edit_date": 1715000120,
                                    "chat": {"id": -100999, "title": "Семья TG", "type": "supergroup"},
                                    "from": {"id": 11, "first_name": "Аня"},
                                    "caption": "Смотрите обновлённое фото!",
                                    "photo": [{"file_id": "fid_1", "width": 800, "height": 600, "file_size": 68}],
                                },
                            },
                        ],
                    }
                )
            return _json_resp({"ok": True, "result": []})
        return _json_resp({"ok": False, "description": "unexpected"}, status=404)

    http = HttpClient(transport=_transport, sleep_fn=lambda _: None)
    db = ArchiveDB(tmp_path / "archive.db")
    media = MediaStore(tmp_path / "media")
    try:
        connector = get_connector("telegram_bot")
        t_res = connector.test_connection({}, {"bot_token": "123:ABC"}, http_client=http)
        assert t_res.ok is True
        assert "@chatbk_test_bot" in str(t_res.account_info)

        conn_row = db.create_connection("telegram", "telegram_bot", "Семейный бот", config={"download_media": True})
        res = connector.sync(db, media, conn_row, {"bot_token": "123:ABC"}, http_client=http)
        assert res.status == "success"
        assert res.added_messages == 1
        assert res.updated_messages == 1
        assert res.media_saved == 1
        assert res.new_cursor == {"offset": 102}

        # Verify no duplicate row was created for message_id 42 and FTS5 indexed edited text!
        assert db.get_overview_stats()["messages_count"] == 1
        hits = db.search_messages("обновленное")
        assert hits["total"] == 1
        assert hits["items"][0]["text"] == "Смотрите обновлённое фото!"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 4. Telegram MTProto graceful unavailable behavior when telethon absent
# ---------------------------------------------------------------------------


def test_telegram_mtproto_graceful_when_telethon_absent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("chatbk.connectors.telegram_conn._telethon_available", lambda: False)
    connector = TelegramMtprotoConnector()
    cap = connector.capability()
    assert cap.available is False
    assert cap.missing_dependency == "telethon"
    assert cap.install_hint == "pip install telethon"
    assert cap.supports_auth_flow is True

    t_res = connector.test_connection({"phone": "+7999"}, {"api_id": "123", "api_hash": "abc"})
    assert t_res.ok is False
    assert "telethon" in (t_res.error or "").lower()

    a_res = connector.auth_step(
        {"id": 1, "config": {"phone": "+7999"}, "auth_state": "unauthenticated"},
        {"api_id": "123", "api_hash": "abc"},
        {"action": "send_code"},
        data_dir=tmp_path,
    )
    assert a_res.ok is False
    assert "telethon" in (a_res.error or "").lower()

    db = ArchiveDB(tmp_path / "archive.db")
    media = MediaStore(tmp_path / "media")
    try:
        s_res = connector.sync(db, media, {"id": 1, "config": {}, "cursor": {}}, {})
        assert s_res.status == "error"
        assert "telethon" in (s_res.error_message or "").lower()
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 5. Discord Bot REST API v10 (429 Retry-After, pagination, attachments)
# ---------------------------------------------------------------------------


def test_discord_bot_pagination_429_retry_and_attachments(tmp_path: Path) -> None:
    sleep_calls: list[float] = []
    msg_req_count = 0

    def _transport(method: str, url: str, headers: dict[str, str], data: bytes | None, timeout: float) -> HttpResponse:
        nonlocal msg_req_count
        if "discord.com/api/v10" in url:
            assert headers.get("Authorization") == "Bot DC_SECRET"
        if url.endswith("/users/@me"):
            return _json_resp({"id": "999", "username": "ArchiveBot"})
        if url.endswith("/users/@me/guilds"):
            return _json_resp([{"id": "g1", "name": "DevGuild"}])
        if url.endswith("/guilds/g1/channels"):
            return _json_resp([{"id": "ch1", "name": "general", "type": 0}])
        if "/channels/ch1/messages" in url:
            msg_req_count += 1
            if msg_req_count == 1:
                # Simulate HTTP 429 rate limit
                return _json_resp(
                    {"message": "Rate limited", "retry_after": 0.2},
                    status=429,
                    headers={"Retry-After": "0.2"},
                )
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            if "after" not in qs:
                return _json_resp(
                    [
                        {
                            "id": "1002",
                            "content": "Второе сообщение",
                            "timestamp": "2024-06-01T12:05:00+00:00",
                            "author": {"id": "u2", "global_name": "Борис"},
                            "message_reference": {"message_id": "1001"},
                            "reactions": [{"emoji": {"name": "🔥"}, "count": 2}],
                            "attachments": [
                                {
                                    "id": "att1",
                                    "filename": "screen.png",
                                    "url": "https://cdn.local.test/screen.png",
                                    "content_type": "image/png",
                                    "size": 16,
                                }
                            ],
                        },
                        {
                            "id": "1001",
                            "content": "Первое сообщение",
                            "timestamp": "2024-06-01T12:00:00+00:00",
                            "author": {"id": "u1", "username": "anna"},
                            "attachments": [],
                        },
                    ]
                )
            return _json_resp([])
        if url == "https://cdn.local.test/screen.png":
            return _bytes_resp(b"\x89PNG\r\n\x1a\n" + b"\x01" * 8)
        return _json_resp({"error": "not_found"}, status=404)

    http = HttpClient(transport=_transport, sleep_fn=lambda s: sleep_calls.append(s))
    db = ArchiveDB(tmp_path / "archive.db")
    media = MediaStore(tmp_path / "media")
    try:
        connector = get_connector("discord_bot")
        t_res = connector.test_connection({}, {"bot_token": "DC_SECRET"}, http_client=http)
        assert t_res.ok is True
        assert "ArchiveBot" in str(t_res.account_info)

        conn_row = db.create_connection("discord", "discord_bot", "Сервер", config={"download_media": True})
        res = connector.sync(db, media, conn_row, {"bot_token": "DC_SECRET"}, http_client=http)
        assert res.status == "success"
        assert res.added_messages == 2
        assert res.media_saved == 1
        assert sleep_calls == [0.2]  # 429 Retry-After was respected!
        assert res.new_cursor == {"channels": {"ch1": "1002"}}

        chats = db.list_chats(source="discord")
        assert len(chats) == 1
        assert chats[0]["title"] == "DevGuild · #general"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 6. VK API v5.199 (conversations, history, rate-limit retry, cursor)
# ---------------------------------------------------------------------------


def test_vk_api_sync_and_cursor_advance(tmp_path: Path) -> None:
    vk_hist_calls = 0

    def _transport(method: str, url: str, headers: dict[str, str], data: bytes | None, timeout: float) -> HttpResponse:
        nonlocal vk_hist_calls
        form = urllib.parse.parse_qs((data or b"").decode("utf-8"))
        assert form.get("access_token") == ["vk_tok_123"]
        if url.endswith("/users.get"):
            return _json_resp({"response": [{"id": 100, "first_name": "Иван", "last_name": "Петров"}]})
        if url.endswith("/messages.getConversations"):
            return _json_resp(
                {
                    "response": {
                        "count": 1,
                        "items": [{"conversation": {"peer": {"id": 200, "type": "user"}}}],
                        "profiles": [{"id": 200, "first_name": "Ольга", "last_name": "Сидорова"}],
                    }
                }
            )
        if url.endswith("/messages.getHistory"):
            vk_hist_calls += 1
            if vk_hist_calls == 1:
                # Simulate VK error code 6 ("Too many requests per second")
                return _json_resp({"error": {"error_code": 6, "error_msg": "Too many requests per second"}})
            return _json_resp(
                {
                    "response": {
                        "count": 2,
                        "items": [
                            {"id": 502, "from_id": 100, "out": 1, "date": 1715100100, "text": "Да, договорились!"},
                            {"id": 501, "from_id": 200, "out": 0, "date": 1715100000, "text": "Идём в кино?"},
                        ],
                        "profiles": [
                            {"id": 100, "first_name": "Иван", "last_name": "Петров"},
                            {"id": 200, "first_name": "Ольга", "last_name": "Сидорова"},
                        ],
                    }
                }
            )
        return _json_resp({"error": {"error_code": 3, "error_msg": "Unknown method"}})

    http = HttpClient(transport=_transport, sleep_fn=lambda _: None)
    db = ArchiveDB(tmp_path / "archive.db")
    media = MediaStore(tmp_path / "media")
    try:
        connector = get_connector("vk_api")
        t_res = connector.test_connection({}, {"access_token": "vk_tok_123"}, http_client=http)
        assert t_res.ok is True
        assert "Иван Петров" in str(t_res.account_info)

        conn_row = db.create_connection("vk", "vk_api", "Мой ВК")
        res = connector.sync(db, media, conn_row, {"access_token": "vk_tok_123"}, http_client=http)
        assert res.status == "success"
        assert res.added_messages == 2
        assert res.new_cursor == {"peers": {"200": 502}}

        # Second sync with updated cursor sees <= 502 and adds 0
        db.update_connection_cursor(conn_row["id"], res.new_cursor)
        conn_row2 = db.get_connection(conn_row["id"])
        assert conn_row2 is not None
        res2 = connector.sync(db, media, conn_row2, {"access_token": "vk_tok_123"}, http_client=http)
        assert res2.status == "success"
        assert res2.added_messages == 0
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 7. Slack Web API (users.list, conversations.list, history, replies, mentions)
# ---------------------------------------------------------------------------


def test_slack_api_sync_mentions_and_threads(tmp_path: Path) -> None:
    def _transport(method: str, url: str, headers: dict[str, str], data: bytes | None, timeout: float) -> HttpResponse:
        assert headers.get("Authorization") == "Bearer xoxb-test"
        if "/auth.test" in url:
            return _json_resp({"ok": True, "team": "Acme", "user": "archiver"})
        if "/users.list" in url:
            return _json_resp(
                {
                    "ok": True,
                    "members": [
                        {"id": "U1", "profile": {"display_name": "Алиса"}},
                        {"id": "U2", "profile": {"real_name": "Дмитрий"}},
                    ],
                }
            )
        if "/conversations.list" in url:
            return _json_resp({"ok": True, "channels": [{"id": "C1", "name": "backend"}]})
        if "/conversations.history" in url:
            return _json_resp(
                {
                    "ok": True,
                    "messages": [
                        {
                            "ts": "1715200000.000100",
                            "user": "U1",
                            "text": "Привет <@U2>, посмотри <https://example.local/doc|Документацию>",
                            "reply_count": 1,
                        }
                    ],
                    "has_more": False,
                }
            )
        if "/conversations.replies" in url:
            return _json_resp(
                {
                    "ok": True,
                    "messages": [
                        {"ts": "1715200000.000100", "user": "U1", "text": "Parent"},
                        {
                            "ts": "1715200060.000200",
                            "thread_ts": "1715200000.000100",
                            "user": "U2",
                            "text": "Готово, <@U1>!",
                        },
                    ],
                }
            )
        return _json_resp({"ok": False, "error": "unknown_method"})

    http = HttpClient(transport=_transport, sleep_fn=lambda _: None)
    db = ArchiveDB(tmp_path / "archive.db")
    media = MediaStore(tmp_path / "media")
    try:
        connector = get_connector("slack_api")
        t_res = connector.test_connection({}, {"bot_token": "xoxb-test"}, http_client=http)
        assert t_res.ok is True
        assert "Acme" in str(t_res.account_info)

        conn_row = db.create_connection("slack", "slack_api", "Acme Slack")
        res = connector.sync(db, media, conn_row, {"bot_token": "xoxb-test"}, http_client=http)
        assert res.status == "success"
        assert res.added_messages == 2
        assert res.new_cursor == {"channels": {"C1": "1715200060.000200"}}

        chats = db.list_chats(source="slack")
        assert len(chats) == 1
        msgs = db.get_messages(chats[0]["target_id"])["messages"]
        assert "@Дмитрий" in msgs[0]["text"]
        assert "Документацию (https://example.local/doc)" in msgs[0]["text"]
        assert "@Алиса" in msgs[1]["text"]
        assert msgs[1]["reply_to"] == "1715200000.000100"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 8. HTTP Feed poll + Push Webhook HMAC token verification
# ---------------------------------------------------------------------------


def test_http_feed_poll_and_webhook_auth(tmp_path: Path) -> None:
    seen_urls: list[str] = []

    def _transport(method: str, url: str, headers: dict[str, str], data: bytes | None, timeout: float) -> HttpResponse:
        seen_urls.append(url)
        assert headers.get("X-ChatBK-Token") == "secret_hook_99"
        return _json_resp(
            {
                "messages": [
                    {
                        "id": "feed_1",
                        "date": "2024-07-01T10:00:00Z",
                        "author": "Бот",
                        "text": "Событие из HTTP ленты",
                    }
                ],
                "next_cursor": "cur_42",
            }
        )

    http = HttpClient(transport=_transport, sleep_fn=lambda _: None)
    db = ArchiveDB(tmp_path / "archive.db")
    media = MediaStore(tmp_path / "media")
    secrets = SecretStore(tmp_path)
    try:
        ref = secrets.set_secret("hook_sec", {"auth_token": "secret_hook_99"})
        conn_row = db.create_connection(
            "generic",
            "http_feed",
            "Мониторинг",
            config={"feed_url": "http://127.0.0.1:9999/feed.json", "chat_title": "Алерты"},
            secret_ref=ref,
        )
        connector = get_connector("http_feed")
        res = connector.sync(db, media, conn_row, {"auth_token": "secret_hook_99"}, http_client=http)
        assert res.status == "success"
        assert res.added_messages == 1
        assert res.new_cursor == {"since": "cur_42"}

        # Webhook auth checks: missing -> 401, wrong -> 403, valid -> imports!
        with pytest.raises(WebhookAuthError) as exc_missing:
            ingest_webhook_payload(db, media, secrets, conn_row["id"], {"text": "hack"}, header_token=None)
        assert exc_missing.value.status_code == 401

        with pytest.raises(WebhookAuthError) as exc_wrong:
            ingest_webhook_payload(db, media, secrets, conn_row["id"], {"text": "hack"}, header_token="wrong_tok")
        assert exc_wrong.value.status_code == 403

        wh_res = ingest_webhook_payload(
            db,
            media,
            secrets,
            conn_row["id"],
            {"id": "wh_100", "date": "2024-07-02T11:00:00Z", "author": "Сервер", "text": "Деплой завершён"},
            header_token="secret_hook_99",
        )
        assert wh_res["ok"] is True
        assert wh_res["added_messages"] == 1
        runs = db.list_sync_runs(connection_id=conn_row["id"])
        assert runs[0]["trigger"] == "webhook"
        assert runs[0]["status"] == "success"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 9. Viber Desktop SQLite incremental connector
# ---------------------------------------------------------------------------


def test_viber_db_connector_incremental_event_id_sync(tmp_path: Path) -> None:
    viber_db = tmp_path / "viber.db"
    _create_synthetic_viber_db(
        viber_db,
        [
            (10, 1, 1715300000, 10, 0, "Привет в Viber!"),
            (11, 1, 1715300060, 10, 1, "Привет, всё супер!"),
        ],
    )

    db = ArchiveDB(tmp_path / "archive.db")
    media = MediaStore(tmp_path / "media")
    try:
        conn_row = db.create_connection("viber", "viber_db", "Мой Viber", config={"db_path": str(viber_db)})
        connector = get_connector("viber_db")

        t_res = connector.test_connection(conn_row["config"], {})
        assert t_res.ok is True

        res1 = connector.sync(db, media, conn_row, {})
        assert res1.status == "success"
        assert res1.added_messages == 2
        assert res1.new_cursor == {"last_event_id": 11}

        db.update_connection_cursor(conn_row["id"], res1.new_cursor)
        conn_row2 = db.get_connection(conn_row["id"])
        assert conn_row2 is not None

        # Append one new message with EventID=12 and sync incrementally
        _create_synthetic_viber_db(viber_db, [(12, 1, 1715300120, 10, 0, "Новое сообщение 12")])
        res2 = connector.sync(db, media, conn_row2, {})
        assert res2.status == "success"
        assert res2.added_messages == 1
        assert res2.new_cursor == {"last_event_id": 12}
        assert db.get_overview_stats()["messages_count"] == 3
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 10. VaultBackupManager (WAL snapshot, incremental media mirror, rotation, manifest)
# ---------------------------------------------------------------------------


def test_vault_backup_wal_snapshot_incremental_media_and_rotation(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    backup_dir = tmp_path / "external_vault"
    data_dir.mkdir()

    db = ArchiveDB(data_dir / "archive.db")
    media = MediaStore(data_dir / "media")
    try:
        cid = db.upsert_chat(ChatInfo(source=Source.TELEGRAM, external_id="tg-1", title="Семья"))
        from chatbk.core.dedup import DedupHasher

        m1 = Message(
            source=Source.TELEGRAM,
            chat_id="tg-1",
            msg_id="1",
            timestamp_utc=datetime(2024, 5, 1, 10, 0, tzinfo=timezone.utc),
            author="Аня",
            text="Важное сообщение для бэкапа",
        )
        db.insert_messages_batch(cid, [(m1, DedupHasher().hash_message(m1))])

        # Store 2 media files inside <data_dir>/media/
        import io

        media.save_stream(io.BytesIO(b"photo-bytes-1"), "p1.jpg")
        media.save_stream(io.BytesIO(b"photo-bytes-222"), "p2.jpg")

        target = db.create_vault_target(
            "Внешний диск",
            str(backup_dir),
            schedule_minutes=1440,
            include_media=True,
            keep_snapshots=2,
        )
        mgr = VaultBackupManager(db, data_dir)

        # Run 1: copies both media files
        r1 = mgr.run_backup(target["id"])
        assert r1["ok"] is True
        assert r1["db_bytes"] > 0
        assert r1["media_files_copied"] == 2
        assert r1["media_files_skipped"] == 0
        assert (backup_dir / "archive_latest.db").is_file()
        assert (backup_dir / "vault_manifest.json").is_file()

        # Run 2: skips both already-mirrored media files!
        r2 = mgr.run_backup(target["id"])
        assert r2["ok"] is True
        assert r2["media_files_copied"] == 0
        assert r2["media_files_skipped"] == 2

        # Run 3 & 4: rotation keeps strictly keep_snapshots=2 newest snapshots
        r3 = mgr.run_backup(target["id"])
        r4 = mgr.run_backup(target["id"])
        assert r3["ok"] is True and r4["ok"] is True

        snaps = list((backup_dir / "snapshots").glob("archive_*.db"))
        assert len(snaps) == 2

        manifest = json.loads((backup_dir / "vault_manifest.json").read_text(encoding="utf-8"))
        assert manifest["schema_version"] == 2
        assert len(manifest["snapshots"]) == 2
        assert manifest["overview_stats"]["messages_count"] == 1

        # Verify backup SQLite snapshot is a valid readable DB containing our message
        check_db = ArchiveDB(backup_dir / "archive_latest.db")
        try:
            assert check_db.get_overview_stats()["messages_count"] == 1
        finally:
            check_db.close()

        # Safety guard: reject destination inside data_dir
        bad_target = db.create_vault_target("Плохая цель", str(data_dir / "inside_backup"))
        r_bad = mgr.run_backup(bad_target["id"])
        assert r_bad["ok"] is False
        assert r_bad["status"] == "error"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 11. SyncScheduler (pause/resume, trigger, concurrency lock, backoff, shutdown)
# ---------------------------------------------------------------------------


def test_sync_scheduler_lifecycle_locks_backoff_and_dto(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    watch_dir = tmp_path / "watched"
    vault_dir = tmp_path / "vault_out"
    data_dir.mkdir()
    watch_dir.mkdir()

    (watch_dir / "WhatsApp Chat with Друг.txt").write_text(
        "12.05.2024, 14:00 - Друг: Тест планировщика!\n",
        encoding="utf-8",
    )

    db = ArchiveDB(data_dir / "archive.db")
    media = MediaStore(data_dir / "media")
    secrets = SecretStore(data_dir)
    sched = SyncScheduler(db, media, secrets, data_dir, poll_interval_sec=0.1)

    try:
        # Backoff math check
        t0 = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
        assert _compute_next_run_iso(0, now=t0) is None
        assert _compute_next_run_iso(60, consecutive_failures=0, now=t0) == "2026-05-01T13:00:00+00:00"
        assert _compute_next_run_iso(60, consecutive_failures=2, now=t0) == "2026-05-01T16:00:00+00:00"
        assert _compute_next_run_iso(60, consecutive_failures=10, now=t0) == "2026-05-02T12:00:00+00:00"

        sched.start()
        assert sched.get_status()["running"] is True
        assert sched.is_paused() is False

        sched.pause()
        assert sched.is_paused() is True
        assert sched.get_status()["paused"] is True

        conn = db.create_connection(
            "generic",
            "folder_watch",
            "Автопапка",
            enabled=True,
            schedule_minutes=60,
            config={"watch_dir": str(watch_dir)},
        )
        vt = db.create_vault_target("Бэкап", str(vault_dir), enabled=True, schedule_minutes=1440)

        # Manual trigger executes even while scheduled ticks are paused
        run_id = sched.trigger_connection(conn["id"], trigger="manual")
        assert run_id > 0
        # Triggering vault target concurrently
        vrun_id = sched.trigger_vault_target(vt["id"])
        assert vrun_id > 0

        assert sched.wait_idle(timeout=10.0) is True

        runs = db.list_sync_runs(connection_id=conn["id"])
        assert len(runs) == 1
        assert runs[0]["status"] == "success"
        assert runs[0]["added_messages"] == 1

        vruns = db.list_vault_runs(target_id=vt["id"])
        assert len(vruns) == 1
        assert vruns[0]["status"] == "success"

        # Test connection through scheduler facade
        t_out = sched.test_connection(conn["id"])
        assert t_out["ok"] is True

        # Deduplicated concurrent trigger lock test using a slow mock HTTP connector
        gate = threading.Event()
        entered = threading.Event()

        def _slow_transport(method: str, url: str, headers: dict[str, str], data: bytes | None, timeout: float) -> HttpResponse:
            entered.set()
            gate.wait(timeout=3.0)
            return _json_resp({"messages": []})

        sched.http_client = HttpClient(transport=_slow_transport, sleep_fn=lambda _: None)
        slow_conn = db.create_connection(
            "generic",
            "http_feed",
            "Медленная лента",
            enabled=True,
            schedule_minutes=0,
            config={"feed_url": "http://127.0.0.1:9999/slow"},
        )
        rid_a = sched.trigger_connection(slow_conn["id"])
        assert entered.wait(timeout=3.0) is True
        rid_b = sched.trigger_connection(slow_conn["id"])
        assert rid_a == rid_b  # Concurrent duplicate trigger collapsed to active run!
        assert sched.is_connection_running(slow_conn["id"]) is True
        gate.set()
        assert sched.wait_idle(timeout=10.0) is True
        assert sched.is_connection_running(slow_conn["id"]) is False

        # Trigger all enabled
        all_rids = sched.trigger_all_enabled()
        assert len(all_rids) == 2
        assert sched.wait_idle(timeout=10.0) is True

        # Resume & DTO listing
        sched.resume()
        assert sched.is_paused() is False
        dtos = sched.list_connections_dto()
        assert len(dtos) == 2
        assert len(sched.list_vault_targets_dto()) == 1
    finally:
        sched.stop(timeout=5.0)
        assert sched.get_status()["running"] is False
        db.close()
