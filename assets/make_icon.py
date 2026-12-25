"""Generate the app icon files (assets/app.png, assets/app.ico) and the
Windows start-up splash (assets/splash.png).

The icon is drawn by src/ui/theme.tile_pixmap (black tile, silver waveform
bars), so the files always match what the running app shows.

    QT_QPA_PLATFORM=offscreen python3 assets/make_icon.py
"""
from __future__ import annotations

import io
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "assets"
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

SIZES = (256, 128, 64, 48, 32, 24, 16)


def main() -> None:
    from PIL import Image
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtWidgets import QApplication

    from src.ui.theme import tile_pixmap

    app = QApplication.instance() or QApplication([])  # noqa: F841 (needed for QPixmap)
    images = []
    for s in SIZES:
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        tile_pixmap(s).save(buf, "PNG")
        images.append(Image.open(io.BytesIO(bytes(buf.data()))).convert("RGBA"))
    images[0].save(OUT / "app.png")
    # Each ICO size gets its own hand-drawn pixmap (small sizes use 5 bars).
    images[0].save(OUT / "app.ico", sizes=[(s, s) for s in SIZES],
                   append_images=images[1:])
    make_splash()
    print(f"Wrote {OUT / 'app.png'}, {OUT / 'app.ico'} and {OUT / 'splash.png'}")


def make_splash(w: int = 360, h: int = 220) -> None:
    """Black card with the silver mark and name, shown by the Windows build
    while it starts (and while it installs itself), so the screen is never
    blank or grey."""
    from PySide6.QtCore import QRectF, Qt
    from PySide6.QtGui import QColor, QFont, QPainter, QPen, QPixmap

    from src.ui.theme import load_fonts, logo_pixmap

    load_fonts()
    pm = QPixmap(w, h)
    pm.fill(QColor("#000000"))
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(QPen(QColor("#2a2a2a"), 1))
    p.drawRect(QRectF(0.5, 0.5, w - 1, h - 1))
    mark = logo_pixmap(84)
    p.drawPixmap((w - 84) // 2, 44, mark)
    f = QFont("Inter")
    f.setPixelSize(20)
    f.setWeight(QFont.Weight.DemiBold)
    p.setFont(f)
    p.setPen(QColor("#f2f2f2"))
    p.drawText(QRectF(0, 138, w, 30), Qt.AlignmentFlag.AlignCenter, "Waveform")
    f.setPixelSize(12)
    f.setWeight(QFont.Weight.Normal)
    p.setFont(f)
    p.setPen(QColor("#8a8a8a"))
    p.drawText(QRectF(0, 166, w, 20), Qt.AlignmentFlag.AlignCenter, "Starting…")
    p.end()
    pm.save(str(OUT / "splash.png"), "PNG")


if __name__ == "__main__":
    main()
