"""Shared look for the app windows: AMOLED black, Inter type, logo.

One place for colors and fonts so the main window, History, Settings, the
login screen and the setup window stay consistent.
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (QColor, QIcon, QLinearGradient, QPainter,
                           QPainterPath, QPen, QPixmap)

# ── Palette ──────────────────────────────────────────────────────────────────
# "Silver": AMOLED black, white fading to grey. Soft red only for problems,
# green only for "all good" ticks and the Ready dot.
BG = "#000000"            # page background (AMOLED black)
SIDEBAR = "#000000"
SURFACE = "#0b0b0b"       # cards, inputs
SURFACE_2 = "#141414"     # pills and value boxes inside cards
SURFACE_HOVER = "#161616"
BORDER = "#1c1c1c"
BORDER_STRONG = "#2a2a2a"
TEXT = "#f2f2f2"
TEXT_SOFT = "#cfcfcf"
TEXT_MUTED = "#8a8a8a"
TEXT_FAINT = "#5e5e5e"
ACCENT = "#e6e6e6"        # silver: primary buttons, toggles, focus
ACCENT_HOVER = "#ffffff"
ACCENT_SOFT = "#161616"   # selected nav item
ON_ACCENT = "#000000"     # text/knob drawn on top of ACCENT
SILVER_TOP = "#ffffff"    # silver gradient, top...
SILVER_BOTTOM = "#8f8f8f" # ...bottom
DANGER = "#F09595"
SUCCESS = "#5DCAA5"


# Primary buttons: solid silver-white with black text.
BUTTON_GRADIENT = "#f2f2f2"
BUTTON_GRADIENT_HOVER = "#ffffff"
SANS = "Inter"  # bundled (assets/fonts), the closest open font to SF Pro

# ── Shared widget styles ─────────────────────────────────────────────────────
INPUTS = f"""
QLineEdit, QComboBox, QPlainTextEdit {{
    background: {SURFACE}; color: {TEXT}; border: 1px solid {BORDER};
    border-radius: 8px; padding: 8px 12px; font: 13px '{SANS}';
    selection-background-color: {ACCENT}; selection-color: {ON_ACCENT};
}}
QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus {{ border: 1px solid #5a5a5a; }}
QLineEdit:disabled, QPlainTextEdit:disabled {{ color: {TEXT_FAINT}; border-color: {SURFACE}; }}
QComboBox::drop-down {{ border: none; width: 24px; }}
QComboBox QAbstractItemView {{
    background: {SURFACE}; color: {TEXT}; border: 1px solid {BORDER};
    selection-background-color: {ACCENT_SOFT}; selection-color: {TEXT};
}}
QCheckBox {{ color: {TEXT}; font: 13px '{SANS}'; spacing: 10px; }}
QCheckBox::indicator {{
    width: 16px; height: 16px; border: 1px solid {BORDER};
    border-radius: 4px; background: {SURFACE};
}}
QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}
"""

BUTTONS = f"""
QPushButton {{
    background: {BUTTON_GRADIENT}; color: {ON_ACCENT}; border: none; border-radius: 8px;
    padding: 8px 20px; font: 500 13px '{SANS}';
}}
QPushButton:hover {{ background: {BUTTON_GRADIENT_HOVER}; }}
QPushButton:disabled {{ background: #1c1c1c; color: {TEXT_FAINT}; }}
QPushButton[kind="ghost"] {{
    background: transparent; color: {TEXT_MUTED}; font: 13px '{SANS}';
    padding: 6px 12px;
}}
QPushButton[kind="ghost"]:hover {{ background: {SURFACE_HOVER}; color: {TEXT}; }}
QPushButton[kind="secondary"] {{
    background: {SURFACE}; color: {TEXT}; border: 1px solid {BORDER};
}}
QPushButton[kind="secondary"]:hover {{ background: {SURFACE_HOVER}; }}
"""

SCROLLBARS = f"""
QScrollArea {{ background: transparent; border: none; }}
QScrollBar:vertical {{ background: transparent; width: 8px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {BORDER}; border-radius: 3px; min-height: 30px; }}
QScrollBar::handle:vertical:hover {{ background: {TEXT_FAINT}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: none; }}
QScrollBar:horizontal {{ height: 0; }}
"""

MENUS = f"""
QMenu {{
    background: {SURFACE}; color: {TEXT}; border: 1px solid {BORDER};
    border-radius: 8px; padding: 4px; font: 13px '{SANS}';
}}
QMenu::item {{ padding: 7px 18px; border-radius: 6px; }}
QMenu::item:selected {{ background: {SURFACE_HOVER}; }}
QToolTip {{
    background: {SURFACE}; color: {TEXT}; border: 1px solid {BORDER};
    padding: 4px 8px; font: 12px '{SANS}';
}}
"""


def page_title_style(size: int = 26) -> str:
    return f"color: {TEXT}; font: 700 {size}px '{SANS}'; background: transparent;"


def heading_style(size: int = 16, weight: int = 600, color: str = TEXT) -> str:
    return f"color: {color}; font: {weight} {size}px '{SANS}'; background: transparent;"


_FONT_FILES = ("Inter-Regular.ttf", "Inter-Medium.ttf", "Inter-SemiBold.ttf",
               "Inter-Bold.ttf")


def load_fonts() -> str | None:
    """Register the bundled Inter fonts with Qt. Returns the family name, or
    None if they couldn't be loaded (Qt then falls back to the system font).
    Call once, after the QApplication exists."""
    from PySide6.QtGui import QFontDatabase
    family = None
    for name in _FONT_FILES:
        fid = QFontDatabase.addApplicationFont(str(_asset_path("fonts/" + name)))
        if fid >= 0 and not family:
            fams = QFontDatabase.applicationFontFamilies(fid)
            family = fams[0] if fams else None
    return family


def label_style(color: str = TEXT_MUTED, size: int = 13, weight: str = "normal") -> str:
    return (f"color: {color}; font: {weight} {size}px '{SANS}'; "
            "background: transparent;")


# ── Logo ─────────────────────────────────────────────────────────────────────
def _asset_path(name: str) -> Path:
    """Asset location in a source checkout or a PyInstaller bundle."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
    return base / "assets" / name


# ── Waveform shape ───────────────────────────────────────────────────────────
# One formula for every waveform in the app (installer, overlay, logo, icon):
# 29 bars under a sine envelope, with three slow sine waves for movement.
WAVE_BARS = 29
LOGO_T = 1.15   # the still frame used for the logo and the idle overlay


def wave_shape(i: int, t: float, n: int = WAVE_BARS) -> tuple[float, float]:
    """(height 0..1, envelope 0..1) of bar `i` at time `t` seconds."""
    x = i / (n - 1)
    env = math.sin(math.pi * x) ** 1.4
    w = (0.55 * math.sin(i * 0.9 + t * 2.1) + 0.3 * math.sin(i * 0.37 - t * 1.3)
         + 0.15 * math.sin(i * 2.3 + t * 3.7))
    return (10 + 44 * env * (0.55 + 0.45 * w)) / 54, env


def _mark_bars() -> list[tuple[float, float]]:
    """The 7 bars of the logo, picked from the 29-bar still frame."""
    frame = [wave_shape(i, LOGO_T) for i in range(WAVE_BARS)]
    return [frame[round(k * (WAVE_BARS - 1) / 6)] for k in range(7)]


def silver_gradient(top: float, bottom: float) -> QLinearGradient:
    g = QLinearGradient(0, top, 0, bottom)
    g.setColorAt(0.0, QColor(SILVER_TOP))
    g.setColorAt(1.0, QColor(SILVER_BOTTOM))
    return g


def _paint_mark(p: QPainter, cx: float, cy: float, unit: float,
                color: str | None, bar_w: float = 1.9, tallest: float = 17.0) -> None:
    """Draw the 7-bar mark centred at (cx, cy); `unit` = px per 1/24 of the box."""
    bars = _mark_bars()
    top = max(h for h, _ in bars)
    span, w = 16.8 * unit, bar_w * unit
    step = span / 6
    p.setPen(Qt.PenStyle.NoPen)
    for k, (h, env) in enumerate(bars):
        bh = max(w, h / top * tallest * unit)
        x = cx - span / 2 + k * step - w / 2
        y = cy - bh / 2
        p.setOpacity(0.55 + 0.45 * env)
        p.setBrush(QColor(color) if color else silver_gradient(y, y + bh))
        p.drawRoundedRect(QRectF(x, y, w, bh), w / 2, w / 2)
    p.setOpacity(1.0)


def logo_pixmap(size: int, color: str | None = None) -> QPixmap:
    """The 7-bar waveform mark in a `size` px square: silver gradient by
    default, or a flat `color`."""
    out = QPixmap(size, size)
    out.fill(Qt.GlobalColor.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    _paint_mark(p, size / 2, size / 2, size / 24, color)
    p.end()
    return out


# ── App tile ─────────────────────────────────────────────────────────────────
TILE_BG = "#0b0b0b"
TILE_EDGE = "#2f2f2f"


def squircle_path(rect: QRectF, n: float = 5.0, steps: int = 120) -> QPainterPath:
    """Superellipse |x|^n + |y|^n = 1 fitted to `rect` (kept for callers)."""
    cx, cy = rect.center().x(), rect.center().y()
    a, b = rect.width() / 2, rect.height() / 2
    path = QPainterPath()
    for i in range(steps + 1):
        t = 2 * math.pi * i / steps
        c, s = math.cos(t), math.sin(t)
        x = cx + a * math.copysign(abs(c) ** (2 / n), c)
        y = cy + b * math.copysign(abs(s) ** (2 / n), s)
        if i == 0:
            path.moveTo(x, y)
        else:
            path.lineTo(x, y)
    path.closeSubpath()
    return path


def tile_pixmap(size: int, *_old_args, **_old_kw) -> QPixmap:
    """The app icon: black rounded tile, thin grey edge, silver bars.
    Above 24 px it carries the 7-bar mark; at 24 px and below, 5 solid
    2-px bars so it stays crisp."""
    out = QPixmap(size, size)
    out.fill(Qt.GlobalColor.transparent)
    u = size / 24
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(TILE_BG))
    p.drawRoundedRect(QRectF(0, 0, size, size), 5.4 * u, 5.4 * u)
    pen = QPen(QColor(TILE_EDGE))
    pen.setWidthF(max(1.0, 0.5 * u))
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    half = pen.widthF() / 2
    p.drawRoundedRect(QRectF(half, half, size - 2 * half, size - 2 * half),
                      5.4 * u - half, 5.4 * u - half)
    if size > 24:
        _paint_mark(p, size / 2, size / 2, u, None, bar_w=1.75, tallest=15.5)
    else:
        heights = [4, 8, 12, 8, 4] if size <= 16 else [6, 12, 17, 12, 6]
        w, gap = 2.0, 1.0          # real pixels
        total = 5 * w + 4 * gap
        x0 = (size - total) / 2
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#d9d9d9"))
        for k, hpx in enumerate(heights):
            hh = hpx * size / 24
            p.drawRoundedRect(QRectF(x0 + k * (w + gap), (size - hh) / 2, w, hh), 1, 1)
    p.end()
    return out


def tray_pixmap(size: int, color: str = "#e6e6e6") -> QPixmap:
    """The plain 5-bar mark for the tray / top bar (no tile)."""
    out = QPixmap(size, size)
    out.fill(Qt.GlobalColor.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(color))
    px = size / 24
    w, gap = 2 * px * 1.2, 1.2 * px
    heights = [4, 8, 12, 8, 4]
    x0 = (size - (5 * w + 4 * gap)) / 2
    for k, h in enumerate(heights):
        hh = h * px * 1.5
        p.drawRoundedRect(QRectF(x0 + k * (w + gap), (size - hh) / 2, w, hh), w / 2, w / 2)
    p.end()
    return out


def app_icon() -> QIcon:
    icon = QIcon()
    for s in (16, 20, 24, 32, 40, 48, 64, 128, 256):
        icon.addPixmap(tile_pixmap(s))
    return icon
