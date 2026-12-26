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


# ---------------------------------------------------------------- activation
# A second launch can't run (the lock above), but it can ask the running
# Waveform to show its window, so clicking the app again opens it.

_SHOW = b"show\n"
_server = None   # keep the QLocalServer alive


def _channel_name(app_id: str) -> str:
    import getpass
    try:
        user = getpass.getuser()
    except Exception:
        user = "user"
    return f"{app_id}-{user}-activate"


def ask_running_to_show(app_id: str, timeout_ms: int = 1000) -> bool:
    """From a second launch: ask the running instance to show its window.
    False if it doesn't answer in time (then the caller falls back to the
    "already running" message)."""
    try:
        from PySide6.QtCore import QCoreApplication
        from PySide6.QtNetwork import QLocalSocket
        if QCoreApplication.instance() is None:
            ask_running_to_show._app = QCoreApplication([])  # this process exits next
        sock = QLocalSocket()
        sock.connectToServer(_channel_name(app_id))
        if not sock.waitForConnected(timeout_ms):
            return False
        sock.write(_SHOW)
        ok = sock.waitForBytesWritten(timeout_ms)
        sock.disconnectFromServer()
        return bool(ok)
    except Exception as e:
        log.info("Could not reach the running instance: %s", e)
        return False


def listen_for_show(app_id: str, on_show) -> bool:
    """In the running instance (after the lock is held): call on_show()
    on the GUI thread whenever a second launch asks."""
    global _server
    try:
        from PySide6.QtNetwork import QLocalServer
        name = _channel_name(app_id)
        # We hold the single-instance lock, so a leftover channel can only
        # be from a crash: clear it.
        QLocalServer.removeServer(name)
        server = QLocalServer()
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if not server.listen(name):
            log.info("Activation channel unavailable: %s", server.errorString())
            return False

        def on_conn() -> None:
            while server.hasPendingConnections():
                sock = server.nextPendingConnection()

                def read(s=sock) -> None:
                    if bytes(s.readAll()).startswith(_SHOW.strip()):
                        try:
                            on_show()
                        except Exception as e:
                            log.warning("Show request failed: %s", e)
                    s.disconnectFromServer()

                sock.readyRead.connect(read)
                sock.disconnected.connect(sock.deleteLater)
                if sock.bytesAvailable():
                    read()

        server.newConnection.connect(on_conn)
        _server = server
        return True
    except Exception as e:
        log.info("Activation channel unavailable: %s", e)
        return False
