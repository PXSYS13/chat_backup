"""End-to-end HTTP integration tests for ChatBK Web API v2 (platforms, preview, collections, connectors, vault, webhooks)."""

from __future__ import annotations

import json
from pathlib import Path
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

import pytest

from chatbk.web.server import ChatBKServer


def _http_req(
    base_url: str,
    method: str,
    path: str,
    *,
    json_body: Any = None,
    raw_body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    url = f"{base_url}{path}"
    req_headers = dict(headers or {})
    data = raw_body
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return (
                int(resp.status),
                {k.lower(): v for k, v in resp.headers.items()},
                resp.read(),
            )
    except urllib.error.HTTPError as exc:
        return (
            int(exc.code),
            {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])},
            exc.read(),
        )


def _http_json(
    base_url: str,
    method: str,
    path: str,
    *,
    json_body: Any = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    status, _hdrs, body = _http_req(base_url, method, path, json_body=json_body, headers=headers)
    return status, json.loads(body.decode("utf-8"))


def _build_multipart(file_field: str, filename: str, content: bytes, extra_fields: dict[str, str] | None = None) -> tuple[str, bytes]:
    boundary = f"----ChatBKTest{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for k, v in (extra_fields or {}).items():
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
            f"{v}\r\n".encode("utf-8")
        )
    chunks.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
        + content
        + b"\r\n"
    )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


def _wait_import_job(base_url: str, job_id: str, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        st, data = _http_json(base_url, "GET", f"/api/import/status/{job_id}")
        assert st == 200
        if data.get("done"):
            return data
        time.sleep(0.05)
    raise AssertionError(f"Import job {job_id} did not finish within {timeout}s")


# ---------------------------------------------------------------------------
# 1. Platforms, Import Preview, Mapped CSV, Multi-platform filters & Heatmap
# ---------------------------------------------------------------------------


def test_api_platforms_preview_mapped_csv_filters_and_timeline(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    srv = ChatBKServer(data_dir=data_dir, port=0)
    url = srv.start_background()
    try:
        # Status keeps offline=True and exposes sync + platforms_count + secret_backend
        st, status_doc = _http_json(url, "GET", "/api/status")
        assert st == 200
        assert status_doc["offline"] is True
        assert status_doc["platforms_count"] >= 12
        assert "sync" in status_doc
        assert status_doc["secret_backend"] in ("dpapi", "fernet", "local-key")

        # Built-in platforms list + create & delete custom platform
        st, plats = _http_json(url, "GET", "/api/platforms")
        assert st == 200
        assert len(plats["platforms"]) == 12

        st, created_p = _http_json(
            url,
            "POST",
            "/api/platforms",
            json_body={
                "display_name": "КорпЧат",
                "short_label": "WRK",
                "color_light": "#336699",
                "color_dark": "#88bbee",
                "category": "work",
            },
        )
        assert st == 200
        assert created_p["ok"] is True
        custom_slug = created_p["platform"]["slug"]
        assert custom_slug.startswith("custom:")

        # Create sample CSV + JSON files for preview & mapped import
        csv_file = tmp_path / "corp_chat.csv"
        csv_file.write_text(
            "when,who,body,room\n"
            '2024-06-10 09:00:00,Аня,Созвон по проекту в парке,Проект Альфа\n'
            '2024-06-10 18:30:00,Борис,"Принял, встретимся в парке!",Проект Альфа\n',
            encoding="utf-8",
        )
        json_file = tmp_path / "sample.json"
        json_file.write_text(
            json.dumps(
                [
                    {"date": "2024-06-11T10:00:00Z", "sender": "Олег", "msg": "Привет из JSON"},
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        # Preview via JSON {path} for both CSV and JSON
        st, prev_csv = _http_json(url, "POST", "/api/import/preview", json_body={"path": str(csv_file)})
        assert st == 200
        assert prev_csv["format"] == "csv"
        assert prev_csv["columns"] == ["when", "who", "body", "room"]
        assert len(prev_csv["sample_rows"]) == 2

        st, prev_json = _http_json(url, "POST", "/api/import/preview", json_body={"path": str(json_file)})
        assert st == 200
        assert prev_json["format"] == "json"
        assert "sender" in prev_json["columns"]

        # Preview via multipart file upload
        ct, mp_body = _build_multipart("file", "upload.csv", csv_file.read_bytes())
        st, _h, raw_prev = _http_req(
            url, "POST", "/api/import/preview", raw_body=mp_body, headers={"Content-Type": ct}
        )
        assert st == 200
        assert json.loads(raw_prev.decode("utf-8"))["format"] == "csv"

        # Mapped CSV import under our custom platform via POST /api/import/path
        st, job_doc = _http_json(
            url,
            "POST",
            "/api/import/path",
            json_body={
                "path": str(csv_file),
                "source_hint": "generic",
                "custom_source": custom_slug,
                "csv_mapping": {
                    "date": "when",
                    "author": "who",
                    "text": "body",
                    "chat": "room",
                    "source_slug": custom_slug,
                },
            },
        )
        assert st == 200
        done_job = _wait_import_job(url, job_doc["job_id"])
        assert done_job["error"] is None
        assert done_job["result"]["added"] == 2

        # Also import a WhatsApp chat with an attached photo to test cross-platform source filtering
        wa_dir = tmp_path / "wa_exp"
        wa_dir.mkdir()
        (wa_dir / "IMG-001.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 32)
        (wa_dir / "WhatsApp Chat with Мама.txt").write_text(
            "10.06.2024, 12:00 - Мама: IMG-001.jpg (файл прикреплён)\nФото из парка\n",
            encoding="utf-8",
        )
        st, job2 = _http_json(url, "POST", "/api/import/path", json_body={"path": str(wa_dir)})
        assert st == 200
        done2 = _wait_import_job(url, job2["job_id"])
        assert done2["error"] is None

        # Multi-platform ?source= filtering on /api/chats, /api/search, /api/media-gallery, /api/chats/all/stats
        st, chats_custom = _http_json(url, "GET", f"/api/chats?source={custom_slug}")
        assert st == 200
        assert len(chats_custom["chats"]) == 1
        custom_tid = chats_custom["chats"][0]["target_id"]
        assert chats_custom["chats"][0]["first_timestamp_utc"] is not None

        q_park = urllib.parse.quote("парк")
        st, search_wa = _http_json(url, "GET", f"/api/search?q={q_park}&source=whatsapp")
        assert st == 200
        assert search_wa["total"] == 1
        assert search_wa["items"][0]["source"] == "whatsapp"

        st, search_custom = _http_json(url, "GET", f"/api/search?q={q_park}&source={custom_slug}")
        assert st == 200
        assert search_custom["total"] == 2

        st, gallery_wa = _http_json(url, "GET", "/api/media-gallery?source=whatsapp")
        assert st == 200
        assert gallery_wa["total"] == 1
        st, gallery_custom = _http_json(url, "GET", f"/api/media-gallery?source={custom_slug}")
        assert st == 200
        assert gallery_custom["total"] == 0

        st, stats_all = _http_json(url, "GET", "/api/chats/all/stats")
        assert st == 200
        assert stats_all["total_messages"] == 3
        by_src = {e["source"]: e for e in stats_all["by_source"]}
        assert set(by_src.keys()) == {custom_slug, "whatsapp"}

        st, stats_wa = _http_json(url, "GET", "/api/chats/all/stats?source=whatsapp")
        assert st == 200
        assert stats_wa["total_messages"] == 1

        # Timeline day-level heatmap query ?year=2024
        st, tl = _http_json(url, "GET", f"/api/chats/{custom_tid}/timeline?year=2024")
        assert st == 200
        assert tl["year"] == 2024
        assert tl["year_list"] == [2024]
        assert len(tl["days"]) == 1
        assert tl["days"][0]["date"] == "2024-06-10"
        assert tl["days"][0]["count"] == 2

        # Delete custom platform
        st, del_p = _http_json(url, "DELETE", f"/api/platforms/{custom_slug}")
        assert st == 200
        assert del_p["ok"] is True
    finally:
        srv.shutdown()


# ---------------------------------------------------------------------------
# 2. Favorite collections CRUD + Favorites PDF book export
# ---------------------------------------------------------------------------


def test_api_favorite_collections_and_pdf_book_export(tmp_path: Path) -> None:
    srv = ChatBKServer(data_dir=tmp_path / "data", port=0)
    url = srv.start_background()
    try:
        wa_txt = tmp_path / "WhatsApp Chat with Бабушка.txt"
        wa_txt.write_text(
            "01.05.2024, 10:00 - Бабушка: Приезжай на дачу на выходные!\n"
            "01.05.2024, 10:05 - Я: Обязательно приеду!\n",
            encoding="utf-8",
        )
        st, j = _http_json(url, "POST", "/api/import/path", json_body={"path": str(wa_txt)})
        assert st == 200
        _wait_import_job(url, j["job_id"])

        _, chats_doc = _http_json(url, "GET", "/api/chats")
        tid = chats_doc["chats"][0]["target_id"]
        _, msgs_doc = _http_json(url, "GET", f"/api/chats/{tid}/messages")
        mid1 = msgs_doc["messages"][0]["id"]
        mid2 = msgs_doc["messages"][1]["id"]

        # Create collections
        st, c1 = _http_json(url, "POST", "/api/favorites/collections", json_body={"name": "Дача"})
        assert st == 200
        coll_id = c1["collection"]["id"]

        st, colls = _http_json(url, "GET", "/api/favorites/collections")
        assert st == 200
        assert len(colls["collections"]) == 1

        # Add favorites via both /api/favorites/<id> and /api/favorites
        st, f1 = _http_json(
            url, "POST", f"/api/favorites/{mid1}", json_body={"note": "Тёплые слова", "collection_id": coll_id}
        )
        assert st == 200
        assert f1["collection_id"] == coll_id

        st, f2 = _http_json(url, "POST", "/api/favorites", json_body={"msg_id": mid2, "note": "Ответ"})
        assert st == 200

        # Filter by collection_id
        st, fav_filtered = _http_json(url, "GET", f"/api/favorites?collection_id={coll_id}")
        assert st == 200
        assert fav_filtered["total"] == 1
        assert fav_filtered["items"][0]["collection_name"] == "Дача"

        # PATCH favorite to move mid2 into Дача
        st, patched = _http_json(
            url, "PATCH", f"/api/favorites/{mid2}", json_body={"collection_id": coll_id, "note": "Обновлено"}
        )
        assert st == 200
        assert patched["ok"] is True

        st, fav_filtered2 = _http_json(url, "GET", f"/api/favorites?collection_id={coll_id}")
        assert st == 200
        assert fav_filtered2["total"] == 2

        # Download Favorites PDF-book (full & per-collection)
        st, hdrs, pdf_bytes = _http_req(url, "GET", f"/api/export/favorites/pdf?collection_id={coll_id}")
        assert st == 200
        assert "application/pdf" in hdrs.get("content-type", "")
        assert pdf_bytes.startswith(b"%PDF-1.4")
        assert b"%%EOF" in pdf_bytes

        # Delete collection -> favorites remain intact
        st, del_c = _http_json(url, "DELETE", f"/api/favorites/collections/{coll_id}")
        assert st == 200
        assert del_c["ok"] is True
        st, fav_all = _http_json(url, "GET", "/api/favorites")
        assert fav_all["total"] == 2
    finally:
        srv.shutdown()


# ---------------------------------------------------------------------------
# 3. Connectors, Connections CRUD + secret masking, Folder sync, Webhooks, Scheduler, Vault, System
# ---------------------------------------------------------------------------


def test_api_connectors_connections_webhooks_scheduler_vault_and_system(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    watch_dir = tmp_path / "watched_exports"
    vault_dir = tmp_path / "vault_backup"
    watch_dir.mkdir()

    (watch_dir / "WhatsApp Chat with Коллега.txt").write_text(
        "15.05.2024, 11:00 - Коллега: Автосинк папки работает!\n",
        encoding="utf-8",
    )

    srv = ChatBKServer(data_dir=data_dir, port=0)
    url = srv.start_background()
    try:
        # 1. GET /api/connectors
        st, caps = _http_json(url, "GET", "/api/connectors")
        assert st == 200
        assert len(caps["connectors"]) == 8
        assert caps["secret_backend"] in ("dpapi", "fernet", "local-key")

        # 2. Create folder_watch connection + test + manual sync -> chat/message imported
        st, created_fw = _http_json(
            url,
            "POST",
            "/api/connections",
            json_body={
                "platform": "generic",
                "connector_type": "folder_watch",
                "name": "Облачные экспорты",
                "enabled": True,
                "schedule_minutes": 60,
                "config": {"watch_dir": str(watch_dir), "recursive": True},
            },
        )
        assert st == 200
        fw_id = created_fw["connection"]["id"]

        st, test_res = _http_json(url, "POST", f"/api/connections/{fw_id}/test")
        assert st == 200
        assert test_res["ok"] is True

        st, sync_res = _http_json(url, "POST", f"/api/connections/{fw_id}/sync")
        assert st == 200
        assert sync_res["ok"] is True
        assert sync_res["run_id"] > 0

        assert srv.scheduler.wait_idle(timeout=10.0) is True

        st, runs_doc = _http_json(url, "GET", f"/api/sync/runs?connection_id={fw_id}")
        assert st == 200
        assert len(runs_doc["runs"]) == 1
        assert runs_doc["runs"][0]["status"] == "success"
        assert runs_doc["runs"][0]["added_messages"] == 1

        st, chats_after = _http_json(url, "GET", "/api/chats")
        assert st == 200
        assert len(chats_after["chats"]) == 1

        # 3. Create http_feed connection with secret token -> verify token NEVER leaks in POST/GET/PATCH!
        raw_secret = "SUPER_PRIVATE_HOOK_TOKEN_9876"
        st, created_wh = _http_json(
            url,
            "POST",
            "/api/connections",
            json_body={
                "platform": "generic",
                "connector_type": "http_feed",
                "name": "Мой Webhook",
                "enabled": True,
                "schedule_minutes": 0,
                "config": {"chat_title": "События"},
                "secrets": {"auth_token": raw_secret},
            },
        )
        assert st == 200
        assert raw_secret not in json.dumps(created_wh, ensure_ascii=False)
        wh_id = created_wh["connection"]["id"]
        assert created_wh["connection"]["has_secret"] is True
        assert created_wh["connection"]["secret_hint"] == "••••••9876"
        assert f"/api/webhooks/{wh_id}" in (created_wh["connection"]["webhook_url"] or "")

        # GET /api/connections never leaks raw token
        st, conns_doc = _http_json(url, "GET", "/api/connections")
        assert st == 200
        assert raw_secret not in json.dumps(conns_doc, ensure_ascii=False)

        # PATCH without secrets preserves existing secret!
        st, patched_wh = _http_json(
            url,
            "PATCH",
            f"/api/connections/{wh_id}",
            json_body={"name": "Обновлённый Webhook", "secrets": {"auth_token": ""}},
        )
        assert st == 200
        assert patched_wh["connection"]["name"] == "Обновлённый Webhook"
        assert patched_wh["connection"]["has_secret"] is True
        assert raw_secret not in json.dumps(patched_wh, ensure_ascii=False)

        # 4. POST /api/webhooks/<id>: 401 missing, 403 wrong, 200 valid
        st, _ = _http_json(url, "POST", f"/api/webhooks/{wh_id}", json_body={"text": "unauth"})
        assert st == 401

        st, _ = _http_json(
            url,
            "POST",
            f"/api/webhooks/{wh_id}",
            json_body={"text": "wrong"},
            headers={"X-ChatBK-Token": "bad_token"},
        )
        assert st == 403

        st, wh_ok = _http_json(
            url,
            "POST",
            f"/api/webhooks/{wh_id}",
            json_body={
                "id": "wh_evt_1",
                "date": "2024-07-10T15:00:00Z",
                "author": "CI",
                "text": "Сборка прошла успешно",
            },
            headers={"X-ChatBK-Token": raw_secret},
        )
        assert st == 200
        assert wh_ok["ok"] is True
        assert wh_ok["added_messages"] == 1

        # 5. Scheduler pause / resume / sync_all + home overview sync_summary
        st, p_doc = _http_json(url, "POST", "/api/sync/scheduler", json_body={"action": "pause"})
        assert st == 200 and p_doc["paused"] is True

        st, home_doc = _http_json(url, "GET", "/api/home")
        assert st == 200
        assert home_doc["sync_summary"]["paused"] is True
        assert home_doc["sync_summary"]["active_connections"] == 2

        st, r_doc = _http_json(url, "POST", "/api/sync/scheduler", json_body={"action": "resume"})
        assert st == 200 and r_doc["paused"] is False

        st, sa_doc = _http_json(url, "POST", "/api/sync/scheduler", json_body={"action": "sync_all"})
        assert st == 200 and len(sa_doc["triggered_ids"]) == 2
        assert srv.scheduler.wait_idle(timeout=10.0) is True

        # 6. Vault target CRUD + run producing real archive_latest.db & vault_manifest.json
        st, created_vt = _http_json(
            url,
            "POST",
            "/api/vault/targets",
            json_body={
                "name": "Локальный бэкап",
                "dest_dir": str(vault_dir),
                "enabled": True,
                "schedule_minutes": 1440,
                "include_media": True,
                "keep_snapshots": 3,
            },
        )
        assert st == 200
        vt_id = created_vt["target"]["id"]

        st, vt_upd = _http_json(
            url, "PATCH", f"/api/vault/targets/{vt_id}", json_body={"keep_snapshots": 4}
        )
        assert st == 200 and vt_upd["target"]["keep_snapshots"] == 4

        st, run_vt = _http_json(url, "POST", f"/api/vault/targets/{vt_id}/run")
        assert st == 200 and run_vt["run_id"] > 0
        assert srv.scheduler.wait_idle(timeout=10.0) is True

        assert (vault_dir / "archive_latest.db").is_file()
        assert (vault_dir / "vault_manifest.json").is_file()

        st, vtargets = _http_json(url, "GET", "/api/vault/targets")
        assert st == 200 and len(vtargets["targets"]) == 1 and len(vtargets["recent_runs"]) == 1
        assert vtargets["recent_runs"][0]["status"] == "success"

        st, vruns = _http_json(url, "GET", f"/api/vault/runs?target_id={vt_id}")
        assert st == 200 and len(vruns["runs"]) == 1

        st, del_vt = _http_json(url, "DELETE", f"/api/vault/targets/{vt_id}")
        assert st == 200 and del_vt["ok"] is True

        # Delete connections cleans up secrets too
        st, del_wh = _http_json(url, "DELETE", f"/api/connections/{wh_id}")
        assert st == 200 and del_wh["ok"] is True

        # 7. POST /api/system/open-folder rejects non-existent path with 400
        st, bad_open = _http_json(
            url, "POST", "/api/system/open-folder", json_body={"path": str(tmp_path / "does_not_exist_999")}
        )
        assert st == 400
        assert "error" in bad_open

        # 8. Browser GET /phone/expired on main server returns styled HTML 403
        st, hdrs, html_body = _http_req(
            url, "GET", "/phone/expired-tok", headers={"Accept": "text/html"}
        )
        assert st == 403
        assert "text/html" in hdrs.get("content-type", "")
        assert "Ссылка больше не работает" in html_body.decode("utf-8")
    finally:
        srv.shutdown()
