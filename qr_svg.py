"""
qr_svg.py
Pure-Python offline ISO/IEC 18004 QR Code matrix and SVG generator (Byte mode).
Supports QR Versions 1 through 20 across Error Correction Levels L, M, Q, and H,
rendering crisp <svg> output with standard 4-module quiet zone and zero external dependencies.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple, Union


class QREncodeError(ValueError):
    """Raised when input data cannot be encoded as a QR SVG."""


# ---------------------------------------------------------------------------
# Galois Field GF(256) arithmetic (primitive polynomial 0x11D)
# ---------------------------------------------------------------------------
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256

_val = 1
for _i in range(255):
    _GF_EXP[_i] = _val
    _GF_LOG[_val] = _i
    _val <<= 1
    if _val & 0x100:
        _val ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


_RS_POLY_CACHE: Dict[int, List[int]] = {}


def _rs_generator_poly(ec_count: int) -> List[int]:
    cached = _RS_POLY_CACHE.get(ec_count)
    if cached is not None:
        return cached
    poly = [1]
    for i in range(ec_count):
        factor = [1, _GF_EXP[i]]
        nxt = [0] * (len(poly) + 1)
        for pi, pv in enumerate(poly):
            for fi, fv in enumerate(factor):
                nxt[pi + fi] ^= _gf_mul(pv, fv)
        poly = nxt
    _RS_POLY_CACHE[ec_count] = poly
    return poly


def _rs_remainder(data: List[int], ec_count: int) -> List[int]:
    gen = _rs_generator_poly(ec_count)
    buf = list(data) + [0] * ec_count
    for i in range(len(data)):
        coef = buf[i]
        if coef != 0:
            for j in range(1, len(gen)):
                buf[i + j] ^= _gf_mul(gen[j], coef)
    return buf[len(data) :]


# ---------------------------------------------------------------------------
# ISO/IEC 18004 Tables (Versions 1-20)
# ---------------------------------------------------------------------------
# Alignment pattern center coordinates per version (ISO 18004 Table E.1)
_ALIGNMENT_COORDS: Dict[int, List[int]] = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
    7: [6, 22, 38],
    8: [6, 24, 42],
    9: [6, 26, 46],
    10: [6, 28, 50],
    11: [6, 30, 54],
    12: [6, 32, 58],
    13: [6, 34, 62],
    14: [6, 26, 46, 66],
    15: [6, 26, 48, 70],
    16: [6, 26, 50, 74],
    17: [6, 30, 54, 78],
    18: [6, 30, 56, 82],
    19: [6, 30, 58, 86],
    20: [6, 34, 62, 90],
}

# Remainder bits per version (ISO 18004 Table 1)
_REMAINDER_BITS: Dict[int, int] = {
    1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7, 7: 0,
    8: 0, 9: 0, 10: 0, 11: 0, 12: 0, 13: 0,
    14: 3, 15: 3, 16: 3, 17: 3, 18: 3, 19: 3, 20: 3,
}

# EC block specs: (ec_cw_per_block, g1_blocks, g1_data_cw, g2_blocks, g2_data_cw)
# Indexed by (version, ec_level) from ISO/IEC 18004 Table 9.
_EC_SPECS: Dict[int, Dict[str, Tuple[int, int, int, int, int]]] = {
    1: {
        "L": (7, 1, 19, 0, 0),
        "M": (10, 1, 16, 0, 0),
        "Q": (13, 1, 13, 0, 0),
        "H": (17, 1, 9, 0, 0),
    },
    2: {
        "L": (10, 1, 34, 0, 0),
        "M": (16, 1, 28, 0, 0),
        "Q": (22, 1, 22, 0, 0),
        "H": (28, 1, 16, 0, 0),
    },
    3: {
        "L": (15, 1, 55, 0, 0),
        "M": (26, 1, 44, 0, 0),
        "Q": (18, 2, 17, 0, 0),
        "H": (22, 2, 13, 0, 0),
    },
    4: {
        "L": (20, 1, 80, 0, 0),
        "M": (18, 2, 32, 0, 0),
        "Q": (26, 2, 24, 0, 0),
        "H": (16, 4, 9, 0, 0),
    },
    5: {
        "L": (26, 1, 108, 0, 0),
        "M": (24, 2, 43, 0, 0),
        "Q": (18, 2, 15, 2, 16),
        "H": (22, 2, 11, 2, 12),
    },
    6: {
        "L": (18, 2, 68, 0, 0),
        "M": (16, 4, 27, 0, 0),
        "Q": (24, 4, 19, 0, 0),
        "H": (28, 4, 15, 0, 0),
    },
    7: {
        "L": (20, 2, 78, 0, 0),
        "M": (18, 4, 31, 0, 0),
        "Q": (18, 2, 14, 4, 15),
        "H": (26, 4, 13, 1, 14),
    },
    8: {
        "L": (24, 2, 97, 0, 0),
        "M": (22, 2, 38, 2, 39),
        "Q": (22, 4, 18, 2, 19),
        "H": (26, 4, 14, 2, 15),
    },
    9: {
        "L": (30, 2, 116, 0, 0),
        "M": (22, 3, 36, 2, 37),
        "Q": (20, 4, 16, 4, 17),
        "H": (24, 4, 12, 4, 13),
    },
    10: {
        "L": (18, 2, 68, 2, 69),
        "M": (26, 4, 43, 1, 44),
        "Q": (24, 6, 19, 2, 20),
        "H": (28, 6, 15, 2, 16),
    },
    11: {
        "L": (20, 4, 81, 0, 0),
        "M": (30, 1, 50, 4, 51),
        "Q": (28, 4, 22, 4, 23),
        "H": (24, 3, 12, 8, 13),
    },
    12: {
        "L": (24, 2, 92, 2, 93),
        "M": (22, 6, 36, 2, 37),
        "Q": (26, 4, 20, 6, 21),
        "H": (28, 7, 14, 4, 15),
    },
    13: {
        "L": (26, 4, 107, 0, 0),
        "M": (22, 8, 37, 1, 38),
        "Q": (24, 8, 20, 4, 21),
        "H": (22, 12, 11, 4, 12),
    },
    14: {
        "L": (30, 3, 115, 1, 116),
        "M": (24, 4, 40, 5, 41),
        "Q": (20, 11, 16, 5, 17),
        "H": (24, 11, 12, 5, 13),
    },
    15: {
        "L": (22, 5, 87, 1, 88),
        "M": (24, 5, 41, 5, 42),
        "Q": (30, 5, 24, 7, 25),
        "H": (24, 11, 12, 7, 13),
    },
    16: {
        "L": (24, 5, 98, 1, 99),
        "M": (28, 7, 45, 3, 46),
        "Q": (24, 15, 19, 2, 20),
        "H": (30, 3, 15, 13, 16),
    },
    17: {
        "L": (28, 1, 107, 5, 108),
        "M": (28, 10, 46, 1, 47),
        "Q": (28, 1, 22, 15, 23),
        "H": (28, 2, 14, 17, 15),
    },
    18: {
        "L": (30, 5, 120, 1, 121),
        "M": (26, 9, 43, 4, 44),
        "Q": (28, 17, 22, 1, 23),
        "H": (28, 2, 14, 19, 15),
    },
    19: {
        "L": (28, 3, 113, 4, 114),
        "M": (26, 3, 44, 11, 45),
        "Q": (26, 17, 21, 4, 22),
        "H": (26, 9, 13, 16, 14),
    },
    20: {
        "L": (28, 3, 107, 5, 108),
        "M": (26, 3, 41, 13, 42),
        "Q": (30, 15, 24, 5, 25),
        "H": (28, 15, 15, 10, 16),
    },
}

_EC_LEVEL_BITS = {"L": 1, "M": 0, "Q": 3, "H": 2}


def _total_data_codewords(version: int, ec_level: str) -> int:
    _, g1_n, g1_k, g2_n, g2_k = _EC_SPECS[version][ec_level]
    return g1_n * g1_k + g2_n * g2_k


def _select_version(payload_len: int, ec_level: str) -> int:
    for v in range(1, 21):
        count_bits = 8 if v <= 9 else 16
        needed_bits = 4 + count_bits + payload_len * 8
        cap_bits = _total_data_codewords(v, ec_level) * 8
        if needed_bits <= cap_bits:
            return v
    max_bytes = (_total_data_codewords(20, ec_level) * 8 - 20) // 8
    raise QREncodeError(
        f"QR payload ({payload_len} bytes) exceeds max supported length ({max_bytes} bytes at level {ec_level})."
    )


def _encode_data_codewords(payload: bytes, version: int, ec_level: str) -> List[int]:
    total_data_cw = _total_data_codewords(version, ec_level)
    cap_bits = total_data_cw * 8
    count_bits = 8 if version <= 9 else 16

    bits: List[int] = []

    def _append_bits(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    # Byte mode indicator = 0100
    _append_bits(0b0100, 4)
    _append_bits(len(payload), count_bits)
    for b in payload:
        _append_bits(b, 8)

    # Terminator up to 4 zero bits
    term = min(4, cap_bits - len(bits))
    bits.extend([0] * term)

    # Pad to byte boundary
    while len(bits) % 8 != 0:
        bits.append(0)

    codewords: List[int] = []
    for i in range(0, len(bits), 8):
        cw = 0
        for b in bits[i : i + 8]:
            cw = (cw << 1) | b
        codewords.append(cw)

    # Alternate pad bytes 0xEC, 0x11
    pad_cycle = (0xEC, 0x11)
    idx = 0
    while len(codewords) < total_data_cw:
        codewords.append(pad_cycle[idx & 1])
        idx += 1

    return codewords


def _interleave_blocks(data_cw: List[int], version: int, ec_level: str) -> List[int]:
    ec_cw_len, g1_n, g1_k, g2_n, g2_k = _EC_SPECS[version][ec_level]
    data_blocks: List[List[int]] = []
    ec_blocks: List[List[int]] = []

    offset = 0
    for _ in range(g1_n):
        blk = data_cw[offset : offset + g1_k]
        offset += g1_k
        data_blocks.append(blk)
        ec_blocks.append(_rs_remainder(blk, ec_cw_len))
    for _ in range(g2_n):
        blk = data_cw[offset : offset + g2_k]
        offset += g2_k
        data_blocks.append(blk)
        ec_blocks.append(_rs_remainder(blk, ec_cw_len))

    result: List[int] = []
    max_data_len = max(len(b) for b in data_blocks)
    for col in range(max_data_len):
        for blk in data_blocks:
            if col < len(blk):
                result.append(blk[col])

    for col in range(ec_cw_len):
        for blk in ec_blocks:
            result.append(blk[col])

    return result


def _bch_format_info(ec_level: str, mask_id: int) -> int:
    data = (_EC_LEVEL_BITS[ec_level] << 3) | mask_id
    d = data << 10
    gen = 0x537
    for shift in range(14, 9, -1):
        if (d >> shift) & 1:
            d ^= gen << (shift - 10)
    return ((data << 10) | d) ^ 0x5412


def _bch_version_info(version: int) -> int:
    d = version << 12
    gen = 0x1F25
    for shift in range(17, 11, -1):
        if (d >> shift) & 1:
            d ^= gen << (shift - 12)
    return (version << 12) | d


def _build_base_matrix(version: int) -> Tuple[List[List[int]], List[List[bool]]]:
    """Return (matrix, is_function) with finders, timing, alignment, and version patterns placed."""
    size = 17 + 4 * version
    mat = [[0] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def _set_func(r: int, c: int, val: int) -> None:
        mat[r][c] = val
        func[r][c] = True

    def _place_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if dr in (-1, 7) or dc in (-1, 7):
                    _set_func(r, c, 0)
                elif dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4):
                    _set_func(r, c, 1)
                else:
                    _set_func(r, c, 0)

    _place_finder(0, 0)
    _place_finder(0, size - 7)
    _place_finder(size - 7, 0)

    # Timing patterns
    for i in range(8, size - 8):
        bit = 1 if i % 2 == 0 else 0
        if not func[6][i]:
            _set_func(6, i, bit)
        if not func[i][6]:
            _set_func(i, 6, bit)

    # Alignment patterns (skip only the 3 finder+separator corners, NOT timing row/col 6)
    coords = _ALIGNMENT_COORDS[version]
    for r in coords:
        for c in coords:
            if (r <= 8 and c <= 8) or (r <= 8 and c >= size - 8) or (r >= size - 8 and c <= 8):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = 1 if (abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)) else 0
                    _set_func(r + dr, c + dc, val)

    # Reserve format info modules
    for i in range(9):
        if i != 6:
            func[8][i] = True
            func[i][8] = True
    for i in range(8):
        func[8][size - 1 - i] = True
        if i < 7:
            func[size - 1 - i][8] = True
    _set_func(size - 8, 8, 1)  # Dark module

    # Version info (V >= 7)
    if version >= 7:
        vinfo = _bch_version_info(version)
        for i in range(18):
            bit = (vinfo >> i) & 1
            r = i // 3
            c = size - 11 + (i % 3)
            _set_func(r, c, bit)
            _set_func(c, r, bit)

    return mat, func


def _place_data_bits(
    mat: List[List[int]],
    func: List[List[bool]],
    bitstream: List[int],
) -> None:
    size = len(mat)
    bit_idx = 0
    total_bits = len(bitstream)
    col = size - 1
    upward = True

    while col > 0:
        if col == 6:
            col -= 1
        row_range = range(size - 1, -1, -1) if upward else range(size)
        for r in row_range:
            for dc in (0, -1):
                c = col + dc
                if not func[r][c]:
                    mat[r][c] = bitstream[bit_idx] if bit_idx < total_bits else 0
                    bit_idx += 1
        upward = not upward
        col -= 2


def _apply_format_info(mat: List[List[int]], ec_level: str, mask_id: int) -> None:
    size = len(mat)
    fmt = _bch_format_info(ec_level, mask_id)
    # Bit 14 (MSB) -> Bit 0 (LSB)
    for i in range(15):
        bit = (fmt >> (14 - i)) & 1
        # Copy 1 around top-left finder
        if i < 6:
            mat[8][i] = bit
        elif i == 6:
            mat[8][7] = bit
        elif i == 7:
            mat[8][8] = bit
        elif i == 8:
            mat[7][8] = bit
        else:
            mat[14 - i][8] = bit

        # Copy 2 around bottom-left and top-right finders
        if i < 7:
            mat[size - 1 - i][8] = bit
        else:
            mat[8][size - 15 + i] = bit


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
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _penalty_score(mat: List[List[int]]) -> int:
    size = len(mat)
    penalty = 0

    # Rule 1: 5+ consecutive same-color modules in row or column
    for r in range(size):
        run = 1
        for c in range(1, size):
            if mat[r][c] == mat[r][c - 1]:
                run += 1
            else:
                if run >= 5:
                    penalty += 3 + (run - 5)
                run = 1
        if run >= 5:
            penalty += 3 + (run - 5)

    for c in range(size):
        run = 1
        for r in range(1, size):
            if mat[r][c] == mat[r - 1][c]:
                run += 1
            else:
                if run >= 5:
                    penalty += 3 + (run - 5)
                run = 1
        if run >= 5:
            penalty += 3 + (run - 5)

    # Rule 2: 2x2 same-color blocks
    for r in range(size - 1):
        for c in range(size - 1):
            v = mat[r][c]
            if v == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                penalty += 3

    # Rule 3: 1:1:3:1:1 finder-like ratio with 4 light modules adjacent
    pat1 = (1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0)
    pat2 = (0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1)
    for r in range(size):
        row = mat[r]
        for c in range(size - 10):
            seg = tuple(row[c : c + 11])
            if seg == pat1 or seg == pat2:
                penalty += 40
    for c in range(size):
        for r in range(size - 10):
            seg = tuple(mat[r + k][c] for k in range(11))
            if seg == pat1 or seg == pat2:
                penalty += 40

    # Rule 4: proportion of dark modules away from 50%
    dark = sum(sum(row) for row in mat)
    pct = (dark * 100.0) / float(size * size)
    prev5 = int(pct // 5) * 5
    next5 = prev5 + 5
    penalty += min(abs(prev5 - 50) // 5, abs(next5 - 50) // 5) * 10

    return penalty


def encode_qr_matrix(
    data: Union[str, bytes],
    ec_level: str = "M",
) -> List[List[bool]]:
    """
    Encode `data` into an ISO-18004 QR boolean matrix (True = dark module).
    Uses Byte mode and selects the smallest QR version (1..20) that fits.
    """
    if data is None:
        raise QREncodeError("QR data cannot be empty.")
    if isinstance(data, str):
        if not data.strip():
            raise QREncodeError("QR data cannot be empty.")
        payload = data.encode("utf-8")
    elif isinstance(data, (bytes, bytearray)):
        payload = bytes(data)
        if not payload:
            raise QREncodeError("QR data cannot be empty.")
    else:
        raise QREncodeError("QR data must be a string or bytes.")

    lvl = (ec_level or "M").strip().upper()
    if lvl not in _EC_LEVEL_BITS:
        raise QREncodeError(f"Unsupported QR error correction level '{ec_level}'. Use L, M, Q, or H.")

    version = _select_version(len(payload), lvl)
    data_cw = _encode_data_codewords(payload, version, lvl)
    interleaved = _interleave_blocks(data_cw, version, lvl)

    bitstream: List[int] = []
    for cw in interleaved:
        for shift in range(7, -1, -1):
            bitstream.append((cw >> shift) & 1)
    bitstream.extend([0] * _REMAINDER_BITS[version])

    base_mat, func = _build_base_matrix(version)
    _place_data_bits(base_mat, func, bitstream)

    size = len(base_mat)
    best_mat: Optional[List[List[int]]] = None
    best_score = 1 << 30

    for mask_id in range(8):
        cand = [row[:] for row in base_mat]
        for r in range(size):
            for c in range(size):
                if not func[r][c] and _mask_condition(mask_id, r, c):
                    cand[r][c] ^= 1
        _apply_format_info(cand, lvl, mask_id)
        score = _penalty_score(cand)
        if score < best_score:
            best_score = score
            best_mat = cand

    assert best_mat is not None
    return [[bool(cell) for cell in row] for row in best_mat]


def render_qr_svg(
    data: Union[str, bytes],
    *,
    ec_level: str = "M",
    quiet_zone: int = 4,
    size: int = 256,
    dark_color: str = "#09090b",
    light_color: str = "#ffffff",
) -> str:
    """
    Render an offline crisp SVG string for `data` with run-length merged horizontal paths
    and a standard quiet zone.
    """
    if quiet_zone < 0 or quiet_zone > 16:
        raise QREncodeError("quiet_zone must be between 0 and 16.")
    if size < 32 or size > 2048:
        raise QREncodeError("size must be between 32 and 2048.")

    matrix = encode_qr_matrix(data, ec_level=ec_level)
    dim = len(matrix)
    total = dim + 2 * quiet_zone

    path_parts: List[str] = []
    for r, row in enumerate(matrix):
        c = 0
        while c < dim:
            if row[c]:
                start = c
                while c < dim and row[c]:
                    c += 1
                width = c - start
                path_parts.append(f"M{start + quiet_zone} {r + quiet_zone}h{width}v1h-{width}z")
            else:
                c += 1

    path_d = "".join(path_parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'width="{size}" height="{size}" role="img" aria-label="QR code" '
        f'shape-rendering="crispEdges">'
        f'<rect width="{total}" height="{total}" fill="{light_color}"/>'
        f'<path d="{path_d}" fill="{dark_color}"/>'
        f"</svg>"
    )


qr_to_svg = render_qr_svg
