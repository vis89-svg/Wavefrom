"""First-run name screen (PySide6).

Asked once, the first time Waveform opens: "What should we call you?".
There is no password and no account -- everything stays on this computer.
After that the app opens straight away.
"""
from __future__ import annotations

import logging
import sys

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from src.auth import clean_name
from src.ui import theme as T
from src.version import APP_NAME

log = logging.getLogger(__name__)

_WINDOW_STYLE = """
QMainWindow, QWidget#nameScreen { background-color: #000000; }
QLabel#title { color: #f2f2f2; font: 500 24px 'Inter'; }
QLabel#sub { color: #8a8a8a; font: 13px 'Inter'; }
QLineEdit {
    background: #0d0d0d; color: #f2f2f2; border: 1px solid #262626;
    border-radius: 10px; padding: 11px 14px; font: 14px 'Inter';
    selection-background-color: #3a3a3a;
}
QLineEdit:focus { border: 1px solid #9a9a9a; }
QPushButton {
    background: #f2f2f2; color: #000000; border: none; border-radius: 10px;
    padding: 11px 24px; font: 500 13px 'Inter';
}
QPushButton:hover { background: #ffffff; }
QPushButton:disabled { background: #1c1c1c; color: #5e5e5e; }
"""


class NameWindow(QMainWindow):
    """Asks for the user's name once. No password."""

    def __init__(self) -> None:
        super().__init__()
        self._name = ""
        self.setWindowTitle(APP_NAME)
        self.setFixedSize(420, 330)
        self.setWindowIcon(T.app_icon())
        self.setStyleSheet(_WINDOW_STYLE)

        central = QWidget()
        central.setObjectName("nameScreen")
        self.setCentralWidget(central)
        lay = QVBoxLayout(central)
        lay.setContentsMargins(44, 40, 44, 36)
        lay.setSpacing(0)
        lay.addStretch()

        title = QLabel("What should we call you?")
        title.setObjectName("title")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(title)
        lay.addSpacing(8)
        sub = QLabel("Your name stays on this computer.")
        sub.setObjectName("sub")
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(sub)
        lay.addSpacing(28)

        self._edit = QLineEdit()
        self._edit.setPlaceholderText("Your name")
        self._edit.setMaxLength(40)
        self._edit.textChanged.connect(self._on_text)
        self._edit.returnPressed.connect(self._on_submit)
        lay.addWidget(self._edit)
        lay.addSpacing(14)

        self._btn = QPushButton("Continue")
        self._btn.setEnabled(False)
        self._btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn.clicked.connect(self._on_submit)
        lay.addWidget(self._btn)
        lay.addStretch()

    def _on_text(self, text: str) -> None:
        self._btn.setEnabled(bool(clean_name(text)))

    def _on_submit(self) -> None:
        name = clean_name(self._edit.text())
        if not name:
            return
        self._name = name
        self.close()

    @property
    def name(self) -> str:
        return self._name


def ask_name() -> str:
    """Show the name screen; return the name, or "" if the window was closed."""
    app = QApplication.instance() or QApplication(sys.argv)
    win = NameWindow()
    win.show()
    app.exec()
    return win.name
