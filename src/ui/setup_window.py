"""First-run setup (PySide6), in the silver installer style.

A black, centred, one-thing-per-screen flow:

1. Welcome: animated waveform, "Voice → Words", then a real system check
   (free disk space for the speech model). The next arrow appears only
   when it passes.
2. Speech model (on-device mode): shows the real download / load progress
   of the Parakeet model ("x of 482 MB").
   Groq key (cloud mode): get a key, paste it, it is checked before saving.
3. Keyboard access (Linux, only when /dev/input or /dev/uinput is blocked).
4. Microphone test, driven by the real input level.
5. Try it: hold the hotkey (the keys light up) and dictate into a box.
6. You're ready.

Shown on first run (see `needs_setup`) and whenever cloud mode has no key.
"""
from __future__ import annotations

import logging
import math
import shutil
import threading
from pathlib import Path
from typing import Callable

from PySide6.QtCore import (QEasingCurve, QElapsedTimer, QEvent, QObject,
                            QPropertyAnimation, QRectF, Qt, QTimer, QUrl,
                            Signal)
from PySide6.QtGui import (QColor, QDesktopServices, QFont, QFontMetricsF,
                           QGuiApplication, QPainter, QPainterPath, QPen)
from PySide6.QtWidgets import (QCheckBox, QDialog, QFrame,
                               QGraphicsOpacityEffect, QHBoxLayout, QLabel,
                               QLineEdit, QPlainTextEdit, QPushButton,
                               QStackedWidget, QVBoxLayout, QWidget)

from src.platform_utils import IS_LINUX, IS_WINDOWS
from src.ui import theme as T
from src.version import APP_NAME

log = logging.getLogger(__name__)

KEYS_URL = "https://console.groq.com/keys"
TEST_SENTENCE = "Hello, this is my first dictation with Waveform."
PLACEHOLDER = "Hello, this is my first dictation."
NEEDED_BYTES = int(1.5 * 1024 ** 3)   # model download + unpack headroom
INPUT_GROUP_CMD = "sudo usermod -aG input $USER"
_MARKER = "setup_done"

_GREY = "#8a8a8a"
_STYLE = f"""
QDialog {{ background-color: #000000; }}
QLabel {{ background: transparent; }}
QLabel#h {{ color: {T.TEXT}; font: 500 26px '{T.SANS}'; }}
QLabel#p {{ color: {_GREY}; font: 13px '{T.SANS}'; }}
QLabel#sm {{ color: {T.TEXT_FAINT}; font: 12px '{T.SANS}'; }}
QLabel#brand {{ color: {T.TEXT_FAINT}; font: 12px '{T.SANS}'; }}
QLabel#ok {{ color: {T.TEXT_SOFT}; font: 12px '{T.SANS}'; }}
QLabel#error {{ color: {T.DANGER}; font: 12px '{T.SANS}'; }}
QLabel#key {{
    border: 1px solid #444444; border-radius: 7px; padding: 5px 11px;
    color: #9a9a9a; font: 13px '{T.SANS}';
}}
QLabel#key[on="true"] {{ color: #ffffff; border-color: #ffffff; }}
QLineEdit, QPlainTextEdit {{
    background: #0d0d0d; color: {T.TEXT}; border: 1px solid #262626;
    border-radius: 10px; padding: 10px 12px; font: 13px '{T.SANS}';
    selection-background-color: {T.ACCENT}; selection-color: #000000;
}}
QLineEdit:focus, QPlainTextEdit:focus {{ border: 1px solid #5a5a5a; }}
QLineEdit:disabled, QPlainTextEdit:disabled {{ color: {T.TEXT_FAINT}; border-color: #161616; }}
QCheckBox {{ color: {_GREY}; font: 12px '{T.SANS}'; spacing: 8px; }}
QCheckBox::indicator {{ width: 14px; height: 14px; border: 1px solid #333333;
    border-radius: 4px; background: #0d0d0d; }}
QCheckBox::indicator:checked {{ background: {T.ACCENT}; border-color: {T.ACCENT}; }}
QPushButton#cta {{
    background: #f2f2f2; color: #000000; border: none; border-radius: 9px;
    padding: 9px 20px; font: 500 13px '{T.SANS}';
}}
QPushButton#cta:hover {{ background: #ffffff; }}
QPushButton#cta:disabled {{ background: #1c1c1c; color: {T.TEXT_FAINT}; }}
QPushButton#ghost {{
    background: transparent; color: {T.TEXT_SOFT}; border: none;
    font: 12px '{T.SANS}'; text-decoration: underline; padding: 2px 4px;
}}
QPushButton#ghost:hover {{ color: #ffffff; }}
QPushButton#ghost:disabled {{ color: {T.TEXT_FAINT}; }}
QFrame#track {{ background: #1f1f1f; border-radius: 1px; }}
QFrame#fill {{ border-radius: 1px; background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
    stop:0 #8a8a8a, stop:1 #ffffff); }}
QFrame#cmd {{ background: #0d0d0d; border: 1px solid #262626; border-radius: 10px; }}
QLabel#mono {{ color: {T.TEXT}; font: 13px 'monospace'; }}
"""


def _pretty_hotkey(hotkey: str) -> str:
    return " + ".join(p.strip().capitalize() for p in hotkey.split("+") if p.strip())


def _hotkey_parts(hotkey: str) -> list[str]:
    return [p.strip().capitalize() for p in hotkey.split("+") if p.strip()] or ["Ctrl", "Win"]


_QT_KEYS = {
    "ctrl": Qt.Key.Key_Control, "control": Qt.Key.Key_Control,
    "win": Qt.Key.Key_Meta, "super": Qt.Key.Key_Meta, "meta": Qt.Key.Key_Meta,
    "cmd": Qt.Key.Key_Meta, "alt": Qt.Key.Key_Alt, "shift": Qt.Key.Key_Shift,
    "space": Qt.Key.Key_Space,
}


def _qt_key(name: str):
    n = name.lower()
    if n in _QT_KEYS:
        return _QT_KEYS[n]
    if len(n) == 1:
        return Qt.Key(ord(n.upper()))
    return None


def check_api_key(key: str) -> tuple[bool, str]:
    """Ask Groq whether `key` works. Returns (ok, message for the user)."""
    try:
        import groq
        groq.Groq(api_key=key, timeout=15.0, max_retries=1).models.list()
        return True, "Key works and is saved."
    except Exception as e:
        name = type(e).__name__
        log.info("API key check failed: %s", name)
        if name in ("AuthenticationError", "PermissionDeniedError"):
            return False, "Groq rejected this key. Copy it again and paste the whole key."
        if name in ("APIConnectionError", "APITimeoutError"):
            return False, "Couldn't reach Groq. Check your internet connection."
        return False, f"Couldn't check the key ({name}). Try again."


# ------------------------------------------------------------ first run
def _marker_path() -> Path:
    from src.config import BASE_DIR
    return BASE_DIR / _MARKER


def needs_setup(use_cloud: bool = False, api_key: str = "") -> bool:
    """True on a fresh install (never finished setup, no saved dictations),
    or in cloud mode without a key."""
    if use_cloud and not api_key:
        return True
    try:
        from src.config import BASE_DIR
        if (BASE_DIR / _MARKER).exists() or _has_dictations(BASE_DIR / "history.db"):
            return False
    except Exception:
        return False
    return True


def _has_dictations(db: Path) -> bool:
    """Does an older install's history hold at least one dictation?

    The app creates an empty history.db on every start, before this check
    runs, so the file existing says nothing about a fresh install."""
    if not db.exists():
        return False
    import sqlite3
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            return conn.execute("SELECT 1 FROM dictations LIMIT 1").fetchone() is not None
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def mark_setup_done() -> None:
    try:
        _marker_path().write_text("1\n", encoding="utf-8")
    except Exception as e:
        log.warning("Could not save setup state: %s", e)


def free_space_ok(path: Path | None = None, needed: int = NEEDED_BYTES) -> bool:
    """Is there room for the speech model where it is stored?"""
    if path is None:
        try:
            from src.parakeet_engine import models_dir
            path = models_dir()
        except Exception:
            path = Path.home()
    p = Path(path)
    while not p.exists() and p.parent != p:
        p = p.parent
    try:
        return shutil.disk_usage(p).free >= needed
    except OSError:
        return True   # can't tell: don't block the user


def _model_info() -> tuple[int, Callable[[], bool]]:
    try:
        from src.parakeet_engine import DEFAULT_MODEL, MODELS, model_ready
        return MODELS[DEFAULT_MODEL].size_mb, lambda: model_ready(DEFAULT_MODEL)
    except Exception:
        return 482, lambda: False


# ---------------------------------------------------------------- pieces
def _label(text: str, name: str, width: int = 440) -> QLabel:
    """Centred label. Headings stay on one line; other text wraps inside a
    fixed width (a wrapping QLabel otherwise shrinks to a narrow column)."""
    lab = _WrapLabel(text) if name != "h" else QLabel(text)
    lab.setObjectName(name)
    lab.setAlignment(Qt.AlignmentFlag.AlignCenter)
    if name != "h":
        lab.setWordWrap(True)
        lab.setFixedWidth(width)
        lab.setText(text)
    return lab


class _WrapLabel(QLabel):
    """Wrapping label that reserves the height its text needs (centred
    layouts don't ask wrapping labels for height-for-width)."""

    def setText(self, text: str) -> None:  # noqa: N802
        super().setText(text)
        if self.wordWrap():
            self.setMinimumHeight(self.heightForWidth(self.width()) if text else 0)


class _Wave(QWidget):
    """The 29-bar silver waveform. `amp` 0..1 scales it; `flat` paints one
    colour (used for the mic states)."""

    def __init__(self, w: int, h: int, amp: float = 0.75, parent=None) -> None:
        super().__init__(parent)
        self.setFixedSize(w, h)
        self.amp = amp
        self.target = amp
        self.flat: str | None = None
        self._clock = QElapsedTimer()
        self._clock.start()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(33)

    def _tick(self) -> None:
        self.amp += (self.target - self.amp) * 0.12
        if self.isVisible():
            self.update()

    def paintEvent(self, _e) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        n = T.WAVE_BARS
        sx, sy = self.width() / (n * 6), self.height() / 60
        t = self._clock.elapsed() / 1000
        a = self.amp
        for i in range(n):
            h_frac, env = T.wave_shape(i, t)
            h = max(3.0, h_frac * 54 * a + 3 * (1 - a)) * sy
            x, w = (i * 6 + 1.5) * sx, 3 * sx
            y = self.height() / 2 - h / 2
            p.setOpacity(0.45 + 0.55 * env)
            p.setBrush(QColor(self.flat) if self.flat else T.silver_gradient(y, y + h))
            p.drawRoundedRect(QRectF(x, y, w, h), w / 2, w / 2)


class _Tagline(QWidget):
    """"Voice → Words": Voice rolls in, the line draws, the arrowhead
    appears, then Words rolls in."""

    finished = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFixedSize(220, 26)
        self._font = QFont(T.SANS)
        self._font.setPixelSize(13)
        self._clock = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._done = False

    def play(self) -> None:
        self._done = False
        self._clock.start()
        self._timer.start(16)

    def _tick(self) -> None:
        self.update()
        if self._clock.elapsed() > 2100:
            self._timer.stop()
            if not self._done:
                self._done = True
                self.finished.emit()

    @staticmethod
    def _ease(v: float) -> float:
        v = min(1.0, max(0.0, v))
        return 1 - (1 - v) ** 3

    def paintEvent(self, _e) -> None:  # noqa: N802
        e = self._clock.elapsed() if self._clock.isValid() else 0
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setFont(self._font)
        fm = QFontMetricsF(self._font)
        w_v, w_w, arrow = fm.horizontalAdvance("Voice"), fm.horizontalAdvance("Words"), 30
        x0 = (self.width() - (w_v + 10 + arrow + 10 + w_w)) / 2
        cy = self.height() / 2

        def word(text: str, x: float, start: int) -> None:
            k = self._ease((e - start) / 550)
            if k <= 0:
                return
            p.setOpacity(k)
            p.setPen(QColor(_GREY))
            p.drawText(QRectF(x, cy - 13 + (1 - k) * 9, 200, 26),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)
            p.setOpacity(1)

        word("Voice", x0, 250)
        ax = x0 + w_v + 10
        line = self._ease((e - 750) / 500)
        pen = QPen(QColor("#d9d9d9"), 1.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        if line > 0:
            p.drawLine(int(ax + 1), int(cy), int(ax + 1 + 27 * line), int(cy))
        head = min(1.0, max(0.0, (e - 1250) / 200))
        if head > 0:
            p.setOpacity(head)
            path = QPainterPath()
            dx = -3 * (1 - head)
            path.moveTo(ax + 24 + dx, cy - 3.5)
            path.lineTo(ax + 28.5 + dx, cy)
            path.lineTo(ax + 24 + dx, cy + 3.5)
            p.drawPath(path)
            p.setOpacity(1)
        word("Words", ax + arrow + 10, 1500)


class _Spinner(QWidget):
    def __init__(self, size: int = 11, parent=None) -> None:
        super().__init__(parent)
        self.setFixedSize(size, size)
        self._a = 0
        t = QTimer(self)
        t.timeout.connect(self._step)
        t.start(16)

    def _step(self) -> None:
        self._a = (self._a + 7) % 360
        if self.isVisible():
            self.update()

    def paintEvent(self, _e) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(1, 1, self.width() - 2, self.height() - 2)
        p.setPen(QPen(QColor("#2a2a2a"), 1.5))
        p.drawEllipse(r)
        p.setPen(QPen(QColor("#e6e6e6"), 1.5))
        p.drawArc(r, int(-self._a * 16), 90 * 16)


class _Glyph(QWidget):
    """Simple line icons drawn in code: chip (spinning ring), keyboard,
    mic, tick."""

    def __init__(self, kind: str, size: int = 64, parent=None) -> None:
        super().__init__(parent)
        self.kind = kind
        self.color = "#e6e6e6"
        self.setFixedSize(size, size)
        self._clock = QElapsedTimer()
        self._clock.start()
        if kind in ("chip", "mic"):
            t = QTimer(self)
            t.timeout.connect(lambda: self.isVisible() and self.update())
            t.start(33)

    def paintEvent(self, _e) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        s = self.width()
        c = s / 2
        t = self._clock.elapsed() / 1000
        pen = QPen(QColor(self.color), max(1.5, s / 28))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        if self.kind == "chip":
            ring = QRectF(2, 2, s - 4, s - 4)
            p.setPen(QPen(QColor("#1f1f1f"), 1.5))
            p.drawEllipse(ring)
            arc = QPen(QColor("#e6e6e6"), 1.5)
            arc.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(arc)
            p.drawArc(ring, int(-(t * 150 % 360) * 16), 80 * 16)
            p.setOpacity(0.75 + 0.25 * math.cos(t * math.pi / 1.1))
            p.setPen(QPen(QColor("#e6e6e6"), 1.6))
            b = s * 0.22
            p.drawRoundedRect(QRectF(c - b, c - b, 2 * b, 2 * b), 3, 3)
            p.drawRect(QRectF(c - b * 0.45, c - b * 0.45, b * 0.9, b * 0.9))
            for k in (-0.5, 0, 0.5):
                o = k * b
                p.drawLine(int(c + o), int(c - b), int(c + o), int(c - b - 5))
                p.drawLine(int(c + o), int(c + b), int(c + o), int(c + b + 5))
                p.drawLine(int(c - b), int(c + o), int(c - b - 5), int(c + o))
                p.drawLine(int(c + b), int(c + o), int(c + b + 5), int(c + o))
            return
        if self.kind == "mic":
            p.setOpacity(0.7 + 0.3 * math.cos(t * math.pi / 0.9))
        p.setPen(pen)
        if self.kind == "keyboard":
            w, h = s * 0.8, s * 0.5
            r = QRectF(c - w / 2, c - h / 2, w, h)
            p.drawRoundedRect(r, 4, 4)
            for row in range(2):
                for col in range(5):
                    x = r.left() + w * (0.18 + col * 0.16)
                    y = r.top() + h * (0.3 + row * 0.22)
                    p.drawPoint(int(x), int(y))
            p.drawLine(int(r.left() + w * 0.3), int(r.top() + h * 0.76),
                       int(r.right() - w * 0.3), int(r.top() + h * 0.76))
        elif self.kind == "mic":
            mw, mh = s * 0.26, s * 0.42
            p.drawRoundedRect(QRectF(c - mw / 2, s * 0.14, mw, mh), mw / 2, mw / 2)
            arc = QRectF(c - s * 0.24, s * 0.2, s * 0.48, s * 0.48)
            p.drawArc(arc, 200 * 16, 140 * 16)
            p.drawLine(int(c), int(s * 0.68), int(c), int(s * 0.82))
        elif self.kind == "tick":
            p.setPen(QPen(QColor(T.SUCCESS), max(1.6, s / 24)))
            p.drawEllipse(QRectF(s * 0.12, s * 0.12, s * 0.76, s * 0.76))
            path = QPainterPath()
            path.moveTo(s * 0.34, s * 0.51)
            path.lineTo(s * 0.45, s * 0.62)
            path.lineTo(s * 0.67, s * 0.4)
            p.drawPath(path)


class _NavButton(QPushButton):
    """44 px rounded-square arrow button."""

    def __init__(self, forward: bool, parent=None) -> None:
        super().__init__(parent)
        self.forward = forward
        self.setFixedSize(44, 44)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName("Next" if forward else "Back")
        self.setStyleSheet("QPushButton { background: transparent; border: none; }")

    def paintEvent(self, _e) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        hover = self.underMouse()
        p.setPen(QPen(QColor("#d0d0d0" if self.forward else
                             ("#5a5a5a" if hover else "#3a3a3a")), 1))
        p.setBrush(QColor("#0d0d0d" if hover else "#000000"))
        p.drawRoundedRect(QRectF(0.5, 0.5, 43, 43), 10, 10)
        pen = QPen(QColor("#f2f2f2"), 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        c, d = 22.0, 1 if self.forward else -1
        p.drawLine(int(c - 7 * d), int(c), int(c + 7 * d), int(c))
        path = QPainterPath()
        path.moveTo(c + 2 * d, c - 5)
        path.lineTo(c + 7 * d, c)
        path.lineTo(c + 2 * d, c + 5)
        p.drawPath(path)


class _Bar(QWidget):
    """Thin 240 px progress bar with the silver gradient fill."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFixedSize(240, 3)
        self._track = QFrame(self)
        self._track.setObjectName("track")
        self._track.setGeometry(0, 0, 240, 3)
        self._fill = QFrame(self)
        self._fill.setObjectName("fill")
        self.set(0)

    def set(self, frac: float) -> None:
        self._fill.setGeometry(0, 0, int(240 * min(1.0, max(0.0, frac))), 3)


class _CheckBridge(QObject):
    """Carries the background key check's result back to the GUI thread."""
    done = Signal(bool, str, str)  # ok, message, key


# ---------------------------------------------------------------- window
class SetupWindow(QDialog):
    def __init__(self, hotkey: str, on_key_saved: Callable[[], None] | None = None,
                 save_key: Callable[[str], None] | None = None,
                 check_key: Callable[[str], tuple[bool, str]] = check_api_key,
                 parent: QWidget | None = None, *, local: bool = False,
                 model_status: Callable[[], str] | None = None,
                 on_finish: Callable[[], None] | None = None,
                 keyboard_problem: Callable[[], str] | None = None,
                 open_mic: bool = True,
                 on_close: Callable[[], None] | None = None,
                 retry_model: Callable[[], None] | None = None,
                 skip_welcome: bool = False) -> None:
        super().__init__(parent)
        self._on_close = on_close
        self._retry_model_cb = retry_model
        self._next_on = False
        self._mic_heard = False
        self._dictated = False
        self._try_ok = False
        self._hotkey = hotkey
        self._on_key_saved = on_key_saved
        self._save_key = save_key or _default_save_key
        self._check_key = check_key
        self._local = local
        self._model_status = model_status
        self._on_finish = on_finish
        self._open_mic = open_mic
        self._key_ok = local
        self._bridge = _CheckBridge()
        self._bridge.done.connect(self._on_check_done)
        self._space_low = False
        if keyboard_problem is None:
            keyboard_problem = _linux_keyboard_problem
        self._keyboard_problem = keyboard_problem

        self.setWindowTitle(f"Set up {APP_NAME}")
        self.setWindowIcon(T.app_icon())
        self.setStyleSheet(_STYLE)
        self.setMinimumSize(820, 540)
        scr = QGuiApplication.primaryScreen()
        if scr is not None:
            g = scr.availableGeometry()
            self.resize(max(820, int(g.width() * 0.62)), max(540, int(g.height() * 0.66)))

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self._stack = QStackedWidget()
        outer.addWidget(self._stack, 1)

        # pages (order matters)
        self._pages: list[tuple[str, QWidget]] = []
        self._add("welcome", self._build_welcome())
        if local:
            self._add("model", self._build_model())
        else:
            self._add("key", self._build_key())
        if keyboard_problem():
            self._add("keyboard", self._build_keyboard())
        self._add("mic", self._build_mic())
        self._add("try", self._build_try())
        self._add("ready", self._build_ready())

        # footer: brand left, back/next right
        foot = QWidget()
        fl = QHBoxLayout(foot)
        fl.setContentsMargins(34, 0, 34, 22)
        self._brand = QWidget()
        bl = QHBoxLayout(self._brand)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(8)
        mark = QLabel()
        mark.setPixmap(T.logo_pixmap(18, T.TEXT_FAINT))
        bl.addWidget(mark)
        os_name = "Windows" if IS_WINDOWS else "Linux"
        brand_txt = QLabel(f"{APP_NAME} for {os_name}")
        brand_txt.setObjectName("brand")
        bl.addWidget(brand_txt)
        fl.addWidget(self._brand)
        fl.addStretch()
        fl.addSpacing(10)
        self._next = _NavButton(True)
        self._next.clicked.connect(
            lambda: self._next_on and self._go(self._index + 1))
        self._next_fx = QGraphicsOpacityEffect(self._next)
        self._next.setGraphicsEffect(self._next_fx)
        self._next_anim = QPropertyAnimation(self._next_fx, b"opacity", self)
        self._next_anim.setDuration(350)
        self._next_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        fl.addWidget(self._next)
        outer.addWidget(foot)

        # mic + key hooks
        self._mic_db = -90.0
        self._mic_peak = -90.0
        self._mic_stream = None
        self._mic_timer = QTimer(self)
        self._mic_timer.timeout.connect(self._mic_tick)
        self._model_timer = QTimer(self)
        self._model_timer.timeout.connect(self._model_tick)
        self._held: set = set()
        self._filtering = False

        self._index = -1
        # Windows: the installer already showed the welcome and system check,
        # so the app carries on at the next step (the speech model).
        self._go(1 if skip_welcome else 0)

    # ------------------------------------------------------------ helpers
    def _add(self, name: str, page: QWidget) -> None:
        self._pages.append((name, page))
        self._stack.addWidget(page)

    def _page(self, *widgets, spacing: int = 0) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(40, 60, 40, 0)
        lay.setSpacing(0)
        lay.addStretch(1)
        for w in widgets:
            if isinstance(w, int):
                lay.addSpacing(w)
            else:
                lay.addWidget(w, 0, Qt.AlignmentFlag.AlignHCenter)
        lay.addStretch(1)
        return page

    def page_names(self) -> list[str]:
        return [n for n, _ in self._pages]

    def current_page(self) -> str:
        return self._pages[self._index][0]

    def _set_next(self, visible: bool, animate: bool = False) -> None:
        self._next_on = visible
        self._next.setEnabled(visible)
        self._next_anim.stop()
        if animate and visible:
            self._next_anim.setStartValue(self._next_fx.opacity())
            self._next_anim.setEndValue(1.0)
            self._next_anim.start()
        else:
            self._next_fx.setOpacity(1.0 if visible else 0.0)

    def _go(self, i: int) -> None:
        if not 0 <= i < len(self._pages) or i == self._index:
            return
        prev = self.current_page() if self._index >= 0 else ""
        if prev == "mic":
            self._stop_mic()
        if prev == "model":
            self._model_timer.stop()
        if prev == "try":
            self._key_filter(False)
        self._index = i
        name, page = self._pages[i]
        self._stack.setCurrentWidget(page)
        self._brand.setVisible(name in ("welcome", "model"))
        # A passed page stays passed: there is no back arrow.
        last = i == len(self._pages) - 1
        self._next.setVisible(not last)
        # The arrow shows only once this page's step is really done.
        self._set_next(not last and self._step_done(name))
        if name == "welcome":
            self._start_welcome()
        elif name == "model":
            self._model_tick()
            self._model_timer.start(300)
        elif name == "key":
            self._key_edit.setFocus()
        elif name == "mic":
            self._start_mic()
        elif name == "try":
            self._try_box.setFocus()
            self._key_filter(True)

    def _step_done(self, name: str) -> bool:
        if name == "model":
            return self._model_is_ready()
        if name == "key":
            return self._key_ok
        if name == "keyboard":
            return not self._keyboard_problem()
        if name == "mic":
            return self._mic_heard
        if name == "try":
            return self._try_ok
        return False   # welcome: its system check shows the arrow

    def _unlock(self, name: str) -> None:
        """This page's step just got done: fade the arrow in."""
        if self.current_page() == name and not self._next_on:
            self._set_next(True, animate=True)

    # ------------------------------------------------------------ welcome
    def _build_welcome(self) -> QWidget:
        self._w_wave = _Wave(200, 70)
        title = _label(f"Welcome to {APP_NAME}", "h")
        self._tag = _Tagline()
        self._tag.finished.connect(self._start_check)
        # check line: spinner + text, or the red failure + Try again
        self._chk = QWidget()
        self._chk.setFixedSize(360, 24)
        cl = QHBoxLayout(self._chk)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(8)
        cl.addStretch()
        self._chk_spin = _Spinner()
        cl.addWidget(self._chk_spin)
        self._chk_text = QLabel("Checking system compatibility")
        self._chk_text.setStyleSheet(f"color: #6a6a6a; font: 12px '{T.SANS}';")
        cl.addWidget(self._chk_text)
        self._retry = QPushButton("Try again")
        self._retry.setObjectName("ghost")
        self._retry.setCursor(Qt.CursorShape.PointingHandCursor)
        self._retry.clicked.connect(self._start_check)
        cl.addWidget(self._retry)
        cl.addStretch()
        self._chk_fx = QGraphicsOpacityEffect(self._chk)
        self._chk.setGraphicsEffect(self._chk_fx)
        return self._page(self._w_wave, 18, title, 8, self._tag, 26, self._chk)

    def _start_welcome(self) -> None:
        self._chk_fx.setOpacity(0)
        self._set_next(False)
        self._tag.play()

    def _start_check(self) -> None:
        self._chk_fx.setOpacity(1)
        self._chk_spin.show()
        self._retry.hide()
        self._chk_text.setStyleSheet(f"color: #6a6a6a; font: 12px '{T.SANS}';")
        self._chk_text.setText("Checking system compatibility")
        self._set_next(False)
        QTimer.singleShot(1400, self._finish_check)

    def _system_ok(self) -> bool:
        if self._space_low:          # test hook
            return False
        _mb, ready = _model_info()
        if not self._local or ready():
            return True
        return free_space_ok()

    def _finish_check(self) -> None:
        if self.current_page() != "welcome":
            return
        if self._system_ok():
            anim = QPropertyAnimation(self._chk_fx, b"opacity", self)
            anim.setDuration(300)
            anim.setStartValue(1.0)
            anim.setEndValue(0.0)
            anim.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)
            QTimer.singleShot(350, lambda: self._set_next(True, animate=True))
        else:
            self._chk_spin.hide()
            self._chk_text.setStyleSheet(f"color: {T.DANGER}; font: 12px '{T.SANS}';")
            self._chk_text.setText("Not enough space. 1.5 GB needed.")
            self._retry.show()

    # -------------------------------------------------------------- model
    def _build_model(self) -> QWidget:
        self._model_mb, self._model_ready = _model_info()
        chip = _Glyph("chip", 64)
        title = _label("Configuring the speech model", "h")
        sub = _label("NVIDIA speech model runs on your computer.", "p")
        self._m_bar = _Bar()
        self._m_text = _label(f"0 of {self._model_mb} MB", "sm")
        self._m_retry = QPushButton("Try again")
        self._m_retry.setObjectName("ghost")
        self._m_retry.setCursor(Qt.CursorShape.PointingHandCursor)
        self._m_retry.clicked.connect(self._retry_model)
        self._m_retry.hide()
        # After the download: unpack + load, shown like the welcome check.
        self._m_inst = QWidget()
        self._m_inst.setFixedSize(360, 24)
        il = QHBoxLayout(self._m_inst)
        il.setContentsMargins(0, 0, 0, 0)
        il.setSpacing(8)
        il.addStretch()
        il.addWidget(_Spinner())
        inst_text = QLabel("Installing")
        inst_text.setStyleSheet(f"color: #6a6a6a; font: 12px '{T.SANS}';")
        il.addWidget(inst_text)
        il.addStretch()
        self._m_inst_fx = QGraphicsOpacityEffect(self._m_inst)
        self._m_inst.setGraphicsEffect(self._m_inst_fx)
        self._m_inst_fx.setOpacity(0)
        self._m_installing = False
        self._m_done = False
        return self._page(chip, 18, title, 8, sub, 24, self._m_bar, 10,
                          self._m_text, 10, self._m_retry, 0, self._m_inst)

    def _set_installing(self, on: bool) -> None:
        if on != self._m_installing:
            self._m_installing = on
            self._m_inst_fx.setOpacity(1.0 if on else 0.0)

    def _model_done(self) -> None:
        """Ready: fade "Installing" out, then fade the arrow in, the same
        way the welcome page's system check finishes."""
        if self._m_done:
            return
        self._m_done = True
        if self._m_installing:
            self._m_installing = False
            anim = QPropertyAnimation(self._m_inst_fx, b"opacity", self)
            anim.setDuration(300)
            anim.setStartValue(1.0)
            anim.setEndValue(0.0)
            anim.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)
            QTimer.singleShot(350, lambda: self._unlock("model"))
        else:
            self._unlock("model")

    def _model_state(self) -> str:
        if self._model_status is not None:
            try:
                return str(self._model_status() or "")
            except Exception:
                return ""
        return ""

    def _model_is_ready(self) -> bool:
        st = self._model_state()
        return st == "ready" or (not st and self._model_ready())

    def _retry_model(self) -> None:
        self._m_retry.hide()
        self._m_text.setObjectName("sm")
        self._m_text.setText("Trying again…")
        if self._retry_model_cb is not None:
            try:
                self._retry_model_cb()
            except Exception as e:
                log.warning("Model retry failed: %s", e)
        self._model_tick()

    def _model_tick(self) -> None:
        st = self._model_state()
        mb = self._model_mb
        if not st.startswith("error"):
            self._m_retry.hide()
        if self._model_is_ready():
            self._m_bar.set(1)
            self._m_text.setObjectName("sm")
            self._m_text.setText(f"{mb} of {mb} MB")
            self._model_done()
        elif st.startswith("downloading"):
            try:
                frac = int(st.split()[1].rstrip("%")) / 100
            except (IndexError, ValueError):
                frac = 0.0
            self._m_bar.set(frac)
            self._m_text.setObjectName("sm")
            self._m_text.setText(f"{round(min(frac, 1.0) * mb)} of {mb} MB")
            self._set_installing(frac >= 1)   # downloaded: now unpacking
        elif st.startswith("error"):
            self._set_installing(False)
            self._m_text.setObjectName("error")
            self._m_text.setText("Couldn't get the speech model. "
                                 "Check your internet connection.")
            self._m_retry.setVisible(self._retry_model_cb is not None)
        else:   # loading (already downloaded) or starting
            if self._model_ready():
                self._m_bar.set(1)
                self._m_text.setText(f"{mb} of {mb} MB")
                self._set_installing(True)
            else:
                self._m_text.setText(f"0 of {mb} MB")
        self._m_text.style().unpolish(self._m_text)
        self._m_text.style().polish(self._m_text)

    # ---------------------------------------------------------- groq key
    def _build_key(self) -> QWidget:
        title = _label("Connect Groq", "h")
        sub = _label("Paste your Groq API key. It's saved on this computer only.", "p")
        get = QPushButton("Get a free key")
        get.setObjectName("ghost")
        get.setCursor(Qt.CursorShape.PointingHandCursor)
        get.clicked.connect(self._open_console)
        box = QWidget()
        box.setFixedWidth(340)
        bl = QVBoxLayout(box)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(10)
        self._key_edit = QLineEdit()
        self._key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._key_edit.setPlaceholderText("gsk_...")
        self._key_edit.returnPressed.connect(self._on_save_key)
        bl.addWidget(self._key_edit)
        row = QHBoxLayout()
        show = QCheckBox("Show key")
        show.toggled.connect(lambda on: self._key_edit.setEchoMode(
            QLineEdit.EchoMode.Normal if on else QLineEdit.EchoMode.Password))
        row.addWidget(show)
        row.addStretch()
        self._save_btn = QPushButton("Save key")
        self._save_btn.setObjectName("cta")
        self._save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._save_btn.clicked.connect(self._on_save_key)
        row.addWidget(self._save_btn)
        bl.addLayout(row)
        self._key_status = _label("", "ok", 340)
        bl.addWidget(self._key_status)
        self._skip_btn = QPushButton("Skip for now")
        self._skip_btn.setObjectName("ghost")
        self._skip_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._skip_btn.clicked.connect(self.close)
        return self._page(title, 8, sub, 6, get, 22, box, 8, self._skip_btn)

    def _open_console(self) -> None:
        QDesktopServices.openUrl(QUrl(KEYS_URL))
        self._key_edit.setFocus()

    def _on_save_key(self) -> None:
        key = self._key_edit.text().strip()
        if not key:
            self._show_key_status(False, "Paste your key first.")
            return
        self._save_btn.setEnabled(False)
        self._key_edit.setEnabled(False)
        self._show_key_status(True, "Checking key...")
        threading.Thread(target=self._run_check, args=(key,), daemon=True,
                         name="key-check").start()

    def _run_check(self, key: str) -> None:
        ok, msg = self._check_key(key)
        self._bridge.done.emit(ok, msg, key)

    def _on_check_done(self, ok: bool, msg: str, key: str) -> None:
        if ok:
            try:
                self._save_key(key)
            except Exception as e:
                log.error("Saving API key failed: %s", e)
                ok, msg = False, f"Couldn't save the key: {e}"
        if ok and self._on_key_saved:
            try:
                self._on_key_saved()
            except Exception as e:
                log.error("Post-key-save hook failed: %s", e)
        self._show_key_status(ok, msg)
        if not ok:
            self._save_btn.setEnabled(True)
            self._key_edit.setEnabled(True)
            self._key_edit.setFocus()
            return
        self._key_ok = True
        self._try_box.setEnabled(True)
        self._done_btn.setEnabled(True)
        self._skip_btn.hide()
        self._unlock("key")

    def _show_key_status(self, ok: bool, msg: str) -> None:
        self._key_status.setObjectName("ok" if ok else "error")
        self._key_status.setText(msg)
        self._key_status.style().unpolish(self._key_status)
        self._key_status.style().polish(self._key_status)

    # ----------------------------------------------------------- keyboard
    def _build_keyboard(self) -> QWidget:
        icon = _Glyph("keyboard", 40)
        title = _label("Allow keyboard access", "h")
        sub = _label("Needed for hotkeys and typing. Run this once in a "
                     "terminal, then log out and back in.", "p")
        cmd = QFrame()
        cmd.setObjectName("cmd")
        cmd.setFixedWidth(380)
        cl = QHBoxLayout(cmd)
        cl.setContentsMargins(14, 8, 8, 8)
        txt = QLabel(INPUT_GROUP_CMD)
        txt.setObjectName("mono")
        txt.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        cl.addWidget(txt, 1)
        self._copy_cmd = QPushButton("Copy")
        self._copy_cmd.setObjectName("cta")
        self._copy_cmd.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy_cmd.clicked.connect(self._on_copy_cmd)
        cl.addWidget(self._copy_cmd)
        self._kb_status = _label("", "sm")
        again = QPushButton("Check again")
        again.setObjectName("ghost")
        again.setCursor(Qt.CursorShape.PointingHandCursor)
        again.clicked.connect(self._recheck_keyboard)
        return self._page(icon, 18, title, 8, sub, 22, cmd, 12, again, 6, self._kb_status)

    def _on_copy_cmd(self) -> None:
        QGuiApplication.clipboard().setText(INPUT_GROUP_CMD)
        self._copy_cmd.setText("Copied")
        QTimer.singleShot(1400, lambda: self._copy_cmd.setText("Copy"))

    def _recheck_keyboard(self) -> None:
        if self._keyboard_problem():
            self._kb_status.setObjectName("sm")
            self._kb_status.setText("Not yet. Log out and back in after running it.")
        else:
            self._kb_status.setObjectName("ok")
            self._kb_status.setText("Keyboard access is on.")
            self._unlock("keyboard")
        self._kb_status.style().unpolish(self._kb_status)
        self._kb_status.style().polish(self._kb_status)

    # ---------------------------------------------------------------- mic
    _MIC_STATES = {
        "listening": ("Listening…", "#8a8a8a"),
        "quiet": ("Too quiet. Move closer.", T.DANGER),
        "good": ("Sounds good", None),
        "none": ("Couldn't open the microphone. Check Settings → Sound.", "#8a8a8a"),
    }

    def _build_mic(self) -> QWidget:
        self._mic_icon = _Glyph("mic", 40)
        self._mic_icon.color = _GREY
        title = _label("Say something", "h")
        self._mic_wave = _Wave(240, 60, amp=0.06)
        self._mic_text = _label("", "p")
        self._mic_text.setMinimumHeight(21)
        self._set_mic_state("listening")
        return self._page(self._mic_icon, 18, title, 20, self._mic_wave, 8, self._mic_text)

    def _set_mic_state(self, state: str) -> None:
        self.mic_state = state
        text, color = self._MIC_STATES[state]
        self._mic_text.setText(text)
        c = color or "#e6e6e6"
        self._mic_text.setStyleSheet(f"color: {c}; font: 13px '{T.SANS}';")
        self._mic_icon.color = c
        self._mic_wave.flat = color if state in ("listening", "quiet", "none") else None

    def _start_mic(self) -> None:
        self._mic_peak = -90.0
        self._mic_db = -90.0
        self._set_mic_state("listening")
        if self._open_mic:
            try:
                import numpy as np
                import sounddevice as sd

                def cb(indata, _frames, _time, _status):
                    x = indata.astype(np.float32) / 32768.0
                    rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
                    self._mic_db = 20 * math.log10(max(rms, 1e-6))

                self._mic_stream = sd.InputStream(samplerate=16000, channels=1,
                                                  dtype="int16", callback=cb)
                self._mic_stream.start()
            except Exception as e:
                log.info("Setup mic test unavailable: %s", e)
                self._mic_stream = None
                self._set_mic_state("none")
                return
        self._mic_timer.start(50)

    def feed_level(self, db: float) -> None:
        """Push a mic level (dBFS); used by tests and when no stream is open."""
        self._mic_db = db

    def _mic_tick(self) -> None:
        db = self._mic_db
        self._mic_peak = max(db, self._mic_peak - 1.2)
        pk = self._mic_peak
        if pk >= -32:
            state = "good"
        elif pk >= -46:
            state = "quiet"
        else:
            state = "listening"
        if state != getattr(self, "mic_state", ""):
            self._set_mic_state(state)
        if state == "good" and not self._mic_heard:
            self._mic_heard = True
            self._unlock("mic")
        self._mic_wave.target = min(1.0, max(0.06, (db + 60) / 35))

    def _stop_mic(self) -> None:
        self._mic_timer.stop()
        if self._mic_stream is not None:
            try:
                self._mic_stream.stop()
                self._mic_stream.close()
            except Exception:
                pass
            self._mic_stream = None

    # ---------------------------------------------------------------- try
    def _build_try(self) -> QWidget:
        keys = QWidget()
        kl = QHBoxLayout(keys)
        kl.setContentsMargins(0, 0, 0, 0)
        kl.setSpacing(8)
        self._key_chips: list[tuple[QLabel, object]] = []
        for part in _hotkey_parts(self._hotkey):
            chip = QLabel(part)
            chip.setObjectName("key")
            chip.setProperty("on", "false")
            kl.addWidget(chip)
            self._key_chips.append((chip, _qt_key(part)))
        title = _label("Hold and say hello", "h")
        self._try_box = QPlainTextEdit()
        self._try_box.setPlaceholderText(PLACEHOLDER)
        self._try_box.setFixedSize(300, 70)
        self._try_box.textChanged.connect(self._on_try_text)
        self._try_box.setEnabled(self._key_ok)
        self._try_status = _label("", "ok")
        return self._page(keys, 18, title, 22, self._try_box, 10, self._try_status)

    def _key_filter(self, on: bool) -> None:
        app = QGuiApplication.instance()
        if app is None or on == self._filtering:
            return
        if on:
            app.installEventFilter(self)
        else:
            app.removeEventFilter(self)
            self._held.clear()
            self._paint_keys()
        self._filtering = on

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        t = ev.type()
        if t in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease) and not ev.isAutoRepeat():
            k = ev.key()
            if t == QEvent.Type.KeyPress:
                self._held.add(k)
            else:
                self._held.discard(k)
            self._paint_keys()
        elif t == QEvent.Type.ApplicationDeactivate:
            self._held.clear()
            self._paint_keys()
        return False

    def _paint_keys(self) -> None:
        for chip, k in self._key_chips:
            on = "true" if k is not None and k in self._held else "false"
            if chip.property("on") != on:
                chip.setProperty("on", on)
                chip.style().unpolish(chip)
                chip.style().polish(chip)

    def note_dictation(self, *_a) -> None:
        """A dictation just finished (connected to the app's history signal)."""
        self._dictated = True
        QTimer.singleShot(300, self._on_try_text)

    def _on_try_text(self) -> None:
        # Typing by hand doesn't count: the step passes only once a real
        # dictation has finished and its words are in the box.
        if (self._dictated and not self._try_ok
                and self._try_box.toPlainText().strip()):
            self._try_ok = True
            self._try_status.setText("It works! You can now dictate into any app.")
            self._unlock("try")

    # -------------------------------------------------------------- ready
    def _build_ready(self) -> QWidget:
        tick = _Glyph("tick", 44)
        title = _label("You're ready", "h")
        hint = _label(f"{_pretty_hotkey(self._hotkey)} to dictate. "
                      "Alt + A for live typing.", "p")
        self._done_btn = QPushButton("Start dictating")
        self._done_btn.setObjectName("cta")
        self._done_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._done_btn.setEnabled(self._key_ok)
        self._done_btn.clicked.connect(self._finish)
        return self._page(tick, 14, title, 8, hint, 22, self._done_btn)

    def _finish(self) -> None:
        mark_setup_done()
        if self._on_finish:
            try:
                self._on_finish()
            except Exception as e:
                log.warning("Setup finish hook failed: %s", e)
        self.close()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._stop_mic()
        self._model_timer.stop()
        self._key_filter(False)
        # Only finishing marks setup done; closing early brings it back
        # on the next start.
        super().closeEvent(event)
        # Finished or closed early: either way the app opens next.
        on_close, self._on_close = self._on_close, None
        if on_close:
            try:
                on_close()
            except Exception as e:
                log.warning("Setup close hook failed: %s", e)


def _linux_keyboard_problem() -> str:
    if not IS_LINUX:
        return ""
    try:
        from src import linux_input
        return linux_input.permission_problem()
    except Exception:
        return ""


def _default_save_key(key: str) -> None:
    from src.config import set_api_key
    set_api_key(key)

