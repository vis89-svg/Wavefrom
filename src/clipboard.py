"""Cross-platform text clipboard helpers.

Windows/macOS keep using pyperclip. Linux desktops vary: X11 needs xclip or
xsel, Wayland needs wl-copy/wl-paste, and pyperclip only knows about whichever
of those it can detect. Try the native tool for the current session first,
then fall back to pyperclip.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess

from src.platform_utils import IS_LINUX, is_wayland

log = logging.getLogger(__name__)

_TIMEOUT_SECS = 3


def _run(cmd, text: str | None = None) -> tuple[bool, str]:
    # Copy tools (wl-copy, xclip, xsel) fork a background process that keeps
    # serving the selection. If we captured its stdout/stderr, that child
    # would hold the pipes open and every copy would block until the timeout,
    # so copies send output to /dev/null instead.
    copying = text is not None
    out = subprocess.DEVNULL if copying else subprocess.PIPE
    try:
        res = subprocess.run(
            cmd,
            input=text,
            stdout=out,
            stderr=out,
            text=True,
            timeout=_TIMEOUT_SECS,
            check=False,
        )
        if res.returncode == 0:
            return True, res.stdout or ""
        log.debug("clipboard command %s exited %s: %s",
                  cmd[0], res.returncode, (res.stderr or "").strip())
    except Exception as e:
        log.debug("clipboard command %s failed: %s", cmd[0], e)
    return False, ""


def _linux_copy(text: str) -> bool:
    try:
        import pyperclip
        pyperclip.copy(text)
        return True
    except Exception as e:
        log.debug("pyperclip copy failed: %s", e)
    if is_wayland() and shutil.which("wl-copy"):
        ok, _ = _run(["wl-copy"], text=text)
        if ok:
            return True
    if shutil.which("xclip"):
        ok, _ = _run(["xclip", "-selection", "clipboard"], text=text)
        if ok:
            return True
    if shutil.which("xsel"):
        ok, _ = _run(["xsel", "--clipboard", "--input"], text=text)
        if ok:
            return True
    return False


def _linux_paste() -> str | None:
    try:
        import pyperclip
        return pyperclip.paste()
    except Exception as e:
        log.debug("pyperclip paste failed: %s", e)
    if is_wayland() and shutil.which("wl-paste"):
        ok, out = _run(["wl-paste", "--no-newline"])
        if ok:
            return out
    if shutil.which("xclip"):
        ok, out = _run(["xclip", "-selection", "clipboard", "-o"])
        if ok:
            return out
    if shutil.which("xsel"):
        ok, out = _run(["xsel", "--clipboard", "--output"])
        if ok:
            return out
    return None


def copy(text: str) -> bool:
    """Put `text` on the system clipboard. Returns True on success."""
    if IS_LINUX:
        return _linux_copy(text)
    try:
        import pyperclip
        pyperclip.copy(text)
        return True
    except Exception as e:
        log.warning("Clipboard copy failed: %s", e)
        return False


def copy_primary(text: str) -> bool:
    """Best-effort: also set the PRIMARY selection (Linux only), which some
    terminals paste on Shift+Insert. Never restored; it is the 'last
    selected text' buffer, not the user's clipboard."""
    if not IS_LINUX:
        return False
    if is_wayland() and shutil.which("wl-copy"):
        ok, _ = _run(["wl-copy", "--primary"], text=text)
        if ok:
            return True
    if shutil.which("xclip"):
        ok, _ = _run(["xclip", "-selection", "primary"], text=text)
        if ok:
            return True
    if shutil.which("xsel"):
        ok, _ = _run(["xsel", "--primary", "--input"], text=text)
        if ok:
            return True
    return False


def paste() -> str | None:
    """Read text from the system clipboard, or None when unavailable."""
    if IS_LINUX:
        return _linux_paste()
    try:
        import pyperclip
        return pyperclip.paste()
    except Exception:
        return None
