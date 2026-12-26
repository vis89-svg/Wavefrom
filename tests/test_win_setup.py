"""Tests for the Windows installer window (src/win_setup.py)."""
import os
import threading
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import QApplication

from src import win_setup
from src.win_setup import InstallerWindow

_app = QApplication.instance() or QApplication([])
EXE = Path("C:/Users/you/AppData/Local/Programs/Waveform/Waveform.exe")
win_setup.CHECK_MS = 50          # keep the system-check pause short in tests


def _wait_for(cond, timeout=6.0):
    end = time.time() + timeout
    while time.time() < end:
        _app.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return False


def _past_welcome(w):
    """Wait for Voice → Words and the system check, then press the arrow."""
    assert _wait_for(lambda: w._next_on)
    w._next.click()


def test_starts_on_welcome_with_no_arrow():
    w = InstallerWindow(lambda say: EXE, lambda e: None)
    assert w._stack.currentWidget() is w._p_welcome
    assert not w._next_on
    assert w.windowTitle() == "Set up Waveform"
    assert w.width() >= 820 and w.height() >= 540


def test_install_then_open_with_after_install():
    launched = []

    def install(say):
        say(0.5, "Copying files")
        say(1.0, "Installed")
        return EXE
    w = InstallerWindow(install, launched.append)
    _past_welcome(w)
    assert w._stack.currentWidget() is w._p_install
    assert _wait_for(lambda: w._next_on)      # arrow after the bar fills
    assert w._bar._fill.width() == 240
    w._next.click()
    assert launched == [EXE]


def test_no_space_shows_message_and_try_again():
    room = {"ok": False}
    w = InstallerWindow(lambda say: EXE, lambda e: None, space_ok=lambda: room["ok"])
    assert _wait_for(lambda: w._chk_retry.isVisibleTo(w))
    assert "Not enough space" in w._chk_text.text()
    assert not w._next_on
    room["ok"] = True
    w._chk_retry.click()
    assert _wait_for(lambda: w._next_on)


def test_progress_and_close_blocked_while_installing():
    gate = threading.Event()

    def install(say):
        say(0.4, "Copying files")
        gate.wait(3)
        return EXE
    w = InstallerWindow(install, lambda e: None)
    _past_welcome(w)
    assert _wait_for(lambda: w._bar._fill.width() == 96)
    assert not w._next_on
    ev = QCloseEvent()
    w.closeEvent(ev)
    assert not ev.isAccepted()                # no half-copied install
    gate.set()
    assert _wait_for(lambda: w._next_on)


def test_failure_shows_error_and_try_again_works():
    attempts = []

    def install(say):
        attempts.append(1)
        if len(attempts) == 1:
            raise PermissionError("Could not replace Waveform.exe")
        return EXE
    w = InstallerWindow(install, lambda e: None)
    _past_welcome(w)
    assert _wait_for(lambda: w._retry.isVisibleTo(w))
    assert "Could not replace" in w._err.text()
    assert not w._next_on
    w._retry.click()
    assert _wait_for(lambda: w._next_on)
    assert not w._err.isVisibleTo(w)
    assert len(attempts) == 2


def test_double_start_installs_once():
    calls = []
    gate = threading.Event()

    def install(say):
        calls.append(1)
        gate.wait(3)
        return EXE
    w = InstallerWindow(install, lambda e: None)
    w._start()
    w._start()
    gate.set()
    assert _wait_for(lambda: w._next_on)
    assert len(calls) == 1
