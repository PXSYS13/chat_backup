"""Temporary Wi-Fi LAN Phone Transfer receiver for «Чат БК».

Runs on a separate ephemeral ``ThreadingHTTPServer`` bound to ``0.0.0.0:0`` ONLY
while explicitly enabled by the user (with automatic TTL shutdown), keeping the
main desktop UI server strictly bound to ``127.0.0.1``.

Security model:
- Only accepts requests under ``/phone/<token>`` verified via constant-time
  ``hmac.compare_digest``. Every other path (``/``, ``/api/*``, ``/media/*``,
  etc.) or wrong token returns 403/404 with zero archive data exposed.
- Exposes upload-only endpoints + minimal per-upload import progress status.
  Existing chats, messages, and stored media are NEVER readable from the phone port.
- Zero outbound internet packets during LAN interface discovery or serving.
"""

from __future__ import annotations

import hmac
import html
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from dataclasses import asdict, dataclass, field, is_dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from chatbk.core.db import ArchiveDB
from chatbk.core.importer import ImportProgress, import_export
from chatbk.core.media import MediaStore, safe_fs_path
from chatbk.parsers.base import ExportFormatError
from chatbk.web.qrcode_svg import render_qr_svg

PHONE_CSP = "default-src 'self' 'unsafe-inline' data: blob:; connect-src 'self';"

DEFAULT_CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB recommended upload chunk size
MAX_PHONE_CHUNK_BYTES = 16 * 1024 * 1024  # 16 MiB hard per-chunk cap
MAX_JSON_BODY_BYTES = 1 * 1024 * 1024  # 1 MiB for init/finish JSON
MAX_UPLOAD_TOTAL_BYTES = 64 * 1024 * 1024 * 1024  # 64 GiB sanity bound
MAX_TOTAL_CHUNKS = 100_000
IO_COPY_BLOCK_BYTES = 65536
_INTERFACE_CACHE_TTL_SEC = 10.0

_CGNAT_NET = ipaddress.IPv4Network("100.64.0.0/10")
_RFC1918_192 = ipaddress.IPv4Network("192.168.0.0/16")
_RFC1918_10 = ipaddress.IPv4Network("10.0.0.0/8")
_RFC1918_172 = ipaddress.IPv4Network("172.16.0.0/12")

_IPV4_EXTRACT_RE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
_WIN_INVALID_NAME_RE = re.compile(r'[<>:"|?*\x00-\x1f]')
_BATCH_ID_SAFE_RE = re.compile(r"[^A-Za-z0-9_-]+")

_VIRTUAL_NAME_SUBSTRINGS = (
    "docker",
    "wsl",
    "vethernet",
    "hyper-v",
    "hyperv",
    "virtualbox",
    "vbox",
    "vmware",
    "vmnet",
    "tailscale",
    "zerotier",
    "wireguard",
    "wintun",
    "openvpn",
    "hamachi",
    "radmin",
    "nordlynx",
    "podman",
    "flannel",
    "loopback",
    "npcap",
    "teredo",
    "isatap",
    "pseudo",
    "виртуальн",
    "виртуал",
    "veth",
    "virbr",
    "utun",
    "awdl",
    "llw",
    "cni0",
    "calico",
    "cilium",
    "clash",
    "sing-box",
    "singbox",
    "mullvad",
    "amnezia",
    "default switch",
)
_VIRTUAL_NAME_TOKEN_RE = re.compile(
    r"(?:^|[\s\-_/(])"
    r"(?:lo|lo0|tun\d*|tap\d*|wg\d*|br-[0-9a-f]+|cni\d*|vboxnet\d*|vmnet\d*|docker\d*|veth[0-9a-f]*)"
    r"(?:$|[\s\-_/):])",
    re.IGNORECASE,
)
_WIFI_NAME_SUBSTRINGS = (
    "wi-fi",
    "wifi",
    "wireless",
    "wlan",
    "wlp",
    "wlo",
    "беспровод",
    "airport",
)

_IPCONFIG_HEADER_PREFIXES = (
    "wireless lan adapter ",
    "ethernet adapter ",
    "unknown adapter ",
    "ppp adapter ",
    "tunnel adapter ",
    "адаптер беспроводной локальной сети ",
    "адаптер ethernet ",
    "неизвестный адаптер ",
    "адаптер ppp ",
    "туннельный адаптер ",
)


def _get_templates_dir() -> Path:
    """Resolve ``chatbk/web/templates`` with PyInstaller ``_MEIPASS`` support."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        meipass = Path(getattr(sys, "_MEIPASS"))
        for candidate in (
            meipass / "chatbk" / "web" / "templates",
            meipass / "web" / "templates",
            meipass / "templates",
        ):
            if candidate.is_dir():
                return candidate
    return Path(__file__).resolve().parent / "templates"


def _format_size_ru(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} Б"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} КБ"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} МБ"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} ГБ"


def _sanitize_filename(name: str, fallback: str = "upload.bin") -> str:
    """Clean a single filename preserving Cyrillic and Unicode safely."""
    raw = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = _WIN_INVALID_NAME_RE.sub("_", raw).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    if len(cleaned) > 140:
        p = Path(cleaned)
        ext = p.suffix[:16]
        stem = p.stem[: max(1, 140 - len(ext))]
        cleaned = f"{stem}{ext}".strip(" .") or fallback
    return cleaned


def _sanitize_relative_path(raw_path: str | None, fallback_filename: str) -> Path:
    """Turn a client-provided relative path into a traversal-free relative Path."""
    if not raw_path or not str(raw_path).strip():
        return Path(_sanitize_filename(fallback_filename))
    normalized = str(raw_path).replace("\\", "/").strip()
    parts: list[str] = []
    for raw_part in normalized.split("/"):
        part = raw_part.strip()
        if not part or part in (".", ".."):
            continue
        # Strip Windows drive letters like "C:"
        if len(part) >= 2 and part[1] == ":":
            continue
        safe_part = _WIN_INVALID_NAME_RE.sub("_", part).strip(" .")
        if safe_part and safe_part not in (".", ".."):
            parts.append(safe_part[:140])
    if not parts:
        return Path(_sanitize_filename(fallback_filename))
    return Path(*parts)


def _sanitize_batch_id(raw_batch_id: Any) -> str | None:
    if raw_batch_id is None:
        return None
    text = str(raw_batch_id).strip()
    if not text:
        return None
    cleaned = _BATCH_ID_SAFE_RE.sub("_", text).strip("_")[:64]
    return cleaned or None


def _is_valid_ipv4(value: str) -> bool:
    try:
        ipaddress.IPv4Address(value)
        return True
    except ValueError:
        return False


def _is_virtual_address(ip_str: str, interface_name: str = "") -> bool:
    """Return True if an IPv4 address or interface name represents a virtual/non-LAN adapter."""
    try:
        ip_obj = ipaddress.IPv4Address(ip_str)
    except ValueError:
        return True

    if (
        ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_unspecified
        or ip_obj.is_multicast
        or ip_obj in _CGNAT_NET
    ):
        return True

    lowered = interface_name.lower().strip()
    if lowered:
        if any(marker in lowered for marker in _VIRTUAL_NAME_SUBSTRINGS):
            return True
        if _VIRTUAL_NAME_TOKEN_RE.search(lowered):
            return True
    return False


def _is_private_lan_ip(ip_obj: ipaddress.IPv4Address) -> bool:
    return (
        ip_obj in _RFC1918_192
        or ip_obj in _RFC1918_10
        or ip_obj in _RFC1918_172
    )


def _subnet_rank(ip_obj: ipaddress.IPv4Address) -> int:
    if ip_obj in _RFC1918_192:
        return 0
    if ip_obj in _RFC1918_10:
        return 1
    if ip_obj in _RFC1918_172:
        return 2
    return 3


def _is_wifi_interface(interface_name: str, wifi_hint: bool = False) -> bool:
    if wifi_hint:
        return True
    lowered = interface_name.lower().strip()
    if not lowered:
        return False
    if lowered == "en0":
        return True
    return any(tok in lowered for tok in _WIFI_NAME_SUBSTRINGS)


def _run_cmd_quiet(args: list[str], timeout: float = 1.5) -> str | None:
    """Run a local network inspection command quietly with short timeout."""
    kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "timeout": timeout,
        "check": False,
    }
    if sys.platform == "win32":
        create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if create_no_window:
            kwargs["creationflags"] = create_no_window
    try:
        proc = subprocess.run(args, **kwargs)
    except (OSError, subprocess.SubprocessError):
        return None
    if not proc.stdout:
        return None

    raw: bytes = proc.stdout
    encodings = ("utf-8", "cp866", "cp1251", "latin-1") if sys.platform == "win32" else ("utf-8", "latin-1")
    for enc in encodings:
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _parse_ipconfig_output(text: str) -> list[tuple[str, str, bool]]:
    """Parse Windows ``ipconfig`` output (EN/RU/other locales) into ``(ip, name, is_wifi)``."""
    entries: list[tuple[str, str, bool]] = []
    current_name = ""
    current_wifi = False

    for line in text.splitlines():
        if not line.strip():
            continue
        if not line[0].isspace() and line.rstrip().endswith(":"):
            raw_header = line.strip().rstrip(":").strip()
            lowered = raw_header.lower()
            current_wifi = any(tok in lowered for tok in _WIFI_NAME_SUBSTRINGS)
            clean_name = raw_header
            for prefix in _IPCONFIG_HEADER_PREFIXES:
                if lowered.startswith(prefix):
                    trimmed = raw_header[len(prefix) :].strip()
                    if trimmed:
                        clean_name = trimmed
                    break
            current_name = clean_name
            continue

        if current_name and "ipv4" in line.lower() and ":" in line:
            value_part = line.split(":", 1)[1]
            match = _IPV4_EXTRACT_RE.search(value_part)
            if match and _is_valid_ipv4(match.group(1)):
                entries.append((match.group(1), current_name, current_wifi))

    return entries


def _parse_ifconfig_output(text: str) -> list[tuple[str, str, bool]]:
    """Parse macOS/BSD/Linux ``ifconfig`` output into ``(ip, name, is_wifi)``."""
    entries: list[tuple[str, str, bool]] = []
    current_iface = ""

    for line in text.splitlines():
        if not line.strip():
            continue
        if not line[0].isspace():
            # e.g. "en0: flags=8863<...>" or "eth0      Link encap:..."
            head = line.split(":", 1)[0].split()[0].strip()
            current_iface = head
            continue

        if current_iface:
            stripped = line.strip()
            if stripped.startswith("inet ") and not stripped.startswith("inet6"):
                rest = stripped[5:].strip()
                # Linux legacy ifconfig may write "addr:192.168.1.5"
                if rest.startswith("addr:"):
                    rest = rest[5:]
                token = rest.split()[0]
                if _is_valid_ipv4(token):
                    is_wifi = _is_wifi_interface(current_iface)
                    entries.append((token, current_iface, is_wifi))

    return entries


def _parse_ip_addr_output(text: str) -> list[tuple[str, str, bool]]:
    """Parse Linux ``ip -4 -o addr show`` output into ``(ip, name, is_wifi)``."""
    entries: list[tuple[str, str, bool]] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        # Format: "2: wlan0    inet 192.168.1.25/24 brd ..."
        iface = parts[1].rstrip(":")
        try:
            inet_idx = parts.index("inet")
        except ValueError:
            continue
        if inet_idx + 1 >= len(parts):
            continue
        ip_cidr = parts[inet_idx + 1]
        ip_str = ip_cidr.split("/", 1)[0]
        if _is_valid_ipv4(ip_str):
            entries.append((ip_str, iface, _is_wifi_interface(iface)))
    return entries


def _detect_primary_route_ip() -> str | None:
    """Query OS routing table primary IPv4 via UDP connect without sending packets."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # 192.0.2.1 is RFC 5737 TEST-NET-1; UDP connect() performs local route lookup only.
        sock.connect(("192.0.2.1", 80))
        ip = sock.getsockname()[0]
        return ip if _is_valid_ipv4(ip) else None
    except OSError:
        return None
    finally:
        sock.close()


def _detect_hostname_ips(timeout: float = 0.5) -> list[str]:
    """Best-effort hostname resolution bounded by a short timeout (fallback only)."""
    ips: list[str] = []

    def _resolve() -> None:
        try:
            infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        except OSError:
            return
        for info in infos:
            ip = info[4][0]
            if _is_valid_ipv4(ip) and ip not in ips:
                ips.append(ip)

    worker = threading.Thread(target=_resolve, name="chatbk-hostname-ip", daemon=True)
    worker.start()
    worker.join(timeout=timeout)
    return list(ips)


def _discover_os_interfaces() -> list[tuple[str, str, bool]]:
    if sys.platform == "win32":
        out = _run_cmd_quiet(["ipconfig"], timeout=1.8)
        return _parse_ipconfig_output(out) if out else []
    if sys.platform == "darwin":
        for cmd in (["/sbin/ifconfig"], ["ifconfig"]):
            out = _run_cmd_quiet(cmd, timeout=1.8)
            if out:
                return _parse_ifconfig_output(out)
        return []
    if sys.platform.startswith("linux"):
        for cmd in (
            ["ip", "-4", "-o", "addr", "show"],
            ["/sbin/ip", "-4", "-o", "addr", "show"],
        ):
            out = _run_cmd_quiet(cmd, timeout=1.8)
            if out:
                return _parse_ip_addr_output(out)
        for cmd in (["ifconfig"], ["/sbin/ifconfig"]):
            out_ifc = _run_cmd_quiet(cmd, timeout=1.8)
            if out_ifc:
                return _parse_ifconfig_output(out_ifc)
        return []
    return []


def classify_and_sort_lan_addresses(
    os_entries: list[tuple[str, str, bool]],
    extra_ips: list[str] | None = None,
    primary_ip: str | None = None,
) -> list[dict[str, Any]]:
    """Deduplicate, classify virtual vs LAN adapters, sort best first, and mark preferred."""
    merged: dict[str, tuple[str, bool]] = {}

    for ip_str, iface_name, wifi_hint in os_entries:
        if not _is_valid_ipv4(ip_str):
            continue
        ip_obj = ipaddress.IPv4Address(ip_str)
        if ip_obj.is_unspecified or ip_obj.is_multicast:
            continue
        prev = merged.get(ip_str)
        if prev is None or (not prev[0] and iface_name):
            merged[ip_str] = (iface_name.strip(), wifi_hint)

    for ip_str in (extra_ips or []):
        if not _is_valid_ipv4(ip_str):
            continue
        ip_obj = ipaddress.IPv4Address(ip_str)
        if ip_obj.is_unspecified or ip_obj.is_multicast:
            continue
        if ip_str not in merged:
            merged[ip_str] = ("", False)

    if primary_ip and _is_valid_ipv4(primary_ip):
        ip_obj = ipaddress.IPv4Address(primary_ip)
        if not (ip_obj.is_unspecified or ip_obj.is_multicast) and primary_ip not in merged:
            merged[primary_ip] = ("", False)

    items: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    for ip_str, (iface_name, wifi_hint) in merged.items():
        ip_obj = ipaddress.IPv4Address(ip_str)
        is_virtual = _is_virtual_address(ip_str, iface_name)
        is_private = _is_private_lan_ip(ip_obj)
        is_wifi = _is_wifi_interface(iface_name, wifi_hint)
        is_primary = ip_str == primary_ip
        is_loopback = ip_obj.is_loopback

        display_name = iface_name
        if not display_name:
            if is_loopback:
                display_name = "Loopback"
            elif is_primary and not is_virtual:
                display_name = "Основная сеть"
            else:
                display_name = "Локальная сеть"

        # Prefer: non-virtual -> private RFC1918 -> primary+Wi-Fi -> Wi-Fi / primary -> 192.168 > 10 > 172.16
        if not is_virtual:
            if is_wifi and is_primary:
                affinity_rank = 0
            elif is_wifi:
                affinity_rank = 1
            elif is_primary:
                affinity_rank = 2
            else:
                affinity_rank = 3
        else:
            # Among virtuals, push loopback and APIPA to the very bottom
            affinity_rank = 5 if (is_loopback or ip_obj.is_link_local) else 4

        sort_key = (
            1 if is_virtual else 0,
            0 if is_private else 1,
            affinity_rank,
            _subnet_rank(ip_obj),
            display_name.lower(),
            ip_str,
        )
        items.append(
            (
                sort_key,
                {
                    "ip": ip_str,
                    "interface": display_name,
                    "is_virtual": is_virtual,
                    "is_preferred": False,
                },
            )
        )

    items.sort(key=lambda pair: pair[0])
    result = [entry for _, entry in items]
    if result:
        result[0]["is_preferred"] = True
    return result


def list_lan_addresses() -> list[dict[str, Any]]:
    """Discover local IPv4 addresses cross-platform with ZERO outbound internet packets."""
    primary_ip = _detect_primary_route_ip()
    os_entries = _discover_os_interfaces()
    # Skip hostname DNS/mDNS resolution when local OS interface discovery or route
    # inspection already succeeded (avoids ~35s resolver stalls on offline/macOS hosts).
    hostname_ips = _detect_hostname_ips() if (not os_entries and not primary_ip) else []
    return classify_and_sort_lan_addresses(
        os_entries=os_entries,
        extra_ips=hostname_ips,
        primary_ip=primary_ip,
    )


def _safe_js_json(obj: Any) -> str:
    """Serialize obj to JSON safe for embedding inside inline <script>."""
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("</", "<\\/")
        .replace("<!--", "<\\!--")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _format_countdown_mmss(seconds: int) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


def _get_computer_hostname() -> str:
    """Read local computer hostname without triggering DNS/mDNS resolution."""
    try:
        raw = socket.gethostname()
    except OSError:
        return "Компьютер"
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", "", str(raw or "")).strip()
    return cleaned or "Компьютер"


def render_expired_html(reason: str = "") -> str:
    """Render standalone offline Porcelain & Graphite HTML page for expired/invalid phone links."""
    detail_html = ""
    clean_reason = str(reason or "").strip()
    if clean_reason:
        detail_html = f'<p class="expired-detail">{html.escape(clean_reason)}</p>'
    return (
        '<!doctype html>\n'
        '<html lang="ru">\n'
        '<head>\n'
        '  <meta charset="utf-8">\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">\n'
        '  <meta name="color-scheme" content="light dark">\n'
        '  <title>Чат БК — Ссылка больше не работает</title>\n'
        '  <style>\n'
        '    :root {\n'
        '      color-scheme: light;\n'
        '      --paper: #f7f7f5;\n'
        '      --sheet: #ffffff;\n'
        '      --sheet-2: #f1f1ee;\n'
        '      --ink: #1b1b1f;\n'
        '      --ink-2: #4f5057;\n'
        '      --ink-3: #74757c;\n'
        '      --rule: #e8e8e4;\n'
        '      --accent: #7a2e3b;\n'
        '      --accent-soft: #f5e9eb;\n'
        '      --font-serif: Georgia, "Times New Roman", "Palatino Linotype", "Book Antiqua", serif;\n'
        '      --font-sans: system-ui, -apple-system, "Segoe UI", Roboto, "Noto Sans", Arial, sans-serif;\n'
        '    }\n'
        '    @media (prefers-color-scheme: dark) {\n'
        '      :root:not([data-theme="light"]) {\n'
        '        color-scheme: dark;\n'
        '        --paper: #151517;\n'
        '        --sheet: #1d1d20;\n'
        '        --sheet-2: #252528;\n'
        '        --ink: #e9e7e3;\n'
        '        --ink-2: #b3b1ac;\n'
        '        --ink-3: #8a8984;\n'
        '        --rule: #2a2a2e;\n'
        '        --accent: #e29aa3;\n'
        '        --accent-soft: #3a2228;\n'
        '      }\n'
        '    }\n'
        '    :root[data-theme="dark"] {\n'
        '      color-scheme: dark;\n'
        '      --paper: #151517;\n'
        '      --sheet: #1d1d20;\n'
        '      --sheet-2: #252528;\n'
        '      --ink: #e9e7e3;\n'
        '      --ink-2: #b3b1ac;\n'
        '      --ink-3: #8a8984;\n'
        '      --rule: #2a2a2e;\n'
        '      --accent: #e29aa3;\n'
        '      --accent-soft: #3a2228;\n'
        '    }\n'
        '    *, *::before, *::after { box-sizing: border-box; }\n'
        '    html, body {\n'
        '      margin: 0; padding: 0; min-height: 100%;\n'
        '      background: var(--paper); color: var(--ink);\n'
        '      font-family: var(--font-sans); -webkit-font-smoothing: antialiased; line-height: 1.5;\n'
        '    }\n'
        '    ::selection { background: var(--accent-soft); color: var(--ink); }\n'
        '    .page {\n'
        '      width: 100%; max-width: 480px; min-height: 100vh; min-height: 100dvh;\n'
        '      margin: 0 auto; padding: max(26px, env(safe-area-inset-top)) 20px max(24px, env(safe-area-inset-bottom));\n'
        '      display: flex; flex-direction: column;\n'
        '    }\n'
        '    .topbar { display: flex; align-items: center; justify-content: space-between; gap: 12px; }\n'
        '    .brand-wordmark {\n'
        '      font-family: var(--font-serif); font-size: 20px; font-weight: 500;\n'
        '      letter-spacing: -0.01em; color: var(--ink);\n'
        '    }\n'
        '    .theme-btn {\n'
        '      appearance: none; border: 1px solid transparent; background: transparent;\n'
        '      color: var(--ink-2); width: 36px; height: 36px; border-radius: 999px;\n'
        '      display: inline-flex; align-items: center; justify-content: center;\n'
        '      cursor: pointer; padding: 0;\n'
        '    }\n'
        '    .theme-btn:hover { background: var(--sheet-2); color: var(--ink); }\n'
        '    .icon-sun { display: none; }\n'
        '    .icon-moon { display: block; }\n'
        '    :root[data-theme="dark"] .icon-sun { display: block; }\n'
        '    :root[data-theme="dark"] .icon-moon { display: none; }\n'
        '    @media (prefers-color-scheme: dark) {\n'
        '      :root:not([data-theme="light"]) .icon-sun { display: block; }\n'
        '      :root:not([data-theme="light"]) .icon-moon { display: none; }\n'
        '    }\n'
        '    .expired-box { flex: 1; display: flex; flex-direction: column; justify-content: center; padding: 40px 0; }\n'
        '    .expired-title {\n'
        '      margin: 0; font-family: var(--font-serif); font-size: 28px; line-height: 1.2;\n'
        '      font-weight: 500; letter-spacing: -0.015em; color: var(--ink);\n'
        '    }\n'
        '    .expired-text { margin: 12px 0 0; font-size: 15px; line-height: 1.6; color: var(--ink-2); }\n'
        '    .expired-detail {\n'
        '      margin: 14px 0 0; padding: 10px 13px; border-radius: 10px;\n'
        '      background: var(--sheet); border: 1px solid var(--rule); font-size: 13px; color: var(--ink-3);\n'
        '    }\n'
        '    .privacy-foot {\n'
        '      margin: 0; padding-top: 20px; border-top: 1px solid var(--rule);\n'
        '      font-size: 12.5px; line-height: 1.5; color: var(--ink-3);\n'
        '    }\n'
        '  </style>\n'
        '</head>\n'
        '<body>\n'
        '  <main class="page">\n'
        '    <header class="topbar">\n'
        '      <span class="brand-wordmark">Чат БК</span>\n'
        '      <button type="button" class="theme-btn" id="themeToggle" title="Сменить тему" aria-label="Сменить тему">\n'
        '        <svg class="icon-moon" width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></svg>\n'
        '        <svg class="icon-sun" width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>\n'
        '      </button>\n'
        '    </header>\n'
        '    <section class="expired-box" role="status">\n'
        '      <h1 class="expired-title">Ссылка больше не работает</h1>\n'
        '      <p class="expired-text">Приём на компьютере выключен или прошло 15 минут. Нажмите «Включить приём» в Чат БК и отсканируйте новый QR-код.</p>\n'
        f'      {detail_html}\n'
        '    </section>\n'
        '    <p class="privacy-foot">С этой страницы нельзя открыть ваш архив — передача работает только пока открыта активная сессия на компьютере.</p>\n'
        '  </main>\n'
        '  <script>\n'
        '    (function () {\n'
        '      try {\n'
        '        var saved = window.localStorage && localStorage.getItem("chatbk_phone_theme");\n'
        '        if (saved === "dark" || saved === "light") document.documentElement.setAttribute("data-theme", saved);\n'
        '      } catch (_) {}\n'
        '      var btn = document.getElementById("themeToggle");\n'
        '      if (btn) btn.addEventListener("click", function () {\n'
        '        var root = document.documentElement;\n'
        '        var cur = root.getAttribute("data-theme");\n'
        '        var next = cur === "dark" ? "light" : cur === "light" ? "dark" : (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "light" : "dark");\n'
        '        root.setAttribute("data-theme", next);\n'
        '        try { if (window.localStorage) localStorage.setItem("chatbk_phone_theme", next); } catch (_) {}\n'
        '      });\n'
        '    })();\n'
        '  </script>\n'
        '</body>\n'
        '</html>\n'
    )


@dataclass
class _UploadRecord:
    upload_id: str
    filename: str
    rel_path: Path
    total_bytes: int
    total_chunks: int
    batch_id: str | None
    upload_dir: Path
    chunks_dir: Path
    created_at: float = field(default_factory=time.time)
    chunk_sizes: dict[int, int] = field(default_factory=dict)
    received_bytes: int = 0
    percent: int = 0
    stage: str = "uploading"
    message: str = "Ожидание передачи…"
    done: bool = False
    error: str | None = None
    result: dict[str, Any] | None = None
    hidden_in_summary: bool = False
    alias_to: str | None = None
    importing: bool = False

    def to_desktop_dict(self) -> dict[str, Any]:
        return {
            "upload_id": self.upload_id,
            "filename": self.filename,
            "received_bytes": self.received_bytes,
            "total_bytes": self.total_bytes,
            "percent": self.percent,
            "stage": self.stage,
            "message": self.message,
            "done": self.done,
            "error": self.error,
            "result": dict(self.result) if isinstance(self.result, dict) else None,
        }

    def to_phone_status_dict(self) -> dict[str, Any]:
        res = self.result if isinstance(self.result, dict) else {}
        return {
            "upload_id": self.upload_id,
            "stage": self.stage,
            "message": self.message,
            "done": self.done,
            "percent": self.percent,
            "error": self.error,
            "added": int(res.get("added", 0)) if res else 0,
            "duplicates": int(res.get("duplicates", 0)) if res else 0,
            "chats": int(res.get("chats", 0)) if res else 0,
        }


class _PhoneHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        manager: "PhoneTransferManager",
    ) -> None:
        self.manager = manager
        super().__init__(server_address, _PhoneRequestHandler)

    def server_bind(self) -> None:
        """Bind socket without HTTPServer's blocking socket.getfqdn() DNS lookup."""
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


class _PhoneRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _PhoneHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    @property
    def manager(self) -> "PhoneTransferManager":
        return self.server.manager

    def _send_bytes(
        self,
        status: int,
        data: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for key, val in extra_headers.items():
                self.send_header(key, val)
        self.end_headers()
        if not head_only and data:
            self.wfile.write(data)

    def _send_json(self, status: int, payload: Any, head_only: bool = False) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(
            status,
            body,
            "application/json; charset=utf-8",
            head_only=head_only,
        )

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return {}
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Некорректный заголовок Content-Length.") from exc
        if length < 0:
            raise ValueError("Отрицательный Content-Length.")
        if length > MAX_JSON_BODY_BYTES:
            raise ValueError("Слишком большой размер JSON-запроса.")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError("Неполное тело запроса.")
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Некорректный JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("Ожидался JSON-объект.")
        return parsed

    def do_HEAD(self) -> None:
        self._dispatch("HEAD")

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._send_json(HTTPStatus.FORBIDDEN, {"error": "Доступ запрещён."})

    def do_DELETE(self) -> None:
        self._send_json(HTTPStatus.FORBIDDEN, {"error": "Доступ запрещён."})

    def _dispatch(self, method: str) -> None:
        try:
            self._handle_request(method)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception:
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"error": "Внутренняя ошибка сервера передачи."},
            )

    def _wants_html(self) -> bool:
        accept = str(self.headers.get("Accept") or "").lower()
        return "text/html" in accept

    def _handle_request(self, method: str) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        raw_path = parsed.path
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        head_only = method == "HEAD"

        # Strict path allowlist: ONLY /phone/<token> and subpaths are permitted.
        if not raw_path.startswith("/phone/"):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Ресурс не найден."}, head_only=head_only)
            return

        parts = raw_path.split("/")
        # parts[0] == "", parts[1] == "phone", parts[2] == "<token>", parts[3:] == subpath
        if len(parts) < 3 or not parts[2]:
            if method in ("GET", "HEAD") and self._wants_html():
                html_bytes = self.manager.render_expired_html().encode("utf-8")
                self._send_bytes(
                    HTTPStatus.FORBIDDEN,
                    html_bytes,
                    "text/html; charset=utf-8",
                    extra_headers={"Content-Security-Policy": PHONE_CSP},
                    head_only=head_only,
                )
                return
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Доступ запрещён."}, head_only=head_only)
            return

        provided_token = parts[2]
        sub_parts = parts[3:]
        is_page_path = (not sub_parts) or (len(sub_parts) == 1 and not sub_parts[0])
        if not self.manager._verify_token(provided_token):
            if method in ("GET", "HEAD") and is_page_path and self._wants_html():
                html_bytes = self.manager.render_expired_html().encode("utf-8")
                self._send_bytes(
                    HTTPStatus.FORBIDDEN,
                    html_bytes,
                    "text/html; charset=utf-8",
                    extra_headers={"Content-Security-Policy": PHONE_CSP},
                    head_only=head_only,
                )
                return
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"error": "Ссылка недействительна или время приёма истекло."},
                head_only=head_only,
            )
            return

        sub_path = "/" + "/".join(sub_parts) if sub_parts else "/"
        if sub_path != "/" and sub_path.endswith("/"):
            sub_path = sub_path.rstrip("/")

        # GET /phone/<token> -> mobile upload page
        if method in ("GET", "HEAD") and sub_path == "/":
            html_bytes = self.manager._render_phone_page(provided_token)
            self._send_bytes(
                HTTPStatus.OK,
                html_bytes,
                "text/html; charset=utf-8",
                extra_headers={"Content-Security-Policy": PHONE_CSP},
                head_only=head_only,
            )
            return

        # POST /phone/<token>/init
        if method == "POST" and sub_path == "/init":
            body = self._read_json_body()
            resp = self.manager._handle_init(body)
            self._send_json(HTTPStatus.OK, resp)
            return

        # POST /phone/<token>/chunk?upload_id=<id>&index=<int>
        if method == "POST" and sub_path == "/chunk":
            upload_id = (query.get("upload_id") or [""])[0].strip()
            raw_index = (query.get("index") or [""])[0].strip()
            if not upload_id or not raw_index:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "Параметры upload_id и index обязательны."},
                )
                return
            try:
                chunk_index = int(raw_index)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный индекс фрагмента."})
                return

            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                self._send_json(HTTPStatus.LENGTH_REQUIRED, {"error": "Требуется Content-Length."})
                return
            try:
                content_length = int(raw_len)
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Некорректный Content-Length."})
                return
            if content_length < 0:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Отрицательный Content-Length."})
                return
            if content_length > MAX_PHONE_CHUNK_BYTES:
                self.close_connection = True
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"error": "Размер фрагмента превышает допустимый предел (16 МБ)."},
                )
                return

            status_code, resp = self.manager._handle_chunk(
                upload_id=upload_id,
                chunk_index=chunk_index,
                rfile=self.rfile,
                content_length=content_length,
            )
            self._send_json(status_code, resp)
            return

        # POST /phone/<token>/finish
        if method == "POST" and sub_path == "/finish":
            body = self._read_json_body()
            upload_id = str(body.get("upload_id") or "").strip()
            if not upload_id:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Не указан upload_id."})
                return
            status_code, resp = self.manager._handle_finish(upload_id)
            self._send_json(status_code, resp)
            return

        # POST /phone/<token>/batch_finish
        if method == "POST" and sub_path == "/batch_finish":
            body = self._read_json_body()
            raw_batch_id = body.get("batch_id")
            raw_upload_ids = body.get("upload_ids")
            if not isinstance(raw_upload_ids, list) or not raw_upload_ids:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "Поле upload_ids должно быть непустым списком."},
                )
                return
            upload_ids = [str(u).strip() for u in raw_upload_ids if str(u).strip()]
            if not upload_ids:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Список upload_ids пуст."})
                return
            status_code, resp = self.manager._handle_batch_finish(
                batch_id=_sanitize_batch_id(raw_batch_id) or secrets.token_hex(6),
                upload_ids=upload_ids,
            )
            self._send_json(status_code, resp)
            return

        # GET /phone/<token>/status/<upload_id>
        if method == "GET" and len(sub_parts) == 2 and sub_parts[0] == "status" and sub_parts[1]:
            upload_id = urllib.parse.unquote(sub_parts[1]).strip()
            status_obj = self.manager._get_phone_upload_status(upload_id)
            if status_obj is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Загрузка не найдена."})
                return
            self._send_json(HTTPStatus.OK, status_obj)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Ресурс не найден."}, head_only=head_only)


class PhoneTransferManager:
    """Manages an ephemeral Wi-Fi LAN upload server for receiving phone exports."""

    def __init__(
        self,
        db: ArchiveDB,
        media_store: MediaStore,
        on_import_complete: Callable[[dict[str, Any]], None] | None = None,
        temp_root: Path | None = None,
    ) -> None:
        self._db = db
        self._media_store = media_store
        self._on_import_complete = on_import_complete
        self._temp_root = (
            Path(temp_root)
            if temp_root is not None
            else (self._media_store.media_dir.parent / ".tmp_phone")
        )
        self._templates_dir = _get_templates_dir()

        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._active: bool = False
        self._httpd: _PhoneHTTPServer | None = None
        self._server_thread: threading.Thread | None = None
        self._token: str | None = None
        self._selected_ip: str | None = None
        self._port: int | None = None
        self._url: str | None = None
        self._qr_svg: str | None = None
        self._ttl_seconds: int = 900
        self._expires_at: float = 0.0
        self._timer: threading.Timer | None = None
        self._session_dir: Path | None = None

        self._interfaces_cache: list[dict[str, Any]] = []
        self._interfaces_cached_at: float = 0.0

        self._uploads: dict[str, _UploadRecord] = {}
        self._upload_order: list[str] = []
        self._import_threads: list[threading.Thread] = []

    def _get_interfaces(self, force: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            if (
                not force
                and self._interfaces_cache
                and (now - self._interfaces_cached_at) < _INTERFACE_CACHE_TTL_SEC
            ):
                return [dict(item) for item in self._interfaces_cache]

        discovered = list_lan_addresses()
        with self._lock:
            self._interfaces_cache = discovered
            self._interfaces_cached_at = time.monotonic()
            return [dict(item) for item in discovered]

    def _expires_in_locked(self) -> int:
        """Сколько целых секунд осталось. Не больше срока: (t + 600) - t в дробных числах
        бывает чуть больше 600, и округление вверх показало бы 601."""
        if not self._active or self._expires_at <= 0:
            return 0
        left = math.ceil(self._expires_at - time.monotonic())
        return max(0, min(int(left), self._ttl_seconds))

    def _verify_token(self, provided_token: str) -> bool:
        with self._lock:
            # Срок проверяем сами: сторожевой таймер мог опоздать (сон компьютера, нагрузка)
            alive = self._active and time.monotonic() < self._expires_at
            active_token = self._token if alive else None
        if not active_token or not provided_token:
            return False
        return hmac.compare_digest(
            provided_token.encode("utf-8"),
            active_token.encode("utf-8"),
        )

    def _build_phone_page_context(self, token: str) -> dict[str, Any]:
        with self._lock:
            active = self._active
            selected_ip = self._selected_ip or ""
            expires_in = self._expires_in_locked()
            ttl_seconds = self._ttl_seconds
            cached_ifaces = [dict(item) for item in self._interfaces_cache]

        host = _get_computer_hostname()
        iface_name = ""
        if selected_ip:
            for item in cached_ifaces:
                if item.get("ip") == selected_ip:
                    iface_name = str(item.get("interface") or "").strip()
                    break

        if iface_name:
            network_label = iface_name
        elif selected_ip and selected_ip != "127.0.0.1":
            network_label = f"Wi-Fi ({selected_ip})"
        else:
            network_label = "Локальный Wi-Fi"

        connection_label = f"{host} · {network_label}"
        return {
            "token": token,
            "host": host,
            "network": network_label,
            "ip": selected_ip,
            "connectionLabel": connection_label,
            "expiresInSec": expires_in,
            "ttlSeconds": ttl_seconds,
        }

    def render_page_html(self, token: str) -> str:
        """Render the mobile upload HTML page with host, network label, and live TTL context."""
        tpl_path = self._templates_dir / "phone.html"
        if not tpl_path.is_file():
            return (
                "<!doctype html><html lang='ru'><head><meta charset='utf-8'>"
                "<title>Чат БК — Загрузка с телефона</title></head>"
                "<body><h1>Шаблон phone.html не найден.</h1></body></html>"
            )
        ctx = self._build_phone_page_context(token)
        config_json = _safe_js_json(ctx)
        html_text = tpl_path.read_text(encoding="utf-8")
        html_text = html_text.replace("{{TOKEN}}", token)
        html_text = html_text.replace("/*{{PHONE_CONFIG_JSON}}*/ null", config_json)
        html_text = html_text.replace("{{PHONE_CONFIG_JSON}}", config_json)
        html_text = html_text.replace("{{HOST_LABEL}}", html.escape(ctx["connectionLabel"]))
        html_text = html_text.replace("{{EXPIRES_MMSS}}", _format_countdown_mmss(ctx["expiresInSec"]))
        return html_text

    def render_expired_html(self, reason: str = "") -> str:
        """Render Porcelain & Graphite expired/invalid link page for mobile browsers."""
        return render_expired_html(reason=reason)

    def _render_phone_page(self, token: str) -> bytes:
        return self.render_page_html(token).encode("utf-8")

    def _rebuild_url_and_qr_locked(self) -> None:
        if self._active and self._selected_ip and self._port and self._token:
            self._url = f"http://{self._selected_ip}:{self._port}/phone/{self._token}"
            self._qr_svg = render_qr_svg(self._url)
        else:
            self._url = None
            self._qr_svg = None

    def _arm_watchdog_locked(self, ttl_float: float) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._expires_at = time.monotonic() + ttl_float
        self._ttl_seconds = max(1, int(math.ceil(ttl_float)))
        self._start_timer_locked(ttl_float)

    def _start_timer_locked(self, delay: float) -> None:
        timer = threading.Timer(delay, self._on_ttl_expired)
        timer.daemon = True
        timer.name = "chatbk-phone-ttl"
        self._timer = timer
        timer.start()

    def _on_ttl_expired(self) -> None:
        with self._lock:
            if not self._active:
                return
            remaining = self._expires_at - time.monotonic()
            if remaining > 0:
                # Таймер сработал раньше срока: на Windows часы monotonic до Python 3.13
                # идут шагами по 15,6 мс. Без нового таймера приём остался бы открытым.
                # Так же выходит, если срок успели продлить, — тогда таймер уже новый
                if self._timer is threading.current_thread():
                    self._start_timer_locked(max(remaining, 0.02))
                return
        self.stop()

    def start(self, ip: str | None = None, ttl_seconds: int | float = 900) -> dict[str, Any]:
        """Start the temporary phone receiver server (or refresh TTL/IP if already running)."""
        try:
            ttl_float = float(ttl_seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError("Некорректное значение ttl_seconds.") from exc
        if ttl_float <= 0 or not math.isfinite(ttl_float):
            raise ValueError("Время жизни приёма (ttl_seconds) должно быть больше нуля.")

        validated_ip: str | None = None
        if ip is not None and str(ip).strip():
            candidate = str(ip).strip()
            if not _is_valid_ipv4(candidate):
                raise ValueError(f"Некорректный IPv4-адрес: {candidate!r}")
            validated_ip = candidate

        interfaces = self._get_interfaces(force=True)
        preferred_ip = next(
            (item["ip"] for item in interfaces if item.get("is_preferred")),
            interfaces[0]["ip"] if interfaces else "127.0.0.1",
        )

        with self._lifecycle_lock:
            with self._lock:
                if self._active and self._httpd is not None:
                    if validated_ip is not None:
                        self._selected_ip = validated_ip
                    elif not self._selected_ip:
                        self._selected_ip = preferred_ip
                    self._arm_watchdog_locked(ttl_float)
                    self._rebuild_url_and_qr_locked()
                else:
                    safe_fs_path(self._temp_root).mkdir(parents=True, exist_ok=True)
                    session_dir = Path(
                        tempfile.mkdtemp(prefix="session_", dir=os.fspath(safe_fs_path(self._temp_root)))
                    )
                    httpd = _PhoneHTTPServer(("0.0.0.0", 0), self)
                    bound_port = int(httpd.server_address[1])
                    token = secrets.token_urlsafe(12)
                    selected = validated_ip or preferred_ip

                    thread = threading.Thread(
                        target=httpd.serve_forever,
                        kwargs={"poll_interval": 0.15},
                        name=f"chatbk-phone-http-{bound_port}",
                        daemon=True,
                    )

                    self._httpd = httpd
                    self._server_thread = thread
                    self._port = bound_port
                    self._token = token
                    self._selected_ip = selected
                    self._session_dir = session_dir
                    self._active = True
                    self._arm_watchdog_locked(ttl_float)
                    self._rebuild_url_and_qr_locked()
                    thread.start()

        return self.get_status()

    def select_ip(self, ip: str) -> dict[str, Any]:
        """Switch selected LAN IP and regenerate URL + QR SVG without dropping active server."""
        candidate = str(ip or "").strip()
        if not _is_valid_ipv4(candidate):
            raise ValueError(f"Некорректный IPv4-адрес: {candidate!r}")

        with self._lock:
            self._selected_ip = candidate
            if self._active:
                self._rebuild_url_and_qr_locked()

        return self.get_status()

    def stop(self) -> dict[str, Any]:
        """Stop the temporary phone server, cancel TTL watchdog, and clean up incomplete temp files."""
        with self._lifecycle_lock:
            httpd: _PhoneHTTPServer | None = None
            thread: threading.Thread | None = None
            dirs_to_cleanup: list[Path] = []
            session_dir_to_check: Path | None = None

            with self._lock:
                if self._timer is not None:
                    self._timer.cancel()
                    self._timer = None

                # Immediately revoke token so no further requests can be served during teardown
                self._token = None
                httpd = self._httpd
                thread = self._server_thread
                session_dir_to_check = self._session_dir

                for rec in self._uploads.values():
                    if not rec.importing and rec.upload_dir.exists():
                        dirs_to_cleanup.append(rec.upload_dir)
                    if not rec.done and not rec.importing:
                        rec.stage = "error"
                        rec.done = True
                        rec.error = "Приём с телефона был остановлен до завершения загрузки."
                        rec.message = rec.error

            if httpd is not None:
                try:
                    httpd.shutdown()
                except Exception:
                    pass
                try:
                    httpd.server_close()
                except Exception:
                    pass

            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=3.0)

            for d in dirs_to_cleanup:
                shutil.rmtree(safe_fs_path(d), ignore_errors=True)

            if session_dir_to_check is not None:
                try:
                    if session_dir_to_check.exists() and not any(session_dir_to_check.iterdir()):
                        shutil.rmtree(safe_fs_path(session_dir_to_check), ignore_errors=True)
                except OSError:
                    pass

            with self._lock:
                self._active = False
                self._httpd = None
                self._server_thread = None
                self._port = None
                self._url = None
                self._qr_svg = None
                self._expires_at = 0.0
                self._session_dir = None

        return self.get_status()

    def get_status(self) -> dict[str, Any]:
        """Return full status snapshot for desktop UI polling and control."""
        interfaces = self._get_interfaces(force=False)
        with self._lock:
            active = self._active
            expires_in = self._expires_in_locked()
            uploads_list: list[dict[str, Any]] = []
            for uid in reversed(self._upload_order):
                rec = self._uploads.get(uid)
                if rec is not None and not rec.hidden_in_summary:
                    uploads_list.append(rec.to_desktop_dict())

            return {
                "active": active,
                "url": self._url if active else None,
                "ip": self._selected_ip if active else None,
                "port": self._port if active else None,
                "hostname": _get_computer_hostname(),
                "qr_svg": self._qr_svg if active else None,
                "interfaces": interfaces,
                "expires_in_sec": expires_in,
                "ttl_seconds": self._ttl_seconds,
                "uploads": uploads_list,
            }

    # ------------------------------------------------------------------
    # Internal phone endpoint handlers
    # ------------------------------------------------------------------

    def _ensure_session_dir_locked(self) -> Path:
        if self._session_dir is None or not self._session_dir.exists():
            safe_fs_path(self._temp_root).mkdir(parents=True, exist_ok=True)
            self._session_dir = Path(
                tempfile.mkdtemp(prefix="session_", dir=os.fspath(safe_fs_path(self._temp_root)))
            )
        return self._session_dir

    def _handle_init(self, body: dict[str, Any]) -> dict[str, Any]:
        raw_filename = body.get("filename")
        if not isinstance(raw_filename, str) or not raw_filename.strip():
            raise ValueError("Укажите имя загружаемого файла (filename).")

        raw_size = body.get("size")
        if isinstance(raw_size, bool) or not isinstance(raw_size, int):
            raise ValueError("Поле size должно быть целым неотрицательным числом.")
        if raw_size < 0 or raw_size > MAX_UPLOAD_TOTAL_BYTES:
            raise ValueError("Недопустимый размер файла.")

        raw_chunks = body.get("total_chunks")
        if raw_chunks is None:
            total_chunks = max(1, math.ceil(raw_size / DEFAULT_CHUNK_SIZE)) if raw_size > 0 else 0
        else:
            if isinstance(raw_chunks, bool) or not isinstance(raw_chunks, int):
                raise ValueError("Поле total_chunks должно быть целым числом.")
            total_chunks = raw_chunks

        if raw_size > 0 and total_chunks < 1:
            raise ValueError("Поле total_chunks должно быть >= 1 для непустого файла.")
        if total_chunks < 0 or total_chunks > MAX_TOTAL_CHUNKS:
            raise ValueError("Недопустимое количество фрагментов (total_chunks).")

        batch_id = _sanitize_batch_id(body.get("batch_id"))
        safe_name = _sanitize_filename(raw_filename)
        raw_rel = body.get("relative_path")
        rel_path = _sanitize_relative_path(
            raw_rel if isinstance(raw_rel, str) else None,
            fallback_filename=safe_name,
        )

        upload_id = secrets.token_hex(8)
        with self._lock:
            if not self._active:
                raise ValueError("Приём с телефона остановлен.")
            session_dir = self._ensure_session_dir_locked()
            upload_dir = session_dir / f"u_{upload_id}"
            chunks_dir = upload_dir / "chunks"
            safe_fs_path(chunks_dir).mkdir(parents=True, exist_ok=True)

            rec = _UploadRecord(
                upload_id=upload_id,
                filename=safe_name,
                rel_path=rel_path,
                total_bytes=raw_size,
                total_chunks=total_chunks,
                batch_id=batch_id,
                upload_dir=upload_dir,
                chunks_dir=chunks_dir,
                percent=100 if raw_size == 0 else 0,
                stage="uploading",
                message=f"Подготовка передачи ({_format_size_ru(raw_size)})…",
            )
            self._uploads[upload_id] = rec
            self._upload_order.append(upload_id)

        return {
            "upload_id": upload_id,
            "chunk_size": DEFAULT_CHUNK_SIZE,
            "batch_id": batch_id,
        }

    def _handle_chunk(
        self,
        upload_id: str,
        chunk_index: int,
        rfile: Any,
        content_length: int,
    ) -> tuple[int, dict[str, Any]]:
        with self._lock:
            rec = self._uploads.get(upload_id)
            if rec is None:
                return HTTPStatus.NOT_FOUND, {"error": "Загрузка не найдена."}
            if rec.stage != "uploading" or rec.done:
                return HTTPStatus.CONFLICT, {"error": "Загрузка уже завершена."}
            max_chunks = max(1, rec.total_chunks)
            if chunk_index < 0 or chunk_index >= max_chunks:
                return HTTPStatus.BAD_REQUEST, {"error": "Индекс фрагмента вне диапазона."}
            chunks_dir = rec.chunks_dir

        chunk_path = chunks_dir / f"chunk_{chunk_index:08d}.bin"
        tmp_path = chunks_dir / f"chunk_{chunk_index:08d}.{secrets.token_hex(4)}.part"
        safe_tmp = safe_fs_path(tmp_path)
        safe_chunk = safe_fs_path(chunk_path)
        safe_fs_path(chunks_dir).mkdir(parents=True, exist_ok=True)

        written = 0
        try:
            with open(safe_tmp, "wb") as out_fp:
                remaining = content_length
                while remaining > 0:
                    data = rfile.read(min(IO_COPY_BLOCK_BYTES, remaining))
                    if not data:
                        break
                    out_fp.write(data)
                    written += len(data)
                    remaining -= len(data)

            if written != content_length:
                try:
                    os.unlink(safe_tmp)
                except OSError:
                    pass
                return HTTPStatus.BAD_REQUEST, {
                    "error": "Фрагмент передан не полностью. Повторите попытку."
                }

            os.replace(safe_tmp, safe_chunk)
        except Exception:
            try:
                os.unlink(safe_tmp)
            except OSError:
                pass
            raise

        with self._lock:
            rec = self._uploads.get(upload_id)
            if rec is None:
                return HTTPStatus.NOT_FOUND, {"error": "Загрузка не найдена."}
            rec.chunk_sizes[chunk_index] = written
            rec.received_bytes = sum(rec.chunk_sizes.values())
            if rec.total_bytes > 0:
                rec.percent = min(100, int((rec.received_bytes * 100) // rec.total_bytes))
            else:
                rec.percent = 100
            rec.message = (
                f"Передача: {_format_size_ru(rec.received_bytes)} из "
                f"{_format_size_ru(rec.total_bytes)} ({rec.percent}%)"
            )
            received = rec.received_bytes
            percent = rec.percent

        return HTTPStatus.OK, {
            "ok": True,
            "received_bytes": received,
            "percent": percent,
        }

    def _assemble_single_record_to_path(
        self,
        rec: _UploadRecord,
        target_path: Path,
    ) -> tuple[bool, str | None]:
        """Concatenate chunks of ``rec`` into ``target_path`` and verify exact byte size."""
        safe_fs_path(target_path.parent).mkdir(parents=True, exist_ok=True)
        expected_chunks = rec.total_chunks if rec.total_bytes > 0 else 0

        for idx in range(expected_chunks):
            cpath = safe_fs_path(rec.chunks_dir / f"chunk_{idx:08d}.bin")
            if not cpath.is_file():
                return False, f"Отсутствует фрагмент #{idx + 1} из {expected_chunks}."

        written_total = 0
        with open(safe_fs_path(target_path), "wb") as out_fp:
            for idx in range(expected_chunks):
                cpath = safe_fs_path(rec.chunks_dir / f"chunk_{idx:08d}.bin")
                with open(cpath, "rb") as in_fp:
                    while True:
                        buf = in_fp.read(IO_COPY_BLOCK_BYTES)
                        if not buf:
                            break
                        out_fp.write(buf)
                        written_total += len(buf)

        if written_total != rec.total_bytes:
            return (
                False,
                f"Размер файла не совпадает: получено {written_total} Б, ожидалось {rec.total_bytes} Б.",
            )

        # Free chunk files immediately after successful assembly
        shutil.rmtree(safe_fs_path(rec.chunks_dir), ignore_errors=True)
        return True, None

    def _safe_target_inside(self, root: Path, rel_path: Path, fallback_name: str) -> Path:
        resolved_root = root.resolve()
        target = root / rel_path
        safe_fs_path(target.parent).mkdir(parents=True, exist_ok=True)
        resolved_target = target.parent.resolve() / target.name
        try:
            resolved_target.relative_to(resolved_root)
        except ValueError:
            target = root / _sanitize_filename(fallback_name)

        if safe_fs_path(target).exists():
            stem = target.stem
            suffix = target.suffix
            counter = 1
            while safe_fs_path(target).exists():
                target = target.with_name(f"{stem}_{counter}{suffix}")
                counter += 1
        return target

    def _handle_finish(self, upload_id: str) -> tuple[int, dict[str, Any]]:
        with self._lock:
            rec = self._uploads.get(upload_id)
            if rec is None:
                return HTTPStatus.NOT_FOUND, {"error": "Загрузка не найдена."}
            if rec.stage in ("assembling", "importing", "done"):
                return HTTPStatus.OK, {"ok": True, "upload_id": upload_id}
            if rec.stage == "error":
                return HTTPStatus.BAD_REQUEST, {"error": rec.error or "Загрузка завершилась с ошибкой."}
            rec.stage = "assembling"
            rec.message = "Собираем файл на компьютере…"
            rec.importing = True

        payload_root = rec.upload_dir / "payload"
        safe_fs_path(payload_root).mkdir(parents=True, exist_ok=True)
        target_file = self._safe_target_inside(payload_root, Path(rec.filename), rec.filename)

        ok, err_msg = self._assemble_single_record_to_path(rec, target_file)
        if not ok:
            with self._lock:
                rec.stage = "uploading"
                rec.importing = False
                rec.message = err_msg or "Ошибка сборки файла."
            return HTTPStatus.BAD_REQUEST, {"error": err_msg or "Ошибка сборки файла."}

        with self._lock:
            rec.received_bytes = rec.total_bytes
            rec.percent = 100
            rec.stage = "importing"
            rec.message = "Импортируем экспорт в архив…"

        self._spawn_import_worker(
            record_id=upload_id,
            input_path=target_file,
            cleanup_dirs=[rec.upload_dir],
        )
        return HTTPStatus.OK, {"ok": True, "upload_id": upload_id}

    def _handle_batch_finish(
        self,
        batch_id: str,
        upload_ids: list[str],
    ) -> tuple[int, dict[str, Any]]:
        unique_ids: list[str] = []
        seen: set[str] = set()
        for uid in upload_ids:
            if uid not in seen:
                seen.add(uid)
                unique_ids.append(uid)

        with self._lock:
            records: list[_UploadRecord] = []
            for uid in unique_ids:
                rec = self._uploads.get(uid)
                if rec is None:
                    return HTTPStatus.NOT_FOUND, {"error": f"Загрузка {uid} не найдена."}
                if rec.alias_to is not None:
                    # Already finalized as part of this batch
                    return HTTPStatus.OK, {
                        "ok": True,
                        "upload_id": rec.alias_to,
                        "batch_id": batch_id,
                        "upload_ids": unique_ids,
                    }
                if rec.stage != "uploading" or rec.done:
                    return HTTPStatus.CONFLICT, {"error": f"Загрузка {rec.filename} уже обрабатывается."}
                records.append(rec)

            session_dir = self._ensure_session_dir_locked()
            batch_upload_id = f"batch_{secrets.token_hex(6)}"
            batch_dir = session_dir / f"b_{batch_upload_id}"
            payload_root = batch_dir / "payload"
            safe_fs_path(payload_root).mkdir(parents=True, exist_ok=True)

            for rec in records:
                rec.stage = "assembling"
                rec.importing = True

        placed_files: list[Path] = []
        cleanup_dirs: list[Path] = [batch_dir]
        total_bytes = 0
        for rec in records:
            target = self._safe_target_inside(payload_root, rec.rel_path, rec.filename)
            ok, err_msg = self._assemble_single_record_to_path(rec, target)
            if not ok:
                shutil.rmtree(safe_fs_path(batch_dir), ignore_errors=True)
                with self._lock:
                    for r in records:
                        r.stage = "uploading"
                        r.importing = False
                return HTTPStatus.BAD_REQUEST, {
                    "error": f"{rec.filename}: {err_msg or 'Ошибка сборки файла.'}"
                }
            placed_files.append(target)
            total_bytes += rec.total_bytes
            cleanup_dirs.append(rec.upload_dir)

        # Clean up now-empty individual upload dirs right away
        for rec in records:
            shutil.rmtree(safe_fs_path(rec.upload_dir), ignore_errors=True)

        if len(placed_files) == 1:
            import_target = placed_files[0]
        else:
            top_entries = list(payload_root.iterdir())
            if len(top_entries) == 1 and top_entries[0].is_dir():
                import_target = top_entries[0]
            else:
                import_target = payload_root

        first_name = records[0].filename
        if len(records) == 1:
            display_name = first_name
        else:
            display_name = f"Пакет файлов ({len(records)}): {first_name} и др."

        with self._lock:
            batch_rec = _UploadRecord(
                upload_id=batch_upload_id,
                filename=display_name,
                rel_path=Path(display_name),
                total_bytes=total_bytes,
                total_chunks=len(records),
                batch_id=batch_id,
                upload_dir=batch_dir,
                chunks_dir=batch_dir / "chunks",
                received_bytes=total_bytes,
                percent=100,
                stage="importing",
                message="Импортируем загруженные файлы в архив…",
                importing=True,
            )
            self._uploads[batch_upload_id] = batch_rec
            self._upload_order.append(batch_upload_id)
            for rec in records:
                rec.hidden_in_summary = True
                rec.alias_to = batch_upload_id
                rec.importing = False

        self._spawn_import_worker(
            record_id=batch_upload_id,
            input_path=import_target,
            cleanup_dirs=[batch_dir],
        )
        return HTTPStatus.OK, {
            "ok": True,
            "upload_id": batch_upload_id,
            "batch_id": batch_id,
            "upload_ids": unique_ids,
        }

    def _spawn_import_worker(
        self,
        record_id: str,
        input_path: Path,
        cleanup_dirs: list[Path],
    ) -> None:
        def _on_progress(progress: ImportProgress) -> None:
            data = asdict(progress) if is_dataclass(progress) else dict(progress)  # type: ignore[arg-type]
            if data.get("done"):
                return
            stage_raw = str(data.get("stage") or "importing")
            current = int(data.get("current") or 0)
            # Keep progress text safe and free of archive internals on the phone port
            if stage_raw == "detect":
                safe_msg = "Определяем формат экспорта…"
            elif stage_raw == "parse":
                safe_msg = (
                    f"Читаем экспорт: обработано {current} сообщений…"
                    if current > 0
                    else "Читаем файл экспорта…"
                )
            else:
                safe_msg = (
                    f"Импортируем в архив: обработано {current} сообщений…"
                    if current > 0
                    else "Импортируем в архив…"
                )

            with self._lock:
                rec = self._uploads.get(record_id)
                if rec is not None and not rec.done:
                    rec.stage = "importing"
                    rec.message = safe_msg

        def _worker() -> None:
            summary: dict[str, Any] | None = None
            error_msg: str | None = None
            final_msg = ""
            try:
                summary = import_export(
                    self._db,
                    self._media_store,
                    input_path,
                    progress_cb=_on_progress,
                )
                added = int(summary.get("added", 0))
                dups = int(summary.get("duplicates", 0))
                chats_n = int(summary.get("chats", 0))
                final_msg = (
                    f"Готово! Добавлено {added} сообщений, пропущено {dups} дублей "
                    f"(чатов: {chats_n})."
                )
            except ExportFormatError as exc:
                error_msg = exc.user_message
                final_msg = exc.user_message
            except Exception as exc:
                error_msg = f"Ошибка при импорте: {exc}"
                final_msg = error_msg
            finally:
                for d in cleanup_dirs:
                    shutil.rmtree(safe_fs_path(d), ignore_errors=True)
                # Clean up empty parent session dir if server already stopped
                with self._lock:
                    active_now = self._active
                if not active_now:
                    for d in cleanup_dirs:
                        parent = d.parent
                        try:
                            if parent.exists() and parent.parent == self._temp_root and not any(parent.iterdir()):
                                shutil.rmtree(safe_fs_path(parent), ignore_errors=True)
                        except OSError:
                            pass

            if summary is not None and self._on_import_complete is not None:
                try:
                    self._on_import_complete(summary)
                except Exception:
                    pass

            with self._lock:
                rec = self._uploads.get(record_id)
                if rec is not None:
                    rec.importing = False
                    rec.done = True
                    rec.percent = 100
                    if summary is not None:
                        rec.stage = "done"
                        rec.error = None
                        rec.result = summary
                        rec.message = final_msg
                    else:
                        rec.stage = "error"
                        rec.error = error_msg or "Ошибка при импорте."
                        rec.message = final_msg

        worker = threading.Thread(
            target=_worker,
            name=f"chatbk-phone-import-{record_id}",
            daemon=True,
        )
        with self._lock:
            self._import_threads = [t for t in self._import_threads if t.is_alive()]
            self._import_threads.append(worker)
        worker.start()

    def _get_phone_upload_status(self, upload_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._uploads.get(upload_id)
            if rec is None:
                return None
            if rec.alias_to is not None:
                aliased = self._uploads.get(rec.alias_to)
                if aliased is not None:
                    rec = aliased
            return rec.to_phone_status_dict()
