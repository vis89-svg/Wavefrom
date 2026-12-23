"""Selects the global-hotkey backend for the current platform.

Windows keeps the original `keyboard` package; Linux uses the dependency-free
X11 poller in src/linux_hotkeys.py, which exposes the same hook/add_hotkey API.
"""
from __future__ import annotations

from src.platform_utils import IS_WINDOWS

if IS_WINDOWS:
    import keyboard  # type: ignore  # noqa: F401
else:
    from src import linux_hotkeys as keyboard  # noqa: F401
