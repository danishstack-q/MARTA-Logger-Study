"""Generate a crisp multi-size PNG-in-ICO shield/check icon using pure Python stdlib."""

from __future__ import annotations

import math
from pathlib import Path
import struct
import zlib


def png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def dist_to_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    denom = dx * dx + dy * dy
    if denom == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / denom))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def render_icon_png(size: int) -> bytes:
    rows: list[bytes] = []
    half = (size - 1) / 2.0
    pad = size * 0.08
    radius = size * 0.24
    inner_half = half - pad - radius

    for y in range(size):
        row = bytearray([0])  # filter type 0
        ny = (y / size)
        for x in range(size):
            nx = (x / size)
            # Rounded-square SDF
            dx = max(abs(x - half) - inner_half, 0.0)
            dy = max(abs(y - half) - inner_half, 0.0)
            sdf = math.hypot(dx, dy) - radius

            if sdf > 1.0:
                row.extend((0, 0, 0, 0))
                continue

            alpha = max(0.0, min(1.0, 1.0 - sdf)) if sdf > 0 else 1.0

            # Glass blue -> teal gradient background
            t = 0.55 * nx + 0.45 * ny
            r = 22.0 * (1.0 - t) + 12.0 * t
            g = 94.0 * (1.0 - t) + 165.0 * t
            b = 204.0 * (1.0 - t) + 148.0 * t

            # Subtle top-left glass highlight
            hl = max(0.0, 1.0 - math.hypot(nx - 0.24, ny - 0.20) * 1.65)
            r = min(255.0, r + hl * 85.0)
            g = min(255.0, g + hl * 85.0)
            b = min(255.0, b + hl * 85.0)

            # Shield outline ring
            scx, scy = 0.5, 0.52
            sx = abs(nx - scx) / 0.26
            sy_top = max(0.0, (0.24 - ny) / 0.14)
            in_shield_y = 0.22 <= ny <= 0.78
            shield_width = 0.27 if ny < 0.50 else max(0.0, 0.27 * (1.0 - ((ny - 0.50) / 0.29) ** 1.35))
            d_shield = abs(nx - scx) - shield_width
            if in_shield_y and d_shield <= 0.0:
                # Frosted glass inner shield fill
                r = r * 0.72 + 255.0 * 0.28
                g = g * 0.72 + 255.0 * 0.28
                b = b * 0.72 + 255.0 * 0.28

            # Crisp white checkmark inside shield
            d1 = dist_to_segment(nx, ny, 0.37, 0.51, 0.46, 0.61)
            d2 = dist_to_segment(nx, ny, 0.46, 0.61, 0.64, 0.40)
            d_check = min(d1, d2)
            stroke = 0.048
            if d_check <= stroke + 0.015:
                cov = max(0.0, min(1.0, (stroke + 0.015 - d_check) / 0.018))
                r = r * (1.0 - cov) + 255.0 * cov
                g = g * (1.0 - cov) + 255.0 * cov
                b = b * (1.0 - cov) + 255.0 * cov

            # Subtle border sheen
            if -0.025 * size <= sdf <= 0.5:
                border_cov = max(0.0, 1.0 - abs(sdf + 0.5) / max(1.0, 0.025 * size))
                r = r * (1.0 - 0.35 * border_cov) + 255.0 * (0.35 * border_cov)
                g = g * (1.0 - 0.35 * border_cov) + 255.0 * (0.35 * border_cov)
                b = b * (1.0 - 0.35 * border_cov) + 255.0 * (0.35 * border_cov)

            row.extend((int(round(r)), int(round(g)), int(round(b)), int(round(alpha * 255.0))))
        rows.append(bytes(row))

    raw = b"".join(rows)
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(raw, level=9)
    return b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", ihdr) + png_chunk(b"IDAT", idat) + png_chunk(b"IEND", b"")


def write_ico(out_path: Path, sizes: tuple[int, ...] = (256, 64, 48, 32, 16)) -> None:
    pngs = [(s, render_icon_png(s)) for s in sizes]
    header = struct.pack("<HHH", 0, 1, len(pngs))
    offset = 6 + 16 * len(pngs)
    entries = bytearray()
    payload = bytearray()
    for s, data in pngs:
        dim = 0 if s >= 256 else s
        entries.extend(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset))
        payload.extend(data)
        offset += len(data)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(header + bytes(entries) + bytes(payload))


if __name__ == "__main__":
    target = Path(__file__).resolve().parent.parent / "logger" / "app_icon.ico"
    write_ico(target)
    print(f"Wrote icon: {target} ({target.stat().st_size} bytes)")
