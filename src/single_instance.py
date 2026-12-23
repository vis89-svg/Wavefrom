"""Single-instance guard: Windows named mutex, Linux advisory file lock."""
from __future__ import annotations

import logging

from src.platform_utils import IS_WINDOWS

log = logging.getLogger(__name__)

_lock_file = None  # keep the Linux lock fd alive for the process lifetime


def _acquire_linux(app_id: str) -> bool:
    import fcntl
    import os
    import tempfile
    from pathlib import Path

    runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    lock_path = Path(runtime_dir) / f"{app_id}.lock"
    try:
        f = open(lock_path, "a+")
    except Exception as e:
        log.warning("Could not open single-instance lock %s: %s", lock_path, e)
        return True  # never block startup because of the lock file
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    try:
        f.seek(0)
        f.truncate()
        f.write(str(os.getpid()))
        f.flush()
    except Exception:
        pass
    global _lock_file
    _lock_file = f
    return True


if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    ERROR_ALREADY_EXISTS = 183

    def acquire(app_id: str) -> bool:
        """Try to claim the app mutex. Returns True if this is the only instance."""
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        handle = kernel32.CreateMutexW(None, False, app_id)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        already_exists = ctypes.get_last_error() == ERROR_ALREADY_EXISTS
        if already_exists:
            kernel32.CloseHandle(handle)
            return False
        return True

else:
    acquire = _acquire_linux
