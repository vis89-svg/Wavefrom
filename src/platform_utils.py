"""Small OS-detection and cross-platform helpers shared by the backends."""
from __future__ import annotations

import os
import sys

IS_WINDOWS = sys.platform.startswith("win")
IS_LINUX = sys.platform.startswith("linux")
IS_MAC = sys.platform == "darwin"


def is_wayland() -> bool:
    """True when the current Linux desktop session is a Wayland session.

    Ubuntu's Wayland sessions also export DISPLAY for XWayland apps, so
    WAYLAND_DISPLAY / XDG_SESSION_TYPE are the reliable indicators.
    """
    return bool(os.environ.get("WAYLAND_DISPLAY")) or (
        os.environ.get("XDG_SESSION_TYPE", "").strip().lower() == "wayland")


# Shortcuts Ubuntu's GNOME desktop reserves by default. Linux can't swallow
# a hotkey the way the Windows hook does, so dictating on one of these also
# fires the desktop action.
LINUX_HOTKEY_CONFLICTS = {
    "win": "GNOME Activities overview",
    "win+a": "GNOME app grid",
    "win+v": "GNOME notification list",
    "win+l": "GNOME lock screen",
    "win+d": "Ubuntu show desktop",
    "win+space": "GNOME input-source switch",
    "win+tab": "GNOME app switcher",
    "alt+tab": "GNOME window switcher",
    "alt+space": "GNOME window menu",
    "alt+f1": "GNOME Activities overview",
    "alt+f2": "GNOME Run command",
    "alt+f4": "Close window",
    "ctrl+alt+t": "Ubuntu open Terminal",
    "ctrl+alt+del": "GNOME log out",
    "ctrl+alt+left": "GNOME previous workspace",
    "ctrl+alt+right": "GNOME next workspace",
    "shift+win+s": "GNOME screenshot",
}


def normalize_hotkey(hotkey: str) -> str:
    """Order-independent form of a hotkey string ('alt+ctrl+del')."""
    return "+".join(sorted(p.strip().lower()
                           for p in (hotkey or "").split("+") if p.strip()))


def hotkey_conflict(hotkey: str, windows_conflicts: dict[str, str]) -> str | None:
    """Description of the OS/app shortcut `hotkey` collides with, if any."""
    table = dict(windows_conflicts) if IS_WINDOWS else dict(LINUX_HOTKEY_CONFLICTS)
    if not IS_WINDOWS:
        # App-level combos (IDE autocomplete etc.) apply on Linux too.
        table.update({k: v for k, v in windows_conflicts.items()
                      if not v.startswith("Windows")})
    lookup = {normalize_hotkey(k): v for k, v in table.items()}
    return lookup.get(normalize_hotkey(hotkey))


def prefer_xwayland_for_qt() -> None:
    """On a Wayland session, make Qt use XWayland (xcb) instead of native
    Wayland. Must run before the QApplication is created.

    Native Wayland does not let an app position its own windows (GNOME
    centres them), keep them above other windows, or read the global cursor
    position. The dictation overlay depends on all three to sit just above
    the taskbar and reveal the mic on hover, as it does on Windows; XWayland
    allows them. A user-set QT_QPA_PLATFORM is respected.
    """
    if not IS_LINUX or os.environ.get("QT_QPA_PLATFORM"):
        return
    if is_wayland() and os.environ.get("DISPLAY"):
        os.environ["QT_QPA_PLATFORM"] = "xcb"


_FRIENDLY_APPS = {
    "code": "VS Code", "chrome": "Chrome", "google-chrome": "Chrome",
    "google-chrome-stable": "Chrome", "chromium": "Chromium",
    "chromium-browser": "Chromium", "msedge": "Edge", "firefox": "Firefox",
    "brave": "Brave", "brave-browser": "Brave", "opera": "Opera",
    "slack": "Slack", "discord": "Discord", "teams": "Teams",
    "ms-teams": "Teams", "whatsapp": "WhatsApp", "telegram": "Telegram",
    "winword": "Word", "excel": "Excel", "powerpnt": "PowerPoint",
    "outlook": "Outlook", "olk": "Outlook", "onenote": "OneNote",
    "notepad": "Notepad", "notepad++": "Notepad++", "explorer": "File Explorer",
    "windowsterminal": "Terminal", "cmd": "Command Prompt",
    "powershell": "PowerShell", "pwsh": "PowerShell", "obsidian": "Obsidian",
    "notion": "Notion", "cursor": "Cursor", "claude": "Claude",
    "chatgpt": "ChatGPT", "zoom": "Zoom", "spotify": "Spotify",
    # Common Ubuntu desktop applications
    "gnome-terminal-server": "Terminal", "gnome-terminal": "Terminal",
    "gnome-console": "Terminal", "kgx": "Terminal", "konsole": "Konsole",
    "xterm": "Terminal", "tilix": "Terminal", "alacritty": "Alacritty",
    "kitty": "Kitty", "wezterm": "WezTerm",
    "nautilus": "Files", "dolphin": "Dolphin", "thunar": "Thunar",
    "gedit": "Text Editor", "gnome-text-editor": "Text Editor",
    "gnome-calculator": "Calculator", "gnome-settings": "Settings",
    "gnome-control-center": "Settings", "evince": "Document Viewer",
    "eog": "Image Viewer", "rhythmbox": "Rhythmbox", "vlc": "VLC",
    "libreoffice": "LibreOffice", "soffice.bin": "LibreOffice",
    "thunderbird": "Thunderbird", "signal": "Signal", "telegram-desktop": "Telegram",
    "postman": "Postman", "sublime_text": "Sublime Text",
    "jetbrains-idea": "IntelliJ IDEA", "jetbrains-pycharm": "PyCharm",
}


def app_display_name(exe_path: str) -> str:
    """Map a process/executable path to a friendly app name.

    Handles both Windows paths ("C:\\...\\Code.exe") and Linux executable
    names/paths ("/usr/share/code/code"). Unknown apps keep their executable
    name with a leading capital, matching the original Windows behavior.
    """
    if not exe_path:
        return ""
    stem = exe_path.replace("\\", "/").rsplit("/", 1)[-1]
    if stem.lower().endswith(".exe"):
        stem = stem[:-4]
    if not stem:
        return ""
    return _FRIENDLY_APPS.get(stem.lower(), stem[:1].upper() + stem[1:])
