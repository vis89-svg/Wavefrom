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
