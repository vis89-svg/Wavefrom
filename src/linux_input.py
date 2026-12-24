"""Kernel-level keyboard input for Linux (evdev read + uinput write).

This is the Linux equivalent of the Windows low-level keyboard hook and
SendInput: it reads the physical keyboards from /dev/input/event* and types
through a virtual keyboard created on /dev/uinput. Because it works below
the display server, it behaves the same on GNOME Wayland, KDE Wayland and
X11, in every app (native Wayland, XWayland, terminals, browsers).

Pure Python (struct + fcntl ioctls), no compiled dependency, so the PyInstaller
bundle and the .deb stay self-contained.

Access requires the user to be in the `input` group (Ubuntu ships
/dev/input/event* and /dev/uinput as root:input 0660). The .deb's postinst
adds the installing user; otherwise run `sudo usermod -aG input $USER` and
log out/in. Everything here is best-effort: when access is missing the
functions return False/empty and callers fall back to X11/ydotool.
"""
from __future__ import annotations

import errno
import fcntl
import glob
import logging
import os
import select
import struct
import threading
import time

log = logging.getLogger(__name__)

VIRTUAL_DEVICE_NAME = "Waveform virtual keyboard"

EV_SYN = 0x00
EV_KEY = 0x01
SYN_REPORT = 0

# struct input_event { struct timeval time; __u16 type; __u16 code; __s32 value; }
_EVENT_FMT = "llHHi"
_EVENT_SIZE = struct.calcsize(_EVENT_FMT)

# --------------------------------------------------------------- ioctl codes
_IOC_NRBITS, _IOC_TYPEBITS, _IOC_SIZEBITS = 8, 8, 14
_IOC_NRSHIFT = 0
_IOC_TYPESHIFT = _IOC_NRSHIFT + _IOC_NRBITS
_IOC_SIZESHIFT = _IOC_TYPESHIFT + _IOC_TYPEBITS
_IOC_DIRSHIFT = _IOC_SIZESHIFT + _IOC_SIZEBITS
_IOC_NONE, _IOC_WRITE, _IOC_READ = 0, 1, 2


def _IOC(direction: int, typ: str, nr: int, size: int) -> int:
    return ((direction << _IOC_DIRSHIFT) | (ord(typ) << _IOC_TYPESHIFT)
            | (nr << _IOC_NRSHIFT) | (size << _IOC_SIZESHIFT))


def _EVIOCGNAME(length: int) -> int:
    return _IOC(_IOC_READ, "E", 0x06, length)


def _EVIOCGKEY(length: int) -> int:
    return _IOC(_IOC_READ, "E", 0x18, length)


def _EVIOCGBIT(ev: int, length: int) -> int:
    return _IOC(_IOC_READ, "E", 0x20 + ev, length)


_INT_SIZE = 4
UI_SET_EVBIT = _IOC(_IOC_WRITE, "U", 100, _INT_SIZE)
UI_SET_KEYBIT = _IOC(_IOC_WRITE, "U", 101, _INT_SIZE)
UI_DEV_CREATE = _IOC(_IOC_NONE, "U", 1, 0)
UI_DEV_DESTROY = _IOC(_IOC_NONE, "U", 2, 0)
# struct uinput_setup { struct input_id id (4x u16); char name[80]; u32 ff_effects_max; }
_UINPUT_SETUP_FMT = "HHHH80sI"
UI_DEV_SETUP = _IOC(_IOC_WRITE, "U", 3, struct.calcsize(_UINPUT_SETUP_FMT))
BUS_USB = 0x03

KEY_MAX = 0x2FF
_KEY_BYTES = KEY_MAX // 8 + 1

# ------------------------------------------------------------- key codes
KEY_ESC = 1
KEY_BACKSPACE = 14
KEY_TAB = 15
KEY_ENTER = 28
KEY_LEFTCTRL = 29
KEY_LEFTSHIFT = 42
KEY_RIGHTSHIFT = 54
KEY_LEFTALT = 56
KEY_SPACE = 57
KEY_RIGHTCTRL = 97
KEY_RIGHTALT = 100
KEY_INSERT = 110
KEY_DELETE = 111
KEY_LEFTMETA = 125
KEY_RIGHTMETA = 126
KEY_V = 47
KEY_A = 30

MODIFIER_CODES = {
    KEY_LEFTCTRL: "ctrl", KEY_RIGHTCTRL: "ctrl",
    KEY_LEFTSHIFT: "shift", KEY_RIGHTSHIFT: "shift",
    KEY_LEFTALT: "alt", KEY_RIGHTALT: "alt",
    KEY_LEFTMETA: "win", KEY_RIGHTMETA: "win",
}

# US layout: evdev key code -> (unshifted, shifted) characters.
_US_KEYS = {
    2: ("1", "!"), 3: ("2", "@"), 4: ("3", "#"), 5: ("4", "$"), 6: ("5", "%"),
    7: ("6", "^"), 8: ("7", "&"), 9: ("8", "*"), 10: ("9", "("), 11: ("0", ")"),
    12: ("-", "_"), 13: ("=", "+"),
    16: ("q", "Q"), 17: ("w", "W"), 18: ("e", "E"), 19: ("r", "R"),
    20: ("t", "T"), 21: ("y", "Y"), 22: ("u", "U"), 23: ("i", "I"),
    24: ("o", "O"), 25: ("p", "P"), 26: ("[", "{"), 27: ("]", "}"),
    30: ("a", "A"), 31: ("s", "S"), 32: ("d", "D"), 33: ("f", "F"),
    34: ("g", "G"), 35: ("h", "H"), 36: ("j", "J"), 37: ("k", "K"),
    38: ("l", "L"), 39: (";", ":"), 40: ("'", '"'), 41: ("`", "~"),
    43: ("\\", "|"), 44: ("z", "Z"), 45: ("x", "X"), 46: ("c", "C"),
    47: ("v", "V"), 48: ("b", "B"), 49: ("n", "N"), 50: ("m", "M"),
    51: (",", "<"), 52: (".", ">"), 53: ("/", "?"),
    KEY_SPACE: (" ", " "),
}

# char -> (code, needs_shift)
CHAR_TO_KEY: dict[str, tuple[int, bool]] = {}
for _code, (_lo, _hi) in _US_KEYS.items():
    CHAR_TO_KEY.setdefault(_lo, (_code, False))
    CHAR_TO_KEY.setdefault(_hi, (_code, True))
CHAR_TO_KEY["\n"] = (KEY_ENTER, False)
CHAR_TO_KEY["\t"] = (KEY_TAB, False)

# evdev code -> token name used by hotkey strings (layout-independent names
# for non-character keys; US letters/digits for character keys).
_CODE_NAMES: dict[int, str] = dict(MODIFIER_CODES)
for _code, (_lo, _hi) in _US_KEYS.items():
    _CODE_NAMES[_code] = _lo
_CODE_NAMES.update({
    KEY_SPACE: "space", KEY_ENTER: "enter", KEY_BACKSPACE: "backspace",
    KEY_TAB: "tab", KEY_ESC: "escape", KEY_DELETE: "delete",
    KEY_INSERT: "insert", 102: "home", 107: "end", 104: "page_up",
    109: "page_down", 105: "left", 103: "up", 106: "right", 108: "down",
    58: "caps_lock",
})
for _i, _code in enumerate((59, 60, 61, 62, 63, 64, 65, 66, 67, 68, 87, 88), 1):
    _CODE_NAMES[_code] = f"f{_i}"


def code_name(code: int) -> str:
    return _CODE_NAMES.get(code, "")


# ------------------------------------------------------------ device scan
def _test_bit(bits: bytes, n: int) -> bool:
    return n // 8 < len(bits) and bool(bits[n // 8] & (1 << (n % 8)))


def _device_name(fd: int) -> str:
    buf = bytearray(256)
    try:
        fcntl.ioctl(fd, _EVIOCGNAME(len(buf)), buf, True)
    except OSError:
        return ""
    return bytes(buf).split(b"\0", 1)[0].decode("utf-8", "replace")


def _is_keyboard(fd: int) -> bool:
    """A real keyboard reports EV_KEY with letter keys (excludes power
    buttons, mice, lid switches, etc.)."""
    ev_bits = bytearray(4)
    key_bits = bytearray(_KEY_BYTES)
    try:
        fcntl.ioctl(fd, _EVIOCGBIT(0, len(ev_bits)), ev_bits, True)
        if not _test_bit(bytes(ev_bits), EV_KEY):
            return False
        fcntl.ioctl(fd, _EVIOCGBIT(EV_KEY, len(key_bits)), key_bits, True)
    except OSError:
        return False
    kb = bytes(key_bits)
    return all(_test_bit(kb, c) for c in (KEY_A, 44, KEY_SPACE, KEY_ENTER))


def _open_keyboards(skip_paths: set[str] | None = None) -> dict[str, int]:
    """Open every readable physical keyboard; returns {path: fd}."""
    out: dict[str, int] = {}
    for path in sorted(glob.glob("/dev/input/event*")):
        if skip_paths and path in skip_paths:
            continue
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            continue
        if _is_keyboard(fd) and _device_name(fd) != VIRTUAL_DEVICE_NAME:
            out[path] = fd
        else:
            os.close(fd)
    return out


def _keyboard_paths() -> list[str]:
    paths = []
    for path in sorted(glob.glob("/dev/input/event*")):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            if _is_keyboard(fd):
                paths.append(path)
        finally:
            os.close(fd)
    return paths


def can_read_keyboards() -> bool:
    """True when at least one physical keyboard is readable (input group)."""
    fds = _open_keyboards()
    for fd in fds.values():
        os.close(fd)
    return bool(fds)


def can_write_uinput() -> bool:
    return os.access("/dev/uinput", os.W_OK)


def permission_problem() -> str:
    """Human-readable reason kernel input is unavailable, or '' if fine."""
    missing = []
    if not can_read_keyboards():
        missing.append("read keyboards (/dev/input)")
    if not can_write_uinput():
        missing.append("type text (/dev/uinput)")
    if not missing:
        return ""
    return ("Waveform cannot " + " or ".join(missing) + ". Run: "
            "sudo usermod -aG input $USER  then log out and back in.")


# --------------------------------------------------------- physical state
def pressed_codes() -> set[int]:
    """Key codes physically held right now on any keyboard (EVIOCGKEY).

    Stateless snapshot, safe to call from any thread."""
    held: set[int] = set()
    fds = _open_keyboards()
    try:
        for fd in fds.values():
            buf = bytearray(_KEY_BYTES)
            try:
                fcntl.ioctl(fd, _EVIOCGKEY(len(buf)), buf, True)
            except OSError:
                continue
            data = bytes(buf)
            for i, byte in enumerate(data):
                if byte:
                    for b in range(8):
                        if byte & (1 << b):
                            held.add(i * 8 + b)
    finally:
        for fd in fds.values():
            os.close(fd)
    return held


def modifiers_down() -> bool | None:
    """True/False if any Ctrl/Alt/Shift/Super is held; None if unreadable."""
    if not can_read_keyboards():
        return None
    return any(c in MODIFIER_CODES for c in pressed_codes())


def describe_held_modifiers() -> str:
    """'ctrl on AT Translated Set 2 keyboard, ...' for diagnostics."""
    parts = []
    fds = _open_keyboards()
    try:
        for path, fd in fds.items():
            buf = bytearray(_KEY_BYTES)
            try:
                fcntl.ioctl(fd, _EVIOCGKEY(len(buf)), buf, True)
            except OSError:
                continue
            data = bytes(buf)
            for code, name in MODIFIER_CODES.items():
                if _test_bit(data, code):
                    parts.append(f"{name}({code}) on {_device_name(fd) or path}")
    finally:
        for fd in fds.values():
            os.close(fd)
    return ", ".join(parts) or "none now"


# ----------------------------------------------------------- event reader
class KeyboardReader:
    """Yields (name, is_down) for physical key presses on all keyboards.

    Hot-plugged keyboards are picked up by a periodic rescan. Auto-repeat
    events are dropped (the Windows hook's repeats are idempotent for the
    app's hotkey logic anyway)."""

    RESCAN_SECS = 3.0

    def __init__(self) -> None:
        self._fds: dict[str, int] = {}
        self._last_scan = 0.0

    def _rescan(self) -> None:
        self._last_scan = time.monotonic()
        new = _open_keyboards(skip_paths=set(self._fds))
        if new:
            log.info("Listening to keyboard(s): %s",
                     ", ".join(f"{_device_name(fd) or p}" for p, fd in new.items()))
        self._fds.update(new)

    def _drop(self, path: str) -> None:
        fd = self._fds.pop(path, None)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def close(self) -> None:
        for path in list(self._fds):
            self._drop(path)

    def events(self, stop_event: threading.Event):
        self._rescan()
        try:
            while not stop_event.is_set():
                if time.monotonic() - self._last_scan >= self.RESCAN_SECS:
                    self._rescan()
                if not self._fds:
                    stop_event.wait(self.RESCAN_SECS)
                    continue
                by_fd = {fd: p for p, fd in self._fds.items()}
                try:
                    ready, _, _ = select.select(list(by_fd), [], [], 0.25)
                except (OSError, ValueError):
                    ready = []
                    for fd, path in by_fd.items():
                        try:
                            os.fstat(fd)
                        except OSError:
                            self._drop(path)
                    continue
                for fd in ready:
                    path = by_fd[fd]
                    try:
                        data = os.read(fd, _EVENT_SIZE * 64)
                    except BlockingIOError:
                        continue
                    except OSError as e:
                        if e.errno in (errno.ENODEV, errno.EBADF, errno.EIO):
                            log.info("Keyboard %s disconnected", path)
                            self._drop(path)
                            continue
                        raise
                    for off in range(0, len(data) - _EVENT_SIZE + 1, _EVENT_SIZE):
                        _s, _us, typ, code, value = struct.unpack_from(
                            _EVENT_FMT, data, off)
                        if typ != EV_KEY or value == 2:
                            continue
                        yield path, code, value == 1
        finally:
            self.close()


# --------------------------------------------------------- virtual keyboard
class VirtualKeyboard:
    """A uinput keyboard that types into whatever window has focus."""

    # Compositors need a moment to register a freshly created device before
    # they route its events.
    CREATE_SETTLE_SECS = 0.4

    def __init__(self) -> None:
        self._fd: int | None = None
        self._lock = threading.RLock()

    def _ensure(self) -> int:
        if self._fd is not None:
            return self._fd
        fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_KEY)
            fcntl.ioctl(fd, UI_SET_EVBIT, EV_SYN)
            for code in range(1, 256):
                fcntl.ioctl(fd, UI_SET_KEYBIT, code)
            setup = struct.pack(_UINPUT_SETUP_FMT, BUS_USB, 0x1209, 0x5746, 1,
                                VIRTUAL_DEVICE_NAME.encode(), 0)
            fcntl.ioctl(fd, UI_DEV_SETUP, setup)
            fcntl.ioctl(fd, UI_DEV_CREATE)
        except OSError:
            os.close(fd)
            raise
        self._fd = fd
        time.sleep(self.CREATE_SETTLE_SECS)
        log.info("Created uinput virtual keyboard for text injection")
        return fd

    def _emit(self, fd: int, typ: int, code: int, value: int) -> None:
        now = time.time()
        sec = int(now)
        os.write(fd, struct.pack(_EVENT_FMT, sec, int((now - sec) * 1e6),
                                 typ, code, value))

    def _key(self, fd: int, code: int, down: bool) -> None:
        self._emit(fd, EV_KEY, code, 1 if down else 0)
        self._emit(fd, EV_SYN, SYN_REPORT, 0)

    def tap(self, code: int, mods: tuple[int, ...] = (),
            hold_secs: float = 0.0) -> None:
        """Press and release `code` (with `mods` held). Press and release go
        out as separate SYN reports, which is all apps need; the pacing
        between characters comes from the caller, as with Windows
        SendInput."""
        with self._lock:
            fd = self._ensure()
            for m in mods:
                self._key(fd, m, True)
            self._key(fd, code, True)
            if hold_secs:
                time.sleep(hold_secs)
            self._key(fd, code, False)
            for m in reversed(mods):
                self._key(fd, m, False)

    def type_text(self, text: str, char_delay: float) -> bool:
        """Type `text` (US layout). Returns False, typing nothing, if any
        character has no key on the layout."""
        keys = []
        for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
            k = CHAR_TO_KEY.get(ch)
            if k is None:
                return False
            keys.append(k)
        with self._lock:
            for code, shift in keys:
                self.tap(code, (KEY_LEFTSHIFT,) if shift else ())
                if char_delay:
                    time.sleep(char_delay)
        return True

    def close(self) -> None:
        with self._lock:
            if self._fd is not None:
                try:
                    fcntl.ioctl(self._fd, UI_DEV_DESTROY)
                except OSError:
                    pass
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = None


_vk: VirtualKeyboard | None = None
_vk_lock = threading.Lock()
_vk_failed = False


def virtual_keyboard() -> VirtualKeyboard | None:
    """Shared virtual keyboard, or None if /dev/uinput is not writable."""
    global _vk, _vk_failed
    with _vk_lock:
        if _vk is not None:
            return _vk
        if _vk_failed or not can_write_uinput():
            return None
        vk = VirtualKeyboard()
        try:
            vk._ensure()
        except OSError as e:
            _vk_failed = True
            log.warning("Could not create uinput keyboard: %s", e)
            return None
        _vk = vk
        return vk


_layout_us: bool | None = None


def layout_is_us() -> bool:
    """True when the active keyboard layout types US characters for US key
    codes (us / us variants). Other layouts paste instead of typing."""
    global _layout_us
    if _layout_us is not None:
        return _layout_us
    layout = ""
    try:
        import subprocess
        res = subprocess.run(
            ["gsettings", "get", "org.gnome.desktop.input-sources", "sources"],
            capture_output=True, text=True, timeout=2, check=False)
        # e.g. [('xkb', 'us'), ('xkb', 'in+eng')] -> first entry is active by default
        out = res.stdout
        if "'xkb'" in out:
            layout = out.split("'xkb', '", 1)[1].split("'", 1)[0]
    except Exception:
        pass
    if not layout:
        layout = (os.environ.get("XKB_DEFAULT_LAYOUT") or "us").split(",")[0]
    # 'us+intl' has dead keys for ' " ` ~ ^, and plain 'in' is Devanagari,
    # so only layouts whose punctuation types literally are accepted.
    _layout_us = layout in ("us", "us+altgr-intl", "in+eng")
    if not _layout_us:
        log.info("Keyboard layout %r is not US; dictated text will be pasted "
                 "instead of typed", layout)
    return _layout_us
