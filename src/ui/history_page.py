"""History page: past dictations as a feed of cards, grouped by day.

Backed by :mod:`src.history` (SQLite). Each card shows the local time and
the first lines of the text; click to expand, hover for Copy / Delete.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QDialog,
    QDialogButtonBox,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from src.ui import theme as T
from src.ui.icons import button_icon, line_pixmap

log = logging.getLogger(__name__)

_COLLAPSED_LINES = 3

_HISTORY_STYLE = f"""
QWidget#historyPage {{ background-color: {T.BG}; }}
QWidget#feed {{ background: transparent; }}
QFrame#card {{
    background: {T.SURFACE}; border: 1px solid {T.BORDER}; border-radius: 10px;
}}
QFrame#card:hover {{ border: 1px solid #262626; }}
QFrame#searchBox {{ background: {T.SURFACE}; border: 1px solid {T.BORDER}; border-radius: 9px; }}
QFrame#searchBox[focus="true"] {{ border-color: #5a5a5a; }}
QLineEdit#search {{ background: transparent; border: none; padding: 0; color: {T.TEXT};
    font: 13px '{T.SANS}'; selection-background-color: {T.ACCENT}; selection-color: #000; }}
QPushButton#square {{ background: {T.SURFACE}; border: 1px solid {T.BORDER}; border-radius: 9px; padding: 0; }}
QPushButton#square:hover {{ border-color: #2a2a2a; }}
QPushButton#icon {{ background: transparent; border: none; border-radius: 6px; padding: 0; }}
QPushButton#icon:hover {{ background: {T.SURFACE_HOVER}; }}
QPushButton#pill {{ background: #1a1a1a; color: {T.TEXT_SOFT}; border: none; border-radius: 7px;
    padding: 5px 11px; font: 12px '{T.SANS}'; }}
QPushButton#pill:hover {{ background: #222222; }}
QPushButton#pillMain {{ background: #ffffff; color: #000000; border: none; border-radius: 7px;
    padding: 5px 11px; font: 500 12px '{T.SANS}'; }}
QPlainTextEdit#editor {{ background: #111111; color: #ffffff; border: 1px solid #9a9a9a;
    border-radius: 7px; padding: 6px; font: 13px '{T.SANS}';
    selection-background-color: {T.ACCENT}; selection-color: #000; }}
QPushButton::menu-indicator {{ image: none; width: 0; }}
{T.SCROLLBARS}
{T.MENUS}
"""


def meta_line(entry: dict) -> str:
    """'7:42 PM · Chrome'"""
    dt = local_dt(entry.get("ts", ""))
    bits = [dt.strftime("%I:%M %p").lstrip("0") if dt else ""]
    if entry.get("app"):
        bits.append(entry["app"])
    return " · ".join(b for b in bits if b)


def local_dt(ts: str) -> datetime | None:
    """Stored UTC ISO timestamp -> local datetime (None if unparseable)."""
    try:
        return datetime.fromisoformat(ts).astimezone()
    except (TypeError, ValueError):
        return None


def day_label(d: date, today: date | None = None) -> str:
    today = today or date.today()
    if d == today:
        return "Today"
    if d == today - timedelta(days=1):
        return "Yesterday"
    if d.year == today.year:
        return f"{d:%A}, {d.day} {d:%B}"
    return f"{d.day} {d:%B %Y}"


class _Card(QFrame):
    """One dictation: text + 'time · app'; hover shows Edit / Copy / Delete.
    Click to expand long text. Edit happens inside the card."""

    def __init__(self, entry: dict, on_delete, on_edit=None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("card")
        self._entry = entry
        self._on_delete = on_delete
        self._on_edit = on_edit
        self._expanded = False
        self._editor: QPlainTextEdit | None = None
        self._edit_row: QWidget | None = None
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        row = QHBoxLayout(self)
        row.setContentsMargins(14, 13, 12, 13)
        row.setSpacing(12)
        self._col = QVBoxLayout()
        self._col.setSpacing(3)
        self._text = QLabel(entry["text"])
        self._text.setWordWrap(True)
        # Top-aligned so a collapsed card shows its first lines.
        self._text.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self._text.setStyleSheet(T.label_style("#e6e6e6", 13))
        self._text.setSizePolicy(QSizePolicy.Policy.Preferred,
                                 QSizePolicy.Policy.Minimum)
        self._time = QLabel(meta_line(entry))
        self._time.setStyleSheet(T.label_style(T.TEXT_FAINT, 11))
        self._col.addWidget(self._text)
        self._col.addWidget(self._time)
        row.addLayout(self._col, stretch=1)

        acts = QHBoxLayout()
        acts.setSpacing(2)
        self._edit_btn = self._action("pencil", "Edit — Waveform learns your fixes", self._edit)
        self._copy_btn = self._action("copy", "Copy", self._copy)
        self._del_btn = self._action("trash", "Delete", self._delete, danger=True)
        for b in (self._edit_btn, self._copy_btn, self._del_btn):
            acts.addWidget(b)
        row.addLayout(acts)
        row.setAlignment(acts, Qt.AlignmentFlag.AlignTop)
        self._apply_collapse()

    def _action(self, icon: str, tip: str, slot, danger: bool = False) -> QPushButton:
        b = QPushButton()
        b.setObjectName("icon")
        b.setIcon(button_icon(icon, 15, "#6a6a6a", T.DANGER if danger else "#ffffff"))
        b.setIconSize(QSize(15, 15))
        b.setFixedSize(26, 26)
        b.setToolTip(tip)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.clicked.connect(slot)
        sp = b.sizePolicy()
        sp.setRetainSizeWhenHidden(True)  # no layout jump on hover
        b.setSizePolicy(sp)
        b.hide()
        return b

    def _apply_collapse(self) -> None:
        fm = QFontMetrics(self._text.font())
        if self._expanded:
            self._text.setMaximumHeight(16777215)
        else:
            self._text.setMaximumHeight(fm.lineSpacing() * _COLLAPSED_LINES + 2)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self._editor is None:
            self._expanded = not self._expanded
            self._apply_collapse()
        super().mouseReleaseEvent(event)

    def enterEvent(self, event) -> None:  # noqa: N802
        if self._editor is None:
            self._edit_btn.setVisible(self._on_edit is not None)
            self._copy_btn.show()
            self._del_btn.show()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._edit_btn.hide()
        self._copy_btn.hide()
        self._del_btn.hide()
        super().leaveEvent(event)

    def _copy(self) -> None:
        try:
            from src import clipboard as clipboard_io
            if not clipboard_io.copy(self._entry["text"]):
                raise RuntimeError("clipboard unavailable")
            self._copy_btn.setIcon(button_icon("check", 15, T.SUCCESS))
            QTimer.singleShot(1500, self._reset_copy)
        except Exception as e:
            log.warning("Clipboard copy failed: %s", e)

    def _reset_copy(self) -> None:
        self._copy_btn.setIcon(button_icon("copy", 15, "#6a6a6a", "#ffffff"))

    def _delete(self) -> None:
        self._on_delete(self._entry["id"])

    # ── inline edit ────────────────────────────────────────────────────
    def _edit(self) -> None:
        if self._on_edit is None or self._editor is not None:
            return
        for b in (self._edit_btn, self._copy_btn, self._del_btn):
            b.hide()
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self._editor = QPlainTextEdit(self._entry["text"])
        self._editor.setObjectName("editor")
        fm = QFontMetrics(self._editor.font())
        self._editor.setFixedHeight(max(64, fm.lineSpacing() * 4 + 16))
        self._text.hide()
        self._col.insertWidget(0, self._editor)
        self._edit_row = self._buttons_row(
            "", [("Save", True, self._save), ("Cancel", False, self._end_edit)])
        self._col.insertWidget(1, self._edit_row)
        self._editor.setFocus()

    def _buttons_row(self, text: str, buttons) -> QWidget:
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(0, 8, 0, 2)
        lay.setSpacing(8)
        if text:
            lbl = QLabel(text)
            lbl.setWordWrap(True)
            lbl.setTextFormat(Qt.TextFormat.RichText)
            lbl.setStyleSheet(T.label_style(T.TEXT_SOFT, 12))
            lay.addWidget(lbl, stretch=1)
        for label, main, slot in buttons:
            b = QPushButton(label)
            b.setObjectName("pillMain" if main else "pill")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(slot)
            lay.addWidget(b)
        if not text:
            lay.addStretch()
        return w

    def _save(self) -> None:
        new_text = self._editor.toPlainText().strip() if self._editor else ""
        old = self._entry["text"]
        if not new_text or new_text == old:
            self._end_edit()
            return
        fixes = self._on_edit(self._entry, new_text)
        self._entry = dict(self._entry, text=new_text)
        self._text.setText(new_text)
        self._end_edit(refresh=not fixes)
        if fixes:
            listing = ", ".join(
                f"<s style='color:#6a6a6a'>{_esc(w)}</s> → <b style='color:#ffffff;"
                f"font-weight:500'>{_esc(r)}</b>" for w, r in fixes[:8])
            self._edit_row = self._buttons_row(
                f"Fix these words automatically from now on? &nbsp;{listing}",
                [("Yes, learn it", True, lambda: self._learn(fixes[:8])),
                 ("Just this once", False, lambda: self._end_edit(refresh=True))])
            self._col.addWidget(self._edit_row)

    def _learn(self, fixes) -> None:
        page = self._page()
        if page is not None:
            page._learn(fixes)
        self._end_edit(refresh=True)

    def _page(self):
        w = self.parent()
        while w is not None and not isinstance(w, HistoryPage):
            w = w.parent()
        return w

    def _end_edit(self, refresh: bool = False) -> None:
        if self._editor is not None:
            self._editor.hide()
            self._editor.deleteLater()
            self._editor = None
        if self._edit_row is not None:
            self._edit_row.hide()
            self._edit_row.deleteLater()
            self._edit_row = None
        self._text.show()
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        if refresh:
            page = self._page()
            if page is not None:
                QTimer.singleShot(0, page.refresh)


def _esc(t: str) -> str:
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class HistoryPage(QWidget):
    """Search box + day-grouped feed of past dictations."""

    def __init__(self, parent: QWidget | None = None, on_learn=None) -> None:
        super().__init__(parent)
        self.setObjectName("historyPage")
        # Called with [(heard, meant), ...] the user agreed to remember.
        self._on_learn = on_learn
        self.setStyleSheet(_HISTORY_STYLE)
        self._entries: list[dict] = []
        self._build_ui()
        self.refresh()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(36, 30, 30, 20)
        outer.setSpacing(0)

        title = QLabel("History")
        title.setStyleSheet(T.heading_style(22, 500))
        outer.addWidget(title)
        outer.addSpacing(5)
        self._count = QLabel("")
        self._count.setStyleSheet(T.label_style(T.TEXT_FAINT, 12))
        outer.addWidget(self._count)
        outer.addSpacing(22)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self._search_box = QFrame()
        self._search_box.setObjectName("searchBox")
        self._search_box.setFixedHeight(38)
        sb = QHBoxLayout(self._search_box)
        sb.setContentsMargins(12, 0, 12, 0)
        sb.setSpacing(9)
        icon = QLabel()
        icon.setPixmap(line_pixmap("search", 15, "#6a6a6a"))
        sb.addWidget(icon)
        self._search = QLineEdit()
        self._search.setObjectName("search")
        self._search.setPlaceholderText("Search your dictations")
        self._search.textChanged.connect(self._on_search)
        self._search.installEventFilter(self)
        sb.addWidget(self._search, stretch=1)
        bar.addWidget(self._search_box, stretch=1)

        self._menu_btn = QPushButton()
        self._menu_btn.setObjectName("square")
        self._menu_btn.setIcon(button_icon("dots", 16, "#8a8a8a", "#ffffff"))
        self._menu_btn.setIconSize(QSize(16, 16))
        self._menu_btn.setFixedSize(38, 38)
        self._menu_btn.setToolTip("More")
        self._menu_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        menu = QMenu(self)
        menu.addAction("Export as text…", self._on_export)
        menu.addAction("Copy all from today", self._on_copy_today)
        menu.addSeparator()
        clear = menu.addAction("Delete all saved dictations…", self._on_clear)
        clear.setObjectName("danger")
        self._menu_btn.setMenu(menu)
        bar.addWidget(self._menu_btn)
        outer.addLayout(bar)
        outer.addSpacing(8)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._feed = QWidget()
        self._feed.setObjectName("feed")
        self._feed_lay = QVBoxLayout(self._feed)
        self._feed_lay.setContentsMargins(0, 0, 6, 0)
        self._feed_lay.setSpacing(8)
        self._scroll.setWidget(self._feed)
        outer.addWidget(self._scroll, stretch=1)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        from PySide6.QtCore import QEvent
        if obj is self._search and event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            self._search_box.setProperty(
                "focus", "true" if event.type() == QEvent.Type.FocusIn else "false")
            self._search_box.style().unpolish(self._search_box)
            self._search_box.style().polish(self._search_box)
        return super().eventFilter(obj, event)

    def refresh(self) -> None:
        """Reload history from the database and rebuild the feed."""
        from src.history import search
        self._entries = search(self._search.text())
        try:
            from src.history import count
            total = count()
        except Exception:
            total = len(self._entries)
        noun = "dictation" if total == 1 else "dictations"
        self._count.setText(f"{total:,} {noun} · saved on this computer")
        while self._feed_lay.count():
            item = self._feed_lay.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        if not self._entries:
            self._feed_lay.addStretch()
            self._feed_lay.addWidget(self._empty_state(), alignment=Qt.AlignmentFlag.AlignCenter)
            self._feed_lay.addStretch()
            return

        current_day = None
        for e in self._entries:
            dt = local_dt(e["ts"])
            d = dt.date() if dt else None
            if d != current_day:
                current_day = d
                lbl = QLabel((day_label(d) if d else "Earlier").upper())
                lbl.setStyleSheet(T.label_style(T.TEXT_FAINT, 11)
                                  + " letter-spacing: 0.6px;")
                lbl.setProperty("day", day_label(d) if d else "Earlier")
                self._feed_lay.addSpacing(12)
                self._feed_lay.addWidget(lbl)
            self._feed_lay.addWidget(_Card(e, self._on_delete, self._on_edit))
        self._feed_lay.addStretch()

    def _empty_state(self) -> QWidget:
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setSpacing(10)
        logo = QLabel()
        logo.setPixmap(T.logo_pixmap(64, "#2a2a2a"))
        logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(logo)
        searching = bool(self._search.text().strip())
        head = QLabel("No matches" if searching else "No dictations yet")
        head.setStyleSheet(T.heading_style(18, 500))
        head.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(head)
        sub = QLabel("Try a different word." if searching else
                     "Your dictations will show up here.")
        sub.setStyleSheet(T.label_style(T.TEXT_FAINT, 13))
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(sub)
        return box

    def _on_search(self, text: str) -> None:
        self.refresh()

    def _on_delete(self, entry_id: int) -> None:
        from src.history import delete
        delete(entry_id)
        QTimer.singleShot(0, self.refresh)  # not from inside the card's own click

    def _on_edit(self, entry: dict, new_text: str) -> list:
        """Save an edit made in a card. Returns the word fixes it implies
        (the card then asks whether to remember them)."""
        from src.history import update_text
        from src.text_rules import learn_fixes
        update_text(entry["id"], new_text)
        if self._on_learn is None:
            return []
        return learn_fixes(entry["text"], new_text)

    def _learn(self, fixes) -> None:
        try:
            self._on_learn(fixes)
        except Exception as e:
            log.warning("Saving learned fixes failed: %s", e)

    def _today_texts(self) -> list[str]:
        from src.history import all_entries
        today = date.today()
        out = []
        for e in reversed(all_entries()):
            dt = local_dt(e["ts"])
            if dt and dt.date() == today:
                out.append(e["text"])
        return out

    def _on_copy_today(self) -> None:
        texts = self._today_texts()
        if not texts:
            return
        try:
            from src import clipboard as clipboard_io
            clipboard_io.copy("\n\n".join(texts))
        except Exception as e:
            log.warning("Clipboard copy failed: %s", e)

    def _on_export(self) -> None:
        from PySide6.QtWidgets import QFileDialog
        from src.history import all_entries
        path, _ = QFileDialog.getSaveFileName(
            self, "Export dictations", f"waveform-dictations-{date.today()}.txt",
            "Text files (*.txt)")
        if not path:
            return
        lines = []
        for e in reversed(all_entries()):
            dt = local_dt(e["ts"])
            stamp = dt.strftime("%Y-%m-%d %H:%M") if dt else ""
            lines.append(f"[{stamp}]{' ' + e['app'] if e.get('app') else ''}\n{e['text']}\n")
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines))
        except OSError as e:
            log.warning("Export failed: %s", e)

    def _on_clear(self) -> None:
        box = QMessageBox(self)
        box.setWindowTitle("Delete all")
        box.setText("Delete all saved dictations? This can't be undone.")
        box.setStandardButtons(QMessageBox.StandardButton.Yes
                               | QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if box.exec() != QMessageBox.StandardButton.Yes:
            return
        from src.history import clear
        clear()
        self.refresh()
