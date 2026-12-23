"""Settings dialog (tkinter). Edits settings.json and the credential store."""
from __future__ import annotations

import logging
import tkinter as tk
from dataclasses import asdict
from tkinter import messagebox, ttk

from src.config import DEFAULT_CLEANUP_MODEL
from src.platform_utils import IS_WINDOWS
from src.version import APP_NAME

log = logging.getLogger(__name__)

# Hotkey combinations reserved by Windows or bound by common apps. Dictating
# on one of these would trigger the other app's action (autocomplete popup,
# IME toggle, system menu, ...) alongside dictation.
HOTKEY_CONFLICTS = {
    "ctrl+space": "Windows IME toggle, IDE autocomplete, Excel column select",
    "alt+space": "Windows system menu",
    "win+space": "Windows keyboard-layout switch",
    "ctrl+shift+space": "IDE method-parameter hints",
    "ctrl+alt+del": "Windows Secure Attention (reserved)",
    "win+l": "Windows lock screen (reserved)",
    "win+e": "Windows File Explorer",
    "win+r": "Windows Run dialog",
    "win+d": "Windows show desktop",
}


def _normalize_hotkey(hotkey: str) -> str:
    return "+".join(sorted(p.strip() for p in hotkey.split("+") if p.strip()))


def _hotkey_conflict(hotkey: str) -> str | None:
    """Return a description of the app/OS shortcut `hotkey` collides with."""
    norm = _normalize_hotkey(hotkey)
    return HOTKEY_CONFLICTS.get(norm)


def show_settings_dialog(settings, on_save=None) -> bool:
    """Show the settings window. Returns True if the user saved.

    `on_save(updated_settings)` is called after a successful save (used by
    the main app to re-register hotkeys etc.).
    """
    from src.config import save_settings, set_api_key, get_api_key

    root = tk.Tk()
    root.title(f"{APP_NAME} — Settings")
    root.resizable(False, False)

    frm = ttk.Frame(root, padding=16)
    frm.grid(row=0, column=0, sticky="nsew")
    frm.columnconfigure(1, weight=1)

    hotkey_var = tk.StringVar(value=settings.hotkey)
    live_hotkey_var = tk.StringVar(
        value=getattr(settings, "live_hotkey", "ctrl+alt+d"))
    lang_var = tk.StringVar(value=settings.language or "")
    glossary_var = tk.StringVar(value=", ".join(settings.glossary))
    cleanup_mode_var = tk.StringVar(
        value=settings.cleanup_mode if settings.cleanup_model else "off")
    polish_model_var = tk.StringVar(
        value=getattr(settings, "polish_model", "openai/gpt-oss-120b")
        if settings.cleanup_model else "openai/gpt-oss-120b")
    autostart_var = tk.BooleanVar(value=settings.autostart)
    overlay_var = tk.BooleanVar(value=bool(getattr(settings, "overlay", True)))
    app_tone_var = tk.BooleanVar(value=bool(getattr(settings, "app_tone", True)))
    slice_var = tk.StringVar(value=str(getattr(settings, "slice_secs", 3.0)))
    key_var = tk.StringVar(value=get_api_key())
    key_shown = tk.BooleanVar(value=False)

    def field(row, label, widget):
        ttk.Label(frm, text=label).grid(row=row, column=0, sticky="w", pady=3)
        widget.grid(row=row, column=1, sticky="ew", pady=3)

    row = 0
    field(row, "Hold hotkey (e.g. ctrl+win)",
          ttk.Entry(frm, textvariable=hotkey_var, width=30))
    ttk.Label(frm, text="Hold, speak, release — types once, already cleaned up").grid(
        row=row, column=0, columnspan=2, sticky="w", padx=(8, 0))
    row += 1

    field(row, "Live hotkey (e.g. ctrl+alt+d)",
          ttk.Entry(frm, textvariable=live_hotkey_var, width=30))
    ttk.Label(frm, text="Tap once (don't hold), then speak — types live as you talk").grid(
        row=row, column=0, columnspan=2, sticky="w", padx=(8, 0))
    row += 1

    field(row, "Language (blank = auto-detect)",
          ttk.Entry(frm, textvariable=lang_var, width=30))
    row += 1

    field(row, "Custom words (comma-separated)",
          ttk.Entry(frm, textvariable=glossary_var, width=30))
    ttk.Label(frm,
              text="Names/terms to keep verbatim (e.g. Razorpay, Lorem Ipsum)").grid(
        row=row, column=0, columnspan=2, sticky="w", padx=(8, 0))
    row += 1

    cleanup_box = ttk.Combobox(frm, textvariable=cleanup_mode_var,
                               state="readonly",
                               values=("off", "correcting", "conservative",
                                       "polish"), width=28)
    field(row, "AI cleanup", cleanup_box)
    ttk.Label(frm,
              text="off=none · correcting=grammar · conservative=verbatim\n"
                   "polish=grammar + sentence structure (Polish button in popup)").grid(
        row=row, column=0, columnspan=2, sticky="w", padx=(8, 0))
    row += 1

    polish_model_box = ttk.Combobox(frm, textvariable=polish_model_var,
                                    state="readonly",
                                    values=("openai/gpt-oss-120b",
                                            "openai/gpt-oss-20b",
                                            "qwen/qwen3.6-27b"), width=28)
    field(row, "Polish model (Polish button)", polish_model_box)
    ttk.Label(frm,
              text="gpt-oss-120b = strongest · gpt-oss-20b = fast\n"
                   "qwen3.6-27b = balanced").grid(
        row=row, column=0, columnspan=2, sticky="w", padx=(8, 0))
    row += 1

    overlay_chk = ttk.Checkbutton(frm, variable=overlay_var)
    field(row, "Live indicator (waveform near cursor)", overlay_chk)
    row += 1

    tone_chk = ttk.Checkbutton(frm, variable=app_tone_var)
    field(row, "Match tone of the app being typed into", tone_chk)
    row += 1

    field(row, "Slice length (seconds, 2-6; lower = snappier)",
          ttk.Entry(frm, textvariable=slice_var, width=30))
    row += 1

    key_entry = ttk.Entry(frm, textvariable=key_var, width=30, show="*")
    field(row, "Groq API key (Windows Credential Locker)" if IS_WINDOWS
          else "Groq API key (system keyring)", key_entry)

    def _toggle_key():
        key_shown.set(not key_shown.get())
        key_entry.config(show="" if key_shown.get() else "*")

    show_chk = ttk.Checkbutton(frm, text="Show key", variable=key_shown,
                               command=_toggle_key)
    show_chk.grid(row=row, column=1, sticky="w", pady=(0, 4))
    row += 1

    autostart_chk = ttk.Checkbutton(frm, variable=autostart_var)
    field(row, "Start with Windows" if IS_WINDOWS else "Start on login",
          autostart_chk)
    row += 1

    def _save():
        hotkey = hotkey_var.get().strip().lower()
        live_hotkey = live_hotkey_var.get().strip().lower()
        if not hotkey or not live_hotkey:
            messagebox.showerror("Settings", "Neither hotkey can be empty.")
            return
        if _normalize_hotkey(hotkey) == _normalize_hotkey(live_hotkey):
            messagebox.showerror(
                "Settings", "Hold hotkey and Live hotkey must be different.")
            return
        for label, hk in (("Hold hotkey", hotkey), ("Live hotkey", live_hotkey)):
            conflict = _hotkey_conflict(hk)
            if conflict:
                messagebox.showerror(
                    "Settings",
                    f"{label} '{hk}' conflicts with {conflict}. Pick another.")
                return
        key = key_var.get().strip()
        if key:
            try:
                set_api_key(key)
            except Exception as e:
                messagebox.showerror("Settings", f"Could not save API key: {e}")
                return
        try:
            slice_secs = float(slice_var.get().strip())
            if not 2.0 <= slice_secs <= 6.0:
                raise ValueError
        except ValueError:
            messagebox.showerror("Settings", "Slice length must be a number from 2 to 6.")
            return
        updated = type(settings)(**{
            **asdict(settings),
            "hotkey": hotkey,
            "live_hotkey": live_hotkey,
            "language": lang_var.get().strip() or None,
            "cleanup_model": DEFAULT_CLEANUP_MODEL
            if cleanup_mode_var.get() != "off" else None,
            "cleanup_mode": cleanup_mode_var.get()
            if cleanup_mode_var.get() != "off" else "correcting",
            "polish_model": polish_model_var.get()
            if cleanup_mode_var.get() != "off" else None,
            "autostart": autostart_var.get(),
            "overlay": overlay_var.get(),
            "app_tone": app_tone_var.get(),
            "slice_secs": slice_secs,
            "glossary": [t.strip() for t in glossary_var.get().split(",") if t.strip()],
        })
        save_settings(updated)
        if on_save:
            try:
                on_save(updated)
            except Exception as e:
                log.error("post-save hook failed: %s", e)
        root.destroy()

    btns = ttk.Frame(frm)
    btns.grid(row=row, column=0, columnspan=2, pady=12)
    ttk.Button(btns, text="Cancel", command=root.destroy).pack(side="left", padx=6)
    ttk.Button(btns, text="Save", command=_save).pack(side="left", padx=6)

    root.mainloop()
    return True