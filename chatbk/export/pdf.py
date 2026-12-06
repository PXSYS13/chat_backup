"""Pure-Python PDF 1.4 writer with full Cyrillic TrueType (Type0/Identity-H + ToUnicode) support."""

from __future__ import annotations

import os
import struct
import zlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from chatbk.core.db import ArchiveDB
from chatbk.core.media import safe_fs_path
from chatbk.core.platforms import format_source_label, get_platform_meta
from chatbk.export.txt import _MEDIA_KIND_RU

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _unix_sec_to_dt(ts: int) -> datetime:
    return _EPOCH_UTC + timedelta(seconds=int(ts))

PAGE_W = 595.28  # A4 width in pt
PAGE_H = 841.89  # A4 height in pt
MARGIN_X = 44.0
MARGIN_TOP = 46.0
MARGIN_BOTTOM = 50.0
CONTENT_W = PAGE_W - 2.0 * MARGIN_X

# Candidate system TTF fonts containing full Cyrillic coverage
_TTF_CANDIDATES: tuple[str, ...] = (
    # Windows
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\segoeui.ttf",
    r"C:\Windows\Fonts\tahoma.ttf",
    r"C:\Windows\Fonts\calibri.ttf",
    r"C:\Windows\Fonts\DejaVuSans.ttf",
    # macOS
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/Library/Fonts/Arial.ttf",
    "/System/Library/Fonts/SFNS.ttf",
    # Linux
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
)

_TRANSLIT_MAP: dict[str, str] = {
    "А": "A", "Б": "B", "В": "V", "Г": "G", "Д": "D", "Е": "E", "Ё": "Yo",
    "Ж": "Zh", "З": "Z", "И": "I", "Й": "Y", "К": "K", "Л": "L", "М": "M",
    "Н": "N", "О": "O", "П": "P", "Р": "R", "С": "S", "Т": "T", "У": "U",
    "Ф": "F", "Х": "Kh", "Ц": "Ts", "Ч": "Ch", "Ш": "Sh", "Щ": "Shch",
    "Ъ": "", "Ы": "Y", "Ь": "", "Э": "E", "Ю": "Yu", "Я": "Ya",
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    "—": "-", "–": "-", "«": '"', "»": '"', "…": "...", "•": "*", "↳": "->", "↪": "->",
}


@dataclass(slots=True)
class _TTFFontData:
    """Parsed TrueType metrics and cmap tables cached for fast repeated PDF exports."""

    font_name: str
    raw_bytes: bytes
    compressed_bytes: bytes
    units_per_em: int
    ascent: int
    descent: int
    bbox: tuple[int, int, int, int]
    widths: list[int]  # indexed by GID, scaled to 1000-unit PDF glyph space
    cmap_bmp: dict[int, int]  # codepoint -> GID (BMP)
    cmap_f12: list[tuple[int, int, int]]  # (start_cp, end_cp, start_gid)

    def glyph_id(self, cp: int) -> int:
        gid = self.cmap_bmp.get(cp)
        if gid is not None:
            return gid
        if self.cmap_f12:
            lo = 0
            hi = len(self.cmap_f12) - 1
            while lo <= hi:
                mid = (lo + hi) // 2
                s_cp, e_cp, s_gid = self.cmap_f12[mid]
                if cp < s_cp:
                    hi = mid - 1
                elif cp > e_cp:
                    lo = mid + 1
                else:
                    return s_gid + (cp - s_cp)
        return 0

    def glyph_width_1000(self, gid: int) -> int:
        if 0 <= gid < len(self.widths):
            return self.widths[gid]
        return self.widths[-1] if self.widths else 600


def _parse_ttf_bytes(raw: bytes, font_name: str) -> _TTFFontData | None:
    if len(raw) < 12:
        return None
    sfnt_ver, num_tables = struct.unpack_from(">IH", raw, 0)
    if sfnt_ver not in (0x00010000, 0x74727565):  # TrueType 1.0 or 'true'
        return None

    tables: dict[bytes, tuple[int, int]] = {}
    pos = 12
    for _ in range(num_tables):
        if pos + 16 > len(raw):
            return None
        tag = raw[pos : pos + 4]
        _chk, offset, length = struct.unpack_from(">III", raw, pos + 4)
        tables[tag] = (offset, length)
        pos += 16

    required = (b"head", b"hhea", b"maxp", b"hmtx", b"cmap")
    if not all(t in tables for t in required):
        return None

    # head
    head_off, head_len = tables[b"head"]
    if head_len < 54 or head_off + 54 > len(raw):
        return None
    units_per_em = struct.unpack_from(">H", raw, head_off + 18)[0] or 1000
    x_min, y_min, x_max, y_max = struct.unpack_from(">hhhh", raw, head_off + 36)

    # hhea
    hhea_off, hhea_len = tables[b"hhea"]
    if hhea_len < 36 or hhea_off + 36 > len(raw):
        return None
    ascent, descent = struct.unpack_from(">hh", raw, hhea_off + 4)
    num_hmetrics = struct.unpack_from(">H", raw, hhea_off + 34)[0]

    # maxp
    maxp_off, maxp_len = tables[b"maxp"]
    if maxp_len < 6 or maxp_off + 6 > len(raw):
        return None
    num_glyphs = struct.unpack_from(">H", raw, maxp_off + 4)[0]
    if num_glyphs == 0 or num_hmetrics == 0:
        return None

    # hmtx
    hmtx_off, hmtx_len = tables[b"hmtx"]
    if hmtx_off + num_hmetrics * 4 > len(raw):
        return None
    scale = 1000.0 / float(units_per_em)
    widths: list[int] = []
    last_adv = 600
    for i in range(num_hmetrics):
        adv, _lsb = struct.unpack_from(">Hh", raw, hmtx_off + i * 4)
        last_adv = int(round(adv * scale))
        widths.append(last_adv)
    if num_glyphs > num_hmetrics:
        widths.extend([last_adv] * (num_glyphs - num_hmetrics))

    # cmap
    cmap_off, cmap_len = tables[b"cmap"]
    if cmap_len < 4 or cmap_off + 4 > len(raw):
        return None
    _ver, num_subtables = struct.unpack_from(">HH", raw, cmap_off)
    f4_offset: int | None = None
    f12_offset: int | None = None
    for i in range(num_subtables):
        rec_pos = cmap_off + 4 + i * 8
        if rec_pos + 8 > len(raw):
            break
        plat_id, enc_id, sub_rel = struct.unpack_from(">HHI", raw, rec_pos)
        sub_abs = cmap_off + sub_rel
        if sub_abs + 2 > len(raw):
            continue
        fmt = struct.unpack_from(">H", raw, sub_abs)[0]
        if fmt == 12 and (plat_id == 3 and enc_id == 10 or plat_id == 0):
            if f12_offset is None or (plat_id == 3 and enc_id == 10):
                f12_offset = sub_abs
        elif fmt == 4 and ((plat_id == 3 and enc_id == 1) or plat_id == 0):
            if f4_offset is None or (plat_id == 3 and enc_id == 1):
                f4_offset = sub_abs

    cmap_bmp: dict[int, int] = {}
    if f4_offset is not None and f4_offset + 14 <= len(raw):
        seg_count_x2 = struct.unpack_from(">H", raw, f4_offset + 6)[0]
        seg_count = seg_count_x2 // 2
        end_pos = f4_offset + 14
        start_pos = end_pos + seg_count * 2 + 2
        delta_pos = start_pos + seg_count * 2
        range_pos = delta_pos + seg_count * 2
        if range_pos + seg_count * 2 <= len(raw):
            for i in range(seg_count):
                end_cp = struct.unpack_from(">H", raw, end_pos + i * 2)[0]
                start_cp = struct.unpack_from(">H", raw, start_pos + i * 2)[0]
                id_delta = struct.unpack_from(">h", raw, delta_pos + i * 2)[0]
                id_range_off = struct.unpack_from(">H", raw, range_pos + i * 2)[0]
                if start_cp == 0xFFFF and end_cp == 0xFFFF:
                    break
                cur_range_addr = range_pos + i * 2
                for cp in range(start_cp, end_cp + 1):
                    if id_range_off == 0:
                        gid = (cp + id_delta) & 0xFFFF
                    else:
                        g_addr = cur_range_addr + id_range_off + 2 * (cp - start_cp)
                        if g_addr + 2 > len(raw):
                            continue
                        raw_gid = struct.unpack_from(">H", raw, g_addr)[0]
                        if raw_gid == 0:
                            continue
                        gid = (raw_gid + id_delta) & 0xFFFF
                    if gid != 0 and gid < num_glyphs:
                        cmap_bmp[cp] = gid

    cmap_f12: list[tuple[int, int, int]] = []
    if f12_offset is not None and f12_offset + 16 <= len(raw):
        num_groups = struct.unpack_from(">I", raw, f12_offset + 12)[0]
        g_pos = f12_offset + 16
        for _ in range(num_groups):
            if g_pos + 12 > len(raw):
                break
            s_cp, e_cp, s_gid = struct.unpack_from(">III", raw, g_pos)
            cmap_f12.append((s_cp, e_cp, s_gid))
            g_pos += 12
        cmap_f12.sort(key=lambda g: g[0])

    # Confirm the font actually supports Russian Cyrillic letters
    test_font = _TTFFontData(
        font_name=font_name,
        raw_bytes=raw,
        compressed_bytes=b"",
        units_per_em=units_per_em,
        ascent=int(round(ascent * scale)),
        descent=int(round(descent * scale)),
        bbox=(
            int(round(x_min * scale)),
            int(round(y_min * scale)),
            int(round(x_max * scale)),
            int(round(y_max * scale)),
        ),
        widths=widths,
        cmap_bmp=cmap_bmp,
        cmap_f12=cmap_f12,
    )
    if test_font.glyph_id(ord("А")) == 0 or test_font.glyph_id(ord("я")) == 0:
        return None

    test_font.compressed_bytes = zlib.compress(raw, level=6)
    return test_font


@lru_cache(maxsize=2)
def _discover_cyrillic_ttf() -> _TTFFontData | None:
    """Locate and parse a system TrueType font with Cyrillic support."""
    candidates: list[Path] = []
    win_dir = os.environ.get("WINDIR")
    if win_dir:
        fonts_dir = Path(win_dir) / "Fonts"
        for fname in ("arial.ttf", "segoeui.ttf", "tahoma.ttf", "calibri.ttf"):
            candidates.append(fonts_dir / fname)
    for raw_p in _TTF_CANDIDATES:
        candidates.append(Path(raw_p))

    seen: set[str] = set()
    for path in candidates:
        key = str(path).lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            if not path.is_file():
                continue
            raw = path.read_bytes()
        except OSError:
            continue
        clean_name = "".join(ch for ch in path.stem if ch.isalnum()) or "ChatBKFont"
        parsed = _parse_ttf_bytes(raw, clean_name)
        if parsed is not None:
            return parsed
    return None


def _transliterate_fallback(text: str) -> str:
    out: list[str] = []
    for ch in text:
        if ch in _TRANSLIT_MAP:
            out.append(_TRANSLIT_MAP[ch])
        elif 32 <= ord(ch) <= 126:
            out.append(ch)
        else:
            out.append("?")
    return "".join(out)


def _pdf_escape_winansi(text: str) -> str:
    s = _transliterate_fallback(text)
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


class _PDFWriter:
    """Low-level streaming PDF 1.4 builder with Type0 Unicode TTF or Helvetica fallback."""

    def __init__(self, ttf: _TTFFontData | None) -> None:
        self.ttf = ttf
        self.used_gids: dict[int, int] = {}  # gid -> unicode codepoint
        self.pages: list[list[str]] = []
        self._cur_cmds: list[str] = []
        self.cursor_y: float = PAGE_H - MARGIN_TOP
        self.new_page()

    def new_page(self) -> None:
        self._cur_cmds = []
        self.pages.append(self._cur_cmds)
        self.cursor_y = PAGE_H - MARGIN_TOP

    def ensure_space(self, height: float) -> None:
        if self.cursor_y - height < MARGIN_BOTTOM:
            self.new_page()

    def measure_text(self, text: str, font_size: float) -> float:
        if not text:
            return 0.0
        if self.ttf is None:
            return len(_transliterate_fallback(text)) * font_size * 0.54
        total_units = 0
        for ch in text:
            cp = ord(ch)
            gid = self.ttf.glyph_id(cp)
            if gid == 0 and cp != 0x20:
                gid = self.ttf.glyph_id(ord("?")) or self.ttf.glyph_id(ord(" "))
            total_units += self.ttf.glyph_width_1000(gid)
        return (total_units / 1000.0) * font_size

    def wrap_text(self, text: str, font_size: float, max_width: float) -> list[str]:
        """Word-wrap text using exact glyph widths, breaking overly long tokens safely."""
        result: list[str] = []
        for raw_para in text.splitlines() or [""]:
            para = raw_para.replace("\t", "    ")
            if not para.strip():
                result.append("")
                continue

            words = para.split(" ")
            current = ""
            for word in words:
                candidate = f"{current} {word}" if current else word
                if self.measure_text(candidate, font_size) <= max_width:
                    current = candidate
                    continue
                if current:
                    result.append(current)
                    current = ""
                if self.measure_text(word, font_size) <= max_width:
                    current = word
                else:
                    # Hard-break long URLs or unbroken tokens
                    piece = ""
                    for ch in word:
                        if piece and self.measure_text(piece + ch, font_size) > max_width:
                            result.append(piece)
                            piece = ch
                        else:
                            piece += ch
                    current = piece
            if current:
                result.append(current)
        return result

    def _encode_text_operand(self, text: str) -> str:
        if self.ttf is None:
            return f"({_pdf_escape_winansi(text)})"
        hex_parts: list[str] = []
        for ch in text:
            cp = ord(ch)
            gid = self.ttf.glyph_id(cp)
            if gid == 0:
                if cp in (0x09, 0x0A, 0x0D):
                    continue
                fallback_cp = ord(" ") if ch.isspace() else ord("?")
                gid = self.ttf.glyph_id(fallback_cp)
                self.used_gids.setdefault(gid, fallback_cp)
            else:
                self.used_gids.setdefault(gid, cp)
            hex_parts.append(f"{gid:04X}")
        return "<" + "".join(hex_parts) + ">"

    def draw_text(
        self,
        x: float,
        y: float,
        text: str,
        font_size: float = 10.0,
        rgb: tuple[float, float, float] = (0.08, 0.11, 0.17),
        target_cmds: list[str] | None = None,
    ) -> None:
        if not text:
            return
        cmds = self._cur_cmds if target_cmds is None else target_cmds
        operand = self._encode_text_operand(text)
        r, g, b = rgb
        cmds.append(
            f"BT {r:.3f} {g:.3f} {b:.3f} rg /F1 {font_size:.2f} Tf "
            f"1 0 0 1 {x:.2f} {y:.2f} Tm {operand} Tj ET"
        )

    def draw_rule(
        self,
        x1: float,
        y: float,
        x2: float,
        width: float = 0.6,
        rgb: tuple[float, float, float] = (0.85, 0.88, 0.92),
        target_cmds: list[str] | None = None,
    ) -> None:
        cmds = self._cur_cmds if target_cmds is None else target_cmds
        r, g, b = rgb
        cmds.append(
            f"q {r:.3f} {g:.3f} {b:.3f} RG {width:.2f} w "
            f"{x1:.2f} {y:.2f} m {x2:.2f} {y:.2f} l S Q"
        )

    def draw_rect(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        fill_rgb: tuple[float, float, float],
    ) -> None:
        r, g, b = fill_rgb
        self._cur_cmds.append(
            f"q {r:.3f} {g:.3f} {b:.3f} rg {x:.2f} {y:.2f} {w:.2f} {h:.2f} re f Q"
        )

    def write_wrapped_block(
        self,
        text: str,
        font_size: float = 10.0,
        line_height: float = 14.0,
        indent: float = 0.0,
        rgb: tuple[float, float, float] = (0.08, 0.11, 0.17),
    ) -> None:
        lines = self.wrap_text(text, font_size, CONTENT_W - indent)
        for line in lines:
            self.ensure_space(line_height)
            self.cursor_y -= line_height
            if line:
                self.draw_text(MARGIN_X + indent, self.cursor_y + 3.0, line, font_size, rgb)

    def _build_tounicode_cmap(self) -> bytes:
        entries = sorted(self.used_gids.items())
        lines: list[str] = [
            "/CIDInit /ProcSet findresource begin",
            "12 dict begin",
            "begincmap",
            "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
            "/CMapName /Adobe-Identity-UCS def",
            "/CMapType 2 def",
            "1 begincodespacerange",
            "<0000> <FFFF>",
            "endcodespacerange",
        ]
        for start in range(0, len(entries), 100):
            chunk = entries[start : start + 100]
            lines.append(f"{len(chunk)} beginbfchar")
            for gid, cp in chunk:
                u16_hex = chr(cp).encode("utf-16-be").hex().upper()
                lines.append(f"<{gid:04X}> <{u16_hex}>")
            lines.append("endbfchar")
        lines.extend(
            [
                "endcmap",
                "CMapName currentdict /CMap defineresource pop",
                "end",
                "end",
            ]
        )
        return "\n".join(lines).encode("ascii")

    def _build_widths_array(self) -> str:
        assert self.ttf is not None
        gids = sorted(set(self.used_gids.keys()) | {0})
        segments: list[str] = []
        idx = 0
        while idx < len(gids):
            start_gid = gids[idx]
            run_widths = [self.ttf.glyph_width_1000(start_gid)]
            j = idx + 1
            while j < len(gids) and gids[j] == gids[j - 1] + 1:
                run_widths.append(self.ttf.glyph_width_1000(gids[j]))
                j += 1
            w_str = " ".join(str(w) for w in run_widths)
            segments.append(f"{start_gid} [{w_str}]")
            idx = j
        return "[" + " ".join(segments) + "]"

    def finalize_bytes(self) -> bytes:
        """Assemble pages with footers, font objects, xref table, and %%EOF."""
        total_pages = len(self.pages)
        for p_idx, page_cmds in enumerate(self.pages, start=1):
            footer_txt = f"Стр. {p_idx} / {total_pages}"
            fw = self.measure_text(footer_txt, 8.5)
            self.draw_rule(
                MARGIN_X,
                MARGIN_BOTTOM - 12.0,
                PAGE_W - MARGIN_X,
                width=0.5,
                rgb=(0.86, 0.89, 0.93),
                target_cmds=page_cmds,
            )
            self.draw_text(
                (PAGE_W - fw) / 2.0,
                MARGIN_BOTTOM - 24.0,
                footer_txt,
                font_size=8.5,
                rgb=(0.42, 0.48, 0.56),
                target_cmds=page_cmds,
            )

        objects: list[bytes] = []

        def add_obj(body: bytes) -> int:
            objects.append(body)
            return len(objects)

        # Reserve slots 1 (Catalog) and 2 (Pages)
        add_obj(b"")
        add_obj(b"")

        # Font objects
        if self.ttf is not None:
            font_stream = self.ttf.compressed_bytes
            font_file_id = add_obj(
                (
                    f"<< /Length {len(font_stream)} /Length1 {len(self.ttf.raw_bytes)} "
                    f"/Filter /FlateDecode >>\nstream\n"
                ).encode("ascii")
                + font_stream
                + b"\nendstream"
            )
            x1, y1, x2, y2 = self.ttf.bbox
            font_desc_id = add_obj(
                (
                    f"<< /Type /FontDescriptor /FontName /{self.ttf.font_name} "
                    f"/Flags 32 /FontBBox [{x1} {y1} {x2} {y2}] "
                    f"/ItalicAngle 0 /Ascent {self.ttf.ascent} /Descent {self.ttf.descent} "
                    f"/CapHeight {self.ttf.ascent} /StemV 80 "
                    f"/FontFile2 {font_file_id} 0 R >>"
                ).encode("ascii")
            )
            widths_str = self._build_widths_array()
            cid_font_id = add_obj(
                (
                    f"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /{self.ttf.font_name} "
                    f"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
                    f"/FontDescriptor {font_desc_id} 0 R "
                    f"/DW 600 /W {widths_str} /CIDToGIDMap /Identity >>"
                ).encode("ascii")
            )
            tounicode_raw = self._build_tounicode_cmap()
            tounicode_comp = zlib.compress(tounicode_raw, level=6)
            tounicode_id = add_obj(
                (
                    f"<< /Length {len(tounicode_comp)} /Filter /FlateDecode >>\nstream\n"
                ).encode("ascii")
                + tounicode_comp
                + b"\nendstream"
            )
            font_id = add_obj(
                (
                    f"<< /Type /Font /Subtype /Type0 /BaseFont /{self.ttf.font_name} "
                    f"/Encoding /Identity-H "
                    f"/DescendantFonts [{cid_font_id} 0 R] "
                    f"/ToUnicode {tounicode_id} 0 R >>"
                ).encode("ascii")
            )
        else:
            font_id = add_obj(
                b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"
            )

        # Page content streams and Page objects
        page_ids: list[int] = []
        for page_cmds in self.pages:
            stream_raw = "\n".join(page_cmds).encode("ascii")
            stream_comp = zlib.compress(stream_raw, level=6)
            content_id = add_obj(
                (
                    f"<< /Length {len(stream_comp)} /Filter /FlateDecode >>\nstream\n"
                ).encode("ascii")
                + stream_comp
                + b"\nendstream"
            )
            page_id = add_obj(
                (
                    f"<< /Type /Page /Parent 2 0 R "
                    f"/MediaBox [0 0 {PAGE_W:.2f} {PAGE_H:.2f}] "
                    f"/Resources << /Font << /F1 {font_id} 0 R >> >> "
                    f"/Contents {content_id} 0 R >>"
                ).encode("ascii")
            )
            page_ids.append(page_id)

        kids_str = " ".join(f"{pid} 0 R" for pid in page_ids)
        objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
        objects[1] = f"<< /Type /Pages /Kids [{kids_str}] /Count {len(page_ids)} >>".encode("ascii")

        # Assemble final PDF binary with accurate xref offsets
        out = bytearray()
        out.extend(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets: list[int] = [0]
        for obj_num, body in enumerate(objects, start=1):
            offsets.append(len(out))
            out.extend(f"{obj_num} 0 obj\n".encode("ascii"))
            out.extend(body)
            out.extend(b"\nendobj\n")

        xref_pos = len(out)
        out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
        out.extend(b"0000000000 65535 f \n")
        for off in offsets[1:]:
            out.extend(f"{off:010d} 00000 n \n".encode("ascii"))

        out.extend(
            (
                f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
                f"startxref\n{xref_pos}\n%%EOF\n"
            ).encode("ascii")
        )
        return bytes(out)


def _format_pdf_media(media: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for item in media:
        kind = str(item.get("kind") or "other")
        label = _MEDIA_KIND_RU.get(kind, "Вложение")
        fname = str(item.get("filename") or "").strip()
        if item.get("missing"):
            reason = str(item.get("missing_reason") or "медиа не экспортировано")
            lines.append(f"[{label}: {reason}]" if not fname else f"[{label}: {fname} — {reason}]")
        else:
            lines.append(f"[{label}: {fname}]" if fname else f"[{label}]")
    return lines


def export_chat_pdf(db: ArchiveDB, target_id: str, output_path: Path) -> Path:
    """Export a chat or merged group to a clean Cyrillic-capable multi-page PDF document."""
    chat = db.get_chat(target_id)
    if chat is None:
        raise ValueError(f"Чат не найден: {target_id}")

    ttf = _discover_cyrillic_ttf()
    pdf = _PDFWriter(ttf)

    custom_map = db.get_custom_platform_map()
    sources = chat.get("sources") or []
    sources_str = format_source_label(sources, custom_map, sep=", ") or "Локальный архив"
    multi_source = len(sources) > 1

    # Gather date bounds quickly via first/last message if available
    first_day: str | None = None
    last_day: str | None = None
    first_page = db.get_messages(target_id, offset=0, limit=1)
    total_count = int(first_page.get("total", 0))
    if first_page["messages"]:
        dt0 = _unix_sec_to_dt(int(first_page["messages"][0]["timestamp_utc"]))
        first_day = dt0.strftime("%d.%m.%Y")
    if total_count > 0:
        last_page = db.get_messages(target_id, offset=max(0, total_count - 1), limit=1)
        if last_page["messages"]:
            dt1 = _unix_sec_to_dt(int(last_page["messages"][0]["timestamp_utc"]))
            last_day = dt1.strftime("%d.%m.%Y")

    # Document Header
    title_text = str(chat.get("title") or "Переписка")
    pdf.write_wrapped_block(title_text, font_size=16.0, line_height=21.0, rgb=(0.06, 0.12, 0.24))
    meta_parts = [f"Источники: {sources_str}", f"Сообщений: {total_count}"]
    if first_day and last_day:
        meta_parts.append(f"Период: {first_day} — {last_day}")
    pdf.write_wrapped_block(" • ".join(meta_parts), font_size=9.5, line_height=13.5, rgb=(0.35, 0.42, 0.52))
    pdf.write_wrapped_block(
        "Экспорт создан программой «Чат БК» (локальный офлайн-архив)",
        font_size=8.5,
        line_height=12.0,
        rgb=(0.48, 0.54, 0.62),
    )
    pdf.cursor_y -= 6.0
    pdf.draw_rule(MARGIN_X, pdf.cursor_y, PAGE_W - MARGIN_X, width=1.0, rgb=(0.15, 0.39, 0.92))
    pdf.cursor_y -= 10.0

    current_day: str | None = None

    for msg in db.iter_all_messages(target_id):
        ts = int(msg["timestamp_utc"])
        dt = _unix_sec_to_dt(ts)
        day_str = dt.strftime("%d.%m.%Y")
        time_str = dt.strftime("%H:%M:%S")

        if day_str != current_day:
            current_day = day_str
            pdf.ensure_space(28.0)
            pdf.cursor_y -= 8.0
            label = f"— {day_str} —"
            lw = pdf.measure_text(label, 9.5)
            pdf.draw_rule(MARGIN_X, pdf.cursor_y - 6.0, (PAGE_W - lw) / 2.0 - 8.0, width=0.5)
            pdf.draw_text((PAGE_W - lw) / 2.0, pdf.cursor_y - 9.0, label, 9.5, (0.38, 0.45, 0.55))
            pdf.draw_rule((PAGE_W + lw) / 2.0 + 8.0, pdf.cursor_y - 6.0, PAGE_W - MARGIN_X, width=0.5)
            pdf.cursor_y -= 18.0

        author = (msg.get("author") or "").strip()
        msg_type = str(msg.get("type") or "text")
        if not author:
            author = "Система" if msg_type == "system" else "Без имени"

        src_short = get_platform_meta(str(msg.get("source") or ""), custom_map).short_label
        src_tag = f" [{src_short}]" if multi_source else ""
        edited_tag = " (изменено)" if msg.get("edited") else ""

        # Author + time header
        pdf.ensure_space(28.0)
        header_y = pdf.cursor_y - 12.0
        author_label = f"{author}{src_tag}"
        author_rgb = (0.42, 0.47, 0.54) if msg_type == "system" else (0.11, 0.31, 0.72)
        pdf.draw_text(MARGIN_X, header_y, author_label, 9.5, author_rgb)
        aw = pdf.measure_text(author_label, 9.5)
        pdf.draw_text(
            MARGIN_X + aw + 8.0,
            header_y,
            f"{time_str}{edited_tag}",
            8.5,
            (0.47, 0.53, 0.62),
        )
        pdf.cursor_y -= 15.0

        # Reply quote
        reply_preview = msg.get("reply_preview")
        if isinstance(reply_preview, dict):
            rep_author = reply_preview.get("author") or "сообщение"
            rep_text = (reply_preview.get("text") or "").replace("\n", " ")
            pdf.write_wrapped_block(
                f"Ответ на {rep_author}: {rep_text}",
                font_size=8.8,
                line_height=12.5,
                indent=10.0,
                rgb=(0.35, 0.43, 0.54),
            )
        elif msg.get("reply_to"):
            pdf.write_wrapped_block(
                f"Ответ на сообщение #{msg['reply_to']}",
                font_size=8.8,
                line_height=12.5,
                indent=10.0,
                rgb=(0.35, 0.43, 0.54),
            )

        # Forwarded header
        if msg.get("forwarded_from"):
            pdf.write_wrapped_block(
                f"Переслано от: {msg['forwarded_from']}",
                font_size=8.8,
                line_height=12.5,
                indent=10.0,
                rgb=(0.35, 0.43, 0.54),
            )

        # Message body
        text = (msg.get("text") or "").strip()
        if msg_type == "deleted" and not text:
            pdf.write_wrapped_block(
                "[Сообщение удалено]",
                font_size=9.5,
                line_height=13.5,
                indent=6.0,
                rgb=(0.50, 0.55, 0.62),
            )
        elif text:
            body_rgb = (0.38, 0.44, 0.52) if msg_type == "system" else (0.08, 0.11, 0.17)
            pdf.write_wrapped_block(text, font_size=10.0, line_height=14.0, indent=6.0, rgb=body_rgb)

        extra = msg.get("extra") or {}
        if msg_type == "poll" and isinstance(extra.get("poll"), dict):
            poll = extra["poll"]
            opts = poll.get("options") or poll.get("answers") or []
            if not text:
                pdf.write_wrapped_block(
                    f"[Опрос] {poll.get('question', '')}",
                    font_size=9.5,
                    line_height=13.5,
                    indent=6.0,
                    rgb=(0.06, 0.38, 0.40),
                )
            already_has_opts = bool(text) and bool(opts) and all(
                str(opt.get("text") or "") and str(opt.get("text")) in text
                for opt in opts
                if isinstance(opt, dict)
            )
            if opts and not already_has_opts:
                for opt in opts:
                    if not isinstance(opt, dict):
                        continue
                    votes = opt.get("voters") if opt.get("voters") is not None else opt.get("votes", 0)
                    pdf.write_wrapped_block(
                        f"• {opt.get('text', '')} ({votes})",
                        font_size=9.0,
                        line_height=12.5,
                        indent=14.0,
                        rgb=(0.25, 0.32, 0.42),
                    )
        elif msg_type == "location" and isinstance(extra.get("location"), dict) and not text:
            loc = extra["location"]
            lat, lon = loc.get("latitude"), loc.get("longitude")
            url = loc.get("url") or ""
            loc_str = f"[Геолокация: {lat}, {lon}] {url}".strip() if lat is not None and lon is not None else f"[Геолокация: {url}]"
            pdf.write_wrapped_block(loc_str, font_size=9.0, line_height=13.0, indent=6.0, rgb=(0.06, 0.38, 0.40))

        # Media notes
        media_list = msg.get("media") or []
        if media_list:
            for mline in _format_pdf_media(media_list):
                pdf.write_wrapped_block(
                    mline,
                    font_size=9.0,
                    line_height=13.0,
                    indent=6.0,
                    rgb=(0.06, 0.42, 0.38),
                )

        # Reactions
        reactions = msg.get("reactions") or []
        if reactions:
            r_parts = [f"{r.get('emoji', '')} {r.get('count', 1)}".strip() for r in reactions if r.get("emoji")]
            if r_parts:
                pdf.write_wrapped_block(
                    "Реакции: " + ", ".join(r_parts),
                    font_size=8.5,
                    line_height=12.0,
                    indent=6.0,
                    rgb=(0.45, 0.50, 0.58),
                )

        pdf.cursor_y -= 6.0

    out = Path(output_path)
    safe_fs_path(out.parent).mkdir(parents=True, exist_ok=True)
    pdf_bytes = pdf.finalize_bytes()
    with open(safe_fs_path(out), "wb") as fp:
        fp.write(pdf_bytes)
    return out


def export_favorites_pdf(
    db: ArchiveDB,
    output_path: Path,
    collection_id: int | None = None,
    title: str | None = None,
) -> Path:
    """Export all favorited messages (or one named collection) as an editorial Cyrillic PDF book."""
    custom_map = db.get_custom_platform_map()
    collection_name: str | None = None
    if collection_id is not None:
        collections = db.list_favorite_collections()
        matched = next((c for c in collections if c["id"] == int(collection_id)), None)
        if matched is None:
            raise ValueError(f"Подборка с ID {collection_id} не найдена.")
        collection_name = str(matched["name"])

    # Stream all favorites in pages of 500 to avoid artificial caps.
    items: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = db.list_favorites(offset=offset, limit=500, collection_id=collection_id)
        batch = page.get("items") or []
        items.extend(batch)
        offset += len(batch)
        if not batch or offset >= int(page.get("total", 0)):
            break

    ttf = _discover_cyrillic_ttf()
    pdf = _PDFWriter(ttf)

    book_title = (
        str(title).strip()
        if title and str(title).strip()
        else (f"Избранное — {collection_name}" if collection_name else "Избранные сообщения")
    )
    now_str = datetime.now(timezone.utc).strftime("%d.%m.%Y")

    # Book Cover / Editorial Header
    pdf.write_wrapped_block(book_title, font_size=18.0, line_height=24.0, rgb=(0.11, 0.11, 0.12))
    meta_parts = [f"Закладок: {len(items)}", f"Собрано: {now_str}"]
    if collection_name:
        meta_parts.insert(0, f"Подборка: {collection_name}")
    pdf.write_wrapped_block(" • ".join(meta_parts), font_size=9.5, line_height=14.0, rgb=(0.35, 0.42, 0.52))
    pdf.write_wrapped_block(
        "Книга воспоминаний создана в «Чат БК» (100% локальный офлайн-архив)",
        font_size=8.5,
        line_height=12.0,
        rgb=(0.48, 0.54, 0.62),
    )
    pdf.cursor_y -= 6.0
    pdf.draw_rule(MARGIN_X, pdf.cursor_y, PAGE_W - MARGIN_X, width=1.0, rgb=(0.48, 0.18, 0.23))
    pdf.cursor_y -= 14.0

    if not items:
        pdf.write_wrapped_block(
            "В этой подборке пока нет сохранённых сообщений.",
            font_size=10.5,
            line_height=15.0,
            rgb=(0.45, 0.46, 0.49),
        )
    else:
        for idx, item in enumerate(items, start=1):
            ts = int(item.get("timestamp_utc") or 0)
            dt = _unix_sec_to_dt(ts)
            date_label = dt.strftime("%d.%m.%Y, %H:%M")
            chat_title = str(item.get("chat_title") or "Переписка")
            src_label = get_platform_meta(str(item.get("source") or ""), custom_map).display_name
            author = str(item.get("author") or "").strip() or "Участник"
            note = str(item.get("note") or "").strip()
            text = str(item.get("text") or "").strip()
            item_coll = str(item.get("collection_name") or "").strip()

            pdf.ensure_space(48.0)

            kicker = f"{idx}. {chat_title} · {src_label} · {date_label}"
            if item_coll and not collection_name:
                kicker += f" · [{item_coll}]"
            pdf.write_wrapped_block(
                kicker,
                font_size=8.5,
                line_height=12.0,
                rgb=(0.48, 0.18, 0.23),
            )
            pdf.write_wrapped_block(
                author,
                font_size=10.0,
                line_height=14.0,
                rgb=(0.11, 0.11, 0.12),
            )

            if text:
                pdf.write_wrapped_block(
                    text,
                    font_size=10.0,
                    line_height=14.5,
                    indent=6.0,
                    rgb=(0.15, 0.16, 0.19),
                )

            media_list = item.get("media") or []
            if media_list:
                for mline in _format_pdf_media(media_list):
                    pdf.write_wrapped_block(
                        mline,
                        font_size=9.0,
                        line_height=13.0,
                        indent=6.0,
                        rgb=(0.17, 0.45, 0.31),
                    )

            if note:
                pdf.write_wrapped_block(
                    f"Заметка: {note}",
                    font_size=9.0,
                    line_height=13.0,
                    indent=8.0,
                    rgb=(0.45, 0.34, 0.18),
                )

            pdf.cursor_y -= 6.0
            if idx < len(items):
                pdf.draw_rule(
                    MARGIN_X,
                    pdf.cursor_y,
                    PAGE_W - MARGIN_X,
                    width=0.45,
                    rgb=(0.88, 0.88, 0.86),
                )
                pdf.cursor_y -= 10.0

    out = Path(output_path)
    safe_fs_path(out.parent).mkdir(parents=True, exist_ok=True)
    pdf_bytes = pdf.finalize_bytes()
    with open(safe_fs_path(out), "wb") as fp:
        fp.write(pdf_bytes)
    return out
