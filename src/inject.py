"""Platform dispatcher for text injection.

Windows keeps the original Win32 SendInput implementation (src/inject_win.py);
Linux uses the X11/XTEST + ydotool backend (src/inject_linux.py). Importing
this module gives callers the same API on both platforms.
"""
from __future__ import annotations

from src.platform_utils import IS_WINDOWS

if IS_WINDOWS:
    # Make `src.inject` the original module object itself so existing Windows
    # behaviour, internal cross-calls and monkeypatch targets are unchanged.
    import sys as _sys

    from src import inject_win as _win_impl

    _sys.modules[__name__] = _win_impl
else:
    from src.inject_linux import *  # noqa: F401,F403

