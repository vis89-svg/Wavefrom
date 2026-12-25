"""Generate the app icon files (assets/app.png, assets/app.ico).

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
    print(f"Wrote {OUT / 'app.png'} and {OUT / 'app.ico'}")


if __name__ == "__main__":
    main()
