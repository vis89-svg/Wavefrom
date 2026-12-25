"""Settings page (PySide6) — replaces the Tkinter settings_dialog.

macOS-style grouped rows (label left, control right) with the same
fields, validation, and save behavior.
Wired into the main_window.py ``QStackedWidget`` as the second page.
"""
from __future__ import annotations

import logging
from dataclasses import asdict
from pathlib import Path
from typing import Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from src.config import DEFAULT_CLEANUP_MODEL
from src.platform_utils import IS_WINDOWS, hotkey_conflict, normalize_hotkey
from src.ui import theme as T
from src.ui.icons import ToggleSwitch
from src.version import APP_NAME

log = logging.getLogger(__name__)

_HOTKEY_CONFLICTS = {
    "ctrl+space": "Windows IME toggle / IDE autocomplete",
    "alt+space": "Windows system menu",
    "win+space": "Windows keyboard-layout switch",
    "ctrl+shift+space": "IDE method-parameter hints",
    "ctrl+alt+del": "Windows Secure Attention (reserved)",
    "win+l": "Windows lock screen (reserved)",
    "win+e": "Windows File Explorer",
    "win+r": "Windows Run dialog",
    "win+d": "Windows show desktop",
}


# (label, local_engine, local_model)
_ENGINE_CHOICES = (
    ("NVIDIA Parakeet · English", True, "parakeet-en"),
    ("NVIDIA Parakeet · multilingual", True, "parakeet-multi"),
    ("Groq cloud · 100 requests a day", False, ""),
)


def _normalize_hotkey(hotkey: str) -> str:
    return normalize_hotkey(hotkey)


def _hotkey_conflict(hotkey: str) -> str | None:
    return hotkey_conflict(hotkey, _HOTKEY_CONFLICTS)


_PAGE_STYLE = f"""
QWidget#settingsPage, QWidget#settingsBody {{ background-color: {T.BG}; }}
QFrame#group {{ background: {T.SURFACE}; border: 1px solid {T.BORDER}; border-radius: 10px; }}
QFrame#divider {{ background: #161616; border: none; }}
QLabel {{ background: transparent; }}
QLineEdit, QComboBox, QPlainTextEdit {{
    background: {T.SURFACE_2}; color: {T.TEXT_SOFT}; border: 1px solid #262626;
    border-radius: 7px; padding: 5px 10px; font: 12.5px '{T.SANS}';
    selection-background-color: {T.ACCENT}; selection-color: {T.ON_ACCENT};
}}
QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus {{ border: 1px solid #5a5a5a; color: {T.TEXT}; }}
QComboBox::drop-down {{ border: none; width: 22px; }}
QComboBox QAbstractItemView {{
    background: {T.SURFACE}; color: {T.TEXT}; border: 1px solid {T.BORDER_STRONG};
    selection-background-color: #1a1a1a; selection-color: {T.TEXT}; outline: none;
}}
QPushButton#saveBtn {{ padding: 8px 26px; }}
{T.BUTTONS}
{T.SCROLLBARS}
"""

_ROW_TITLE = f"color: #e6e6e6; font: 13px '{T.SANS}';"
_ROW_HINT = f"color: #6a6a6a; font: 11.5px '{T.SANS}';"
_GROUP_TITLE = (f"color: {T.TEXT_FAINT}; font: 11px '{T.SANS}'; "
                "letter-spacing: 0.6px;")


class SettingsPage(QWidget):
    """Settings in the macOS style: grouped rows, label left, control right."""

    def __init__(self, settings, on_save: Callable | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("settingsPage")
        self.setStyleSheet(_PAGE_STYLE)
        self._settings = settings
        self._on_save_callback = on_save
        self._build_ui()

    # ── layout helpers ──────────────────────────────────────────────────
    def _group(self, lay: QVBoxLayout, title: str) -> QVBoxLayout:
        head = QLabel(title.upper())
        head.setStyleSheet(_GROUP_TITLE)
        head.setContentsMargins(0, 0, 0, 0)
        lay.addSpacing(26)
        lay.addWidget(head)
        lay.addSpacing(8)
        frame = QFrame()
        frame.setObjectName("group")
        rows = QVBoxLayout(frame)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(0)
        lay.addWidget(frame)
        self._last_group = (head, frame)  # lets a whole group be hidden
        return rows

    def _row(self, rows: QVBoxLayout, title: str, control: QWidget,
             hint: str = "", control_width: int | None = None) -> None:
        if rows.count():
            line = QFrame()
            line.setObjectName("divider")
            line.setFixedHeight(1)
            wrap = QHBoxLayout()
            wrap.setContentsMargins(0, 0, 0, 0)
            wrap.addWidget(line)
            rows.addLayout(wrap)
        row = QWidget()
        h = QHBoxLayout(row)
        h.setContentsMargins(14, 12, 14, 12)
        h.setSpacing(14)
        text = QVBoxLayout()
        text.setSpacing(2)
        t = QLabel(title)
        t.setStyleSheet(_ROW_TITLE)
        text.addWidget(t)
        if hint:
            hl = QLabel(hint)
            hl.setStyleSheet(_ROW_HINT)
            hl.setWordWrap(True)
            hl.setOpenExternalLinks(True)
            text.addWidget(hl)
        h.addLayout(text, stretch=1)
        if control_width:
            control.setFixedWidth(control_width)
        h.addWidget(control, alignment=Qt.AlignmentFlag.AlignVCenter)
        rows.addWidget(row)

    # ── page ────────────────────────────────────────────────────────────
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(36, 30, 24, 20)
        outer.setSpacing(0)

        title = QLabel("Settings")
        title.setStyleSheet(T.heading_style(22, 500))
        outer.addWidget(title)
        outer.addSpacing(5)
        sub = QLabel("Press Save at the bottom to apply changes")
        sub.setStyleSheet(T.label_style(T.TEXT_FAINT, 12))
        outer.addWidget(sub)
        outer.addSpacing(10)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        container = QWidget()
        container.setObjectName("settingsBody")
        lay = QVBoxLayout(container)
        lay.setContentsMargins(0, 0, 12, 0)
        lay.setSpacing(0)

        s = self._settings

        # ── You ──────────────────────────────────────────────────────────
        rows = self._group(lay, "You")
        self._name_edit = QLineEdit(getattr(s, "user_name", "") or "")
        self._name_edit.setPlaceholderText("Your name")
        self._name_edit.setMaxLength(40)
        self._row(rows, "Your name", self._name_edit, "Shown on the Dashboard", 200)

        # ── Dictation ────────────────────────────────────────────────────
        rows = self._group(lay, "Dictation")
        self._hotkey_edit = QLineEdit(s.hotkey)
        self._row(rows, "Hold to dictate", self._hotkey_edit,
                  "Hold the keys, speak, let go", 170)
        self._live_hotkey_edit = QLineEdit(getattr(s, "live_hotkey", "alt+a"))
        self._row(rows, "Hands-free typing", self._live_hotkey_edit,
                  "Press once to start, again to stop. Types live as you talk.", 170)
        self._overlay_chk = ToggleSwitch(bool(getattr(s, "overlay", True)))
        self._row(rows, "Show floating indicator", self._overlay_chk,
                  "The little waveform at the bottom of the screen")
        self._autostart_chk = ToggleSwitch(bool(s.autostart))
        self._row(rows, "Start with Windows" if IS_WINDOWS
                  else "Start on login", self._autostart_chk)

        # ── Recognition ──────────────────────────────────────────────────
        rows = self._group(lay, "Recognition")
        self._engine_combo = QComboBox()
        self._engine_choices = list(_ENGINE_CHOICES)
        current_local = getattr(s, "local_model", "parakeet-en")
        if s.local_engine and current_local not in ("parakeet-en", "parakeet-multi"):
            # A faster-whisper size picked via config/env: keep it selectable.
            self._engine_choices.append(
                (f"Whisper {current_local} · on this computer", True, current_local))
        for label, _local, _model in self._engine_choices:
            self._engine_combo.addItem(label)
        self._engine_combo.setCurrentIndex(self._engine_index(s))
        self._row(rows, "Speech engine", self._engine_combo,
                  self._engine_hint(), 260)
        self._lang_edit = QLineEdit(s.language or "")
        self._lang_edit.setPlaceholderText("auto")
        self._row(rows, "Language", self._lang_edit,
                  "Language code, e.g. en. Leave empty to detect automatically.", 90)
        self._glossary_edit = QLineEdit(", ".join(s.glossary))
        self._glossary_edit.setPlaceholderText("Names, terms…")
        self._row(rows, "Custom words", self._glossary_edit,
                  "Comma-separated names and terms; close misspellings are "
                  "corrected after each dictation (no speed cost)", 240)
        self._slice_edit = QLineEdit(str(getattr(s, "slice_secs", 3.0)))
        self._row(rows, "Live preview interval", self._slice_edit,
                  "Seconds between live updates (2–6). Lower is snappier.", 70)

        # ── Text cleanup (on this computer) ──────────────────────────────
        rows = self._group(lay, "Text cleanup")
        self._post_chk = ToggleSwitch(bool(getattr(s, "post_process", True)))
        self._row(rows, "Check and fix after speaking", self._post_chk,
                  "On: when you stop, the whole recording is checked again for "
                  "missed words (a few seconds). Off: the text you see while "
                  "speaking is final, instantly — but about 1 in 8 words can "
                  "be missed and there is no result box.")
        self._filler_combo = QComboBox()
        self._filler_choices = [
            ("Off", "off"),
            ("Light: uh, um, repeated words", "light"),
            ("Strong: also filler \"you know\" / \"like\"", "strong"),
        ]
        for label, _v in self._filler_choices:
            self._filler_combo.addItem(label)
        level = getattr(s, "filler_level", "light")
        self._filler_combo.setCurrentIndex(
            next((i for i, (_l, v) in enumerate(self._filler_choices) if v == level), 1))
        self._row(rows, "Remove filler words", self._filler_combo,
                  "Runs instantly on this computer and never changes your real words", 300)
        from src.text_rules import format_fixes
        self._fixes_edit = QPlainTextEdit(format_fixes(getattr(s, "correction_map", {})))
        self._fixes_edit.setPlaceholderText("GOG -> Groq\ndetention -> dictation")
        self._fixes_edit.setFixedHeight(96)
        self._row(rows, "Word fixes", self._fixes_edit,
                  "One per line: heard -> meant. Also learned when you fix a "
                  "word in History (Edit).", 300)

        # ── Groq (optional cloud features) ───────────────────────────────
        rows = self._group(lay, "Groq cloud")
        self._groq_chk = ToggleSwitch(bool(getattr(s, "groq_enabled", False)))
        self._row(rows, "Use Groq", self._groq_chk,
                  "Off: everything runs on this computer. On: adds AI cleanup, "
                  "the Polish button and the Groq speech engine (needs a free "
                  "API key; 100 requests a day).")
        self._groq_groups: list = []

        # ── AI cleanup ───────────────────────────────────────────────────
        rows = self._group(lay, "AI cleanup")
        self._groq_groups.append(self._last_group)
        self._cleanup_combo = QComboBox()
        self._cleanup_combo.addItems(["off", "correcting", "conservative", "polish"])
        current_mode = s.cleanup_mode if s.cleanup_model else "off"
        idx = self._cleanup_combo.findText(current_mode)
        if idx >= 0:
            self._cleanup_combo.setCurrentIndex(idx)
        self._row(rows, "Cleanup mode", self._cleanup_combo,
                  "AI cleanup of every dictation (uses 1 Groq request each). "
                  "off = Groq is only used when you press Polish.", 170)
        self._polish_combo = QComboBox()
        self._polish_combo.addItems([
            "openai/gpt-oss-120b",
            "openai/gpt-oss-20b",
            "qwen/qwen3.8-27b",
        ])
        polish_model = getattr(s, "polish_model", "openai/gpt-oss-120b")
        if polish_model:
            idx = self._polish_combo.findText(polish_model)
            if idx >= 0:
                self._polish_combo.setCurrentIndex(idx)
        self._row(rows, "Polish model", self._polish_combo,
                  "Used by the Polish button", 200)
        self._tone_chk = ToggleSwitch(bool(getattr(s, "app_tone", True)))
        self._row(rows, "Match the app's tone", self._tone_chk,
                  "Casual in chat, formal in documents")

        # ── Groq API key ─────────────────────────────────────────────────
        rows = self._group(lay, "Groq API key")
        self._groq_groups.append(self._last_group)
        self._key_edit = QLineEdit()
        self._key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._key_edit.setPlaceholderText("Paste a new key to replace it")
        self._row(rows, "API key", self._key_edit,
                  f'Don\'t have one? <a style="color:{T.ACCENT_HOVER}; '
                  'text-decoration:none" href="https://console.groq.com/keys">'
                  'Get a free key &rarr;</a>', 240)
        self._show_key_chk = ToggleSwitch(False)
        self._show_key_chk.toggled.connect(
            lambda on: self._key_edit.setEchoMode(
                QLineEdit.EchoMode.Normal if on
                else QLineEdit.EchoMode.Password))
        self._row(rows, "Show key", self._show_key_chk)

        self._groq_chk.toggled.connect(self._apply_groq_visibility)
        self._apply_groq_visibility(self._groq_chk.isChecked())

        lay.addSpacing(18)
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self._save_btn = QPushButton("Save")
        self._save_btn.setObjectName("saveBtn")
        self._save_btn.clicked.connect(self._on_save)
        btn_row.addWidget(self._save_btn)
        lay.addLayout(btn_row)
        from src.config import BASE_DIR
        from src.version import build_label
        home = str(Path.home())
        where = str(BASE_DIR)
        where = "~" + where[len(home):] if where.startswith(home) else where
        ver = QLabel(f"{build_label()} · Your data is in {where}")
        ver.setStyleSheet(_ROW_HINT)
        ver.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        ver.setContentsMargins(4, 14, 0, 0)
        lay.addWidget(ver)
        lay.addStretch()

        scroll.setWidget(container)
        outer.addWidget(scroll, stretch=1)

    def set_word_fixes(self, corrections: dict) -> None:
        """Show fixes learned elsewhere (History > Edit), so a later Save
        here doesn't drop them."""
        from src.text_rules import format_fixes
        self._settings.correction_map = dict(corrections)
        self._fixes_edit.setPlainText(format_fixes(corrections))

    def _apply_groq_visibility(self, on: bool) -> None:
        """Groq off: its sections stay visible but dimmed and locked, and
        the Groq engine choice is disabled."""
        from PySide6.QtWidgets import QGraphicsOpacityEffect
        for head, frame in self._groq_groups:
            frame.setEnabled(on)
            for w in (head, frame):
                eff = w.graphicsEffect()
                if not isinstance(eff, QGraphicsOpacityEffect):
                    eff = QGraphicsOpacityEffect(w)
                    w.setGraphicsEffect(eff)
                eff.setOpacity(1.0 if on else 0.35)
        model = self._engine_combo.model()
        for i, (_label, local, _m) in enumerate(self._engine_choices):
            if not local:
                model.item(i).setEnabled(on)
                if not on and self._engine_combo.currentIndex() == i:
                    self._engine_combo.setCurrentIndex(0)

    def _engine_index(self, s) -> int:
        for i, (_label, local, model) in enumerate(self._engine_choices):
            if bool(s.local_engine) == local and (not local or model == s.local_model):
                return i
        return 0

    @staticmethod
    def _engine_hint() -> str:
        try:
            from src.parakeet_engine import model_ready
            ready = model_ready("parakeet-en")
        except Exception:
            ready = False
        return ("Runs on your computer, works offline"
                + ("" if ready else " (downloads about 480 MB once)"))

    def _on_save(self) -> None:
        from src.config import save_settings, set_api_key, get_api_key

        hotkey = self._hotkey_edit.text().strip().lower()
        live_hotkey = self._live_hotkey_edit.text().strip().lower()

        if not hotkey or not live_hotkey:
            QMessageBox.warning(self, "Settings", "Neither hotkey can be empty.")
            return
        if _normalize_hotkey(hotkey) == _normalize_hotkey(live_hotkey):
            QMessageBox.warning(
                self, "Settings", "Hold hotkey and Live hotkey must be different.")
            return
        for label, hk in [("Hold hotkey", hotkey), ("Live hotkey", live_hotkey)]:
            conflict = _hotkey_conflict(hk)
            if conflict:
                QMessageBox.warning(
                    self, "Settings",
                    f"{label} '{hk}' conflicts with {conflict}. Pick another.")
                return

        # Save API key if provided
        key = self._key_edit.text().strip()
        if key:
            try:
                set_api_key(key)
            except Exception as e:
                QMessageBox.critical(self, "Settings",
                                     f"Could not save API key: {e}")
                return

        # Validate slice length
        try:
            slice_secs = float(self._slice_edit.text().strip())
            if not 2.0 <= slice_secs <= 6.0:
                raise ValueError
        except ValueError:
            QMessageBox.warning(
                self, "Settings",
                "Slice length must be a number from 2 to 6.")
            return

        from src.text_rules import parse_fixes
        cleanup_mode = self._cleanup_combo.currentText()
        _label, use_local, local_model = self._engine_choices[
            self._engine_combo.currentIndex()]
        groq_on = self._groq_chk.isChecked()
        if not use_local and not groq_on:
            use_local, local_model = True, "parakeet-en"
        if groq_on and not use_local and not (key or get_api_key()):
            QMessageBox.warning(
                self, "Settings",
                "The Groq engine needs an API key. Add one below, or pick "
                "the on-device engine.")
            return
        updated = type(self._settings)(**{
            **asdict(self._settings),
            "local_engine": use_local,
            "groq_enabled": groq_on,
            "local_model": local_model if use_local else self._settings.local_model,
            "hotkey": hotkey,
            "live_hotkey": live_hotkey,
            "user_name": (" ".join(self._name_edit.text().split())[:40]
                          or getattr(self._settings, "user_name", "")),
            "language": self._lang_edit.text().strip() or None,
            "cleanup_model": (DEFAULT_CLEANUP_MODEL
                              if cleanup_mode != "off" else None),
            "cleanup_mode": (cleanup_mode
                             if cleanup_mode != "off" else "correcting"),
            "polish_model": self._polish_combo.currentText(),
            "post_process": self._post_chk.isChecked(),
            "filler_level": self._filler_choices[
                self._filler_combo.currentIndex()][1],
            "correction_map": parse_fixes(self._fixes_edit.toPlainText()),
            "autostart": self._autostart_chk.isChecked(),
            "overlay": self._overlay_chk.isChecked(),
            "app_tone": self._tone_chk.isChecked(),
            "slice_secs": slice_secs,
            "glossary": [t.strip() for t in
                         self._glossary_edit.text().split(",") if t.strip()],
        })
        save_settings(updated)
        QMessageBox.information(self, "Settings", "Settings saved.")
        if self._on_save_callback:
            try:
                self._on_save_callback(updated)
            except Exception as e:
                log.error("Post-save hook failed: %s", e)
