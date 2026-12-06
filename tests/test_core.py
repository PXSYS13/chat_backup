"""Comprehensive Stage 3 tests: SQLite + FTS5, dedup, MediaStore, merge, importer, and 50k perf."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from chatbk.core.db import ArchiveDB
from chatbk.core.dedup import DedupHasher, build_fts_query, compute_dedup_hash, normalize_ru
from chatbk.core.importer import ImportProgress, import_export
from chatbk.core.media import MediaStore, safe_fs_path
from chatbk.core.merge import merge_chats, suggest_merges, unmerge_group
from chatbk.core.models import (
    ChatInfo,
    MediaItem,
    Message,
    MessageType,
    ParsedChat,
    Reaction,
    Source,
    TextEntity,
)
from chatbk.parsers.base import BaseParser, ExportFormatError, ParserRegistry, ParseSession


def _dt(
    year: int,
    month: int,
    day: int,
    hour: int = 12,
    minute: int = 0,
    second: int = 0,
) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)


def _make_msg(
    *,
    source: str = Source.WHATSAPP.value,
    chat_id: str = "chat_1",
    msg_id: str = "1",
    ts: datetime | None = None,
    author: str = "Иван",
    text: str = "Привет!",
    msg_type: MessageType = MessageType.TEXT,
    entities: list[TextEntity] | None = None,
    reply_to: str | None = None,
    forwarded_from: str | None = None,
    media: list[MediaItem] | None = None,
    edited: datetime | None = None,
    reactions: list[Reaction] | None = None,
    extra: dict[str, Any] | None = None,
) -> Message:
    return Message(
        source=source,
        chat_id=chat_id,
        msg_id=msg_id,
        timestamp_utc=ts or _dt(2026, 5, 1, 10, 0, 0),
        author=author,
        text=text,
        entities=entities or [],
        type=msg_type,
        reply_to=reply_to,
        forwarded_from=forwarded_from,
        media=media or [],
        edited=edited,
        reactions=reactions or [],
        extra=extra or {},
    )


# ---------------------------------------------------------------------------
# 1. Normalization, FTS5 Russian search, punctuation safety, and filters
# ---------------------------------------------------------------------------


def test_sqlite_fts5_available() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE VIRTUAL TABLE t USING fts5(x, tokenize='unicode61')")
        conn.execute("INSERT INTO t(x) VALUES ('ежик')")
        row = conn.execute("SELECT rowid FROM t WHERE t MATCH '\"еж\"*'").fetchone()
        assert row is not None
    finally:
        conn.close()


def test_normalize_ru_and_build_fts_query() -> None:
    assert normalize_ru("Ёжик\u200e в\u00a0Тумане\ufeff") == "ежик в тумане"
    assert normalize_ru("ЕЛКА и ЁЛКА") == "елка и елка"

    expr, terms = build_fts_query("Ёжик, и ещё (тест)!")
    assert terms == ["ежик", "и", "еще", "тест"]
    assert expr == '"ежик"* "и"* "еще"* "тест"*'

    # FTS5 boolean operators & hostile punctuation must never break query syntax.
    for hostile in [
        'NOT "unclosed',
        "AND OR NEAR/3 () * ^ : - +",
        "***",
        "   ",
        "foo:bar-baz/qux",
        "привет' OR 1=1 --",
    ]:
        fts_expr, _ = build_fts_query(hostile)
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE VIRTUAL TABLE t USING fts5(x, content='', tokenize='unicode61')")
            if fts_expr:
                conn.execute("SELECT rowid FROM t WHERE t MATCH ?", (fts_expr,)).fetchall()
        finally:
            conn.close()


def test_fts5_russian_search_and_combined_filters(tmp_path: Path) -> None:
    db_path = tmp_path / "archive.db"
    with ArchiveDB(db_path) as db:
        cid = db.upsert_chat(
            ChatInfo(source=Source.TELEGRAM.value, external_id="tg_100", title="Семья")
        )
        hasher = DedupHasher()
        msgs = [
            _make_msg(
                source=Source.TELEGRAM.value,
                chat_id="tg_100",
                msg_id="1",
                ts=_dt(2026, 1, 10, 9, 0),
                author="Алёна",
                text="Смотри какой смешной Ёжик на даче!",
                media=[MediaItem(kind="photo", filename="hedgehog.jpg")],
                msg_type=MessageType.MEDIA,
            ),
            _make_msg(
                source=Source.TELEGRAM.value,
                chat_id="tg_100",
                msg_id="2",
                ts=_dt(2026, 2, 15, 14, 30),
                author="Дмитрий",
                text="Поставили елку возле окна, зацени https://example.com/tree",
                entities=[TextEntity(type="link", offset=33, length=24)],
            ),
            _make_msg(
                source=Source.TELEGRAM.value,
                chat_id="tg_100",
                msg_id="3",
                ts=_dt(2026, 3, 20, 18, 0),
                author="Алёна",
                text="",
                msg_type=MessageType.MEDIA,
                media=[MediaItem(kind="voice", filename="voice_1.ogg", duration_sec=12.5)],
            ),
            _make_msg(
                source=Source.TELEGRAM.value,
                chat_id="tg_100",
                msg_id="4",
                ts=_dt(2026, 3, 21, 18, 0),
                author="Алёна",
                text="Кружок с моря",
                msg_type=MessageType.MEDIA,
                media=[MediaItem(kind="round_video", filename="round.mp4")],
            ),
            _make_msg(
                source=Source.TELEGRAM.value,
                chat_id="tg_100",
                msg_id="5",
                ts=_dt(2026, 3, 22, 18, 0),
                author="Дмитрий",
                text="Обычное видео",
                msg_type=MessageType.MEDIA,
                media=[MediaItem(kind="video", filename="clip.mp4")],
            ),
            _make_msg(
                source=Source.TELEGRAM.value,
                chat_id="tg_100",
                msg_id="6",
                ts=_dt(2026, 4, 1, 12, 0),
                author="Дмитрий",
                text="Отправляю отчёт за квартал",
                msg_type=MessageType.MEDIA,
                media=[MediaItem(kind="document", filename="report.pdf")],
            ),
            _make_msg(
                source=Source.TELEGRAM.value,
                chat_id="tg_100",
                msg_id="7",
                ts=_dt(2026, 4, 2, 12, 0),
                author="Алёна",
                text="Куда пойдём?",
                msg_type=MessageType.POLL,
            ),
            _make_msg(
                source=Source.TELEGRAM.value,
                chat_id="tg_100",
                msg_id="8",
                ts=_dt(2026, 4, 3, 12, 0),
                author="Дмитрий",
                text="Мы тут 🔥",
                msg_type=MessageType.LOCATION,
            ),
            _make_msg(
                source=Source.TELEGRAM.value,
                chat_id="tg_100",
                msg_id="9",
                ts=_dt(2026, 4, 4, 12, 0),
                author="Алёна",
                text="",
                msg_type=MessageType.STICKER,
                media=[MediaItem(kind="sticker", filename="cat.webp")],
            ),
        ]
        inserted, skipped = db.insert_messages_batch(
            cid, [(m, hasher.hash_message(m)) for m in msgs]
        )
        assert (inserted, skipped) == (9, 0)

        # ё == е in both directions and case-insensitive.
        res_ezhik = db.search_messages(query="ежик")
        assert res_ezhik["total"] == 1
        assert "Ёжик" in res_ezhik["items"][0]["text"]
        assert res_ezhik["items"][0]["match_terms"] == ["ежик"]
        assert "Ёжик" in res_ezhik["items"][0]["snippet"]

        res_elka = db.search_messages(query="ЁЛК")
        assert res_elka["total"] == 1
        assert "елку" in res_elka["items"][0]["text"]

        res_otchet = db.search_messages(query="ОТЧЕТ")
        assert res_otchet["total"] == 1
        assert "отчёт" in res_otchet["items"][0]["text"]

        # Punctuation & operator queries do not fail.
        res_punct = db.search_messages(query='Ёжик!! AND NOT "broken')
        assert res_punct["total"] == 0  # AND/NOT become quoted words, no error!
        res_emoji = db.search_messages(query="🔥")
        assert res_emoji["total"] == 1

        # Filter types.
        assert db.search_messages(filter_type="photo")["total"] == 1
        assert db.search_messages(filter_type="voice")["total"] == 1
        assert db.search_messages(filter_type="round_video")["total"] == 1
        # video must NOT match round_video!
        video_res = db.search_messages(filter_type="video")
        assert video_res["total"] == 1
        assert video_res["items"][0]["text"] == "Обычное видео"
        assert db.search_messages(filter_type="link")["total"] == 1
        assert db.search_messages(filter_type="file")["total"] == 1
        assert db.search_messages(filter_type="poll")["total"] == 1
        assert db.search_messages(filter_type="location")["total"] == 1
        assert db.search_messages(filter_type="sticker")["total"] == 1

        # Combined filters: author (with ё==е tolerance) + date range + filter_type.
        combined = db.search_messages(
            target_id=f"c:{cid}",
            author="Алена",
            date_from=int(_dt(2026, 3, 1).timestamp()),
            date_to=int(_dt(2026, 3, 31).timestamp()),
            filter_type="voice",
        )
        assert combined["total"] == 1
        assert combined["items"][0]["media"][0]["kind"] == "voice"


def test_fts5_search_query_plan_drives_from_fts_first(tmp_path: Path) -> None:
    """Regression: SQLite must drive FTS5 queries from messages_fts before probing messages."""
    with ArchiveDB(tmp_path / "plan.db") as db:
        cid = db.upsert_chat(
            ChatInfo(source=Source.TELEGRAM.value, external_id="tg_plan", title="План")
        )
        hasher = DedupHasher()
        msgs = [
            _make_msg(
                source=Source.TELEGRAM.value,
                chat_id="tg_plan",
                msg_id=str(i + 1),
                ts=_dt(2026, 1, 1, 0, 0) + timedelta(seconds=i),
                author="Иван",
                text=f"Сообщение {i}" + (" редкий_ёжик" if i == 42 else ""),
            )
            for i in range(200)
        ]
        db.insert_messages_batch(cid, [(m, hasher.hash_message(m)) for m in msgs])

        for run_analyze in (False, True):
            if run_analyze:
                db._conn.execute("ANALYZE")
            traced_sql: list[str] = []
            db._conn.set_trace_callback(traced_sql.append)
            try:
                res = db.search_messages(query="редкий_ежик", target_id=f"c:{cid}")
            finally:
                db._conn.set_trace_callback(None)

            assert res["total"] == 1
            fts_queries = [s for s in traced_sql if "messages_fts MATCH" in s]
            assert len(fts_queries) == 2, f"Expected COUNT + SELECT FTS queries, got: {fts_queries}"

            for sql in fts_queries:
                plan = [
                    row["detail"]
                    for row in db._conn.execute(f"EXPLAIN QUERY PLAN {sql}").fetchall()
                ]
                assert len(plan) >= 2, f"Unexpected plan for {sql}: {plan}"
                assert "VIRTUAL TABLE INDEX" in plan[0] and (
                    "SCAN f " in plan[0] or "SCAN TABLE f " in plan[0]
                ), (
                    f"FTS5 must drive the outer loop (analyze={run_analyze}): {plan}"
                )
                assert "INTEGER PRIMARY KEY" in plan[1] and (
                    "SEARCH m " in plan[1] or "SEARCH TABLE m " in plan[1]
                ), (
                    f"messages must be probed by PRIMARY KEY (analyze={run_analyze}): {plan}"
                )
                assert not any("idx_messages_chat_ts_id" in step for step in plan), (
                    f"Query must not scan idx_messages_chat_ts_id (analyze={run_analyze}): {plan}"
                )


# ---------------------------------------------------------------------------
# 2. Deduplication & re-import behavior (including identical messages in 1 min)
# ---------------------------------------------------------------------------


def test_dedup_hasher_identical_messages_same_minute() -> None:
    m1 = _make_msg(msg_id="1", ts=_dt(2026, 6, 1, 15, 30, 0), author="Мама", text="Ок")
    m2 = _make_msg(msg_id="2", ts=_dt(2026, 6, 1, 15, 30, 0), author="Мама", text="Ок")
    m3 = _make_msg(msg_id="3", ts=_dt(2026, 6, 1, 15, 31, 0), author="Мама", text="Пока")

    h1 = DedupHasher()
    hashes_first = [h1.hash_message(m) for m in (m1, m2, m3)]
    assert hashes_first[0] != hashes_first[1]
    assert hashes_first[0] == compute_dedup_hash(m1, occurrence=0)
    assert hashes_first[1] == compute_dedup_hash(m2, occurrence=1)

    # Re-importing a month later with an extra message reproduces identical hashes for m1..m3.
    m4 = _make_msg(msg_id="4", ts=_dt(2026, 7, 1, 10, 0, 0), author="Мама", text="Новое")
    h2 = DedupHasher()
    hashes_second = [h2.hash_message(m) for m in (m1, m2, m3, m4)]
    assert hashes_second[:3] == hashes_first
    assert hashes_second[3] not in hashes_first


def test_reimport_deduplication_and_incremental_update(tmp_path: Path) -> None:
    class _StaticParser(BaseParser):
        name = "whatsapp"
        display_name = "WhatsApp"

        def __init__(self, messages_by_path: dict[Path, list[Message]]) -> None:
            self._map = messages_by_path

        def can_parse(self, path: Path) -> bool:
            return path in self._map

        def parse(self, path: Path, progress_cb: Any = None) -> ParseSession:
            msgs = self._map[path]
            chat = ChatInfo(source="whatsapp", external_id="wa_mama", title="Мама")
            pc = ParsedChat(chat=chat, messages=iter(msgs))
            return ParseSession(iter([pc]))

    f1 = tmp_path / "export_v1.txt"
    f2 = tmp_path / "export_v2.txt"
    f1.write_text("v1", encoding="utf-8")
    f2.write_text("v2", encoding="utf-8")

    # Two genuine identical messages in the exact same minute + a third distinct message.
    m1 = _make_msg(chat_id="wa_mama", msg_id="1", ts=_dt(2026, 5, 1, 12, 0), author="Мама", text="Да")
    m2 = _make_msg(chat_id="wa_mama", msg_id="2", ts=_dt(2026, 5, 1, 12, 0), author="Мама", text="Да")
    m3 = _make_msg(chat_id="wa_mama", msg_id="3", ts=_dt(2026, 5, 1, 12, 5), author="Я", text="Хорошо")
    m4 = _make_msg(chat_id="wa_mama", msg_id="4", ts=_dt(2026, 6, 1, 9, 0), author="Мама", text="С добрым утром!")

    reg = ParserRegistry()
    reg.register(_StaticParser({f1: [m1, m2, m3], f2: [m1, m2, m3, m4]}))

    db = ArchiveDB(tmp_path / "archive.db")
    store = MediaStore(tmp_path / "media")
    try:
        r1 = import_export(db, store, f1, registry=reg)
        assert r1["added"] == 3
        assert r1["duplicates"] == 0

        # Exact re-import: 0 added, 3 skipped duplicates.
        r2 = import_export(db, store, f1, registry=reg)
        assert r2["added"] == 0
        assert r2["duplicates"] == 3

        # Updated export with 1 new message: ONLY the 1 new message is added.
        r3 = import_export(db, store, f2, registry=reg)
        assert r3["added"] == 1
        assert r3["duplicates"] == 3

        chat_id = r1["chat_ids"][0]
        page = db.get_messages(f"c:{chat_id}", offset=0, limit=50)
        assert page["total"] == 4
        assert [m["text"] for m in page["messages"]] == ["Да", "Да", "Хорошо", "С добрым утром!"]

        # FTS5 must not contain duplicate entries after repeated re-imports.
        assert db.search_messages(query="хорошо")["total"] == 1
        assert db.search_messages(query="да")["total"] == 2
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 3. MediaStore: content-hash deduplication, Cyrillic/spaces, long paths, traversal
# ---------------------------------------------------------------------------


def test_media_store_dedup_cyrillic_and_traversal(tmp_path: Path) -> None:
    media_root = tmp_path / "Архив медиа 2026" / "Мои чаты"
    store = MediaStore(media_root)

    payload = b"\x89PNG\r\n\x1a\n" + b"fake-png-content-12345" * 4000
    h1, rel1, sz1, created1 = store.save_stream_with_status(
        io.BytesIO(payload), "Фото с дачи (ёлка).PNG"
    )
    assert created1 is True
    assert sz1 == len(payload)
    assert rel1 == f"{h1[:2]}/{h1}.png"

    # Saving identical bytes with another filename produces zero duplicate files on disk.
    h2, rel2, sz2, created2 = store.save_stream_with_status(
        io.BytesIO(payload), "Другое имя.png"
    )
    assert created2 is False
    assert (h2, rel2, sz2) == (h1, rel1, sz1)

    # save_bytes also deduplicates cleanly.
    h3, rel3, sz3 = store.save_bytes(payload, "копия.PNG")
    assert (h3, rel3, sz3) == (h1, rel1, sz1)

    stored_files = [p for p in media_root.rglob("*") if p.is_file()]
    assert len(stored_files) == 1
    resolved = store.resolve_path(rel1)
    assert resolved.read_bytes() == payload

    # Path traversal and absolute paths must be rejected with ValueError.
    for bad in [
        "",
        "../outside.txt",
        "ab/../../outside.txt",
        "..\\outside.txt",
        "/etc/passwd",
        "C:/Windows/win.ini",
        "ab/file\x00.png",
        ".",
    ]:
        with pytest.raises(ValueError):
            store.resolve_path(bad)


def test_safe_fs_path_and_long_paths_on_windows(tmp_path: Path) -> None:
    deep = tmp_path
    # 6 Cyrillic segments exceed Windows MAX_PATH (260 chars) while staying
    # below macOS PATH_MAX (1024 UTF-8 bytes) including the stored media filename.
    for idx in range(6):
        deep = deep / f"Очень_длинная_папка_кириллица_{idx:02d}_пробелы_и_ёлка"
    assert len(os.path.abspath(str(deep))) >= 260

    safe_dir = safe_fs_path(deep)
    if os.name == "nt":
        assert str(safe_dir).startswith("\\\\?\\")
        # Calling safe_fs_path on an already-prefixed path is idempotent.
        assert safe_fs_path(safe_dir) == safe_dir

    store = MediaStore(deep)
    data = b"long-path-content-bytes"
    h, rel, sz = store.save_bytes(data, "Документ ёжик.txt")
    assert sz == len(data)
    resolved = store.resolve_path(rel)
    assert resolved.read_bytes() == data


# ---------------------------------------------------------------------------
# 4. Merge suggestions, merge_chats with author aliases, unified timeline, unmerge
# ---------------------------------------------------------------------------


def test_merge_suggestions_merge_timeline_and_unmerge(tmp_path: Path) -> None:
    with ArchiveDB(tmp_path / "archive.db") as db:
        wa_chat = db.upsert_chat(
            ChatInfo(source="whatsapp", external_id="wa_alena", title="Алёна ❤️")
        )
        tg_chat = db.upsert_chat(
            ChatInfo(source="telegram", external_id="tg_alena", title="Алена")
        )
        other_chat = db.upsert_chat(
            ChatInfo(source="telegram", external_id="tg_work", title="Рабочий чат")
        )

        h_wa = DedupHasher()
        wa_msgs = [
            _make_msg(
                source="whatsapp",
                chat_id="wa_alena",
                msg_id="wa_1",
                ts=_dt(2026, 5, 1, 10, 0),
                author="Алёна Моб",
                text="Привет в WhatsApp!",
            ),
            _make_msg(
                source="whatsapp",
                chat_id="wa_alena",
                msg_id="wa_2",
                ts=_dt(2026, 5, 1, 10, 20),
                author="Я",
                text="Давай перейдём в Телеграм",
                reply_to="wa_1",
            ),
        ]
        db.insert_messages_batch(wa_chat, [(m, h_wa.hash_message(m)) for m in wa_msgs])

        h_tg = DedupHasher()
        tg_msgs = [
            _make_msg(
                source="telegram",
                chat_id="tg_alena",
                msg_id="tg_1",
                ts=_dt(2026, 5, 1, 10, 10),
                author="@alena_tg",
                text="Я уже тут в Telegram!",
            ),
            _make_msg(
                source="telegram",
                chat_id="tg_alena",
                msg_id="tg_2",
                ts=_dt(2026, 5, 1, 10, 30),
                author="Дава",
                text="Отлично, вижу тебя",
                reply_to="tg_1",
            ),
        ]
        db.insert_messages_batch(tg_chat, [(m, h_tg.hash_message(m)) for m in tg_msgs])

        h_work = DedupHasher()
        work_msgs = [
            _make_msg(
                source="telegram",
                chat_id="tg_work",
                msg_id="w_1",
                ts=_dt(2026, 5, 2, 9, 0),
                author="Дава",
                text="Созвон в 10",
            ),
            _make_msg(
                source="telegram",
                chat_id="tg_work",
                msg_id="w_2",
                ts=_dt(2026, 5, 2, 9, 5),
                author="Олег",
                text="Принял",
            ),
        ]
        db.insert_messages_batch(other_chat, [(m, h_work.hash_message(m)) for m in work_msgs])

        # Auto-suggestions should suggest merging WA Алёна ❤️ + TG Алена, not Рабочий чат.
        suggestions = suggest_merges(db)
        assert len(suggestions) >= 1
        top = suggestions[0]
        assert set(top["chat_ids"]) == {wa_chat, tg_chat}
        assert top["score"] >= 0.9

        # Merge with author alias mapping.
        gid = merge_chats(
            db,
            chat_ids=[wa_chat, tg_chat],
            title="Алёна (WA + TG)",
            author_mapping=[
                {"source": "whatsapp", "original_author": "Алёна Моб", "canonical_author": "Алёна"},
                {"source": "telegram", "original_author": "@alena_tg", "canonical_author": "Алёна"},
                {"source": "whatsapp", "original_author": "Я", "canonical_author": "Дава"},
            ],
        )
        group_target = f"g:{gid}"

        # Sidebar hides merged members by default, exposes group.
        sidebar = db.list_chats()
        target_ids = {c["target_id"] for c in sidebar}
        assert group_target in target_ids
        assert f"c:{wa_chat}" not in target_ids
        assert f"c:{tg_chat}" not in target_ids
        assert f"c:{other_chat}" in target_ids

        # include_standalone_in_groups=True exposes individual chats too.
        all_items = db.list_chats(include_standalone_in_groups=True)
        assert f"c:{wa_chat}" in {c["target_id"] for c in all_items}

        # Unified chronological timeline interleaves WA + TG cleanly with aliases and reply_preview.
        timeline = db.get_messages(group_target, offset=0, limit=50)
        assert timeline["total"] == 4
        texts = [m["text"] for m in timeline["messages"]]
        assert texts == [
            "Привет в WhatsApp!",
            "Я уже тут в Telegram!",
            "Давай перейдём в Телеграм",
            "Отлично, вижу тебя",
        ]
        authors = [m["author"] for m in timeline["messages"]]
        assert authors == ["Алёна", "Алёна", "Дава", "Дава"]
        orig_authors = [m["original_author"] for m in timeline["messages"]]
        assert orig_authors == ["Алёна Моб", "@alena_tg", "Я", "Дава"]

        # Reply preview must resolve and use canonical author!
        wa_reply = timeline["messages"][2]["reply_preview"]
        assert wa_reply is not None
        assert wa_reply["author"] == "Алёна"
        assert "WhatsApp" in wa_reply["text"]

        tg_reply = timeline["messages"][3]["reply_preview"]
        assert tg_reply is not None
        assert tg_reply["author"] == "Алёна"
        assert "Telegram" in tg_reply["text"]

        # Search by canonical author inside merged group finds both WA and TG messages!
        by_canonical = db.search_messages(target_id=group_target, author="Алена")
        assert by_canonical["total"] == 2
        assert {it["source"] for it in by_canonical["items"]} == {"whatsapp", "telegram"}
        assert all(it["target_id"] == group_target for it in by_canonical["items"])
        assert all(it["chat_title"] == "Алёна (WA + TG)" for it in by_canonical["items"])

        # iter_all_messages matches get_messages chronologically.
        streamed = list(db.iter_all_messages(group_target, batch_size=2))
        assert [m["id"] for m in streamed] == [m["id"] for m in timeline["messages"]]

        # Merged chats are no longer suggested again.
        assert suggest_merges(db) == []

        # list_authors reflects canonical alias inside merged group.
        group_authors = db.list_authors(group_target)
        canon_by_orig = {(a["source"], a["author"]): a["canonical_author"] for a in group_authors}
        assert canon_by_orig[("whatsapp", "Алёна Моб")] == "Алёна"
        assert canon_by_orig[("telegram", "@alena_tg")] == "Алёна"
        assert canon_by_orig[("whatsapp", "Я")] == "Дава"

        # Unmerge restores standalone chats and removes group.
        unmerge_group(db, gid)
        assert db.get_chat(group_target) is None
        restored = {c["target_id"] for c in db.list_chats()}
        assert {f"c:{wa_chat}", f"c:{tg_chat}", f"c:{other_chat}"} == restored


def test_suggest_merges_phone_title_vs_participant_ignores_owner(tmp_path: Path) -> None:
    with ArchiveDB(tmp_path / "suggest.db") as db:
        wa_phone = db.upsert_chat(
            ChatInfo(source="whatsapp", external_id="wa_phone", title="+7 999 111-22-33")
        )
        tg_katya = db.upsert_chat(
            ChatInfo(source="telegram", external_id="tg_katya", title="Катя Смирнова")
        )
        tg_boss = db.upsert_chat(
            ChatInfo(source="telegram", external_id="tg_boss", title="Офис Проект")
        )

        for cid, src, ext, peer in [
            (wa_phone, "whatsapp", "wa_phone", "Катя Смирнова"),
            (tg_katya, "telegram", "tg_katya", "Катя Смирнова"),
            (tg_boss, "telegram", "tg_boss", "Сергей Директор"),
        ]:
            h = DedupHasher()
            msgs = [
                _make_msg(source=src, chat_id=ext, msg_id="1", ts=_dt(2026, 5, 1, 10, 0), author="Дава", text="Привет"),
                _make_msg(source=src, chat_id=ext, msg_id="2", ts=_dt(2026, 5, 1, 10, 1), author=peer, text="Привет!"),
            ]
            db.insert_messages_batch(cid, [(m, h.hash_message(m)) for m in msgs])

        suggestions = suggest_merges(db)
        assert len(suggestions) == 1
        assert set(suggestions[0]["chat_ids"]) == {wa_phone, tg_katya}
        # Must prefer readable alphabetic title over phone number.
        assert suggestions[0]["suggested_title"] == "Катя Смирнова"


# ---------------------------------------------------------------------------
# 5. End-to-end importer tests with real WhatsApp & Telegram exports + errors
# ---------------------------------------------------------------------------


def test_importer_end_to_end_whatsapp_and_telegram(tmp_path: Path) -> None:
    # Build synthetic WhatsApp .zip with Russian messages + Cyrillic photo + 2 identical messages.
    wa_zip = tmp_path / "Чат WhatsApp с Мама.zip"
    photo_bytes = b"\xff\xd8\xff\xe0" + b"jpeg-data-bytes" * 20
    wa_txt = (
        "01.05.2026, 10:00 - Мама: Привет!\n"
        "01.05.2026, 10:00 - Мама: Привет!\n"
        "01.05.2026, 10:05 - Я: IMG-фото.jpg (файл приложен)\n"
        "Смотри какая ёлка!\n"
    )
    with zipfile.ZipFile(wa_zip, "w") as zf:
        zf.writestr("Чат WhatsApp с Мама.txt", wa_txt.encode("utf-8"))
        zf.writestr("IMG-фото.jpg", photo_bytes)

    # Build synthetic Telegram folder with result.json + photo + voice + reply.
    tg_dir = tmp_path / "TelegramExport_Тест"
    (tg_dir / "photos").mkdir(parents=True)
    (tg_dir / "voice_messages").mkdir(parents=True)
    # Reuse identical photo bytes to prove cross-messenger MediaStore deduplication!
    (tg_dir / "photos" / "photo_1.jpg").write_bytes(photo_bytes)
    (tg_dir / "voice_messages" / "audio_1.ogg").write_bytes(b"OggS-fake-voice-data")

    tg_json = {
        "name": "Мама",
        "type": "personal_chat",
        "id": 777001,
        "messages": [
            {
                "id": 10,
                "type": "message",
                "date": "2026-05-01T11:00:00",
                "date_unixtime": "1777633200",
                "from": "Мама",
                "from_id": "user1",
                "photo": "photos/photo_1.jpg",
                "text": "Красивое фото Ёлки!",
            },
            {
                "id": 11,
                "type": "message",
                "date": "2026-05-01T11:05:00",
                "date_unixtime": "1777633500",
                "from": "Дава",
                "from_id": "user2",
                "reply_to_message_id": 10,
                "file": "voice_messages/audio_1.ogg",
                "media_type": "voice_message",
                "duration_seconds": 5,
                "text": "",
            },
        ],
    }
    (tg_dir / "result.json").write_text(
        json.dumps(tg_json, ensure_ascii=False), encoding="utf-8"
    )

    progress_events: list[ImportProgress] = []
    db = ArchiveDB(tmp_path / "archive.db")
    store = MediaStore(tmp_path / "media")
    try:
        res_wa = import_export(db, store, wa_zip, progress_cb=progress_events.append)
        assert res_wa["source"] == "whatsapp"
        assert res_wa["chats"] == 1
        assert res_wa["added"] == 3
        assert res_wa["duplicates"] == 0
        assert res_wa["media_saved"] == 1
        assert progress_events[-1].done is True
        assert progress_events[-1].stage == "done"

        # Re-importing WhatsApp zip yields 0 duplicates and 0 newly saved media.
        res_wa_dup = import_export(db, store, wa_zip)
        assert res_wa_dup["added"] == 0
        assert res_wa_dup["duplicates"] == 3
        assert res_wa_dup["media_saved"] == 0

        # Importing Telegram folder saves ONLY voice (photo bytes already deduplicated in MediaStore!).
        res_tg = import_export(db, store, tg_dir)
        assert res_tg["source"] == "telegram"
        assert res_tg["chats"] == 1
        assert res_tg["added"] == 2
        assert res_tg["duplicates"] == 0
        assert res_tg["media_saved"] == 1  # photo deduplicated across WA & TG!

        # Verify overview stats & import history.
        stats = db.get_overview_stats()
        assert stats["chats_count"] == 2
        assert stats["messages_count"] == 5
        assert stats["media_count"] == 3

        history = db.get_imports_history()
        assert len(history) == 3
        assert history[0]["source"] == "telegram"

        # Invalid file produces Russian ExportFormatError and emits error progress.
        bad_file = tmp_path / "notes.bin"
        bad_file.write_bytes(b"\x00\x01\x02not an export")
        err_events: list[ImportProgress] = []
        with pytest.raises(ExportFormatError) as exc_info:
            import_export(db, store, bad_file, progress_cb=err_events.append)
        assert "WhatsApp" in exc_info.value.user_message
        assert err_events[-1].done is True
        assert err_events[-1].stage == "error"
        assert err_events[-1].guide_key is not None
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 6. Thread safety & 50,000-message performance check
# ---------------------------------------------------------------------------


def test_archive_db_thread_safety(tmp_path: Path) -> None:
    with ArchiveDB(tmp_path / "threaded.db") as db:
        cid = db.upsert_chat(
            ChatInfo(source="telegram", external_id="tg_thr", title="Потоки")
        )
        errors: list[BaseException] = []

        def _writer(worker_id: int) -> None:
            try:
                base_ts = _dt(2026, 1, 1, 0, 0) + timedelta(hours=worker_id * 10)
                batch = []
                for idx in range(100):
                    msg = _make_msg(
                        source="telegram",
                        chat_id="tg_thr",
                        msg_id=f"w{worker_id}_{idx}",
                        ts=base_ts + timedelta(seconds=idx),
                        author=f"Автор{worker_id}",
                        text=f"Сообщение {worker_id} номер {idx} ёжик",
                    )
                    batch.append((msg, compute_dedup_hash(msg, occurrence=0)))
                db.insert_messages_batch(cid, batch)
            except BaseException as exc:
                errors.append(exc)

        def _reader() -> None:
            try:
                for _ in range(15):
                    db.list_chats()
                    db.get_messages(f"c:{cid}", offset=0, limit=20)
                    db.search_messages(query="ежик", limit=10)
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_writer, args=(i,)) for i in range(4)]
        threads += [threading.Thread(target=_reader) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        assert db.get_overview_stats()["messages_count"] == 400


def test_performance_50k_messages_insert_pagination_jump_and_search(tmp_path: Path) -> None:
    total_msgs = 50_000
    batch_size = 2000

    with ArchiveDB(tmp_path / "perf50k.db") as db:
        cid = db.upsert_chat(
            ChatInfo(source="telegram", external_id="tg_big", title="Большой чат 50k")
        )
        base_dt = _dt(2025, 1, 1, 0, 0, 0)

        t0 = time.perf_counter()
        inserted_total = 0
        for start in range(0, total_msgs, batch_size):
            batch: list[tuple[Message, str]] = []
            for idx in range(start, start + batch_size):
                special = " редкий_ёжик_маркер" if idx in (12345, 37890) else ""
                msg = Message(
                    source="telegram",
                    chat_id="tg_big",
                    msg_id=str(idx + 1),
                    timestamp_utc=base_dt + timedelta(seconds=idx),
                    author="Иван" if idx % 2 == 0 else "Мария",
                    text=f"Тестовое сообщение номер {idx}{special}",
                )
                batch.append((msg, f"hash_{idx:06d}"))
            ins, skp = db.insert_messages_batch(cid, batch)
            assert skp == 0
            inserted_total += ins
        insert_elapsed = time.perf_counter() - t0

        assert inserted_total == total_msgs
        assert insert_elapsed < 15.0, f"50k insert too slow: {insert_elapsed:.2f}s"

        # Fast paginated fetch in the middle of 50,000 messages.
        t_page = time.perf_counter()
        page = db.get_messages(f"c:{cid}", offset=25_000, limit=100)
        page_elapsed = time.perf_counter() - t_page
        assert page["total"] == total_msgs
        assert len(page["messages"]) == 100
        assert page["messages"][0]["ext_msg_id"] == "25001"
        assert page_elapsed < 1.0, f"Pagination too slow: {page_elapsed:.3f}s"

        # Fast FTS5 search over 50k messages (ё -> е).
        t_search = time.perf_counter()
        found = db.search_messages(query="редкий_ежик_маркер", target_id=f"c:{cid}")
        search_elapsed = time.perf_counter() - t_search
        assert found["total"] == 2
        assert search_elapsed < 1.0, f"FTS5 search too slow: {search_elapsed:.3f}s"

        # Fast around_msg_id jump to matched message #37891.
        target_msg_id = found["items"][0]["msg_id"]
        t_jump = time.perf_counter()
        jumped = db.get_messages(f"c:{cid}", limit=100, around_msg_id=target_msg_id)
        jump_elapsed = time.perf_counter() - t_jump
        assert jumped["highlight_index"] is not None
        assert jumped["messages"][jumped["highlight_index"]]["id"] == target_msg_id
        assert jump_elapsed < 1.0, f"around_msg_id jump too slow: {jump_elapsed:.3f}s"

        # Jump near the very end returns a full 100-message window with valid highlight_index.
        last_page = db.get_messages(f"c:{cid}", offset=total_msgs - 5, limit=5)
        tail_id = last_page["messages"][2]["id"]
        jumped_tail = db.get_messages(f"c:{cid}", limit=100, around_msg_id=tail_id)
        assert len(jumped_tail["messages"]) == 100
        assert jumped_tail["highlight_index"] is not None
        assert jumped_tail["messages"][jumped_tail["highlight_index"]]["id"] == tail_id

        # Non-existent around_msg_id falls back gracefully.
        missing_jump = db.get_messages(f"c:{cid}", offset=0, limit=10, around_msg_id=999_999_999)
        assert missing_jump["highlight_index"] is None
        assert len(missing_jump["messages"]) == 10

        # Streaming keyset iterator visits all 50,000 messages in order.
        t_iter = time.perf_counter()
        count = 0
        prev_ts = -1
        for msg_dict in db.iter_all_messages(f"c:{cid}", batch_size=5000):
            assert msg_dict["timestamp_utc"] >= prev_ts
            prev_ts = msg_dict["timestamp_utc"]
            count += 1
        iter_elapsed = time.perf_counter() - t_iter
        assert count == total_msgs
        assert iter_elapsed < 10.0, f"iter_all_messages too slow: {iter_elapsed:.2f}s"
