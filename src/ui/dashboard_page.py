"""Dashboard page: status, time saved this week, recent dictations, this week.

Layout (one focal point, then two columns):
  greeting + date                                  ● Ready (status pill)
  Time saved this week (big)   words this week · day streak
  Recent dictations (wide)     |  This week chart + "learned N word fixes"
  quiet line: mostly in <apps> · Groq usage (only when Groq is on)

Stats come from :mod:`src.stats` over the dictation history.
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Callable

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from src import stats as S
from src.ui import theme as T
from src.ui.icons import button_icon, line_pixmap

log = logging.getLogger(__name__)

_STYLE = f"""
QWidget#dashboardPage, QWidget#dashBody {{ background-color: {T.BG}; }}
QFrame#fixes {{ background: {T.SURFACE}; border: 1px solid {T.BORDER}; border-radius: 10px; }}
QFrame#pill {{ background: {T.SURFACE}; border: 1px solid {T.BORDER}; border-radius: 15px; }}
QFrame#pill[bad="true"] {{ border-color: #5a3a3a; }}
QFrame#rule {{ background: #161616; }}
QFrame#rowRule {{ background: #141414; }}
QPushButton#link {{ background: transparent; border: none; color: {T.TEXT_MUTED};
    font: 12px '{T.SANS}'; padding: 0; text-align: right; }}
QPushButton#link:hover {{ color: {T.TEXT}; }}
QPushButton#copy {{ background: transparent; border: none; border-radius: 6px; padding: 4px; }}
QPushButton#copy:hover {{ background: {T.SURFACE_HOVER}; }}
{T.SCROLLBARS}
{T.MENUS}
"""

RECENT_COUNT = 4


def greeting(name: str, now: datetime | None = None) -> str:
    h = (now or datetime.now()).hour
    part = "morning" if 5 <= h < 12 else "afternoon" if 12 <= h < 17 else "evening"
    return f"Good {part}, {name}" if name else f"Good {part}"


def when_label(ts: str, now: datetime | None = None) -> str:
    """'7:42 PM' today, 'Yesterday', else 'Mon 3 Nov'."""
    try:
        t = datetime.fromisoformat(ts).astimezone()
    except (TypeError, ValueError):
        return ""
    today = (now or datetime.now()).astimezone().date()
    days = (today - t.date()).days
    if days == 0:
        return t.strftime("%I:%M %p").lstrip("0")
    if days == 1:
        return "Yesterday"
    return f"{t:%a} {t.day} {t:%b}"


def apps_line(apps: list[str]) -> str:
    if not apps:
        return ""
    return "Mostly in " + " and ".join(apps)


# ── Pieces ───────────────────────────────────────────────────────────────────
class _Big(QWidget):
    """The hero number in the silver gradient, with a smaller unit after it."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._num, self._unit = "0", "min"
        self.setFixedHeight(60)

    def set(self, num: str, unit: str) -> None:
        self._num, self._unit = num, unit
        self.updateGeometry()
        self.update()

    def _fonts(self) -> tuple[QFont, QFont]:
        big = QFont(T.SANS)
        big.setPixelSize(52)
        big.setWeight(QFont.Weight.Medium)
        big.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 96)
        small = QFont(T.SANS)
        small.setPixelSize(22)
        small.setWeight(QFont.Weight.Medium)
        return big, small

    def sizeHint(self):  # noqa: N802
        from PySide6.QtGui import QFontMetrics
        big, small = self._fonts()
        w = (QFontMetrics(big).horizontalAdvance(self._num) + 6
             + QFontMetrics(small).horizontalAdvance(self._unit) + 4)
        from PySide6.QtCore import QSize
        return QSize(w, 60)

    def paintEvent(self, event) -> None:  # noqa: N802
        from PySide6.QtGui import QFontMetrics
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        big, small = self._fonts()
        base = 52
        pen = QPen()
        pen.setBrush(T.silver_gradient(6, base + 2))
        p.setPen(pen)
        p.setFont(big)
        p.drawText(QPointF(0, base), self._num)
        x = QFontMetrics(big).horizontalAdvance(self._num) + 6
        p.setFont(small)
        p.drawText(QPointF(x, base), self._unit)


class _StatusPill(QFrame):
    """'● Ready', green dot; soft red text and dot when something is wrong.
    Hover shows the details (microphone, speech model, hotkeys)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("pill")
        self.setFixedHeight(30)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 0, 13, 0)
        lay.setSpacing(8)
        self._dot = QLabel()
        self._dot.setFixedSize(7, 7)
        self._text = QLabel("Ready")
        lay.addWidget(self._dot)
        lay.addWidget(self._text)
        self.set(True, "Ready", [])

    def set(self, ok: bool, text: str, details: list[str]) -> None:
        color = T.SUCCESS if ok else T.DANGER
        self._dot.setStyleSheet(f"background: {color}; border-radius: 3px;")
        self._text.setText(text)
        self._text.setStyleSheet(T.label_style(T.TEXT_SOFT if ok else T.DANGER, 12))
        self.setProperty("bad", "false" if ok else "true")
        self.style().unpolish(self)
        self.style().polish(self)
        self.setToolTip("\n".join(details))


class WeekChart(QWidget):
    """Mon..Sun bars. Today in the silver gradient, past days grey,
    days still to come a faint stub. Hover shows the word count."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._data: list[tuple[date, int]] = []
        self._today = date.today()
        self.setFixedHeight(118)
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_data(self, data: list[tuple[date, int]], today: date | None = None) -> None:
        self._data = data
        self._today = today or date.today()
        self.update()

    def _slot(self, i: int) -> QRectF:
        n = max(1, len(self._data))
        gap = 8.0
        w = (self.width() - gap * (n - 1)) / n
        return QRectF(i * (w + gap), 0, w, self.height())

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        peak = max((v for _, v in self._data), default=0) or 1
        plot_h = self.height() - 22
        font = p.font()
        font.setPixelSize(10)
        p.setFont(font)
        for i, (d, v) in enumerate(self._data):
            slot = self._slot(i)
            future = d > self._today
            h = 3.0 if (future or v == 0) else max(4.0, (plot_h - 8) * v / peak)
            bar = QRectF(slot.left(), plot_h - h, slot.width(), h)
            p.setPen(Qt.PenStyle.NoPen)
            if d == self._today and v:
                p.setBrush(T.silver_gradient(bar.top(), bar.bottom()))
            else:
                p.setBrush(QColor("#141414" if (future or v == 0) else "#222222"))
            r = min(4.0, slot.width() / 2, h / 2)
            p.drawRoundedRect(bar, r, r)
            p.setPen(QColor("#8a8a8a" if d == self._today else "#555555"))
            p.drawText(QRectF(slot.left() - 6, plot_h + 6, slot.width() + 12, 14),
                       Qt.AlignmentFlag.AlignHCenter, f"{d:%a}")

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        x = event.position().x()
        for i, (d, v) in enumerate(self._data):
            if self._slot(i).left() <= x < self._slot(i).right() and d <= self._today:
                QToolTip.showText(event.globalPosition().toPoint(),
                                  f"{d:%A} · {v:,} words", self)
                return
        QToolTip.hideText()


class _RecentRow(QWidget):
    """One recent dictation: two lines of text, 'time · app', copy button."""

    def __init__(self, entry: dict, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._text = entry.get("text", "")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 11, 0, 11)
        lay.setSpacing(12)
        col = QVBoxLayout()
        col.setSpacing(3)
        body = QLabel(self._two_lines(self._text))
        body.setWordWrap(True)
        body.setStyleSheet(T.label_style("#e6e6e6", 13))
        body.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        meta_bits = [when_label(entry.get("ts", ""))]
        if entry.get("app"):
            meta_bits.append(entry["app"])
        meta = QLabel(" · ".join(b for b in meta_bits if b))
        meta.setStyleSheet(T.label_style(T.TEXT_FAINT, 11))
        col.addWidget(body)
        col.addWidget(meta)
        lay.addLayout(col, stretch=1)
        self._copy = QPushButton()
        self._copy.setObjectName("copy")
        self._copy.setToolTip("Copy")
        self._copy.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy.setIcon(button_icon("copy", 15, "#6a6a6a", "#ffffff"))
        self._copy.clicked.connect(self._do_copy)
        lay.addWidget(self._copy, alignment=Qt.AlignmentFlag.AlignTop)

    @staticmethod
    def _two_lines(text: str, limit: int = 150) -> str:
        text = " ".join(text.split())
        return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"

    def _do_copy(self) -> None:
        QGuiApplication.clipboard().setText(self._text)
        self._copy.setIcon(button_icon("check", 15, T.SUCCESS))
        QTimer.singleShot(1200, lambda: self._copy.setIcon(
            button_icon("copy", 15, "#6a6a6a", "#ffffff")))


def _rule(name: str = "rowRule") -> QFrame:
    f = QFrame()
    f.setObjectName(name)
    f.setFixedHeight(1)
    return f


# ── Page ─────────────────────────────────────────────────────────────────────
class DashboardPage(QWidget):
    open_history = Signal()

    def __init__(self, display_name: str = "", parent: QWidget | None = None,
                 status_check: Callable[[], tuple[bool, str, list[str]]] | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("dashboardPage")
        self.setStyleSheet(_STYLE)
        self._name = display_name
        self._groq = False
        self._fix_count = 0
        self._status_check = status_check or default_status
        self._build_ui()
        self.refresh()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget()
        body.setObjectName("dashBody")
        lay = QVBoxLayout(body)
        lay.setContentsMargins(36, 30, 36, 26)
        lay.setSpacing(0)
        scroll.setWidget(body)
        outer.addWidget(scroll)

        # Greeting + date, status pill on the right.
        top = QHBoxLayout()
        left = QVBoxLayout()
        left.setSpacing(5)
        self._greet = QLabel("")
        self._greet.setStyleSheet(T.heading_style(22, 500))
        self._date = QLabel("")
        self._date.setStyleSheet(T.label_style(T.TEXT_FAINT, 12))
        left.addWidget(self._greet)
        left.addWidget(self._date)
        top.addLayout(left, stretch=1)
        self._pill = _StatusPill()
        top.addWidget(self._pill, alignment=Qt.AlignmentFlag.AlignTop)
        lay.addLayout(top)
        lay.addSpacing(30)

        # Hero: time saved this week, then words + streak.
        hero = QHBoxLayout()
        hero.setSpacing(36)
        big_col = QVBoxLayout()
        big_col.setSpacing(6)
        big_col.addStretch()
        cap = QLabel("Time saved this week")
        cap.setStyleSheet(T.label_style("#7a7a7a", 12))
        self._big = _Big()
        big_col.addWidget(cap)
        big_col.addWidget(self._big)
        hero.addLayout(big_col)
        self._words_week = self._small_stat(hero, "Words this week")
        self._streak = self._small_stat(hero, "Day streak")
        hero.addStretch()
        lay.addLayout(hero)
        lay.addSpacing(26)
        lay.addWidget(_rule("rule"))
        lay.addSpacing(28)

        # Two columns.
        cols = QHBoxLayout()
        cols.setSpacing(28)
        recent = QVBoxLayout()
        recent.setSpacing(0)
        head = QHBoxLayout()
        lbl = QLabel("Recent")
        lbl.setStyleSheet(T.label_style(T.TEXT_MUTED, 12))
        head.addWidget(lbl)
        head.addStretch()
        link = QPushButton("See all in History →")
        link.setObjectName("link")
        link.setCursor(Qt.CursorShape.PointingHandCursor)
        link.clicked.connect(self.open_history.emit)
        head.addWidget(link)
        recent.addLayout(head)
        recent.addSpacing(4)
        self._recent_lay = QVBoxLayout()
        self._recent_lay.setSpacing(0)
        recent.addLayout(self._recent_lay)
        recent.addStretch()
        cols.addLayout(recent, stretch=155)

        week = QVBoxLayout()
        week.setSpacing(0)
        wl = QLabel("This week")
        wl.setStyleSheet(T.label_style(T.TEXT_MUTED, 12))
        week.addWidget(wl)
        week.addSpacing(14)
        self._chart = WeekChart()
        week.addWidget(self._chart)
        week.addSpacing(20)
        self._fixes = QFrame()
        self._fixes.setObjectName("fixes")
        fl = QHBoxLayout(self._fixes)
        fl.setContentsMargins(13, 11, 13, 11)
        fl.setSpacing(10)
        icon = QLabel()
        icon.setPixmap(line_pixmap("sparkle", 16, "#e6e6e6"))
        fl.addWidget(icon, alignment=Qt.AlignmentFlag.AlignTop)
        ftxt = QVBoxLayout()
        ftxt.setSpacing(2)
        self._fixes_title = QLabel("")
        self._fixes_title.setStyleSheet(T.label_style(T.TEXT_SOFT, 12))
        fsub = QLabel("From your edits in History")
        fsub.setStyleSheet(T.label_style("#6a6a6a", 11))
        ftxt.addWidget(self._fixes_title)
        ftxt.addWidget(fsub)
        fl.addLayout(ftxt, stretch=1)
        week.addWidget(self._fixes)
        week.addStretch()
        cols.addLayout(week, stretch=100)
        lay.addLayout(cols)

        lay.addSpacing(24)
        foot = QHBoxLayout()
        foot.setSpacing(18)
        self._apps = QLabel("")
        self._apps.setStyleSheet(T.label_style(T.TEXT_FAINT, 11))
        self._groq_line = QLabel("")
        self._groq_line.setStyleSheet(T.label_style(T.TEXT_FAINT, 11))
        foot.addWidget(self._apps)
        foot.addWidget(self._groq_line)
        foot.addStretch()
        lay.addLayout(foot)
        lay.addStretch()

    @staticmethod
    def _small_stat(row: QHBoxLayout, label: str) -> QLabel:
        col = QVBoxLayout()
        col.setSpacing(4)
        col.addStretch()
        cap = QLabel(label)
        cap.setStyleSheet(T.label_style("#6a6a6a", 11))
        val = QLabel("0")
        val.setStyleSheet(T.heading_style(17, 500))
        col.addWidget(cap)
        col.addWidget(val)
        col.addSpacing(4)
        row.addLayout(col)
        return val

    # ── data ────────────────────────────────────────────────────────────
    def set_groq_enabled(self, enabled: bool) -> None:
        """The Groq usage line only means something while Groq is on."""
        self._groq = bool(enabled)
        self._fill_groq()

    def set_fix_count(self, n: int) -> None:
        self._fix_count = max(0, int(n))
        self._fixes.setVisible(self._fix_count > 0)
        word = "fix" if self._fix_count == 1 else "fixes"
        self._fixes_title.setText(f"Waveform learned {self._fix_count} word {word}")

    def set_name(self, name: str) -> None:
        self._name = name
        self._greet.setText(greeting(self._name))

    def set_status(self, ok: bool, text: str, details: list[str]) -> None:
        self._pill.set(ok, text, details)

    def refresh(self) -> None:
        from src import history
        try:
            entries = history.all_entries()
        except Exception as e:
            log.warning("Dashboard: history read failed: %s", e)
            entries = []
        now = datetime.now()
        today = now.date()
        st = S.compute(entries, today=today)
        wk = S.week(entries, today=today)
        self._greet.setText(greeting(self._name, now))
        self._date.setText(f"{now:%A}, {now.day} {now:%B}")
        self._big.set(*S.format_hours(wk.time_saved_secs))
        self._words_week.setText(f"{wk.words:,}")
        days = "day" if st.streak_days == 1 else "days"
        self._streak.setText(f"{st.streak_days} {days}")
        self._chart.set_data(wk.per_day, today)
        self._apps.setText(apps_line(wk.top_apps))
        self._fill_recent(entries[:RECENT_COUNT])
        self.set_fix_count(self._fix_count)
        self._fill_groq()
        try:
            self.set_status(*self._status_check())
        except Exception as e:
            log.debug("Status check failed: %s", e)

    def _fill_recent(self, entries: list[dict]) -> None:
        while self._recent_lay.count():
            item = self._recent_lay.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        if not entries:
            note = QLabel("Your dictations will show up here.")
            note.setStyleSheet(T.label_style(T.TEXT_FAINT, 13))
            note.setContentsMargins(0, 11, 0, 0)
            self._recent_lay.addWidget(note)
            return
        for i, e in enumerate(entries):
            if i:
                self._recent_lay.addWidget(_rule())
            self._recent_lay.addWidget(_RecentRow(e))

    def _fill_groq(self) -> None:
        if not self._groq:
            self._groq_line.hide()
            return
        try:
            from src import usage
            rows = usage.today()
        except Exception:
            rows = []
        used = sum(r.get("requests", 0) for r in rows)
        self._groq_line.setText(f"Groq · {used:,} requests today")
        self._groq_line.show()


def default_status() -> tuple[bool, str, list[str]]:
    """Ready unless there is no microphone. Cheap: asks the audio library
    for the default input device."""
    try:
        import sounddevice as sd
        dev = sd.query_devices(kind="input")
        name = str(dev.get("name", "")).split(":")[0].strip() or "Default"
        return True, "Ready", [f"Microphone: {name}"]
    except Exception:
        return False, "Microphone not found", [
            "No microphone found",
            "Plug one in or pick one in your system's Sound settings."]
