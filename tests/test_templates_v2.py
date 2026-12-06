"""Tests for upgraded standalone offline templates: phone.html / phone_transfer.py and portable.py."""

from __future__ import annotations

import http.client
import json
import re
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from chatbk.core.db import ArchiveDB
from chatbk.core.dedup import DedupHasher
from chatbk.core.media import MediaStore
from chatbk.core.merge import merge_chats
from chatbk.core.models import ChatInfo, Message, MessageType
from chatbk.export.portable import _resolve_inferred_me_author, export_portable_archive
from chatbk.web import phone_transfer as pt

_FORBIDDEN_EXTERNAL_RE = re.compile(
    r"fonts\.googleapis\.com|fonts\.gstatic\.com|cdn\.magicpatterns\.com|unsplash\.com",
    re.IGNORECASE,
)


def _http_get(
    port: int,
    path: str,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        conn.request("GET", path, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


@pytest.fixture
def env(tmp_path: Path):
    db = ArchiveDB(tmp_path / "archive.db")
    media_store = MediaStore(tmp_path / "media")
    yield tmp_path, db, media_store
    db.close()


# =============================================================================
# 1. Phone Transfer HTML, Host/TTL Injection & Expired Page Tests
# =============================================================================


def test_phone_html_renders_hostname_live_ttl_and_multiformat_accept(env) -> None:
    tmp_path, db, media_store = env
    expected_host = socket.gethostname().strip() or "Компьютер"

    mgr = pt.PhoneTransferManager(db, media_store, temp_root=tmp_path / ".tmp_phone")
    try:
        st = mgr.start(ip="127.0.0.1", ttl_seconds=750)
        assert st["active"] is True
        assert st.get("hostname") == expected_host
        port = st["port"]
        token = st["url"].rsplit("/phone/", 1)[1]

        # Direct render_page_html() helper + live HTTP GET
        rendered = mgr.render_page_html(token)
        status, headers, raw = _http_get(port, f"/phone/{token}")
        assert status == 200
        assert headers.get("content-security-policy") == pt.PHONE_CSP
        html_str = raw.decode("utf-8")

        for doc in (rendered, html_str):
            # Strict offline compliance: zero external URLs or http(s):// strings
            assert "http://" not in doc
            assert "https://" not in doc
            assert not _FORBIDDEN_EXTERNAL_RE.search(doc)

            # Injected host, countdown, and inline config
            assert expected_host in doc
            assert "window.__CHATBK_PHONE__" in doc
            assert "{{TOKEN}}" not in doc
            assert "{{HOST_LABEL}}" not in doc
            assert "{{EXPIRES_MMSS}}" not in doc
            assert "{{PHONE_CONFIG_JSON}}" not in doc

            # Generalized multi-platform accept extensions & Russian copy
            assert 'accept=".zip,.txt,.json,.html,.htm,.csv,.js,.db,.sqlite"' in doc
            assert "ВКонтакте" in doc
            assert "Discord" in doc
            assert "Instagram" in doc
            assert "Viber" in doc

        # Parse embedded window.__CHATBK_PHONE__ JSON
        match = re.search(r"window\.__CHATBK_PHONE__\s*=\s*(\{.*?\});", html_str)
        assert match is not None
        cfg = json.loads(match.group(1))
        assert cfg["token"] == token
        assert cfg["host"] == expected_host
        assert expected_host in cfg["connectionLabel"]
        assert 740 <= int(cfg["expiresInSec"]) <= 750
        assert int(cfg["ttlSeconds"]) == 750
    finally:
        mgr.stop()


def test_phone_expired_html_direct_and_browser_403_vs_api_json(env) -> None:
    tmp_path, db, media_store = env

    # Seed private message to guarantee expired HTML never leaks archive data
    cid = db.upsert_chat(ChatInfo(source="vk", external_id="vk:secret", title="Секрет ВК"))
    db.insert_messages_batch(
        cid,
        [
            (
                Message(
                    source="vk",
                    chat_id="vk:secret",
                    msg_id="s1",
                    timestamp_utc=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
                    author="Алиса",
                    text="TOP_SECRET_NEVER_LEAK",
                    type=MessageType.TEXT,
                ),
                "hash_secret_1",
            )
        ],
    )

    # Direct helper check (including XSS escaping of reason)
    exp_html = pt.render_expired_html(reason='<script>alert("x")</script>')
    assert "Ссылка больше не работает" in exp_html
    assert "#f7f7f5" in exp_html and "#151517" in exp_html
    assert "#7a2e3b" in exp_html and "#e29aa3" in exp_html
    assert "<script>alert" not in exp_html
    assert "&lt;script&gt;alert" in exp_html
    assert "http://" not in exp_html
    assert "https://" not in exp_html
    assert not _FORBIDDEN_EXTERNAL_RE.search(exp_html)

    mgr = pt.PhoneTransferManager(db, media_store, temp_root=tmp_path / ".tmp_phone")
    try:
        st = mgr.start(ip="127.0.0.1", ttl_seconds=120)
        port = st["port"]

        # Browser GET (Accept: text/html) on invalid/expired token -> styled Porcelain & Graphite HTML 403
        code_html, hdrs_html, body_html = _http_get(
            port,
            "/phone/expired_or_wrong_token",
            headers={"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
        )
        assert code_html == 403
        assert "text/html" in (hdrs_html.get("content-type") or "")
        assert hdrs_html.get("content-security-policy") == pt.PHONE_CSP
        text_html = body_html.decode("utf-8")
        assert "Ссылка больше не работает" in text_html
        assert "TOP_SECRET_NEVER_LEAK" not in text_html
        assert "Секрет ВК" not in text_html
        assert "http://" not in text_html and "https://" not in text_html

        # Non-HTML / API client GET on wrong token -> preserves JSON 403
        code_json, hdrs_json, body_json = _http_get(port, "/phone/expired_or_wrong_token")
        assert code_json == 403
        assert "application/json" in (hdrs_json.get("content-type") or "")
        parsed = json.loads(body_json.decode("utf-8"))
        assert "error" in parsed
    finally:
        mgr.stop()


def test_phone_html_playwright_live_countdown_and_expiration(env) -> None:
    playwright_sync = pytest.importorskip("playwright.sync_api")
    tmp_path, db, media_store = env
    expected_host = socket.gethostname().strip() or "Компьютер"

    mgr = pt.PhoneTransferManager(db, media_store, temp_root=tmp_path / ".tmp_phone")
    try:
        st = mgr.start(ip="127.0.0.1", ttl_seconds=2)
        port = st["port"]
        token = st["url"].rsplit("/phone/", 1)[1]
        page_url = f"http://127.0.0.1:{port}/phone/{token}"

        external_requests: list[str] = []
        console_errors: list[str] = []
        page_errors: list[str] = []

        with playwright_sync.sync_playwright() as p:
            try:
                browser = p.chromium.launch(headless=True)
            except Exception as exc:
                pytest.skip(f"Playwright Chromium unavailable: {exc}")
            try:
                page = browser.new_page(viewport={"width": 390, "height": 844})

                def _on_req(req: Any) -> None:
                    u = str(getattr(req, "url", ""))
                    if u.startswith(("http://", "https://")) and not u.startswith(f"http://127.0.0.1:{port}/"):
                        external_requests.append(u)

                page.on("request", _on_req)
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                page.goto(page_url, wait_until="load")
                assert expected_host in page.locator("#connSub").inner_text()
                initial_ttl = page.locator("#ttlText").inner_text().strip()
                assert re.match(r"^\d{2}:\d{2}$", initial_ttl)

                # Wait for 2s TTL countdown to auto-transition UI into expired state
                page.wait_for_selector("#expiredSection:not([hidden])", timeout=5000)
                assert "Ссылка больше не работает" in page.locator("#expiredSection").inner_text()
                assert page.locator("#activeContent").is_hidden()
                assert page.locator("#ttlPill").is_hidden()

                assert external_requests == []
                assert console_errors == []
                assert page_errors == []
            finally:
                browser.close()
    finally:
        mgr.stop()


# =============================================================================
# 2. Portable Offline Archive: Single-Chat Auto-Hide, Multi-Platform, Mine & Local Time
# =============================================================================


def _seed_multiplatform_archive(tmp_path: Path) -> tuple[ArchiveDB, MediaStore, dict[str, str]]:
    """Seed archive with VK, Discord, Instagram, Custom source, and a 3-platform merged group (zero Telegram)."""
    db = ArchiveDB(tmp_path / "multi.db")
    media_store = MediaStore(tmp_path / "multi_media")

    # Register a custom platform if backend-core's upsert_custom_platform is available
    upsert_custom = getattr(db, "upsert_custom_platform", None)
    if callable(upsert_custom):
        try:
            upsert_custom(
                slug="custom:icq_old",
                display_name="ICQ Архив",
                short_label="ICQ",
                color_light="#5e6b4f",
                color_dark="#a7ba91",
            )
        except TypeError:
            pass

    base_dt = datetime(2026, 6, 14, 15, 30, 0, tzinfo=timezone.utc)
    hasher = DedupHasher()

    # 1. VK chat (with explicit outgoing is_from_me + incoming)
    vk_cid = db.upsert_chat(ChatInfo(source="vk", external_id="vk:101", title="Мария ВК"))
    vk_msgs = [
        Message(
            source="vk",
            chat_id="vk:101",
            msg_id="vk1",
            timestamp_utc=base_dt,
            author="Мария",
            text="Привет из ВКонтакте!",
            type=MessageType.TEXT,
            extra={"is_from_me": False},
        ),
        Message(
            source="vk",
            chat_id="vk:101",
            msg_id="vk2",
            timestamp_utc=base_dt + timedelta(minutes=7),
            author="Дмитрий",
            text="Отвечаю из ВК — это моё исходящее сообщение",
            type=MessageType.TEXT,
            extra={"is_from_me": True},
        ),
    ]
    db.insert_messages_batch(vk_cid, [(m, hasher.hash_message(m)) for m in vk_msgs])

    # 2. Discord chat
    dc_cid = db.upsert_chat(ChatInfo(source="discord", external_id="dc:202", title="Сервер разработки"))
    dc_msgs = [
        Message(
            source="discord",
            chat_id="dc:202",
            msg_id="dc1",
            timestamp_utc=base_dt + timedelta(hours=1),
            author="Мария",
            text="Перешли обсуждать в Discord",
            type=MessageType.TEXT,
        ),
        Message(
            source="discord",
            chat_id="dc:202",
            msg_id="dc2",
            timestamp_utc=base_dt + timedelta(hours=1, minutes=5),
            author="Я",
            text="Принято, вижу канал",
            type=MessageType.TEXT,
        ),
    ]
    db.insert_messages_batch(dc_cid, [(m, hasher.hash_message(m)) for m in dc_msgs])

    # 3. Instagram chat
    ig_cid = db.upsert_chat(ChatInfo(source="instagram", external_id="ig:303", title="Мария IG"))
    ig_msgs = [
        Message(
            source="instagram",
            chat_id="ig:303",
            msg_id="ig1",
            timestamp_utc=base_dt + timedelta(hours=2),
            author="Мария",
            text="Сторис и фото в Instagram",
            type=MessageType.TEXT,
        ),
    ]
    db.insert_messages_batch(ig_cid, [(m, hasher.hash_message(m)) for m in ig_msgs])

    # 4. Custom source chat
    custom_cid = db.upsert_chat(ChatInfo(source="custom:icq_old", external_id="icq:404", title="Старый ICQ"))
    custom_msgs = [
        Message(
            source="custom:icq_old",
            chat_id="icq:404",
            msg_id="icq1",
            timestamp_utc=base_dt + timedelta(hours=3),
            author="Олег",
            text="Олдскульный привет из кастомного источника",
            type=MessageType.TEXT,
        ),
    ]
    db.insert_messages_batch(custom_cid, [(m, hasher.hash_message(m)) for m in custom_msgs])

    # 5. Merged 3-platform group (VK + Discord + Instagram — ZERO Telegram!)
    # Create a dedicated copy of chats for merging so standalone VK/Discord/IG chats stay visible too
    vk_m = db.upsert_chat(ChatInfo(source="vk", external_id="vk:merge1", title="Алексей (ВК)"))
    dc_m = db.upsert_chat(ChatInfo(source="discord", external_id="dc:merge1", title="Алексей (DC)"))
    ig_m = db.upsert_chat(ChatInfo(source="instagram", external_id="ig:merge1", title="Алексей (IG)"))
    db.insert_messages_batch(
        vk_m,
        [
            (
                Message(
                    source="vk",
                    chat_id="vk:merge1",
                    msg_id="mv1",
                    timestamp_utc=base_dt + timedelta(minutes=1),
                    author="Алексей",
                    text="Сообщение из ВК в склеенном чате",
                    type=MessageType.TEXT,
                ),
                hasher.hash_message(
                    Message(
                        source="vk",
                        chat_id="vk:merge1",
                        msg_id="mv1",
                        timestamp_utc=base_dt + timedelta(minutes=1),
                        author="Алексей",
                        text="Сообщение из ВК в склеенном чате",
                        type=MessageType.TEXT,
                    )
                ),
            )
        ],
    )
    db.insert_messages_batch(
        dc_m,
        [
            (
                Message(
                    source="discord",
                    chat_id="dc:merge1",
                    msg_id="md1",
                    timestamp_utc=base_dt + timedelta(minutes=2),
                    author="Я",
                    text="Сообщение из Discord в склеенном чате",
                    type=MessageType.TEXT,
                ),
                hasher.hash_message(
                    Message(
                        source="discord",
                        chat_id="dc:merge1",
                        msg_id="md1",
                        timestamp_utc=base_dt + timedelta(minutes=2),
                        author="Я",
                        text="Сообщение из Discord в склеенном чате",
                        type=MessageType.TEXT,
                    )
                ),
            )
        ],
    )
    db.insert_messages_batch(
        ig_m,
        [
            (
                Message(
                    source="instagram",
                    chat_id="ig:merge1",
                    msg_id="mi1",
                    timestamp_utc=base_dt + timedelta(minutes=3),
                    author="Алексей",
                    text="Сообщение из Instagram в склеенном чате",
                    type=MessageType.TEXT,
                ),
                hasher.hash_message(
                    Message(
                        source="instagram",
                        chat_id="ig:merge1",
                        msg_id="mi1",
                        timestamp_utc=base_dt + timedelta(minutes=3),
                        author="Алексей",
                        text="Сообщение из Instagram в склеенном чате",
                        type=MessageType.TEXT,
                    )
                ),
            )
        ],
    )
    gid = merge_chats(db, [vk_m, dc_m, ig_m], title="Алексей (3 платформы)")

    return db, media_store, {
        "vk": f"c:{vk_cid}",
        "discord": f"c:{dc_cid}",
        "instagram": f"c:{ig_cid}",
        "custom": f"c:{custom_cid}",
        "merged": f"g:{gid}",
        "base_ts": str(int(base_dt.timestamp())),
    }


def test_portable_single_chat_sidebar_autohide_and_zero_external_urls(tmp_path: Path) -> None:
    playwright_sync = pytest.importorskip("playwright.sync_api")
    db, media_store, ids = _seed_multiplatform_archive(tmp_path)
    try:
        out_dir = tmp_path / "single_vk_portable"
        export_portable_archive(db, media_store, out_dir, target_ids=[ids["vk"]], as_zip=False)
    finally:
        db.close()

    index_html = (out_dir / "index.html").read_text(encoding="utf-8")
    assert "fetch(" not in index_html
    assert "XMLHttpRequest" not in index_html
    assert not _FORBIDDEN_EXTERNAL_RE.search(index_html)
    assert not re.search(
        r"<(?:script|link|img|video|audio|source)[^>]+(?:src|href)=[\"']https?://",
        index_html,
        re.IGNORECASE,
    )

    file_url = (out_dir / "index.html").resolve().as_uri()
    with playwright_sync.sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as exc:
            pytest.skip(f"Playwright Chromium unavailable: {exc}")
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(file_url, wait_until="load")
            page.wait_for_selector(".bubble", timeout=5000)

            # Single-chat archive auto-hides the left sidebar!
            assert page.locator("#sidebar").is_hidden()
            assert "single-chat" in (page.locator("#workspace").get_attribute("class") or "")
            assert "Мария ВК" in page.locator("#chatTitle").inner_text()

            # Badge shows ВКонтакте (never Telegram)
            sub_text = page.locator("#chatSub").inner_text()
            assert "ВКонтакте" in sub_text
            assert "Telegram" not in sub_text

            # Outgoing is_from_me message is rendered with .msg-wrap.mine and warm blush --mine bg (#f2e8ea)
            mine_wraps = page.locator(".msg-wrap.mine")
            assert mine_wraps.count() == 1
            assert "исходящее сообщение" in mine_wraps.first.inner_text()
            mine_bg = mine_wraps.first.locator(".bubble").evaluate(
                "el => getComputedStyle(el).backgroundColor"
            )
            assert mine_bg == "rgb(242, 232, 234)"
        finally:
            browser.close()


def test_portable_multiplatform_badges_filter_mine_and_local_time(tmp_path: Path) -> None:
    playwright_sync = pytest.importorskip("playwright.sync_api")
    db, media_store, ids = _seed_multiplatform_archive(tmp_path)
    try:
        out_dir = tmp_path / "multi_portable"
        export_portable_archive(db, media_store, out_dir, as_zip=False)
    finally:
        db.close()

    base_ts = int(ids["base_ts"])
    file_url = (out_dir / "index.html").resolve().as_uri()
    external_requests: list[str] = []
    console_errors: list[str] = []
    page_errors: list[str] = []

    with playwright_sync.sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as exc:
            pytest.skip(f"Playwright Chromium unavailable: {exc}")
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.on(
                "request",
                lambda req: external_requests.append(req.url)
                if req.url.startswith(("http://", "https://"))
                else None,
            )
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            page.goto(file_url, wait_until="load")
            page.wait_for_selector(".chat-item", timeout=5000)

            # Multi-chat archive keeps sidebar visible & shows platform filter pills
            assert page.locator("#sidebar").is_visible()
            assert page.locator("#platformFilter").is_visible()
            assert page.locator(".chat-item").count() == 5

            # Verify platform badges in chat list — ZERO mislabeling as Telegram!
            list_text = page.locator("#chatList").inner_text()
            assert "ВКонтакте" in list_text
            assert "Discord" in list_text
            assert "Instagram" in list_text
            assert "Telegram" not in list_text
            assert "ICQ" in list_text or "Icq" in list_text

            # Filter by Discord -> only chats containing Discord remain (Discord chat + merged 3-platform chat)
            page.locator('#platformFilter .pf-pill[data-pf="discord"]').click()
            assert page.locator(".chat-item").count() == 2

            # Filter by Merged -> only merged 3-platform chat remains
            page.locator('#platformFilter .pf-pill[data-pf="merged"]').click()
            assert page.locator(".chat-item").count() == 1
            assert "Алексей (3 платформы)" in page.locator(".chat-item").first.inner_text()

            # Open merged 3-platform chat and inspect per-message badges & header badge
            page.locator(".chat-item").first.click()
            page.wait_for_selector(".bubble", timeout=5000)
            header_sub = page.locator("#chatSub").inner_text()
            assert "+1" in header_sub
            assert "Telegram" not in header_sub

            timeline_badges = page.locator("#timeline .source-mark").all_inner_texts()
            assert set(timeline_badges) == {"ВКонтакте", "Discord", "Instagram"}
            assert "Telegram" not in timeline_badges

            # Outgoing author "Я" is auto-right-aligned (.msg-wrap.mine)
            assert page.locator("#timeline .msg-wrap.mine").count() == 1
            assert "Discord" in page.locator("#timeline .msg-wrap.mine").first.inner_text()

            # Author selector can flip outgoing alignment to "Алексей"
            page.locator("#meAuthorSelect").select_option("Алексей")
            assert page.locator("#timeline .msg-wrap.mine").count() == 2

            # Reset filter -> open VK chat and verify local time matches browser's local timezone formatting
            page.locator('#platformFilter .pf-pill[data-pf="all"]').click()
            assert page.locator(".chat-item").count() == 5
            page.locator(".chat-item", has_text="Мария ВК").click()
            page.wait_for_selector(".bubble", timeout=5000)

            expected_local_hm = page.evaluate(
                """(ts) => {
                    const d = new Date(ts * 1000);
                    return d.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit", hour12: false });
                }""",
                base_ts,
            )
            rendered_times = page.locator("#timeline .msg-time").all_inner_texts()
            assert expected_local_hm in rendered_times

            assert external_requests == []
            assert console_errors == []
            assert page_errors == []
        finally:
            browser.close()


def test_portable_1on1_title_identity_detection_and_wide_messenger_layout(tmp_path: Path) -> None:
    """1-on-1 chat titled 'Дили' with authors 'Дили' & 'Big boss' auto-aligns 'Big boss' right (--mine)."""
    playwright_sync = pytest.importorskip("playwright.sync_api")

    # Unit checks on title normalization & 1-on-1 peer matching
    assert _resolve_inferred_me_author("Дили", ["Дили", "Big boss"]) == "Big boss"
    assert _resolve_inferred_me_author("Чат WhatsApp с Дили", ["Дили", "Big boss"]) == "Big boss"
    assert _resolve_inferred_me_author("WhatsApp Chat with Дили (WhatsApp)", ["Дили", "Big boss"]) == "Big boss"
    assert _resolve_inferred_me_author("Семья", ["Дили", "Big boss", "Анна"]) is None

    db = ArchiveDB(tmp_path / "dili.db")
    media_store = MediaStore(tmp_path / "dili_media")
    hasher = DedupHasher()
    base_dt = datetime(2026, 6, 14, 18, 0, 0, tzinfo=timezone.utc)
    try:
        cid = db.upsert_chat(ChatInfo(source="whatsapp", external_id="wa:dili", title="Дили"))
        msgs = [
            Message(
                source="whatsapp",
                chat_id="wa:dili",
                msg_id="d1",
                timestamp_utc=base_dt,
                author="Дили",
                text="Привет! Ты где?",
                type=MessageType.TEXT,
            ),
            Message(
                source="whatsapp",
                chat_id="wa:dili",
                msg_id="d2",
                timestamp_utc=base_dt + timedelta(minutes=2),
                author="Big boss",
                text="Уже еду, буду через 10 минут",
                type=MessageType.TEXT,
            ),
            Message(
                source="whatsapp",
                chat_id="wa:dili",
                msg_id="d3",
                timestamp_utc=base_dt + timedelta(minutes=3),
                author="Дили",
                text="Отлично, жду",
                type=MessageType.TEXT,
            ),
        ]
        db.insert_messages_batch(cid, [(m, hasher.hash_message(m)) for m in msgs])

        out_dir = tmp_path / "dili_portable"
        export_portable_archive(db, media_store, out_dir, target_ids=[f"c:{cid}"], as_zip=False)
    finally:
        db.close()

    file_url = (out_dir / "index.html").resolve().as_uri()
    with playwright_sync.sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as exc:
            pytest.skip(f"Playwright Chromium unavailable: {exc}")
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(file_url, wait_until="load")
            page.wait_for_selector(".bubble", timeout=5000)

            # Wide timeline container (max-width: 1120px) on 1440px viewport
            inner_width = page.locator(".timeline-inner").evaluate("el => el.getBoundingClientRect().width")
            assert inner_width >= 1000

            # Auto-detected left/right split: "Big boss" -> .mine (RIGHT), "Дили" -> incoming (LEFT)
            mine_wraps = page.locator("#timeline .msg-wrap.mine")
            peer_wraps = page.locator("#timeline .msg-wrap:not(.mine):not(.system-wrap)")
            assert mine_wraps.count() == 1
            assert peer_wraps.count() == 2
            assert "Big boss" in mine_wraps.first.inner_text()
            assert "Дили" in peer_wraps.first.inner_text()

            mine_box = mine_wraps.first.locator(".bubble").bounding_box()
            peer_box = peer_wraps.first.locator(".bubble").bounding_box()
            assert mine_box is not None and peer_box is not None
            assert mine_box["x"] > peer_box["x"] + 200

            # Light mode --mine (#f2e8ea) vs --sheet (#ffffff)
            light_mine_bg = mine_wraps.first.locator(".bubble").evaluate("el => getComputedStyle(el).backgroundColor")
            light_peer_bg = peer_wraps.first.locator(".bubble").evaluate("el => getComputedStyle(el).backgroundColor")
            assert light_mine_bg == "rgb(242, 232, 234)"
            assert light_peer_bg == "rgb(255, 255, 255)"

            # Dark mode --mine (#2f2026) & border (#49303a) distinctly separated from --sheet (#1d1d20)
            page.locator("#btnTheme").click()
            dark_mine_bg = mine_wraps.first.locator(".bubble").evaluate("el => getComputedStyle(el).backgroundColor")
            dark_mine_border = mine_wraps.first.locator(".bubble").evaluate("el => getComputedStyle(el).borderTopColor")
            dark_peer_bg = peer_wraps.first.locator(".bubble").evaluate("el => getComputedStyle(el).backgroundColor")
            assert dark_mine_bg == "rgb(47, 32, 38)"
            assert dark_mine_border == "rgb(73, 48, 58)"
            assert dark_peer_bg == "rgb(29, 29, 32)"

            # Manual override dropdown still works on top of auto-detection
            page.locator("#meAuthorSelect").select_option("Дили")
            assert page.locator("#timeline .msg-wrap.mine").count() == 2
            assert "Дили" in page.locator("#timeline .msg-wrap.mine").first.inner_text()

            page.locator("#meAuthorSelect").select_option("__none__")
            assert page.locator("#timeline .msg-wrap.mine").count() == 0
        finally:
            browser.close()
