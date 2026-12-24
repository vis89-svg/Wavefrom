"""Text injection for Linux desktops (uinput, with ydotool/XTEST fallbacks).

Public API mirrors src/inject_win.py so the rest of the app does not need to
know which platform it runs on:
  * inject_text / paste_text / delete_chars / replace_text_at_caret
  * foreground window title/app/handle, capture_typing_context
  * modifiers_down / wait_for_modifiers_up
  * TextInjector (timeout-bounded facade used by DictationEngine)
  * copy_to_clipboard / stream_waits helpers

Backends, in order of preference:
  1. uinput (src/linux_input.py): a virtual keyboard below the display
     server, so it types into every app on Wayland and X11 — the Linux
     equivalent of Windows SendInput. Needs the user in the `input` group.
  2. ydotool (Wayland, if its daemon is running).
  3. XTEST via python-xlib (X11 and XWayland windows only).
"""
from __future__ import annotations

import concurrent.futures
import logging
import os
import shutil
import subprocess
import threading
import time

from src import clipboard as _clipboard
from src import linux_input, linux_x11
from src.platform_utils import app_display_name, is_wayland

log = logging.getLogger(__name__)

CHAR_DELAY_SECS = 0.015
BACKSPACE_DELAY_SECS = 0.003
POST_DELETE_SETTLE_SECS = 0.15
PASTE_SETTLE_SECS = 0.35
RELEASE_POLL_SECS = 0.05
RELEASE_TIMEOUT_SECS = 2.0

DRAIN_SECS_PER_DELETED_CHAR = 0.001
MAX_DRAIN_SECS = 3.0
RESTORE_SECS_PER_CHAR = 0.0006
MAX_RESTORE_SECS = 3.0

REPLACE_OK = "ok"
REPLACE_NO_FOCUS = "no_focus"
REPLACE_PASTE_FAILED = "paste_failed"

_target_hwnd: int = 0
_x11_lock = threading.Lock()
_ydotool_broken = False

# ydotool uses Linux evdev key codes.
_YDOTOOL_KEYS = {
    "enter": "28:1 28:0",
    "backspace": "14:1 14:0",
    "ctrl_v": ["29:1", "47:1", "47:0", "29:0"],
}


# ------------------------------------------------------------------ backend
def _uinput():
    """Shared uinput virtual keyboard, or None when unavailable."""
    return linux_input.virtual_keyboard()


def _uinput_type(text: str) -> bool:
    """Type via uinput when every char exists on the (US) layout."""
    vk = _uinput()
    if vk is None or not linux_input.layout_is_us():
        return False
    try:
        return vk.type_text(text, CHAR_DELAY_SECS)
    except OSError as e:
        log.warning("uinput typing failed: %s", e)
        return False


def _uinput_backspace(n: int) -> bool:
    vk = _uinput()
    if vk is None:
        return False
    try:
        for _ in range(n):
            vk.tap(linux_input.KEY_BACKSPACE)
            time.sleep(BACKSPACE_DELAY_SECS)
        return True
    except OSError as e:
        log.warning("uinput backspace failed: %s", e)
        return False


def _uinput_paste_key() -> bool:
    """Shift+Insert: pastes in GTK, Qt, Chromium/Electron, Firefox, VS Code
    *and* terminals (where Ctrl+V does not paste)."""
    vk = _uinput()
    if vk is None:
        return False
    try:
        vk.tap(linux_input.KEY_INSERT, (linux_input.KEY_LEFTSHIFT,),
               hold_secs=0.02)
        return True
    except OSError as e:
        log.warning("uinput paste key failed: %s", e)
        return False


def _focus_checks_possible() -> bool:
    """X11 can tell which window has focus; a Wayland session cannot (the
    XWayland root only knows about X11 windows, so its 'active window' is
    stale whenever a native Wayland app is focused)."""
    return linux_x11.x11_available() and not is_wayland()


def _prefer_ydotool() -> bool:
    return (is_wayland() and not _ydotool_broken
            and shutil.which("ydotool") is not None)


def _ydotool(args: list[str], timeout: float = 10.0) -> None:
    res = subprocess.run(
        ["ydotool", *args], capture_output=True, text=True,
        timeout=timeout, check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"ydotool {' '.join(args[:1])} exited {res.returncode}: "
            f"{(res.stderr or '').strip()}")


def _ydotool_type(text: str) -> None:
    delay_ms = max(1, int(CHAR_DELAY_SECS * 1000))
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    for i, line in enumerate(lines):
        if line:
            _ydotool(["type", "--key-delay", str(delay_ms), "--", line],
                     timeout=max(10.0, len(line) * 0.05))
        if i < len(lines) - 1:
            _ydotool(["key", *(_YDOTOOL_KEYS["enter"].split())])


def _ydotool_backspace(n: int) -> None:
    keys = _YDOTOOL_KEYS["backspace"].split()
    remaining = n
    while remaining > 0:
        chunk = min(remaining, 50)
        _ydotool(["key", *(keys * chunk)], timeout=max(10.0, n * 0.02))
        remaining -= chunk
        if remaining:
            time.sleep(BACKSPACE_DELAY_SECS * 4)


def _ydotool_ctrl_v() -> None:
    _ydotool(["key", *_YDOTOOL_KEYS["ctrl_v"]])


# --------------------------------------------------------------- X11 typing
def _x11_available_libs():
    """Import python-xlib lazily so a missing package never breaks import."""
    if not linux_x11.x11_available():
        return None
    try:
        from Xlib import X, XK
        from Xlib.ext import xtest
    except Exception as e:
        log.warning("python-xlib is not available (%s); install it with "
                    "'pip install python-xlib' for X11 typing", e)
        return None
    try:
        d = linux_x11.display()
    except Exception as e:
        log.warning("Could not open X display (%s)", e)
        return None
    return d, X, XK, xtest


def _keymap_width(d) -> int:
    try:
        info = d.display.info
        mapping = d.get_keyboard_mapping(info.min_keycode, 1)
        if mapping and isinstance(mapping[0], (list, tuple)):
            return max(1, len(mapping[0]))
    except Exception:
        pass
    return 8


def _find_spare_keycode(d) -> int | None:
    """Find an unused keycode we can temporarily bind Unicode keysyms to."""
    try:
        info = d.display.info
        min_kc, max_kc = int(info.min_keycode), int(info.max_keycode)
        mapping = d.get_keyboard_mapping(min_kc, max_kc - min_kc + 1)
        rows = mapping if isinstance(mapping, list) else []
        for offset in range(len(rows) - 1, 7, -1):
            row = rows[offset]
            if all(k == 0 for k in row):
                return min_kc + offset
    except Exception as e:
        log.debug("spare keycode scan failed: %s", e)
    # Conventional spare/X11 keycodes near the top of the range.
    for kc in (255, 254, 253):
        try:
            if all(k == 0 for k in d.get_keyboard_mapping(kc, 1)[0]):
                return kc
        except Exception:
            continue
    return None


def _char_keysym(ch: str) -> int:
    cp = ord(ch)
    if cp <= 0x7E or 0xA0 <= cp <= 0xFF:
        return cp
    return 0x01000000 | cp


def _tap_keycode(d, X, xtest, kc: int, shift: bool = False) -> None:
    shift_kc = 0
    if shift:
        shift_kc = d.keysym_to_keycode(0xFFE1)  # Shift_L
    if shift and shift_kc:
        xtest.fake_input(d, X.KeyPress, shift_kc)
    xtest.fake_input(d, X.KeyPress, kc)
    xtest.fake_input(d, X.KeyRelease, kc)
    if shift and shift_kc:
        xtest.fake_input(d, X.KeyRelease, shift_kc)
    d.sync()


_SPARE_KEY_SETTLE_SECS = 0.03


def _x11_tap_keysym(d, X, XK, xtest, keysym: int,
                    spare: int | None, width: int) -> bool:
    kc = d.keysym_to_keycode(keysym)
    if kc:
        level0 = d.keycode_to_keysym(kc, 0)
        if level0 == keysym:
            _tap_keycode(d, X, xtest, kc)
            return True
        level1 = d.keycode_to_keysym(kc, 1)
        if level1 == keysym:
            _tap_keycode(d, X, xtest, kc, shift=True)
            return True
    if spare is None:
        log.warning("No spare X11 keycode for character keysym 0x%x", keysym)
        return False
    try:
        d.change_keyboard_mapping(spare, [[keysym] * width])
        d.sync()
        xtest.fake_input(d, X.KeyPress, spare)
        xtest.fake_input(d, X.KeyRelease, spare)
        d.sync()
        # Keep the spare keycode bound briefly so the focused app can
        # translate the event even if its event loop is momentarily busy.
        time.sleep(_SPARE_KEY_SETTLE_SECS)
        d.change_keyboard_mapping(spare, [[0] * width])
        d.sync()
        return True
    except Exception as e:
        log.debug("Keysym remap for 0x%x failed: %s", keysym, e)
        try:
            d.change_keyboard_mapping(spare, [[0] * width])
            d.sync()
        except Exception:
            pass
        return False


def _x11_type_text(text: str) -> bool:
    libs = _x11_available_libs()
    if libs is None:
        return False
    d, X, XK, xtest = libs
    with _x11_lock:
        spare = _find_spare_keycode(d)
        width = _keymap_width(d)
        for ch in text:
            if ch == "\r":
                continue
            if ch == "\n":
                keysym = 0xFF0D  # Return
            elif ch == "\t":
                keysym = 0xFF09  # Tab
            else:
                keysym = _char_keysym(ch)
            _x11_tap_keysym(d, X, XK, xtest, keysym, spare, width)
            time.sleep(CHAR_DELAY_SECS)
    return True


def _x11_key_sequence(keysyms: list[int], delay: float = 0.0) -> bool:
    """Press/release a sequence of keysyms in one lock (used for Ctrl+V)."""
    libs = _x11_available_libs()
    if libs is None:
        return False
    d, X, XK, xtest = libs
    with _x11_lock:
        keycodes = []
        for keysym in keysyms:
            kc = d.keysym_to_keycode(keysym)
            if not kc:
                return False
            keycodes.append(kc)
        # Modifiers (first half) down, key down/up, modifiers up.
        for kc in keycodes:
            xtest.fake_input(d, X.KeyPress, kc)
        for kc in reversed(keycodes):
            xtest.fake_input(d, X.KeyRelease, kc)
        d.sync()
        if delay:
            time.sleep(delay)
    return True


def _x11_backspace(n: int) -> bool:
    libs = _x11_available_libs()
    if libs is None:
        return False
    d, X, XK, xtest = libs
    with _x11_lock:
        kc = d.keysym_to_keycode(0xFF08)  # BackSpace
        if not kc:
            return False
        for _ in range(n):
            xtest.fake_input(d, X.KeyPress, kc)
            xtest.fake_input(d, X.KeyRelease, kc)
            d.sync()
            time.sleep(BACKSPACE_DELAY_SECS)
    return True


def _x11_ctrl_v() -> bool:
    ctrl = 0xFFE3  # Control_L
    v_keysym = ord("v")
    libs = _x11_available_libs()
    if libs is None:
        return False
    d, X, XK, xtest = libs
    with _x11_lock:
        ctrl_kc = d.keysym_to_keycode(ctrl)
        v_kc = d.keysym_to_keycode(v_keysym)
        if not ctrl_kc or not v_kc:
            return False
        xtest.fake_input(d, X.KeyPress, ctrl_kc)
        xtest.fake_input(d, X.KeyPress, v_kc)
        xtest.fake_input(d, X.KeyRelease, v_kc)
        xtest.fake_input(d, X.KeyRelease, ctrl_kc)
        d.sync()
    return True


# ----------------------------------------------------------- public helpers
def modifiers_down() -> bool:
    """True if any Ctrl/Alt/Shift/Win key is physically held right now."""
    held = linux_input.modifiers_down()
    if held is not None:
        return held
    return linux_x11.modifiers_down()


def wait_for_modifiers_up(timeout: float = RELEASE_TIMEOUT_SECS) -> bool:
    deadline = time.monotonic() + timeout
    while modifiers_down():
        if time.monotonic() >= deadline:
            log.warning("Modifier keys still held after %.1fs; typing anyway "
                        "(held: %s)", timeout,
                        linux_input.describe_held_modifiers())
            return False
        time.sleep(RELEASE_POLL_SECS)
    return True


def foreground_window_title() -> str:
    return linux_x11.foreground_window_title()


def foreground_app_name() -> str:
    return linux_x11.foreground_app_name()


def foreground_window_handle() -> int:
    return linux_x11.active_window_id()


def foreground_caret() -> tuple[int, int] | None:
    # X11 has no portable caret-position API; window identity is still
    # checked via capture_typing_context() before guarded corrections.
    return None


def capture_typing_context() -> dict:
    return {"hwnd": foreground_window_handle(), "caret": foreground_caret()}


def set_target_hwnd(hwnd: int) -> None:
    global _target_hwnd
    try:
        _target_hwnd = int(hwnd or 0)
    except Exception:
        _target_hwnd = 0


def _restore_foreground() -> bool:
    if not _target_hwnd:
        return True
    try:
        if not _focus_checks_possible():
            return True
        if linux_x11.active_window_id() == _target_hwnd:
            return True
        if linux_x11.activate_and_confirm(_target_hwnd):
            return True
        log.error("Could not switch focus back to the target window "
                  "(hwnd=0x%X); refusing to inject blind.", _target_hwnd)
        return False
    except Exception as e:
        log.debug("_restore_foreground failed: %s", e)
        return False


def inject_text(text: str) -> bool:
    """Type `text` into the currently focused window."""
    if not text:
        return True
    if not _restore_foreground():
        return False
    wait_for_modifiers_up()
    if _type_direct(text):
        return True
    if _uinput() is not None:
        # Characters the layout can't type (emoji, accents, non-US layout):
        # paste them instead, which handles any Unicode.
        return _paste_now(text, swap_waits(0, len(text))[1])
    log.error("Text injection failed: no working uinput, ydotool or X11 "
              "backend (add yourself to the 'input' group: sudo usermod "
              "-aG input $USER, then log out and back in)")
    return False


def _type_direct(text: str) -> bool:
    """Type keystrokes with the best backend; never goes via the clipboard."""
    if _uinput_type(text):
        return True
    if _uinput() is None and _prefer_ydotool():
        try:
            _ydotool_type(text)
            return True
        except Exception as e:
            _mark_ydotool_broken(e)
    if _uinput() is None:
        return _x11_type_text(text)
    return False


def delete_chars(n: int) -> bool:
    """Press Backspace `n` times (deletes characters left of the caret)."""
    if n <= 0:
        return True
    if not _restore_foreground():
        return False
    wait_for_modifiers_up()
    if _uinput_backspace(n):
        if n > 20:
            time.sleep(POST_DELETE_SETTLE_SECS)
        return True
    if _prefer_ydotool():
        try:
            _ydotool_backspace(n)
        except Exception as e:
            _mark_ydotool_broken(e)
        else:
            if n > 20:
                time.sleep(POST_DELETE_SETTLE_SECS)
            return True
    if not _x11_backspace(n):
        return False
    if n > 20:
        time.sleep(POST_DELETE_SETTLE_SECS)
    return True


def swap_waits(n_deleted: int, n_pasted: int) -> tuple[float, float]:
    drain = 0.0
    if n_deleted > 20:
        drain = min(MAX_DRAIN_SECS, POST_DELETE_SETTLE_SECS
                    + n_deleted * DRAIN_SECS_PER_DELETED_CHAR)
    restore = min(MAX_RESTORE_SECS, PASTE_SETTLE_SECS
                  + (n_deleted + n_pasted) * RESTORE_SECS_PER_CHAR)
    return drain, restore


def _mark_ydotool_broken(exc: Exception) -> None:
    global _ydotool_broken
    _ydotool_broken = True
    log.warning("ydotool injection failed (%s); falling back to X11/XTEST "
                "(XWayland apps only)", exc)


def _ctrl_v() -> bool:
    if _uinput_paste_key():
        return True
    if _prefer_ydotool():
        try:
            _ydotool_ctrl_v()
            return True
        except Exception as e:
            _mark_ydotool_broken(e)
    return _x11_ctrl_v()


def _paste_now(text: str, restore_after: float) -> bool:
    previous = _clipboard.paste()
    if not _clipboard.copy(text):
        log.warning("Clipboard copy failed; falling back to slow char-by-char retype")
        return _type_direct(text)
    if _uinput() is not None:
        # Shift+Insert pastes the PRIMARY selection in some terminals/X apps.
        _clipboard.copy_primary(text)
    ok = _ctrl_v()
    if not ok:
        log.warning("Paste key injection failed; falling back to char-by-char retype")
        if previous is not None:
            _clipboard.copy(previous)
        return _type_direct(text)
    time.sleep(restore_after)
    if previous is not None:
        _clipboard.copy(previous)
    return True


def paste_text(text: str) -> bool:
    """Insert `text` at the caret via clipboard paste (Ctrl+V)."""
    if not text:
        return True
    if not _restore_foreground():
        return False
    wait_for_modifiers_up()
    return _paste_now(text, swap_waits(0, len(text))[1])


def replace_text_at_caret(n_delete: int, text: str) -> str:
    if n_delete <= 0 and not text:
        return REPLACE_OK
    if not _restore_foreground():
        return REPLACE_NO_FOCUS
    wait_for_modifiers_up()
    drain, restore = swap_waits(n_delete, len(text))
    if n_delete > 0 and not delete_chars(n_delete):
        return REPLACE_NO_FOCUS
    if drain:
        time.sleep(drain)
    if not text:
        return REPLACE_OK
    if _target_hwnd and _focus_checks_possible():
        active = linux_x11.active_window_id()
        if active and active != _target_hwnd:
            log.error("Focus left the target window mid-swap (hwnd=0x%X); "
                      "not pasting", _target_hwnd)
            return REPLACE_PASTE_FAILED
    if not _paste_now(text, restore):
        return REPLACE_PASTE_FAILED
    return REPLACE_OK


def copy_to_clipboard(text: str) -> bool:
    return _clipboard.copy(text)


def replace_text(old_text: str, new_text: str) -> None:
    from src.merge import diff_plan

    to_delete, to_type = diff_plan(old_text, new_text)
    if to_delete:
        delete_chars(to_delete)
    if to_type:
        inject_text(to_type)


def _run_with_timeout(fn, timeout: float) -> bool:
    """Run `fn` on a worker thread, bounded by `timeout` (same semantics as
    the Windows implementation: False means the operation did not safely
    complete and callers must not continue a delete-then-paste sequence)."""
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = pool.submit(fn)
    try:
        return bool(future.result(timeout=timeout))
    except concurrent.futures.TimeoutError:
        log.error("Injection call did not return within %.1fs; abandoning it",
                  timeout)
        return False
    finally:
        pool.shutdown(wait=False)


class TextInjector:
    """Object-style facade mirroring the Windows TextInjector API."""

    def inject_text(self, text: str) -> bool:
        timeout = max(10.0, len(text) * 0.05)
        return _run_with_timeout(lambda: inject_text(text), timeout)

    def paste_text(self, text: str) -> bool:
        timeout = max(10.0, len(text) * 0.05)
        return _run_with_timeout(lambda: paste_text(text), timeout)

    def delete_chars(self, n: int) -> bool:
        timeout = max(10.0, n * 0.05)
        return _run_with_timeout(lambda: delete_chars(n), timeout)

    def replace(self, n_delete: int, text: str) -> str:
        result: list[str] = []

        def run() -> bool:
            result.append(replace_text_at_caret(n_delete, text))
            return True

        timeout = max(10.0, (n_delete + len(text)) * 0.05 + 8.0)
        if not _run_with_timeout(run, timeout) or not result:
            return REPLACE_PASTE_FAILED
        return result[0]

    def copy_to_clipboard(self, text: str) -> bool:
        return copy_to_clipboard(text)
