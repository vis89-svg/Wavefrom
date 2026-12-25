"""Name of the person using Waveform (no password).

Waveform used to show a local lock screen with a password on every launch.
The password only hid the window -- history.db and settings.json were never
encrypted -- so it was removed. The name now lives in settings.json
(``Settings.user_name``). Older installs kept it in ``credentials.json``;
``legacy_name()`` reads it from there once so nobody is asked again.
"""
from __future__ import annotations

import json
import logging

from src.config import BASE_DIR

log = logging.getLogger(__name__)

_CREDENTIALS_FILE = BASE_DIR / "credentials.json"


def legacy_name() -> str:
    """The display name saved by the old lock screen, or "" if none."""
    if not _CREDENTIALS_FILE.is_file():
        return ""
    try:
        data = json.loads(_CREDENTIALS_FILE.read_text(encoding="utf-8"))
        return str(data.get("name", "")).strip()
    except Exception as e:
        log.warning("Failed to read credentials file: %s", e)
        return ""


def clean_name(name: str) -> str:
    """Trim and limit a typed name; "" if nothing usable was typed."""
    return " ".join(name.split())[:40]
