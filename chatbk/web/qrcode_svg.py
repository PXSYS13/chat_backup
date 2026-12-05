"""Zero-dependency pure-Python ISO/IEC 18004 QR Code encoder and SVG renderer.

Supports Byte mode (UTF-8), Error Correction Levels L/M/Q/H (plus "auto" M->L),
Versions 1..10, real GF(256) Reed-Solomon ECC (primitive polynomial 0x11d),
official alignment patterns, BCH(15,5) format info, BCH(18,6) version info
(for versions >= 7), and ISO 8-mask evaluation with penalty scoring.
"""

from __future__ import annotations

import html
from typing import Final

# GF(256) with primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11d)
GF_PRIMITIVE_POLY: Final[int] = 0x11D
FORMAT_XOR_MASK: Final[int] = 0x5412
FORMAT_BCH_POLY: Final[int] = 0x537
VERSION_BCH_POLY: Final[int] = 0x1F25

# ISO/IEC 18004 format level indicator bits (2-bit values)
ECC_FORMAT_BITS: Final[dict[str, int]] = {
    "L": 0b01,
    "M": 0b00,
    "Q": 0b11,
    "H": 0b10,
}

# ISO/IEC 18004 Annex E alignment pattern center coordinates (versions 1..10)
ALIGNMENT_COORDS: Final[dict[int, tuple[int, ...]]] = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
    7: (6, 22, 38),
    8: (6, 24, 42),
    9: (6, 26, 46),
    10: (6, 28, 50),
}

# ISO/IEC 18004 Table 9 RS block parameters for versions 1..10:
# (version, ecc) -> (ec_codewords_per_block, g1_blocks, g1_data_cw, g2_blocks, g2_data_cw)
VERSION_ECC_TABLE: Final[dict[tuple[int, str], tuple[int, int, int, int, int]]] = {
    # Version 1 (21x21, 26 total codewords)
    (1, "L"): (7, 1, 19, 0, 0),
    (1, "M"): (10, 1, 16, 0, 0),
    (1, "Q"): (13, 1, 13, 0, 0),
    (1, "H"): (17, 1, 9, 0, 0),
    # Version 2 (25x25, 44 total codewords)
    (2, "L"): (10, 1, 34, 0, 0),
    (2, "M"): (16, 1, 28, 0, 0),
    (2, "Q"): (22, 1, 22, 0, 0),
    (2, "H"): (28, 1, 16, 0, 0),
    # Version 3 (29x29, 70 total codewords)
    (3, "L"): (15, 1, 55, 0, 0),
    (3, "M"): (26, 1, 44, 0, 0),
    (3, "Q"): (18, 2, 17, 0, 0),
    (3, "H"): (22, 2, 13, 0, 0),
    # Version 4 (33x33, 100 total codewords)
    (4, "L"): (20, 1, 80, 0, 0),
    (4, "M"): (18, 2, 32, 0, 0),
    (4, "Q"): (26, 2, 24, 0, 0),
    (4, "H"): (16, 4, 9, 0, 0),
    # Version 5 (37x37, 134 total codewords)
    (5, "L"): (26, 1, 108, 0, 0),
    (5, "M"): (24, 2, 43, 0, 0),
    (5, "Q"): (18, 2, 15, 2, 16),
    (5, "H"): (22, 2, 11, 2, 12),
    # Version 6 (41x41, 172 total codewords)
    (6, "L"): (18, 2, 68, 0, 0),
    (6, "M"): (16, 4, 27, 0, 0),
    (6, "Q"): (24, 4, 19, 0, 0),
    (6, "H"): (28, 4, 15, 0, 0),
    # Version 7 (45x45, 196 total codewords)
    (7, "L"): (20, 2, 78, 0, 0),
    (7, "M"): (18, 4, 31, 0, 0),
    (7, "Q"): (18, 2, 14, 4, 15),
    (7, "H"): (26, 4, 13, 1, 14),
    # Version 8 (49x49, 242 total codewords)
    (8, "L"): (24, 2, 97, 0, 0),
    (8, "M"): (22, 2, 38, 2, 39),
    (8, "Q"): (22, 4, 18, 2, 19),
    (8, "H"): (26, 4, 14, 2, 15),
    # Version 9 (53x53, 292 total codewords)
    (9, "L"): (30, 2, 116, 0, 0),
    (9, "M"): (22, 3, 36, 2, 37),
    (9, "Q"): (20, 4, 16, 4, 17),
    (9, "H"): (24, 4, 12, 4, 13),
    # Version 10 (57x57, 346 total codewords)
    (10, "L"): (18, 2, 68, 2, 69),
    (10, "M"): (26, 4, 43, 1, 44),
    (10, "Q"): (24, 6, 19, 2, 20),
    (10, "H"): (28, 6, 15, 2, 16),
}

MIN_VERSION: Final[int] = 1
MAX_VERSION: Final[int] = 10


def _build_gf_tables() -> tuple[list[int], list[int]]:
    exp_table = [0] * 512
    log_table = [0] * 256
    val = 1
    for i in range(255):
        exp_table[i] = val
        log_table[val] = i
        val <<= 1
        if val & 0x100:
            val ^= GF_PRIMITIVE_POLY
    for i in range(255, 512):
        exp_table[i] = exp_table[i - 255]
    return exp_table, log_table


_GF_EXP, _GF_LOG = _build_gf_tables()


def gf_mul(a: int, b: int) -> int:
    """Multiply two elements in GF(256) modulo 0x11d."""
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def rs_generator_poly(ec_count: int) -> list[int]:
    """Build Reed-Solomon generator polynomial of degree ``ec_count`` over GF(256).

    Returns coefficients from highest degree (x^ec_count, always 1) to constant term.
    """
    if ec_count < 1:
        raise ValueError("ec_count must be >= 1")
    poly = [1]
    for i in range(ec_count):
        factor = [1, _GF_EXP[i]]
        nxt = [0] * (len(poly) + 1)
        for p_idx, p_coef in enumerate(poly):
            if p_coef == 0:
                continue
            for f_idx, f_coef in enumerate(factor):
                nxt[p_idx + f_idx] ^= gf_mul(p_coef, f_coef)
        poly = nxt
    return poly


def rs_encode_block(data: bytes | list[int], ec_count: int) -> list[int]:
    """Compute ``ec_count`` Reed-Solomon error-correction codewords for a data block."""
    gen = rs_generator_poly(ec_count)
    remainder = [0] * ec_count
    for byte in data:
        factor = (byte & 0xFF) ^ remainder[0]
        remainder = remainder[1:] + [0]
        if factor != 0:
            for i in range(ec_count):
                remainder[i] ^= gf_mul(gen[i + 1], factor)
    return remainder


def compute_format_bits(ecc: str, mask_id: int) -> int:
    """Compute the 15-bit BCH(15,5) QR format information word XORed with 0x5412."""
    level = ecc.upper()
    if level not in ECC_FORMAT_BITS:
        raise ValueError(f"Unsupported ECC level: {ecc!r}")
    if not (0 <= mask_id <= 7):
        raise ValueError(f"Mask ID must be in 0..7, got {mask_id}")

    data = (ECC_FORMAT_BITS[level] << 3) | mask_id
    rem = data << 10
    for shift in range(4, -1, -1):
        if rem & (1 << (shift + 10)):
            rem ^= FORMAT_BCH_POLY << shift
    return ((data << 10) | rem) ^ FORMAT_XOR_MASK


def compute_version_bits(version: int) -> int:
    """Compute the 18-bit BCH(18,6) QR version information word for versions >= 7."""
    if version < 7:
        raise ValueError(f"Version info only applies to version >= 7, got {version}")
    rem = version << 12
    for shift in range(5, -1, -1):
        if rem & (1 << (shift + 12)):
            rem ^= VERSION_BCH_POLY << shift
    return (version << 12) | rem


def _byte_mode_count_bits(version: int) -> int:
    return 8 if version <= 9 else 16


def _total_data_codewords(version: int, ecc: str) -> int:
    _, g1_blocks, g1_data, g2_blocks, g2_data = VERSION_ECC_TABLE[(version, ecc)]
    return g1_blocks * g1_data + g2_blocks * g2_data


def _max_byte_capacity(version: int, ecc: str) -> int:
    total_bits = _total_data_codewords(version, ecc) * 8
    header_bits = 4 + _byte_mode_count_bits(version)
    return (total_bits - header_bits) // 8


def select_version(byte_len: int, ecc: str = "M") -> tuple[int, str]:
    """Select the smallest QR version (1..10) that fits ``byte_len`` bytes in Byte mode.

    When ``ecc="auto"``, prefers ECC level M and falls back to L if payload > V10-M capacity.
    """
    if byte_len < 0:
        raise ValueError("Payload length cannot be negative")
    mode = ecc.upper()
    if mode == "AUTO":
        for level in ("M", "L"):
            for ver in range(MIN_VERSION, MAX_VERSION + 1):
                if byte_len <= _max_byte_capacity(ver, level):
                    return ver, level
        raise ValueError(
            f"Data too large for QR versions {MIN_VERSION}..{MAX_VERSION}: {byte_len} bytes"
        )

    if mode not in ECC_FORMAT_BITS:
        raise ValueError(f"Unsupported ECC level: {ecc!r} (expected L, M, Q, H, or auto)")

    for ver in range(MIN_VERSION, MAX_VERSION + 1):
        if byte_len <= _max_byte_capacity(ver, mode):
            return ver, mode

    max_cap = _max_byte_capacity(MAX_VERSION, mode)
    raise ValueError(
        f"Data too large for QR version {MAX_VERSION} at ECC {mode}: "
        f"{byte_len} bytes (max {max_cap})"
    )


def _encode_byte_codewords(payload: bytes, version: int, ecc: str) -> list[int]:
    total_data_cw = _total_data_codewords(version, ecc)
    capacity_bits = total_data_cw * 8
    count_bits = _byte_mode_count_bits(version)

    bits: list[int] = []

    def _append_bits(value: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((value >> shift) & 1)

    # Mode indicator: Byte mode = 0100
    _append_bits(0b0100, 4)
    # Character count indicator
    _append_bits(len(payload), count_bits)
    # Raw UTF-8 payload bytes
    for b in payload:
        _append_bits(b, 8)

    # Terminator: up to 4 zero bits
    terminator_len = min(4, capacity_bits - len(bits))
    bits.extend([0] * terminator_len)

    # Pad to byte boundary
    while len(bits) % 8 != 0:
        bits.append(0)

    # Convert bits to bytes
    codewords: list[int] = []
    for i in range(0, len(bits), 8):
        byte_val = 0
        for bit in bits[i : i + 8]:
            byte_val = (byte_val << 1) | bit
        codewords.append(byte_val)

    # Pad codewords alternating 0xEC, 0x11
    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(codewords) < total_data_cw:
        codewords.append(pad_bytes[pad_idx])
        pad_idx ^= 1

    return codewords


def _interleave_codewords(data_codewords: list[int], version: int, ecc: str) -> list[int]:
    ec_per_block, g1_blocks, g1_data, g2_blocks, g2_data = VERSION_ECC_TABLE[(version, ecc)]

    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    offset = 0

    for _ in range(g1_blocks):
        block = data_codewords[offset : offset + g1_data]
        offset += g1_data
        data_blocks.append(block)
        ec_blocks.append(rs_encode_block(block, ec_per_block))

    for _ in range(g2_blocks):
        block = data_codewords[offset : offset + g2_data]
        offset += g2_data
        data_blocks.append(block)
        ec_blocks.append(rs_encode_block(block, ec_per_block))

    result: list[int] = []
    max_data_len = max(len(b) for b in data_blocks)
    for i in range(max_data_len):
        for block in data_blocks:
            if i < len(block):
                result.append(block[i])

    for i in range(ec_per_block):
        for ec_block in ec_blocks:
            result.append(ec_block[i])

    return result


def _place_function_patterns(
    version: int,
) -> tuple[list[list[bool]], list[list[bool]]]:
    """Create initial matrix and function-module mask with all fixed ISO patterns."""
    size = 21 + 4 * (version - 1)
    modules = [[False] * size for _ in range(size)]
    is_function = [[False] * size for _ in range(size)]

    def _set_func(r: int, c: int, dark: bool) -> None:
        modules[r][c] = dark
        is_function[r][c] = True

    def _draw_finder(top: int, left: int) -> None:
        # 7x7 finder pattern plus 1-module light separator border inside bounds
        for dr in range(-1, 8):
            r = top + dr
            if not (0 <= r < size):
                continue
            for dc in range(-1, 8):
                c = left + dc
                if not (0 <= c < size):
                    continue
                if 0 <= dr <= 6 and 0 <= dc <= 6:
                    dist = max(abs(dr - 3), abs(dc - 3))
                    dark = dist != 2
                else:
                    dark = False
                _set_func(r, c, dark)

    # 3 Finder patterns + separators
    _draw_finder(0, 0)
    _draw_finder(0, size - 7)
    _draw_finder(size - 7, 0)

    # Timing patterns (row 6 and col 6)
    for i in range(8, size - 8):
        dark = (i % 2) == 0
        if not is_function[6][i]:
            _set_func(6, i, dark)
        if not is_function[i][6]:
            _set_func(i, 6, dark)

    # Alignment patterns (versions >= 2)
    centers = ALIGNMENT_COORDS[version]
    for r_center in centers:
        for c_center in centers:
            # Skip positions overlapping the 3 finder patterns
            if (
                (r_center <= 8 and c_center <= 8)
                or (r_center <= 8 and c_center >= size - 8)
                or (r_center >= size - 8 and c_center <= 8)
            ):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dist = max(abs(dr), abs(dc))
                    _set_func(r_center + dr, c_center + dc, dist != 1)

    # Reserve format info modules + always-dark module at (4*v + 9, 8) == (size - 8, 8)
    for i in range(9):
        if not is_function[8][i]:
            _set_func(8, i, False)
        if not is_function[i][8]:
            _set_func(i, 8, False)
    for i in range(size - 8, size):
        if not is_function[8][i]:
            _set_func(8, i, False)
        if not is_function[i][8]:
            _set_func(i, 8, False)
    _set_func(size - 8, 8, True)

    # Version information blocks for versions >= 7
    if version >= 7:
        ver_bits = compute_version_bits(version)
        for i in range(18):
            bit = bool((ver_bits >> i) & 1)
            a = size - 11 + (i % 3)
            b = i // 3
            _set_func(b, a, bit)  # top-right 6x3 block
            _set_func(a, b, bit)  # bottom-left 3x6 block

    return modules, is_function


def _draw_format_bits(modules: list[list[bool]], ecc: str, mask_id: int) -> None:
    """Write both copies of the 15-bit format information into ``modules`` in-place."""
    size = len(modules)
    fmt = compute_format_bits(ecc, mask_id)

    # Copy 1: around top-left finder
    for i in range(6):
        modules[i][8] = bool((fmt >> i) & 1)
    modules[7][8] = bool((fmt >> 6) & 1)
    modules[8][8] = bool((fmt >> 7) & 1)
    modules[8][7] = bool((fmt >> 8) & 1)
    for i in range(9, 15):
        modules[8][14 - i] = bool((fmt >> i) & 1)

    # Copy 2: top-right (bits 0..7) and bottom-left (bits 8..14)
    for i in range(8):
        modules[8][size - 1 - i] = bool((fmt >> i) & 1)
    for i in range(8, 15):
        modules[size - 15 + i][8] = bool((fmt >> i) & 1)

    # Dark module (always dark)
    modules[size - 8][8] = True


def _place_data_bits(
    modules: list[list[bool]],
    is_function: list[list[bool]],
    codewords: list[int],
) -> None:
    """Place interleaved data & ECC bits in standard ISO zig-zag order."""
    size = len(modules)
    total_bits = len(codewords) * 8
    bit_idx = 0
    upward = True
    col = size - 1

    while col > 0:
        if col == 6:
            # Skip vertical timing pattern column
            col -= 1
        row_range = range(size - 1, -1, -1) if upward else range(size)
        for row in row_range:
            for dc in (0, 1):
                c = col - dc
                if not is_function[row][c]:
                    if bit_idx < total_bits:
                        byte_val = codewords[bit_idx >> 3]
                        bit = bool((byte_val >> (7 - (bit_idx & 7))) & 1)
                        bit_idx += 1
                    else:
                        bit = False  # Remainder bits (0)
                    modules[row][c] = bit
        upward = not upward
        col -= 2


def _mask_condition(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    if mask_id == 7:
        return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0
    raise ValueError(f"Invalid mask_id: {mask_id}")


def _apply_mask(
    base_modules: list[list[bool]],
    is_function: list[list[bool]],
    mask_id: int,
) -> list[list[bool]]:
    size = len(base_modules)
    masked = [row[:] for row in base_modules]
    for r in range(size):
        func_row = is_function[r]
        out_row = masked[r]
        for c in range(size):
            if not func_row[c] and _mask_condition(mask_id, r, c):
                out_row[c] = not out_row[c]
    return masked


_FINDER_PATTERN_A: Final[tuple[bool, ...]] = (
    True, False, True, True, True, False, True, False, False, False, False
)
_FINDER_PATTERN_B: Final[tuple[bool, ...]] = (
    False, False, False, False, True, False, True, True, True, False, True
)


def _evaluate_penalty(matrix: list[list[bool]]) -> int:
    """Compute total ISO/IEC 18004 Section 7.8.3.1 mask penalty score."""
    size = len(matrix)
    penalty = 0

    # Rule 1: 5+ consecutive same-color modules in rows and columns
    # Rule 3: finder-like 1:1:3:1:1 with 4 light modules on either side
    for r in range(size):
        row = matrix[r]
        run_color = row[0]
        run_len = 1
        for c in range(1, size):
            if row[c] == run_color:
                run_len += 1
            else:
                if run_len >= 5:
                    penalty += 3 + (run_len - 5)
                run_color = row[c]
                run_len = 1
        if run_len >= 5:
            penalty += 3 + (run_len - 5)

        for c in range(size - 10):
            window = tuple(row[c : c + 11])
            if window == _FINDER_PATTERN_A or window == _FINDER_PATTERN_B:
                penalty += 40

    for c in range(size):
        col = [matrix[r][c] for r in range(size)]
        run_color = col[0]
        run_len = 1
        for r in range(1, size):
            if col[r] == run_color:
                run_len += 1
            else:
                if run_len >= 5:
                    penalty += 3 + (run_len - 5)
                run_color = col[r]
                run_len = 1
        if run_len >= 5:
            penalty += 3 + (run_len - 5)

        for r in range(size - 10):
            window = tuple(col[r : r + 11])
            if window == _FINDER_PATTERN_A or window == _FINDER_PATTERN_B:
                penalty += 40

    # Rule 2: 2x2 blocks of identical color
    for r in range(size - 1):
        row0 = matrix[r]
        row1 = matrix[r + 1]
        for c in range(size - 1):
            v = row0[c]
            if v == row0[c + 1] == row1[c] == row1[c + 1]:
                penalty += 3

    # Rule 4: Balance of dark vs light modules
    dark = sum(1 for row in matrix for cell in row if cell)
    total = size * size
    k = abs(dark * 20 - total * 10) // total
    penalty += k * 10

    return penalty


def encode_qr_matrix(data: str | bytes, ecc: str = "M") -> list[list[bool]]:
    """Encode UTF-8 string or raw bytes into an ISO/IEC 18004 QR boolean matrix.

    ``True`` represents a dark module, ``False`` represents a light module.
    """
    payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    version, resolved_ecc = select_version(len(payload), ecc=ecc)

    data_cw = _encode_byte_codewords(payload, version, resolved_ecc)
    interleaved = _interleave_codewords(data_cw, version, resolved_ecc)

    base_modules, is_function = _place_function_patterns(version)
    _place_data_bits(base_modules, is_function, interleaved)

    best_matrix: list[list[bool]] | None = None
    best_penalty: int | None = None

    for mask_id in range(8):
        candidate = _apply_mask(base_modules, is_function, mask_id)
        _draw_format_bits(candidate, resolved_ecc, mask_id)
        score = _evaluate_penalty(candidate)
        if best_penalty is None or score < best_penalty:
            best_penalty = score
            best_matrix = candidate

    assert best_matrix is not None
    return best_matrix


def render_qr_svg(
    data: str,
    module_size: int = 6,
    border: int = 4,
    fg: str = "#111827",
    bg: str = "#ffffff",
    ecc: str = "auto",
) -> str:
    """Render ``data`` as a compact, crisp standalone SVG QR code using a single ``<path>``."""
    if module_size < 1:
        raise ValueError("module_size must be >= 1")
    if border < 0:
        raise ValueError("border must be >= 0")

    matrix = encode_qr_matrix(data, ecc=ecc)
    n = len(matrix)
    total_modules = n + 2 * border
    px_size = total_modules * module_size

    # Merge contiguous horizontal dark runs into minimal SVG path commands
    path_parts: list[str] = []
    for r, row in enumerate(matrix):
        y = (r + border) * module_size
        c = 0
        while c < n:
            if not row[c]:
                c += 1
                continue
            start_c = c
            while c < n and row[c]:
                c += 1
            run_w = (c - start_c) * module_size
            x = (start_c + border) * module_size
            path_parts.append(f"M{x} {y}h{run_w}v{module_size}h-{run_w}z")

    path_d = "".join(path_parts)
    safe_bg = html.escape(bg, quote=True)
    safe_fg = html.escape(fg, quote=True)

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'viewBox="0 0 {px_size} {px_size}" '
        f'width="{px_size}" height="{px_size}" '
        f'role="img" aria-label="QR-код для загрузки с телефона" '
        f'shape-rendering="crispEdges">'
        f'<rect width="100%" height="100%" fill="{safe_bg}"/>'
        f'<path fill="{safe_fg}" d="{path_d}"/>'
        f"</svg>"
    )
