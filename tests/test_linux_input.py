"""Pure-logic checks for the Linux evdev/uinput backend (no devices needed)."""
import string
import sys

import pytest

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"),
                                reason="Linux-only backend")


def test_ioctl_numbers_match_kernel_headers():
    from src import linux_input as L
    assert L._EVIOCGNAME(256) == 0x81004506
    assert L._EVIOCGBIT(1, 96) == 0x80604521
    assert L._EVIOCGKEY(96) == 0x80604518
    assert L.UI_SET_EVBIT == 0x40045564
    assert L.UI_SET_KEYBIT == 0x40045565
    assert L.UI_DEV_SETUP == 0x405C5503
    assert L.UI_DEV_CREATE == 0x5501
    assert L.UI_DEV_DESTROY == 0x5502


def test_every_printable_ascii_char_is_typeable():
    from src.linux_input import CHAR_TO_KEY
    for ch in string.printable:
        if ch in "\r\x0b\x0c":
            continue
        assert ch in CHAR_TO_KEY, repr(ch)
    assert CHAR_TO_KEY["A"] == (30, True)
    assert CHAR_TO_KEY["a"] == (30, False)
    assert CHAR_TO_KEY["?"] == (53, True)


def test_hotkey_token_names():
    from src.linux_input import code_name
    assert code_name(29) == code_name(97) == "ctrl"
    assert code_name(125) == code_name(126) == "win"
    assert code_name(56) == code_name(100) == "alt"
    assert code_name(32) == "d"
    assert code_name(57) == "space"
    assert code_name(59) == "f1"


def test_type_text_refuses_untypeable_text_without_typing():
    from src.linux_input import VirtualKeyboard

    vk = VirtualKeyboard()
    taps = []
    vk.tap = lambda code, mods=(), hold_secs=0: taps.append(code)
    assert vk.type_text("héllo", 0) is False
    assert taps == []
    assert vk.type_text("Hi!", 0) is True
    assert taps == [35, 23, 2]


def test_clipboard_copy_does_not_capture_forked_child_output(monkeypatch):
    from src import clipboard

    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw)

        class R:
            returncode = 0
            stdout = None
        return R()

    monkeypatch.setattr(clipboard.subprocess, "run", fake_run)
    assert clipboard._run(["wl-copy"], text="x") == (True, "")
    assert seen["stdout"] is clipboard.subprocess.DEVNULL
