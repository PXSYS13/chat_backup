"""Интеграционные и модульные тесты Stage 4: локальный веб-сервер, API, Range 206, CLI и браузерный UI."""

from __future__ import annotations

import io
import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from chatbk.__main__ import build_arg_parser, default_data_dir
from chatbk.web.server import (
    CHUNK_SIZE,
    STRICT_CSP,
    ChatBKServer,
    create_server,
    parse_multipart_stream,
    parse_range_header,
)

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
WA_ANDROID_RU = FIXTURES_DIR / "whatsapp" / "android_ru"
WA_IOS_ZIP = FIXTURES_DIR / "whatsapp" / "Чат WhatsApp с Даша.zip"
WA_INVALID = FIXTURES_DIR / "whatsapp" / "invalid_not_whatsapp.txt"
TG_SINGLE = FIXTURES_DIR / "telegram" / "single_chat_export"
TG_FULL = FIXTURES_DIR / "telegram" / "full_account_export"
TG_INVALID = FIXTURES_DIR / "telegram" / "invalid_broken.json"


# ---------------------------------------------------------------------------
# HTTP helpers (stdlib only)
# ---------------------------------------------------------------------------


def _http_request(
    url: str,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, resp.read()
    except urllib.error.HTTPError as exc:
        hdrs = {k.lower(): v for k, v in exc.headers.items()}
        return exc.code, hdrs, exc.read()


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    hdrs = {"Content-Type": "application/json; charset=utf-8"} if body is not None else {}
    status, _, raw = _http_request(url, method=method, data=body, headers=hdrs)
    return status, json.loads(raw.decode("utf-8"))


def _build_multipart_body(
    fields: list[tuple[str, str]],
    files: list[tuple[str, str, bytes]],
    boundary: str = "----ChatBKTestBoundary987654",
) -> tuple[bytes, str]:
    buf = io.BytesIO()
    b_bytes = boundary.encode("ascii")
    for name, val in fields:
        buf.write(b"--" + b_bytes + b"\r\n")
        buf.write(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        buf.write(val.encode("utf-8") + b"\r\n")
    for field_name, filename, content in files:
        encoded_fn = urllib.parse.quote(filename, safe="")
        buf.write(b"--" + b_bytes + b"\r\n")
        buf.write(
            (
                f'Content-Disposition: form-data; name="{field_name}"; '
                f'filename="{filename}"; filename*=UTF-8\'\'{encoded_fn}\r\n'
                f"Content-Type: application/octet-stream\r\n\r\n"
            ).encode("utf-8")
        )
        buf.write(content + b"\r\n")
    buf.write(b"--" + b_bytes + b"--\r\n")
    return buf.getvalue(), f"multipart/form-data; boundary={boundary}"


def _poll_import_job(base_url: str, job_id: str, timeout: float = 15.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, data = _http_json(f"{base_url}/api/import/status/{job_id}")
        assert status == 200
        if data.get("done"):
            return data
        time.sleep(0.05)
    raise AssertionError(f"Задача импорта {job_id} не завершилась за {timeout}с")


@pytest.fixture()
def live_server(tmp_path: Path):
    data_dir = tmp_path / "Архив Чат БК"
    srv = create_server(data_dir=data_dir, host="127.0.0.1", port=0)
    srv.start_background()
    try:
        yield srv
    finally:
        srv.shutdown()


# ---------------------------------------------------------------------------
# Базовые тесты сервера, безопасности, CSP и статики
# ---------------------------------------------------------------------------


def test_loopback_only_enforcement(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        create_server(tmp_path, host="0.0.0.0", port=0)


def test_create_server_avoids_blocking_getfqdn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: binding the local HTTP server must never stall on reverse-DNS socket.getfqdn."""

    def _forbid_getfqdn(*_args: Any, **_kwargs: Any) -> str:
        raise AssertionError("socket.getfqdn must not be called during server_bind")

    monkeypatch.setattr(socket, "getfqdn", _forbid_getfqdn)
    with create_server(tmp_path / "nodns", host="127.0.0.1", port=0) as srv:
        assert srv.host == "127.0.0.1"
        assert srv.port > 0


def test_index_csp_russian_and_zero_external_refs(live_server: ChatBKServer) -> None:
    status, headers, raw = _http_request(f"{live_server.url}/")
    assert status == 200
    assert headers.get("content-security-policy") == STRICT_CSP
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("referrer-policy") == "no-referrer"

    html = raw.decode("utf-8")
    assert "Чат БК" in html
    assert 'id="root"' in html
    assert "/static/app.css" in html
    assert "/static/app.js" in html

    # Строгая проверка: ноль внешних ссылок в тегах <script>, <link>, <img>
    assert not re.search(r"<(?:script|link|img)\b[^>]*\b(?:src|href)\s*=\s*['\"]https?://", html, re.I)

    # Проверяем CSS и JS статику на 200 OK, MIME и отсутствие внешних загрузок
    css_status, css_hdrs, css_raw = _http_request(f"{live_server.url}/static/app.css")
    assert css_status == 200
    assert "text/css" in css_hdrs.get("content-type", "")
    css_text = css_raw.decode("utf-8")
    assert not re.search(r"url\(\s*['\"]?https?://", css_text, re.I)
    assert "@import" not in css_text
    assert "fonts.googleapis.com" not in css_text.lower()

    js_status, js_hdrs, js_raw = _http_request(f"{live_server.url}/static/app.js")
    assert js_status == 200
    assert "javascript" in js_hdrs.get("content-type", "")
    js_text = js_raw.decode("utf-8")
    assert "Только на этом компьютере" in js_text
    assert "WhatsApp" in js_text and "Telegram" in js_text
    assert "cdn." not in js_text.lower()
    assert "googleapis.com" not in js_text.lower()
    assert "gstatic.com" not in js_text.lower()
    assert "unsplash.com" not in js_text.lower()

    # Path traversal на /static должен отклоняться (включая вложенные сегменты)
    for bad_rel in ("..%2Fserver.py", "assets/..%2F..%2Fserver.py"):
        bad_status, _, _ = _http_request(f"{live_server.url}/static/{bad_rel}")
        assert bad_status in (400, 403, 404)


def test_status_endpoint(live_server: ChatBKServer) -> None:
    status, data = _http_json(f"{live_server.url}/api/status")
    assert status == 200
    assert data["offline"] is True
    assert data["version"]
    assert "Архив Чат БК" in data["data_dir"]
    assert data["stats"]["messages_count"] == 0
    assert data["imports"] == []


# ---------------------------------------------------------------------------
# Потоковый multipart-парсер (проверка разрыва границы на стыке чанков)
# ---------------------------------------------------------------------------


def test_streaming_multipart_boundary_split_across_chunks(tmp_path: Path) -> None:
    # Создаём бинарный payload размером ровно вокруг CHUNK_SIZE, чтобы граница попала на стык
    payload_a = os.urandom(CHUNK_SIZE + 17)
    payload_b = b"hello\r\n--almost-not-boundary\r\nworld"
    raw_body, content_type = _build_multipart_body(
        fields=[("source_hint", "whatsapp"), ("paths", "папка/a.bin"), ("paths", "папка/b.txt")],
        files=[("files", "a.bin", payload_a), ("files", "b.txt", payload_b)],
        boundary="BoundarySplitEdgeCase123",
    )
    boundary = content_type.split("boundary=", 1)[1].encode("latin-1")
    fields, parts = parse_multipart_stream(
        io.BytesIO(raw_body),
        len(raw_body),
        boundary,
        tmp_path,
    )
    assert fields["source_hint"] == ["whatsapp"]
    assert fields["paths"] == ["папка/a.bin", "папка/b.txt"]
    assert len(parts) == 2
    assert parts[0][0].read_bytes() == payload_a
    assert parts[1][0].read_bytes() == payload_b


# ---------------------------------------------------------------------------
# Импорт через /api/import/path и /api/import/upload + ошибки с guide_key
# ---------------------------------------------------------------------------


def test_import_path_and_upload_and_dedup(live_server: ChatBKServer) -> None:
    # 1. Импорт локальной папки WhatsApp Android RU (zero-copy)
    st, resp = _http_json(
        f"{live_server.url}/api/import/path",
        method="POST",
        payload={"path": str(WA_ANDROID_RU), "source_hint": None},
    )
    assert st == 200
    wa_job = _poll_import_job(live_server.url, resp["job_id"])
    assert wa_job["stage"] == "done"
    assert wa_job["error"] is None
    assert wa_job["result"]["source"] == "whatsapp"
    assert wa_job["result"]["added"] >= 10
    assert wa_job["result"]["duplicates"] == 0

    # Повторный импорт той же папки -> 0 новых, все пропущены как дубли
    st, resp2 = _http_json(
        f"{live_server.url}/api/import/path",
        method="POST",
        payload={"path": str(WA_ANDROID_RU)},
    )
    assert st == 200
    wa_job2 = _poll_import_job(live_server.url, resp2["job_id"])
    assert wa_job2["result"]["added"] == 0
    assert wa_job2["result"]["duplicates"] == wa_job["result"]["added"]

    # 2. Загрузка WhatsApp ZIP с кириллическим именем через multipart /api/import/upload
    zip_bytes = WA_IOS_ZIP.read_bytes()
    body, ct = _build_multipart_body(
        fields=[("paths", WA_IOS_ZIP.name)],
        files=[("files", WA_IOS_ZIP.name, zip_bytes)],
    )
    up_st, _, up_raw = _http_request(
        f"{live_server.url}/api/import/upload",
        method="POST",
        data=body,
        headers={"Content-Type": ct, "Content-Length": str(len(body))},
    )
    assert up_st == 200
    up_job = _poll_import_job(live_server.url, json.loads(up_raw)["job_id"])
    assert up_job["error"] is None
    assert up_job["result"]["added"] > 0

    # 3. Загрузка целой папки Telegram (множество файлов с сохранением относительных путей)
    tg_fields: list[tuple[str, str]] = []
    tg_files: list[tuple[str, str, bytes]] = []
    for file_path in sorted(TG_SINGLE.rglob("*")):
        if file_path.is_file():
            rel = file_path.relative_to(TG_SINGLE).as_posix()
            tg_fields.append(("paths", f"single_chat_export/{rel}"))
            tg_files.append(("files", file_path.name, file_path.read_bytes()))

    tg_body, tg_ct = _build_multipart_body(fields=tg_fields, files=tg_files)
    tg_st, _, tg_raw = _http_request(
        f"{live_server.url}/api/import/upload",
        method="POST",
        data=tg_body,
        headers={"Content-Type": tg_ct, "Content-Length": str(len(tg_body))},
    )
    assert tg_st == 200
    tg_job = _poll_import_job(live_server.url, json.loads(tg_raw)["job_id"])
    assert tg_job["error"] is None
    assert tg_job["result"]["source"] == "telegram"
    assert tg_job["result"]["added"] >= 20
    assert tg_job["result"]["media_saved"] >= 5

    # Проверяем /api/chats и /api/status
    st_chats, chats_data = _http_json(f"{live_server.url}/api/chats")
    assert st_chats == 200
    assert len(chats_data["chats"]) == 3
    assert len(chats_data["raw_chats"]) == 3

    st_status, status_data = _http_json(f"{live_server.url}/api/status")
    assert st_status == 200
    assert status_data["stats"]["chats_count"] == 3
    assert len(status_data["imports"]) == 4


def test_invalid_export_returns_russian_error_and_guide_key(live_server: ChatBKServer) -> None:
    # Невалидный файл WhatsApp
    st, resp = _http_json(
        f"{live_server.url}/api/import/path",
        method="POST",
        payload={"path": str(WA_INVALID)},
    )
    assert st == 200
    job = _poll_import_job(live_server.url, resp["job_id"])
    assert job["done"] is True
    assert job["stage"] == "error"
    assert job["error"]
    assert job["guide_key"] in ("whatsapp", "telegram", "general")

    # Сломанный JSON с подсказкой telegram
    st2, resp2 = _http_json(
        f"{live_server.url}/api/import/path",
        method="POST",
        payload={"path": str(TG_INVALID), "source_hint": "telegram"},
    )
    assert st2 == 200
    job2 = _poll_import_job(live_server.url, resp2["job_id"])
    assert job2["done"] is True
    assert job2["error"]
    assert job2["guide_key"] == "telegram"


# ---------------------------------------------------------------------------
# Пагинация, around=, поиск (ё/е + фильтры), медиа Range 206
# ---------------------------------------------------------------------------


def test_messages_pagination_around_search_and_media_range(live_server: ChatBKServer) -> None:
    # Импортируем Telegram single_chat_export и WhatsApp Android RU
    for p in (TG_SINGLE, WA_ANDROID_RU):
        st, r = _http_json(f"{live_server.url}/api/import/path", method="POST", payload={"path": str(p)})
        assert st == 200
        job = _poll_import_job(live_server.url, r["job_id"])
        assert job["error"] is None

    _, chats_data = _http_json(f"{live_server.url}/api/chats")
    tg_chat = next(c for c in chats_data["chats"] if "telegram" in c["sources"])
    tg_tid = tg_chat["target_id"]

    # Пагинация сообщений
    st1, page1 = _http_json(f"{live_server.url}/api/chats/{tg_tid}/messages?offset=0&limit=5")
    assert st1 == 200
    assert len(page1["messages"]) == 5
    assert page1["total"] >= 20

    st2, page2 = _http_json(f"{live_server.url}/api/chats/{tg_tid}/messages?offset=5&limit=5")
    assert st2 == 200
    assert page2["messages"][0]["id"] != page1["messages"][0]["id"]

    # Переход around=<msg_id>
    target_msg_id = page2["messages"][2]["id"]
    st_ar, around_res = _http_json(
        f"{live_server.url}/api/chats/{tg_tid}/messages?around={target_msg_id}&limit=6"
    )
    assert st_ar == 200
    assert around_res["highlight_index"] is not None
    assert around_res["messages"][around_res["highlight_index"]]["id"] == target_msg_id

    # Список авторов
    st_auth, authors_res = _http_json(f"{live_server.url}/api/chats/{tg_tid}/authors")
    assert st_auth == 200
    author_names = {a["author"] for a in authors_res["authors"]}
    assert "Алексей Смирнов" in author_names
    assert "Дава" in author_names

    # Поиск с ё/е: в WhatsApp есть «всё хорошо», ищем «все хорошо»
    q_all = urllib.parse.urlencode({"q": "все хорошо"})
    st_s1, s1 = _http_json(f"{live_server.url}/api/search?{q_all}")
    assert st_s1 == 200
    assert s1["total"] >= 1
    assert any("всё" in item["text"].lower() for item in s1["items"])

    # Поиск по фильтру типа: voice, round_video, photo, link, poll
    for ftype in ("voice", "round_video", "photo", "link", "poll"):
        st_f, res_f = _http_json(
            f"{live_server.url}/api/search?target_id={urllib.parse.quote(tg_tid)}&type={ftype}"
        )
        assert st_f == 200
        assert res_f["total"] >= 1, f"Ожидались результаты для type={ftype}"

    # Поиск с фильтром по дате YYYY-MM-DD и автору
    q_filt = urllib.parse.urlencode(
        {
            "target_id": tg_tid,
            "author": "Дава",
            "date_from": "2024-05-01",
            "date_to": "2024-05-01",
        }
    )
    st_df, res_df = _http_json(f"{live_server.url}/api/search?{q_filt}")
    assert st_df == 200
    assert res_df["total"] >= 1
    assert all(item["author"] == "Дава" for item in res_df["items"])

    # Проверяем отдачу медиафайла и HTTP Range 206 Partial Content
    _, all_tg = _http_json(f"{live_server.url}/api/chats/{tg_tid}/messages?offset=0&limit=100")
    stored_media = None
    for m in all_tg["messages"]:
        for mi in m["media"]:
            if mi.get("stored_relpath") and (mi.get("size_bytes") or 0) > 16:
                stored_media = mi
                break
        if stored_media:
            break
    assert stored_media is not None

    media_url = f"{live_server.url}/media/{stored_media['stored_relpath']}"
    full_st, full_hdrs, full_bytes = _http_request(media_url)
    assert full_st == 200
    assert full_hdrs.get("accept-ranges") == "bytes"
    assert len(full_bytes) == stored_media["size_bytes"]

    # Range: bytes=0-15 -> 206 Partial Content
    p_st, p_hdrs, p_bytes = _http_request(media_url, headers={"Range": "bytes=0-15"})
    assert p_st == 206
    assert p_hdrs.get("content-range") == f"bytes 0-15/{len(full_bytes)}"
    assert p_bytes == full_bytes[:16]

    # Суффиксный Range: bytes=-10 -> 206 Partial Content
    s_st, s_hdrs, s_bytes = _http_request(media_url, headers={"Range": "bytes=-10"})
    assert s_st == 206
    assert s_bytes == full_bytes[-10:]

    # Неудовлетворимый Range -> 416
    bad_r_st, _, _ = _http_request(media_url, headers={"Range": "bytes=9999999-"})
    assert bad_r_st == 416

    # Path traversal на /media/ -> 403
    trav_st, _, _ = _http_request(f"{live_server.url}/media/..%2Farchive.db")
    assert trav_st == 403


def test_parse_range_header_unit() -> None:
    assert parse_range_header("bytes=0-9", 100) == (0, 9)
    assert parse_range_header("bytes=50-", 100) == (50, 99)
    assert parse_range_header("bytes=-10", 100) == (90, 99)
    assert parse_range_header("bytes=95-500", 100) == (95, 99)
    assert parse_range_header("bytes=100-110", 100) is None
    assert parse_range_header("bytes=20-10", 100) is None


# ---------------------------------------------------------------------------
# Склейка чатов (suggestions, POST /api/merge, единая лента, DELETE /api/merge)
# ---------------------------------------------------------------------------


def test_merge_suggestions_merge_and_unmerge(live_server: ChatBKServer, tmp_path: Path) -> None:
    # Импортируем Telegram single_chat_export ("Алексей Смирнов")
    st, r = _http_json(f"{live_server.url}/api/import/path", method="POST", payload={"path": str(TG_SINGLE)})
    assert st == 200
    assert _poll_import_job(live_server.url, r["job_id"])["error"] is None

    # Создаём парный WhatsApp чат с тем же контактом "Алексей Смирнов" (разные имена отправителя)
    wa_dir = tmp_path / "wa_alexey"
    wa_dir.mkdir()
    wa_txt = wa_dir / "Чат WhatsApp с Алексей Смирнов.txt"
    wa_txt.write_text(
        "01.05.2024, 15:35 - Алексей (WA): Привет в WhatsApp, переходим в Telegram!\n"
        "01.05.2024, 15:37 - Я: Окей, пишу туда тоже!\n",
        encoding="utf-8",
    )
    st2, r2 = _http_json(f"{live_server.url}/api/import/path", method="POST", payload={"path": str(wa_dir)})
    assert st2 == 200
    assert _poll_import_job(live_server.url, r2["job_id"])["error"] is None

    # Проверяем авто-предложения склейки
    st_sug, sug_data = _http_json(f"{live_server.url}/api/merge/suggestions")
    assert st_sug == 200
    assert len(sug_data["suggestions"]) >= 1
    sug = sug_data["suggestions"][0]
    assert len(sug["chat_ids"]) == 2

    # Объединяем с маппингом авторов
    st_m, merge_res = _http_json(
        f"{live_server.url}/api/merge",
        method="POST",
        payload={
            "chat_ids": sug["chat_ids"],
            "title": "Алексей (WA + TG)",
            "author_mapping": [
                {"source": "whatsapp", "original_author": "Алексей (WA)", "canonical_author": "Алексей Смирнов"},
                {"source": "whatsapp", "original_author": "Я", "canonical_author": "Дава"},
            ],
        },
    )
    assert st_m == 200
    group_id = merge_res["group_id"]
    target_id = merge_res["target_id"]
    assert target_id == f"g:{group_id}"

    # Единая хронологическая лента содержит оба источника и канонические имена
    st_msgs, unified = _http_json(f"{live_server.url}/api/chats/{target_id}/messages?offset=0&limit=100")
    assert st_msgs == 200
    sources_present = {m["source"] for m in unified["messages"]}
    assert sources_present == {"whatsapp", "telegram"}
    wa_msgs = [m for m in unified["messages"] if m["source"] == "whatsapp"]
    assert {m["author"] for m in wa_msgs} == {"Алексей Смирнов", "Дава"}
    # Хронологическая сортировка соблюдена
    ts_list = [m["timestamp_utc"] for m in unified["messages"]]
    assert ts_list == sorted(ts_list)

    # Разъединяем группу
    st_del, del_res = _http_json(f"{live_server.url}/api/merge/{group_id}", method="DELETE")
    assert st_del == 200
    assert del_res["ok"] is True

    _, after_chats = _http_json(f"{live_server.url}/api/chats")
    assert all(c["kind"] == "chat" for c in after_chats["chats"])
    assert len(after_chats["chats"]) == 2


# ---------------------------------------------------------------------------
# Новые эндпоинты «Фарфор и Графит»: /api/home, /api/media-gallery, /api/favorites,
# /api/chats/<id>/timeline, /api/chats/all/stats
# ---------------------------------------------------------------------------


def test_porcelain_graphite_api_endpoints(live_server: ChatBKServer, tmp_path: Path) -> None:
    # Импортируем Telegram single_chat_export и WhatsApp Android RU
    for p in (TG_SINGLE, WA_ANDROID_RU):
        st, r = _http_json(f"{live_server.url}/api/import/path", method="POST", payload={"path": str(p)})
        assert st == 200
        assert _poll_import_job(live_server.url, r["job_id"])["error"] is None

    # Добавляем старый WhatsApp-чат (2023 год -> >60 дней назад) для проверки stale_whatsapp
    old_wa_dir = tmp_path / "wa_stale"
    old_wa_dir.mkdir()
    (old_wa_dir / "Чат WhatsApp с Дачный архив.txt").write_text(
        "12.06.2023, 10:15 - Мама: Собрали первую клубнику на даче!\n"
        "12.06.2023, 10:20 - Дава: Отлично, приеду в субботу!\n",
        encoding="utf-8",
    )
    st_old, r_old = _http_json(
        f"{live_server.url}/api/import/path",
        method="POST",
        payload={"path": str(old_wa_dir)},
    )
    assert st_old == 200
    assert _poll_import_job(live_server.url, r_old["job_id"])["error"] is None

    # Парный WhatsApp чат Алексея -> склеиваем с Telegram, чтобы проверить разрешение target_id="g:<id>"
    wa_pair = tmp_path / "wa_alexey_pair"
    wa_pair.mkdir()
    (wa_pair / "Чат WhatsApp с Алексей Смирнов.txt").write_text(
        "01.05.2024, 15:35 - Алексей (WA): Привет в WhatsApp!\n"
        "01.05.2024, 15:37 - Я: Привет, сохраняем этот момент!\n",
        encoding="utf-8",
    )
    st_pair, r_pair = _http_json(
        f"{live_server.url}/api/import/path",
        method="POST",
        payload={"path": str(wa_pair)},
    )
    assert st_pair == 200
    assert _poll_import_job(live_server.url, r_pair["job_id"])["error"] is None

    _, sug_data = _http_json(f"{live_server.url}/api/merge/suggestions")
    assert len(sug_data["suggestions"]) >= 1
    st_merge, merge_res = _http_json(
        f"{live_server.url}/api/merge",
        method="POST",
        payload={
            "chat_ids": sug_data["suggestions"][0]["chat_ids"],
            "title": "Алексей Смирнов",
            "author_mapping": [
                {"source": "whatsapp", "original_author": "Алексей (WA)", "canonical_author": "Алексей Смирнов"},
                {"source": "whatsapp", "original_author": "Я", "canonical_author": "Дава"},
            ],
        },
    )
    assert st_merge == 200
    merged_tid = merge_res["target_id"]
    assert merged_tid.startswith("g:")

    # 1. GET /api/home
    st_home, home = _http_json(f"{live_server.url}/api/home")
    assert st_home == 200
    assert isinstance(home["today_label"], str) and len(home["today_label"]) > 4
    assert isinstance(home["memories"], list) and len(home["memories"]) >= 1
    mem0 = home["memories"][0]
    for key in ("msg_id", "target_id", "chat_title", "source", "date_label", "ago_label", "is_favorite"):
        assert key in mem0
    assert isinstance(home["other_years"], list)
    assert isinstance(home["stale_whatsapp"], list) and len(home["stale_whatsapp"]) >= 1
    assert any("Дачный архив" in s["title"] and s["days_ago"] > 60 for s in home["stale_whatsapp"])
    assert isinstance(home["recent_chats"], list) and 1 <= len(home["recent_chats"]) <= 4
    summary = home["summary"]
    assert summary["messages_count"] >= 25
    assert summary["media_count"] >= 5
    assert summary["favorites_count"] == 0
    assert summary["disk_bytes"] > 0
    assert "Архив Чат БК" in summary["data_dir"]

    # 2. GET /api/media-gallery (общая, по типу, по чату + доступность URL)
    st_mg, mg_all = _http_json(f"{live_server.url}/api/media-gallery?kind=all&limit=50")
    assert st_mg == 200
    assert mg_all["total"] >= 5
    for k in ("all", "photo", "video", "voice", "round_video", "document"):
        assert k in mg_all["counts"]
    assert mg_all["counts"]["all"] == mg_all["total"]
    assert len(mg_all["items"]) >= 1
    first_media = mg_all["items"][0]
    assert first_media["url"].startswith("/media/")
    media_st, _, media_bytes = _http_request(f"{live_server.url}{first_media['url']}")
    assert media_st == 200 and len(media_bytes) > 0

    st_ph, mg_photos = _http_json(
        f"{live_server.url}/api/media-gallery?target_id={urllib.parse.quote(merged_tid)}&kind=photo"
    )
    assert st_ph == 200
    assert mg_photos["total"] >= 1
    assert all(it["kind"] == "photo" and it["target_id"] == merged_tid for it in mg_photos["items"])

    # 3. /api/favorites (add / list / note / is_favorite in get_messages / delete / error handling)
    st_fav0, fav0 = _http_json(f"{live_server.url}/api/favorites")
    assert st_fav0 == 200
    assert fav0["total"] == 0 and fav0["items"] == []

    st_404, _ = _http_json(f"{live_server.url}/api/favorites/99999999", method="POST", payload={})
    assert st_404 == 404
    st_400, _ = _http_json(f"{live_server.url}/api/favorites/not-a-number", method="POST", payload={})
    assert st_400 == 400

    _, merged_page = _http_json(f"{live_server.url}/api/chats/{merged_tid}/messages?offset=0&limit=50")
    target_msg = next(m for m in merged_page["messages"] if m["source"] == "whatsapp")
    target_mid = target_msg["id"]
    assert target_msg["is_favorite"] is False

    st_add, add_res = _http_json(
        f"{live_server.url}/api/favorites/{target_mid}",
        method="POST",
        payload={"note": "Золотой момент"},
    )
    assert st_add == 200
    assert add_res == {"ok": True, "msg_id": target_mid, "is_favorite": True}

    st_fav1, fav1 = _http_json(f"{live_server.url}/api/favorites")
    assert st_fav1 == 200
    assert fav1["total"] == 1
    fav_item = fav1["items"][0]
    assert fav_item["msg_id"] == target_mid
    assert fav_item["target_id"] == merged_tid
    assert fav_item["note"] == "Золотой момент"
    assert fav_item["author"] in ("Алексей Смирнов", "Дава")

    _, around_fav = _http_json(
        f"{live_server.url}/api/chats/{merged_tid}/messages?around={target_mid}&limit=10"
    )
    matched = next(m for m in around_fav["messages"] if m["id"] == target_mid)
    assert matched["is_favorite"] is True

    _, home_after_fav = _http_json(f"{live_server.url}/api/home")
    assert home_after_fav["summary"]["favorites_count"] == 1

    st_del, del_res = _http_json(f"{live_server.url}/api/favorites/{target_mid}", method="DELETE")
    assert st_del == 200
    assert del_res == {"ok": True, "msg_id": target_mid, "is_favorite": False}

    st_fav2, fav2 = _http_json(f"{live_server.url}/api/favorites")
    assert st_fav2 == 200 and fav2["total"] == 0

    _, around_unfav = _http_json(
        f"{live_server.url}/api/chats/{merged_tid}/messages?around={target_mid}&limit=10"
    )
    assert next(m for m in around_unfav["messages"] if m["id"] == target_mid)["is_favorite"] is False

    # 4. GET /api/chats/<id>/timeline
    st_tl, tl = _http_json(f"{live_server.url}/api/chats/{merged_tid}/timeline")
    assert st_tl == 200
    assert tl["target_id"] == merged_tid
    assert len(tl["years"]) >= 1
    first_month = tl["years"][0]["months"][0]
    assert first_month["count"] >= 1
    first_mid = first_month["first_msg_id"]
    st_jmp, jmp = _http_json(f"{live_server.url}/api/chats/{merged_tid}/messages?around={first_mid}&limit=10")
    assert st_jmp == 200
    assert jmp["highlight_index"] is not None
    assert jmp["messages"][jmp["highlight_index"]]["id"] == first_mid

    st_tl_404, _ = _http_json(f"{live_server.url}/api/chats/c:999999/timeline")
    assert st_tl_404 == 404

    # 5. GET /api/chats/all/stats и /api/chats/<merged_tid>/stats
    st_all_stats, all_stats = _http_json(f"{live_server.url}/api/chats/all/stats")
    assert st_all_stats == 200
    assert all_stats["total_messages"] == summary["messages_count"]
    assert len(all_stats["by_author"]) >= 2
    assert len(all_stats["by_day"]) >= 2
    assert len(all_stats["by_hour"]) == 24
    assert len(all_stats["by_weekday"]) == 7

    st_m_stats, m_stats = _http_json(f"{live_server.url}/api/chats/{merged_tid}/stats")
    assert st_m_stats == 200
    assert m_stats["total_messages"] >= 20
    assert m_stats["total_messages"] < all_stats["total_messages"]


# ---------------------------------------------------------------------------
# CLI entrypoint smoke tests
# ---------------------------------------------------------------------------


def test_cli_arg_parser_and_data_dir_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    parser = build_arg_parser()
    args = parser.parse_args(["--port", "0", "--no-browser", "--data-dir", str(tmp_path / "данные")])
    assert args.port == 0
    assert args.no_browser is True
    assert args.data_dir == tmp_path / "данные"

    monkeypatch.setenv("CHATBK_DATA_DIR", str(tmp_path / "ЧатБК_Папка"))
    assert default_data_dir() == tmp_path / "ЧатБК_Папка"


# ---------------------------------------------------------------------------
# Браузерный E2E тест в headless Chromium (Playwright)
# ---------------------------------------------------------------------------


def test_playwright_live_ui_and_zero_external_network(live_server: ChatBKServer, tmp_path: Path) -> None:
    playwright_sync = pytest.importorskip("playwright.sync_api")

    # Загружаем WhatsApp и Telegram чаты + склеиваем парный чат для богатого UI
    for p in (TG_SINGLE, WA_ANDROID_RU, TG_FULL):
        st, r = _http_json(f"{live_server.url}/api/import/path", method="POST", payload={"path": str(p)})
        assert st == 200
        assert _poll_import_job(live_server.url, r["job_id"])["error"] is None

    # Добавим парный WhatsApp-чат с Алексеем и склеим с Telegram-чатом Алексея
    wa_pair = tmp_path / "wa_pair"
    wa_pair.mkdir()
    (wa_pair / "Чат WhatsApp с Алексей Смирнов.txt").write_text(
        "01.05.2024, 12:41 - Алексей: Привет из WhatsApp! Давай продолжим в Telegram\n"
        "01.05.2024, 12:50 - Дава: Отличная идея, там удобнее кидать фотки и опросы!\n",
        encoding="utf-8",
    )
    st_p, r_p = _http_json(f"{live_server.url}/api/import/path", method="POST", payload={"path": str(wa_pair)})
    assert st_p == 200
    assert _poll_import_job(live_server.url, r_p["job_id"])["error"] is None

    _, sug_data = _http_json(f"{live_server.url}/api/merge/suggestions")
    if sug_data["suggestions"]:
        s0 = sug_data["suggestions"][0]
        _http_json(
            f"{live_server.url}/api/merge",
            method="POST",
            payload={"chat_ids": s0["chat_ids"], "title": "Алексей Смирнов"},
        )

    external_requests: list[str] = []
    console_errors: list[str] = []
    page_errors: list[str] = []

    with playwright_sync.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()

        def _on_request(req: Any) -> None:
            url = str(req.url)
            if url.startswith(("data:", "blob:")):
                return
            host = urllib.parse.urlsplit(url).hostname
            if host not in ("127.0.0.1", "localhost"):
                external_requests.append(url)

        page.on("request", _on_request)
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.goto(live_server.url, wait_until="networkidle")
        page.wait_for_selector('[data-nav="home"]', timeout=10000)

        # Проверяем русский интерфейс «Фарфор и Графит» и светлый фон по умолчанию
        sidebar_text = page.locator("aside").first.inner_text()
        assert "Чат БК" in sidebar_text
        assert "Только на этом компьютере" in sidebar_text
        assert page.locator("html").get_attribute("data-theme") == "light"
        bg_light = page.evaluate("() => getComputedStyle(document.body).backgroundColor")
        assert bg_light == "rgb(247, 247, 245)"

        # 1. Главная («В этот день»)
        page.wait_for_selector("h1:has-text('В этот день')", timeout=10000)
        assert "Продолжить чтение" in page.locator("main").inner_text()

        # 2. Переписки + DateJump + закладка (Избранное)
        page.click('[data-nav="archive"]')
        page.wait_for_selector('[data-chat-id]', timeout=10000)
        page.wait_for_selector("main h1", timeout=10000)
        alex_item = page.locator('[data-chat-id]', has_text="Алексей Смирнов").first
        if "Алексей Смирнов" not in page.locator("main h1").inner_text():
            with page.expect_response(
                lambda r: "/api/chats/" in r.url and "/messages" in r.url and r.status == 200,
                timeout=10000,
            ):
                alex_item.click()
        page.wait_for_selector("main h1:has-text('Алексей Смирнов')", timeout=10000)
        page.wait_for_function("() => document.querySelectorAll('[data-msg-id]').length >= 3", timeout=10000)
        assert page.locator('[data-msg-id]').count() >= 3

        # Сохраняем скриншот живого окна мессенджера (1280x800)
        screenshot_env = os.environ.get("CHATBK_UI_SCREENSHOT")
        screenshot_path = Path(screenshot_env) if screenshot_env else (tmp_path / "ui_messenger.png")
        screenshot_path.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(screenshot_path), full_page=False)
        assert screenshot_path.is_file() and screenshot_path.stat().st_size > 10_000

        # Проверяем DateJump popover -> переход по месяцу
        page.click('[data-testid="btn-date-jump"]')
        page.wait_for_selector('[data-testid="date-jump-popover"]', timeout=10000)
        month_btn = page.locator('[data-testid="date-jump-popover"] button:not([disabled])').filter(
            has_text=re.compile(r"^(Янв|Фев|Мар|Апр|Май|Июн|Июл|Авг|Сен|Окт|Ноя|Дек)")
        ).first
        month_btn.click()
        page.wait_for_selector('[data-testid="date-jump-popover"]', state="detached", timeout=5000)
        page.wait_for_selector('[data-msg-id]', timeout=10000)

        # Добавляем сообщение в избранное через кнопку закладки
        first_fav_btn = page.locator('[data-testid^="fav-btn-"]').first
        first_fav_btn.click(force=True)
        page.wait_for_selector('[aria-label="Убрать из избранного"]', timeout=10000)

        # 3. Избранное -> сохранённое сообщение присутствует, переход обратно в переписку работает
        page.click('[data-nav="favorites"]')
        page.wait_for_selector("h1:has-text('Все закладки')", timeout=10000)
        page.locator("button:has-text('Открыть в переписке')").first.click()
        page.wait_for_selector('[data-testid="timeline-viewport"]', timeout=10000)

        # 4. Фото и видео
        page.click('[data-nav="media"]')
        page.wait_for_selector("h1:has-text('Фото и видео')", timeout=10000)
        page.wait_for_selector('img[src^="/media/"]', timeout=10000)

        # 5. Поиск с ё/е и подсветкой <mark> + переход к сообщению
        page.click('[data-nav="search"]')
        page.wait_for_selector('[data-testid="search-query-input"]', timeout=10000)
        page.fill('[data-testid="search-query-input"]', "все хорошо")
        page.wait_for_selector("main mark", timeout=10000)
        assert page.locator("main mark").count() >= 1
        page.locator("main ul button").first.click()
        page.wait_for_selector(".msg-jump-highlight", timeout=10000)

        # 6. Статистика («Весь архив» + конкретный чат)
        page.click('[data-nav="stats"]')
        page.wait_for_selector('[data-testid="stats-chat-select"]', timeout=10000)
        page.wait_for_selector("h2:has-text('Кто пишет')", timeout=10000)
        assert page.locator('[data-testid="stats-chat-select"]').input_value() == "all"
        chat_option_val = page.evaluate(
            """() => {
                const sel = document.querySelector('[data-testid="stats-chat-select"]');
                return sel && sel.options.length > 1 ? sel.options[1].value : 'all';
            }"""
        )
        page.select_option('[data-testid="stats-chat-select"]', chat_option_val)
        page.wait_for_selector("h2:has-text('Время суток')", timeout=10000)

        # 7. Импорт (включая вкладку «Как выгрузить чат» и «История импортов»)
        page.click('[data-nav="import"]')
        page.wait_for_selector("h1:has-text('Импорт переписки')", timeout=10000)
        page.locator('button[role="tab"]:has-text("Как выгрузить чат")').click()
        page.wait_for_selector("h3:has-text('Telegram Desktop')", timeout=5000)
        page.locator('button[role="tab"]:has-text("История импортов")').click()
        page.wait_for_selector("table tbody tr", timeout=5000)

        # 8. Объединить
        page.click('[data-nav="merge"]')
        page.wait_for_selector("h1:has-text('Объединить переписки')", timeout=10000)
        assert "Алексей Смирнов" in page.locator("main").inner_text()

        # 9. Экспорт
        page.click('[data-nav="export"]')
        page.wait_for_selector("h1:has-text('Экспорт')", timeout=10000)
        assert "Портативный архив" in page.locator("main").inner_text()

        # 10. С телефона (QR)
        page.click('[data-nav="phone"]')
        page.wait_for_selector('[data-testid="btn-phone-toggle"]', timeout=10000)

        # Переключаем тему на тёмную («Графит») и обратно («Фарфор»)
        page.click('[data-testid="theme-toggle"]')
        assert page.locator("html").get_attribute("data-theme") == "dark"
        bg_dark = page.evaluate("() => getComputedStyle(document.body).backgroundColor")
        assert bg_dark == "rgb(21, 21, 23)"
        page.click('[data-testid="theme-toggle"]')
        assert page.locator("html").get_attribute("data-theme") == "light"

        browser.close()

    assert external_requests == [], f"Обнаружены внешние сетевые запросы: {external_requests}"
    assert page_errors == [], f"Ошибки JS на странице: {page_errors}"
    assert console_errors == [], f"Ошибки в консоли браузера: {console_errors}"


# ---------------------------------------------------------------------------
# Интеграционные и браузерные тесты Wi-Fi Phone QR Transfer
# ---------------------------------------------------------------------------


def test_phone_transfer_api_end_to_end_import_and_stop(live_server: ChatBKServer) -> None:
    # 1. Изначально приём с телефона выключен
    st0, status0 = _http_json(f"{live_server.url}/api/phone/status")
    assert st0 == 200
    assert status0["active"] is False
    assert status0["url"] is None
    assert status0["qr_svg"] is None
    assert isinstance(status0["interfaces"], list)
    assert isinstance(status0["uploads"], list)

    # 2. Включаем приём -> получаем валидный URL и QR SVG
    st1, started = _http_json(
        f"{live_server.url}/api/phone/start",
        method="POST",
        payload={"ttl_seconds": 300},
    )
    assert st1 == 200
    assert started["active"] is True
    assert isinstance(started["qr_svg"], str) and started["qr_svg"].lstrip().startswith("<svg")
    assert started["ip"]
    assert isinstance(started["port"], int) and started["port"] > 0
    assert started["url"]
    parsed_url = urllib.parse.urlsplit(started["url"])
    assert parsed_url.scheme == "http"
    assert parsed_url.hostname == started["ip"]
    assert parsed_url.port == started["port"]
    assert re.fullmatch(r"/phone/[A-Za-z0-9_-]{8,}", parsed_url.path)

    # 3. Выбор IP: невалидный IP -> 400, валидный IP -> 200 и обновлённый URL/QR
    bad_st, _ = _http_json(
        f"{live_server.url}/api/phone/select-ip",
        method="POST",
        payload={"ip": "not-an-ip"},
    )
    assert bad_st == 400

    sel_st, selected = _http_json(
        f"{live_server.url}/api/phone/select-ip",
        method="POST",
        payload={"ip": "127.0.0.1"},
    )
    assert sel_st == 200
    assert selected["active"] is True
    assert selected["ip"] == "127.0.0.1"
    assert selected["url"].startswith(f"http://127.0.0.1:{selected['port']}/phone/")
    assert isinstance(selected["qr_svg"], str) and selected["qr_svg"].lstrip().startswith("<svg")

    # 4. Загружаем реальный WhatsApp .zip фикстуры через временный телефонный сервер (/init -> /chunk -> /finish)
    phone_base = f"http://127.0.0.1:{selected['port']}{parsed_url.path}"
    zip_bytes = WA_IOS_ZIP.read_bytes()
    chunk_split = max(1, len(zip_bytes) // 2)
    chunks = [zip_bytes[:chunk_split], zip_bytes[chunk_split:]]

    init_st, init_data = _http_json(
        f"{phone_base}/init",
        method="POST",
        payload={
            "filename": WA_IOS_ZIP.name,
            "size": len(zip_bytes),
            "total_chunks": len(chunks),
        },
    )
    assert init_st == 200
    upload_id = init_data["upload_id"]
    assert upload_id

    for idx, chunk in enumerate(chunks):
        q = urllib.parse.urlencode({"upload_id": upload_id, "index": idx})
        ch_st, _, ch_raw = _http_request(
            f"{phone_base}/chunk?{q}",
            method="POST",
            data=chunk,
            headers={"Content-Type": "application/octet-stream", "Content-Length": str(len(chunk))},
        )
        assert ch_st == 200
        ch_json = json.loads(ch_raw.decode("utf-8"))
        assert ch_json.get("ok") is True

    fin_st, fin_data = _http_json(
        f"{phone_base}/finish",
        method="POST",
        payload={"upload_id": upload_id},
    )
    assert fin_st == 200
    assert fin_data.get("ok") is True

    # Ждём завершения импорта в /api/phone/status
    deadline = time.time() + 15.0
    upload_entry: dict[str, Any] | None = None
    while time.time() < deadline:
        st_poll, poll_data = _http_json(f"{live_server.url}/api/phone/status")
        assert st_poll == 200
        found = next((u for u in poll_data["uploads"] if u.get("upload_id") == upload_id), None)
        if found and found.get("done"):
            upload_entry = found
            break
        time.sleep(0.05)

    assert upload_entry is not None, "Импорт загрузки с телефона не завершился вовремя"
    assert upload_entry["error"] is None
    assert upload_entry["result"]["added"] > 0

    # Проверяем, что чат появился в основном десктопном API /api/chats
    chats_st, chats_data = _http_json(f"{live_server.url}/api/chats")
    assert chats_st == 200
    assert len(chats_data["chats"]) >= 1
    assert any(c["message_count"] > 0 and "whatsapp" in c["sources"] for c in chats_data["chats"])

    # 5. Останавливаем приём -> active=False и порт телефонного сервера закрыт
    phone_port = int(selected["port"])
    stop_st, stopped = _http_json(f"{live_server.url}/api/phone/stop", method="POST")
    assert stop_st == 200
    assert stopped["active"] is False

    # Порт временного сервера больше не принимает соединения
    with pytest.raises(OSError):
        with socket.create_connection(("127.0.0.1", phone_port), timeout=1.0):
            pass


def test_server_shutdown_stops_active_phone_transfer(tmp_path: Path) -> None:
    srv = create_server(data_dir=tmp_path / "shutdown_phone", host="127.0.0.1", port=0)
    srv.start_background()
    try:
        st, started = _http_json(f"{srv.url}/api/phone/start", method="POST", payload={})
        assert st == 200
        assert started["active"] is True
        phone_port = int(started["port"])
    finally:
        srv.shutdown()

    assert srv.phone_transfer.get_status()["active"] is False
    with pytest.raises(OSError):
        with socket.create_connection(("127.0.0.1", phone_port), timeout=1.0):
            pass


def test_playwright_phone_qr_modal_and_mobile_page(live_server: ChatBKServer, tmp_path: Path) -> None:
    playwright_sync = pytest.importorskip("playwright.sync_api")

    # Предзагрузим один чат, чтобы фон за модалкой выглядел как живое рабочее окно
    st_imp, r_imp = _http_json(
        f"{live_server.url}/api/import/path",
        method="POST",
        payload={"path": str(WA_ANDROID_RU)},
    )
    assert st_imp == 200
    assert _poll_import_job(live_server.url, r_imp["job_id"])["error"] is None

    external_requests: list[str] = []
    console_errors: list[str] = []
    page_errors: list[str] = []

    def _attach_guards(pg: Any) -> None:
        def _on_request(req: Any) -> None:
            url = str(req.url)
            if url.startswith(("data:", "blob:")):
                return
            host = urllib.parse.urlsplit(url).hostname
            if host not in ("127.0.0.1", "localhost"):
                external_requests.append(url)

        pg.on("request", _on_request)
        pg.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
        pg.on("pageerror", lambda err: page_errors.append(str(err)))

    with playwright_sync.sync_playwright() as p:
        browser = p.chromium.launch(headless=True)

        # 1. Десктопное окно: открываем раздел «С телефона» и включаем приём
        desktop_ctx = browser.new_context(viewport={"width": 1280, "height": 800})
        page = desktop_ctx.new_page()
        _attach_guards(page)

        page.goto(live_server.url, wait_until="networkidle")
        page.wait_for_selector('[data-nav="phone"]', timeout=10000)

        page.click('[data-nav="phone"]')
        page.wait_for_selector('[data-testid="btn-phone-toggle"]', timeout=10000)
        page.click('[data-testid="btn-phone-toggle"]')
        page.wait_for_selector('[data-testid="phone-qr-box"] svg', timeout=10000)

        phone_url = page.locator('[data-testid="phone-url-input"]').input_value()
        assert "/phone/" in phone_url
        assert "Приём включён" in page.locator('[data-testid="phone-live-status"]').inner_text()
        assert page.locator('select[aria-label="Выбор сетевого интерфейса"] option').count() >= 1
        page.wait_for_timeout(250)

        # Скриншот десктопного экрана QR-приёма
        qr_shot_env = os.environ.get("CHATBK_PHONE_QR_SCREENSHOT")
        qr_shot_path = Path(qr_shot_env) if qr_shot_env else (tmp_path / "ui_phone_qr_modal.png")
        qr_shot_path.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(qr_shot_path), full_page=False)
        assert qr_shot_path.is_file() and qr_shot_path.stat().st_size > 10_000

        # Проверяем, что карточка QR остаётся белой в тёмной теме
        page.click('[data-testid="theme-toggle"]')
        assert page.locator("html").get_attribute("data-theme") == "dark"
        qr_bg = page.evaluate(
            "() => getComputedStyle(document.querySelector('[data-testid=\"phone-qr-box\"]')).backgroundColor"
        )
        assert qr_bg == "rgb(255, 255, 255)"
        page.click('[data-testid="theme-toggle"]')
        assert page.locator("html").get_attribute("data-theme") == "light"

        # Проверяем живое отображение входящей загрузки и автообновление списка чатов в UI
        parsed = urllib.parse.urlsplit(phone_url)
        mobile_local_url = f"http://127.0.0.1:{parsed.port}{parsed.path}"
        zip_bytes = WA_IOS_ZIP.read_bytes()
        st_in, init_d = _http_json(
            f"{mobile_local_url}/init",
            method="POST",
            payload={"filename": WA_IOS_ZIP.name, "size": len(zip_bytes), "total_chunks": 1},
        )
        assert st_in == 200
        q_ch = urllib.parse.urlencode({"upload_id": init_d["upload_id"], "index": 0})
        st_ch, _, _ = _http_request(
            f"{mobile_local_url}/chunk?{q_ch}",
            method="POST",
            data=zip_bytes,
            headers={"Content-Type": "application/octet-stream", "Content-Length": str(len(zip_bytes))},
        )
        assert st_ch == 200
        st_fi, _ = _http_json(
            f"{mobile_local_url}/finish",
            method="POST",
            payload={"upload_id": init_d["upload_id"]},
        )
        assert st_fi == 200

        page.wait_for_selector(f'main li:has-text("{WA_IOS_ZIP.name}")', timeout=10000)

        # Переключаемся на «Переписки» -> в боковой панели остаётся живой таймер на пункте «С телефона»,
        # а новый чат «Даша» появился в списке переписок!
        page.click('[data-nav="archive"]')
        page.wait_for_selector('[data-chat-id]', timeout=10000)
        assert page.locator('[data-chat-id]').count() >= 2
        assert re.search(r"\d{2}:\d{2}", page.locator('[data-nav="phone"]').inner_text())

        # 2. Мобильная страница загрузки на вьюпорте 390x844 (Фарфор и Графит)
        mobile_ctx = browser.new_context(
            viewport={"width": 390, "height": 844},
            is_mobile=True,
            has_touch=True,
            color_scheme="light",
        )
        mobile_page = mobile_ctx.new_page()
        _attach_guards(mobile_page)

        mobile_page.goto(mobile_local_url, wait_until="networkidle")
        mobile_page.wait_for_selector("input[type='file']", state="attached", timeout=10000)
        assert "Чат БК" in mobile_page.content()
        mob_bg = mobile_page.evaluate("() => getComputedStyle(document.body).backgroundColor")
        assert mob_bg == "rgb(247, 247, 245)"
        # Проверяем сворачиваемую подсказку и переключение темы
        mobile_page.locator("details.guide-card > summary").click()
        assert mobile_page.locator("details.guide-card").get_attribute("open") is not None

        mob_shot_env = os.environ.get("CHATBK_PHONE_MOBILE_SCREENSHOT")
        mob_shot_path = Path(mob_shot_env) if mob_shot_env else (tmp_path / "phone_upload_mobile.png")
        mob_shot_path.parent.mkdir(parents=True, exist_ok=True)
        mobile_page.screenshot(path=str(mob_shot_path), full_page=False)
        assert mob_shot_path.is_file() and mob_shot_path.stat().st_size > 5_000

        mobile_page.click("#themeToggle")
        assert mobile_page.evaluate("() => getComputedStyle(document.body).backgroundColor") == "rgb(21, 21, 23)"
        mobile_ctx.close()

        # 3. Останавливаем приём через кнопку «Выключить приём» на экране «С телефона»
        page.click('[data-nav="phone"]')
        page.wait_for_selector('[data-testid="btn-phone-toggle"]', timeout=10000)
        page.click('[data-testid="btn-phone-toggle"]')
        page.wait_for_selector('[data-testid="phone-live-status"]', state="detached", timeout=10000)
        st_after, data_after = _http_json(f"{live_server.url}/api/phone/status")
        assert st_after == 200
        assert data_after["active"] is False

        desktop_ctx.close()
        browser.close()

    assert external_requests == [], f"Обнаружены внешние сетевые запросы: {external_requests}"
    assert page_errors == [], f"Ошибки JS на странице: {page_errors}"
    assert console_errors == [], f"Ошибки в консоли браузера: {console_errors}"
