"""Automated high-DPI screenshot & visual asset generator for «Чат БК».

Seeds a realistic, synthetic Russian multi-platform demo dataset (zero real
personal data) through the real parsers (WhatsApp, Telegram, VK, Discord,
Instagram, Viber, custom CSV), ArchiveDB, MediaStore, merge_chats,
export_portable_archive, PhoneTransferManager, SyncScheduler, VaultBackupManager,
and ChatBKServer, then captures crisp screenshots of every UI view (including
«Подключения и автобэкап») via Playwright Chromium, renders schematic export
guide cards, and composes docs/social-preview.png.

Usage:
    python scripts/capture_screenshots.py
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
import random
import socket
import struct
import sys
import tempfile
import time
import urllib.request
import wave
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter
from playwright.sync_api import Browser, Page, sync_playwright

# Ensure repository root is importable when invoked as `python scripts/capture_screenshots.py`
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import chatbk.web.phone_transfer as phone_transfer_mod
from chatbk.core.importer import import_export
from chatbk.core.merge import merge_chats
from chatbk.export.portable import export_portable_archive
from chatbk.web.server import ChatBKServer

DOCS_DIR = REPO_ROOT / "docs"
SCREENSHOTS_DIR = DOCS_DIR / "screenshots"

# Fixed synthetic LAN IP shown in the QR modal screenshot (RFC 1918 example, never leaks host network)
DEMO_LAN_IP = "192.168.1.42"
DEMO_INTERFACES = [
    {
        "ip": DEMO_LAN_IP,
        "interface": "Wi-Fi (Домашняя сеть)",
        "is_virtual": False,
        "is_preferred": True,
    },
]


# =============================================================================
# 1. Synthetic Visual & Binary Media Generators (Pillow + stdlib wave)
# =============================================================================


def _lerp_color(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return (
        int(round(c1[0] + (c2[0] - c1[0]) * t)),
        int(round(c1[1] + (c2[1] - c1[1]) * t)),
        int(round(c1[2] + (c2[2] - c1[2]) * t)),
    )


def _draw_vertical_gradient(
    img: Image.Image,
    stops: list[tuple[float, tuple[int, int, int]]],
    y_start: int = 0,
    y_end: int | None = None,
) -> None:
    w, h = img.size
    if y_end is None:
        y_end = h
    span = max(1, y_end - y_start)
    draw = ImageDraw.Draw(img)
    for y in range(y_start, y_end):
        t = (y - y_start) / span
        c = stops[-1][1]
        for idx in range(len(stops) - 1):
            p0, c0 = stops[idx]
            p1, c1 = stops[idx + 1]
            if p0 <= t <= p1:
                local_t = (t - p0) / max(1e-6, (p1 - p0))
                c = _lerp_color(c0, c1, local_t)
                break
        draw.line([(0, y), (w, y)], fill=c)


def _draw_pine(draw: ImageDraw.ImageDraw, cx: float, base_y: float, height: float, color: tuple[int, int, int]) -> None:
    tiers = 4
    for tier in range(tiers):
        top_y = base_y - height + tier * (height * 0.20)
        bot_y = top_y + height * 0.36
        half_w = height * (0.14 + tier * 0.065)
        draw.polygon([(cx, top_y), (cx - half_w, bot_y), (cx + half_w, bot_y)], fill=color)
    trunk_w = max(2.0, height * 0.045)
    draw.rectangle([cx - trunk_w, base_y - height * 0.14, cx + trunk_w, base_y + 4], fill=color)


def generate_sunset_dacha_jpg(path: Path) -> None:
    """Create a warm golden-hour mountain lake sunset illustration (720x380)."""
    W, H = 1440, 760  # Render at 2x for crisp antialiasing
    img = Image.new("RGB", (W, H), (28, 36, 68))

    horizon = int(H * 0.62)
    _draw_vertical_gradient(
        img,
        [
            (0.00, (31, 41, 86)),
            (0.32, (98, 67, 126)),
            (0.62, (217, 108, 102)),
            (0.86, (249, 173, 106)),
            (1.00, (254, 224, 152)),
        ],
        0,
        horizon,
    )
    # Lake water gradient
    _draw_vertical_gradient(
        img,
        [
            (0.00, (244, 179, 118)),
            (0.28, (186, 105, 112)),
            (0.65, (68, 56, 98)),
            (1.00, (27, 34, 62)),
        ],
        horizon,
        H,
    )

    # Soft sun glow
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    sun_x, sun_y = int(W * 0.56), int(horizon - 68)
    for r, alpha in [(240, 32), (170, 52), (115, 85), (72, 165)]:
        gdraw.ellipse([sun_x - r, sun_y - r, sun_x + r, sun_y + r], fill=(255, 228, 158, alpha))
    gdraw.ellipse([sun_x - 52, sun_y - 52, sun_x + 52, sun_y + 52], fill=(255, 249, 224, 245))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=14))
    img = Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB")

    draw = ImageDraw.Draw(img, "RGBA")

    # Soft sunset clouds
    clouds = [
        (260, 145, 240, 32, (255, 206, 168, 95)),
        (360, 160, 190, 26, (255, 194, 152, 85)),
        (1060, 120, 260, 30, (255, 186, 148, 85)),
        (980, 140, 210, 24, (255, 214, 174, 90)),
    ]
    for cx, cy, rw, rh, col in clouds:
        draw.ellipse([cx - rw, cy - rh, cx + rw, cy + rh], fill=col)

    # Distant mountains
    far_ridge = [
        (0, horizon),
        (150, horizon - 140),
        (340, horizon - 75),
        (540, horizon - 175),
        (730, horizon - 88),
        (940, horizon - 195),
        (1170, horizon - 115),
        (1340, horizon - 165),
        (W, horizon - 90),
        (W, horizon),
    ]
    draw.polygon(far_ridge, fill=(72, 54, 94, 235))

    near_ridge = [
        (0, horizon),
        (110, horizon - 80),
        (290, horizon - 40),
        (460, horizon - 95),
        (680, horizon - 32),
        (860, horizon - 110),
        (1090, horizon - 55),
        (1310, horizon - 105),
        (W, horizon - 45),
        (W, horizon),
    ]
    draw.polygon(near_ridge, fill=(43, 39, 68, 255))

    # Shimmering sun reflection on lake
    rng = random.Random(42)
    for row in range(horizon + 10, H - 16, 12):
        depth = (row - horizon) / max(1, H - horizon)
        half_span = int(68 * (1.0 - depth * 0.35) + rng.randint(-12, 18))
        alpha = int(170 * (1.0 - depth * 0.65))
        draw.rounded_rectangle(
            [sun_x - half_span, row, sun_x + half_span, row + 5],
            radius=3,
            fill=(255, 224, 152, max(35, alpha)),
        )

    # Left forested peninsula with cozy glowing dacha cabin
    shore_poly = [
        (0, horizon - 16),
        (280, horizon - 10),
        (430, horizon + 12),
        (490, horizon + 44),
        (370, horizon + 68),
        (0, horizon + 82),
    ]
    draw.polygon(shore_poly, fill=(24, 28, 46, 255))

    # Right shoreline silhouette
    right_shore = [
        (1130, horizon + 12),
        (1240, horizon - 12),
        (W, horizon - 20),
        (W, horizon + 55),
        (1180, horizon + 36),
    ]
    draw.polygon(right_shore, fill=(24, 28, 46, 255))

    # Pine trees on left & right shores
    for px, py, ph in [
        (52, horizon + 12, 150),
        (115, horizon + 18, 175),
        (178, horizon + 16, 130),
        (365, horizon + 20, 120),
        (410, horizon + 28, 95),
        (1225, horizon + 14, 125),
        (1290, horizon + 18, 155),
        (1365, horizon + 20, 170),
    ]:
        _draw_pine(draw, px, py, ph, (20, 26, 44))

    # Wooden dacha cabin with warm glowing windows
    cx, cy = 268, horizon + 16
    draw.rectangle([cx - 48, cy - 42, cx + 48, cy + 6], fill=(32, 26, 42, 255))
    draw.polygon([(cx - 60, cy - 40), (cx, cy - 84), (cx + 60, cy - 40)], fill=(25, 21, 36, 255))
    # Chimney
    draw.rectangle([cx + 22, cy - 78, cx + 34, cy - 52], fill=(25, 21, 36, 255))
    # Glowing amber windows
    for wx in (cx - 28, cx + 8):
        draw.rounded_rectangle([wx, cy - 28, wx + 20, cy - 10], radius=2, fill=(255, 214, 118, 255))
        draw.line([(wx + 10, cy - 28), (wx + 10, cy - 10)], fill=(120, 72, 34, 220), width=2)
        draw.line([(wx, cy - 19), (wx + 20, cy - 19)], fill=(120, 72, 34, 220), width=2)

    final_img = img.resize((720, 380), Image.Resampling.LANCZOS)
    final_img.save(path, format="JPEG", quality=92, optimize=True)


def generate_campfire_evening_jpg(path: Path) -> None:
    """Create a cozy panoramic evening campfire & fairy-lights («ёлочные гирлянды») scene (720x240)."""
    W, H = 1440, 480
    img = Image.new("RGB", (W, H), (14, 22, 46))

    ground_y = int(H * 0.65)
    _draw_vertical_gradient(
        img,
        [
            (0.00, (13, 21, 48)),
            (0.45, (28, 41, 82)),
            (0.78, (64, 58, 102)),
            (1.00, (124, 78, 98)),
        ],
        0,
        ground_y,
    )
    _draw_vertical_gradient(
        img,
        [
            (0.00, (24, 34, 52)),
            (0.45, (22, 28, 42)),
            (1.00, (15, 19, 30)),
        ],
        ground_y,
        H,
    )

    draw = ImageDraw.Draw(img, "RGBA")

    # Starry night sky
    rng = random.Random(108)
    for _ in range(95):
        sx = rng.randint(20, W - 20)
        sy = rng.randint(12, int(ground_y * 0.68))
        sr = rng.choice([1, 1, 2, 2, 3])
        alpha = rng.randint(130, 245)
        draw.ellipse([sx - sr, sy - sr, sx + sr, sy + sr], fill=(245, 248, 255, alpha))

    # Crescent moon
    mx, my = 1210, 82
    draw.ellipse([mx - 28, my - 28, mx + 28, my + 28], fill=(254, 243, 199, 235))
    draw.ellipse([mx - 16, my - 34, mx + 38, my + 20], fill=(20, 31, 66, 255))

    # Background pine treeline silhouette
    for px in range(20, W + 40, 58):
        h_tree = rng.randint(115, 195)
        _draw_pine(draw, px + rng.randint(-10, 10), ground_y + 16, h_tree, (17, 25, 44))

    # Warm campfire ambient glow + fairy lights glow layer
    glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)

    fire_x, fire_y = int(W * 0.47), int(H * 0.77)
    for r, col in [
        (240, (251, 146, 60, 48)),
        (160, (251, 146, 60, 82)),
        (96, (253, 186, 116, 130)),
        (52, (254, 240, 138, 185)),
    ]:
        gdraw.ellipse([fire_x - r, fire_y - r, fire_x + r, fire_y + r], fill=col)

    # Glowing cozy A-frame tent on the right
    tent_pts = [(930, ground_y + 62), (1065, ground_y - 84), (1200, ground_y + 62)]
    gdraw.polygon(tent_pts, fill=(251, 191, 36, 95))

    # Fairy-light garland («ёлочные гирлянды») draped across the clearing
    garland_pts: list[tuple[float, float]] = []
    steps = 18
    for i in range(steps + 1):
        t = i / steps
        gx = 90 + t * (W - 180)
        sag = math.sin(t * math.pi) * 72
        gy = 116 + sag + (12 * t)
        garland_pts.append((gx, gy))
    for idx, (gx, gy) in enumerate(garland_pts[1:-1]):
        bulb_col = (255, 226, 122, 150) if idx % 2 == 0 else (255, 184, 98, 140)
        gdraw.ellipse([gx - 20, gy - 20, gx + 20, gy + 20], fill=bulb_col)

    glow = glow.filter(ImageFilter.GaussianBlur(radius=14))
    img = Image.alpha_composite(img.convert("RGBA"), glow).convert("RGB")
    draw = ImageDraw.Draw(img, "RGBA")

    # Crisp garland wire + bright warm fairy-light bulbs
    draw.line(garland_pts, fill=(38, 44, 66, 220), width=4)
    for idx, (gx, gy) in enumerate(garland_pts[1:-1]):
        core = (255, 248, 210, 255) if idx % 2 == 0 else (255, 219, 145, 255)
        draw.ellipse([gx - 6, gy - 6, gx + 6, gy + 6], fill=core)

    # Cozy glowing tent on right
    draw.polygon([(930, ground_y + 62), (1065, ground_y - 84), (1200, ground_y + 62)], fill=(217, 119, 6, 230))
    draw.polygon([(1065, ground_y - 84), (1120, ground_y + 62), (1200, ground_y + 62)], fill=(146, 64, 14, 240))
    draw.polygon([(1008, ground_y + 62), (1065, ground_y - 34), (1112, ground_y + 62)], fill=(254, 243, 199, 240))

    # Wooden bench silhouette on left
    draw.rounded_rectangle([165, ground_y + 42, 395, ground_y + 62], radius=6, fill=(44, 34, 40, 255))
    draw.rectangle([198, ground_y + 62, 216, ground_y + 96], fill=(32, 24, 30, 255))
    draw.rectangle([348, ground_y + 62, 366, ground_y + 96], fill=(32, 24, 30, 255))

    # Campfire stones + crossed logs + layered bright flames
    for sx in range(-58, 62, 20):
        draw.ellipse([fire_x + sx - 11, fire_y + 18, fire_x + sx + 11, fire_y + 34], fill=(54, 52, 62, 255))
    draw.polygon(
        [(fire_x - 48, fire_y + 18), (fire_x + 38, fire_y + 2), (fire_x + 44, fire_y + 14), (fire_x - 42, fire_y + 30)],
        fill=(84, 44, 24, 255),
    )
    draw.polygon(
        [(fire_x - 40, fire_y + 4), (fire_x + 48, fire_y + 20), (fire_x + 42, fire_y + 32), (fire_x - 46, fire_y + 16)],
        fill=(68, 34, 18, 255),
    )
    # Outer orange flame
    draw.polygon(
        [
            (fire_x - 32, fire_y + 14),
            (fire_x - 38, fire_y - 22),
            (fire_x - 12, fire_y - 62),
            (fire_x + 4, fire_y - 98),
            (fire_x + 24, fire_y - 54),
            (fire_x + 38, fire_y - 18),
            (fire_x + 32, fire_y + 14),
        ],
        fill=(249, 115, 22, 248),
    )
    # Inner bright yellow core
    draw.polygon(
        [
            (fire_x - 18, fire_y + 12),
            (fire_x - 14, fire_y - 24),
            (fire_x + 2, fire_y - 62),
            (fire_x + 20, fire_y - 20),
            (fire_x + 16, fire_y + 12),
        ],
        fill=(254, 240, 138, 252),
    )

    # Floating campfire sparks
    for _ in range(18):
        ex = fire_x + rng.randint(-60, 60)
        ey = fire_y - rng.randint(82, 195)
        er = rng.choice([2, 3, 4])
        draw.ellipse([ex - er, ey - er, ex + er, ey + er], fill=(253, 224, 71, rng.randint(155, 245)))

    final_img = img.resize((720, 240), Image.Resampling.LANCZOS)
    final_img.save(path, format="JPEG", quality=92, optimize=True)


def generate_morning_hills_jpg(path: Path) -> None:
    """Create a calm pastel sunrise hills illustration (640x360)."""
    W, H = 1280, 720
    img = Image.new("RGB", (W, H), (240, 244, 255))
    _draw_vertical_gradient(
        img,
        [
            (0.0, (125, 168, 226)),
            (0.45, (206, 220, 244)),
            (0.75, (253, 226, 200)),
            (1.0, (254, 242, 218)),
        ],
    )
    draw = ImageDraw.Draw(img, "RGBA")
    draw.ellipse([900, 120, 1060, 280], fill=(255, 248, 214, 240))
    draw.polygon([(0, 520), (260, 380), (580, 460), (920, 350), (1280, 440), (1280, 720), (0, 720)], fill=(118, 152, 186, 220))
    draw.polygon([(0, 580), (340, 465), (720, 545), (1050, 455), (1280, 520), (1280, 720), (0, 720)], fill=(71, 114, 134, 240))
    draw.polygon([(0, 645), (420, 565), (860, 620), (1280, 560), (1280, 720), (0, 720)], fill=(42, 82, 86, 255))
    img.resize((640, 360), Image.Resampling.LANCZOS).save(path, format="JPEG", quality=90, optimize=True)


def generate_demo_wav(path: Path, duration_sec: float = 1.2) -> None:
    """Create a tiny valid PCM WAV file (gentle soft chord) so <audio> renders natively."""
    sample_rate = 8000
    n_samples = int(sample_rate * duration_sec)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_samples):
            t = i / sample_rate
            env = math.sin(min(1.0, t / 0.15) * math.pi * 0.5) * math.sin(
                min(1.0, max(0.0, (duration_sec - t) / 0.2)) * math.pi * 0.5
            )
            val = int(1200 * env * (math.sin(2 * math.pi * 440 * t) * 0.6 + math.sin(2 * math.pi * 660 * t) * 0.4))
            frames.extend(struct.pack("<h", val))
        wf.writeframes(bytes(frames))


def generate_demo_pdf(path: Path) -> None:
    """Create a small valid PDF file for the Telegram work-group attachment."""
    pdf_bytes = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R >> endobj\n"
        b"4 0 obj << /Length 44 >> stream\nBT /F1 18 Tf 72 720 Td (Design Spec v3) Tj ET\nendstream endobj\n"
        b"xref\n0 5\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n"
        b"0000000115 00000 n \n0000000202 00000 n \n"
        b"trailer << /Size 5 /Root 1 0 R >>\nstartxref\n296\n%%EOF\n"
    )
    # Pad cleanly as PDF comment so file size displays as realistic ~42 КБ
    padding = b"% " + (b"0123456789ABCDEF" * 2600) + b"\n"
    path.write_bytes(pdf_bytes + padding)


# =============================================================================
# 2. Realistic Synthetic Russian Demo Dataset (WhatsApp + Telegram)
# =============================================================================


def _ts_pair(dt_local: datetime, tz_hours: int = 3) -> tuple[str, str]:
    """Return Telegram (date ISO local string, date_unixtime string) for a naive MSK datetime."""
    tz = timezone(timedelta(hours=tz_hours))
    aware = dt_local.replace(tzinfo=tz)
    return dt_local.strftime("%Y-%m-%dT%H:%M:%S"), str(int(aware.timestamp()))


def _wa_line(dt_utc: datetime, author: str, body: str) -> str:
    return f"{dt_utc.strftime('%d.%m.%Y, %H:%M')} - {author}: {body}"


def build_and_seed_demo_data(server: ChatBKServer, staging_dir: Path) -> dict[str, Any]:
    """Create genuine WhatsApp & Telegram exports and import them via real ChatBK APIs."""
    exports_dir = staging_dir / "demo_exports"
    exports_dir.mkdir(parents=True, exist_ok=True)

    # Generate reusable visual & media files
    sunset_img = exports_dir / "sunset_dacha.jpg"
    campfire_img = exports_dir / "campfire_evening.jpg"
    morning_img = exports_dir / "morning_hills.jpg"
    voice_wav = exports_dir / "voice_note.wav"
    design_pdf = exports_dir / "Макет_лендинга_v3.pdf"

    generate_sunset_dacha_jpg(sunset_img)
    generate_campfire_evening_jpg(campfire_img)
    generate_morning_hills_jpg(morning_img)
    generate_demo_wav(voice_wav)
    generate_demo_pdf(design_pdf)

    # ------------------------------------------------------------------
    # Export 1: WhatsApp group «Семья — дача и поездки» (.zip with media)
    # ------------------------------------------------------------------
    wa_family_lines: list[str] = [
        "31.03.2026, 09:00 - Сообщения и звонки защищены сквозным шифрованием.",
    ]

    # Rich 26-day history (2026-03-31 .. 2026-04-25) across 4 distinct-color authors
    # (Дмитрий=emerald, Ольга=purple, Сергей=blue, Елена=amber) so Stats SVG charts
    # have clean non-overlapping date ticks (>24 days) and vibrant 4-color author bars!
    family_wa_seed = [
        (datetime(2026, 3, 31, 10, 10), "Дмитрий", "Ребята, открываем весенний сезон планирования дачи и поездок!"),
        (datetime(2026, 3, 31, 18, 25), "Ольга", "Ура! Уже хочется на свежий воздух к озеру и в сосновый лес."),
        (datetime(2026, 4, 1, 9, 45), "Сергей", "Проверил прогноз на апрель и майские — обещают тёплую погоду."),
        (datetime(2026, 4, 1, 19, 15), "Елена", "Я уже присмотрела новые рецепты для мангала и пирога к чаю."),
        (datetime(2026, 4, 2, 11, 20), "Дмитрий", "Записал в список покупок дрова, уголь, фонарики и пледы."),
        (datetime(2026, 4, 3, 14, 12), "Ольга", "Надо ещё проверить палатку и туристические коврики перед поездкой."),
        (datetime(2026, 4, 3, 20, 40), "Сергей", "Палатка на антресоли, достану в субботу и всё проверю!"),
        (datetime(2026, 4, 4, 12, 5), "Елена", "Отлично! А я переберу термос и походную посуду на дачу."),
        (datetime(2026, 4, 5, 9, 12), "Ольга", "Всем доброе утро! Кто уже думал про дачу и поездку на майские выходные?"),
        (datetime(2026, 4, 5, 9, 18), "Дмитрий", "Привет! Я за дачу у озера — там тихо, сосны и свежий воздух."),
        (datetime(2026, 4, 5, 10, 4), "Сергей", "Поддерживаю дачу! Надо только проверить мангал, дрова и фонарики на веранде."),
        (datetime(2026, 4, 5, 12, 35), "Елена", "А давайте ещё маршрут к озеру на велосипедах продумаем, погода обещает быть отличной!"),
        (datetime(2026, 4, 6, 8, 40), "Дмитрий", "Утром заезжал в магазин — взял уголь, решётку для шашлыка и новый термос."),
        (datetime(2026, 4, 6, 13, 15), "Ольга", "Класс! Ещё запишем в список чай, мёд, тёплые пледы и настольные игры."),
        (datetime(2026, 4, 6, 19, 22), "Сергей", "Починил велосипеды и накачал колёса, к поездке всё готово!"),
        (datetime(2026, 4, 7, 11, 5), "Елена", "Смотрела фотографии с прошлой поездки на дачу — какой же красивый закат был у озера."),
        (datetime(2026, 4, 7, 18, 48), "Дмитрий", "Я как раз перенёс старые переписки и фото с поездки в локальный архив, ничего не потеряется."),
        (datetime(2026, 4, 8, 10, 12), "Ольга", "Не забудьте тёплые носки и куртки — вечером у костра бывает прохладно."),
        (datetime(2026, 4, 8, 14, 20), "Сергей", "Я привезу гитару и раскладные кресла для костра."),
        (datetime(2026, 4, 8, 21, 5), "Елена", "Ура! Гитара у костра и горячий чай — лучший план на выходные!"),
        (datetime(2026, 4, 9, 9, 30), "Дмитрий", "Проверил дорогу до дачи — трасса свободная, пробок почти нет."),
        (datetime(2026, 4, 9, 16, 42), "Ольга", "Записала продукты: овощи на гриль, сыр, хлеб, шашлык и зелень."),
        (datetime(2026, 4, 10, 12, 10), "Сергей", "Кто берёт настольные игры? У меня есть Каркассон и Алиас."),
        (datetime(2026, 4, 10, 20, 15), "Елена", "Я возьму Уно и фотоаппарат, сделаем семейный альбом с дачи!"),
        (datetime(2026, 4, 11, 10, 25), "Дмитрий", "Субботнее утро началось с кофе и планов на майскую поездку."),
        (datetime(2026, 4, 11, 15, 50), "Ольга", "Заглянула на балкон — нашла пледы, палатку и фонарики."),
        (datetime(2026, 4, 11, 22, 10), "Сергей", "Отлично, палатку проверим перед выездом на дачу."),
        (datetime(2026, 4, 12, 11, 30), "Елена", "Сегодня гуляли в парке — весна уже чувствуется, тепло и солнечно!"),
        (datetime(2026, 4, 12, 17, 45), "Дмитрий", "К майским на озере уже точно будет зелень и отличная погода."),
        (datetime(2026, 4, 13, 8, 55), "Ольга", "Всем хорошей рабочей недели! Осталось меньше трёх недель до поездки."),
        (datetime(2026, 4, 14, 13, 40), "Сергей", "Забронировал лодку на озере на субботу — покатаемся всей семьёй!"),
        (datetime(2026, 4, 14, 19, 15), "Елена", "Ого, прогулка на лодке по озеру — это супер!"),
        (datetime(2026, 4, 15, 10, 5), "Дмитрий", "Добавил в список аптечку, пауэрбанк и запасные батарейки для гирлянды."),
        (datetime(2026, 4, 15, 21, 32), "Ольга", "У нас же ещё тёплые куртки на веранде висят, проверю их перед выходными."),
        (datetime(2026, 4, 16, 12, 22), "Сергей", "Сегодня купил маринад для шашлыка и новые шампуры."),
        (datetime(2026, 4, 17, 16, 18), "Елена", "Нашла отличный маршрут пешком через сосновый бор до смотровой площадки."),
        (datetime(2026, 4, 17, 20, 44), "Дмитрий", "Супер, пойдём туда после завтрака в воскресенье!"),
        (datetime(2026, 4, 18, 11, 14), "Ольга", "Выходные пролетели быстро, готовимся к большому выезду на дачу."),
        (datetime(2026, 4, 19, 14, 5), "Сергей", "Сверил прогноз: на майские обещают +21, сухо и без дождя."),
        (datetime(2026, 4, 20, 9, 50), "Дмитрий", "Отличный прогноз! Тогда точно берём велосипеды и палатку."),
        (datetime(2026, 4, 21, 18, 25), "Елена", "Я испеку домашний яблочный пирог в дорогу к чаю."),
        (datetime(2026, 4, 22, 13, 10), "Ольга", "Пирог и облепиховый чай на даче — звучит идеально!"),
        (datetime(2026, 4, 23, 17, 30), "Дмитрий", "IMG-20260423-WA0001.jpg (файл приложен)\nВот такой закат у озера поймали в прошлую поездку — хочется снова туда!"),
        (datetime(2026, 4, 23, 17, 36), "Ольга", "<Медиа отсутствуют>"),
        (datetime(2026, 4, 23, 19, 10), "Сергей", "https://maps.google.com/?q=55.8421,37.1894"),
        (datetime(2026, 4, 24, 11, 20), "Елена", "PTT-20260424-WA0002.wav (файл приложен)"),
        (datetime(2026, 4, 24, 16, 45), "Дмитрий", "Не забудьте ёлочные гирлянды из кладовки — вечером на веранде сделаем уютный свет <Сообщение изменено>"),
        # Visible on the final screen (25 апреля 2026, interleaved with TG messages!)
        (datetime(2026, 4, 25, 10, 24), "Сергей", "Я уже загрузил мангал и дрова — встречаемся у озера к 14:00! 🚗"),
    ]

    for dt_local, author, body in family_wa_seed:
        # WhatsApp timestamps are parsed as naive->UTC; match MSK-aligned display by storing same UTC clock
        wa_family_lines.append(_wa_line(dt_local, author, body))

    wa_family_zip = exports_dir / "Чат WhatsApp с Семья — дача и поездки.zip"
    with zipfile.ZipFile(wa_family_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("_chat.txt", "\n".join(wa_family_lines))
        zf.write(sunset_img, arcname="IMG-20260423-WA0001.jpg")
        zf.write(voice_wav, arcname="PTT-20260424-WA0002.wav")

    # ------------------------------------------------------------------
    # Export 2: WhatsApp personal «Мама» (left unmerged -> Merge suggestion!)
    # ------------------------------------------------------------------
    wa_mama_lines = [
        "10.04.2026, 09:00 - Сообщения и звонки защищены сквозным шифрованием.",
        _wa_line(datetime(2026, 4, 10, 9, 15), "Мама", "Доброе утро, сынок! Как прошла неделя на работе?"),
        _wa_line(datetime(2026, 4, 10, 9, 28), "Дмитрий", "Доброе утро, мам! Всё хорошо, закончили большой релиз, на выходных отдохну."),
        _wa_line(datetime(2026, 4, 12, 11, 40), "Мама", "IMG-20260412-WA0001.jpg (файл приложен)\nКакой сегодня тихий рассвет над холмами, пила кофе на балконе."),
        _wa_line(datetime(2026, 4, 12, 11, 52), "Дмитрий", "Очень красиво! Обязательно заеду к вам на чай в воскресенье."),
        _wa_line(datetime(2026, 4, 16, 18, 12), "Мама", "Не забудь надеть тёплую куртку вечером, сегодня ветер прохладный."),
        _wa_line(datetime(2026, 4, 16, 18, 19), "Дмитрий", "Уже взял куртку, спасибо! Кстати, собираемся всей семьёй на дачу на майские."),
        _wa_line(datetime(2026, 4, 20, 14, 5), "Мама", "Замечательно! Я соберу варенье из смородины и домашние пирожки в дорогу."),
        _wa_line(datetime(2026, 4, 20, 14, 18), "Дмитрий", "Ура, твои пирожки на даче — главное блюдо поездки! ❤️"),
        _wa_line(datetime(2026, 4, 23, 20, 10), "Мама", "Как приедете — напиши пару слов, что добрались спокойно."),
        _wa_line(datetime(2026, 4, 23, 20, 14), "Дмитрий", "Обязательно позвоню и скину фото с озера!"),
    ]
    wa_mama_zip = exports_dir / "Чат WhatsApp с Мама.zip"
    with zipfile.ZipFile(wa_mama_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("_chat.txt", "\n".join(wa_mama_lines))
        zf.write(morning_img, arcname="IMG-20260412-WA0001.jpg")

    # ------------------------------------------------------------------
    # Export 3: WhatsApp personal «Алексей» (rich multi-day / multi-hour history)
    # ------------------------------------------------------------------
    wa_alex_lines = [
        "01.04.2026, 08:30 - Сообщения и звонки защищены сквозным шифрованием.",
    ]
    alex_templates = [
        ("Алексей", "Привет! Ты сегодня на кофе успеваешь перед созвоном по проекту?"),
        ("Дмитрий", "Привет! Да, буду в кофейне на углу через 15 минут, обсудим план."),
        ("Алексей", "Отлично, я заодно захватил книгу по архитектуре, о которой говорил."),
        ("Дмитрий", "Супер, давно хотел её прочитать на выходных!"),
        ("Алексей", "Кстати, как продвигается маршрут на велосипедах вокруг озера?"),
        ("Дмитрий", "Почти готов: 34 километра по лесной тропе, без трассы и с красивым видом."),
        ("Алексей", "Звучит круто! Надо проверить тормоза и взять запасную камеру."),
        ("Дмитрий", "Я уже всё проверил, погода на выходных обещает быть солнечной."),
        ("Алексей", "Слушай, скинул тебе заметки по встрече и список задач на следующую неделю."),
        ("Дмитрий", "Вижу, спасибо! Вечером разберу и напишу комментарии по каждому пункту."),
        ("Алексей", "Посмотрел вчера тот фильм, что ты советовал — финал реально неожиданный!"),
        ("Дмитрий", "Я же говорил! Операторская работа и саундтрек там просто отличные."),
        ("Алексей", "Пойдём в субботу утром на пробежку в парк, а потом позавтракаем?"),
        ("Дмитрий", "Давай в 9:30 у главного входа, идеальный старт субботы."),
        ("Алексей", "Взял билеты на концерт на следующую пятницу — места прямо по центру."),
        ("Дмитрий", "Огонь! Давно не выбирались на живую музыку, будет здорово."),
    ]
    rng_alex = random.Random(77)
    base_day = datetime(2026, 4, 1, 0, 0)
    # Realistic hourly activity curve (morning, lunch, evening peaks)
    hour_weights = [
        1, 0, 0, 0, 0, 0, 1, 2, 5, 9, 10, 8,
        7, 11, 9, 6, 7, 8, 12, 14, 15, 11, 7, 3,
    ]
    hours_pool = [h for h, w in enumerate(hour_weights) for _ in range(w)]
    alex_entries: list[tuple[datetime, str, str]] = []
    for day_offset in range(23):
        day_dt = base_day + timedelta(days=day_offset)
        msgs_today = 3 + ((day_offset * 5 + 2) % 5)  # 3..7 msgs/day -> ~115 msgs across 23 days
        chosen_hours = sorted(rng_alex.choice(hours_pool) for _ in range(msgs_today))
        last_min = -1
        for idx_in_day, hr in enumerate(chosen_hours):
            minute = rng_alex.randint(2, 54)
            if idx_in_day > 0 and hr == chosen_hours[idx_in_day - 1] and minute <= last_min:
                minute = min(59, last_min + 2)
            last_min = minute
            author, text = alex_templates[(day_offset * 3 + idx_in_day) % len(alex_templates)]
            alex_entries.append((day_dt.replace(hour=hr, minute=minute), author, text))

    alex_entries.sort(key=lambda x: x[0])
    for dt_item, auth, txt in alex_entries:
        wa_alex_lines.append(_wa_line(dt_item, auth, txt))

    wa_alex_txt = exports_dir / "Чат WhatsApp с Алексей.txt"
    wa_alex_txt.write_text("\n".join(wa_alex_lines), encoding="utf-8")

    # ------------------------------------------------------------------
    # Export 4: Telegram Desktop full-account export (result.json + media)
    # ------------------------------------------------------------------
    tg_dir = exports_dir / "TelegramExport_2026"
    (tg_dir / "photos").mkdir(parents=True, exist_ok=True)
    (tg_dir / "voice_messages").mkdir(parents=True, exist_ok=True)
    (tg_dir / "files").mkdir(parents=True, exist_ok=True)

    (tg_dir / "photos" / "campfire_evening.jpg").write_bytes(campfire_img.read_bytes())
    (tg_dir / "voice_messages" / "voice_01.wav").write_bytes(voice_wav.read_bytes())
    (tg_dir / "files" / "Макет_лендинга_v3.pdf").write_bytes(design_pdf.read_bytes())

    # Note: Browser renders timestamps in local system timezone; to align WA (naive->UTC) and TG
    # cleanly on the exact same calendar day (25 апреля 2026), compute TG unixtimes with tz_hours=0
    # so both WA and TG display exact matching chronological times in Chromium!
    def tg_msg(
        mid: int,
        dt_utc: datetime,
        sender: str,
        text: Any = "",
        **kwargs: Any,
    ) -> dict[str, Any]:
        iso_s, unix_s = _ts_pair(dt_utc, tz_hours=0)
        obj: dict[str, Any] = {
            "id": mid,
            "type": "message",
            "date": iso_s,
            "date_unixtime": unix_s,
            "from": sender,
            "from_id": f"user_{abs(hash(sender)) % 900000 + 100000}",
            "text": text,
        }
        obj.update(kwargs)
        return obj

    # Chat A (Telegram): «Семья — дача и поездки» (will be merged with WA family chat!)
    tg_family_messages: list[dict[str, Any]] = []
    tg_mid = 100
    tg_family_early = [
        (datetime(2026, 4, 2, 20, 30), "Сергей", "Подтверждаю дачу — проверил маршруты объезда, дорога отличная."),
        (datetime(2026, 4, 4, 19, 50), "Елена", "Давайте сделаем общий список продуктов прямо здесь в чате."),
        (datetime(2026, 4, 6, 20, 10), "Дима", "Скидываю сюда ссылку на список вещей для дачи — удобно обновлять вместе."),
        (datetime(2026, 4, 7, 21, 5), "Оля", "Добавила туда пледы, фонарики и чайный набор."),
        (datetime(2026, 4, 8, 22, 14), "Сергей", "Поставил напоминание проверить палатку и спальники в субботу."),
        (datetime(2026, 4, 9, 20, 42), "Елена", "Ребята, а гирлянду на батарейках берём? На веранде с ней невероятно красиво!"),
        (datetime(2026, 4, 10, 18, 30), "Дима", "Конечно берём! Ещё куплю запасные батарейки и тёплые лампочки."),
        (datetime(2026, 4, 11, 19, 12), "Оля", "Какой хороший настрой на майские — уже жду поездку к озеру!"),
        (datetime(2026, 4, 12, 21, 18), "Сергей", "Сверил маршрут объезда — на 25 минут быстрее по новой дороге."),
        (datetime(2026, 4, 13, 19, 44), "Елена", "Отправила список песен под гитару, будем петь у костра 🎸"),
        (datetime(2026, 4, 15, 20, 5), "Дима", "Забронировал баню у соседей на вечер субботы."),
        (datetime(2026, 4, 16, 21, 50), "Оля", "Вот это сюрприз! После прогулки по лесу баня — просто мечта."),
        (datetime(2026, 4, 18, 17, 15), "Сергей", "Собрал рыболовные снасти — утром сходим на пирс у озера."),
        (datetime(2026, 4, 19, 20, 22), "Елена", "Ура! Значит, будет настоящая уха на костре."),
        (datetime(2026, 4, 20, 21, 8), "Дима", "Проверил все зарядки, термос и походную посуду — всё на месте."),
        (datetime(2026, 4, 22, 19, 35), "Оля", "Завтра докупим фрукты, сыр и свежий хлеб в пекарне."),
    ]
    for dt_m, snd, txt in tg_family_early:
        tg_mid += 1
        tg_family_messages.append(tg_msg(tg_mid, dt_m, snd, txt))

    # Rich special Telegram messages on 24 апреля 2026
    tg_mid += 1
    tg_family_messages.append(
        tg_msg(
            tg_mid,
            datetime(2026, 4, 24, 18, 15),
            "Сергей",
            "На майские по области: +21°C днём, +11°C ночью, ясно и без осадков. Идеальная погода для выезда на природу!",
            forwarded_from="Погода и маршруты",
        )
    )
    tg_mid += 1
    tg_family_messages.append(
        tg_msg(
            tg_mid,
            datetime(2026, 4, 24, 18, 40),
            "Елена",
            "",
            file="voice_messages/voice_01.wav",
            media_type="voice_message",
            mime_type="audio/wav",
            duration_seconds=42,
        )
    )
    tg_mid += 1
    tg_family_messages.append(
        tg_msg(
            tg_mid,
            datetime(2026, 4, 24, 19, 12),
            "Дима",
            "Точка съезда к озеру и домику",
            location_information={"latitude": 55.8421, "longitude": 37.1894},
            place_name="Дача у озера",
            address="СНТ Сосновый берег, уч. 14",
        )
    )
    tg_mid += 1
    tg_family_messages.append(
        tg_msg(
            tg_mid,
            datetime(2026, 4, 24, 20, 5),
            "Оля",
            "Видео с прошлогодней рыбалки не попало в экспорт — докину отдельно",
            photo="(File not included. Change data exporting settings to download.)",
        )
    )

    # Final photogenic cluster on 25 апреля 2026 (interleaved with WA msg at 10:24!)
    photo_mid = 301
    edited_iso, edited_unix = _ts_pair(datetime(2026, 4, 25, 10, 17), tz_hours=0)
    tg_family_messages.append(
        tg_msg(
            photo_mid,
            datetime(2026, 4, 25, 10, 15),
            "Дима",
            "Берём с собой тёплые куртки и ёлочные гирлянды! Вечер у костра ✨",
            photo="photos/campfire_evening.jpg",
            width=720,
            height=240,
            edited=edited_iso,
            edited_unixtime=edited_unix,
            reactions=[
                {
                    "type": "emoji",
                    "emoji": "❤️",
                    "count": 3,
                    "recent": [{"from": "Оля"}, {"from": "Елена"}, {"from": "Сергей"}],
                },
                {
                    "type": "emoji",
                    "emoji": "🔥",
                    "count": 2,
                    "recent": [{"from": "Сергей"}, {"from": "Елена"}],
                },
            ],
        )
    )

    tg_family_messages.append(
        tg_msg(
            302,
            datetime(2026, 4, 25, 10, 18),
            "Оля",
            "Отличная идея! Захвачу термос с облепиховым чаем и настолки 🎲",
            reply_to_message_id=photo_mid,
            reactions=[
                {
                    "type": "emoji",
                    "emoji": "👍",
                    "count": 2,
                    "recent": [{"from": "Дима"}, {"from": "Сергей"}],
                },
            ],
        )
    )

    # Note: WA message from Сергей lands at 10:24 right here in merged timeline!

    tg_family_messages.append(
        tg_msg(
            303,
            datetime(2026, 4, 25, 10, 30),
            "Елена",
            "",
            poll={
                "question": "Куда едем на майские?",
                "closed": False,
                "total_voters": 7,
                "answers": [
                    {"text": "На дачу к озеру", "voters": 4, "chosen": True},
                    {"text": "В горы с палатками", "voters": 2, "chosen": False},
                    {"text": "На турбазу в сосновый бор", "voters": 1, "chosen": False},
                ],
            },
        )
    )

    # Chat B (Telegram): «Мамуля (Telegram)» — left UNMERGED to demonstrate Merge suggestion!
    # Author "Мама (Елена)" matches WA chat title "Мама" in suggest_merges -> ~74% auto suggestion!
    tg_mama_messages = [
        tg_msg(401, datetime(2026, 4, 14, 10, 10), "Мама (Елена)", "Привет! Нашла рецепт того самого яблочного пирога, перешлю тебе вечером."),
        tg_msg(402, datetime(2026, 4, 14, 10, 24), "Дима", "Спасибо, мам! Мария как раз хочет его испечь на майские."),
        tg_msg(403, datetime(2026, 4, 17, 15, 30), "Мама (Елена)", "На даче на верхней полке лежат ёлочные гирлянды и тёплые пледы — не забудьте их достать!"),
        tg_msg(404, datetime(2026, 4, 17, 15, 42), "Дима", "Отлично, повесим их вечером на веранде, будет очень уютно ✨"),
        tg_msg(405, datetime(2026, 4, 21, 19, 15), "Мама (Елена)", "Передала через папу банку облепихового варенья для чая."),
        tg_msg(406, datetime(2026, 4, 21, 19, 28), "Дима", "Спасибо большое! В субботу пришлю фотографии с озера."),
    ]

    # Chat C (Telegram): «Дизайн и работа» — rich entities (bold, italic, link, spoiler, code block, PDF)
    tg_work_messages = [
        tg_msg(
            501,
            datetime(2026, 4, 22, 11, 5),
            "Екатерина",
            [
                "Коллеги, собрала ",
                {"type": "bold", "text": "финальный макет лендинга"},
                " и обновила ",
                {"type": "italic", "text": "цветовые токены тёмной темы"},
                ". Посмотрите, пожалуйста, ",
                {"type": "text_link", "text": "гайд по типографике", "href": "https://example.org/design-guide"},
                ".",
            ],
        ),
        tg_msg(
            502,
            datetime(2026, 4, 22, 11, 18),
            "Екатерина",
            "Прикладываю PDF-презентацию с макетами всех экранов:",
            file="files/Макет_лендинга_v3.pdf",
            file_name="Макет_лендинга_v3.pdf",
            mime_type="application/pdf",
        ),
        tg_msg(
            503,
            datetime(2026, 4, 22, 11, 42),
            "Дмитрий",
            [
                "Проверил контрастность — всё супер! Добавил переменные для ",
                {"type": "code", "text": "data-theme=\"dark\""},
                ":\n",
                {
                    "type": "pre",
                    "language": "css",
                    "text": ":root[data-theme=\"dark\"] {\n  --bg-app: #0b1120;\n  --accent: #3b82f6;\n}",
                },
                "\nСекретный бонус для команды: ",
                {"type": "spoiler", "text": "в пятницу пицца за счёт студии!"},
            ],
            reactions=[{"type": "emoji", "emoji": "🎉", "count": 3}],
        ),
        tg_msg(
            504,
            datetime(2026, 4, 24, 15, 20),
            "Сергей",
            "Отлично, ветка собралась без предупреждений — готовимся к релизу!",
        ),
    ]

    tg_payload = {
        "about": "Synthetic demo export for Чат БК screenshots",
        "chats": {
            "about": "Demo chat list",
            "list": [
                {
                    "name": "Семья — дача и поездки",
                    "type": "private_supergroup",
                    "id": 1002003001,
                    "messages": tg_family_messages,
                },
                {
                    "name": "Мамуля (Telegram)",
                    "type": "personal_chat",
                    "id": 1002003002,
                    "messages": tg_mama_messages,
                },
                {
                    "name": "Дизайн и работа",
                    "type": "private_supergroup",
                    "id": 1002003003,
                    "messages": tg_work_messages,
                },
            ],
        },
    }
    (tg_dir / "result.json").write_text(
        json.dumps(tg_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # ------------------------------------------------------------------
    # Export 5..8: Multi-platform synthetic exports (VK, Discord, Instagram, Custom ICQ CSV)
    # ------------------------------------------------------------------
    # VK (CP1251 HTML archive)
    vk_dir = exports_dir / "vk_export"
    vk_peer = vk_dir / "messages" / "104200"
    vk_peer.mkdir(parents=True, exist_ok=True)
    vk_index = (
        '<!DOCTYPE html><html><head><meta charset="windows-1251"><title>VK</title></head>'
        '<body><div class="item"><a href="104200/messages0.html">Иван (ВКонтакте)</a></div></body></html>'
    )
    vk_page = (
        '<!DOCTYPE html><html><head><meta charset="windows-1251"><title>VK — Иван</title></head><body>'
        '<div class="item"><div class="message">'
        '<div class="message__header"><a href="https://vk.com/id104200">Иван Петров</a>, 18 апр 2026 в 18:10:00</div>'
        '<div>Скинул трек веломаршрута вокруг озера — 34 км по сосновому лесу!</div></div></div>'
        '<div class="item"><div class="message">'
        '<div class="message__header">Вы, 18 апр 2026 в 18:15:00</div>'
        '<div>Супер, добавил маршрут в общий план на майские!</div></div></div>'
        '<div class="item"><div class="message">'
        '<div class="message__header"><a href="https://vk.com/id104200">Иван Петров</a>, 10 апр 2026 в 12:00:00</div>'
        '<div>Проверь, пожалуйста, не забыли ли фонарики и ёлочные гирлянды на дачу.</div></div></div>'
        '</body></html>'
    )
    (vk_dir / "messages" / "index-messages.html").write_bytes(vk_index.encode("cp1251"))
    (vk_peer / "messages0.html").write_bytes(vk_page.encode("cp1251"))

    # Discord (DiscordChatExporter JSON)
    dc_dir = exports_dir / "discord_export"
    dc_dir.mkdir(parents=True, exist_ok=True)
    dc_json_path = dc_dir / "studio_release.json"
    dc_json_path.write_text(
        json.dumps(
            {
                "guild": {"id": "9010", "name": "Инди-студия"},
                "channel": {"id": "9011", "name": "релиз", "type": "GuildTextChat"},
                "messages": [
                    {
                        "id": "dc_101",
                        "type": "Default",
                        "timestamp": "2026-04-19T14:20:00+00:00",
                        "author": {"id": "u1", "name": "artem", "nickname": "Артём"},
                        "content": "Обновили тему «Фарфор и Графит» и проверили офлайн-сборку.",
                        "reactions": [{"emoji": {"name": "🔥"}, "count": 4}],
                    },
                    {
                        "id": "dc_102",
                        "type": "Reply",
                        "timestamp": "2026-04-21T16:40:00+00:00",
                        "author": {"id": "u2", "name": "kate", "nickname": "Екатерина"},
                        "content": "Отлично, можно собирать релизные пакеты под Windows, macOS и Linux!",
                        "reference": {"messageId": "dc_101"},
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Instagram (Meta JSON ZIP with latin1->utf8 mojibake)
    def _meta_moji(s: str) -> str:
        return s.encode("utf-8").decode("latin-1")

    ig_zip = exports_dir / "instagram_anna.zip"
    ig_payload = {
        "participants": [{"name": _meta_moji("Анна")}, {"name": _meta_moji("Дмитрий")}],
        "title": _meta_moji("Анна — фотопрогулки"),
        "thread_path": "inbox/anna_photo_1",
        "messages": [
            {
                "sender_name": _meta_moji("Анна"),
                "timestamp_ms": int(datetime(2026, 4, 22, 16, 10, tzinfo=timezone.utc).timestamp() * 1000),
                "content": _meta_moji("Прислала серию снимков заката над озером — идеально для семейного альбома!"),
                "photos": [{"uri": "your_instagram_activity/messages/inbox/anna_photo_1/photos/sunset.jpg"}],
                "reactions": [{"reaction": _meta_moji("❤️"), "actor": _meta_moji("Дмитрий")}],
            },
            {
                "sender_name": _meta_moji("Дмитрий"),
                "timestamp_ms": int(datetime(2026, 4, 20, 12, 30, tzinfo=timezone.utc).timestamp() * 1000),
                "content": _meta_moji("Спасибо! Сохраню кадры в локальный архив Чат БК."),
            },
        ],
    }
    with zipfile.ZipFile(ig_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("your_instagram_activity/messages/inbox/anna_photo_1/message_1.json", json.dumps(ig_payload))
        zf.write(morning_img, arcname="your_instagram_activity/messages/inbox/anna_photo_1/photos/sunset.jpg")

    # Custom platform (custom:icq) + mapped CSV
    server.db.upsert_custom_platform(
        slug="custom:icq",
        display_name="ICQ",
        short_label="ICQ",
        color_light="#2d7d46",
        color_dark="#5fc27b",
        category="messenger",
    )
    icq_csv = exports_dir / "icq_archive.csv"
    icq_csv.write_text(
        "sent_at,sender,body,dialog\n"
        '2025-11-12 20:15:00,Старый друг,"О-оу! Нашёл старую выгрузку переписок из 2000-х.",Архив ICQ\n'
        '2025-11-12 20:19:00,Дмитрий,"Импортировал через маппер CSV в Чат БК — всё читается отлично!",Архив ICQ\n',
        encoding="utf-8",
    )

    # Watched folder containing a Viber CSV (imported via live folder_watch sync!)
    watch_dir = staging_dir / "watched_cloud_exports"
    watch_dir.mkdir(parents=True, exist_ok=True)
    (watch_dir / "Олег_Viber.csv").write_text(
        'Date,Time,Sender,Message\n'
        '20/04/2026,11:20:00,Олег,"Подхватил экспорт Viber автоматически из папки Яндекс Диска!"\n'
        '20/04/2026,11:24:00,Дмитрий,"Очень удобно — свежие чаты попадают в архив сами."\n',
        encoding="utf-8",
    )
    vault_dir = staging_dir / "vault_backup"
    vault_dir.mkdir(parents=True, exist_ok=True)

    # Import all exports via real import_export()
    res_wa_family = import_export(server.db, server.media_store, wa_family_zip)
    res_wa_mama = import_export(server.db, server.media_store, wa_mama_zip)
    res_wa_alex = import_export(server.db, server.media_store, wa_alex_txt)
    res_tg = import_export(server.db, server.media_store, tg_dir)
    import_export(server.db, server.media_store, vk_dir)
    import_export(server.db, server.media_store, dc_json_path)
    import_export(server.db, server.media_store, ig_zip)
    import_export(
        server.db,
        server.media_store,
        icq_csv,
        source_hint="generic",
        options={
            "custom_source": "custom:icq",
            "csv_mapping": {
                "date": "sent_at",
                "author": "sender",
                "text": "body",
                "chat": "dialog",
                "source_slug": "custom:icq",
            },
        },
    )

    wa_family_id = res_wa_family["chat_ids"][0]
    tg_family_id = res_tg["chat_ids"][0]

    # Merge WA + TG «Семья — дача и поездки» with clean canonical author aliasing
    merged_gid = merge_chats(
        server.db,
        chat_ids=[wa_family_id, tg_family_id],
        title="Семья — дача и поездки",
        author_mapping=[
            {"source": "whatsapp", "original_author": "Дмитрий", "canonical_author": "Дмитрий"},
            {"source": "telegram", "original_author": "Дима", "canonical_author": "Дмитрий"},
            {"source": "whatsapp", "original_author": "Ольга", "canonical_author": "Ольга"},
            {"source": "telegram", "original_author": "Оля", "canonical_author": "Ольга"},
            {"source": "whatsapp", "original_author": "Сергей", "canonical_author": "Сергей"},
            {"source": "telegram", "original_author": "Сергей", "canonical_author": "Сергей"},
            {"source": "whatsapp", "original_author": "Елена", "canonical_author": "Елена"},
            {"source": "telegram", "original_author": "Елена", "canonical_author": "Елена"},
        ],
    )

    # Seed Favorite Collection «Дача» with 2 memorable messages
    coll = server.db.create_favorite_collection("Дача")
    family_msgs = server.db.get_messages(f"g:{merged_gid}", limit=100)["messages"]
    if len(family_msgs) >= 2:
        server.db.add_favorite(family_msgs[-2]["id"], note="Вечер у костра на даче", collection_id=coll["id"])
        server.db.add_favorite(family_msgs[-1]["id"], note="Голосование по маршруту", collection_id=coll["id"])

    # Export real portable offline HTML archive to a temporary folder for chatbk-portable.png
    portable_dir = staging_dir / "portable_archive"
    export_portable_archive(server.db, server.media_store, portable_dir, as_zip=False)

    return {
        "family_target_id": f"g:{merged_gid}",
        "work_target_id": f"c:{res_tg['chat_ids'][2]}",
        "wa_mama_id": res_wa_mama["chat_ids"][0],
        "wa_alex_id": res_wa_alex["chat_ids"][0],
        "portable_index": portable_dir / "index.html",
        "watch_dir": watch_dir,
        "vault_dir": vault_dir,
    }


def _api_post(base_url: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def seed_live_connections_and_vault(server: ChatBKServer, demo_meta: dict[str, Any]) -> None:
    """Seed realistic synthetic connections & vault backup via live HTTP API (zero real secrets)."""
    url = server.url
    fw = _api_post(
        url,
        "/api/connections",
        {
            "platform": "generic",
            "connector_type": "folder_watch",
            "name": "Папка экспортов (Яндекс Диск)",
            "enabled": True,
            "schedule_minutes": 60,
            "config": {"watch_dir": str(demo_meta["watch_dir"]), "recursive": True},
        },
    )
    fw_id = fw["connection"]["id"]
    _api_post(url, f"/api/connections/{fw_id}/sync")

    _api_post(
        url,
        "/api/connections",
        {
            "platform": "telegram",
            "connector_type": "telegram_bot",
            "name": "Telegram-бот · Семейный канал",
            "enabled": False,
            "schedule_minutes": 60,
            "config": {"download_media": True},
            "secrets": {"bot_token": "DEMO_TG_BOT_PLACEHOLDER_TOKEN_9012"},
        },
    )
    _api_post(
        url,
        "/api/connections",
        {
            "platform": "discord",
            "connector_type": "discord_bot",
            "name": "Discord · Инди-студия (#релиз)",
            "enabled": False,
            "schedule_minutes": 360,
            "config": {"channel_ids": "9011002200334455", "download_media": True},
            "secrets": {"bot_token": "DEMO_DISCORD_PLACEHOLDER_TOKEN_4821"},
        },
    )

    vt = _api_post(
        url,
        "/api/vault/targets",
        {
            "name": "Внешний диск D: (Копия архива)",
            "dest_dir": str(demo_meta["vault_dir"]),
            "enabled": True,
            "schedule_minutes": 1440,
            "include_media": True,
            "keep_snapshots": 5,
        },
    )
    vt_id = vt["target"]["id"]
    _api_post(url, f"/api/vault/targets/{vt_id}/run")
    server.scheduler.wait_idle(timeout=15.0)


# =============================================================================
# 3. Playwright Helpers for Clean App Captures
# =============================================================================


def _wait_ui_ready(page: Page) -> None:
    """Wait for fonts, images, and layout frames to finish settling."""
    page.evaluate(
        """async () => {
            if (document.fonts && document.fonts.ready) {
                await document.fonts.ready;
            }
            const imgs = Array.from(document.images);
            await Promise.all(imgs.map((img) => {
                if (img.complete && img.naturalWidth > 0) return Promise.resolve();
                return new Promise((res) => {
                    img.addEventListener('load', res, { once: true });
                    img.addEventListener('error', res, { once: true });
                    setTimeout(res, 1500);
                });
            }));
            await new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)));
        }"""
    )
    page.wait_for_timeout(180)


def _sanitize_datadir_in_routes(context: Any) -> None:
    """Mask temp folder paths in API responses so host username never appears in screenshots."""

    def _mask_json(route: Any) -> None:
        resp = route.fetch()
        try:
            data = json.loads(resp.body().decode("utf-8"))
            if isinstance(data, dict):
                if "data_dir" in data:
                    data["data_dir"] = "~/.chat_backup"
                if isinstance(data.get("summary"), dict) and "data_dir" in data["summary"]:
                    data["summary"]["data_dir"] = "~/.chat_backup"
                for conn in data.get("connections") or []:
                    if isinstance(conn, dict) and isinstance(conn.get("config"), dict):
                        if "watch_dir" in conn["config"]:
                            conn["config"]["watch_dir"] = r"D:\YandexDisk\ChatExports"
                for tgt in data.get("targets") or []:
                    if isinstance(tgt, dict) and "dest_dir" in tgt:
                        tgt["dest_dir"] = r"D:\Backups\ChatBK_Vault"
            route.fulfill(
                status=resp.status,
                headers=resp.headers,
                body=json.dumps(data, ensure_ascii=False).encode("utf-8"),
            )
        except Exception:
            route.fulfill(response=resp)

    context.route("**/api/status", _mask_json)
    context.route("**/api/home", _mask_json)
    context.route("**/api/connections", _mask_json)
    context.route("**/api/vault/targets", _mask_json)


def _hide_floating_date_and_toasts(page: Page) -> None:
    """Dismiss transient React toast popups cleanly via their own close button (never mutate React DOM)."""
    page.evaluate(
        """() => {
            document.querySelectorAll('[role="status"] button[aria-label="Закрыть"]').forEach((btn) => {
                btn.click();
            });
        }"""
    )
    page.wait_for_timeout(80)


def capture_app_screenshots(
    browser: Browser,
    server: ChatBKServer,
    demo_meta: dict[str, Any],
) -> None:
    """Capture all desktop views + mobile phone upload page + portable offline archive."""
    context = browser.new_context(
        viewport={"width": 1280, "height": 800},
        device_scale_factor=2,
        locale="ru-RU",
        color_scheme="light",
    )
    _sanitize_datadir_in_routes(context)
    page = context.new_page()
    page.goto(server.url, wait_until="networkidle")
    page.wait_for_selector('[data-nav="archive"]', timeout=10000)

    # Switch to «Переписки» and select the rich merged family chat
    page.click('[data-nav="archive"]')
    page.wait_for_selector('[data-chat-id]', timeout=10000)
    family_tid = demo_meta["family_target_id"]
    page.locator(f'[data-chat-id="{family_tid}"]').click()
    page.wait_for_selector('[data-testid="timeline-viewport"] img', timeout=10000)
    page.wait_for_selector('[data-msg-id]', timeout=10000)
    # Pick «Дмитрий» in «Кто я?» picker so main screenshots showcase real left/right messenger split
    me_btn = page.locator('[data-testid="me-author-picker"]')
    if me_btn.count() > 0:
        me_btn.click()
        page.wait_for_timeout(150)
        dima_opt = page.locator('[role="dialog"] button, [data-testid="me-author-popover"] button, header button', has_text="Дмитрий")
        if dima_opt.count() > 0:
            dima_opt.first.click()
            page.wait_for_timeout(200)
    _wait_ui_ready(page)

    # Pin VirtualTimeline cleanly to bottom after photo height measurement and wait for floating date pill to fade
    page.evaluate(
        """() => {
            const vp = document.querySelector('[data-testid="timeline-viewport"]');
            if (vp) vp.scrollTop = vp.scrollHeight;
        }"""
    )
    page.wait_for_timeout(300)
    page.evaluate(
        """() => {
            const vp = document.querySelector('[data-testid="timeline-viewport"]');
            if (vp) vp.scrollTop = vp.scrollHeight;
        }"""
    )
    page.wait_for_timeout(1250)  # Let transient floating date pill fade out cleanly
    _wait_ui_ready(page)
    _hide_floating_date_and_toasts(page)

    # 1. Main Light Theme («Фарфор»)
    page.screenshot(path=str(SCREENSHOTS_DIR / "chatbk-main-light.png"))
    print("Captured: docs/screenshots/chatbk-main-light.png")

    # 2. Main Dark Theme («Графит»)
    page.locator('[data-testid="theme-toggle"]').click()
    page.wait_for_timeout(250)
    _hide_floating_date_and_toasts(page)
    page.screenshot(path=str(SCREENSHOTS_DIR / "chatbk-main-dark.png"))
    print("Captured: docs/screenshots/chatbk-main-dark.png")

    # Switch back to Light Theme for remaining desktop views
    page.locator('[data-testid="theme-toggle"]').click()
    page.wait_for_timeout(220)
    _hide_floating_date_and_toasts(page)

    # 3. Search Screen (ё/е search highlighting + right filters panel)
    page.click('[data-nav="search"]')
    page.wait_for_selector('[data-testid="search-query-input"]', timeout=10000)
    page.fill('[data-testid="search-query-input"]', "елочные")
    page.wait_for_selector("main mark", timeout=10000)
    _wait_ui_ready(page)
    _hide_floating_date_and_toasts(page)
    page.screenshot(path=str(SCREENSHOTS_DIR / "chatbk-search.png"))
    print("Captured: docs/screenshots/chatbk-search.png")

    # 4. Import Screen (drag-and-drop zone, local disk path, phone QR shortcut, tabs)
    page.click('[data-nav="import"]')
    page.wait_for_selector("h1:has-text('Импорт переписки')", timeout=10000)
    _wait_ui_ready(page)
    _hide_floating_date_and_toasts(page)
    page.screenshot(path=str(SCREENSHOTS_DIR / "chatbk-import.png"))
    print("Captured: docs/screenshots/chatbk-import.png")

    # 5. Phone QR Screen (live PhoneTransferManager with clean RFC1918 demo IP 192.168.1.42)
    page.click('[data-nav="phone"]')
    page.wait_for_selector('[data-testid="btn-phone-toggle"]', timeout=10000)
    page.click('[data-testid="btn-phone-toggle"]')
    page.wait_for_selector('[data-testid="phone-qr-box"] svg', timeout=10000)
    server.phone_transfer.select_ip(DEMO_LAN_IP)
    page.wait_for_timeout(1650)  # Let desktop UI poll reflect exact selected IP + SVG
    _wait_ui_ready(page)
    _hide_floating_date_and_toasts(page)
    page.screenshot(path=str(SCREENSHOTS_DIR / "chatbk-phone-qr.png"))
    print("Captured: docs/screenshots/chatbk-phone-qr.png")

    # Capture mobile phone upload page from the live ephemeral phone receiver!
    phone_status = server.phone_transfer.get_status()
    phone_port = phone_status["port"]
    raw_url = str(phone_status["url"] or "")
    token = raw_url.rsplit("/phone/", 1)[-1]
    local_phone_url = f"http://127.0.0.1:{phone_port}/phone/{token}"

    mobile_ctx = browser.new_context(
        viewport={"width": 390, "height": 844},
        device_scale_factor=2,
        locale="ru-RU",
        color_scheme="light",
        is_mobile=True,
        has_touch=True,
    )
    mobile_page = mobile_ctx.new_page()
    mobile_page.goto(local_phone_url, wait_until="networkidle")
    # Keep the 3-step WhatsApp guide collapsed so the bottom burgundy CTA + privacy note stay visible in 390x844
    mobile_page.wait_for_timeout(200)
    _wait_ui_ready(mobile_page)
    mobile_page.screenshot(path=str(SCREENSHOTS_DIR / "chatbk-phone-mobile.png"))
    print("Captured: docs/screenshots/chatbk-phone-mobile.png")
    mobile_ctx.close()

    # Stop phone transfer cleanly
    page.locator('[data-testid="btn-phone-toggle"]').click()
    page.wait_for_selector('[data-testid="phone-live-status"]', state="detached", timeout=10000)
    page.wait_for_timeout(180)
    _hide_floating_date_and_toasts(page)

    # 6. Connections & Auto-Backup Hub (DPAPI badge, Folder Watch, Bot connectors, 4 sub-tabs)
    page.click('[data-nav="connections"]')
    page.wait_for_selector("h1:has-text('Подключения и автобэкап')", timeout=10000)
    page.wait_for_selector("text=Папка экспортов", timeout=10000)
    _wait_ui_ready(page)
    _hide_floating_date_and_toasts(page)
    page.screenshot(path=str(SCREENSHOTS_DIR / "chatbk-connections.png"))
    print("Captured: docs/screenshots/chatbk-connections.png")

    # 7. Merge Screen (auto-suggested WA+TG pair + proportional SpanBar + author alias table!)
    page.click('[data-nav="merge"]')
    page.wait_for_selector("button:has-text('Выбрать эту пару')", timeout=10000)
    mama_sug = page.locator("div:has-text('Мамуля') button:has-text('Выбрать эту пару')")
    if mama_sug.count() > 0:
        mama_sug.last.click()
    else:
        page.locator("button:has-text('Выбрать эту пару')").first.click()
    page.wait_for_selector("table tbody tr", timeout=10000)
    # Populate clean canonical aliases and merged title via React-friendly fill()
    mama_input = page.locator('input[aria-label="Отображать Мама (Елена) как"]')
    if mama_input.count() > 0:
        mama_input.fill("Мама")
    dima_input = page.locator('input[aria-label="Отображать Дима как"]')
    if dima_input.count() > 0:
        dima_input.fill("Дмитрий")
    title_input = page.locator('input[placeholder="Например: Мама"]')
    if title_input.count() > 0:
        title_input.fill("Мама (WhatsApp + Telegram)")
    page.evaluate("() => { if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); }")
    page.mouse.move(4, 4)
    _wait_ui_ready(page)
    _hide_floating_date_and_toasts(page)
    page.screenshot(path=str(SCREENSHOTS_DIR / "chatbk-merge.png"))
    print("Captured: docs/screenshots/chatbk-merge.png")

    # 8. Stats Screen (All Archive view showcasing multi-platform «По платформам» breakdown + charts)
    page.click('[data-nav="stats"]')
    page.wait_for_selector('[data-testid="stats-by-source"]', timeout=10000)
    _wait_ui_ready(page)
    _hide_floating_date_and_toasts(page)
    page.screenshot(path=str(SCREENSHOTS_DIR / "chatbk-stats.png"))
    print("Captured: docs/screenshots/chatbk-stats.png")

    # 9. Export Screen (Portable Offline Archive + folder structure preview + Single Chat PDF / TXT / CSV)
    page.click('[data-nav="export"]')
    page.wait_for_selector("h2:has-text('Портативный архив')", timeout=10000)
    _wait_ui_ready(page)
    _hide_floating_date_and_toasts(page)
    page.screenshot(path=str(SCREENSHOTS_DIR / "chatbk-export.png"))
    print("Captured: docs/screenshots/chatbk-export.png")

    context.close()

    # 9. Real Portable Offline Archive opened via file:///.../index.html
    portable_ctx = browser.new_context(
        viewport={"width": 1280, "height": 800},
        device_scale_factor=2,
        locale="ru-RU",
        color_scheme="light",
    )
    portable_page = portable_ctx.new_page()
    portable_url = demo_meta["portable_index"].resolve().as_uri()
    portable_page.goto(portable_url, wait_until="load")
    portable_page.wait_for_selector("#chatList .chat-item", timeout=10000)
    # Select the merged family chat in the portable archive
    portable_page.locator("#chatList .chat-item").first.click()
    portable_page.wait_for_selector("#timeline .bubble", timeout=10000)
    if portable_page.locator("#meAuthorSelect").count() > 0:
        try:
            portable_page.select_option("#meAuthorSelect", label="Дмитрий")
        except Exception:
            try:
                portable_page.select_option("#meAuthorSelect", value="Дмитрий")
            except Exception:
                pass
    _wait_ui_ready(portable_page)
    portable_page.evaluate(
        """() => {
            const tl = document.getElementById('timeline');
            if (tl) tl.scrollTop = tl.scrollHeight;
        }"""
    )
    _wait_ui_ready(portable_page)
    portable_page.screenshot(path=str(SCREENSHOTS_DIR / "chatbk-portable.png"))
    print("Captured: docs/screenshots/chatbk-portable.png")
    portable_ctx.close()


# =============================================================================
# 4. Schematic Step-by-Step Export Guide Cards (1200x560 @ 2x)
# =============================================================================


def _render_html_to_png(
    browser: Browser,
    html: str,
    out_path: Path,
    width: int,
    height: int,
    scale: int = 2,
) -> None:
    ctx = browser.new_context(
        viewport={"width": width, "height": height},
        device_scale_factor=scale,
        locale="ru-RU",
    )
    page = ctx.new_page()
    page.set_content(html, wait_until="load")
    _wait_ui_ready(page)
    page.screenshot(path=str(out_path))
    ctx.close()
    print(f"Captured: {out_path.relative_to(REPO_ROOT).as_posix()}")


def _guide_shell_html(
    platform_badge: str,
    badge_bg: str,
    badge_fg: str,
    accent: str,
    accent_soft: str,
    title: str,
    subtitle: str,
    steps: list[dict[str, str]],
    footer_tip: str,
) -> str:
    cards_html = []
    for idx, st in enumerate(steps, start=1):
        arrow = (
            f"""<div class="step-arrow" aria-hidden="true">
                  <svg width="22" height="22" viewBox="0 0 24 24" fill="none">
                    <path d="M5 12h14m0 0l-5-5m5 5l-5 5" stroke="{accent}" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/>
                  </svg>
                </div>"""
            if idx < len(steps)
            else ""
        )
        cards_html.append(
            f"""
            <div class="step-wrap">
              <div class="step-card">
                <div class="step-head">
                  <span class="step-num">{idx}</span>
                  <div class="step-title">{st['title']}</div>
                </div>
                <div class="step-visual">{st['svg']}</div>
                <div class="step-desc">{st['desc']}</div>
              </div>
              {arrow}
            </div>
            """
        )

    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<style>
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0; padding: 0; width: 1200px; height: 560px; overflow: hidden;
    font-family: system-ui, -apple-system, "Segoe UI", Roboto, "Noto Sans", Arial, sans-serif;
    background: #f7f7f5;
    color: #1b1b1f;
    -webkit-font-smoothing: antialiased;
  }}
  .canvas {{
    width: 1200px; height: 560px; padding: 26px 32px 22px;
    display: flex; flex-direction: column; justify-content: space-between;
    position: relative;
  }}
  .canvas::before {{
    content: ""; position: absolute; inset: 0; pointer-events: none;
    background-image: radial-gradient(circle at 1px 1px, rgba(122, 46, 59, 0.05) 1px, transparent 0);
    background-size: 22px 22px;
  }}
  .header {{
    position: relative; z-index: 1;
    display: flex; align-items: center; justify-content: space-between; gap: 16px;
  }}
  .head-left {{ display: flex; align-items: center; gap: 14px; }}
  .brand-mini {{
    width: 44px; height: 44px; border-radius: 12px; flex-shrink: 0;
    box-shadow: 0 4px 12px rgba(122, 46, 59, 0.18);
  }}
  .title-row {{ display: flex; align-items: center; gap: 10px; }}
  .plat-badge {{
    display: inline-flex; align-items: center; padding: 4px 11px; border-radius: 999px;
    background: {badge_bg}; color: {badge_fg}; font-size: 12.5px; font-weight: 700;
    letter-spacing: 0.01em;
  }}
  h1 {{ margin: 0; font-family: Georgia, "Cambria", "Times New Roman", serif; font-size: 23px; font-weight: 500; letter-spacing: -0.01em; color: #1b1b1f; }}
  .subtitle {{ margin-top: 3px; font-size: 13.5px; color: #4f5057; }}
  .schema-pill {{
    display: inline-flex; align-items: center; gap: 7px;
    padding: 7px 14px; border-radius: 999px;
    background: #ffffff; border: 1px solid #d5d5d0;
    color: #4f5057; font-size: 12.5px; font-weight: 600;
    box-shadow: 0 1px 4px rgba(20, 20, 30, 0.04);
  }}
  .schema-dot {{ width: 8px; height: 8px; border-radius: 50%; background: {accent}; }}

  .steps-row {{
    position: relative; z-index: 1;
    display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px;
    align-items: stretch; margin: 14px 0 12px; flex: 1;
  }}
  .step-wrap {{ display: flex; align-items: center; gap: 6px; min-width: 0; }}
  .step-card {{
    flex: 1; height: 100%; background: #ffffff;
    border: 1px solid #e8e8e4; border-radius: 14px; padding: 15px 15px 14px;
    box-shadow: 0 4px 16px rgba(20, 20, 30, 0.05);
    display: flex; flex-direction: column; justify-content: space-between;
  }}
  .step-head {{ display: flex; align-items: center; gap: 9px; margin-bottom: 10px; }}
  .step-num {{
    width: 26px; height: 26px; border-radius: 50%; flex-shrink: 0;
    background: {accent}; color: #ffffff; font-size: 13px; font-weight: 700;
    display: inline-flex; align-items: center; justify-content: center;
  }}
  .step-title {{ font-size: 14px; font-weight: 700; line-height: 1.25; color: #1b1b1f; }}
  .step-visual {{
    background: #f7f7f5; border: 1px solid #e8e8e4; border-radius: 10px;
    height: 204px; display: flex; align-items: center; justify-content: center;
    padding: 8px; overflow: hidden;
  }}
  .step-visual svg {{ width: 100%; height: 100%; display: block; }}
  .step-desc {{
    margin-top: 10px; font-size: 12.5px; line-height: 1.42; color: #4f5057;
    min-height: 54px;
  }}
  .step-desc strong {{ color: #1b1b1f; font-weight: 700; }}
  .step-desc code {{
    background: {accent_soft}; color: {badge_fg}; padding: 1px 5px;
    border-radius: 5px; font-family: ui-monospace, Consolas, monospace; font-size: 11.8px; font-weight: 600;
  }}
  .step-arrow {{
    flex-shrink: 0; width: 22px; display: flex; align-items: center; justify-content: center;
    opacity: 0.78;
  }}

  .footer {{
    position: relative; z-index: 1;
    display: flex; align-items: center; justify-content: space-between;
    padding: 10px 16px; border-radius: 12px;
    background: #ffffff; border: 1px solid #e8e8e4;
    font-size: 12.8px; color: #4f5057;
  }}
  .footer-tip {{ display: flex; align-items: center; gap: 9px; font-weight: 500; }}
  .footer-brand {{ font-size: 12px; font-weight: 600; color: #74757c; }}
</style>
</head>
<body>
<div class="canvas">
  <header class="header">
    <div class="head-left">
      <svg class="brand-mini" viewBox="0 0 44 44" fill="none">
        <rect width="44" height="44" rx="11" fill="#7a2e3b"/>
        <path d="M11 14.5C11 12.3 12.8 10.5 15 10.5h14c2.2 0 4 1.8 4 4v10c0 2.2-1.8 4-4 4h-8.5L14 33.5V28.5h-1a2 2 0 0 1-2-2v-12z" fill="#f7f7f5"/>
        <circle cx="17.5" cy="19.5" r="2" fill="#7a2e3b"/>
        <circle cx="22" cy="19.5" r="2" fill="#7a2e3b"/>
        <circle cx="26.5" cy="19.5" r="2" fill="#7a2e3b"/>
      </svg>
      <div>
        <div class="title-row">
          <span class="plat-badge">{platform_badge}</span>
          <h1>{title}</h1>
        </div>
        <div class="subtitle">{subtitle}</div>
      </div>
    </div>
    <div class="schema-pill">
      <span class="schema-dot"></span>
      <span>Схема шагов экспорта</span>
    </div>
  </header>

  <main class="steps-row">
    {''.join(cards_html)}
  </main>

  <footer class="footer">
    <div class="footer-tip">
      <svg width="17" height="17" viewBox="0 0 20 20" fill="none">
        <path d="M10 2L3.5 4.8v4.8c0 4 2.8 7 6.5 8.1 3.7-1.1 6.5-4.1 6.5-8.1V4.8L10 2z" stroke="{accent}" stroke-width="1.8" stroke-linejoin="round"/>
        <path d="M7.2 10l2 2 3.8-4" stroke="{accent}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>
      </svg>
      <span>{footer_tip}</span>
    </div>
    <div class="footer-brand">Чат БК · Только на этом компьютере</div>
  </footer>
</div>
</body>
</html>"""


def render_guide_cards(browser: Browser) -> None:
    """Render all 3 export guide visual schematic PNGs (1200x560 @ 2x)."""
    # 1. WhatsApp Android
    wa_android_steps = [
        {
            "title": "Откройте чат и меню ⋮",
            "desc": "Зайдите в нужную переписку в WhatsApp и нажмите <strong>⋮</strong> (три точки) в правом верхнем углу.",
            "svg": """<svg viewBox="0 0 220 180" fill="none">
              <rect x="26" y="8" width="168" height="164" rx="18" fill="#ffffff" stroke="#cbd5e1" stroke-width="2"/>
              <rect x="34" y="18" width="152" height="34" rx="8" fill="#16a34a" opacity="0.14"/>
              <circle cx="52" cy="35" r="10" fill="#16a34a" opacity="0.85"/>
              <text x="52" y="39" text-anchor="middle" fill="#fff" font-size="10" font-weight="700">М</text>
              <text x="68" y="39" fill="#0f172a" font-size="12" font-weight="700">Мама</text>
              <circle cx="169" cy="35" r="14" fill="#dcfce7" stroke="#16a34a" stroke-width="2"/>
              <circle cx="169" cy="29" r="2" fill="#15803d"/>
              <circle cx="169" cy="35" r="2" fill="#15803d"/>
              <circle cx="169" cy="41" r="2" fill="#15803d"/>
              <rect x="44" y="64" width="96" height="22" rx="8" fill="#f1f5f9"/>
              <rect x="78" y="94" width="98" height="22" rx="8" fill="#dcfce7"/>
              <rect x="44" y="124" width="84" height="22" rx="8" fill="#f1f5f9"/>
            </svg>""",
        },
        {
            "title": "Ещё → Экспорт чата",
            "desc": "В открывшемся меню выберите пункт <strong>Ещё</strong>, затем нажмите <strong>Экспорт чата</strong>.",
            "svg": """<svg viewBox="0 0 220 180" fill="none">
              <rect x="14" y="14" width="110" height="128" rx="12" fill="#ffffff" stroke="#cbd5e1" stroke-width="1.8"/>
              <text x="26" y="38" fill="#64748b" font-size="11">Поиск</text>
              <text x="26" y="60" fill="#64748b" font-size="11">Обои</text>
              <text x="26" y="82" fill="#64748b" font-size="11">Без звука</text>
              <rect x="20" y="94" width="98" height="28" rx="7" fill="#dcfce7" stroke="#16a34a" stroke-width="1.8"/>
              <text x="30" y="112" fill="#15803d" font-size="11.5" font-weight="700">Ещё ▸</text>

              <rect x="92" y="66" width="116" height="98" rx="12" fill="#ffffff" stroke="#16a34a" stroke-width="2"/>
              <text x="104" y="90" fill="#64748b" font-size="10.5">Пожаловаться</text>
              <text x="104" y="110" fill="#64748b" font-size="10.5">Очистить чат</text>
              <rect x="98" y="120" width="104" height="30" rx="7" fill="#16a34a"/>
              <text x="150" y="139" text-anchor="middle" fill="#ffffff" font-size="11.5" font-weight="700">Экспорт чата</text>
            </svg>""",
        },
        {
            "title": "Прикрепить файлы",
            "desc": "Нажмите <strong>Прикрепить файлы</strong>, чтобы в архив попали фото, видео и голосовые сообщения.",
            "svg": """<svg viewBox="0 0 220 180" fill="none">
              <rect x="16" y="20" width="188" height="140" rx="14" fill="#ffffff" stroke="#cbd5e1" stroke-width="1.8"/>
              <text x="110" y="46" text-anchor="middle" fill="#0f172a" font-size="12.5" font-weight="700">Добавить медиафайлы?</text>
              <text x="110" y="64" text-anchor="middle" fill="#64748b" font-size="10">Фото, голосовые и документы</text>
              <rect x="30" y="78" width="160" height="30" rx="8" fill="#f1f5f9" stroke="#e2e8f0"/>
              <text x="110" y="97" text-anchor="middle" fill="#64748b" font-size="11">Без файлов (только текст)</text>
              <rect x="30" y="116" width="160" height="34" rx="9" fill="#16a34a"/>
              <text x="110" y="137" text-anchor="middle" fill="#ffffff" font-size="12" font-weight="700">✓ Прикрепить файлы</text>
            </svg>""",
        },
        {
            "title": "Сохраните .zip и загрузите",
            "desc": "Сохраните <code>.zip</code> в «Загрузки» и отправьте по Wi-Fi через <strong>«С телефона (QR)»</strong> или USB.",
            "svg": """<svg viewBox="0 0 220 180" fill="none">
              <rect x="18" y="24" width="84" height="104" rx="12" fill="#dcfce7" stroke="#16a34a" stroke-width="2"/>
              <text x="60" y="68" text-anchor="middle" fill="#15803d" font-size="18" font-weight="800">.ZIP</text>
              <text x="60" y="90" text-anchor="middle" fill="#166534" font-size="9.5">Чат + медиа</text>
              <path d="M108 76h24m0 0l-6-6m6 6l-6 6" stroke="#2563eb" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
              <rect x="138" y="24" width="66" height="104" rx="12" fill="#eff6ff" stroke="#2563eb" stroke-width="2"/>
              <rect x="150" y="38" width="16" height="16" rx="3" stroke="#2563eb" stroke-width="2"/>
              <rect x="176" y="38" width="16" height="16" rx="3" stroke="#2563eb" stroke-width="2"/>
              <rect x="150" y="64" width="16" height="16" rx="3" stroke="#2563eb" stroke-width="2"/>
              <rect x="176" y="64" width="16" height="16" rx="3" fill="#2563eb"/>
              <text x="171" y="108" text-anchor="middle" fill="#1d4ed8" font-size="10.5" font-weight="700">Чат БК</text>
              <rect x="20" y="140" width="180" height="24" rx="12" fill="#eff6ff" stroke="#bfdbfe"/>
              <text x="110" y="156" text-anchor="middle" fill="#1d4ed8" font-size="10.2" font-weight="700">Распаковывать .zip не нужно</text>
            </svg>""",
        },
    ]
    _render_html_to_png(
        browser,
        _guide_shell_html(
            platform_badge="WhatsApp • Android",
            badge_bg="#dcfce7",
            badge_fg="#15803d",
            accent="#16a34a",
            accent_soft="#dcfce7",
            title="Как экспортировать чат на Android",
            subtitle="Сохраните переписку вместе с фото и голосовыми за 4 простых шага",
            steps=wa_android_steps,
            footer_tip="Совет: передать .zip с Android в Чат БК быстрее всего по домашнему Wi-Fi через кнопку «С телефона (QR)» — без кабеля и облака.",
        ),
        SCREENSHOTS_DIR / "guide-whatsapp-android.png",
        1200,
        560,
        scale=2,
    )

    # 2. WhatsApp iPhone (iOS)
    wa_ios_steps = [
        {
            "title": "Нажмите на имя сверху",
            "desc": "Откройте чат в WhatsApp на iPhone и коснитесь <strong>имени контакта или группы</strong> в верхней части экрана.",
            "svg": """<svg viewBox="0 0 220 180" fill="none">
              <rect x="28" y="8" width="164" height="164" rx="22" fill="#ffffff" stroke="#cbd5e1" stroke-width="2"/>
              <rect x="86" y="15" width="48" height="6" rx="3" fill="#cbd5e1"/>
              <rect x="38" y="28" width="144" height="36" rx="10" fill="#dcfce7" stroke="#16a34a" stroke-width="2"/>
              <circle cx="56" cy="46" r="10" fill="#16a34a"/>
              <text x="56" y="50" text-anchor="middle" fill="#fff" font-size="10" font-weight="700">С</text>
              <text x="73" y="44" fill="#15803d" font-size="11.5" font-weight="700">Семья — дача</text>
              <text x="73" y="57" fill="#166534" font-size="9">нажмите сюда</text>
              <rect x="44" y="76" width="96" height="22" rx="8" fill="#f1f5f9"/>
              <rect x="80" y="106" width="94" height="22" rx="8" fill="#dcfce7"/>
              <rect x="44" y="136" width="84" height="20" rx="8" fill="#f1f5f9"/>
            </svg>""",
        },
        {
            "title": "Пролистайте → Экспорт чата",
            "desc": "На странице сведений о контакте пролистайте вниз и выберите пункт <strong>Экспорт чата</strong>.",
            "svg": """<svg viewBox="0 0 220 180" fill="none">
              <rect x="28" y="8" width="164" height="164" rx="22" fill="#ffffff" stroke="#cbd5e1" stroke-width="2"/>
              <circle cx="110" cy="36" r="15" fill="#e2e8f0"/>
              <text x="110" y="64" text-anchor="middle" fill="#0f172a" font-size="11.5" font-weight="700">Данные группы</text>
              <rect x="42" y="74" width="136" height="22" rx="6" fill="#f8fafc" stroke="#e2e8f0"/>
              <text x="52" y="89" fill="#64748b" font-size="10">Медиа, ссылки и файлы</text>
              <rect x="42" y="102" width="136" height="22" rx="6" fill="#f8fafc" stroke="#e2e8f0"/>
              <text x="52" y="117" fill="#64748b" font-size="10">Избранные сообщения</text>
              <rect x="42" y="130" width="136" height="28" rx="8" fill="#16a34a"/>
              <text x="110" y="148" text-anchor="middle" fill="#ffffff" font-size="11.5" font-weight="700">Экспорт чата</text>
            </svg>""",
        },
        {
            "title": "Прикрепить файлы",
            "desc": "В нижнем меню iOS нажмите <strong>Прикрепить файлы</strong> — так сохранятся фото, видео и голосовые.",
            "svg": """<svg viewBox="0 0 220 180" fill="none">
              <rect x="20" y="16" width="180" height="148" rx="16" fill="#f8fafc" stroke="#cbd5e1" stroke-width="1.8"/>
              <text x="110" y="42" text-anchor="middle" fill="#475569" font-size="11" font-weight="600">Прикрепление медиафайлов</text>
              <text x="110" y="58" text-anchor="middle" fill="#64748b" font-size="9.5">увеличит размер архива</text>
              <rect x="32" y="74" width="156" height="36" rx="10" fill="#16a34a"/>
              <text x="110" y="96" text-anchor="middle" fill="#ffffff" font-size="12" font-weight="700">✓ Прикрепить файлы</text>
              <rect x="32" y="118" width="156" height="30" rx="10" fill="#ffffff" stroke="#cbd5e1"/>
              <text x="110" y="137" text-anchor="middle" fill="#64748b" font-size="11">Без файлов</text>
            </svg>""",
        },
        {
            "title": "«Файлы» / AirDrop / QR",
            "desc": "Нажмите <strong>Сохранить в «Файлы»</strong> и передайте <code>.zip</code> в Чат БК по Wi-Fi (QR) или через <strong>AirDrop</strong>.",
            "svg": """<svg viewBox="0 0 220 180" fill="none">
              <rect x="20" y="16" width="180" height="106" rx="14" fill="#ffffff" stroke="#cbd5e1" stroke-width="1.8"/>
              <rect x="32" y="28" width="156" height="34" rx="9" fill="#eff6ff" stroke="#2563eb" stroke-width="1.8"/>
              <text x="110" y="49" text-anchor="middle" fill="#1d4ed8" font-size="11.5" font-weight="700">📁 Сохранить в «Файлы»</text>
              <rect x="32" y="72" width="156" height="34" rx="9" fill="#f8fafc" stroke="#cbd5e1"/>
              <text x="110" y="93" text-anchor="middle" fill="#334155" font-size="11" font-weight="600">📡 AirDrop на Mac</text>
              <rect x="20" y="134" width="180" height="28" rx="14" fill="#dcfce7" stroke="#86efac"/>
              <text x="110" y="152" text-anchor="middle" fill="#15803d" font-size="10.5" font-weight="700">Отправьте .zip по QR-коду</text>
            </svg>""",
        },
    ]
    _render_html_to_png(
        browser,
        _guide_shell_html(
            platform_badge="WhatsApp • iPhone (iOS)",
            badge_bg="#dcfce7",
            badge_fg="#15803d",
            accent="#16a34a",
            accent_soft="#dcfce7",
            title="Как экспортировать чат на iPhone",
            subtitle="Сохраните ZIP-архив в «Файлы» и перенесите в «Чат БК» без облака",
            steps=wa_ios_steps,
            footer_tip="Совет: после сохранения .zip в «Файлы» на iPhone отсканируйте QR-код из «Чат БК» камерой и выберите архив прямо в Safari.",
        ),
        SCREENSHOTS_DIR / "guide-whatsapp-ios.png",
        1200,
        560,
        scale=2,
    )

    # 3. Telegram Desktop
    tg_desktop_steps = [
        {
            "title": "Настройки в Telegram Desktop",
            "desc": "Откройте настольный <strong>Telegram Desktop</strong> → <strong>Настройки</strong> → <strong>Продвинутые</strong> → <strong>Экспорт данных</strong>.",
            "svg": """<svg viewBox="0 0 220 180" fill="none">
              <rect x="14" y="14" width="192" height="152" rx="12" fill="#ffffff" stroke="#cbd5e1" stroke-width="1.8"/>
              <rect x="14" y="14" width="192" height="28" rx="12" fill="#eff6ff"/>
              <circle cx="28" cy="28" r="3.5" fill="#cbd5e1"/>
              <circle cx="40" cy="28" r="3.5" fill="#cbd5e1"/>
              <circle cx="52" cy="28" r="3.5" fill="#cbd5e1"/>
              <text x="68" y="32" fill="#1d4ed8" font-size="10.5" font-weight="700">Telegram Desktop</text>
              <text x="26" y="64" fill="#475569" font-size="10.5">☰ Меню → Настройки</text>
              <text x="26" y="86" fill="#475569" font-size="10.5">↳ Продвинутые настройки</text>
              <rect x="24" y="102" width="172" height="32" rx="8" fill="#2563eb"/>
              <text x="110" y="122" text-anchor="middle" fill="#ffffff" font-size="11" font-weight="700">Экспорт данных Telegram</text>
              <text x="110" y="152" text-anchor="middle" fill="#64748b" font-size="9.5">или в чате: ⋮ → Экспорт истории</text>
            </svg>""",
        },
        {
            "title": "Формат: JSON (рекомендуется)",
            "desc": "Выберите <strong>Машиночитаемый JSON</strong> (<code>result.json</code> — сохраняет все реакции и метаданные; HTML-экспорт чата тоже поддерживается).",
            "svg": """<svg viewBox="0 0 220 180" fill="none">
              <rect x="16" y="18" width="188" height="144" rx="14" fill="#ffffff" stroke="#cbd5e1" stroke-width="1.8"/>
              <text x="30" y="44" fill="#0f172a" font-size="12" font-weight="700">Формат экспорта:</text>
              <rect x="28" y="58" width="164" height="36" rx="9" fill="#f8fafc" stroke="#e2e8f0"/>
              <circle cx="46" cy="76" r="7" stroke="#94a3b8" stroke-width="1.8"/>
              <text x="62" y="80" fill="#64748b" font-size="11">Читаемый HTML</text>
              <rect x="28" y="104" width="164" height="42" rx="10" fill="#eff6ff" stroke="#2563eb" stroke-width="2.2"/>
              <circle cx="46" cy="125" r="7" fill="#2563eb"/>
              <circle cx="46" cy="125" r="3" fill="#ffffff"/>
              <text x="62" y="123" fill="#1d4ed8" font-size="11.5" font-weight="800">Машиночитаемый</text>
              <text x="62" y="138" fill="#1d4ed8" font-size="11.5" font-weight="800">JSON (result.json)</text>
            </svg>""",
        },
        {
            "title": "Отметьте нужные медиа",
            "desc": "Поставьте галочки на <strong>фото, видео, голосовые, кружки, файлы</strong> и при желании увеличьте лимит размера.",
            "svg": """<svg viewBox="0 0 220 180" fill="none">
              <rect x="16" y="14" width="188" height="152" rx="14" fill="#ffffff" stroke="#cbd5e1" stroke-width="1.8"/>
              <g font-size="11" fill="#0f172a" font-weight="600">
                <rect x="28" y="28" width="15" height="15" rx="4" fill="#2563eb"/>
                <path d="M31.5 35.5l2.5 2.5 5-5" stroke="#fff" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>
                <text x="50" y="40">Фото и стикеры</text>

                <rect x="28" y="52" width="15" height="15" rx="4" fill="#2563eb"/>
                <path d="M31.5 59.5l2.5 2.5 5-5" stroke="#fff" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>
                <text x="50" y="64">Голосовые и кружки</text>

                <rect x="28" y="76" width="15" height="15" rx="4" fill="#2563eb"/>
                <path d="M31.5 83.5l2.5 2.5 5-5" stroke="#fff" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>
                <text x="50" y="88">Видеофайлы и PDF</text>
              </g>
              <text x="28" y="118" fill="#475569" font-size="10" font-weight="600">Макс. размер файла: 2000 МБ</text>
              <rect x="28" y="128" width="164" height="6" rx="3" fill="#e2e8f0"/>
              <rect x="28" y="128" width="136" height="6" rx="3" fill="#2563eb"/>
              <circle cx="164" cy="131" r="7" fill="#ffffff" stroke="#2563eb" stroke-width="2.5"/>
              <text x="110" y="154" text-anchor="middle" fill="#64748b" font-size="9.5">Нажмите «Экспортировать»</text>
            </svg>""",
        },
        {
            "title": "Загрузите папку в Чат БК",
            "desc": "Перетащите папку с <code>result.json</code> в окно или укажите <strong>путь на диске</strong> (для экспортов от 1 ГБ).",
            "svg": """<svg viewBox="0 0 220 180" fill="none">
              <rect x="18" y="18" width="184" height="108" rx="14" fill="#eff6ff" stroke="#2563eb" stroke-width="2"/>
              <text x="32" y="42" fill="#1d4ed8" font-size="11.5" font-weight="800">📁 ChatExport_2026/</text>
              <text x="42" y="66" fill="#0f172a" font-size="11" font-weight="700">📄 result.json</text>
              <text x="42" y="86" fill="#475569" font-size="10.5">📁 photos/  •  📁 video_files/</text>
              <text x="42" y="106" fill="#475569" font-size="10.5">📁 voice_messages/  •  📁 files/</text>
              <rect x="14" y="136" width="192" height="28" rx="14" fill="#2563eb"/>
              <text x="110" y="154" text-anchor="middle" fill="#ffffff" font-size="10.2" font-weight="700">Потоковый импорт (любой ГБ)</text>
            </svg>""",
        },
    ]
    _render_html_to_png(
        browser,
        _guide_shell_html(
            platform_badge="Telegram Desktop",
            badge_bg="#dbeafe",
            badge_fg="#1d4ed8",
            accent="#2563eb",
            accent_soft="#dbeafe",
            title="Как экспортировать историю из Telegram",
            subtitle="Выгрузка одного чата или всего аккаунта на Windows, macOS и Linux",
            steps=tg_desktop_steps,
            footer_tip="Важно: экспорт доступен именно в Telegram Desktop (на ПК). Повторный импорт позже пропустит дубли и добавит только новые сообщения.",
        ),
        SCREENSHOTS_DIR / "guide-telegram-desktop.png",
        1200,
        560,
        scale=2,
    )


# =============================================================================
# 5. GitHub Social Preview & OpenGraph Banner (EXACT 1280x640 @ 1x)
# =============================================================================


def render_social_preview(browser: Browser) -> None:
    """Render docs/social-preview.png at exact 1280x640 pixels in Porcelain & Graphite aesthetic."""
    main_png_path = SCREENSHOTS_DIR / "chatbk-main-light.png"
    b64_preview = base64.b64encode(main_png_path.read_bytes()).decode("ascii")

    html = f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<style>
  * {{ box-sizing: border-box; }}
  html, body {{
    margin: 0; padding: 0; width: 1280px; height: 640px; overflow: hidden;
    font-family: system-ui, -apple-system, "Segoe UI", Roboto, "Noto Sans", Arial, sans-serif;
    background: linear-gradient(135deg, #151517 0%, #1c191b 52%, #24191e 100%);
    color: #e9e7e3;
    -webkit-font-smoothing: antialiased;
  }}
  .banner {{
    width: 1280px; height: 640px; position: relative;
    display: flex; align-items: center; justify-content: space-between;
    padding: 46px 52px; gap: 38px; overflow: hidden;
  }}
  /* Subtle warm burgundy & porcelain glow */
  .glow-1 {{
    position: absolute; width: 540px; height: 540px; border-radius: 50%;
    left: -140px; top: -160px;
    background: radial-gradient(circle, rgba(122, 46, 59, 0.34) 0%, rgba(122, 46, 59, 0) 70%);
    pointer-events: none;
  }}
  .glow-2 {{
    position: absolute; width: 640px; height: 640px; border-radius: 50%;
    right: -90px; bottom: -190px;
    background: radial-gradient(circle, rgba(226, 154, 163, 0.16) 0%, rgba(226, 154, 163, 0) 70%);
    pointer-events: none;
  }}
  .dot-grid {{
    position: absolute; inset: 0; pointer-events: none;
    background-image: radial-gradient(circle at 1px 1px, rgba(233, 231, 227, 0.08) 1px, transparent 0);
    background-size: 26px 26px;
  }}

  .left {{
    position: relative; z-index: 2;
    width: 530px; flex-shrink: 0;
    display: flex; flex-direction: column; gap: 22px;
  }}
  .brand-lockup {{
    display: flex; align-items: center; gap: 16px;
  }}
  .brand-icon {{
    width: 64px; height: 64px; flex-shrink: 0;
    filter: drop-shadow(0 10px 24px rgba(122, 46, 59, 0.45));
  }}
  .brand-kicker {{
    font-size: 12.5px; font-weight: 600; letter-spacing: 0.08em; text-transform: uppercase;
    color: #e29aa3; margin-bottom: 4px;
  }}
  .brand-name {{
    margin: 0; font-family: Georgia, "Cambria", "Times New Roman", serif;
    font-size: 54px; font-weight: 500; line-height: 1.02;
    letter-spacing: -0.02em; color: #f7f7f5;
  }}
  .subtitle {{
    margin: 0; font-size: 21px; line-height: 1.4; font-weight: 400;
    color: #b3b1ac;
  }}
  .subtitle strong {{ color: #f7f7f5; font-weight: 600; }}

  .badges-grid {{
    display: grid; grid-template-columns: 1fr 1fr; gap: 11px;
    margin-top: 4px;
  }}
  .badge-pill {{
    display: flex; align-items: center; gap: 9px;
    padding: 11px 14px; border-radius: 12px;
    background: rgba(255, 255, 255, 0.04);
    border: 1px solid rgba(233, 231, 227, 0.14);
    font-size: 14px; font-weight: 500; color: #e9e7e3;
  }}
  .b-dot {{ width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }}
  .b-rose {{ background: #e29aa3; box-shadow: 0 0 8px rgba(226, 154, 163, 0.65); }}
  .b-green {{ background: #86c3a1; box-shadow: 0 0 8px rgba(134, 195, 161, 0.65); }}
  .b-blue {{ background: #8bb4dc; box-shadow: 0 0 8px rgba(139, 180, 220, 0.65); }}
  .b-amber {{ background: #e0b878; box-shadow: 0 0 8px rgba(224, 184, 120, 0.65); }}

  .meta-line {{
    font-size: 13.5px; color: #8a8984; font-weight: 500;
    display: flex; align-items: center; gap: 10px;
  }}

  .right {{
    position: relative; z-index: 2;
    flex: 1; display: flex; align-items: center; justify-content: flex-end;
  }}
  .window-frame {{
    width: 616px;
    border-radius: 14px;
    background: #1d1d20;
    border: 1px solid rgba(233, 231, 227, 0.18);
    box-shadow:
      0 26px 68px rgba(0, 0, 0, 0.6),
      0 0 0 1px rgba(255, 255, 255, 0.06);
    overflow: hidden;
  }}
  .window-bar {{
    height: 32px; padding: 0 14px;
    background: #252528; border-bottom: 1px solid rgba(233, 231, 227, 0.12);
    display: flex; align-items: center; justify-content: space-between;
  }}
  .win-dots {{ display: flex; gap: 7px; }}
  .win-dot {{ width: 10px; height: 10px; border-radius: 50%; }}
  .win-addr {{
    font-family: ui-monospace, Consolas, monospace; font-size: 11px;
    color: #b3b1ac; background: rgba(21, 21, 23, 0.72);
    padding: 3px 12px; border-radius: 999px; border: 1px solid rgba(233, 231, 227, 0.12);
  }}
  .window-body {{ background: #f7f7f5; }}
  .window-body img {{
    display: block; width: 616px; height: 385px; object-fit: cover; object-position: top left;
  }}
</style>
</head>
<body>
<div class="banner">
  <div class="glow-1"></div>
  <div class="glow-2"></div>
  <div class="dot-grid"></div>

  <div class="left">
    <div class="brand-lockup">
      <svg class="brand-icon" viewBox="0 0 64 64" fill="none">
        <rect width="64" height="64" rx="16" fill="#7a2e3b"/>
        <path d="M16 20c0-3.3 2.7-6 6-6h20c3.3 0 6 2.7 6 6v16c0 3.3-2.7 6-6 6H28l-9 7v-7h-1c-1.1 0-2-.9-2-2V20z" fill="#f7f7f5"/>
        <circle cx="25" cy="28" r="2.6" fill="#7a2e3b"/>
        <circle cx="32" cy="28" r="2.6" fill="#7a2e3b"/>
        <circle cx="39" cy="28" r="2.6" fill="#7a2e3b"/>
      </svg>
      <div>
        <div class="brand-kicker">Локальный архив переписок</div>
        <h1 class="brand-name">Чат БК</h1>
      </div>
    </div>

    <p class="subtitle">
      Локальный архив и автобэкап переписок <strong>12+ соцсетей и мессенджеров</strong>
    </p>

    <div class="badges-grid">
      <div class="badge-pill"><span class="b-dot b-blue"></span><span>Windows · macOS · Linux</span></div>
      <div class="badge-pill"><span class="b-dot b-green"></span><span>Локально · DPAPI-защита</span></div>
      <div class="badge-pill"><span class="b-dot b-rose"></span><span>Автобэкап и QR-передача</span></div>
      <div class="badge-pill"><span class="b-dot b-amber"></span><span>MIT Open Source</span></div>
    </div>

    <div class="meta-line">
      <span>WA · TG · VK · Discord · IG</span>
      <span>•</span>
      <span>Поиск (ё = е)</span>
      <span>•</span>
      <span>PDF-книга и HTML file://</span>
    </div>
  </div>

  <div class="right">
    <div class="window-frame">
      <div class="window-bar">
        <div class="win-dots">
          <span class="win-dot" style="background:#d96b6b;"></span>
          <span class="win-dot" style="background:#d9a959;"></span>
          <span class="win-dot" style="background:#6aad82;"></span>
        </div>
        <div class="win-addr">🔒 http://127.0.0.1:8765</div>
        <div style="width:44px;"></div>
      </div>
      <div class="window-body">
        <img src="data:image/png;base64,{b64_preview}" alt="Интерфейс Чат БК">
      </div>
    </div>
  </div>
</div>
</body>
</html>"""

    _render_html_to_png(
        browser,
        html,
        DOCS_DIR / "social-preview.png",
        width=1280,
        height=640,
        scale=1,
    )


# =============================================================================
# 6. Main Entrypoint
# =============================================================================


def main() -> int:
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)

    # Monkeypatch LAN discovery during screenshot capture so QR modal shows clean RFC 1918
    # example IP (192.168.1.42) instead of host-specific adapter names or network topology.
    orig_list_lan = phone_transfer_mod.list_lan_addresses
    orig_gethostname = socket.gethostname
    phone_transfer_mod.list_lan_addresses = lambda: [dict(item) for item in DEMO_INTERFACES]
    socket.gethostname = lambda: "Домашний ПК"

    try:
        with tempfile.TemporaryDirectory(prefix="chatbk_screenshots_") as tmp_str:
            tmp_root = Path(tmp_str)
            data_dir = tmp_root / "archive_data"
            staging_dir = tmp_root / "staging"
            staging_dir.mkdir(parents=True, exist_ok=True)

            with ChatBKServer(data_dir=data_dir, host="127.0.0.1", port=0) as server:
                demo_meta = build_and_seed_demo_data(server, staging_dir)
                server.start_background()
                time.sleep(0.15)
                seed_live_connections_and_vault(server, demo_meta)

                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=True)
                    try:
                        capture_app_screenshots(browser, server, demo_meta)
                        render_guide_cards(browser)
                        render_social_preview(browser)
                    finally:
                        browser.close()
    finally:
        phone_transfer_mod.list_lan_addresses = orig_list_lan
        socket.gethostname = orig_gethostname

    # Report generated file sizes & dimensions
    expected = [
        SCREENSHOTS_DIR / "chatbk-main-light.png",
        SCREENSHOTS_DIR / "chatbk-main-dark.png",
        SCREENSHOTS_DIR / "chatbk-import.png",
        SCREENSHOTS_DIR / "chatbk-connections.png",
        SCREENSHOTS_DIR / "chatbk-phone-qr.png",
        SCREENSHOTS_DIR / "chatbk-phone-mobile.png",
        SCREENSHOTS_DIR / "chatbk-search.png",
        SCREENSHOTS_DIR / "chatbk-merge.png",
        SCREENSHOTS_DIR / "chatbk-stats.png",
        SCREENSHOTS_DIR / "chatbk-export.png",
        SCREENSHOTS_DIR / "chatbk-portable.png",
        SCREENSHOTS_DIR / "guide-whatsapp-android.png",
        SCREENSHOTS_DIR / "guide-whatsapp-ios.png",
        SCREENSHOTS_DIR / "guide-telegram-desktop.png",
        DOCS_DIR / "social-preview.png",
    ]
    print("\nSummary of generated assets:")
    for path in expected:
        if not path.is_file():
            print(f"MISSING: {path}")
            return 1
        with Image.open(path) as im:
            w, h = im.size
        kb = path.stat().st_size / 1024
        print(f"  {path.relative_to(REPO_ROOT).as_posix():44s} {w:4d}x{h:<4d}  {kb:7.1f} KB")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
