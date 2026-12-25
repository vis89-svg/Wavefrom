"""Persistent dock overlay: idle logo -> one box that changes shape (PySide6).

A single always-on-top window anchored bottom-center, just above the taskbar:
  1. **Idle** -- the bare Waveform logo: 29 thin grey bars (a still frame of
     the installer waveform), no box or border. Hovering turns the bars
     silver, sets them gently waving and slides a round mic out on the
     right; clicking the logo or the mic starts live typing.
  2. **Recording** -- the logo grows into a compact black box (about
     5.25 x 1.35 cm): pulsing white dot, bigger silver bars that follow your
     voice, and a timer; hands-free mode also shows a small stop X.
  3. **Busy** -- the same box shows a spinner with Transcribing / Cleaning
     up / Updating.
  4. **Done** -- the box doubles to 10.5 x 2.7 cm and the text fills it
     (scrolling under the buttons when long). Top right: an X inside a ring
     that fills over 10 s, then the box closes (hover does not pause it). Bottom
     right: translucent icon buttons (Polish only when Groq is on, Send,
     Copy, Expand to 16 x 6 cm, for that box only); short results such as
     "Copied" show as a small tag bottom left.

Sizes are in centimetres, converted from the screen's real dimensions, so
the box measures the same with a ruler on any display.
"""
from __future__ import annotations

import ctypes
import logging
import math
import threading
import time

from src.platform_utils import IS_WINDOWS

from PySide6.QtCore import (QEasingCurve, QElapsedTimer, QPointF, QRect,
                            QRectF, QSize, Qt, QTimer, QVariantAnimation,
                            Signal)
from PySide6.QtGui import (QBrush, QColor, QCursor, QFontMetrics, QPainter,
                           QPainterPath, QPen)
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from src.ui.theme import LOGO_T, WAVE_BARS, silver_gradient, wave_shape

log = logging.getLogger(__name__)

# ── Win32 constants ──────────────────────────────────────────────────────────
_GWL_EXSTYLE = -20
_WS_EX_LAYERED = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_NOACTIVATE = 0x08000000
_HWND_TOPMOST = -1
_SWP_NOMOVE = 0x0002
_SWP_NOSIZE = 0x0001

if IS_WINDOWS:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
else:
    _user32 = None


# ── State helpers ─────────────────────────────────────────────────────────────
# Silver theme: white/grey for every working state, soft red only for errors.
_STATE_COLORS = {
    "recording": "#e6e6e6",
    "transcribing": "#e6e6e6",
    "cleaning": "#e6e6e6",
    "updating": "#e6e6e6",
    "done": "#cfcfcf",
    "error": "#F09595",
    "idle": "#8a8a8a",
}
_BUSY_LABELS = {
    "transcribing": "Transcribing…",
    "cleaning": "Cleaning up…",
    "updating": "Updating…",
}

_LEVEL_DECAY = 0.85
_BAR_COUNT = 18           # level history kept for the recording bars
_AUTO_DISMISS_MS = 10000
_NOTICE_COLOR = "#F09595"  # warnings shown in the box (always worded)

# ── Box geometry (centimetres, converted per screen) ─────────────────────────
_TEXT_CM = 10.5           # text box width
_TEXT_H_CM = 2.7          # text box height
_REC_CM = 5.25            # recording / busy box width
_REC_H_CM = 1.35          # recording / busy box height
_WIDE_CM = 16.0           # expanded box width
_WIDE_H_CM = 6.0          # expanded box height
_STRIP_CM = 0.9           # (kept for callers) strip height in the old layout
_COMPACT_STRIP_CM = 0.62
_RADIUS = 14.0            # corner radius of the box (px)

_DOT_PX = 8               # morph seed size: the box grows from this square
_DOT_GAP_RATIO = 0.75
_DOT_BORDER = 1.5
_MERGE_PHASE = 0.35       # morph progress spent fading the logo out
_MARGIN = 3               # antialiasing room around the painted box
_TASKBAR_GAP = 14         # px between the box and the taskbar
_OPEN_MS = 340
_CLOSE_MS = 280
_RESIZE_MS = 200

# Idle logo: 29 thin bars, about 64 x 15 px, the still frame at LOGO_T.
_LOGO_BAR_W = 1.2
_LOGO_STEP = 2.2          # bar + gap
_LOGO_MAX_H = 15.0
_LOGO_W = WAVE_BARS * _LOGO_STEP
_LOGO_H = 20.0            # canvas height reserved for the logo
_LOGO_GREY = QColor("#9a9a9a")
_WAVE_FPS_MS = 33         # hover wave / recording bars frame interval

# Hover mic: a small round button that slides out to the right of the logo.
_MIC_D = 24               # mic button diameter
_MIC_GAP = 8              # space between the logo and the settled mic
_MIC_SLIDE = 22.0         # px it slides in from
_MIC_OUT_MS = 400
_MIC_IN_MS = 260
_NECK_SNAP = 0.55         # (kept for mic_drop)
_HOVER_POLL_MS = 50       # idle logo is click-through on Windows: poll cursor
_HOVER_PAD = 8            # how close the cursor must get to wake the mic
_MIC_ICON = QColor("#e6e6e6")
_MIC_ICON_HOT = QColor("#ffffff")
_MIC_FILL = QColor("#0b0b0b")
_MIC_FILL_HOT = QColor("#1a1a1a")
_MIC_RING = QColor(138, 138, 138, 140)
_MIC_RING_HOT = QColor("#cfcfcf")

_DOT_FILL = QColor(0, 0, 0)
_DOT_RING = QColor("#8A8A8A")
_BOX_FILL = QColor("#0b0b0b")
_BOX_BORDER = QColor("#2a2a2a")


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _ease(t: float) -> float:
    """Smoothstep: gentle start and end for each morph phase."""
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)


def px_per_cm(screen) -> float:
    """Logical pixels per centimetre on `screen` (falls back to 96 dpi).

    Computed from the screen's size in logical pixels and its physical width
    in millimetres. (Qt's physicalDotsPerInch() is already in logical pixels,
    so dividing it by the scale factor again made everything ~20% too small
    on scaled displays.)
    """
    ppc = 96 / 2.54
    try:
        mm = float(screen.physicalSize().width())
        px = float(screen.geometry().width())
        if mm >= 50.0 and px > 0:
            candidate = px / (mm / 10.0)
            if 15.0 <= candidate <= 120.0:
                ppc = candidate
    except Exception:
        pass
    return max(25.0, min(90.0, ppc))


def morph_shape(t: float, dot: float, box_w: float, box_h: float):
    """Shape at morph progress `t` (0 = dots, 1 = box of box_w x box_h).

    Returns (kind, w, h, payload): for kind "dots", payload is the centre
    offset of the outer dots from the middle one; for "box", it is the corner
    radius. `w`/`h` are the shape's bounding size.
    """
    gap = dot * _DOT_GAP_RATIO
    if t < _MERGE_PHASE:
        a = _ease(t / _MERGE_PHASE)
        offset = (dot + gap) * (1 - a)
        return "dots", dot + 2 * offset, dot, offset
    b = _ease((t - _MERGE_PHASE) / (1 - _MERGE_PHASE))
    w = _lerp(dot, max(box_w, dot), b)
    h = _lerp(dot, max(box_h, dot), b)
    radius = min(_lerp(dot / 2, _RADIUS, b), w / 2, h / 2)
    return "box", w, h, radius


def _ease_out_back(t: float, overshoot: float = 1.0) -> float:
    """Ease out with a small overshoot, so the mic 'lands' like a drop."""
    t = max(0.0, min(1.0, t))
    c1 = 1.70158 * overshoot
    c3 = c1 + 1
    return 1 + c3 * (t - 1) ** 3 + c1 * (t - 1) ** 2


def mic_drop(m: float, dot: float, mic_d: float = _MIC_D):
    """Mic droplet at progress `m` (0 = inside the right dot, 1 = settled).

    Returns (dx, r, neck): the droplet's centre offset from the right dot's
    centre, its radius, and the half-width of the liquid neck joining them
    (0 once it has snapped).
    """
    travel = dot / 2 + _MIC_GAP + mic_d / 2
    dx = travel * _ease_out_back(m, 0.6)
    r = _lerp(dot / 2, mic_d / 2, _ease(min(1.0, m / 0.8)))
    neck = 0.0 if m >= _NECK_SNAP else dot * 0.4 * (1 - m / _NECK_SNAP)
    return dx, r, neck


def idle_half_width(dot: float = _DOT_PX, mic_d: float = _MIC_D) -> float:
    """Half the idle canvas width: logo centred, room for the mic on the
    right (mirrored on the left so the logo stays centred)."""
    return _LOGO_W / 2 + _MIC_GAP + mic_d + 4  # +4: landing overshoot


def paint_logo(p: QPainter, cx: float, cy: float, t: float = LOGO_T,
               silver: bool = False, alpha: float = 1.0, scale: float = 1.0) -> None:
    """The bare idle logo: 29 thin bars centred at (cx, cy). Grey with a
    faint dark edge (so it shows on light backgrounds too), or silver."""
    x0 = cx - _LOGO_W / 2 + (_LOGO_STEP - _LOGO_BAR_W) / 2
    p.save()
    p.setPen(Qt.PenStyle.NoPen)
    for i in range(WAVE_BARS):
        h, env = wave_shape(i, t)
        bh = max(2.0, h * _LOGO_MAX_H * scale)
        r = QRectF(x0 + i * _LOGO_STEP, cy - bh / 2, _LOGO_BAR_W, bh)
        a = alpha * (0.45 + 0.55 * env)
        if a <= 0.01:
            continue
        p.setOpacity(a * 0.22)
        p.setBrush(QColor(0, 0, 0))
        p.drawRoundedRect(r.adjusted(-0.4, -0.4, 0.4, 0.4), 0.8, 0.8)
        p.setOpacity(a)
        p.setBrush(QBrush(silver_gradient(r.top(), r.bottom())) if silver
                   else QBrush(_LOGO_GREY))
        p.drawRoundedRect(r, 0.6, 0.6)
    p.restore()


def draw_mic_icon(p: QPainter, c: QPointF, r: float, color: QColor) -> None:
    """Standard microphone line icon inside a circle of radius `r` at `c`:
    capsule head, U-shaped holder, stem and base."""
    s = r / 11.0
    pen = QPen(color, max(1.0, 1.4 * s))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.save()
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    head_cy = c.y() - 1.8 * s
    p.drawRoundedRect(QRectF(c.x() - 2.6 * s, head_cy - 4.4 * s, 5.2 * s, 8.8 * s),
                      2.6 * s, 2.6 * s)
    u = QRectF(c.x() - 4.6 * s, head_cy - 3.2 * s, 9.2 * s, 9.2 * s)
    p.drawArc(u, 180 * 16, 180 * 16)
    stem_top = u.bottom()
    p.drawLine(QPointF(c.x(), stem_top), QPointF(c.x(), stem_top + 2.2 * s))
    p.drawLine(QPointF(c.x() - 2.6 * s, stem_top + 2.2 * s),
               QPointF(c.x() + 2.6 * s, stem_top + 2.2 * s))
    p.restore()


def format_elapsed(ms: int) -> str:
    secs = max(0, int(ms // 1000))
    return f"{secs // 60}:{secs % 60:02d}"


# Remembered "expanded" choice (patched in tests so they never touch it).
def load_expanded_pref() -> bool:
    try:
        from PySide6.QtCore import QSettings
        return bool(QSettings("Waveform", "Waveform").value(
            "overlay/expanded", False, type=bool))
    except Exception:
        return False


def save_expanded_pref(expanded: bool) -> None:
    try:
        from PySide6.QtCore import QSettings
        QSettings("Waveform", "Waveform").setValue("overlay/expanded", expanded)
    except Exception as e:
        log.debug("Could not save overlay width preference: %s", e)


# ── Win32 helpers ─────────────────────────────────────────────────────────────
def _set_click_through_linux(widget, interactive: bool) -> None:
    """Linux equivalent of WS_EX_TRANSPARENT: clear/restore the window's
    X11 input shape on XCB (Xorg/XWayland), or fall back to Qt's
    WindowTransparentForInput flag on native Wayland."""
    try:
        from PySide6.QtGui import QGuiApplication
        platform = QGuiApplication.platformName() or ""
        if platform.startswith("xcb"):
            from src.linux_x11 import set_input_shape
            set_input_shape(int(widget.winId()), interactive)
            return
        # Native Wayland (or offscreen): use Qt's own input-transparent flag.
        was_visible = widget.isVisible()
        widget.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, not interactive)
        widget.setWindowFlag(
            Qt.WindowType.WindowTransparentForInput, not interactive)
        if was_visible:
            widget.show()
            widget.raise_()
    except Exception as e:
        log.debug("Linux click-through toggle failed: %s", e)


def _set_window_ex_style(hwnd: int, interactive: bool) -> None:
    """Apply WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE, and
    toggle WS_EX_TRANSPARENT on/off for click-through."""
    try:
        GetWindowLongPtrW = _user32.GetWindowLongPtrW
        SetWindowLongPtrW = _user32.SetWindowLongPtrW
        style = GetWindowLongPtrW(hwnd, _GWL_EXSTYLE)
        if interactive:
            style = style & ~_WS_EX_TRANSPARENT
        else:
            style = style | _WS_EX_TRANSPARENT
        new_style = style | _WS_EX_LAYERED | _WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE
        SetWindowLongPtrW(hwnd, _GWL_EXSTYLE, new_style)
    except Exception as e:
        log.debug("Click-through toggle failed: %s", e)


# ── Painted widgets ───────────────────────────────────────────────────────────
class WaveformBars(QWidget):
    """Recording bars: the logo's 29-bar shape, bigger and silver, moving
    with time and scaled by the live mic level fed through push_level(db)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._levels: list[float] = [-70.0] * _BAR_COUNT
        self._amp = 0.12
        self._bar_w = 2.5
        self._gap = 2.2
        self._t0 = time.monotonic()
        self._timer = QTimer(self)
        self._timer.setInterval(_WAVE_FPS_MS)
        self._timer.timeout.connect(self._frame)
        self.setFixedHeight(18)
        self.setMinimumWidth(24)

    def set_height(self, h: int) -> None:
        self.setFixedHeight(h)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_bar_size(self, bar_w: float, gap: float) -> None:
        self._bar_w, self._gap = bar_w, gap

    def reset(self) -> None:
        self._levels = [-70.0] * _BAR_COUNT
        self._amp = 0.12
        self.update()

    def start(self) -> None:
        self._t0 = time.monotonic()
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()

    @property
    def animating(self) -> bool:
        return self._timer.isActive()

    def push_level(self, db: float) -> None:
        self._levels.append(float(db))
        if len(self._levels) > _BAR_COUNT:
            self._levels = self._levels[-_BAR_COUNT:]

    def tick_decay(self) -> None:
        # Decay toward silence (-70 dB). Scaling the raw (negative) dB value
        # would instead push every bar toward 0 dB, i.e. full height.
        self._levels = [-70.0 + (v + 70.0) * _LEVEL_DECAY for v in self._levels]
        self.update()

    def level_fraction(self) -> float:
        """0 (silence) .. 1 (loud) from the last few level readings."""
        recent = max(self._levels[-3:])
        return max(0.0, min(1.0, (recent + 70.0) / 60.0))

    def _frame(self) -> None:
        target = 0.12 + 0.88 * self.level_fraction()
        self._amp += (target - self._amp) * 0.35
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        n = WAVE_BARS
        bw, gap = self._bar_w, self._gap
        total = n * bw + (n - 1) * gap
        if total > w:  # squeeze to fit a narrow box
            k = w / total
            bw, gap, total = bw * k, gap * k, w
        x0 = (w - total) / 2
        t = (time.monotonic() - self._t0) * 2.2
        p.setPen(Qt.PenStyle.NoPen)
        for i in range(n):
            sh, env = wave_shape(i, t)
            bh = max(2.0, sh * h * self._amp)
            y = (h - bh) / 2
            p.setOpacity(0.45 + 0.55 * env)
            p.setBrush(QBrush(silver_gradient(y, y + bh)))
            p.drawRoundedRect(QRectF(x0 + i * (bw + gap), y, bw, bh), bw / 2, bw / 2)


class StatusDot(QWidget):
    """Small round status light; pulses while recording."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(8, 8)
        self._color = QColor(_STATE_COLORS["idle"])
        self._pulse = False
        self._t0 = time.monotonic()
        self._timer = QTimer(self)
        self._timer.setInterval(50)
        self._timer.timeout.connect(self.update)

    def set_state(self, color: str, pulse: bool) -> None:
        self._color = QColor(color)
        self._pulse = pulse
        if pulse:
            self._t0 = time.monotonic()
            self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        c = QColor(self._color)
        if self._pulse:
            phase = (time.monotonic() - self._t0) % 1.2 / 1.2
            c.setAlphaF(0.3 + 0.7 * (0.5 + 0.5 * math.cos(phase * 2 * math.pi)))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(c))
        d = self.width() - 1
        p.drawEllipse(QRectF(0.5, 0.5, d, d))


class Spinner(QWidget):
    """Rotating arc: the 'buffering' ring shown while text is processed."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(14, 14)
        self._color = QColor(_STATE_COLORS["transcribing"])
        self._t0 = time.monotonic()
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self.update)

    def set_color(self, color: str) -> None:
        self._color = QColor(color)
        self.update()

    def start(self) -> None:
        self._t0 = time.monotonic()
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()

    @property
    def spinning(self) -> bool:
        return self._timer.isActive()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        size = self.width()
        stroke = max(1.5, size / 9.0)
        r = QRectF(stroke, stroke, size - 2 * stroke, size - 2 * stroke)
        p.setPen(QPen(QColor("#2a2a2a"), stroke))
        p.drawEllipse(r)
        pen = QPen(self._color, stroke)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        angle = int(((time.monotonic() - self._t0) % 0.8) / 0.8 * 360)
        p.drawArc(r, (90 - angle) * 16, -90 * 16)


class RingCloseButton(QAbstractButton):
    """X inside a circle whose border fills as the auto-close countdown runs."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(26, 26)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._progress = 0.0

    def set_progress(self, v: float) -> None:
        v = max(0.0, min(1.0, v))
        if abs(v - self._progress) > 1e-4:
            self._progress = v
            self.update()

    @property
    def progress(self) -> float:
        return self._progress

    def enterEvent(self, event) -> None:  # noqa: N802
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        s = self.width()
        c = QPointF(s / 2, s / 2)
        r = s / 2 - 2
        hot = self.underMouse()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(40, 40, 40, 190) if hot else QColor(24, 24, 24, 160))
        p.drawEllipse(c, r + 1, r + 1)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(255, 255, 255, 36), 1.5))
        p.drawEllipse(c, r, r)
        if self._progress > 0:
            pen = QPen(QColor("#e6e6e6"), 1.5)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.drawArc(QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r), 90 * 16,
                      int(-360 * 16 * self._progress))
        pen = QPen(QColor("#ffffff" if hot else "#e6e6e6"), 1.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        k = 3.5
        p.drawLine(QPointF(c.x() - k, c.y() - k), QPointF(c.x() + k, c.y() + k))
        p.drawLine(QPointF(c.x() + k, c.y() - k), QPointF(c.x() - k, c.y() + k))


# ── Styles ────────────────────────────────────────────────────────────────────
_SMALL_TEXT = "color: #8a8a8a; font: 11px 'Inter'; background: transparent;"
_GLASS_BTN = (
    "QPushButton { background: rgba(24,24,24,160); border: 1px solid rgba(255,255,255,20);"
    "  border-radius: 8px; padding: 0; }"
    "QPushButton:hover { background: rgba(40,40,40,195); }"
    "QPushButton:disabled { background: rgba(24,24,24,110); }"
)
_STOP_BTN = (
    "QPushButton { background: transparent; border: none; border-radius: 6px; padding: 0; }"
    "QPushButton:hover { background: #1c1c1c; }"
)
_TEXT_STYLE = "color: #e6e6e6; font: 13px 'Inter'; background: transparent;"
_TOAST_STYLE = ("font: 11px 'Inter'; background: rgba(24,24,24,170);"
                " border-radius: 6px; padding: 3px 8px;")
_SCROLL_STYLE = (
    "QScrollArea { background: transparent; border: none; }"
    "QScrollArea > QWidget > QWidget { background: transparent; }"
)
# Text padding inside the done box: the right side leaves room for the
# ring X, the bottom for the buttons (long text scrolls under them).
_TXT_PAD_L, _TXT_PAD_T, _TXT_PAD_R, _TXT_PAD_B = 16, 13, 46, 40
_BODY_PAD_X = 14  # (kept for callers)


def _glass_button(icon: str, tip: str, size: int = 15) -> QPushButton:
    from src.ui.icons import button_icon
    b = QPushButton()
    b.setIcon(button_icon(icon, size, "#d0d0d0", "#ffffff"))
    b.setIconSize(QSize(size, size))
    b.setStyleSheet(_GLASS_BTN)
    b.setToolTip(tip)
    b.setFixedSize(28, 28)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    return b


# ── Box content ───────────────────────────────────────────────────────────────
class _BoxContent(QWidget):
    """Everything inside the box. Recording / busy: one row (dot, bars,
    timer / spinner, label). Done: the text fills the box, with the ring X,
    the glass buttons and the result tag floating on top of it."""

    def __init__(self, strip_h: int, rec_h: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._strip_h = strip_h
        self._rec_h = rec_h
        self._full_text = ""
        self._mode = "rec"
        self._extra_bottom = 0
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # Body (done): the text, scrolling under the floating controls.
        self._body = QWidget()
        body = QVBoxLayout(self._body)
        self._body_lay = body
        body.setContentsMargins(0, 0, 0, 0)
        self._text = QLabel("")
        self._text.setStyleSheet(_TEXT_STYLE)
        self._text.setWordWrap(True)
        self._text.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self._text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._text.setContentsMargins(_TXT_PAD_L, _TXT_PAD_T, _TXT_PAD_R, _TXT_PAD_B)
        self._scroll = QScrollArea()
        self._scroll.setWidget(self._text)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setStyleSheet(_SCROLL_STYLE)
        self._scroll.viewport().setAutoFillBackground(False)
        body.addWidget(self._scroll)
        lay.addWidget(self._body)

        # Row (recording / busy)
        self._strip = QWidget()
        self._strip.setFixedHeight(rec_h)
        row = QHBoxLayout(self._strip)
        self._row = row
        row.setContentsMargins(16, 0, 12, 0)
        row.setSpacing(10)
        self._dot = StatusDot()
        row.addWidget(self._dot, alignment=Qt.AlignmentFlag.AlignVCenter)
        self._waveform = WaveformBars()
        row.addWidget(self._waveform, stretch=1, alignment=Qt.AlignmentFlag.AlignVCenter)
        self._spinner = Spinner()
        row.addWidget(self._spinner, alignment=Qt.AlignmentFlag.AlignVCenter)
        self._busy_lbl = QLabel("")
        self._busy_lbl.setStyleSheet(_SMALL_TEXT)
        self._busy_lbl.setToolTip("Please don't type until it finishes")
        row.addWidget(self._busy_lbl, stretch=1, alignment=Qt.AlignmentFlag.AlignVCenter)
        self._timer_lbl = QLabel("0:00")
        self._timer_lbl.setStyleSheet(_SMALL_TEXT)
        self._timer_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self._timer_lbl, alignment=Qt.AlignmentFlag.AlignVCenter)
        from src.ui.icons import button_icon
        self._stop_btn = QPushButton()
        self._stop_btn.setIcon(button_icon("close", 10, "#8a8a8a", "#ffffff"))
        self._stop_btn.setIconSize(QSize(10, 10))
        self._stop_btn.setStyleSheet(_STOP_BTN)
        self._stop_btn.setFixedSize(20, 20)
        self._stop_btn.setToolTip("Stop recording")
        self._stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        row.addWidget(self._stop_btn, alignment=Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self._strip)

        # Floating controls (done)
        self._x_btn = RingCloseButton(self)
        self._x_btn.setToolTip("Close")
        self._actions = QWidget(self)
        self._actions.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        arow = QHBoxLayout(self._actions)
        arow.setContentsMargins(0, 0, 0, 0)
        arow.setSpacing(5)
        self._polish_btn = _glass_button("sparkle", "Polish — rewrite more cleanly")
        self._send_btn = _glass_button("send", "Send — type it again at the cursor")
        self._clip_btn = _glass_button("copy", "Copy")
        self._expand_btn = _glass_button("expand", "Make bigger")
        for b in (self._polish_btn, self._send_btn, self._clip_btn, self._expand_btn):
            arow.addWidget(b)
        self._status = QLabel("", self)
        self._status.setWordWrap(True)
        self._status.setStyleSheet(f"color: #cfcfcf; {_TOAST_STYLE}")
        self._status.hide()

        self.set_mode("rec")

    # ── modes ───────────────────────────────────────────────────────────
    def set_mode(self, mode: str) -> None:
        """'rec' (recording), 'busy' (processing) or 'done' (text shown)."""
        self._mode = mode
        rec, busy, done = mode == "rec", mode == "busy", mode == "done"
        self._body.setVisible(done)
        self._strip.setVisible(not done)
        self._dot.setVisible(rec)
        self._waveform.setVisible(rec)
        self._timer_lbl.setVisible(rec)
        if rec:
            self._waveform.start()
        else:
            self._waveform.stop()
        self._stop_btn.setVisible(False)  # recording: shown on hover only
        self._spinner.setVisible(busy)
        self._busy_lbl.setVisible(busy)
        if busy:
            self._spinner.start()
        else:
            self._spinner.stop()
        self._x_btn.setVisible(done)
        self._actions.setVisible(done)
        # Polish needs the Groq LLM; hidden when Groq is switched off.
        self._polish_btn.setVisible(getattr(self, "polish_available", True))
        self._status.setVisible(done and bool(self._status.text()))
        self._apply_mode_sizes(big=not done)
        self._place_floating()

    def set_sizes(self, strip_h: int, rec_h: int) -> None:
        self._strip_h, self._rec_h = strip_h, rec_h
        self._apply_mode_sizes(big=self._mode != "done")

    def _apply_mode_sizes(self, big: bool) -> None:
        """Scale the recording row with the box height (50 px design)."""
        if not big:
            return
        h = self._rec_h
        k = h / 50.0
        self._strip.setFixedHeight(h)
        self._row.setContentsMargins(int(16 * k), 0, int(12 * k), 0)
        self._row.setSpacing(int(10 * k))
        d = max(6, int(round(7 * k)))
        self._dot.setFixedSize(d, d)
        self._waveform.set_height(int(34 * k))
        self._waveform.set_bar_size(2.5 * k, 2.2 * k)
        self._spinner.setFixedSize(int(14 * k), int(14 * k))
        font_px = max(11, int(round(11 * k)))
        style = f"color: #8a8a8a; font: {font_px}px 'Inter'; background: transparent;"
        self._timer_lbl.setStyleSheet(style)
        self._busy_lbl.setStyleSheet(
            f"color: #b0b0b0; font: {max(12, int(round(12 * k)))}px 'Inter';"
            " background: transparent;")

    def set_wide(self, wide: bool) -> None:
        """Swap the expand / collapse icon (buttons stay icon-only)."""
        from src.ui.icons import button_icon
        self._expand_btn.setIcon(button_icon("collapse" if wide else "expand",
                                             15, "#d0d0d0", "#ffffff"))
        self._expand_btn.setToolTip("Make smaller" if wide else "Make bigger")

    def set_text(self, text: str) -> None:
        self._full_text = (text or "").strip()
        self._text.setText(self._full_text)
        self._scroll.verticalScrollBar().setValue(0)

    def set_status(self, text: str, color: str = "#cfcfcf") -> None:
        self._status.setText(text)
        self._status.setStyleSheet(f"color: {color}; {_TOAST_STYLE}")
        self._status.setVisible(bool(text) and self._mode == "done")
        self._place_floating()

    def status_height(self, box_w: int) -> int:
        """Extra height a multi-line notice needs beyond one tag line."""
        if not self._status.text():
            return 0
        self._status.ensurePolished()
        w = self._status_width(box_w)
        h = self._status.heightForWidth(w)
        if h <= 0:
            h = self._status.sizeHint().height()
        one = QFontMetrics(self._status.font()).lineSpacing() + 6
        return max(0, h - one)

    def _status_width(self, box_w: int) -> int:
        self._actions.adjustSize()
        return max(60, box_w - self._actions.width() - 32)

    def fit_body(self, box_w: int, body_h: int) -> None:
        """Bottom padding: room for the buttons plus any multi-line notice."""
        self._extra_bottom = self.status_height(box_w)
        self._text.setContentsMargins(_TXT_PAD_L, _TXT_PAD_T, _TXT_PAD_R,
                                      _TXT_PAD_B + self._extra_bottom)

    def _place_floating(self) -> None:
        w, h = self.width(), self.height()
        self._x_btn.move(w - 8 - self._x_btn.width(), 8)
        self._actions.adjustSize()
        self._actions.move(w - 8 - self._actions.width(), h - 8 - self._actions.height())
        if self._status.text():
            sw = self._status_width(w)
            self._status.setMaximumWidth(sw)
            self._status.adjustSize()
            self._status.move(12, h - 12 - self._status.height())
        for wdg in (self._actions, self._status, self._x_btn):
            wdg.raise_()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._place_floating()


# ── Main overlay widget ──────────────────────────────────────────────────────
class OverlayWindow(QWidget):
    """Persistent dock overlay.  All Qt work happens on the GUI thread.

    The window's paintEvent draws the morphing shape (dots or box);
    `_BoxContent` sits on top of it once the box is open. The window is
    resized to exactly what's drawn, anchored at bottom-center, so it never
    covers more of the screen than it shows.
    """

    _sig_state = Signal(str, str)
    _sig_level = Signal(float)
    _sig_polish_result = Signal(object, int)
    _sig_send_result = Signal(object, int)
    _sig_clipboard_result = Signal(object, int)
    _sig_notice = Signal(str)

    def __init__(self) -> None:
        super().__init__(None)
        self._visible = False
        self._polishing = False
        self._session_id = 0
        self._hold_hotkey = ""
        self._live_hotkey = ""
        self._state = "idle"
        self._mode_state = "idle"  # last state the box was set up for
        self._hovered = False
        # After an explicit Polish/Send (or a failure notice) the box stays
        # until closed: the user's attention is usually on the target app,
        # and auto-hiding there made a successful action look like a no-op.
        self._sticky = False
        self._pending_notice = ""  # notice that arrives before the text shows

        self._polish_callback = None
        self._send_callback = None
        self._clipboard_callback = None
        self._stop_callback = None
        self._mic_callback = None

        # Hover mic: progress (0 = hidden in the right dot, 1 = settled).
        self._mic_t = 0.0
        self._mic_open = False   # cursor near the dots -> mic out
        self._mic_hot = False    # cursor over the mic button itself
        self._mic_anim: QVariantAnimation | None = None
        # Linux: X11/XWayland can't report the cursor when it isn't over one
        # of our windows, so the resting dots take input and use enter/leave.
        self._pointer_inside = False

        # Sizes in px for the current screen (set in start()).
        self._ppc = 96 / 2.54
        self._rec_w = self._rec_h = self._strip_h = self._compact_strip_h = 0
        self._text_w = self._text_h = self._wide_w = self._wide_h = 0
        self._compute_sizes()
        # Every text box opens collapsed; Expand only affects that box.
        self._expanded = False
        # "hold" (Ctrl+Win, stops when the keys are let go: no X) or
        # "tap" (hands-free: shows an X to stop it). Set by main.py.
        self._rec_mode = "hold"

        # Morph state: t (0 = dots, 1 = box) and the box's current size.
        self._dot = _DOT_PX
        self._t = 0.0
        self._box_w = float(self._rec_w)
        self._box_h = float(self._rec_h)
        self._anim: QVariantAnimation | None = None
        self._anim_from = (0.0, self._box_w, self._box_h)
        self._anim_to = (0.0, self._box_w, self._box_h)
        self._elapsed = QElapsedTimer()

        self._build_ui()
        self._connect_signals()

        self._clock = QTimer(self)
        self._clock.setInterval(250)
        self._clock.timeout.connect(self._tick_clock)

        self._dismiss_timer = QTimer(self)
        self._dismiss_timer.setSingleShot(True)
        self._dismiss_timer.setTimerType(Qt.TimerType.PreciseTimer)  # ring accuracy
        self._dismiss_timer.timeout.connect(self._on_auto_dismiss)

        self._hover_timer = QTimer(self)
        self._hover_timer.setInterval(_HOVER_POLL_MS)
        self._hover_timer.timeout.connect(self._poll_hover)

        # Auto-close countdown: remaining ms (paused while hovered) and the
        # ring around the X that shows it. The ring timer runs only while
        # the countdown does.
        self._dismiss_left = _AUTO_DISMISS_MS
        self._ring_timer = QTimer(self)
        self._ring_timer.setInterval(50)
        self._ring_timer.timeout.connect(self._update_ring)

        # Hover wave: the idle logo waves only while the cursor is on it.
        self._wave_t0 = time.monotonic()
        self._wave_timer = QTimer(self)
        self._wave_timer.setInterval(_WAVE_FPS_MS)
        self._wave_timer.timeout.connect(self.update)

    def _compute_sizes(self) -> None:
        screen = self.screen() or QApplication.primaryScreen()
        if screen is not None:
            self._ppc = px_per_cm(screen)
        self._rec_w = int(round(_REC_CM * self._ppc))
        self._text_w = int(round(_TEXT_CM * self._ppc))
        self._text_h = int(round(_TEXT_H_CM * self._ppc))
        self._wide_w = int(round(_WIDE_CM * self._ppc))
        self._wide_h = int(round(_WIDE_H_CM * self._ppc))
        self._strip_h = max(30, int(round(_STRIP_CM * self._ppc)))
        self._compact_strip_h = max(24, int(round(_COMPACT_STRIP_CM * self._ppc)))
        self._rec_h = max(self._strip_h, int(round(_REC_H_CM * self._ppc)))

    # ── UI construction ──────────────────────────────────────────────────
    def _build_ui(self) -> None:
        flags = (Qt.WindowType.FramelessWindowHint
                 | Qt.WindowType.WindowStaysOnTopHint
                 | Qt.WindowType.Tool)
        if not IS_WINDOWS:
            # Override-redirect X11 window: the window manager neither moves
            # it (Mutter would otherwise centre it) nor stacks it below other
            # windows -- the Linux equivalent of the Win32 topmost tool window.
            flags |= Qt.WindowType.X11BypassWindowManagerHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self._content = _BoxContent(self._strip_h, self._rec_h, self)
        self._content.hide()

    def _connect_signals(self) -> None:
        q = Qt.ConnectionType.QueuedConnection
        self._sig_state.connect(self._apply_state, q)
        self._sig_level.connect(self._on_level, q)
        self._sig_polish_result.connect(self._apply_polish_result, q)
        self._sig_send_result.connect(self._apply_send_result, q)
        self._sig_clipboard_result.connect(self._apply_clipboard_result, q)
        self._sig_notice.connect(self._apply_notice, q)
        c = self._content
        c._x_btn.clicked.connect(self._on_x)
        c._stop_btn.clicked.connect(self._on_x)
        c._polish_btn.clicked.connect(self._on_polish)
        c._send_btn.clicked.connect(self._on_send)
        c._clip_btn.clicked.connect(self._on_clipboard)
        c._expand_btn.clicked.connect(self._on_expand)

    # ── Public API (called from ANY thread) ─────────────────────────────
    def set_state(self, state: str, text: str = "") -> None:
        self._sig_state.emit(state, text)

    def set_level(self, db: float) -> None:
        self._sig_level.emit(float(db))

    def set_notice(self, message: str) -> None:
        """Explain why text didn't land on screen (shown in the box)."""
        self._sig_notice.emit(message)

    def set_polish_callback(self, callback) -> None:
        self._polish_callback = callback

    def set_polish_available(self, available: bool) -> None:
        """Show/hide the Polish button (it needs the Groq cleanup model)."""
        self._content.polish_available = bool(available)
        if self._mode_state == "done":
            self._content._polish_btn.setVisible(bool(available))

    def set_send_callback(self, callback) -> None:
        self._send_callback = callback

    def set_clipboard_callback(self, callback) -> None:
        self._clipboard_callback = callback

    def set_stop_callback(self, callback) -> None:
        self._stop_callback = callback

    def set_recording_mode(self, mode: str) -> None:
        """Which hotkey started the next recording: "hold" or "tap".
        Plain attribute write, safe from the hotkey thread."""
        self._rec_mode = "tap" if mode == "tap" else "hold"

    def set_mic_callback(self, callback) -> None:
        """Called (on the GUI thread) when the hover mic is clicked."""
        self._mic_callback = callback

    def set_hotkeys(self, hold: str, live: str) -> None:
        self._hold_hotkey = hold
        self._live_hotkey = live
        self._content._strip.setToolTip(f"Hold {hold} · Tap {live}")

    def start(self) -> None:
        """Show the idle dots at the dock position immediately."""
        self._visible = True
        self._compute_sizes()
        self._content.set_sizes(self._strip_h, self._rec_h)
        self._t = 0.0
        self._content.hide()
        self._apply_geometry()
        self.show()
        self.raise_()
        self._force_topmost()
        self._make_click_through()
        if not IS_WINDOWS:
            self._set_interactive(True)  # hover needs pointer events
        self._hover_timer.start()

    def stop(self) -> None:
        """Collapse back to the idle dots."""
        self._collapse_to_bar()

    # ── Click-through ───────────────────────────────────────────────────
    def _set_interactive(self, interactive: bool) -> None:
        if IS_WINDOWS:
            hwnd = int(self.winId())
            _set_window_ex_style(hwnd, interactive)
        else:
            _set_click_through_linux(self, interactive)

    def _make_click_through(self) -> None:
        self._set_interactive(False)

    # ── State handling (runs on GUI thread via signal) ──────────────────
    def _apply_state(self, state: str, text: str) -> None:
        if state == "idle":
            self._collapse_to_bar()
            return
        if not self._visible:
            self._visible = True
            self.show()
        self._hide_mic_now()
        self._state = state
        if state == "done":
            self._show_done(text)
        elif state == "recording":
            self._show_recording()
        else:
            self._show_busy(state)

    def _show_recording(self) -> None:
        if self._mode_state == "recording":
            # The engine re-sends "recording" after every slice; that's the
            # same dictation, not a new one, so keep the timer and waveform.
            return
        self._mode_state = "recording"
        # A fresh dictation is starting -- any Polish/Send/Clipboard result
        # from a previous session that lands after this point is stale and
        # must not be allowed to overwrite this session's text.
        self._session_id += 1
        self._pending_notice = ""
        self._sticky = False
        self._stop_dismiss()
        c = self._content
        c.set_mode("rec")
        c._stop_btn.setEnabled(True)
        # Hold mode stops when the keys are released, so no X there.
        c._stop_btn.setVisible(self._rec_mode == "tap")
        c._dot.set_state(_STATE_COLORS["recording"], pulse=True)
        c._waveform.reset()
        c._timer_lbl.setText("0:00")
        self._elapsed.start()
        self._clock.start()
        self._set_interactive(True)  # the X (stop) needs clicks
        self._animate_to(1.0, self._rec_w, self._rec_h)

    def _show_busy(self, state: str) -> None:
        self._mode_state = state
        self._clock.stop()
        self._stop_dismiss()
        c = self._content
        c.set_mode("busy")
        c._spinner.set_color(_STATE_COLORS.get(state, "#8a8f98"))
        c._busy_lbl.setText(_BUSY_LABELS.get(state, state.capitalize() + "…"))
        self._make_click_through()
        self._animate_to(1.0, self._rec_w, self._rec_h)

    def _show_done(self, text: str) -> None:
        self._mode_state = "done"
        self._clock.stop()
        c = self._content
        c.set_mode("done")
        c.set_text(text)
        c.set_status(self._pending_notice, _NOTICE_COLOR)
        # A box explaining a failure stays until closed.
        self._sticky = bool(self._pending_notice)
        self._pending_notice = ""
        self._polishing = False
        c._x_btn.setEnabled(True)
        self._dismiss_left = _AUTO_DISMISS_MS
        self._stop_dismiss()
        self._expanded = False
        c._x_btn.set_progress(0.0)
        for b in (c._polish_btn, c._send_btn, c._clip_btn):
            b.setEnabled(True)
        c.set_wide(self._expanded)
        # The prior state (e.g. "updating") left the window click-through;
        # the buttons need real clicks.
        self._set_interactive(True)
        self._resize_to_done()
        self._restart_dismiss()

    def _done_size(self) -> tuple[int, int]:
        """Text box size: normal (10.5 x 2.7 cm) or expanded (16 x 6 cm)."""
        if self._expanded:
            return self._wide_w, self._wide_h
        return self._text_w, self._text_h

    def _resize_to_done(self) -> None:
        w, h = self._done_size()
        if not self._expanded:
            # The small box gets extra room for a multi-line notice instead
            # of letting it cover the text.
            h += self._content.status_height(w)
        self._content.fit_body(w, h)
        self._animate_to(1.0, w, h)

    def _collapse_to_bar(self) -> None:
        """Shrink the box back into the three idle dots."""
        self._state = "idle"
        self._mode_state = "idle"
        self._stop_dismiss()
        self._clock.stop()
        self._content._spinner.stop()
        self._content._waveform.stop()
        self._content._dot.set_state(_STATE_COLORS["idle"], False)
        self._make_click_through()
        self._animate_to(0.0, self._box_w, self._box_h, _CLOSE_MS)

    def _tick_clock(self) -> None:
        if self._elapsed.isValid():
            self._content._timer_lbl.setText(format_elapsed(self._elapsed.elapsed()))

    # ── Dismiss / hover ─────────────────────────────────────────────────
    def _restart_dismiss(self) -> None:
        """Start the auto-close countdown. It runs straight through: hover
        and Copy don't pause it (only Polish/Send and error notices keep
        the box open)."""
        if self._dismiss_timer.isActive():
            self._update_ring()
            return
        if self._mode_state == "done" and not self._sticky:
            left = self._dismiss_left if self._dismiss_left > 300 else 1500
            self._dismiss_timer.start(left)
            self._ring_timer.start()
        self._update_ring()

    def _pause_dismiss(self) -> None:
        """Freeze the countdown (hover, or a button being used)."""
        if self._dismiss_timer.isActive():
            self._dismiss_left = max(0, self._dismiss_timer.remainingTime())
        self._dismiss_timer.stop()
        self._ring_timer.stop()
        self._update_ring()

    def _stop_dismiss(self) -> None:
        self._dismiss_timer.stop()
        self._ring_timer.stop()

    def _update_ring(self) -> None:
        x = self._content._x_btn
        if self._sticky or self._mode_state != "done":
            x.set_progress(0.0)
            return
        left = (self._dismiss_timer.remainingTime() if self._dismiss_timer.isActive()
                else self._dismiss_left)
        x.set_progress(1.0 - max(0, left) / _AUTO_DISMISS_MS)

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self._pointer_inside = True
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self._pointer_inside = False
        if not IS_WINDOWS and self._at_rest():
            self._poll_hover()  # tuck the mic away right away
        super().leaveEvent(event)

    def _on_auto_dismiss(self) -> None:
        if self._mode_state == "done":
            self._collapse_to_bar()

    # ── Morph animation ─────────────────────────────────────────────────
    def _animate_to(self, t: float, w: float, h: float,
                    duration: int | None = None) -> None:
        if self._anim is not None:
            self._anim.stop()
            self._anim = None
        start = (self._t, self._box_w, self._box_h)
        end = (t, float(w), float(h))
        if start == end:
            self._anim_to = end
            self._finish_anim()
            return
        if duration is None:
            duration = _OPEN_MS if self._t < 1.0 else _RESIZE_MS
        # Content shows only on an open box; while an open box just resizes
        # it stays visible and reflows with each frame.
        if not (start[0] == 1.0 and end[0] == 1.0):
            self._content.hide()
        self._anim_from, self._anim_to = start, end
        anim = QVariantAnimation(self)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setDuration(duration)
        anim.setEasingCurve(QEasingCurve.Type.InOutQuad)
        anim.valueChanged.connect(self._on_anim_frame)
        anim.finished.connect(self._finish_anim)
        self._anim = anim
        anim.start()

    def _on_anim_frame(self, p) -> None:
        p = float(p)
        (t0, w0, h0), (t1, w1, h1) = self._anim_from, self._anim_to
        self._t = _lerp(t0, t1, p)
        self._box_w = _lerp(w0, w1, p)
        self._box_h = _lerp(h0, h1, p)
        self._apply_geometry()

    def _finish_anim(self) -> None:
        self._anim = None
        self._t, self._box_w, self._box_h = self._anim_to
        self._apply_geometry()
        if self._t >= 1.0:
            self._content.show()
            self._content.raise_()
        else:
            self._content.hide()
        if self._t == 0.0 and self._state == "idle" and self._visible:
            self._hover_timer.start()  # back to resting dots: mic available
            if not IS_WINDOWS:
                self._set_interactive(True)  # hover needs pointer events
        self.raise_()
        self._force_topmost()

    # ── Expand ──────────────────────────────────────────────────────────
    def _on_expand(self) -> None:
        self._expanded = not self._expanded
        self._content.set_wide(self._expanded)
        if self._mode_state == "done":
            self._resize_to_done()

    # ── Hover mic ───────────────────────────────────────────────────────
    def _at_rest(self) -> bool:
        return self._state == "idle" and self._t == 0.0 and self._anim is None

    def _logo_center(self) -> QPointF:
        return QPointF(self.width() / 2, self.height() / 2)

    def _mic_eased(self) -> float:
        return _ease_out_back(self._mic_t, 0.9)

    def _mic_center(self) -> QPointF:
        """Mic centre: slides in from the left as it appears."""
        c = self._logo_center()
        settled = c.x() + _LOGO_W / 2 + _MIC_GAP + _MIC_D / 2
        return QPointF(settled - _MIC_SLIDE * (1 - self._mic_eased()), c.y())

    def _over_logo(self, local: QPointF) -> bool:
        c = self._logo_center()
        return (abs(local.x() - c.x()) <= _LOGO_W / 2 + 2
                and abs(local.y() - c.y()) <= _LOGO_H / 2 + 2)

    def _poll_hover(self) -> None:
        if not self._at_rest():
            return
        pos = QCursor.pos()
        g = self.geometry()
        if IS_WINDOWS:
            pad = _HOVER_PAD * (2 if self._mic_open else 1)  # hysteresis
            near = g.adjusted(-pad, -pad, pad, pad).contains(pos)
        else:
            # The idle canvas already includes the hover padding.
            near = self._pointer_inside
        if near != self._mic_open:
            self._mic_open = near
            if IS_WINDOWS:
                # Only while the mic is out does this small area take clicks.
                self._set_interactive(near)
            if near:
                self._wave_t0 = time.monotonic()
                self._wave_timer.start()
            else:
                self._wave_timer.stop()
            self._animate_mic(1.0 if near else 0.0)
        hot = False
        if self._mic_open and self._mic_t > 0.9:
            c = self._mic_center()
            local = QPointF(pos - g.topLeft())
            hot = (math.hypot(local.x() - c.x(), local.y() - c.y()) <= _MIC_D / 2 + 2
                   or self._over_logo(local))
        if hot != self._mic_hot:
            self._mic_hot = hot
            self.setCursor(Qt.CursorShape.PointingHandCursor if hot
                           else Qt.CursorShape.ArrowCursor)
            self.setToolTip(f"Start live typing ({self._live_hotkey})" if hot else "")
            self.update()

    def _animate_mic(self, target: float) -> None:
        if self._mic_anim is not None:
            self._mic_anim.stop()
        anim = QVariantAnimation(self)
        anim.setStartValue(self._mic_t)
        anim.setEndValue(target)
        anim.setDuration(_MIC_OUT_MS if target > self._mic_t else _MIC_IN_MS)
        anim.setEasingCurve(QEasingCurve.Type.Linear)  # shaping is in _mic_eased
        anim.valueChanged.connect(self._on_mic_frame)
        self._mic_anim = anim
        anim.start()

    def _on_mic_frame(self, v) -> None:
        self._mic_t = float(v)
        self.update()

    def _hide_mic_now(self) -> None:
        """A dictation is starting: tuck the mic away without animating."""
        self._hover_timer.stop()
        self._wave_timer.stop()
        if self._mic_anim is not None:
            self._mic_anim.stop()
            self._mic_anim = None
        self._mic_t = 0.0
        self._mic_open = False
        if self._mic_hot:
            self._mic_hot = False
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.setToolTip("")

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if (self._at_rest() and self._mic_open and self._mic_t > 0.9
                and event.button() == Qt.MouseButton.LeftButton):
            c = self._mic_center()
            pos = event.position()
            if (math.hypot(pos.x() - c.x(), pos.y() - c.y()) <= _MIC_D / 2 + 2
                    or self._over_logo(pos)):
                self._on_mic()
                return
        super().mousePressEvent(event)

    def _on_mic(self) -> None:
        self._hide_mic_now()
        self._make_click_through()
        self.update()
        if self._mic_callback is not None:
            # Next event-loop turn, so this click handler returns first.
            QTimer.singleShot(0, self._mic_callback)

    # ── Geometry + painting ─────────────────────────────────────────────
    def _apply_geometry(self) -> None:
        """Resize/move the window to the current shape, bottom-center."""
        if self._t == 0.0:
            self._apply_idle_geometry()
            return
        kind, w, h, _ = morph_shape(self._t, self._dot, self._box_w, self._box_h)
        if kind == "dots":
            # The logo is still fading out: keep room for it.
            w, h = max(w, _LOGO_W + 2), max(h, _LOGO_H)
        win_w = int(math.ceil(w)) + 2 * _MARGIN
        win_h = int(math.ceil(h)) + 2 * _MARGIN
        screen = self.screen() or QApplication.primaryScreen()
        rect = screen.availableGeometry()
        cx = rect.left() + rect.width() / 2
        x = int(round(cx - win_w / 2))
        # The bottom of the painted shape sits _TASKBAR_GAP above the work
        # area; the margin is transparent padding below it.
        y = rect.bottom() + 1 - _TASKBAR_GAP + _MARGIN - win_h
        # One setGeometry call (no separate resize + move) so the shape grows
        # upward from its anchor without a one-frame jump.
        self.setGeometry(QRect(x, max(rect.top(), y), win_w, win_h))
        self._content.setGeometry(_MARGIN, _MARGIN, int(w), int(h))
        self.update()

    def _apply_idle_geometry(self) -> None:
        """Resting logo: a canvas centred on it, wide enough for the hover
        mic on the right (mirrored left so the logo stays centred)."""
        half = idle_half_width(self._dot)
        # Windows polls the cursor within _HOVER_PAD of the logo; on Linux
        # the window itself is the hover zone, so it carries that padding.
        pad = 0 if IS_WINDOWS else _HOVER_PAD
        win_w = int(math.ceil(2 * half)) + 2 * _MARGIN + 2 * pad
        win_h = int(max(_MIC_D, _LOGO_H)) + 2 * _MARGIN + 2 * pad
        screen = self.screen() or QApplication.primaryScreen()
        rect = screen.availableGeometry()
        cx = rect.left() + rect.width() / 2
        # Logo bottom on the same line as the box bottom, so nothing jumps.
        logo_cy = rect.bottom() + 1 - _TASKBAR_GAP - _LOGO_H / 2
        x = int(round(cx - win_w / 2))
        y = int(round(logo_cy - win_h / 2))
        self.setGeometry(QRect(x, max(rect.top(), y), win_w, win_h))
        self.update()

    def _paint_idle(self, p: QPainter) -> None:
        """The bare logo; on hover it turns silver, waves, and the mic slides out."""
        c = self._logo_center()
        hover = self._mic_open or self._mic_t > 0.0
        t = LOGO_T + (time.monotonic() - self._wave_t0 if self._wave_timer.isActive() else 0.0)
        paint_logo(p, c.x(), c.y(), t, silver=hover)
        if self._mic_t <= 0.0:
            return
        e = self._mic_eased()
        m = self._mic_center()
        r = (_MIC_D / 2 - 0.5) * (0.3 + 0.7 * max(0.0, e))
        p.save()
        p.setOpacity(max(0.0, min(1.0, self._mic_t / 0.6)))
        p.setPen(QPen(_MIC_RING_HOT if self._mic_hot else _MIC_RING, 1.0))
        p.setBrush(QBrush(_MIC_FILL_HOT if self._mic_hot else _MIC_FILL))
        p.drawEllipse(m, r, r)
        draw_mic_icon(p, m, r * 0.95, QColor(_MIC_ICON_HOT if self._mic_hot else _MIC_ICON))
        p.restore()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._t == 0.0:
            self._paint_idle(p)
            return
        kind, w, h, payload = morph_shape(self._t, self._dot,
                                          self._box_w, self._box_h)
        cx = self.width() / 2
        bottom = self.height() - _MARGIN
        if kind == "dots":
            # The logo shrinks and fades as the box is about to grow.
            a = self._t / _MERGE_PHASE
            paint_logo(p, cx, bottom - _LOGO_H / 2, LOGO_T, alpha=1 - a,
                       scale=1 - 0.6 * a)
            return
        # Box: fill and edge fade in as it grows.
        b = max(0.0, min(1.0, (self._t - _MERGE_PHASE) / (1 - _MERGE_PHASE)))
        fill = QColor(_BOX_FILL)
        fill.setAlpha(int(_lerp(120, 250, b)))
        ring = QColor(_BOX_BORDER)
        ring.setAlpha(int(_lerp(80, 255, b)))
        p.setPen(QPen(ring, 1.0))
        p.setBrush(QBrush(fill))
        rect = QRectF(cx - w / 2 + 0.5, bottom - h + 0.5, w - 1, h - 1)
        p.drawRoundedRect(rect, payload, payload)

    # ── Result handlers (GUI thread) ────────────────────────────────────
    def _apply_notice(self, message: str) -> None:
        if self._mode_state == "done":
            self._content.set_status(message, _NOTICE_COLOR)
            self._sticky = True
            self._stop_dismiss()
            self._update_ring()
            self._resize_to_done()
        else:
            self._pending_notice = message

    def _show_status(self, text: str, color: str) -> None:
        self._content.set_status(text, color)
        if self._mode_state == "done":
            self._resize_to_done()

    def _notice_showing(self) -> bool:
        return self._content._status.isVisible() and \
            self._content._status.text().startswith(("Couldn't", "Not typed"))

    def _apply_polish_result(self, result, session_id: int) -> None:
        if session_id != self._session_id:
            log.debug("Discarding stale polish result from a previous dictation session")
            return
        self._polishing = False
        c = self._content
        c._polish_btn.setEnabled(True)
        if result:
            c.set_text(result)
            if not self._notice_showing():
                self._show_status("Polished", _STATE_COLORS["done"])
            else:
                self._resize_to_done()
        else:
            self._show_status("Polish failed", _STATE_COLORS["error"])

    def _apply_send_result(self, text: str | None, session_id: int) -> None:
        if session_id != self._session_id:
            log.debug("Discarding stale send result from a previous dictation session")
            return
        self._polishing = False
        c = self._content
        c._send_btn.setEnabled(True)
        if text:
            c.set_text(text)
            if not self._notice_showing():
                self._show_status("Sent", _STATE_COLORS["done"])
            else:
                self._resize_to_done()
        else:
            self._show_status("Nothing to send", _STATE_COLORS["error"])

    def _apply_clipboard_result(self, text: str | None, session_id: int) -> None:
        if session_id != self._session_id:
            log.debug("Discarding stale clipboard result from a previous dictation session")
            return
        self._polishing = False
        if text:
            self._show_status("Copied", _STATE_COLORS["done"])
        else:
            self._show_status("Nothing to copy", _STATE_COLORS["error"])
        self._restart_dismiss()

    # ── Level feed (GUI thread) ─────────────────────────────────────────
    def _on_level(self, db: float) -> None:
        self._content._waveform.push_level(db)
        self._content._waveform.tick_decay()

    # ── Button handlers ─────────────────────────────────────────────────
    def _busy_button(self, btn: QPushButton, label: str) -> None:
        btn.setEnabled(False)
        self._content.set_status(label, "#8a8a8a")

    def _on_polish(self) -> None:
        if self._polishing or self._polish_callback is None:
            return
        self._stop_dismiss()
        self._polishing = True
        self._sticky = True
        self._update_ring()
        self._busy_button(self._content._polish_btn, "Polishing…")
        self._resize_to_done()
        session_id = self._session_id
        threading.Thread(
            target=self._run_polish, args=(session_id,),
            daemon=True, name="overlay-polish",
        ).start()

    def _run_polish(self, session_id: int) -> None:
        try:
            result = self._polish_callback()
        except Exception as e:
            log.warning("Polish pass failed: %s", e)
            result = None
        self._sig_polish_result.emit(result, session_id)

    def _on_send(self) -> None:
        if self._polishing or self._send_callback is None:
            return
        self._stop_dismiss()
        self._polishing = True
        self._sticky = True
        self._update_ring()
        self._busy_button(self._content._send_btn, "Sending…")
        self._resize_to_done()
        session_id = self._session_id
        threading.Thread(
            target=self._run_send, args=(session_id,),
            daemon=True, name="overlay-send",
        ).start()

    def _run_send(self, session_id: int) -> None:
        try:
            result = self._send_callback()
        except Exception as e:
            log.warning("Send pass failed: %s", e)
            result = None
        self._sig_send_result.emit(result, session_id)

    def _on_clipboard(self) -> None:
        if self._polishing or self._clipboard_callback is None:
            return
        self._polishing = True
        session_id = self._session_id
        threading.Thread(
            target=self._run_clipboard, args=(session_id,),
            daemon=True, name="overlay-clipboard",
        ).start()

    def _run_clipboard(self, session_id: int) -> None:
        try:
            result = self._clipboard_callback()
        except Exception as e:
            log.warning("Clipboard pass failed: %s", e)
            result = None
        self._sig_clipboard_result.emit(result, session_id)

    def _on_x(self) -> None:
        """X: stop while recording, otherwise close."""
        if self._mode_state == "recording":
            self._on_stop()
        else:
            self._collapse_to_bar()

    def _on_stop(self) -> None:
        if self._stop_callback is None:
            return
        self._stop_dismiss()
        # Re-enabled by the next state change (busy / done / idle).
        self._content._stop_btn.setEnabled(False)
        threading.Thread(
            target=self._stop_callback, daemon=True, name="overlay-stop"
        ).start()

    def _on_close(self) -> None:
        self._collapse_to_bar()

    # ── Force topmost via Win32 ─────────────────────────────────────────
    def _force_topmost(self) -> None:
        if not IS_WINDOWS:
            # WindowStaysOnTopHint already handles stacking on X11/Wayland;
            # re-raising is enough to keep the overlay above normal windows.
            try:
                self.raise_()
            except Exception as e:
                log.debug("_force_topmost failed: %s", e)
            return
        try:
            hwnd = int(self.winId())
            _user32.SetWindowPos(
                hwnd, _HWND_TOPMOST, 0, 0, 0, 0,
                _SWP_NOMOVE | _SWP_NOSIZE,
            )
        except Exception as e:
            log.debug("_force_topmost failed: %s", e)
