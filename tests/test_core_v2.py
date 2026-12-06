"""Comprehensive tests for ChatBK backend-core v2 (multi-platform, secrets, schema v2, sync CRUD, heatmap, collections)."""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from chatbk.core.db import ArchiveDB, SCHEMA_VERSION
from chatbk.core.dedup import DedupHasher, is_real_ext_msg_id
from chatbk.core.importer import import_export, import_parsed_chats
from chatbk.core.media import MediaStore
from chatbk.core.merge import suggest_merges
from chatbk.core.models import (
    ChatInfo,
    MediaItem,
    Message,
    MessageType,
    ParsedChat,
    Source,
)
from chatbk.core.platforms import (
    BUILTIN_PLATFORMS,
    BUILTIN_PLATFORM_SLUGS,
    format_source_label,
    get_platform_meta,
    list_builtin_platforms,
    normalize_platform_slug,
    sanitize_hex_color,
    slugify_custom_name,
    validate_custom_slug,
)
from chatbk.core.secrets import SecretStore, mask_secret
from chatbk.core.stats import compute_chat_stats
from chatbk.export.pdf import export_chat_pdf, export_favorites_pdf
from chatbk.export.txt import export_chat_csv, export_chat_txt
from chatbk.parsers.base import BaseParser, ParseSession, ParserRegistry


def _msg(
    ext_id: str,
    dt: datetime,
    author: str,
    text: str,
    *,
    source: Source | str = Source.TELEGRAM,
    chat_ext_id: str = "chat-1",
    msg_type: MessageType = MessageType.TEXT,
    media: list[MediaItem] | None = None,
) -> Message:
    return Message(
        source=source,
        chat_id=chat_ext_id,
        msg_id=ext_id,
        timestamp_utc=dt,
        author=author,
        text=text,
        type=msg_type,
        media=media or [],
    )


def _with_hashes(msgs: list[Message]) -> list[tuple[Message, str]]:
    hasher = DedupHasher()
    return [(m, hasher.hash_message(m)) for m in msgs]


def test_platforms_registry_builtins_aliases_and_custom_slugs() -> None:
    builtins = list_builtin_platforms()
    assert len(builtins) == 12
    assert len(BUILTIN_PLATFORMS) == 12
    expected_slugs = {
        "whatsapp",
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
        "generic",
    }
    assert set(BUILTIN_PLATFORM_SLUGS) == expected_slugs

    # Alias normalization
    assert normalize_platform_slug("x") == "twitter"
    assert normalize_platform_slug("X") == "twitter"
    assert normalize_platform_slug("twitter") == "twitter"
    assert normalize_platform_slug("vkontakte") == "vk"
    assert normalize_platform_slug("fb") == "facebook"
    assert normalize_platform_slug("messenger") == "facebook"
    assert normalize_platform_slug("odnoklassniki") == "ok"
    assert normalize_platform_slug("tg") == "telegram"
    assert normalize_platform_slug("wa") == "whatsapp"
    assert normalize_platform_slug("custom:My_App") == "custom:my_app"

    # Key color & label assertions from Magic Patterns / contract
    vk = get_platform_meta("vk")
    assert vk.display_name == "ВКонтакте"
    assert vk.short_label == "VK"
    assert vk.color_light == "#2b5b9e"
    assert vk.color_dark == "#85b2ec"
    assert vk.to_dict()["is_custom"] is False

    tw = get_platform_meta("x")
    assert tw.slug == "twitter"
    assert tw.display_name == "X (Twitter)"
    assert tw.short_label == "X"

    # Custom slug validation & slugification
    assert validate_custom_slug("icq") == "custom:icq"
    assert validate_custom_slug("custom:work_chat-2") == "custom:work_chat-2"
    assert slugify_custom_name("Рабочий чат 2025!") == "rabochiy_chat_2025"
    assert validate_custom_slug(slugify_custom_name("Рабочий чат 2025!")) == "custom:rabochiy_chat_2025"

    with pytest.raises(ValueError):
        validate_custom_slug("vk")  # built-in collision
    with pytest.raises(ValueError):
        validate_custom_slug("x")  # alias collision
    with pytest.raises(ValueError):
        validate_custom_slug("bad slug with spaces!!")
    with pytest.raises(ValueError):
        validate_custom_slug("")

    assert sanitize_hex_color("#aabbcc") == "#aabbcc"
    assert sanitize_hex_color("not-a-color", "#123456") == "#123456"

    # Custom map formatting
    custom_map = {
        "custom:icq": {
            "slug": "custom:icq",
            "display_name": "ICQ Архив",
            "short_label": "ICQ",
            "color_light": "#3a7d44",
            "color_dark": "#8bd696",
            "category": "messenger",
        }
    }
    assert format_source_label(["vk", "custom:icq", "x"], custom_map) == "ВКонтакте, ICQ Архив, X (Twitter)"
    assert format_source_label(["vk", "custom:icq"], custom_map, short=True) == "VK, ICQ"


def test_models_support_all_12_sources_and_custom_strings() -> None:
    for slug in BUILTIN_PLATFORM_SLUGS:
        enum_val = Source(slug)
        assert enum_val.value == slug

    chat = ChatInfo(
        source="custom:mattermost",
        external_id="chan-1",
        title="Команда",
        meta={"workspace": "dev"},
    )
    assert chat.source == "custom:mattermost"
    assert chat.meta == {"workspace": "dev"}

    msg = _msg(
        "m1",
        datetime(2024, 5, 1, 10, 0, tzinfo=timezone.utc),
        "Аня",
        "Привет",
        source="custom:mattermost",
    )
    assert msg.source == "custom:mattermost"

    # Canonical alias normalization in ChatInfo / Message
    chat_x = ChatInfo(source="x", external_id="dm-1", title="DM")
    assert chat_x.source == Source.TWITTER.value


# ---------------------------------------------------------------------------
# 2. Local encrypted SecretStore (DPAPI + Fernet + local-key fallback)
# ---------------------------------------------------------------------------


def test_secret_store_all_backends_roundtrip_and_tamper_detection(tmp_path: Path) -> None:
    assert mask_secret("") == ""
    assert mask_secret("short") == "••••••"
    assert mask_secret("1234567890:ABCdefGHI") == "••••••fGHI"

    backends_to_test = ["local-key"]
    if sys.platform == "win32":
        backends_to_test.append("dpapi")
    try:
        import cryptography.fernet  # noqa: F401
    except ImportError:
        pass
    else:
        backends_to_test.append("fernet")

    for idx, backend in enumerate(backends_to_test):
        vault_dir = tmp_path / f"vault_{idx}_{backend}"
        store = SecretStore(vault_dir, force_backend=backend)
        assert store.backend_name() == backend

        payload = {"bot_token": "9988776655:SUPER_SECRET_TOKEN_XYZ", "api_hash": "deadbeef1234"}
        ref = store.set_secret("conn_1", payload)
        assert ref == "conn_1"
        assert store.has_secret("conn_1") is True
        assert store.get_secret("conn_1") == payload
        assert store.get_secret_hint("conn_1") == "••••••_XYZ"

        # Ensure raw secret plaintext NEVER appears on disk in secrets.vault.json
        vault_file = vault_dir / "secrets.vault.json"
        assert vault_file.is_file()
        raw_text = vault_file.read_text(encoding="utf-8")
        assert "SUPER_SECRET_TOKEN_XYZ" not in raw_text
        assert "deadbeef1234" not in raw_text

        # Re-open from disk with a fresh SecretStore instance
        store2 = SecretStore(vault_dir, force_backend=backend)
        assert store2.get_secret("conn_1") == payload

        # Tamper detection on local-key and fernet (flip a real byte in ciphertext)
        if backend in ("local-key", "fernet"):
            import base64

            vault_doc = json.loads(raw_text)
            raw_bytes = bytearray(base64.b64decode(vault_doc["entries"]["conn_1"]["blob"]))
            raw_bytes[len(raw_bytes) // 2] ^= 0xFF
            vault_doc["entries"]["conn_1"]["blob"] = base64.b64encode(bytes(raw_bytes)).decode("ascii")
            vault_file.write_text(json.dumps(vault_doc), encoding="utf-8")
            with pytest.raises((ValueError, RuntimeError)):
                store2.get_secret("conn_1")
            # Restore before delete test
            vault_file.write_text(raw_text, encoding="utf-8")

        assert store2.delete_secret("conn_1") is True
        assert store2.delete_secret("conn_1") is False
        assert store2.has_secret("conn_1") is False
        assert store2.get_secret("conn_1") is None


# ---------------------------------------------------------------------------
# 3. Schema v0 -> v2 migration & backward compatibility
# ---------------------------------------------------------------------------


def test_schema_v0_to_v2_migration_preserves_existing_data(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v0.db"
    raw = sqlite3.connect(db_path)
    raw.executescript(
        """
        PRAGMA user_version = 0;
        CREATE TABLE merged_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE chats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            external_id TEXT NOT NULL,
            title TEXT NOT NULL,
            chat_type TEXT NOT NULL DEFAULT 'personal',
            merged_group_id INTEGER REFERENCES merged_groups(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(source, external_id)
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
            source TEXT NOT NULL,
            ext_msg_id TEXT NOT NULL,
            dedup_hash TEXT NOT NULL,
            timestamp_utc INTEGER NOT NULL,
            timestamp_iso TEXT NOT NULL,
            source_tz TEXT,
            author TEXT NOT NULL,
            author_id TEXT,
            text TEXT NOT NULL,
            entities_json TEXT NOT NULL DEFAULT '[]',
            msg_type TEXT NOT NULL DEFAULT 'text',
            reply_to_ext_id TEXT,
            forwarded_from TEXT,
            media_json TEXT NOT NULL DEFAULT '[]',
            media_kinds TEXT NOT NULL DEFAULT '',
            edited_iso TEXT,
            reactions_json TEXT NOT NULL DEFAULT '[]',
            extra_json TEXT NOT NULL DEFAULT '{}',
            UNIQUE(chat_id, dedup_hash)
        );
        CREATE VIRTUAL TABLE messages_fts USING fts5(
            text_norm, author_norm, content='', tokenize='unicode61'
        );
        CREATE TABLE imports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            input_name TEXT NOT NULL,
            imported_at TEXT NOT NULL,
            chats_count INTEGER NOT NULL DEFAULT 0,
            added_messages INTEGER NOT NULL DEFAULT 0,
            skipped_duplicates INTEGER NOT NULL DEFAULT 0,
            media_saved INTEGER NOT NULL DEFAULT 0,
            warnings_json TEXT NOT NULL DEFAULT '[]'
        );
        CREATE TABLE favorites (
            msg_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
            note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        INSERT INTO chats (id, source, external_id, title, chat_type, created_at, updated_at)
        VALUES (1, 'whatsapp', 'wa-legacy', 'Мама', 'personal', '2024-01-01T00:00:00+00:00', '2024-01-01T00:00:00+00:00');
        INSERT INTO messages (id, chat_id, source, ext_msg_id, dedup_hash, timestamp_utc, timestamp_iso, author, text)
        VALUES (10, 1, 'whatsapp', 'wa-1', 'hash-legacy-1', 1704067200, '2024-01-01T00:00:00+00:00', 'Мама', 'Старое сообщение с ёлкой');
        INSERT INTO messages_fts (rowid, text_norm, author_norm)
        VALUES (10, 'старое сообщение с елкой', 'мама');
        INSERT INTO favorites (msg_id, note, created_at)
        VALUES (10, 'Важное', '2024-01-02T00:00:00+00:00');
        """
    )
    raw.commit()
    raw.close()

    # Open with ArchiveDB -> should automatically migrate 0 -> 2
    db = ArchiveDB(db_path)
    try:
        assert db.schema_version() == SCHEMA_VERSION == 2

        chats = db.list_chats()
        assert len(chats) == 1
        assert chats[0]["title"] == "Мама"
        assert chats[0]["first_timestamp_utc"] == 1704067200
        assert chats[0]["connection_id"] is None

        favs = db.list_favorites()
        assert favs["total"] == 1
        assert favs["items"][0]["note"] == "Важное"
        assert favs["items"][0]["collection_id"] is None

        hits = db.search_messages("елкой")
        assert hits["total"] == 1

        # Verify new tables and indexes exist
        with db._lock:
            tables = {
                r[0]
                for r in db._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            indexes = {
                r[0]
                for r in db._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }
        for tbl in (
            "custom_platforms",
            "favorite_collections",
            "connections",
            "sync_runs",
            "vault_targets",
            "vault_runs",
        ):
            assert tbl in tables
        for idx in (
            "idx_chats_source",
            "idx_chats_connection",
            "idx_messages_source_ts",
            "idx_messages_has_media_ts",
            "idx_messages_chat_media_ts",
            "idx_sync_runs_conn_started",
            "idx_vault_runs_target_started",
            "idx_favorites_collection",
        ):
            assert idx in indexes
    finally:
        db.close()

    # Idempotent reopen
    db2 = ArchiveDB(db_path)
    try:
        assert db2.schema_version() == 2
        assert db2.get_overview_stats()["messages_count"] == 1
    finally:
        db2.close()


# ---------------------------------------------------------------------------
# 4. Pre-1970 timestamps, first_timestamp_utc, Timeline day heatmap
# ---------------------------------------------------------------------------


def test_pre_1970_timestamps_and_timeline_day_heatmap(tmp_path: Path) -> None:
    db = ArchiveDB(tmp_path / "timeline.db")
    try:
        cid = db.upsert_chat(ChatInfo(source=Source.VK, external_id="vk-1", title="История"))
        m_old = _msg(
            "vk-1",
            datetime(1969, 7, 20, 20, 17, tzinfo=timezone.utc),
            "Архив",
            "Посадка на Луну",
            source=Source.VK,
        )
        m_2023 = _msg(
            "vk-2",
            datetime(2023, 3, 15, 9, 0, tzinfo=timezone.utc),
            "Анна",
            "Весна 2023",
            source=Source.VK,
        )
        m_2024_a = _msg(
            "vk-3",
            datetime(2024, 6, 10, 8, 0, tzinfo=timezone.utc),
            "Анна",
            "Первое 10 июня",
            source=Source.VK,
        )
        m_2024_b = _msg(
            "vk-4",
            datetime(2024, 6, 10, 18, 0, tzinfo=timezone.utc),
            "Борис",
            "Второе 10 июня",
            source=Source.VK,
        )
        m_2024_c = _msg(
            "vk-5",
            datetime(2024, 12, 31, 23, 55, tzinfo=timezone.utc),
            "Анна",
            "С Новым годом",
            source=Source.VK,
        )
        added, skipped = db.insert_messages_batch(
            cid, _with_hashes([m_old, m_2023, m_2024_a, m_2024_b, m_2024_c])
        )
        assert (added, skipped) == (5, 0)

        chat = db.get_chat(f"c:{cid}")
        assert chat is not None
        assert chat["first_timestamp_utc"] < 0
        assert chat["last_timestamp_utc"] > 0

        # Default timeline call returns latest year's days + years + year_list + months
        tl = db.get_chat_timeline(f"c:{cid}")
        assert tl["year"] == 2024
        assert tl["total_messages"] == 5
        assert tl["year_list"] == [2024, 2023, 1969]
        assert tl["available_years"] == [2024, 2023, 1969]
        assert len(tl["months"]) == 2
        assert len(tl["days"]) == 2
        day_june = tl["days"][0]
        assert day_june["date"] == "2024-06-10"
        assert day_june["count"] == 2
        # Verify first_msg_id really points to the chronologically first message of 2024-06-10
        page = db.get_messages(f"c:{cid}", around_msg_id=day_june["first_msg_id"], limit=5)
        assert page["highlight_index"] is not None
        assert page["messages"][page["highlight_index"]]["text"] == "Первое 10 июня"

        # Specific year query
        tl_2023 = db.get_chat_timeline(f"c:{cid}", year=2023)
        assert tl_2023["year"] == 2023
        assert len(tl_2023["days"]) == 1
        assert tl_2023["days"][0]["date"] == "2023-03-15"

        # All-years days mode
        tl_all = db.get_chat_timeline(f"c:{cid}", include_days=True)
        assert tl_all["year"] is None
        assert len(tl_all["days"]) == 4

        # Missing target preserves legacy shape when default args used
        assert db.get_chat_timeline("c:999999") == {"target_id": "c:999999", "years": []}
        missing_with_year = db.get_chat_timeline("c:999999", year=2024)
        assert missing_with_year["days"] == []
        assert missing_with_year["year_list"] == []
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 5. Multi-platform source filtering, live upsert + FTS5 sync
# ---------------------------------------------------------------------------


def test_source_filtering_and_live_upsert_with_fts5_sync(tmp_path: Path) -> None:
    db = ArchiveDB(tmp_path / "multi.db")
    try:
        assert is_real_ext_msg_id("99887766") is True
        assert is_real_ext_msg_id("wa-12") is False
        assert is_real_ext_msg_id("row_3") is False
        assert is_real_ext_msg_id("") is False

        vk_id = db.upsert_chat(ChatInfo(source=Source.VK, external_id="vk-peer-1", title="Олег"))
        dc_id = db.upsert_chat(ChatInfo(source=Source.DISCORD, external_id="dc-chan-1", title="Олег"))
        ig_id = db.upsert_chat(ChatInfo(source=Source.INSTAGRAM, external_id="ig-thread-1", title="Дизайн"))

        photo_vk = MediaItem(
            kind="photo",
            filename="vk_img.jpg",
            stored_relpath="media/aa/vk_img.jpg",
            mime_type="image/jpeg",
        )
        photo_dc = MediaItem(
            kind="photo",
            filename="dc_img.png",
            stored_relpath="media/bb/dc_img.png",
            mime_type="image/png",
        )

        db.insert_messages_batch(
            vk_id,
            _with_hashes([
                _msg(
                    "vk_100",
                    datetime(2024, 4, 1, 10, 0, tzinfo=timezone.utc),
                    "Олег",
                    "Встречаемся в парке",
                    source=Source.VK,
                    media=[photo_vk],
                ),
            ]),
        )
        db.insert_messages_batch(
            dc_id,
            _with_hashes([
                _msg(
                    "dc_200",
                    datetime(2024, 4, 2, 12, 0, tzinfo=timezone.utc),
                    "Олег",
                    "Созвон в парке вечером",
                    source=Source.DISCORD,
                    media=[photo_dc],
                ),
            ]),
        )
        db.insert_messages_batch(
            ig_id,
            _with_hashes([
                _msg(
                    "ig_300",
                    datetime(2024, 4, 3, 14, 0, tzinfo=timezone.utc),
                    "Катя",
                    "Макет в парке готов",
                    source=Source.INSTAGRAM,
                ),
            ]),
        )

        # Merge VK + Discord into one group
        gid = db.create_merged_group([vk_id, dc_id], "Олег (VK + DC)")
        assert gid > 0

        # Source filtering on list_chats includes merged group containing that source
        vk_chats = db.list_chats(source="vk")
        assert len(vk_chats) == 1
        assert vk_chats[0]["target_id"] == f"g:{gid}"
        assert set(vk_chats[0]["sources"]) == {"vk", "discord"}

        ig_chats = db.list_chats(source="instagram")
        assert len(ig_chats) == 1
        assert ig_chats[0]["target_id"] == f"c:{ig_id}"

        # Source filtering on search_messages
        all_hits = db.search_messages("парке")
        assert all_hits["total"] == 3
        dc_hits = db.search_messages("парке", source="discord")
        assert dc_hits["total"] == 1
        assert dc_hits["items"][0]["source"] == "discord"

        # Source filtering on list_media_gallery / get_media_gallery
        all_media = db.list_media_gallery()
        assert all_media["total"] == 2
        vk_media = db.list_media_gallery(source="vk")
        assert vk_media["total"] == 1
        assert vk_media["items"][0]["filename"] == "vk_img.jpg"

        # Live upsert by real ext_msg_id: edit existing Discord message without creating a duplicate!
        edited_dc = _msg(
            "dc_200",
            datetime(2024, 4, 2, 12, 0, tzinfo=timezone.utc),
            "Олег",
            "Созвон перенесли на набережную",
            source=Source.DISCORD,
            media=[photo_dc],
        )
        edited_dc.edited = datetime(2024, 4, 2, 12, 5, tzinfo=timezone.utc)
        inserted, updated, skipped = db.insert_messages_batch_detailed(
            dc_id,
            _with_hashes([edited_dc]),
            upsert_by_ext_id=True,
        )
        assert (inserted, updated, skipped) == (0, 1, 0)
        assert db.get_overview_stats()["messages_count"] == 3

        # Verify FTS5 index removed old term and indexed new term cleanly!
        assert db.search_messages("парке", source="discord")["total"] == 0
        nab_hits = db.search_messages("набережную", source="discord")
        assert nab_hits["total"] == 1
        assert nab_hits["items"][0]["text"] == "Созвон перенесли на набережную"

        # Re-upserting identical content should count as skipped, not updated
        inserted2, updated2, skipped2 = db.insert_messages_batch_detailed(
            dc_id,
            _with_hashes([edited_dc]),
            upsert_by_ext_id=True,
        )
        assert (inserted2, updated2, skipped2) == (0, 0, 1)

        # Synthetic ext_msg_id ("wa-1") must NOT overwrite another message when upsert_by_ext_id=True
        wa_cid = db.upsert_chat(ChatInfo(source=Source.WHATSAPP, external_id="wa-chat", title="Чат"))
        wa_a = _msg("wa-1", datetime(2024, 4, 5, 10, 0, tzinfo=timezone.utc), "А", "Первое", source=Source.WHATSAPP)
        wa_b = _msg("wa-1", datetime(2024, 4, 5, 11, 0, tzinfo=timezone.utc), "А", "Второе", source=Source.WHATSAPP)
        assert db.insert_messages_batch_detailed(wa_cid, _with_hashes([wa_a, wa_b]), upsert_by_ext_id=True) == (2, 0, 0)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 6. Home overview, Custom platforms, Collections, Connections, Vault & Backup
# ---------------------------------------------------------------------------


def test_crud_platforms_collections_connections_vault_and_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "archive.db"
    db = ArchiveDB(db_path)
    try:
        # Custom platforms CRUD
        cp = db.upsert_custom_platform(
            "icq",
            "ICQ Архив",
            short_label="ICQ",
            color_light="#2e6f40",
            color_dark="#7fd196",
            category="messenger",
        )
        assert cp["slug"] == "custom:icq"
        assert cp["is_custom"] is True
        assert len(db.list_custom_platforms()) == 1

        all_plats = db.list_all_platforms()
        assert len(all_plats) == 13
        assert any(p["slug"] == "custom:icq" and p["display_name"] == "ICQ Архив" for p in all_plats)

        # Connections + Sync runs CRUD
        conn = db.create_connection(
            "vk",
            "vk_api",
            "Мой ВК",
            enabled=True,
            schedule_minutes=60,
            config={"peer_limit": 50},
            secret_ref="conn_vk_1",
            next_run_at="2026-05-01T12:00:00+00:00",
        )
        assert conn["id"] > 0
        assert conn["has_secret"] is True
        assert conn["enabled"] is True

        run_id = db.create_sync_run(conn["id"], trigger="manual")
        assert db.finish_sync_run(
            run_id,
            status="success",
            chats_touched=2,
            added_messages=15,
            skipped_duplicates=3,
            media_saved=4,
            details={"pages": 2},
        )
        updated_conn = db.record_connection_result(
            conn["id"],
            status="success",
            added_messages=15,
            next_run_at="2026-05-01T13:00:00+00:00",
            cursor={"last_msg_id": 12345},
        )
        assert updated_conn is not None
        assert updated_conn["total_synced_messages"] == 15
        assert updated_conn["consecutive_failures"] == 0
        assert updated_conn["cursor"] == {"last_msg_id": 12345}

        runs = db.list_sync_runs(connection_id=conn["id"])
        assert len(runs) == 1
        assert runs[0]["connection_name"] == "Мой ВК"
        assert runs[0]["added_messages"] == 15

        # Vault targets + Vault runs CRUD
        vt = db.create_vault_target(
            "Внешний SSD",
            str(tmp_path / "backup_ssd"),
            schedule_minutes=1440,
            include_media=True,
            keep_snapshots=5,
        )
        assert vt["include_media"] is True
        vrun = db.create_vault_run(vt["id"])
        backup_db_file = tmp_path / "backup_ssd" / "snap_1" / "archive.db"
        snap_bytes = db.backup_to_file(backup_db_file)
        assert snap_bytes > 0
        assert backup_db_file.is_file()
        assert db.finish_vault_run(
            vrun,
            status="success",
            snapshot_path=str(backup_db_file),
            db_bytes=snap_bytes,
            media_files_copied=10,
            media_files_skipped=2,
        )
        vruns = db.list_vault_runs(target_id=vt["id"])
        assert len(vruns) == 1
        assert vruns[0]["db_bytes"] == snap_bytes

        # Seed chats for Home overview + Favorite collections
        # 1) Stale manual WA chat (> 60 days old)
        wa_cid = db.upsert_chat(ChatInfo(source=Source.WHATSAPP, external_id="wa-1", title="Бабушка"))
        # 2) Stale manual custom:icq chat (> 60 days old)
        icq_cid = db.upsert_chat(ChatInfo(source="custom:icq", external_id="icq-1", title="Старый друг"))
        # 3) Stale VK chat managed by enabled connection -> should NOT appear in stale_chats
        vk_cid = db.upsert_chat(
            ChatInfo(source=Source.VK, external_id="vk-1", title="Авто-ВК"),
            connection_id=conn["id"],
            account_label="id123",
            last_synced_at="2026-05-01T11:00:00+00:00",
        )

        db.insert_messages_batch(
            wa_cid,
            _with_hashes([
                _msg(
                    "wa_m1",
                    datetime(2023, 5, 10, 10, 0, tzinfo=timezone.utc),
                    "Бабушка",
                    "Приезжай на дачу, малина поспела!",
                    source=Source.WHATSAPP,
                )
            ]),
        )
        db.insert_messages_batch(
            icq_cid,
            _with_hashes([
                _msg(
                    "icq_m1",
                    datetime(2024, 5, 10, 15, 0, tzinfo=timezone.utc),
                    "Друг",
                    "Помнишь наш поход в 2010 году?",
                    source="custom:icq",
                )
            ]),
        )
        db.insert_messages_batch(
            vk_cid,
            _with_hashes([
                _msg(
                    "vk_m1",
                    datetime(2024, 1, 1, 9, 0, tzinfo=timezone.utc),
                    "Коллега",
                    "Синхронизированный чат ВК",
                    source=Source.VK,
                )
            ]),
        )

        # Favorite collections CRUD & filtering
        c_dacha = db.create_favorite_collection("Дача")
        c_friends = db.create_favorite_collection("Друзья")
        assert c_dacha["name"] == "Дача"

        wa_msg_id = db.get_messages(f"c:{wa_cid}")["messages"][0]["id"]
        icq_msg_id = db.get_messages(f"c:{icq_cid}")["messages"][0]["id"]
        assert db.add_favorite(wa_msg_id, note="Малина", collection_id=c_dacha["id"])
        assert db.add_favorite(icq_msg_id, note="Поход", collection_id=c_friends["id"])

        colls = db.list_favorite_collections()
        assert {c["name"]: c["count"] for c in colls} == {"Дача": 1, "Друзья": 1}

        fav_dacha = db.list_favorites(collection_id=c_dacha["id"])
        assert fav_dacha["total"] == 1
        assert fav_dacha["items"][0]["collection_name"] == "Дача"

        # Update collection assignment
        assert db.update_favorite(icq_msg_id, collection_id=c_dacha["id"])
        assert db.list_favorites(collection_id=c_dacha["id"])["total"] == 2

        # Deleting a collection preserves favorites with collection_id=None
        assert db.delete_favorite_collection(c_dacha["id"]) is True
        all_favs = db.list_favorites()
        assert all_favs["total"] == 2
        assert all(item["collection_id"] is None for item in all_favs["items"])

        # Home overview with indexed day-window same-day memories, platform_counts, stale_chats, sync_summary
        home = db.get_home_overview(
            data_dir=tmp_path,
            today_utc=datetime(2026, 5, 10, 12, 0, tzinfo=timezone.utc),
            scheduler_status={"paused": False, "active_runs": 0, "running": True},
        )
        assert len(home["memories"]) == 2  # Both 2023-05-10 and 2024-05-10 matched!
        assert len(home["stale_whatsapp"]) == 1
        stale_sources = {item["source"] for item in home["stale_chats"]}
        assert stale_sources == {"whatsapp", "custom:icq"}  # vk_cid excluded because enabled connection
        assert isinstance(home["platform_counts"], list)
        plat_by_src = {p["source"]: p for p in home["platform_counts"]}
        assert plat_by_src["custom:icq"]["label"] == "ICQ Архив"
        assert plat_by_src["vk"]["messages"] == 1
        assert home["sync_summary"]["active_connections"] == 1
        assert home["sync_summary"]["enabled_connections"] == 1
        assert home["sync_summary"]["last_vault_backup_at"] is not None

        # Verify standalone backup DB can be opened cleanly by ArchiveDB
        backup_check = ArchiveDB(backup_db_file)
        try:
            assert backup_check.schema_version() == 2
            assert len(backup_check.list_connections()) == 1
        finally:
            backup_check.close()

        # Cleanup deletes
        assert db.delete_custom_platform("icq") is True
        assert db.delete_vault_target(vt["id"]) is True
        assert db.delete_connection(conn["id"]) is True
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 7. Importer (import_parsed_chats + signature-safe options), Merge, Stats, Exports
# ---------------------------------------------------------------------------


class _LegacyTwoArgParser(BaseParser):
    name = "generic"
    source_name = "generic"

    def can_parse(self, path: Path) -> bool:
        return path.name == "legacy.dat"

    def parse(self, path: Path, progress_cb=None):  # intentionally NO options parameter
        chat = ChatInfo(source=Source.GENERIC, external_id="legacy-1", title="Старый файл")
        return ParseSession(
            chats=iter([
                ParsedChat(
                    chat=chat,
                    messages=iter([
                        _msg(
                            "g1",
                            datetime(2024, 1, 10, 12, 0, tzinfo=timezone.utc),
                            "Иван",
                            "Из legacy парсера",
                            source=Source.GENERIC,
                        )
                    ]),
                )
            ])
        )


class _OptionsAwareParser(BaseParser):
    name = "slack"
    source_name = "slack"

    def can_parse(self, path: Path) -> bool:
        return path.name == "slack.dat"

    def parse(self, path: Path, progress_cb=None, options=None):
        prefix = (options or {}).get("prefix", "")
        chat = ChatInfo(source=Source.SLACK, external_id="sl-1", title="general")
        return ParseSession(
            chats=iter([
                ParsedChat(
                    chat=chat,
                    messages=iter([
                        _msg(
                            "sl_101",
                            datetime(2024, 2, 10, 12, 0, tzinfo=timezone.utc),
                            "Иван",
                            f"{prefix}Сообщение Slack",
                            source=Source.SLACK,
                        )
                    ]),
                )
            ])
        )


def test_importer_options_compatibility_and_import_parsed_chats(tmp_path: Path) -> None:
    db = ArchiveDB(tmp_path / "imp.db")
    media_store = MediaStore(tmp_path / "media")
    try:
        db.upsert_custom_platform("crm", "Наш CRM", short_label="CRM")

        reg = ParserRegistry()
        reg.register(_LegacyTwoArgParser())
        reg.register(_OptionsAwareParser())

        legacy_file = tmp_path / "legacy.dat"
        legacy_file.write_text("x", encoding="utf-8")
        res1 = import_export(
            db,
            media_store,
            legacy_file,
            registry=reg,
            options={"custom_source": "custom:crm", "chat_title": "Сделка #42"},
        )
        assert res1["added"] == 1
        assert res1["source"] == "custom:crm"
        c1 = db.get_chat(f"c:{res1['chat_ids'][0]}")
        assert c1 is not None
        assert c1["title"] == "Сделка #42"
        assert c1["sources"] == ["custom:crm"]

        slack_file = tmp_path / "slack.dat"
        slack_file.write_text("y", encoding="utf-8")
        res2 = import_export(
            db,
            media_store,
            slack_file,
            registry=reg,
            options={"prefix": "[API] "},
        )
        assert res2["added"] == 1
        msgs2 = db.get_messages(f"c:{res2['chat_ids'][0]}")["messages"]
        assert msgs2[0]["text"] == "[API] Сообщение Slack"

        # Direct live-connector import via import_parsed_chats + media + upsert_by_ext_id
        conn = db.create_connection("discord", "discord_bot", "Сервер")
        run_id = db.create_sync_run(conn["id"], trigger="manual")
        sample_img = tmp_path / "pic.png"
        sample_img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

        parsed_initial = [
            ParsedChat(
                chat=ChatInfo(source=Source.DISCORD, external_id="dc-99", title="Разработка"),
                messages=iter([
                    _msg(
                        "90001",
                        datetime(2024, 3, 1, 9, 0, tzinfo=timezone.utc),
                        "Иван",
                        "Черновик релиза",
                        source=Source.DISCORD,
                        chat_ext_id="dc-99",
                        media=[MediaItem(kind="photo", filename="pic.png", source_path="pic.png")],
                    )
                ]),
                media_opener=lambda rel: (tmp_path / rel).open("rb") if (tmp_path / rel).is_file() else None,
            )
        ]
        live_res1 = import_parsed_chats(
            db,
            media_store,
            parsed_initial,
            source_name="discord",
            input_name="Сервер",
            connection_id=conn["id"],
            sync_run_id=run_id,
            account_label="bot#1",
            upsert_by_ext_id=True,
        )
        assert live_res1["added"] == 1
        assert live_res1["media_saved"] == 1
        dc_chat = db.get_chat(f"c:{live_res1['chat_ids'][0]}")
        assert dc_chat is not None
        assert dc_chat["connection_id"] == conn["id"]
        assert dc_chat["account_label"] == "bot#1"

        # Second sync edits message 90001 in place via upsert_by_ext_id=True
        parsed_edited = [
            ParsedChat(
                chat=ChatInfo(source=Source.DISCORD, external_id="dc-99", title="Разработка"),
                messages=iter([
                    _msg(
                        "90001",
                        datetime(2024, 3, 1, 9, 0, tzinfo=timezone.utc),
                        "Иван",
                        "Финальный релиз v2",
                        source=Source.DISCORD,
                        chat_ext_id="dc-99",
                    )
                ]),
            )
        ]
        live_res2 = import_parsed_chats(
            db,
            media_store,
            parsed_edited,
            source_name="discord",
            input_name="Сервер",
            connection_id=conn["id"],
            upsert_by_ext_id=True,
        )
        assert live_res2["added"] == 0
        assert live_res2["updated"] == 1
        assert db.get_messages(f"c:{live_res1['chat_ids'][0]}")["messages"][0]["text"] == "Финальный релиз v2"
        assert db.get_imports_history()[0]["connection_id"] == conn["id"]
    finally:
        db.close()


def test_multiplatform_merge_stats_and_exports_with_favorites_pdf(tmp_path: Path) -> None:
    db = ArchiveDB(tmp_path / "full.db")
    try:
        db.upsert_custom_platform("work", "КорпЧат", short_label="WRK")

        vk_cid = db.upsert_chat(ChatInfo(source=Source.VK, external_id="vk-d", title="Мария Петрова"))
        wrk_cid = db.upsert_chat(ChatInfo(source="custom:work", external_id="wrk-d", title="Мария Петрова"))

        db.insert_messages_batch(
            vk_cid,
            _with_hashes([
                _msg("v1", datetime(2022, 1, 10, 10, 0, tzinfo=timezone.utc), "Мария", "Привет из ВК", source=Source.VK),
                _msg("v2", datetime(2023, 6, 15, 11, 0, tzinfo=timezone.utc), "Я", "Отлично!", source=Source.VK),
            ]),
        )
        db.insert_messages_batch(
            wrk_cid,
            _with_hashes([
                _msg("w1", datetime(2023, 1, 20, 12, 0, tzinfo=timezone.utc), "Мария", "Привет из рабочего чата", source="custom:work"),
                _msg("w2", datetime(2024, 8, 5, 13, 0, tzinfo=timezone.utc), "Я", "Договорились", source="custom:work"),
            ]),
        )

        # Merge suggestions across VK + custom:work with proportional span fields
        suggestions = suggest_merges(db)
        assert len(suggestions) == 1
        sug = suggestions[0]
        assert "ВКонтакте" in sug["reason"]
        assert "КорпЧат" in sug["reason"]
        assert sug["first_timestamp_utc"] is not None
        assert sug["last_timestamp_utc"] is not None
        assert sug["overlap_start_utc"] is not None
        assert sug["overlap_end_utc"] is not None
        assert sug["overlap_start_utc"] <= sug["overlap_end_utc"]

        gid = db.create_merged_group([vk_cid, wrk_cid], "Мария (все)")

        # Multi-platform stats with by_source & source filter
        st_all = compute_chat_stats(db, "all")
        assert st_all["total_messages"] == 4
        by_src = {entry["source"]: entry for entry in st_all["by_source"]}
        assert set(by_src.keys()) == {"vk", "custom:work"}
        assert by_src["vk"]["label"] == "ВКонтакте"
        assert by_src["custom:work"]["label"] == "КорпЧат"
        assert by_src["vk"]["messages"] == 2
        assert by_src["custom:work"]["chats"] == 1

        st_vk = compute_chat_stats(db, "all", source="vk")
        assert st_vk["total_messages"] == 2

        # Multi-platform TXT, CSV, PDF exports
        txt_path = export_chat_txt(db, f"g:{gid}", tmp_path / "out.txt")
        txt_body = txt_path.read_text(encoding="utf-8")
        assert "ВКонтакте" in txt_body
        assert "КорпЧат" in txt_body
        assert "[VK]" in txt_body
        assert "[WRK]" in txt_body

        csv_path = export_chat_csv(db, f"g:{gid}", tmp_path / "out.csv")
        csv_body = csv_path.read_text(encoding="utf-8-sig")
        assert ",vk," in csv_body
        assert ",custom:work," in csv_body

        pdf_path = export_chat_pdf(db, f"g:{gid}", tmp_path / "out.pdf")
        pdf_bytes = pdf_path.read_bytes()
        assert pdf_bytes.startswith(b"%PDF-1.4")
        assert b"%%EOF" in pdf_bytes

        # Favorites PDF-book export (all favorites, single collection, empty collection)
        coll = db.create_favorite_collection("Важные моменты")
        empty_coll = db.create_favorite_collection("Пустая")
        m_id_1 = db.get_messages(f"c:{vk_cid}")["messages"][0]["id"]
        m_id_2 = db.get_messages(f"c:{wrk_cid}")["messages"][0]["id"]
        db.add_favorite(m_id_1, note="Тёплое воспоминание", collection_id=coll["id"])
        db.add_favorite(m_id_2, note="Рабочая заметка")

        fav_pdf_all = export_favorites_pdf(db, tmp_path / "fav_all.pdf")
        fav_all_bytes = fav_pdf_all.read_bytes()
        assert fav_all_bytes.startswith(b"%PDF-1.4")
        assert b"%%EOF" in fav_all_bytes

        fav_pdf_coll = export_favorites_pdf(db, tmp_path / "fav_coll.pdf", collection_id=coll["id"])
        fav_coll_bytes = fav_pdf_coll.read_bytes()
        assert fav_coll_bytes.startswith(b"%PDF-1.4")
        assert b"%%EOF" in fav_coll_bytes

        fav_pdf_empty = export_favorites_pdf(db, tmp_path / "fav_empty.pdf", collection_id=empty_coll["id"])
        fav_empty_bytes = fav_pdf_empty.read_bytes()
        assert fav_empty_bytes.startswith(b"%PDF-1.4")
        assert b"%%EOF" in fav_empty_bytes
    finally:
        db.close()
