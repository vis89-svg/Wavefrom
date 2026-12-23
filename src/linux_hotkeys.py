"""keyboard-compatible global hotkey layer for Linux, built on python-xlib.

The Windows build uses the `keyboard` package (a low-level Win32 hook). On
Linux that package needs root and /dev/input access, so this module provides
the small subset of its API the app uses — hook(), unhook(), add_hotkey(),
remove_hotkey() — by polling the X server's keymap with XQueryKeymap. It
works without root on X11 (and on Ubuntu's "Ubuntu on Xorg" session), and
emits the same event objects (name/event_type) HotkeyController expects.

Limit: XQueryKeymap only sees the X11 keyboard state, so in a Wayland session
global hotkeys work while XWayland/X11 windows are focused; for system-wide
hotkey capture on Wayland use the "Ubuntu on Xorg" session (or a compositor
with a GlobalShortcuts portal).
"""
from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace

from src import linux_x11

log = logging.getLogger(__name__)

POLL_SECS = 0.03

# X11 keysyms (stable numeric values) -> app hotkey token names.
_MOD_KEYSYMS = {
    0xFFE1: "shift", 0xFFE2: "shift",
    0xFFE3: "ctrl", 0xFFE4: "ctrl",
    0xFFE7: "alt", 0xFFE8: "alt", 0xFFE9: "alt", 0xFFEA: "alt",
    0xFFEB: "win", 0xFFEC: "win",
}
_NAMED_KEYSYMS = {
    0x20: "space", 0xFF0D: "enter", 0xFF08: "backspace", 0xFF09: "tab",
    0xFF1B: "escape", 0xFFFF: "delete", 0xFF63: "insert",
    0xFF50: "home", 0xFF57: "end", 0xFF55: "page_up", 0xFF56: "page_down",
    0xFF51: "left", 0xFF52: "up", 0xFF53: "right", 0xFF54: "down",
}
for _i in range(1, 13):
    _NAMED_KEYSYMS[0xFFBE + _i - 1] = f"f{_i}"

_MOD_TOKENS = {"ctrl", "alt", "shift", "win"}


class _State:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.hooks: list = []
        self.hotkeys: dict[int, tuple[set[str], str, object]] = {}
        self.active_hotkeys: set[int] = set()
        self.next_handle = 1
        self.pressed_names: set[str] = set()
        self.thread: threading.Thread | None = None
        self.stop_event: threading.Event | None = None
        self.warned = False


_state = _State()


def _keysym_to_name(d, keysym: int) -> str:
    if not keysym:
        return ""
    if keysym in _MOD_KEYSYMS:
        return _MOD_KEYSYMS[keysym]
    if keysym in _NAMED_KEYSYMS:
        return _NAMED_KEYSYMS[keysym]
    try:
        from Xlib import XK
        s = XK.keysym_to_string(keysym)
    except Exception:
        s = None
    if not s:
        return ""
    if isinstance(s, bytes):
        s = s.decode("utf-8", "replace")
    s = s.strip()
    if not s:
        return ""
    if len(s) == 1:
        return s.lower()
    return s.lower().replace(" ", "_")


def _query_pressed_names(d, kc_cache: dict[int, str]) -> set[str]:
    keymap = d.query_keymap()
    if isinstance(keymap, str):
        keymap = keymap.encode("latin-1", "ignore")
    bits = bytes(keymap)
    info = d.display.info
    min_kc = int(info.min_keycode)
    max_kc = min(int(info.max_keycode), 255)
    names: set[str] = set()
    for kc in range(min_kc, max_kc + 1):
        byte = kc // 8
        if byte >= len(bits) or not (bits[byte] & (1 << (kc % 8))):
            continue
        if kc not in kc_cache:
            try:
                keysym = d.keycode_to_keysym(kc, 0)
            except Exception:
                keysym = 0
            kc_cache[kc] = _keysym_to_name(d, keysym)
        name = kc_cache[kc]
        if name:
            names.add(name)
    return names


def _parse_hotkey(hotkey: str) -> tuple[set[str], str]:
    parts = [p.strip().lower() for p in (hotkey or "").split("+") if p.strip()]
    mods = {p for p in parts if p in _MOD_TOKENS}
    key = parts[-1] if parts else ""
    return mods, key


def _dispatch(event) -> None:
    with _state.lock:
        hooks = list(_state.hooks)
    for callback in hooks:
        try:
            callback(event)
        except Exception as e:
            log.warning("Hotkey callback error: %s", e)


def _update_hotkeys(pressed: set[str]) -> None:
    with _state.lock:
        hotkeys = dict(_state.hotkeys)
    for handle, (mods, key, callback) in hotkeys.items():
        active = mods.issubset(pressed) and (key in mods or key in pressed)
        with _state.lock:
            was_active = handle in _state.active_hotkeys
            if active and not was_active:
                _state.active_hotkeys.add(handle)
            elif not active and was_active:
                _state.active_hotkeys.discard(handle)
        if active and not was_active:
            try:
                callback()
            except Exception as e:
                log.warning("Hotkey callback error: %s", e)


def _poll_loop(stop_event: threading.Event) -> None:
    try:
        from Xlib import display as _display
        d = _display.Display()
    except Exception as e:
        if not _state.warned:
            _state.warned = True
            log.warning("Global hotkeys unavailable: could not open X display "
                        "(%s). On Ubuntu, log in with 'Ubuntu on Xorg' for "
                        "system-wide hotkeys.", e)
        with _state.lock:
            _state.thread = None
        return
    kc_cache: dict[int, str] = {}
    prev: set[str] = set()
    try:
        while not stop_event.is_set():
            with _state.lock:
                if not _state.hooks and not _state.hotkeys:
                    break
            try:
                current = _query_pressed_names(d, kc_cache)
            except Exception as e:
                log.debug("X11 keymap poll failed: %s", e)
                linux_x11.reset_display()
                break
            with _state.lock:
                _state.pressed_names = set(current)
            removed = prev - current
            added = current - prev
            for name in sorted(removed):
                _dispatch(SimpleNamespace(name=name, event_type="up"))
            for name in sorted(added):
                _dispatch(SimpleNamespace(name=name, event_type="down"))
            if removed or added:
                _update_hotkeys(current)
            prev = current
            time.sleep(POLL_SECS)
    finally:
        with _state.lock:
            if _state.thread is threading.current_thread():
                _state.pressed_names = set()
                _state.active_hotkeys.clear()
                _state.thread = None


def _ensure_started_locked() -> None:
    old_stop = _state.stop_event
    if (_state.thread is not None and _state.thread.is_alive()
            and not (old_stop is not None and old_stop.is_set())):
        return
    if not linux_x11.x11_available():
        if not _state.warned:
            _state.warned = True
            log.warning("Global hotkeys unavailable: no DISPLAY (X11) session "
                        "detected. On Ubuntu use 'Ubuntu on Xorg' for "
                        "system-wide hotkeys.")
        return
    # If a previous poller was told to stop but has not exited yet, start a
    # fresh thread with its own stop event; the old thread's finally only
    # clears shared state when it is still the current thread.
    stop_event = threading.Event()
    _state.stop_event = stop_event
    thread = threading.Thread(target=_poll_loop, args=(stop_event,),
                              daemon=True, name="linux-hotkeys")
    _state.thread = thread
    thread.start()


def _stop_if_idle_locked() -> None:
    if not _state.hooks and not _state.hotkeys and _state.stop_event is not None:
        _state.stop_event.set()


def hook(callback, suppress: bool = True):
    """Register a global key callback; returns a handle for unhook()."""
    with _state.lock:
        _state.hooks.append(callback)
        _ensure_started_locked()
    return callback


def unhook(handle) -> None:
    with _state.lock:
        try:
            _state.hooks.remove(handle)
        except ValueError:
            pass
        _stop_if_idle_locked()


def add_hotkey(hotkey: str, callback, suppress: bool = True):
    """Trigger `callback` when `hotkey` (e.g. 'ctrl+alt+d') is pressed."""
    mods, key = _parse_hotkey(hotkey)
    with _state.lock:
        handle = _state.next_handle
        _state.next_handle += 1
        _state.hotkeys[handle] = (mods, key, callback)
        _ensure_started_locked()
    return handle


def remove_hotkey(handle) -> None:
    with _state.lock:
        _state.hotkeys.pop(handle, None)
        _state.active_hotkeys.discard(handle)
        _stop_if_idle_locked()


def physically_down(tokens) -> bool:
    """True if any named token ('ctrl', 'alt', 'shift', 'win') is held."""
    with _state.lock:
        return any(t in _state.pressed_names for t in tokens)


def stop_all() -> None:
    with _state.lock:
        _state.hooks.clear()
        _state.hotkeys.clear()
        _state.active_hotkeys.clear()
        _stop_if_idle_locked()
