"""
Generate placeholder PNG icons for FlowMongo using only Python stdlib.
Run once:  python Images/generate_icons.py
"""

import struct
import zlib
from pathlib import Path

OUT = Path(__file__).parent


def solid_png(width: int, height: int, r: int, g: int, b: int) -> bytes:
    """Build a solid-color RGB PNG with no external dependencies."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = chunk(
        b"IHDR",
        struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0),  # 8-bit RGB
    )

    raw_rows = b""
    row = b"\x00" + bytes([r, g, b] * width)   # filter byte 0x00 per row
    raw_rows = row * height

    idat = chunk(b"IDAT", zlib.compress(raw_rows, 9))
    iend = chunk(b"IEND", b"")

    return b"\x89PNG\r\n\x1a\n" + ihdr + idat + iend


# (R, G, B)  — tweak colors here to match your taste
ICONS: dict = {
    "app.png":        (71,  162,  72),   # MongoDB green
    "mongo.png":      (71,  162,  72),   # MongoDB green
    "database.png":   (52,  120, 246),   # blue
    "collection.png": (147,  50, 236),   # purple
    "add.png":        (34,  197,  94),   # green
    "remove.png":     (239,  68,  68),   # red
    "error.png":      (239,  68,  68),   # red
    "test.png":       (251, 146,  60),   # orange
    "copy.png":       (100, 116, 139),   # slate
    "back.png":       (148, 163, 184),   # light slate
}

for filename, (r, g, b) in ICONS.items():
    path = OUT / filename
    path.write_bytes(solid_png(32, 32, r, g, b))
    print(f"  created  {path}")

print("Done.")
