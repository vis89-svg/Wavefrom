"""Waveform — production entrypoint.

Commands:
  transcribe <file.wav>   One-shot file transcription (diagnostics)
  dictate                 Run the desktop app (tray + hotkey + settings)
  --version               Print version
"""
from __future__ import annotations

import argparse
import ctypes
import json
import logging
import logging.handlers
import os
import sys
import threading
import time
import traceback
from dataclasses import fields
from pathlib import Path

from dotenv import load_dotenv

try:
    import sentry_sdk
    _HAS_SENTRY = True
except ImportError:
    sentry_sdk = None
    _HAS_SENTRY = False

from src.cleanup import CleanupClient
from src.config import (DEFAULT_CLEANUP_MODEL, ENV_PATH, LOGS_DIR, Settings,
                        autostart_enabled, autostart_set,
                        get_api_key, load_settings, save_settings,
                        validate)
from src.hotkey_backend import keyboard
from src.inject import TextInjector
from src.local_engine import LocalWhisperEngine
from src.notify import toast as toast_win
from src.platform_utils import IS_LINUX, IS_WINDOWS, is_wayland
from src.platform_utils import prefer_xwayland_for_qt

prefer_xwayland_for_qt()  # before any QApplication exists
from src.single_instance import acquire as acquire_mutex
from src.streaming import DictationEngine
from src.transcribe import TranscriptionClient
from src.ui.tray_qt import TrayIcon
from src.version import APP_ID, APP_NAME, VERSION

LOGS_DIR.mkdir(exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[
        *([logging.StreamHandler(sys.stdout)] if sys.stdout is not None else []),
        logging.handlers.RotatingFileHandler(
            LOGS_DIR / "dictation.log", maxBytes=1_000_000, backupCount=3,
            encoding="utf-8",  # dictated text can hold any character
        ),
    ],
)
log = logging.getLogger("main")


def init_sentry() -> None:
    """Opt-in crash reporting: no-ops unless SENTRY_DSN is set in .env."""
    if not _HAS_SENTRY:
        return
    load_dotenv(ENV_PATH)
    dsn = os.getenv("SENTRY_DSN", "").strip()
    if not dsn:
        return
    try:
        sentry_sdk.init(dsn=dsn, traces_sample_rate=0, release=VERSION)
        log.info("Sentry crash reporting enabled")
    except Exception as e:
        log.debug("Sentry init failed: %s", e)


def install_crash_hook() -> None:
    def hook(exc_type, exc, tb) -> None:
        msg = "".join(traceback.format_exception(exc_type, exc, tb))
        log.critical("Unhandled exception:\n%s", msg)
        if _HAS_SENTRY:
            try:
                sentry_sdk.capture_exception(exc)
            except Exception:
                pass
        try:
            toast_win(f"{APP_NAME} error", f"{exc_type.__name__}: {exc}")
        except Exception:
            pass

    sys.excepthook = hook
    threading.excepthook = lambda args: hook(args.exc_type, args.exc_value, args.exc_traceback)


# ---------------------------------------------------------------- commands
def _cmd_transcribe(args: argparse.Namespace) -> int:
    settings = load_settings()
    api_key = get_api_key()
    problems = validate(settings, api_key)
    if problems:
        log.error(problems[0])
        return 1
    client = TranscriptionClient(api_key, model=settings.whisper_model)
    try:
        text = client.transcribe_file(args.file, language=settings.language)
    except Exception as e:
        log.error("Transcription failed: %s", e)
        return 1
    if args.json:
        print(json.dumps({"text": text}))
    else:
        print(text)
    return 0


def _cmd_dictate(args: argparse.Namespace) -> int:
    if IS_LINUX:
        from src import linux_input
        problem = linux_input.permission_problem()
        if problem:
            log.warning("%s (session: %s)", problem,
                        "Wayland" if is_wayland() else "X11")
            if is_wayland():
                # Without /dev/input + /dev/uinput, Wayland gives an app no
                # global hotkey or typing access at all; tell the user how to
                # fix it instead of silently doing nothing.
                toast_win(APP_NAME, "Dictation needs keyboard access. Run: "
                          "sudo usermod -aG input $USER  then log out and "
                          "back in.")
        else:
            log.info("Kernel keyboard access OK (hotkeys via evdev, typing "
                     "via uinput)")
    settings = load_settings()
    if args.skip_cleanup:
        settings.cleanup_model = None
    if args.local:
        settings.local_engine = True
    if args.no_tray:
        settings.tray = False
    if args.no_toasts:
        settings.toasts = False

    if not acquire_mutex(APP_ID):
        _close_splash()
        from src.single_instance import ask_running_to_show
        if ask_running_to_show(APP_ID):
            log.info("Already running: asked it to show its window.")
            return 0
        toast_win(APP_NAME, "Already running (check the tray icon).")
        log.warning("Another instance is already running; exiting.")
        return 0

    api_key = get_api_key()
    if validate(settings, api_key) and not args.local:
        log.warning("No API key configured; will prompt at settings.")

    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication(sys.argv)
    from PySide6.QtCore import QTimer
    QTimer.singleShot(0, _close_splash)  # first window is up: drop the splash
    from src.ui.theme import app_icon, load_fonts
    app.setWindowIcon(app_icon())  # clay tile on every window and dialog
    family = load_fonts()  # bundled Inter; falls back to the system font
    if family:
        from PySide6.QtGui import QFont
        app.setFont(QFont(family, 10))
    else:
        log.warning("Bundled Inter font not found; using the system font")

    # No password: the app opens straight away. The name is asked once.
    from src.auth import clean_name, legacy_name
    display_name = clean_name(settings.user_name) or legacy_name()
    if not display_name:
        from src.ui.login_window import ask_name
        display_name = ask_name()
        if not display_name:
            log.info("Name screen closed; exiting.")
            return 0
    if settings.user_name != display_name:
        settings.user_name = display_name
        try:
            save_settings(settings)
        except Exception as e:
            log.warning("Could not save the name: %s", e)

    return _run_app(settings, api_key, inject=not args.no_inject, app=app,
                    display_name=display_name)


# ------------------------------------------------------------------- app
def _build_pipeline(settings: Settings, api_key: str, inject: bool):
    from src.parakeet_engine import get_engine as get_parakeet, is_parakeet
    # With Groq switched off, nothing below may create a Groq client: speech
    # always runs locally and there is no cleanup/fallback.
    groq_on = bool(settings.groq_enabled)
    if not groq_on:
        api_key = ""
    local_model = settings.local_model
    if not groq_on and not settings.local_engine:
        local_model = "parakeet-en"  # cloud engine picked but Groq is off
    if (settings.local_engine or not groq_on) and is_parakeet(local_model):
        # On-device Parakeet: unlimited and offline. While its model loads
        # (or downloads on first run) Groq covers dictation if a key is set.
        fallback = (TranscriptionClient(api_key, model=settings.whisper_model)
                    if api_key else None)
        transcriber = get_parakeet(local_model, fallback=fallback,
                                   # Normal (fast) mode always: Custom-word
                                   # hints force a ~40% slower decoder, so
                                   # Custom words are only fixed up after
                                   # the check (fuzzy_glossary_replace).
                                   hotwords=(),
                                   notify=toast_win if settings.toasts else None)
        log.info("Using on-device Parakeet engine (%s)%s", local_model,
                 "" if groq_on else "; Groq is switched off")
    elif settings.local_engine:
        log.info("Using LOCAL Whisper engine (%s) — offline mode", settings.local_model)
        transcriber = LocalWhisperEngine(settings.local_model,
                                         vad_filter=settings.vad_filter)
    else:
        transcriber = TranscriptionClient(api_key, model=settings.whisper_model)

    cleaner = None
    # Cleanup is one Groq call per dictation, so it stays available with a
    # local engine whenever an API key is configured.
    # Built whenever Groq is usable: the Polish button needs it even when
    # automatic cleanup (settings.cleanup_model) is off.
    if api_key:
        cleaner = CleanupClient(api_key, model=settings.cleanup_model
                                or DEFAULT_CLEANUP_MODEL,
                                mode=settings.cleanup_mode,
                                glossary=settings.glossary,
                                correction_map=settings.correction_map)
    injector = TextInjector() if inject else None
    return transcriber, cleaner, injector


def _normalize_key_name(name: str) -> str:
    """Map the keyboard lib's canonical names to the tokens used in settings.

    The library reports the Windows key as 'windows' (also 'command' on some
    builds, with 'left/right windows' variants), but the hotkey string is
    written as 'win'. Without normalization, hold mode's hotkey match never
    recognizes a Win-based combo. Unnamed events (name can be None) return "".
    """
    n = (name or "").lower()
    if n in ("windows", "command") or n in ("left windows", "right windows"):
        return "win"
    return n


# Virtual key codes for the modifier tokens used in hotkey strings. The
# generic codes (ctrl/alt/shift) reflect either side being held; the Windows
# key has no generic code, so both left and right are checked.
_MOD_VKS = {
    "ctrl": (0x11,),
    "alt": (0x12,),
    "shift": (0x10,),
    "win": (0x5B, 0x5C),
}

if IS_WINDOWS:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)

    def _physically_down(vks) -> bool:
        """True if any of the given virtual-key codes is physically held."""
        return any(_user32.GetAsyncKeyState(vk) & 0x8000 for vk in vks)
else:
    # Linux: translate the same virtual-key codes to modifier token names
    # tracked by the X11 hotkey poller (src/linux_hotkeys.py).
    _VK_TO_MOD_NAMES = {
        0x11: ("ctrl",),
        0x12: ("alt",),
        0x10: ("shift",),
        0x5B: ("win",),
        0x5C: ("win",),
    }

    def _physically_down(vks) -> bool:
        """True if any of the given virtual-key codes is physically held."""
        try:
            from src.linux_hotkeys import physically_down
            return any(physically_down(_VK_TO_MOD_NAMES.get(vk, ()))
                       for vk in vks)
        except Exception:
            return False


class HotkeyController:
    # Ignore a press that lands within this long after a release: when a
    # dictation release blocks the keyboard hook thread while the final text is
    # being typed, the queued key events burst through afterwards and could
    # otherwise re-trigger a spurious capture.
    RELEASE_DEBOUNCE_SECS = 0.25
    # How often the release watchdog polls the physical combo state. It exists
    # so a release is detected even if the keyboard event stream misses it
    # (wedged hook thread, Start menu consuming the Win key-up, callback
    # exception), guaranteeing the recording stops shortly after the user lets
    # go of the hotkey.
    WATCH_POLL_SECS = 0.1

    def __init__(self, mode: str, hotkey: str, on_press, on_release):
        self._mode = mode
        self._hotkey = hotkey
        self._on_press = on_press
        self._on_release = on_release
        self._pressed = set()
        self._blocked = set()
        self._was_active = False
        self._emitted = False
        self._last_release = 0.0
        self._hook = None
        self._hook_mode: str | None = None
        self._watch_evt = threading.Event()
        self._watch_thread: threading.Thread | None = None
        self._register()

    def _parse(self) -> tuple[set[str], str]:
        parts = [p.strip().lower() for p in self._hotkey.split("+")]
        combos = {"ctrl", "alt", "shift", "win"}
        mods = {p for p in parts if p in combos}
        key = parts[-1]
        return mods, key

    def _combo_evt_down(self) -> bool:
        """Is the hotkey combo held per the keyboard event stream?

        Tracks the same keys the hook actually sees (down/up events), so a
        genuine key-up clears it immediately regardless of what GetAsyncKeyState
        thinks. The final token is normally a modifier; a non-modifier final key
        (e.g. ctrl+alt+k) is tracked via the event set since it is a momentary
        tap, not a held modifier.
        """
        mods, key = self._parse()
        if not all(m in self._pressed for m in mods):
            return False
        return key in mods or key in self._pressed

    def _combo_phys_down(self) -> bool:
        """Is every modifier key physically held (GetAsyncKeyState)?

        Physical state can't "stick": the instant the user lets go of a key it
        stops contributing. But it can LAG: because this hook suppresses the Win
        key-down/up, Windows' async key-state table never sees the Win key-up
        and keeps reporting Win as down for a long time. That is exactly why
        press/suppression require BOTH signals while a release only needs
        EITHER of them to clear.
        """
        mods, _ = self._parse()
        return all(_physically_down(_MOD_VKS[m]) for m in mods)

    def _combo_down(self) -> bool:
        """Is the hotkey combo held right now (event AND physical state)?

        The AND means a stuck physical Win can never re-trigger capture or
        swallow the next Ctrl+C / Ctrl+A / Ctrl+X on its own — the event stream
        must also agree the combo is down.
        """
        return self._combo_evt_down() and self._combo_phys_down()

    def _callback(self, evt) -> bool:
        try:
            return self._handle(evt)
        except Exception as e:
            # Never let a single bad event break the hook: log and pass it
            # through so the app and later key events keep working.
            log.warning("Hotkey callback error (event passed through): %s", e)
            return True

    def _handle(self, evt) -> bool:
        name = _normalize_key_name(evt.name)
        if evt.event_type == "down":
            self._pressed.add(name)
        else:
            self._pressed.discard(name)

        active = self._combo_down()
        if self._mode == "hold":
            now = time.monotonic()
            if active:
                if not self._was_active:
                    self._was_active = True
                    if now - self._last_release >= self.RELEASE_DEBOUNCE_SECS:
                        log.info("Hotkey press; watchdog armed")
                        self._on_press()
                        self._emitted = True
                        self._arm_watchdog()
                    else:
                        # The release just finished (queued events bursting
                        # through after the final typing) — ignore this press.
                        self._emitted = False
            else:
                if self._was_active:
                    # Release fires when EITHER the event stream or the physical
                    # state says the combo is up. The physical Win key can stay
                    # stuck "down" for a long time (its suppressed key-up never
                    # reaches the async state table), so the event key-up alone
                    # must be enough to end the recording.
                    if self._emitted:
                        log.info("Hotkey release (event)")
                        self._on_release()
                        self._last_release = now
                    self._emitted = False
                    self._was_active = False
                    # Self-heal: drop any stale/leaked key state now that the
                    # combo is released, so it can never re-activate on the
                    # next plain Ctrl press.
                    self._pressed.clear()
                    self._blocked.clear()
        elif self._mode == "tap":
            if evt.event_type == "down" and active and not self._was_active:
                self._on_press()
        self._was_active = active

        if self._mode != "hold":
            return True

        # Blocking hook: while the hotkey combo is held, suppress every key so
        # the focused app never sees Ctrl+Win (or Ctrl+Win+<key>). Return True
        # (pass-through) for everything else so normal typing is unaffected.
        # Key-down/up pairs are tracked so releasing a suppressed key doesn't
        # leave a stray key-up reaching the app.
        blocked = active
        if blocked and evt.event_type == "down":
            self._blocked.add(name)
        elif evt.event_type == "up" and name in self._blocked:
            self._blocked.discard(name)
            blocked = True
        return not blocked

    def _arm_watchdog(self) -> None:
        """Start (or reuse) the thread that fires the release if the key events
        never do. Only one watchdog runs at a time."""
        if self._watch_thread and self._watch_thread.is_alive():
            return
        self._watch_evt.clear()
        self._watch_thread = threading.Thread(target=self._watchdog_loop,
                                              daemon=True)
        self._watch_thread.start()

    def _watchdog_loop(self) -> None:
        while not self._watch_evt.is_set():
            if not self._emitted:
                # The event path already handled the release (or no press was
                # accepted); nothing left to watch.
                return
            # Release when EITHER the event stream or the physical state
            # clears — same rule as the event path. The physical Win key can
            # stay stuck "down" (its suppressed key-up never reaches the async
            # state table), so the event state alone is sufficient to fire.
            if not self._combo_evt_down() or not self._combo_phys_down():
                log.info("Hotkey release (watchdog)")
                self._on_release()
                self._last_release = time.monotonic()
                self._emitted = False
                self._was_active = False
                self._pressed.clear()
                self._blocked.clear()
                return
            time.sleep(self.WATCH_POLL_SECS)

    def _tap_callback(self) -> None:
        try:
            self._on_press()
        except Exception as e:
            # add_hotkey() calls this directly on the keyboard library's hook
            # thread with no exception guard of its own -- without this, a
            # failure here (e.g. engine.start() raising) vanishes silently.
            log.warning("Live-hotkey callback error: %s", e)

    def _register(self) -> None:
        if self._hook is not None:
            self._unregister()
        if self._mode == "hold":
            self._hook = keyboard.hook(self._callback, suppress=True)
        else:
            self._hook = keyboard.add_hotkey(self._hotkey, self._tap_callback, suppress=True)
        self._hook_mode = self._mode

    def _unregister(self) -> None:
        self._watch_evt.set()
        if self._watch_thread and self._watch_thread.is_alive():
            self._watch_thread.join(timeout=1)
        if self._hook is not None:
            try:
                # Tear down using the mode that actually created this hook,
                # not self._mode — set_mode() already updated self._mode to
                # the NEW mode before calling here, so using it would call
                # unhook() on an add_hotkey() handle (or vice versa), which
                # raises KeyError and leaves the old registration active
                # internally in the `keyboard` library, alongside the new one.
                if self._hook_mode == "hold":
                    keyboard.unhook(self._hook)
                else:
                    keyboard.remove_hotkey(self._hook)
            except Exception:
                pass
            self._hook = None
            self._hook_mode = None

    def set_hotkey(self, hotkey: str) -> None:
        self._hotkey = hotkey
        self._register()

    def stop(self) -> None:
        self._unregister()


def _run_app(settings: Settings, api_key: str, inject: bool = True,
             app=None, display_name: str = "") -> int:
    from PySide6.QtCore import QObject, Qt, QTimer, Signal
    from PySide6.QtWidgets import QApplication

    class _HistoryUpdateBridge(QObject):
        """Marshals DictationEngine's history-update callback (fired from its
        worker thread) onto the Qt GUI thread via a queued connection, so
        MainWindow.refresh_history() -- which touches Qt widgets -- is never
        called cross-thread."""

        updated = Signal()

    if app is None:
        app = QApplication.instance() or QApplication(sys.argv)

    log.info("Starting pipeline...")
    transcriber, cleaner, injector = _build_pipeline(settings, api_key, inject)
    if transcriber is None:
        return 1
    log.info("Pipeline ready; building engine...")
    if settings.use_cloud:
        from src.streaming import warm_up_transcriber
        warm_up_transcriber(transcriber)

    import src.history as history_mod

    overlay = None
    if settings.overlay:
        from src.ui.overlay_qt import OverlayWindow as QtOverlayWindow
        overlay = QtOverlayWindow()
        overlay.set_hotkeys(settings.hotkey, settings.live_hotkey)

    engine = DictationEngine(
        settings, transcriber, cleaner=cleaner, injector=injector,
        notify=toast_win if settings.toasts else None,
        overlay=overlay, history=history_mod,
    )
    history_bridge = _HistoryUpdateBridge()
    engine.on_history_update = history_bridge.updated.emit
    if overlay:
        overlay.set_polish_callback(engine.polish)
        # Polish rewrites text with a Groq LLM: hide it when Groq is off.
        overlay.set_polish_available(bool(cleaner))
        overlay.set_send_callback(engine.send)
        overlay.set_clipboard_callback(engine.copy_to_clipboard)
        overlay.set_stop_callback(engine.stop)
    capture_state = {"on": False}
    tray = None
    current_settings = {"hotkey": settings.hotkey, "live_hotkey": settings.live_hotkey}

    def on_quit() -> None:
        app.quit()

    def on_show_main() -> None:
        if main_win:
            main_win.show()
            main_win.raise_()
            main_win.activateWindow()

    def on_open_settings() -> None:
        if main_win:
            main_win.show()
            main_win.raise_()
            main_win.activateWindow()
            main_win.show_page("Settings")

    def on_settings_saved(new_settings: Settings) -> None:
        current_settings["hotkey"] = new_settings.hotkey
        current_settings["live_hotkey"] = new_settings.live_hotkey
        hold_hotkey.set_hotkey(new_settings.hotkey)
        live_hotkey.set_hotkey(new_settings.live_hotkey)
        for f in fields(Settings):
            setattr(settings, f.name, getattr(new_settings, f.name))
        refresh_clients()
        if dash_page is not None:
            dash_page.set_groq_enabled(new_settings.groq_enabled)
            dash_page.set_fix_count(len(new_settings.correction_map or {}))
            if new_settings.user_name:
                dash_page.set_name(new_settings.user_name)
        apply_autostart(new_settings)
        log.info("Settings saved: hold=%s live=%s",
                 new_settings.hotkey, new_settings.live_hotkey)

    def refresh_clients() -> None:
        """Rebuild the Groq clients from the saved key + current settings.

        The clients are created once at startup; without this, a key pasted
        into Settings (the normal first-run path) only reached the cleanup
        client, and every transcription kept failing with the old empty key
        until the app was restarted.
        """
        key = (get_api_key() or "") if settings.groq_enabled else ""
        if settings.use_cloud and not key:
            engine.set_cleaner_mode(False)
            return
        new_transcriber, new_cleaner, _ = _build_pipeline(settings, key, inject=False)
        engine.set_clients(new_transcriber, new_cleaner)
        if overlay is not None:
            overlay.set_polish_available(bool(new_cleaner))
        if settings.use_cloud:
            from src.streaming import warm_up_transcriber
            warm_up_transcriber(new_transcriber)
        log.info("Speech engine set: %s", "Groq cloud" if settings.use_cloud
                 else "on-device " + getattr(new_transcriber, "_model_key",
                                             settings.local_model))

    def apply_autostart(s: Settings) -> None:
        try:
            if s.autostart != autostart_enabled():
                autostart_set(s.autostart)
                log.info("Autostart %s", "enabled" if s.autostart else "disabled")
        except Exception as e:
            log.warning("Autostart update failed: %s", e)

    def on_remap() -> None:
        on_open_settings()

    if settings.tray:
        tray = TrayIcon(on_quit=on_quit, on_remap=on_open_settings,
                        on_settings=on_open_settings, on_show=on_show_main)
        tray.start()
    engine.set_tray(tray)
    apply_autostart(settings)
    log.info("Engine + tray ready; registering hotkeys...")

    def _capture_thread() -> None:
        log.info("Recording...")
        try:
            engine.capture()
        except Exception as e:
            log.error("Capture error: %s", e)
            engine.stop()
        finally:
            capture_state["on"] = False

    def on_press_hold() -> None:
        if capture_state["on"]:
            log.debug("Ignoring press while already recording")
            return
        capture_state["on"] = True
        if overlay:
            overlay.set_recording_mode("hold")
        if not engine.start(mode="hold"):
            log.debug("Ignoring press while engine is busy finalizing")
            capture_state["on"] = False
            return
        engine.set_hold_active(True)
        threading.Thread(target=_capture_thread, daemon=True).start()

    def on_release_hold() -> None:
        engine.set_hold_active(False)
        engine.stop()

    def on_press_live() -> None:
        if capture_state["on"]:
            log.debug("Ignoring live-hotkey press while already recording")
            return
        capture_state["on"] = True
        if overlay:
            overlay.set_recording_mode("tap")
        if not engine.start(mode="tap"):
            log.debug("Ignoring press while engine is busy finalizing")
            capture_state["on"] = False
            return
        threading.Thread(target=_capture_thread, daemon=True).start()

    if overlay:
        # The hover mic beside the idle dots starts hands-free live typing,
        # exactly like the live hotkey.
        overlay.set_mic_callback(on_press_live)

    hold_hotkey = HotkeyController("hold", current_settings["hotkey"],
                                   on_press_hold, on_release_hold)
    live_hotkey = HotkeyController("tap", current_settings["live_hotkey"],
                                   on_press_live, None)
    log.info("Dictation ready. Hold %s to dictate, or tap %s for live typing.",
             current_settings["hotkey"], current_settings["live_hotkey"])
    if settings.tray:
        toast_win(APP_NAME,
                 f"Ready. Hold {current_settings['hotkey']} or tap "
                 f"{current_settings['live_hotkey']} for live typing.")

    from src.update_check import check_for_updates_async
    check_for_updates_async()

    # First run (or cloud mode without a key) shows the setup walkthrough
    # on its own; the main window opens once it is finished or closed.
    try:
        from src.ui.setup_window import needs_setup
        show_setup = needs_setup(settings.use_cloud, get_api_key())
    except Exception as e:
        log.warning("Setup check failed: %s", e)
        show_setup = settings.use_cloud and not get_api_key()

    # Main app shell window (History + Settings pages)
    main_win = None
    dash_page = None
    try:
        from src.ui.dashboard_page import DashboardPage
        from src.ui.history_page import HistoryPage
        from src.ui.settings_page import SettingsPage
        from src.ui.main_window import MainWindow
        def learn_fixes(fixes) -> None:
            """History > Edit: remember the user's word fixes."""
            merged = dict(settings.correction_map or {})
            for wrong, right in fixes:
                merged[wrong] = right
            settings.correction_map = merged
            from src.config import save_settings
            save_settings(settings)
            if settings_page is not None:
                settings_page.set_word_fixes(merged)
            if dash_page is not None:
                dash_page.set_fix_count(len(merged))
            log.info("Learned %d word fix(es) from an edit", len(fixes))

        settings_page = None
        hist_page = HistoryPage(on_learn=learn_fixes)
        settings_page = SettingsPage(settings, on_save=on_settings_saved)
        dash_page = DashboardPage(display_name=display_name)
        dash_page.set_groq_enabled(settings.groq_enabled)
        dash_page.set_fix_count(len(settings.correction_map or {}))
        main_win = MainWindow(hist_page, settings_page,
                              display_name=display_name,
                              dashboard_page=dash_page)
        if not show_setup:
            main_win.show()
            main_win.raise_()
            main_win.activateWindow()
        history_bridge.updated.connect(
            main_win.refresh_history, Qt.ConnectionType.QueuedConnection)
    except Exception as e:
        log.warning("Failed to build main window: %s", e)
        main_win = None

    # First run (or cloud mode without a key): the setup walkthrough.
    setup_win = None
    if show_setup:
        try:
            from src.ui.setup_window import SetupWindow
            setup_win = SetupWindow(
                settings.hotkey, on_key_saved=refresh_clients,
                local=not settings.use_cloud,
                model_status=lambda: getattr(engine._transcriber, "status", "ready"),
                on_close=on_show_main,
                retry_model=getattr(engine._transcriber, "retry", None),
                skip_welcome=IS_WINDOWS and "--after-install" in sys.argv)
            history_bridge.updated.connect(
                setup_win.note_dictation, Qt.ConnectionType.QueuedConnection)
            QTimer.singleShot(300, lambda: (setup_win.show(), setup_win.raise_(),
                                            setup_win.activateWindow()))
        except Exception as e:
            log.warning("Failed to build setup window: %s", e)
            on_show_main()

    # Launching Waveform again while it runs opens this window instead of
    # only saying "already running". Setup, while open, comes first.
    def on_activate() -> None:
        if setup_win is not None and setup_win.isVisible():
            setup_win.showNormal()
            setup_win.raise_()
            setup_win.activateWindow()
        else:
            if main_win:
                main_win.showNormal()
            on_show_main()

    from src.single_instance import listen_for_show
    listen_for_show(APP_ID, on_activate)

    # Show the dock bar AFTER the main window so it sits on top
    if overlay:
        from PySide6.QtCore import QTimer as _QTimer
        _QTimer.singleShot(100, overlay.start)

    # Graceful shutdown on app quit
    def _cleanup() -> None:
        hold_hotkey.stop()
        live_hotkey.stop()
        engine.stop()
        if tray:
            tray.stop()
        if overlay:
            overlay.stop()
        if main_win:
            main_win.close()

    app.aboutToQuit.connect(_cleanup)

    try:
        app.exec()
    except KeyboardInterrupt:
        pass
    log.info("Exited.")
    return 0


def _close_splash() -> None:
    """Hide the Windows build's silver splash (no-op elsewhere)."""
    if IS_WINDOWS:
        from src.win_install import close_splash
        close_splash()


def main() -> int:
    init_sentry()
    install_crash_hook()
    if IS_WINDOWS and getattr(sys, "frozen", False) and "--uninstall" in sys.argv:
        # Settings > Apps > Uninstall runs "Waveform.exe --uninstall".
        # (Installing is done by Waveform_Installer.exe, src/win_setup.py.)
        from src import win_install
        return win_install.run_uninstall(quiet="--quiet" in sys.argv)
    parser = argparse.ArgumentParser(prog="dictation",
                                     description=f"{APP_NAME} v{VERSION}")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {VERSION}")
    sub = parser.add_subparsers(dest="cmd")

    p = sub.add_parser("transcribe", help="Transcribe a WAV file via Groq")
    p.add_argument("file", type=Path)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_transcribe)

    p = sub.add_parser("dictate", help="Run the dictation app")
    p.add_argument("--no-inject", action="store_true", help="Print instead of typing")
    p.add_argument("--skip-cleanup", action="store_true")
    p.add_argument("--no-tray", action="store_true")
    p.add_argument("--no-toasts", action="store_true")
    p.add_argument("--local", action="store_true", help="Use local faster-whisper")
    p.set_defaults(func=_cmd_dictate)

    args = parser.parse_args()
    if args.cmd is None:
        args.func = _cmd_dictate
        args.no_inject = False
        args.skip_cleanup = False
        args.no_tray = False
        args.no_toasts = False
        args.local = False
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())