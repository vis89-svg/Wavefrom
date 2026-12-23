"""Small X11 helper layer for Linux (python-xlib + libXext via ctypes).

Used by the Linux text injector, the hotkey poller and the Qt overlay for the
handful of desktop tasks that the Win32 code did with user32/kernel32:
reading the focused window, checking physically-held modifier keys, raising
the target window and toggling X11 input shapes for click-through overlays.

Every function is best-effort: if python-xlib or an X display is unavailable
(no DISPLAY, headless test run, pure Wayland session without XWayland) the
helpers return empty/False instead of raising, so importing the app never
fails on a Linux machine.
"""
from __future__ import annotations

import ctypes
import logging
import os
import threading
from pathlib import Path

from src.platform_utils import app_display_name

log = logging.getLogger(__name__)

_local = threading.local()
_lib_lock = threading.Lock()
_x11_lib = None
_xext_lib = None

# Keysyms of modifier keys (X11 keysym values, stable across layouts).
_MODIFIER_KEYSYMS = {
    0xFFE1,  # Shift_L
    0xFFE2,  # Shift_R
    0xFFE3,  # Control_L
    0xFFE4,  # Control_R
    0xFFE7,  # Meta_L
    0xFFE8,  # Meta_R
    0xFFE9,  # Alt_L
    0xFFEA,  # Alt_R
    0xFFEB,  # Super_L
    0xFFEC,  # Super_R
    0xFE03,  # ISO_Level3_Shift (AltGr)
}


def x11_available() -> bool:
    """True when an X display is reachable from this process."""
    return bool(os.environ.get("DISPLAY"))


def display():
    """Thread-local python-xlib Display connection (raises on failure)."""
    d = getattr(_local, "display", None)
    if d is None:
        from Xlib import display as _display
        d = _display.Display()
        _local.display = d
    return d


def reset_display() -> None:
    d = getattr(_local, "display", None)
    _local.display = None
    if d is not None:
        try:
            d.close()
        except Exception:
            pass


def _run(fn, default=None, retry: bool = True):
    """Run fn(display) with automatic reconnect on a stale X connection."""
    if not x11_available():
        return default
    try:
        return fn(display())
    except Exception as e:
        log.debug("X11 call failed: %s", e)
        reset_display()
        if not retry:
            return default
        try:
            return fn(display())
        except Exception as e2:
            log.debug("X11 retry failed: %s", e2)
            reset_display()
            return default


# ---------------------------------------------------------------- window info
def _active_window_id(d) -> int:
    from Xlib import X
    root = d.screen().root
    prop = root.get_full_property(d.intern_atom("_NET_ACTIVE_WINDOW"),
                                  X.AnyPropertyType)
    if prop and len(prop.value):
        try:
            return int(prop.value[0])
        except Exception:
            return 0
    return 0


def active_window_id() -> int:
    return int(_run(_active_window_id, 0) or 0)


def _decode_prop(prop) -> str:
    if not prop:
        return ""
    value = prop.value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", "replace").rstrip("\x00")
    if isinstance(value, str):
        return value.rstrip("\x00")
    try:
        return bytes(value).decode("utf-8", "replace").rstrip("\x00")
    except Exception:
        return str(value)


def _window_title(d, wid: int) -> str:
    from Xlib import X
    win = d.create_resource_object("window", wid)
    prop = win.get_full_property(d.intern_atom("_NET_WM_NAME"),
                                 d.intern_atom("UTF8_STRING"))
    title = _decode_prop(prop)
    if title:
        return title
    try:
        prop = win.get_full_property(d.intern_atom("WM_NAME"),
                                     X.AnyPropertyType)
        title = _decode_prop(prop)
        if title:
            return title
    except Exception:
        pass
    try:
        name = win.get_wm_name()
        if isinstance(name, bytes):
            return name.decode("utf-8", "replace")
        if name:
            return str(name)
    except Exception:
        pass
    return ""


def window_title(wid: int) -> str:
    if not wid:
        return ""
    return str(_run(lambda d: _window_title(d, wid), "") or "")


def _window_pid(d, wid: int) -> int:
    from Xlib import X
    win = d.create_resource_object("window", wid)
    prop = win.get_full_property(d.intern_atom("_NET_WM_PID"),
                                 X.AnyPropertyType)
    if prop and len(prop.value):
        try:
            return int(prop.value[0])
        except Exception:
            return 0
    return 0


def window_pid(wid: int) -> int:
    if not wid:
        return 0
    return int(_run(lambda d: _window_pid(d, wid), 0) or 0)


def pid_process_name(pid: int) -> str:
    """Executable name of a Linux process (from /proc), or ''."""
    if not pid:
        return ""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        argv0 = raw.split(b"\0", 1)[0].decode("utf-8", "replace").strip()
        if argv0:
            return argv0.rsplit("/", 1)[-1]
    except Exception:
        pass
    try:
        return Path(f"/proc/{pid}/comm").read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def foreground_window_title() -> str:
    wid = active_window_id()
    return window_title(wid) if wid else ""


def foreground_app_name() -> str:
    wid = active_window_id()
    if not wid:
        return ""
    pid = window_pid(wid)
    name = pid_process_name(pid)
    if not name:
        # Fall back to the window's WM_CLASS if /proc isn't readable.
        try:
            def _cls(d):
                win = d.create_resource_object("window", wid)
                value = win.get_wm_class()
                return value[1] if value and len(value) > 1 else ""
            name = str(_run(_cls, "") or "")
        except Exception:
            name = ""
    return app_display_name(name) if name else ""


# -------------------------------------------------------------- focus control
def _activate_window(d, wid: int) -> bool:
    from Xlib import X, protocol
    root = d.screen().root
    atom = d.intern_atom("_NET_ACTIVE_WINDOW")
    win = d.create_resource_object("window", wid)
    ev = protocol.event.ClientMessage(
        window=win, client_type=atom,
        data=(32, [2, X.CurrentTime, 0, 0, 0]),
    )
    root.send_event(
        ev,
        event_mask=(X.SubstructureRedirectMask | X.SubstructureNotifyMask),
    )
    d.flush()
    return True


def activate_window(wid: int) -> bool:
    if not wid:
        return False
    return bool(_run(lambda d: _activate_window(d, wid), False))


def activate_and_confirm(wid: int, settle: float = 0.02) -> bool:
    """Ask the window manager to focus `wid` and verify it actually did."""
    if not wid:
        return True
    if active_window_id() == wid:
        return True
    activate_window(wid)
    import time
    time.sleep(settle)
    # A bare X server without a window manager (Xvfb/CI) has no
    # _NET_ACTIVE_WINDOW to verify against; don't block injection there.
    cur = active_window_id()
    if cur == wid:
        return True
    if cur == 0 and not _has_window_manager():
        return True
    return False


def _has_window_manager() -> bool:
    def _check(d):
        from Xlib import X
        root = d.screen().root
        prop = root.get_full_property(d.intern_atom("_NET_SUPPORTING_WM_CHECK"),
                                      X.AnyPropertyType)
        return bool(prop and len(prop.value))
    return bool(_run(_check, False))


# ------------------------------------------------------------ modifier state
def _modifiers_down(d) -> bool:
    keymap = d.query_keymap()
    if isinstance(keymap, str):
        keymap = keymap.encode("latin-1", "ignore")
    bits = bytes(keymap)
    info = d.display.info
    max_kc = min(int(info.max_keycode), 255)
    for kc in range(int(info.min_keycode), max_kc + 1):
        byte = kc // 8
        if byte < len(bits) and (bits[byte] & (1 << (kc % 8))):
            try:
                keysym = d.keycode_to_keysym(kc, 0)
            except Exception:
                continue
            if keysym in _MODIFIER_KEYSYMS:
                return True
    return False


def modifiers_down() -> bool:
    return bool(_run(_modifiers_down, False))


# ----------------------------------------------------- X11 input shape (click-through)
def _load_shape_libs():
    global _x11_lib, _xext_lib
    with _lib_lock:
        if _x11_lib is not None and _xext_lib is not None:
            return _x11_lib, _xext_lib
        x11 = ctypes.CDLL("libX11.so.6")
        xext = ctypes.CDLL("libXext.so.6")
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XSync.restype = ctypes.c_int
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x11.XCloseDisplay.restype = ctypes.c_int
        xext.XShapeCombineRectangles.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_void_p,
            ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ]
        xext.XShapeCombineRectangles.restype = None
        xext.XShapeCombineMask.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int,
            ctypes.c_int, ctypes.c_int, ctypes.c_ulong, ctypes.c_int,
        ]
        xext.XShapeCombineMask.restype = None
        _x11_lib, _xext_lib = x11, xext
        return x11, xext


def set_input_shape(window_id: int, interactive: bool) -> bool:
    """Toggle an X11 window's input region.

    `interactive=True` restores the default full-window input shape;
    `interactive=False` clears it so mouse clicks fall through to the app
    underneath (the Linux equivalent of WS_EX_TRANSPARENT).
    """
    if not window_id:
        return False
    dpy = None
    try:
        x11, xext = _load_shape_libs()
        dpy = x11.XOpenDisplay(None)
        if not dpy:
            return False
        shape_input = 2
        shape_set = 0
        wid = ctypes.c_ulong(int(window_id))
        if interactive:
            # src=None unsets the input shape -> default full window.
            xext.XShapeCombineMask(dpy, wid, shape_input, 0, 0, 0, shape_set)
        else:
            # 0 rectangles with ShapeSet -> empty input region (transparent).
            xext.XShapeCombineRectangles(
                dpy, wid, shape_input, 0, 0, None, 0, shape_set, 0)
        x11.XSync(dpy, False)
        return True
    except Exception as e:
        log.debug("set_input_shape failed: %s", e)
        return False
    finally:
        if dpy:
            try:
                x11.XCloseDisplay(dpy)
            except Exception:
                pass
