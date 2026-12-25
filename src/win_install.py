"""Windows install / uninstall done by Waveform itself (no Inno Setup).

The file people download (Waveform_Installer.exe) is the app. When it runs
from anywhere other than its install folder it quietly:

  1. closes a running Waveform and removes an old Inno Setup install,
  2. copies itself to %LOCALAPPDATA%\\Programs\\Waveform\\Waveform.exe
     (the folder the old installer used, so History and settings carry over),
  3. adds Start menu and desktop shortcuts and an entry under
     Settings > Apps (uninstall runs ``Waveform.exe --uninstall``),
  4. starts the installed copy, which shows the silver walkthrough.

The silver splash stays on screen meanwhile, so no grey wizard appears.
Paths and the registry root are parameters so tests can use temp folders.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from src.version import APP_NAME, VERSION

log = logging.getLogger(__name__)

EXE_NAME = "Waveform.exe"
OLD_EXE_NAME = "dictation.exe"          # what the Inno installer shipped
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Waveform"
OLD_INNO_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Waveform_is1"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "Waveform"
PUBLISHER = "XgenF1"
_NO_WINDOW = 0x08000000                 # CREATE_NO_WINDOW
_DETACHED = 0x00000008                  # DETACHED_PROCESS


@dataclass
class Places:
    install_dir: Path
    start_menu: Path
    desktop: Path

    @property
    def exe(self) -> Path:
        return self.install_dir / EXE_NAME

    @property
    def shortcuts(self) -> list[Path]:
        return [self.start_menu / "Waveform.lnk", self.desktop / "Waveform.lnk"]


def default_places() -> Places:
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    roaming = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    return Places(
        install_dir=local / "Programs" / "Waveform",
        start_menu=roaming / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        desktop=Path(os.environ.get("USERPROFILE") or Path.home()) / "Desktop",
    )


def _same(a: Path, b: Path) -> bool:
    try:
        return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))
    except OSError:
        return False


def needs_install(running_exe: Path, places: Places) -> bool:
    """True when this copy is not the installed Waveform.exe (e.g. it runs
    from Downloads), i.e. it should install itself first."""
    return not _same(running_exe, places.exe)


def uninstall_entry(places: Places, size_bytes: int) -> dict[str, object]:
    """Values for the Settings > Apps entry."""
    exe = str(places.exe)
    return {
        "DisplayName": APP_NAME,
        "DisplayVersion": VERSION,
        "Publisher": PUBLISHER,
        "DisplayIcon": f"{exe},0",
        "InstallLocation": str(places.install_dir),
        "UninstallString": f'"{exe}" --uninstall',
        "QuietUninstallString": f'"{exe}" --uninstall --quiet',
        "EstimatedSize": max(1, size_bytes // 1024),   # KB
        "NoModify": 1,
        "NoRepair": 1,
    }


# ── registry (HKCU only: no admin needed) ────────────────────────────────────
def _winreg():
    import winreg
    return winreg


def write_uninstall_entry(values: dict[str, object], key: str = UNINSTALL_KEY) -> None:
    winreg = _winreg()
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key) as k:
        for name, value in values.items():
            kind = winreg.REG_DWORD if isinstance(value, int) else winreg.REG_SZ
            winreg.SetValueEx(k, name, 0, kind, value)


def delete_key(key: str) -> None:
    winreg = _winreg()
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
    except FileNotFoundError:
        pass


def read_value(key: str, name: str) -> str | None:
    winreg = _winreg()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            return str(winreg.QueryValueEx(k, name)[0])
    except OSError:
        return None


def repoint_autostart(exe: Path, was_on: bool, key: str = RUN_KEY) -> None:
    """If starting with Windows was on, keep it on but for the new exe."""
    if not was_on:
        return
    winreg = _winreg()
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, RUN_VALUE, 0, winreg.REG_SZ, f'"{exe}" dictate')


def remove_autostart(key: str = RUN_KEY) -> None:
    winreg = _winreg()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, RUN_VALUE)
    except OSError:
        pass


# ── processes, files, shortcuts ──────────────────────────────────────────────
def _run(cmd: list[str], timeout: float = 30) -> int:
    try:
        return subprocess.run(cmd, creationflags=_NO_WINDOW, timeout=timeout,
                              capture_output=True).returncode
    except Exception as e:
        log.warning("Command failed %s: %s", cmd[0], e)
        return -1


def close_running(image: str, keep_pids: tuple[int, ...] = ()) -> None:
    """End running copies of an exe (not this process or its launcher)."""
    cmd = ["taskkill", "/F", "/IM", image]
    for pid in keep_pids:
        cmd += ["/FI", f"PID ne {pid}"]
    _run(cmd)


def remove_old_inno(places: Places, wait_s: float = 20.0) -> None:
    """Silently run the old Inno Setup uninstaller if it is there. It keeps
    History and settings (it only removes the files it installed)."""
    cmd = read_value(OLD_INNO_KEY, "UninstallString")
    if not cmd:
        return
    exe = cmd.strip().strip('"')
    log.info("Removing the old installer's copy: %s", exe)
    _run([exe, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"], timeout=60)
    # The Inno uninstaller hands off to a temp copy and returns early: wait
    # for it to finish removing its files.
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if (read_value(OLD_INNO_KEY, "UninstallString") is None
                and not (places.install_dir / OLD_EXE_NAME).exists()):
            break
        time.sleep(0.3)


def copy_exe(src: Path, dest: Path, tries: int = 20) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".new")
    shutil.copy2(src, tmp)
    for i in range(tries):
        try:
            os.replace(tmp, dest)   # fails while the old exe is still running
            return
        except PermissionError:
            time.sleep(0.25)
    raise PermissionError(f"Could not replace {dest} (is Waveform still running?)")


def make_shortcut(link: Path, target: Path) -> None:
    """Create a .lnk with the Windows Script Host (built into Windows)."""
    link.parent.mkdir(parents=True, exist_ok=True)
    q = lambda p: str(p).replace("'", "''")  # noqa: E731  PowerShell quoting
    script = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut("
              f"'{q(link)}');$s.TargetPath='{q(target)}';"
              f"$s.WorkingDirectory='{q(target.parent)}';"
              f"$s.IconLocation='{q(target)},0';$s.Description='Waveform dictation';$s.Save()")
    _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script])


def install(running_exe: Path, places: Places | None = None) -> Path:
    """Install this copy and return the installed exe's path."""
    places = places or default_places()
    own = (os.getpid(), os.getppid())
    # Read before the old uninstaller runs: it deletes this value.
    autostart_was_on = read_value(RUN_KEY, RUN_VALUE) is not None
    close_running(EXE_NAME, own)
    close_running(OLD_EXE_NAME, own)
    remove_old_inno(places)
    copy_exe(running_exe, places.exe)
    for link in places.shortcuts:
        make_shortcut(link, places.exe)
    write_uninstall_entry(uninstall_entry(places, places.exe.stat().st_size))
    repoint_autostart(places.exe, autostart_was_on)
    log.info("Installed %s %s to %s", APP_NAME, VERSION, places.exe)
    return places.exe


def launch(exe: Path) -> None:
    subprocess.Popen([str(exe)], cwd=str(exe.parent), close_fds=True,
                     creationflags=_DETACHED)


# User data the app keeps next to the exe (see src/config.BASE_DIR).
DATA_NAMES = ("history.db", "settings.json", "credentials.json", ".env",
              "setup_done", "logs")


def uninstall(places: Places | None = None, delete_data: bool = False) -> None:
    """Remove shortcuts, Settings > Apps entry, autostart and (after this
    process exits) the exe; user data too only if asked."""
    places = places or default_places()
    close_running(EXE_NAME, (os.getpid(), os.getppid()))
    for link in places.shortcuts:
        try:
            link.unlink()
        except FileNotFoundError:
            pass
    remove_autostart()
    delete_key(UNINSTALL_KEY)
    d = places.install_dir
    # A running exe can't delete itself: a hidden cmd waits a moment, then
    # removes the files once this process has exited.
    if delete_data:
        rm = f'rmdir /s /q "{d}"'
    else:
        rm = f'del /f /q "{places.exe}" & rmdir "{d}" 2>nul'
    subprocess.Popen(["cmd", "/c", f"ping 127.0.0.1 -n 4 >nul & {rm}"],
                     creationflags=_NO_WINDOW | _DETACHED, close_fds=True)


# ── entry points used by main.py ─────────────────────────────────────────────
def close_splash() -> None:
    """Hide the PyInstaller splash (no-op when there is none)."""
    try:
        import pyi_splash  # type: ignore[import-not-found]
        pyi_splash.close()
    except Exception:
        pass


def _message(title: str, text: str, ask: bool = False) -> bool:
    from PySide6.QtWidgets import QApplication, QMessageBox
    app = QApplication.instance() or QApplication(sys.argv)
    from src.ui.theme import app_icon, load_fonts
    try:
        load_fonts()
        app.setWindowIcon(app_icon())
        app.setStyleSheet(
            "QMessageBox{background:#000;} QLabel{color:#f2f2f2;font-size:13px;}"
            "QPushButton{background:#141414;color:#f2f2f2;border:1px solid #2a2a2a;"
            "border-radius:8px;padding:6px 16px;min-width:70px;}"
            "QPushButton:default{background:#f2f2f2;color:#000;border-color:#f2f2f2;}")
    except Exception:
        pass
    close_splash()
    box = QMessageBox()
    box.setWindowTitle(title)
    box.setText(text)
    if ask:
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        return box.exec() == QMessageBox.StandardButton.Yes
    box.exec()
    return True


def run_setup_if_needed() -> bool:
    """Called first thing on Windows. Returns True when this process
    installed and handed over to the installed copy (caller should exit)."""
    if not getattr(sys, "frozen", False):
        return False
    running = Path(sys.executable)
    if not needs_install(running, default_places()):
        return False
    try:
        exe = install(running)
    except Exception as e:
        log.exception("Install failed")
        _message("Waveform", f"Waveform could not be installed.\n\n{e}")
        return True
    launch(exe)
    close_splash()
    return True


def run_uninstall(quiet: bool = False) -> int:
    if not quiet and not _message("Uninstall Waveform",
                                  "Remove Waveform from this computer?", ask=True):
        return 0
    delete_data = (not quiet) and _message(
        "Uninstall Waveform",
        "Also delete your saved dictations and settings?\n\n"
        "Choose No to keep them for a later reinstall.", ask=True)
    uninstall(delete_data=delete_data)
    if not quiet:
        _message("Waveform", "Waveform was removed.")
    return 0
