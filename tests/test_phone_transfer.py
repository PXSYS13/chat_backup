"""Tests for zero-dependency QR SVG encoder and Wi-Fi Phone Transfer receiver."""

from __future__ import annotations

import http.client
import io
import json
import socket
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from chatbk.core.db import ArchiveDB
from chatbk.core.media import MediaStore
from chatbk.core.models import ChatInfo, Message, MessageType, Source
from chatbk.web import phone_transfer as pt
from chatbk.web import qrcode_svg as qr


# =============================================================================
# Helpers
# =============================================================================


def _http_request(
    port: int,
    method: str,
    path: str,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        req_headers = dict(headers or {})
        if body is not None and "Content-Length" not in req_headers:
            req_headers["Content-Length"] = str(len(body))
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, data
    finally:
        conn.close()


def _http_json(
    port: int,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    status, _, raw = _http_request(port, method, path, body=body, headers=headers)
    return status, json.loads(raw.decode("utf-8"))


def _decode_qr_byte_payload(matrix: list[list[bool]]) -> tuple[int, str, int, bytes]:
    """Independent ISO/IEC 18004 decoder for verifying generated QR matrices."""
    size = len(matrix)
    version = (size - 21) // 4 + 1

    # Read format copy 1
    fmt1 = 0
    for i in range(6):
        fmt1 |= int(matrix[i][8]) << i
    fmt1 |= int(matrix[7][8]) << 6
    fmt1 |= int(matrix[8][8]) << 7
    fmt1 |= int(matrix[8][7]) << 8
    for i in range(9, 15):
        fmt1 |= int(matrix[8][14 - i]) << i

    # Read format copy 2
    fmt2 = 0
    for i in range(8):
        fmt2 |= int(matrix[8][size - 1 - i]) << i
    for i in range(8, 15):
        fmt2 |= int(matrix[size - 15 + i][8]) << i

    assert fmt1 == fmt2, f"Format copies differ: {fmt1:#x} vs {fmt2:#x}"
    raw_fmt = fmt1 ^ qr.FORMAT_XOR_MASK
    data5 = raw_fmt >> 10
    ecc_bits = data5 >> 3
    mask_id = data5 & 0x7

    inv_ecc = {v: k for k, v in qr.ECC_FORMAT_BITS.items()}
    ecc = inv_ecc[ecc_bits]
    assert fmt1 == qr.compute_format_bits(ecc, mask_id)

    # Check version blocks for v >= 7
    if version >= 7:
        expected_vb = qr.compute_version_bits(version)
        vb_tr = 0
        vb_bl = 0
        for i in range(18):
            a = size - 11 + (i % 3)
            b = i // 3
            vb_tr |= int(matrix[b][a]) << i
            vb_bl |= int(matrix[a][b]) << i
        assert vb_tr == expected_vb
        assert vb_bl == expected_vb

    _, is_func = qr._place_function_patterns(version)
    bits: list[int] = []
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, 1):
                c = col - dc
                if not is_func[r][c]:
                    val = matrix[r][c]
                    if qr._mask_condition(mask_id, r, c):
                        val = not val
                    bits.append(1 if val else 0)
        upward = not upward
        col -= 2

    cw = [
        sum(bits[i + k] << (7 - k) for k in range(8))
        for i in range(0, len(bits) - (len(bits) % 8), 8)
    ]

    ec_per_block, g1, d1, g2, d2 = qr.VERSION_ECC_TABLE[(version, ecc)]
    nblocks = g1 + g2
    lens = [d1] * g1 + [d2] * g2
    dblocks: list[list[int]] = [[] for _ in range(nblocks)]
    pos = 0
    for i in range(max(lens)):
        for b in range(nblocks):
            if i < lens[b]:
                dblocks[b].append(cw[pos])
                pos += 1
    eblocks: list[list[int]] = [[] for _ in range(nblocks)]
    for i in range(ec_per_block):
        for b in range(nblocks):
            eblocks[b].append(cw[pos])
            pos += 1

    # Verify RS syndromes == 0 for every block across all roots alpha^0..alpha^(ec-1)
    for b in range(nblocks):
        full = dblocks[b] + eblocks[b]
        for root_idx in range(ec_per_block):
            acc = 0
            x = qr._GF_EXP[root_idx]
            for coef in full:
                acc = qr.gf_mul(acc, x) ^ coef
            assert acc == 0, f"Non-zero RS syndrome in v={version} block={b} root={root_idx}"

    all_data = [byte for blk in dblocks for byte in blk]
    dbits = [(x >> (7 - k)) & 1 for x in all_data for k in range(8)]
    mode = sum(dbits[k] << (3 - k) for k in range(4))
    assert mode == 0b0100  # Byte mode
    count_w = 8 if version <= 9 else 16
    plen = sum(dbits[4 + k] << (count_w - 1 - k) for k in range(count_w))
    start = 4 + count_w
    payload = bytes(
        sum(dbits[start + 8 * j + k] << (7 - k) for k in range(8))
        for j in range(plen)
    )
    return version, ecc, mask_id, payload


def _make_synthetic_wa_zip(dest_zip: Path) -> bytes:
    """Create a realistic WhatsApp iOS-style .zip export with Cyrillic messages and a photo."""
    chat_txt = (
        "[15.05.2025, 10:00:00] Алиса: Привет! Проверяем перенос по Wi-Fi.\n"
        "[15.05.2025, 10:01:12] Борис: Отлично, отправляю фото.\n"
        "[15.05.2025, 10:01:30] Борис: <прикреплено: 00000001-PHOTO.jpg>\n"
    ).encode("utf-8")
    fake_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF" + (b"\x42" * 1024) + b"\xff\xd9"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("_chat.txt", chat_txt)
        zf.writestr("00000001-PHOTO.jpg", fake_jpg)
    raw = buf.getvalue()
    dest_zip.write_bytes(raw)
    return raw


# =============================================================================
# 1. QR Code Encoder Tests
# =============================================================================


def test_qr_rs_generator_and_ecc_vectors() -> None:
    # Known ISO GF(256) Reed-Solomon generator polynomials for degree 7 and 10
    assert qr.rs_generator_poly(7) == [1, 127, 122, 154, 164, 11, 68, 117]
    assert qr.rs_generator_poly(10) == [1, 216, 194, 159, 111, 199, 94, 95, 113, 157, 193]

    # Classic ISO Version 1-M data block test vector ("Hello, world!" or known bytes)
    sample_data = [
        32, 91, 11, 120, 209, 114, 220, 77, 67, 64, 236, 17, 236, 17, 236, 17
    ]
    ecc = qr.rs_encode_block(sample_data, 10)
    assert len(ecc) == 10
    assert ecc == [196, 35, 39, 119, 235, 215, 231, 226, 93, 23]

    # Verify polynomial divisibility: every root alpha^0..alpha^9 evaluates to 0
    codeword = sample_data + ecc
    for i in range(10):
        acc = 0
        for coef in codeword:
            acc = qr.gf_mul(acc, qr._GF_EXP[i]) ^ coef
        assert acc == 0


def test_qr_format_and_version_bch_vectors() -> None:
    # ISO/IEC 18004 Annex C format info vectors
    assert qr.compute_format_bits("M", 0) == 0x5412
    assert qr.compute_format_bits("L", 0) == 0x77C4
    assert qr.compute_format_bits("Q", 0) == 0x355F
    assert qr.compute_format_bits("H", 0) == 0x1689

    # ISO/IEC 18004 Annex D version info vectors for V7..V10
    assert qr.compute_version_bits(7) == 0x07C94
    assert qr.compute_version_bits(8) == 0x085BC
    assert qr.compute_version_bits(9) == 0x09A99
    assert qr.compute_version_bits(10) == 0x0A4D3


@pytest.mark.parametrize(
    ("expected_version", "byte_len"),
    [
        (1, 10),
        (2, 20),
        (3, 35),
        (4, 55),
        (5, 75),
        (6, 95),
        (7, 115),
        (8, 140),
        (9, 170),
        (10, 205),
    ],
)
def test_qr_versions_1_to_10_invariants_and_roundtrip(
    expected_version: int,
    byte_len: int,
) -> None:
    payload_str = "http://192.168.1.42:54321/phone/" + ("a" * max(0, byte_len - 32))
    payload_str = payload_str[:byte_len]
    matrix = qr.encode_qr_matrix(payload_str, ecc="M")
    size = 21 + 4 * (expected_version - 1)
    assert len(matrix) == size
    assert all(len(row) == size for row in matrix)

    # 3 Finder patterns (7x7)
    for top, left in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(7):
            for dc in range(7):
                expected = max(abs(dr - 3), abs(dc - 3)) != 2
                assert matrix[top + dr][left + dc] is expected

    # White separators around all 3 finders
    for i in range(8):
        assert matrix[7][i] is False
        assert matrix[i][7] is False
        assert matrix[7][size - 1 - i] is False
        assert matrix[i][size - 8] is False
        assert matrix[size - 8][i] is False
        assert matrix[size - 1 - i][7] is False

    # Timing patterns (row 6 and col 6)
    for i in range(8, size - 8):
        assert matrix[6][i] is ((i % 2) == 0)
        assert matrix[i][6] is ((i % 2) == 0)

    # Always-dark module at (size - 8, 8)
    assert matrix[size - 8][8] is True

    # Alignment patterns for versions >= 2
    if expected_version >= 2:
        centers = qr.ALIGNMENT_COORDS[expected_version]
        for r_c in centers:
            for c_c in centers:
                if (
                    (r_c <= 8 and c_c <= 8)
                    or (r_c <= 8 and c_c >= size - 8)
                    or (r_c >= size - 8 and c_c <= 8)
                ):
                    continue
                for dr in range(-2, 3):
                    for dc in range(-2, 3):
                        expected = max(abs(dr), abs(dc)) != 1
                        assert matrix[r_c + dr][c_c + dc] is expected

    # Full independent ISO decode & RS syndrome verification
    dec_ver, dec_ecc, _mask, dec_bytes = _decode_qr_byte_payload(matrix)
    assert dec_ver == expected_version
    assert dec_ecc == "M"
    assert dec_bytes.decode("utf-8") == payload_str


def test_qr_cyrillic_and_svg_output() -> None:
    cyrillic_text = "http://192.168.0.10:8080/phone/привет_чат_бк"
    matrix = qr.encode_qr_matrix(cyrillic_text, ecc="M")
    _, _, _, decoded = _decode_qr_byte_payload(matrix)
    assert decoded.decode("utf-8") == cyrillic_text

    # Long URL (>200 bytes) via render_qr_svg
    long_url = "http://192.168.100.254:54321/phone/" + ("X" * 185)
    svg = qr.render_qr_svg(long_url, module_size=5, border=4, fg="#111827", bg="#ffffff")
    assert svg.startswith('<svg xmlns="http://www.w3.org/2000/svg"')
    assert 'role="img"' in svg
    assert 'aria-label="QR-код для загрузки с телефона"' in svg

    # Valid XML with exactly one <rect> background and one compact <path>
    root = ET.fromstring(svg)
    ns = {"svg": "http://www.w3.org/2000/svg"}
    paths = root.findall("svg:path", ns)
    rects = root.findall("svg:rect", ns)
    assert len(paths) == 1
    assert len(rects) == 1
    assert paths[0].attrib["fill"] == "#111827"
    assert rects[0].attrib["fill"] == "#ffffff"
    assert len(paths[0].attrib["d"]) > 50


# =============================================================================
# 2. LAN Address Discovery Tests
# =============================================================================


def test_lan_parsers_windows_macos_linux() -> None:
    win_en = """
Windows IP Configuration

Ethernet adapter Ethernet:
   IPv4 Address. . . . . . . . . . . : 192.168.0.10(Preferred)

Wireless LAN adapter Wi-Fi:
   IPv4 Address. . . . . . . . . . . : 192.168.1.42

Ethernet adapter vEthernet (WSL):
   IPv4 Address. . . . . . . . . . . : 172.28.112.1

Ethernet adapter VMware Network Adapter VMnet8:
   IPv4 Address. . . . . . . . . . . : 192.168.239.1
"""
    parsed_en = pt._parse_ipconfig_output(win_en)
    assert ("192.168.0.10", "Ethernet", False) in parsed_en
    assert ("192.168.1.42", "Wi-Fi", True) in parsed_en
    assert ("172.28.112.1", "vEthernet (WSL)", False) in parsed_en
    assert ("192.168.239.1", "VMware Network Adapter VMnet8", False) in parsed_en

    win_ru = """
Настройка протокола IP для Windows

Адаптер беспроводной локальной сети Беспроводная сеть:
   IPv4-адрес. . . . . . . . . . . . : 192.168.1.77(Основной)
"""
    parsed_ru = pt._parse_ipconfig_output(win_ru)
    assert parsed_ru == [("192.168.1.77", "Беспроводная сеть", True)]

    mac_out = """
lo0: flags=8049<UP,LOOPBACK,RUNNING,MULTICAST> mtu 16384
\tinet 127.0.0.1 netmask 0xff000000
en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500
\tinet 192.168.1.55 netmask 0xffffff00 broadcast 192.168.1.255
utun3: flags=8051<UP,POINTOPOINT,RUNNING,MULTICAST> mtu 1280
\tinet 100.88.12.5 --> 100.88.12.5 netmask 0xffffffff
"""
    parsed_mac = pt._parse_ifconfig_output(mac_out)
    assert ("127.0.0.1", "lo0", False) in parsed_mac
    assert ("192.168.1.55", "en0", True) in parsed_mac
    assert ("100.88.12.5", "utun3", False) in parsed_mac

    linux_out = """
1: lo    inet 127.0.0.1/8 scope host lo
2: wlan0    inet 192.168.1.90/24 brd 192.168.1.255 scope global dynamic wlan0
3: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0
"""
    parsed_linux = pt._parse_ip_addr_output(linux_out)
    assert ("127.0.0.1", "lo", False) in parsed_linux
    assert ("192.168.1.90", "wlan0", True) in parsed_linux
    assert ("172.17.0.1", "docker0", False) in parsed_linux


def test_lan_virtual_detection_and_sorting() -> None:
    os_entries = [
        ("127.0.0.1", "lo", False),
        ("169.254.12.34", "Ethernet 2", False),
        ("100.75.20.11", "Tailscale", False),
        ("172.17.0.1", "docker0", False),
        ("172.28.112.1", "vEthernet (WSL)", False),
        ("192.168.56.1", "VirtualBox Host-Only Network", False),
        ("192.168.239.1", "VMware Network Adapter VMnet8", False),
        ("10.0.0.15", "Ethernet", False),
        ("192.168.1.42", "Wi-Fi", True),
    ]
    ranked = pt.classify_and_sort_lan_addresses(
        os_entries=os_entries,
        extra_ips=["192.168.1.42"],
        primary_ip="192.168.1.42",
    )
    by_ip = {item["ip"]: item for item in ranked}

    # Real LAN interfaces come first, Wi-Fi 192.168.* is preferred
    assert ranked[0]["ip"] == "192.168.1.42"
    assert ranked[0]["is_preferred"] is True
    assert ranked[0]["is_virtual"] is False
    assert ranked[1]["ip"] == "10.0.0.15"
    assert ranked[1]["is_virtual"] is False
    assert ranked[1]["is_preferred"] is False

    # Exactly one preferred interface
    assert sum(1 for item in ranked if item["is_preferred"]) == 1

    # All virtual/non-LAN interfaces flagged properly
    for virt_ip in (
        "127.0.0.1",
        "169.254.12.34",
        "100.75.20.11",
        "172.17.0.1",
        "172.28.112.1",
        "192.168.56.1",
        "192.168.239.1",
    ):
        assert by_ip[virt_ip]["is_virtual"] is True
        assert by_ip[virt_ip]["is_preferred"] is False


def test_list_lan_addresses_live_smoke() -> None:
    addrs = pt.list_lan_addresses()
    assert isinstance(addrs, list)
    for item in addrs:
        assert set(item.keys()) == {"ip", "interface", "is_virtual", "is_preferred"}
        assert isinstance(item["ip"], str)
        assert isinstance(item["interface"], str)
        assert isinstance(item["is_virtual"], bool)
        assert isinstance(item["is_preferred"], bool)
    if addrs:
        assert sum(1 for x in addrs if x["is_preferred"]) == 1


def test_lan_discovery_and_phone_server_avoid_blocking_dns(
    archive_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: LAN discovery and _PhoneHTTPServer bind must not trigger slow DNS/mDNS lookups."""
    tmp_path, db, media_store = archive_env

    def _forbid_dns(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Blocking DNS lookup must not be called")

    monkeypatch.setattr(pt, "_discover_os_interfaces", lambda: [("192.168.1.42", "en0", True)])
    monkeypatch.setattr(pt, "_detect_primary_route_ip", lambda: "192.168.1.42")
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_dns)
    monkeypatch.setattr(socket, "getfqdn", _forbid_dns)

    addrs = pt.list_lan_addresses()
    assert addrs and addrs[0]["ip"] == "192.168.1.42"

    mgr = pt.PhoneTransferManager(db, media_store, temp_root=tmp_path / ".tmp_phone")
    try:
        st = mgr.start(ip="127.0.0.1", ttl_seconds=60)
        assert st["active"] is True
        assert isinstance(st["port"], int) and st["port"] > 0
    finally:
        mgr.stop()


# =============================================================================
# 3. End-to-End PhoneTransferManager Tests
# =============================================================================


@pytest.fixture
def archive_env(tmp_path: Path):
    db = ArchiveDB(tmp_path / "archive.db")
    media_store = MediaStore(tmp_path / "media")
    yield tmp_path, db, media_store
    db.close()


def test_manager_lifecycle_and_select_ip(archive_env) -> None:
    tmp_path, db, media_store = archive_env
    mgr = pt.PhoneTransferManager(db, media_store, temp_root=tmp_path / ".tmp_phone")
    try:
        st0 = mgr.get_status()
        assert st0["active"] is False
        assert st0["url"] is None
        assert st0["port"] is None
        assert st0["qr_svg"] is None
        assert st0["expires_in_sec"] == 0
        assert st0["uploads"] == []

        st1 = mgr.start(ip="127.0.0.1", ttl_seconds=600)
        assert st1["active"] is True
        assert st1["ip"] == "127.0.0.1"
        assert isinstance(st1["port"], int) and st1["port"] > 0
        assert st1["url"] is not None
        assert st1["url"].startswith(f"http://127.0.0.1:{st1['port']}/phone/")
        assert st1["qr_svg"] is not None and st1["qr_svg"].startswith("<svg")
        assert 590 <= st1["expires_in_sec"] <= 600

        orig_port = st1["port"]
        orig_token = st1["url"].rsplit("/phone/", 1)[1]

        # select_ip updates URL & QR without dropping active socket or changing token
        st2 = mgr.select_ip("192.168.55.77")
        assert st2["active"] is True
        assert st2["ip"] == "192.168.55.77"
        assert st2["port"] == orig_port
        assert st2["url"] == f"http://192.168.55.77:{orig_port}/phone/{orig_token}"
        assert st2["qr_svg"] != st1["qr_svg"]

        # Invalid IP is rejected
        with pytest.raises(ValueError):
            mgr.select_ip("not-an-ip")

        # Socket still serves valid token after select_ip
        code, headers, body = _http_request(orig_port, "GET", f"/phone/{orig_token}")
        assert code == 200
        assert "Чат БК — Загрузка с телефона" in body.decode("utf-8")
        assert headers.get("content-security-policy") == pt.PHONE_CSP

        # Stop cleanly shuts down socket
        st3 = mgr.stop()
        assert st3["active"] is False
        assert st3["url"] is None
        assert st3["port"] is None
        assert st3["qr_svg"] is None

        with pytest.raises((OSError, http.client.HTTPException)):
            _http_request(orig_port, "GET", f"/phone/{orig_token}")
    finally:
        mgr.stop()


def test_phone_server_security_and_zero_data_leakage(archive_env) -> None:
    tmp_path, db, media_store = archive_env

    # Seed private existing chat & media into the archive
    secret_text = "СЕКРЕТНЫЙ_ПАРОЛЬ_НЕ_ДЛЯ_ТЕЛЕФОНА_9911"
    _, relpath, _ = media_store.save_bytes(b"SECRET_MEDIA_BYTES", "secret.jpg")
    chat_id = db.upsert_chat(
        ChatInfo(source=Source.WHATSAPP, external_id="priv_1", title="Личный Секретный Чат")
    )
    db.insert_messages_batch(
        chat_id,
        [
            (
                Message(
                    source=Source.WHATSAPP,
                    chat_id="priv_1",
                    msg_id="m1",
                    timestamp_utc=datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc),
                    author="Владелец",
                    text=secret_text,
                    type=MessageType.TEXT,
                ),
                "hash_priv_1",
            )
        ],
    )

    mgr = pt.PhoneTransferManager(db, media_store, temp_root=tmp_path / ".tmp_phone")
    try:
        st = mgr.start(ip="127.0.0.1", ttl_seconds=120)
        port = st["port"]
        token = st["url"].rsplit("/phone/", 1)[1]

        # Forbidden/non-existent desktop endpoints on phone port must expose ZERO archive data
        for bad_path in (
            "/",
            "/index.html",
            "/api/chats",
            "/api/status",
            f"/api/search?q={urllib.parse.quote('СЕКРЕТНЫЙ')}",
            f"/media/{relpath}",
            "/static/app.js",
            "/phone/",
            "/phone/wrong_token_abc",
            "/phone/wrong_token_abc/init",
            f"/phone/{token}/api/chats",
        ):
            code, _, raw = _http_request(port, "GET", bad_path)
            assert code in (403, 404), f"Unexpected {code} for {bad_path}"
            body_text = raw.decode("utf-8", errors="replace")
            assert secret_text not in body_text
            assert "Личный Секретный Чат" not in body_text
            assert b"SECRET_MEDIA_BYTES" not in raw

        # Wrong token on POST /init -> 403
        code_post, _ = _http_json(
            port,
            "POST",
            "/phone/totally_wrong_token/init",
            {"filename": "test.zip", "size": 10, "total_chunks": 1},
        )
        assert code_post == 403

        # Valid phone.html page must have strict CSP and zero external URLs
        code_ok, headers_ok, html_bytes = _http_request(port, "GET", f"/phone/{token}")
        assert code_ok == 200
        assert headers_ok.get("content-security-policy") == pt.PHONE_CSP
        html_str = html_bytes.decode("utf-8")
        assert "http://" not in html_str
        assert "https://" not in html_str

        # Oversized chunk (> 16 MB) is rejected with 413
        init_code, init_data = _http_json(
            port,
            "POST",
            f"/phone/{token}/init",
            {"filename": "../../evil_traversal.txt", "size": 20, "total_chunks": 1},
        )
        assert init_code == 200
        uid = init_data["upload_id"]

        # Verify traversal was stripped from stored record
        with mgr._lock:
            rec = mgr._uploads[uid]
            assert ".." not in rec.filename
            assert ".." not in rec.rel_path.parts

        # Send Content-Length > 16 MB without actually streaming 17 MB (server checks header first)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        try:
            conn.putrequest("POST", f"/phone/{token}/chunk?upload_id={uid}&index=0")
            conn.putheader("Content-Length", str(pt.MAX_PHONE_CHUNK_BYTES + 1))
            conn.putheader("Content-Type", "application/octet-stream")
            conn.endheaders()
            resp = conn.getresponse()
            assert resp.status == 413
        finally:
            conn.close()
    finally:
        mgr.stop()


def test_single_file_chunked_upload_with_retry_and_import(archive_env) -> None:
    tmp_path, db, media_store = archive_env
    completed_summaries: list[dict[str, Any]] = []

    zip_path = tmp_path / "Чат WhatsApp с Алиса.zip"
    zip_bytes = _make_synthetic_wa_zip(zip_path)

    # Split into 3 chunks to thoroughly test multi-chunk assembly + idempotent retry
    chunk_len = max(1, len(zip_bytes) // 3)
    chunks = [
        zip_bytes[i : i + chunk_len] for i in range(0, len(zip_bytes), chunk_len)
    ]
    assert len(chunks) >= 3

    mgr = pt.PhoneTransferManager(
        db,
        media_store,
        on_import_complete=lambda s: completed_summaries.append(s),
        temp_root=tmp_path / ".tmp_phone",
    )
    try:
        st = mgr.start(ip="127.0.0.1", ttl_seconds=120)
        port = st["port"]
        token = st["url"].rsplit("/phone/", 1)[1]

        # 1. Init
        code, init_resp = _http_json(
            port,
            "POST",
            f"/phone/{token}/init",
            {
                "filename": zip_path.name,
                "size": len(zip_bytes),
                "total_chunks": len(chunks),
            },
        )
        assert code == 200
        upload_id = init_resp["upload_id"]
        assert init_resp["chunk_size"] == 4194304

        # 2. Upload chunk 0, then simulate Wi-Fi retry of chunk 0!
        c0_status, _, c0_raw = _http_request(
            port,
            "POST",
            f"/phone/{token}/chunk?upload_id={upload_id}&index=0",
            body=chunks[0],
            headers={"Content-Type": "application/octet-stream"},
        )
        assert c0_status == 200
        c0_json = json.loads(c0_raw.decode("utf-8"))
        assert c0_json["received_bytes"] == len(chunks[0])

        # Retry identical chunk 0 -> must be idempotent (no double-counting!)
        c0_retry_status, _, c0_retry_raw = _http_request(
            port,
            "POST",
            f"/phone/{token}/chunk?upload_id={upload_id}&index=0",
            body=chunks[0],
            headers={"Content-Type": "application/octet-stream"},
        )
        assert c0_retry_status == 200
        c0_retry_json = json.loads(c0_retry_raw.decode("utf-8"))
        assert c0_retry_json["received_bytes"] == len(chunks[0])

        # Upload remaining chunks
        for idx in range(1, len(chunks)):
            c_status, _, _ = _http_request(
                port,
                "POST",
                f"/phone/{token}/chunk?upload_id={upload_id}&index={idx}",
                body=chunks[idx],
                headers={"Content-Type": "application/octet-stream"},
            )
            assert c_status == 200

        # 3. Finish -> starts background import
        fin_code, fin_resp = _http_json(
            port,
            "POST",
            f"/phone/{token}/finish",
            {"upload_id": upload_id},
        )
        assert fin_code == 200
        assert fin_resp == {"ok": True, "upload_id": upload_id}

        # 4. Poll phone status until done
        deadline = time.monotonic() + 10.0
        final_status: dict[str, Any] = {}
        while time.monotonic() < deadline:
            s_code, s_json = _http_json(port, "GET", f"/phone/{token}/status/{upload_id}")
            assert s_code == 200
            final_status = s_json
            if final_status.get("done"):
                break
            time.sleep(0.05)

        assert final_status.get("done") is True
        assert final_status.get("error") is None
        assert final_status["added"] == 3
        assert final_status["duplicates"] == 0
        assert final_status["chats"] == 1
        # Phone status must remain minimal and not leak chat content
        assert "messages" not in final_status
        assert "Алиса" not in json.dumps(final_status, ensure_ascii=False)

        # 5. Verify on_import_complete callback fired
        assert len(completed_summaries) == 1
        assert completed_summaries[0]["added"] == 3
        assert completed_summaries[0]["media_saved"] == 1

        # 6. Verify ArchiveDB & MediaStore contents
        chats = db.list_chats()
        assert len(chats) == 1
        msgs = db.get_messages(chats[0]["target_id"], offset=0, limit=50)["messages"]
        assert len(msgs) == 3
        media_msgs = [m for m in msgs if m["media"]]
        assert len(media_msgs) == 1
        assert media_msgs[0]["media"][0]["missing"] is False
        stored_rel = media_msgs[0]["media"][0]["stored_relpath"]
        assert media_store.resolve_path(stored_rel).is_file()

        # 7. Verify desktop status lists the completed upload & temp dir cleaned up
        desktop_uploads = mgr.get_status()["uploads"]
        assert len(desktop_uploads) == 1
        assert desktop_uploads[0]["upload_id"] == upload_id
        assert desktop_uploads[0]["done"] is True
        assert desktop_uploads[0]["stage"] == "done"
        with mgr._lock:
            assert not mgr._uploads[upload_id].upload_dir.exists()
    finally:
        mgr.stop()


def test_batch_finish_multifile_upload_links_media(archive_env, wa_ios_en_dir: Path) -> None:
    tmp_path, db, media_store = archive_env
    completed: list[dict[str, Any]] = []

    chat_file = wa_ios_en_dir / "_chat.txt"
    photo_file = wa_ios_en_dir / "00000001-PHOTO.jpg"
    assert chat_file.is_file() and photo_file.is_file()

    mgr = pt.PhoneTransferManager(
        db,
        media_store,
        on_import_complete=lambda s: completed.append(s),
        temp_root=tmp_path / ".tmp_phone",
    )
    try:
        st = mgr.start(ip="127.0.0.1", ttl_seconds=120)
        port = st["port"]
        token = st["url"].rsplit("/phone/", 1)[1]
        batch_id = "wa_ios_batch_01"
        upload_ids: list[str] = []

        for file_path in (chat_file, photo_file):
            raw = file_path.read_bytes()
            ic, idata = _http_json(
                port,
                "POST",
                f"/phone/{token}/init",
                {
                    "filename": file_path.name,
                    "size": len(raw),
                    "total_chunks": 1,
                    "batch_id": batch_id,
                    "relative_path": file_path.name,
                },
            )
            assert ic == 200
            uid = idata["upload_id"]
            cc, _, _ = _http_request(
                port,
                "POST",
                f"/phone/{token}/chunk?upload_id={uid}&index=0",
                body=raw,
                headers={"Content-Type": "application/octet-stream"},
            )
            assert cc == 200
            upload_ids.append(uid)

        bc, bresp = _http_json(
            port,
            "POST",
            f"/phone/{token}/batch_finish",
            {"batch_id": batch_id, "upload_ids": upload_ids},
        )
        assert bc == 200
        assert bresp["ok"] is True
        batch_upload_id = bresp["upload_id"]

        deadline = time.monotonic() + 10.0
        status_json: dict[str, Any] = {}
        while time.monotonic() < deadline:
            sc, sj = _http_json(port, "GET", f"/phone/{token}/status/{batch_upload_id}")
            assert sc == 200
            status_json = sj
            if status_json.get("done"):
                break
            time.sleep(0.05)

        assert status_json.get("done") is True
        assert status_json.get("error") is None
        assert status_json["chats"] == 1
        assert status_json["added"] > 0

        # Member upload_id status also resolves cleanly to the consolidated batch result
        sc_member, sj_member = _http_json(port, "GET", f"/phone/{token}/status/{upload_ids[0]}")
        assert sc_member == 200
        assert sj_member["done"] is True
        assert sj_member["added"] == status_json["added"]

        # Verify media file from batch was stored & linked in ArchiveDB
        assert len(completed) == 1
        assert completed[0]["media_saved"] >= 1
        chats = db.list_chats()
        assert len(chats) == 1
        msgs = db.get_messages(chats[0]["target_id"], offset=0, limit=100)["messages"]
        attached = [
            m_item
            for m in msgs
            for m_item in m["media"]
            if not m_item["missing"] and m_item["stored_relpath"]
        ]
        assert len(attached) >= 1
        assert media_store.resolve_path(attached[0]["stored_relpath"]).is_file()
    finally:
        mgr.stop()


def test_short_ttl_auto_expiration_shuts_down_server(archive_env) -> None:
    tmp_path, db, media_store = archive_env
    mgr = pt.PhoneTransferManager(db, media_store, temp_root=tmp_path / ".tmp_phone")
    try:
        st = mgr.start(ip="127.0.0.1", ttl_seconds=0.45)
        assert st["active"] is True
        port = st["port"]
        token = st["url"].rsplit("/phone/", 1)[1]

        # Server responds while active
        code, _, _ = _http_request(port, "GET", f"/phone/{token}")
        assert code == 200

        # Wait for TTL watchdog to shut it down cleanly
        deadline = time.monotonic() + 3.5
        while time.monotonic() < deadline:
            if not mgr.get_status()["active"]:
                break
            time.sleep(0.05)

        final = mgr.get_status()
        assert final["active"] is False
        assert final["url"] is None
        assert final["port"] is None
        assert final["expires_in_sec"] == 0

        # Listening socket is closed
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.5)
            assert probe.connect_ex(("127.0.0.1", port)) != 0
    finally:
        mgr.stop()


def test_invalid_file_upload_reports_russian_error_and_cleans_up(archive_env) -> None:
    tmp_path, db, media_store = archive_env
    mgr = pt.PhoneTransferManager(db, media_store, temp_root=tmp_path / ".tmp_phone")
    try:
        st = mgr.start(ip="127.0.0.1", ttl_seconds=120)
        port = st["port"]
        token = st["url"].rsplit("/phone/", 1)[1]
        garbage = b"this is definitely not a whatsapp or telegram export"

        ic, idata = _http_json(
            port,
            "POST",
            f"/phone/{token}/init",
            {"filename": "random_notes.txt", "size": len(garbage), "total_chunks": 1},
        )
        assert ic == 200
        uid = idata["upload_id"]

        cc, _, _ = _http_request(
            port,
            "POST",
            f"/phone/{token}/chunk?upload_id={uid}&index=0",
            body=garbage,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert cc == 200

        fc, _ = _http_json(port, "POST", f"/phone/{token}/finish", {"upload_id": uid})
        assert fc == 200

        deadline = time.monotonic() + 10.0
        final_status: dict[str, Any] = {}
        while time.monotonic() < deadline:
            sc, sj = _http_json(port, "GET", f"/phone/{token}/status/{uid}")
            assert sc == 200
            final_status = sj
            if final_status.get("done"):
                break
            time.sleep(0.05)

        assert final_status.get("done") is True
        assert final_status.get("stage") == "error"
        assert final_status.get("error")
        assert "WhatsApp" in final_status["error"] or "Telegram" in final_status["error"]
        with mgr._lock:
            assert not mgr._uploads[uid].upload_dir.exists()
    finally:
        mgr.stop()


def test_timer_that_fires_early_is_armed_again(archive_env) -> None:
    """Windows до Python 3.13: шаг часов 15,6 мс, таймер может сработать чуть раньше срока."""
    tmp_path, db, media_store = archive_env
    mgr = pt.PhoneTransferManager(db, media_store, temp_root=tmp_path / ".tmp_phone")
    try:
        mgr.start(ip="127.0.0.1", ttl_seconds=60)
        early = threading.Timer(0, mgr._on_ttl_expired)
        early.daemon = True
        with mgr._lock:
            mgr._timer.cancel()
            mgr._timer = early
            mgr._expires_at = time.monotonic() + 0.2
        early.start()
        early.join(timeout=2)
        assert mgr.get_status()["active"] is True  # раньше срока приём не закрываем

        deadline = time.monotonic() + 5
        while mgr.get_status()["active"] and time.monotonic() < deadline:
            time.sleep(0.02)
        assert mgr.get_status()["active"] is False
    finally:
        mgr.stop()


def test_expired_link_is_refused_even_if_timer_is_late(archive_env) -> None:
    tmp_path, db, media_store = archive_env
    mgr = pt.PhoneTransferManager(db, media_store, temp_root=tmp_path / ".tmp_phone")
    try:
        st = mgr.start(ip="127.0.0.1", ttl_seconds=60)
        path = "/phone/" + st["url"].rsplit("/phone/", 1)[1]
        assert _http_request(st["port"], "GET", path)[0] == 200
        with mgr._lock:
            mgr._expires_at = time.monotonic() - 1
        assert _http_request(st["port"], "GET", path)[0] in (403, 404, 410)
    finally:
        mgr.stop()


def test_countdown_never_shows_more_than_the_ttl(archive_env, monkeypatch) -> None:
    """Часы стоят на месте (один шаг Windows): остаток равен сроку, а не сроку плюс секунда."""
    tmp_path, db, media_store = archive_env
    mgr = pt.PhoneTransferManager(db, media_store, temp_root=tmp_path / ".tmp_phone")
    try:
        mgr.start(ip="127.0.0.1", ttl_seconds=600)
        now = next(t for t in (500 + i * 0.0137 for i in range(30000)) if (t + 600.0) - t > 600.0)
        with monkeypatch.context() as m:
            m.setattr(pt.time, "monotonic", lambda: now)
            with mgr._lock:
                mgr._expires_at = now + 600.0
                assert mgr._expires_in_locked() == 600
    finally:
        mgr.stop()
