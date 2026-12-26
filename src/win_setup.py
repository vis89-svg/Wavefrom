"""Waveform_Installer.exe: the Windows installer window.

Built as its own one-file program (installer.spec) that carries the app
folder inside. It looks and moves exactly like the Ubuntu setup
(src/ui/setup_window.py), with the same black window, footer and arrow:

1. Welcome: the moving waveform, "Welcome to Waveform", "Voice → Words",
   then "Checking system compatibility" (free disk space). The arrow fades
   in when it passes; otherwise "Not enough space. 1.5 GB needed." and
   Try again.
2. Installing: only the moving waveform and the progress bar. The arrow
   fades in when the files are copied. A failure shows the error in red
   under the bar, with Try again.

The arrow then opens Waveform, which carries on with the same setup at
"Configuring the speech model" (it is started with --after-install).
"""
from __future__ import annotations

import logging
import sys
import threading
from pathlib import Path
from typing import Callable

from PySide6.QtCore import (QEasingCurve, QObject, QPropertyAnimation, Qt,
                            QTimer, Signal)
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (QApplication, QDialog, QGraphicsOpacityEffect,
                               QHBoxLayout, QLabel, QPushButton,
                               QStackedWidget, QVBoxLayout, QWidget)

from src import win_install
from src.ui import theme as T
from src.ui.setup_window import (_STYLE, NEEDED_BYTES, _Bar, _label,
                                 _NavButton, _Spinner, _Tagline, _Wave,
                                 free_space_ok)
from src.version import APP_NAME

log = logging.getLogger(__name__)

Installer = Callable[[Callable[[float, str], None]], Path]
AFTER_INSTALL = "--after-install"
CHECK_MS = 1400          # same pause as the Ubuntu system check
_GREY_TEXT = f"color: #6a6a6a; font: 12px '{T.SANS}';"


def payload_dir() -> Path:
    """The app folder carried inside the installer."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / "app"


class _Bridge(QObject):
    progress = Signal(float, str)
    done = Signal(str)          # installed exe path
    failed = Signal(str)        # error text


class InstallerWindow(QDialog):
    def __init__(self, install: Installer, launch: Callable[[Path], None],
                 space_ok: Callable[[], bool] = lambda: True,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._install = install
        self._launch = launch
        self._space_ok = space_ok
        self._exe: Path | None = None
        self._busy = False
        self._next_on = False
        self._bridge = _Bridge()
        self._bridge.progress.connect(self._on_progress)
        self._bridge.done.connect(self._on_done)
        self._bridge.failed.connect(self._on_failed)

        # Same window as the Ubuntu setup, so the app's setup that follows
        # opens in the same place at the same size.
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
        self._p_welcome = self._build_welcome()
        self._p_install = self._build_install()

        # footer: brand left, arrow right (no back arrow), as on Ubuntu
        foot = QWidget()
        fl = QHBoxLayout(foot)
        fl.setContentsMargins(34, 0, 34, 22)
        brand = QWidget()
        bl = QHBoxLayout(brand)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(8)
        mark = QLabel()
        mark.setPixmap(T.logo_pixmap(18, T.TEXT_FAINT))
        bl.addWidget(mark)
        brand_txt = QLabel(f"{APP_NAME} for Windows")
        brand_txt.setObjectName("brand")
        bl.addWidget(brand_txt)
        fl.addWidget(brand)
        fl.addStretch()
        self._next = _NavButton(True)
        self._next.clicked.connect(self._on_next)
        self._next_fx = QGraphicsOpacityEffect(self._next)
        self._next.setGraphicsEffect(self._next_fx)
        self._next_anim = QPropertyAnimation(self._next_fx, b"opacity", self)
        self._next_anim.setDuration(350)
        self._next_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        fl.addWidget(self._next)
        outer.addWidget(foot)

        self._set_next(False)
        self._stack.setCurrentWidget(self._p_welcome)
        self._chk_fx.setOpacity(0)
        self._tag.play()

    # ── layout helpers ──────────────────────────────────────────────────────
    def _page(self, *widgets) -> QWidget:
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
        self._stack.addWidget(page)
        return page

    def _ghost(self, text: str, slot) -> QPushButton:
        b = QPushButton(text)
        b.setObjectName("ghost")
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.clicked.connect(slot)
        return b

    def _fade_out(self, fx: QGraphicsOpacityEffect) -> None:
        anim = QPropertyAnimation(fx, b"opacity", self)
        anim.setDuration(300)
        anim.setStartValue(1.0)
        anim.setEndValue(0.0)
        anim.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)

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

    # ── 1. welcome ──────────────────────────────────────────────────────────
    def _build_welcome(self) -> QWidget:
        title = _label(f"Welcome to {APP_NAME}", "h")
        self._tag = _Tagline()
        self._tag.finished.connect(self._start_check)
        self._chk = QWidget()
        self._chk.setFixedSize(360, 24)
        cl = QHBoxLayout(self._chk)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(8)
        cl.addStretch()
        self._chk_spin = _Spinner()
        cl.addWidget(self._chk_spin)
        self._chk_text = QLabel("Checking system compatibility")
        self._chk_text.setStyleSheet(_GREY_TEXT)
        cl.addWidget(self._chk_text)
        self._chk_retry = self._ghost("Try again", self._start_check)
        self._chk_retry.hide()
        cl.addWidget(self._chk_retry)
        cl.addStretch()
        self._chk_fx = QGraphicsOpacityEffect(self._chk)
        self._chk.setGraphicsEffect(self._chk_fx)
        return self._page(_Wave(200, 70), 18, title, 8, self._tag, 26, self._chk)

    def _start_check(self) -> None:
        self._chk_fx.setOpacity(1)
        self._chk_spin.show()
        self._chk_retry.hide()
        self._chk_text.setStyleSheet(_GREY_TEXT)
        self._chk_text.setText("Checking system compatibility")
        self._set_next(False)
        QTimer.singleShot(CHECK_MS, self._finish_check)

    def _finish_check(self) -> None:
        if self._stack.currentWidget() is not self._p_welcome:
            return
        try:
            ok = self._space_ok()
        except Exception:
            ok = True         # can't tell: don't block the user
        if ok:
            self._fade_out(self._chk_fx)
            QTimer.singleShot(350, lambda: self._set_next(True, animate=True))
        else:
            self._chk_spin.hide()
            self._chk_text.setStyleSheet(f"color: {T.DANGER}; font: 12px '{T.SANS}';")
            self._chk_text.setText("Not enough space. 1.5 GB needed.")
            self._chk_retry.show()

    # ── 2. installing ───────────────────────────────────────────────────────
    def _build_install(self) -> QWidget:
        self._wave = _Wave(200, 70)
        self._bar = _Bar()
        # Only shown when the install fails.
        self._err = _label("", "error")
        self._err.hide()
        self._retry = self._ghost("Try again", self._start)
        self._retry.hide()
        return self._page(self._wave, 30, self._bar, 14, self._err, 10, self._retry)

    def _on_next(self) -> None:
        if not self._next_on:
            return
        if self._stack.currentWidget() is self._p_welcome:
            self._start()
        elif self._exe is not None:
            self._open_app()

    def _start(self) -> None:
        if self._busy:
            return
        self._busy = True
        self._set_next(False)
        self._bar.set(0)
        self._err.hide()
        self._retry.hide()
        self._stack.setCurrentWidget(self._p_install)

        def work() -> None:
            try:
                exe = self._install(lambda f, t: self._bridge.progress.emit(f, t))
                self._bridge.done.emit(str(exe))
            except Exception as e:
                log.exception("Install failed")
                self._bridge.failed.emit(str(e) or e.__class__.__name__)

        threading.Thread(target=work, daemon=True, name="install").start()

    def _on_progress(self, frac: float, _text: str) -> None:
        self._bar.set(frac)

    def _on_done(self, exe: str) -> None:
        self._busy = False
        self._exe = Path(exe)
        self._bar.set(1)
        QTimer.singleShot(300, lambda: self._set_next(True, animate=True))

    def _on_failed(self, error: str) -> None:
        self._busy = False
        self._err.setText(f"Couldn't install. {error}\nClose {APP_NAME} if it is open, "
                          "then try again.")
        self._err.show()
        self._retry.show()

    def _open_app(self) -> None:
        if self._exe is not None:
            try:
                self._launch(self._exe)
            except Exception as e:
                log.warning("Could not open Waveform: %s", e)
        self.accept()

    def closeEvent(self, e) -> None:  # noqa: N802
        if self._busy:          # never leave a half-copied install behind
            e.ignore()
            return
        super().closeEvent(e)


def self_test() -> int:
    """`Waveform_Installer.exe --self-test`: exit 0 when the app folder and
    the fonts are inside the installer (used by the GitHub build)."""
    ok = (payload_dir() / win_install.EXE_NAME).is_file()
    ok = ok and (payload_dir() / win_install.INTERNAL).is_dir()
    ok = ok and T._asset_path("fonts/Inter-Regular.ttf").is_file()
    return 0 if ok else 1


def main() -> int:
    if "--self-test" in sys.argv:
        win_install.close_splash()
        return self_test()
    app = QApplication.instance() or QApplication(sys.argv)
    T.load_fonts()
    app.setWindowIcon(T.app_icon())
    places = win_install.default_places()
    # Room for the app files plus the speech model it downloads next.
    needed = NEEDED_BYTES + win_install.folder_size(payload_dir())
    win = InstallerWindow(
        install=lambda say: win_install.install_app(payload_dir(), places, say),
        launch=lambda exe: win_install.launch(exe, AFTER_INSTALL),
        space_ok=lambda: free_space_ok(places.install_dir, needed))
    win.show()
    QTimer.singleShot(0, win_install.close_splash)
    win.exec()
    return 0


if __name__ == "__main__":
    sys.exit(main())
