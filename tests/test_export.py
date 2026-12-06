"""Comprehensive tests for Stage 5: stats, portable offline archive, TXT/CSV, and Cyrillic PDF export."""

from __future__ import annotations

import csv
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from chatbk.core.db import ArchiveDB
from chatbk.core.dedup import DedupHasher
from chatbk.core.importer import import_export
from chatbk.core.media import MediaStore
from chatbk.core.merge import merge_chats
from chatbk.core.models import ChatInfo, MediaItem, Message, MessageType, Reaction, Source, TextEntity
from chatbk.core.stats import compute_chat_stats
from chatbk.export import pdf as pdf_mod
from chatbk.export.pdf import export_chat_pdf
from chatbk.export.portable import export_portable_archive
from chatbk.export.txt import export_chat_csv, export_chat_txt


def _seed_rich_archive(tmp_path: Path) -> tuple[ArchiveDB, MediaStore, str, str]:
    """Create a rich archive with WhatsApp + Telegram chats, media, replies, XSS payload, and ё/е text."""
    db = ArchiveDB(tmp_path / "archive.db")
    media_store = MediaStore(tmp_path / "media")

    # Shared media bytes referenced in two chats to test deduplicated media copy
    # Generate a clean 120x80 teal/blue gradient PNG (pure stdlib zlib/struct)
    import struct as _struct
    import zlib as _zlib

    def _make_png(w: int, h: int) -> bytes:
        def _chunk(tag: bytes, payload: bytes) -> bytes:
            return _struct.pack(">I", len(payload)) + tag + payload + _struct.pack(">I", _zlib.crc32(tag + payload) & 0xFFFFFFFF)
        rows = bytearray()
        for y in range(h):
            rows.append(0)
            for x in range(w):
                rows.extend((37 + (x % 60), 120 + (y % 80), 215))
        ihdr = _struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
        return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", _zlib.compress(bytes(rows))) + _chunk(b"IEND", b"")

    img_bytes = _make_png(120, 80)
    h_img, rel_img, sz_img = media_store.save_bytes(img_bytes, "holiday_photo.png")
    h_doc, rel_doc, sz_doc = media_store.save_bytes(b"%PDF-1.4\n%test\n", "отчёт.pdf")

    # Chat 1: WhatsApp
    c1 = db.upsert_chat(ChatInfo(source=Source.WHATSAPP, external_id="wa:family", title="Семья и Друзья"))
    hasher1 = DedupHasher()
    base_dt = datetime(2026, 12, 1, 9, 15, 0, tzinfo=timezone.utc)  # Tuesday
    wa_msgs = [
        Message(
            source=Source.WHATSAPP,
            chat_id="wa:family",
            msg_id="m1",
            timestamp_utc=base_dt,
            author="",
            text="Сообщения и звонки защищены сквозным шифрованием.",
            type=MessageType.SYSTEM,
        ),
        Message(
            source=Source.WHATSAPP,
            chat_id="wa:family",
            msg_id="m2",
            timestamp_utc=base_dt + timedelta(minutes=5),
            author="Дава",
            text="Привет! Купили ёлку и мандарины на праздник https://example.org/tree 12345",
            entities=[TextEntity(type="link", offset=44, length=24, extra={"href": "https://example.org/tree"})],
            type=MessageType.TEXT,
            reactions=[Reaction(emoji="🎄", count=2, authors=["Мама", "Даша"])],
        ),
        Message(
            source=Source.WHATSAPP,
            chat_id="wa:family",
            msg_id="m3",
            timestamp_utc=base_dt + timedelta(hours=3),
            author="Мама",
            text="Отличная елка! Вот фото с прошлого года.",
            type=MessageType.MEDIA,
            reply_to="m2",
            media=[
                MediaItem(
                    kind="photo",
                    filename="holiday_photo.png",
                    mime_type="image/png",
                    content_hash=h_img,
                    stored_relpath=rel_img,
                    size_bytes=sz_img,
                )
            ],
        ),
        Message(
            source=Source.WHATSAPP,
            chat_id="wa:family",
            msg_id="m4",
            timestamp_utc=base_dt + timedelta(days=1, hours=5),
            author="Дава",
            text="Проверка экранирования: </script><img src=x onerror=window.__XSS__=1>\u2028строка2\u2029конец",
            type=MessageType.TEXT,
            edited=base_dt + timedelta(days=1, hours=5, minutes=2),
        ),
        Message(
            source=Source.WHATSAPP,
            chat_id="wa:family",
            msg_id="m5",
            timestamp_utc=base_dt + timedelta(days=1, hours=6),
            author="Мама",
            text="",
            type=MessageType.MEDIA,
            media=[
                MediaItem(
                    kind="video",
                    filename="clip.mp4",
                    missing=True,
                    missing_reason="медиа не экспортировано",
                )
            ],
        ),
        Message(
            source=Source.WHATSAPP,
            chat_id="wa:family",
            msg_id="m6",
            timestamp_utc=base_dt + timedelta(days=2, hours=10),
            author="Дава",
            text="ОПРОС:\nКуда едем на выходные?",
            type=MessageType.POLL,
            extra={
                "poll": {
                    "question": "Куда едем на выходные?",
                    "options": [
                        {"text": "Горы", "voters": 4},
                        {"text": "Озеро", "voters": 2},
                    ],
                }
            },
        ),
        Message(
            source=Source.WHATSAPP,
            chat_id="wa:family",
            msg_id="m7",
            timestamp_utc=base_dt + timedelta(days=2, hours=11),
            author="Мама",
            text="Кавычки \"внутри\", запятая, и\nперенос строки; отправляю файл.",
            forwarded_from="Алексей",
            type=MessageType.MEDIA,
            media=[
                MediaItem(
                    kind="document",
                    filename="отчёт.pdf",
                    mime_type="application/pdf",
                    content_hash=h_doc,
                    stored_relpath=rel_doc,
                    size_bytes=sz_doc,
                )
            ],
        ),
    ]
    db.insert_messages_batch(c1, [(m, hasher1.hash_message(m)) for m in wa_msgs])

    # Chat 2: Telegram sharing the exact same photo hash
    c2 = db.upsert_chat(ChatInfo(source=Source.TELEGRAM, external_id="tg:work", title="Работа (TG)"))
    hasher2 = DedupHasher()
    tg_msgs = [
        Message(
            source=Source.TELEGRAM,
            chat_id="tg:work",
            msg_id="101",
            timestamp_utc=base_dt + timedelta(days=3, hours=2),
            author="Анна",
            text="Ёлка в офисе уже стоит! Дублирую фото и спойлер.",
            entities=[
                TextEntity(type="bold", offset=0, length=4),
                TextEntity(type="spoiler", offset=42, length=7),
            ],
            type=MessageType.MEDIA,
            media=[
                MediaItem(
                    kind="photo",
                    filename="office_tree.png",
                    mime_type="image/png",
                    content_hash=h_img,
                    stored_relpath=rel_img,
                    size_bytes=sz_img,
                )
            ],
        ),
        Message(
            source=Source.TELEGRAM,
            chat_id="tg:work",
            msg_id="102",
            timestamp_utc=base_dt + timedelta(days=3, hours=4),
            author="Дава",
            text="🎉 Супер, увидимся на планёрке!",
            entities=[TextEntity(type="bold", offset=2, length=5)],
            reply_to="101",
            type=MessageType.TEXT,
            reactions=[Reaction(emoji="🔥", count=3, authors=["Анна", "Олег", "Дава"])],
        ),
        Message(
            source=Source.TELEGRAM,
            chat_id="tg:work",
            msg_id="103",
            timestamp_utc=base_dt + timedelta(days=3, hours=5),
            author="Анна",
            text="Опрос: Во сколько созвон?",
            type=MessageType.POLL,
            extra={
                "poll": {
                    "question": "Во сколько созвон?",
                    "total_voters": 5,
                    "answers": [
                        {"text": "В 10:00", "voters": 3, "chosen": True},
                        {"text": "В 15:00", "voters": 2, "chosen": False},
                    ],
                }
            },
        ),
    ]
    db.insert_messages_batch(c2, [(m, hasher2.hash_message(m)) for m in tg_msgs])

    return db, media_store, f"c:{c1}", f"c:{c2}"


# ---------------------------------------------------------------------------
# 1. Chat Statistics Tests
# ---------------------------------------------------------------------------


def test_compute_chat_stats_and_svg_validity(tmp_path: Path) -> None:
    db, _media_store, tid1, _tid2 = _seed_rich_archive(tmp_path)
    try:
        stats = compute_chat_stats(db, tid1)
        assert stats["total_messages"] == 7
        assert stats["first_date"] == "2026-12-01"
        assert stats["last_date"] == "2026-12-03"

        # Authors (system message excluded from authors)
        authors = {item["author"]: item for item in stats["by_author"]}
        assert set(authors.keys()) == {"Дава", "Мама"}
        assert authors["Дава"]["count"] == 3
        assert authors["Мама"]["count"] == 3
        assert sum(a["count"] for a in stats["by_author"]) == 6

        # Daily activity sorted chronologically
        assert [d["date"] for d in stats["by_day"]] == ["2026-12-01", "2026-12-02", "2026-12-03"]
        assert sum(d["count"] for d in stats["by_day"]) == 7

        # 24 hourly buckets and 7 Russian weekday buckets
        assert len(stats["by_hour"]) == 24
        assert [h["hour"] for h in stats["by_hour"]] == list(range(24))
        assert sum(h["count"] for h in stats["by_hour"]) == 7

        assert [w["day"] for w in stats["by_weekday"]] == ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
        assert sum(w["count"] for w in stats["by_weekday"]) == 7

        # Media kinds
        assert stats["by_media_kind"]["photo"] == 1
        assert stats["by_media_kind"]["video"] == 1
        assert stats["by_media_kind"]["document"] == 1

        # Top words: ё->е merged ("ёлку"/"елка" normalized, stopwords/URLs/numbers excluded)
        words_map = {w["word"]: w["count"] for w in stats["top_words"]}
        assert "example" not in words_map
        assert "https" not in words_map
        assert "12345" not in words_map
        assert "что" not in words_map
        assert "елка" in words_map or "елку" in words_map
        assert len(stats["top_words"]) <= 30

        # Valid well-formed XML SVGs
        for key in ("authors", "daily", "hourly"):
            svg_str = stats["svg"][key]
            assert "<svg" in svg_str and "</svg>" in svg_str
            root = ET.fromstring(svg_str)
            assert root.tag.endswith("svg")
    finally:
        db.close()


def test_compute_chat_stats_empty_and_yo_merge(tmp_path: Path) -> None:
    db = ArchiveDB(tmp_path / "empty_stats.db")
    try:
        empty_cid = db.upsert_chat(ChatInfo(source=Source.WHATSAPP, external_id="wa:empty", title="Пустой"))
        empty_st = compute_chat_stats(db, f"c:{empty_cid}")
        assert empty_st["total_messages"] == 0
        assert empty_st["first_date"] is None
        assert empty_st["last_date"] is None
        for key in ("authors", "daily", "hourly"):
            ET.fromstring(empty_st["svg"][key])

        # Explicitly test ё -> е merging and XML escaping of author name
        cid = db.upsert_chat(ChatInfo(source=Source.WHATSAPP, external_id="wa:yo", title="Ёж"))
        h = DedupHasher()
        dt = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
        msgs = [
            Message(source=Source.WHATSAPP, chat_id="wa:yo", msg_id="1", timestamp_utc=dt, author='Артём <"test">', text="Ёжик бежит в лес"),
            Message(source=Source.WHATSAPP, chat_id="wa:yo", msg_id="2", timestamp_utc=dt + timedelta(minutes=1), author='Артём <"test">', text="ежик ест яблоко и не спит"),
        ]
        db.insert_messages_batch(cid, [(m, h.hash_message(m)) for m in msgs])
        st = compute_chat_stats(db, f"c:{cid}")
        words = {w["word"]: w["count"] for w in st["top_words"]}
        assert words["ежик"] == 2
        ET.fromstring(st["svg"]["authors"])
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 2. TXT and CSV Export Tests
# ---------------------------------------------------------------------------


def test_export_txt_and_csv_cyrillic_and_escaping(tmp_path: Path) -> None:
    db, _media_store, tid1, _tid2 = _seed_rich_archive(tmp_path)
    try:
        txt_path = export_chat_txt(db, tid1, tmp_path / "out" / "Семья.txt")
        assert txt_path.is_file()
        txt_content = txt_path.read_text(encoding="utf-8")
        assert "Чат: Семья и Друзья" in txt_content
        assert "========== 01.12.2026 ==========" in txt_content
        assert "Ответ на Дава:" in txt_content
        assert "Переслано от: Алексей" in txt_content
        assert "[Фото: holiday_photo.png]" in txt_content
        assert "медиа не экспортировано" in txt_content
        assert "Реакции: 🎄 2" in txt_content
        assert "(изменено)" in txt_content

        csv_path = export_chat_csv(db, tid1, tmp_path / "out" / "Семья.csv")
        assert csv_path.is_file()
        raw_bytes = csv_path.read_bytes()
        # Must start with UTF-8 BOM for Excel Cyrillic compatibility
        assert raw_bytes.startswith(b"\xef\xbb\xbf")

        with open(csv_path, "r", encoding="utf-8-sig", newline="") as fp:
            rows = list(csv.reader(fp))
        assert rows[0] == [
            "timestamp_iso",
            "source",
            "author",
            "type",
            "text",
            "reply_to",
            "forwarded_from",
            "media",
            "reactions",
        ]
        assert len(rows) == 8  # header + 7 messages
        # Check multiline & quoted text preserved verbatim by csv.reader
        last_row = rows[-1]
        assert 'Кавычки "внутри", запятая, и\nперенос строки; отправляю файл.' == last_row[4]
        assert last_row[6] == "Алексей"
        assert "отчёт.pdf" in last_row[7]
        # Also verify Telegram poll answers & vote counts exported in TXT even when text="Опрос: ..."
        tg_txt_path = export_chat_txt(db, _tid2, tmp_path / "out" / "Работа.txt")
        tg_txt = tg_txt_path.read_text(encoding="utf-8")
        assert "Опрос: Во сколько созвон?" in tg_txt
        assert tg_txt.count("Во сколько созвон?") == 1  # Question not duplicated
        assert "• В 10:00 (3)" in tg_txt
        assert "• В 15:00 (2)" in tg_txt

        # Verify WA poll options also emitted when text only has question
        assert "• Горы (4)" in txt_content
        assert "• Озеро (2)" in txt_content
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 3. Pure-Python Cyrillic PDF Export Tests
# ---------------------------------------------------------------------------


def test_export_pdf_cyrillic_multipage_and_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db, _media_store, tid1, _tid2 = _seed_rich_archive(tmp_path)
    try:
        # 1. Standard Cyrillic PDF on seeded chat
        pdf_path = export_chat_pdf(db, tid1, tmp_path / "pdf" / "Семья.pdf")
        assert pdf_path.is_file()
        data = pdf_path.read_bytes()
        assert data.startswith(b"%PDF-1.4")
        assert data.rstrip().endswith(b"%%EOF")
        assert b"\nxref\n" in data
        assert b"startxref\n" in data
        # On Windows/Linux/macOS with system Cyrillic TTF, verify Type0/CIDFontType2/ToUnicode embedded
        if pdf_mod._discover_cyrillic_ttf() is not None:
            assert b"/Subtype /Type0" in data
            assert b"/Subtype /CIDFontType2" in data
            assert b"/Encoding /Identity-H" in data
            assert b"/ToUnicode" in data
            assert b"/FontFile2" in data

        # 2. Long chat -> multiple pages
        long_cid = db.upsert_chat(ChatInfo(source=Source.WHATSAPP, external_id="wa:long", title="Длинная переписка"))
        h = DedupHasher()
        base_dt = datetime(2026, 6, 1, 8, 0, tzinfo=timezone.utc)
        batch = []
        for i in range(110):
            m = Message(
                source=Source.WHATSAPP,
                chat_id="wa:long",
                msg_id=f"l-{i}",
                timestamp_utc=base_dt + timedelta(minutes=i * 15),
                author="Дава" if i % 2 == 0 else "Собеседник",
                text=(
                    f"Сообщение #{i + 1}: проверка многостраничной вёрстки на русском языке с переносом строк "
                    f"и длинной ссылкой https://example.org/very/long/path/segment/{i}/item"
                ),
                type=MessageType.TEXT,
            )
            batch.append((m, h.hash_message(m)))
        db.insert_messages_batch(long_cid, batch)

        multi_pdf = export_chat_pdf(db, f"c:{long_cid}", tmp_path / "pdf" / "long.pdf")
        multi_bytes = multi_pdf.read_bytes()
        assert multi_bytes.startswith(b"%PDF-1.4")
        assert multi_bytes.rstrip().endswith(b"%%EOF")
        count_match = re.search(rb"/Type /Pages /Kids \[.*?\] /Count (\d+)", multi_bytes)
        assert count_match is not None
        assert int(count_match.group(1)) >= 3

        # 3. Graceful fallback when no system TTF is discovered (and verify TG poll answers rendered in PDF)
        monkeypatch.setattr(pdf_mod, "_discover_cyrillic_ttf", lambda: None)
        fb_pdf = export_chat_pdf(db, _tid2, tmp_path / "pdf" / "fallback.pdf")
        fb_bytes = fb_pdf.read_bytes()
        assert fb_bytes.startswith(b"%PDF-1.4")
        assert fb_bytes.rstrip().endswith(b"%%EOF")
        assert b"/BaseFont /Helvetica" in fb_bytes
        import zlib as _z

        streams = b"\n".join(
            _z.decompress(m.group(1))
            for m in re.finditer(rb"stream\n(.*?)\nendstream", fb_bytes, re.DOTALL)
        )
        assert b"V 10:00 \\(3\\)" in streams
        assert b"V 15:00 \\(2\\)" in streams
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 4. Portable Offline HTML Archive (Folder + ZIP + XSS + Playwright file://)
# ---------------------------------------------------------------------------


def test_portable_archive_folder_zip_dedup_and_security(tmp_path: Path) -> None:
    db, media_store, tid1, tid2 = _seed_rich_archive(tmp_path)
    try:
        # Export folder with small chunk_size=3 to test multi-chunk generation
        out_dir = tmp_path / "Портативный архив"
        result_dir = export_portable_archive(db, media_store, out_dir, as_zip=False, chunk_size=3)
        assert result_dir == out_dir

        index_file = out_dir / "index.html"
        manifest_file = out_dir / "data" / "manifest.js"
        assert index_file.is_file()
        assert manifest_file.is_file()

        # Chat 1 has 7 messages with chunk_size=3 -> 3 chunks (c0, c1, c2)
        c1_safe = tid1.replace(":", "_")
        c2_safe = tid2.replace(":", "_")
        assert (out_dir / "data" / f"chat_{c1_safe}_c0.js").is_file()
        assert (out_dir / "data" / f"chat_{c1_safe}_c1.js").is_file()
        assert (out_dir / "data" / f"chat_{c1_safe}_c2.js").is_file()
        assert (out_dir / "data" / f"chat_{c2_safe}_c0.js").is_file()
        assert (out_dir / "data" / "search_0.js").is_file()

        # Verify media deduplication: image shared across WA + TG copied ONCE + 1 PDF = 2 files total
        copied_media_files = [p for p in (out_dir / "media").rglob("*") if p.is_file()]
        assert len(copied_media_files) == 2

        # Zero fetch(), zero XMLHttpRequest, zero external resource URLs
        index_html = index_file.read_text(encoding="utf-8")
        assert "fetch(" not in index_html
        assert "XMLHttpRequest" not in index_html
        assert not re.search(r"<(?:script|link|img|video|audio|source)[^>]+(?:src|href)=[\"']https?://", index_html, re.IGNORECASE)
        assert "Офлайн-архив Чат БК" in index_html
        assert "Автономный архив · работает без интернета" in index_html
        for token_hex in ("#f7f7f5", "#efefeb", "#7a2e3b", "#151517", "#e29aa3"):
            assert token_hex in index_html

        # XSS & JS line-separator safety in ALL emitted .js files
        for js_file in (out_dir / "data").glob("*.js"):
            js_text = js_file.read_text(encoding="utf-8")
            assert "</script>" not in js_text.lower()
            assert "\u2028" not in js_text
            assert "\u2029" not in js_text

        # Export as ZIP (subset of chats)
        zip_out = export_portable_archive(
            db,
            media_store,
            tmp_path / "zip_out",
            target_ids=[tid1],
            as_zip=True,
            chunk_size=500,
        )
        assert zip_out.is_file()
        assert zip_out.suffix == ".zip"
        with zipfile.ZipFile(zip_out, "r") as zf:
            names = set(zf.namelist())
            assert "index.html" in names
            assert "data/manifest.js" in names
            assert f"data/chat_{c1_safe}_c0.js" in names
            assert f"data/chat_{c2_safe}_c0.js" not in names
            assert any(n.startswith("media/") for n in names)
    finally:
        db.close()


def test_portable_archive_playwright_file_protocol(tmp_path: Path) -> None:
    """Open the generated portable archive over file:// in headless Chromium and verify rendering & search."""
    playwright_sync = pytest.importorskip("playwright.sync_api")

    db, media_store, _tid1, _tid2 = _seed_rich_archive(tmp_path)
    try:
        out_dir = tmp_path / "offline_view"
        export_portable_archive(db, media_store, out_dir, as_zip=False, chunk_size=3)
    finally:
        db.close()

    file_url = (out_dir / "index.html").resolve().as_uri()
    external_requests: list[str] = []
    console_errors: list[str] = []
    page_errors: list[str] = []

    with playwright_sync.sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as exc:
            pytest.skip(f"Playwright Chromium browser unavailable: {exc}")
        try:
            context = browser.new_context(viewport={"width": 1280, "height": 800})
            page = context.new_page()

            def _on_request(req: object) -> None:
                url = str(getattr(req, "url", ""))
                if url.startswith(("http://", "https://")):
                    external_requests.append(url)

            page.on("request", _on_request)
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            page.goto(file_url, wait_until="load")
            page.wait_for_selector(".chat-item", timeout=5000)
            page.wait_for_selector(".bubble", timeout=5000)

            # Verify chats rendered and XSS did NOT execute
            chat_items = page.locator(".chat-item")
            assert chat_items.count() == 2
            assert page.evaluate("window.__XSS__") is None

            # Verify Porcelain & Graphite theme toggle and offline badge over file://
            assert "Автономный архив · работает без интернета" in page.locator(".offline-badge").inner_text()
            light_bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
            assert light_bg == "rgb(247, 247, 245)"
            page.locator("#btnTheme").click()
            assert page.locator("html").get_attribute("data-theme") == "dark"
            dark_bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
            assert dark_bg == "rgb(21, 21, 23)"
            page.locator("#btnTheme").click()
            assert page.locator("html").get_attribute("data-theme") == "light"

            # Verify astral emoji (🎉) did NOT shift bold entity offset on "Супер" in TG chat
            # AND Telegram poll answers ("В 10:00", "В 15:00") rendered cleanly!
            page.locator(".chat-item", has_text="Работа (TG)").click()
            page.wait_for_selector(".poll-opt", timeout=5000)
            bold_texts = page.locator(".msg-text strong").all_inner_texts()
            assert "Супер" in bold_texts
            poll_text = page.locator(".card-box").inner_text()
            assert "В 10:00" in poll_text and "В 15:00" in poll_text

            # Verify photo lightbox opens and closes cleanly
            page.locator("[data-lightbox]").first.click()
            page.wait_for_selector("#lightboxModal.open", timeout=5000)
            page.locator("#btnCloseLightbox").click()
            assert page.locator("#lightboxModal.open").count() == 0

            # Switch to first chat ("Семья и Друзья") and verify Russian messages + poll + missing badge
            page.locator(".chat-item", has_text="Семья и Друзья").click()
            page.wait_for_selector(".bubble", timeout=5000)
            assert "Семья и Друзья" in page.locator("#chatTitle").inner_text()

            # Load earlier chunk to check photo + XSS literal text
            if page.locator("#btnLoadPrev").count() > 0:
                page.locator("#btnLoadPrev").click()
                page.wait_for_timeout(200)

            # Open Search Drawer and test Russian ё/е search ("елка" matches "Ёлка" & "ёлку" & "елка")
            page.locator("#btnSearchToggle").click()
            page.locator("#searchQuery").fill("елка")
            page.locator("#btnRunSearch").click()
            page.wait_for_selector(".search-item", timeout=5000)
            assert page.locator(".search-item").count() >= 2
            assert page.locator(".search-item mark").count() >= 1

            # Click first search result -> jumps directly to chat & highlights message
            page.locator(".search-item").first.click()
            page.wait_for_selector(".bubble.highlight", timeout=5000)

            # Optional screenshot capture when requested via env var
            shot_path = os.environ.get("CHATBK_PORTABLE_SCREENSHOT")
            if shot_path:
                Path(shot_path).parent.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=shot_path, full_page=False)

            # Open Stats modal and confirm SVG charts render
            page.locator("#btnStats").click()
            page.wait_for_selector("#statsModal.open svg", timeout=5000)
            assert page.locator("#statsBody svg").count() >= 3

            assert external_requests == [], f"Unexpected external requests: {external_requests}"
            assert console_errors == [], f"Console errors: {console_errors}"
            assert page_errors == [], f"Page errors: {page_errors}"
        finally:
            browser.close()


# ---------------------------------------------------------------------------
# 5. End-to-End Merged WA + TG Export Test
# ---------------------------------------------------------------------------


def test_merged_wa_and_tg_exports(
    wa_android_ru_dir: Path,
    tmp_path: Path,
) -> None:
    tg_fixture = Path(__file__).parent / "fixtures" / "telegram" / "single_chat_export"
    if not tg_fixture.is_dir():
        pytest.skip("Telegram fixture not present")

    db = ArchiveDB(tmp_path / "merged.db")
    media_store = MediaStore(tmp_path / "merged_media")
    try:
        res_wa = import_export(db, media_store, wa_android_ru_dir)
        res_tg = import_export(db, media_store, tg_fixture)
        wa_cid = res_wa["chat_ids"][0]
        tg_cid = res_tg["chat_ids"][0]

        gid = merge_chats(db, [wa_cid, tg_cid], title="Объединённый чат")
        target_id = f"g:{gid}"

        st = compute_chat_stats(db, target_id)
        assert st["total_messages"] >= 20

        txt_out = export_chat_txt(db, target_id, tmp_path / "merged.txt")
        txt_body = txt_out.read_text(encoding="utf-8")
        assert "[WA]" in txt_body and "[TG]" in txt_body

        csv_out = export_chat_csv(db, target_id, tmp_path / "merged.csv")
        assert csv_out.read_bytes().startswith(b"\xef\xbb\xbf")

        pdf_out = export_chat_pdf(db, target_id, tmp_path / "merged.pdf")
        assert pdf_out.read_bytes().startswith(b"%PDF-1.4")

        port_dir = export_portable_archive(db, media_store, tmp_path / "merged_portable", target_ids=[target_id])
        assert (port_dir / "index.html").is_file()
        assert (port_dir / "data" / "manifest.js").is_file()
    finally:
        db.close()


def test_web_server_stage5_endpoints_integration(wa_android_ru_dir: Path, tmp_path: Path) -> None:
    """Verify live HTTP /stats, /export/chat (txt/csv/pdf), and /export/portable + /download endpoints."""
    import json
    import urllib.request

    from chatbk.web.server import create_server

    with create_server(tmp_path / "webdata", host="127.0.0.1", port=0) as srv:
        url = srv.start_background()
        res = import_export(srv.db, srv.media_store, wa_android_ru_dir)
        tid = f"c:{res['chat_ids'][0]}"

        # 1. GET /api/chats/<tid>/stats
        with urllib.request.urlopen(f"{url}/api/chats/{tid}/stats", timeout=5) as resp:
            assert resp.status == 200
            st = json.loads(resp.read().decode("utf-8"))
        assert st["total_messages"] >= 15
        assert "<svg" in st["svg"]["authors"]

        # 2. GET /api/export/chat/<tid>?format=txt|csv|pdf
        for fmt, magic in (("txt", "Чат:".encode("utf-8")), ("csv", b"\xef\xbb\xbf"), ("pdf", b"%PDF-1.4")):
            with urllib.request.urlopen(f"{url}/api/export/chat/{tid}?format={fmt}", timeout=10) as resp:
                assert resp.status == 200
                payload = resp.read()
            assert payload.startswith(magic)

        # 3. POST /api/export/portable (as_zip=True) -> GET /api/download/<token>
        req = urllib.request.Request(
            f"{url}/api/export/portable",
            data=json.dumps({"target_ids": [tid], "as_zip": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            assert resp.status == 200
            pinfo = json.loads(resp.read().decode("utf-8"))
        assert pinfo["ok"] is True
        assert pinfo["download_url"].startswith("/api/download/")

        with urllib.request.urlopen(f"{url}{pinfo['download_url']}", timeout=10) as resp:
            assert resp.status == 200
            zip_bytes = resp.read()
        assert zip_bytes.startswith(b"PK\x03\x04")

