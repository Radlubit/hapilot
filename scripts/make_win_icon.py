"""Generate Windows .ico and .png from hapilot/icon.svg using PySide6."""

import os
import struct
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QIODevice, Qt
from PySide6.QtGui import QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer


def render_svg(renderer: QSvgRenderer, size: int) -> QImage:
    img = QImage(size, size, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)
    painter = QPainter(img)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    renderer.render(painter)
    painter.end()
    return img


def image_to_png_bytes(img: QImage) -> bytes:
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    data = bytes(buf.data())
    buf.close()
    return data


def image_to_dib_bytes(img: QImage) -> bytes:
    w, h = img.width(), img.height()
    img = img.convertToFormat(QImage.Format.Format_ARGB32)
    bpl = img.bytesPerLine()
    raw = bytes(img.constBits())
    row_len = w * 4

    xor_rows = bytearray()
    for y in range(h - 1, -1, -1):
        start = y * bpl
        xor_rows.extend(raw[start : start + row_len])

    and_row_len = ((w + 31) // 32) * 4
    and_mask = bytearray(and_row_len * h)
    for y in range(h):
        src_y = h - 1 - y
        row_off = src_y * bpl
        dst_off = y * and_row_len
        for x in range(w):
            alpha = raw[row_off + x * 4 + 3]
            if alpha < 128:
                and_mask[dst_off + (x // 8)] |= 0x80 >> (x % 8)

    header = struct.pack(
        "<IiiHHIIiiII",
        40,
        w,
        h * 2,
        1,
        32,
        0,
        len(xor_rows) + len(and_mask),
        0,
        0,
        0,
        0,
    )
    return header + bytes(xor_rows) + bytes(and_mask)


def build_ico(renderer: QSvgRenderer, out_ico: Path) -> None:
    entries: list[tuple[int, bytes]] = []
    for sz in (16, 32, 48, 64, 128):
        entries.append((sz, image_to_dib_bytes(render_svg(renderer, sz))))
    entries.append((256, image_to_png_bytes(render_svg(renderer, 256))))

    header = struct.pack("<HHH", 0, 1, len(entries))
    dir_entries = bytearray()
    offset = 6 + 16 * len(entries)
    for sz, payload in entries:
        dim = 0 if sz >= 256 else sz
        dir_entries.extend(
            struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(payload), offset)
        )
        offset += len(payload)

    out_ico.parent.mkdir(parents=True, exist_ok=True)
    with out_ico.open("wb") as f:
        f.write(header)
        f.write(dir_entries)
        for _, payload in entries:
            f.write(payload)


def main() -> int:
    if len(sys.argv) != 4:
        print("Usage: make_win_icon.py <input.svg> <output.ico> <output.png>", file=sys.stderr)
        return 2

    svg_path = Path(sys.argv[1])
    ico_path = Path(sys.argv[2])
    png_path = Path(sys.argv[3])

    _app = QGuiApplication(sys.argv[:1])
    renderer = QSvgRenderer(str(svg_path))
    if not renderer.isValid():
        print(f"Invalid SVG: {svg_path}", file=sys.stderr)
        return 1

    png_path.parent.mkdir(parents=True, exist_ok=True)
    img256 = render_svg(renderer, 256)
    if not img256.save(str(png_path), "PNG"):
        print(f"Failed to save PNG: {png_path}", file=sys.stderr)
        return 1

    build_ico(renderer, ico_path)
    print(f"Generated {ico_path} and {png_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())