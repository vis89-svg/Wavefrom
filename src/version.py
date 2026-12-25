APP_NAME = "Waveform"
APP_ID = "waveform.dictation"
VERSION = "1.3.3"
AUTHOR = "XgenF1"

def build_label() -> str:
    """"Waveform 1.3.0 · built 24 Dec 2026" -- the date the installed app
    was built (its executable's date); "development copy" when run from
    source."""
    import sys
    from datetime import datetime
    if getattr(sys, "frozen", False):
        try:
            import os
            built = datetime.fromtimestamp(os.path.getmtime(sys.executable))
            return f"{APP_NAME} {VERSION} · built {built.day} {built:%b %Y, %H:%M}"
        except OSError:
            pass
        return f"{APP_NAME} {VERSION}"
    return f"{APP_NAME} {VERSION} · development copy"
