"""Streaming dictation engine: continuous capture, slice transcription, live merge.

The engine captures mic audio while the hotkey is held, cuts it into fixed
slices (with overlap so Whisper sees stable context), transcribes each slice
on a worker thread, merges it into the committed text via overlap-diff, and
types only the new tail — giving the "text appears as you speak" feel.
"""
from __future__ import annotations

import concurrent.futures
import difflib
import io
import logging
import queue
import threading
import time
import wave
from dataclasses import dataclass

import numpy as np

try:
    import sounddevice as sd
    _SD_IMPORT_ERROR: Exception | None = None
except Exception as _e:  # e.g. PortAudio shared library missing on Linux
    sd = None
    _SD_IMPORT_ERROR = _e

from src.merge import (PUNCT, MIN_REPEAT_WORDS, _norm, apply_disputes,
                       collapse_adjacent_repeats, diff_plan, ensure_period,
                       find_disputed_blocks, is_hallucinated_filler,
                       merge_segments, strip_trailing_repeat, tokenize)
from src.platform_utils import IS_WINDOWS

log = logging.getLogger(__name__)

SLICE_SECS = 3.0
OVERLAP_SECS = 0.8
SILENCE_PERIOD_SECS = 1.5
MAX_SILENCE_SECS = 5.0
MAX_RECORD_SECS = 120.0
MAX_PROMPT_CHARS = 400
# Linux types ~60 characters a second through uinput; longer final text is
# pasted in one go instead (Windows' SendInput is fast enough to type).
PASTE_MIN_CHARS = 60
# Background checking while recording: finished parts at least this often,
# and everything (including the part just spoken) whenever the speaker
# pauses for PAUSE_SECS, so releasing the hotkey leaves almost nothing to do.
PREFETCH_EVERY_SECS = 4.0
PREFETCH_POLL_SECS = 0.3
PAUSE_SECS = 0.4
DROP_RATIO = 0.6  # full pass below this share of slice words = likely dropped audio
MIN_WORDS_FOR_DROP_CHECK = 20
_NOTICE_NO_FOCUS = ("Couldn't type it \u2014 Windows kept focus elsewhere. "
                    "Text copied: press Ctrl+V.") if IS_WINDOWS else (
    "Couldn't type it \u2014 focus stayed elsewhere. "
    "Text copied: press Ctrl+V.")
_NOTICE_PASTE_FAILED = ("Couldn't finish typing. The rest is copied: "
                        "press Ctrl+V to complete it.")
TRIM_PAD_SECS = 0.3  # silence kept around speech when trimming the final pass
_LOW_CONF_LOGPROB = -0.5  # avg_logprob below this marks a decode as uncertain
_NO_SPEECH_PROB_THRESHOLD = 0.6  # Whisper's own "probably not speech" signal
_ECHO_TAIL_WORDS = 15  # how many committed words a prompt echo may repeat
_FULL_PROMPT_ECHO_RATIO = 0.90  # slice ~identical to the whole prompt = echo
_WORKING_STATES = ("transcribing", "cleaning", "updating")
_LEVEL_REPORT_EVERY = 0.1  # seconds between overlay level updates


def _low_conf_words(result) -> set[str]:
    """Normalized words from segments with an uncertain decode (low logprob
    or a high Whisper-reported no-speech probability).

    These are the regions most likely to contain substitutions or
    hallucinations; the reconciliation prompt uses the set to tell the LLM
    which candidate the audio itself thought was shaky.
    """
    low: set[str] = set()
    for seg in getattr(result, "segments", []):
        uncertain = (
            (seg.avg_logprob is not None and seg.avg_logprob < _LOW_CONF_LOGPROB)
            or (seg.no_speech_prob is not None
                and seg.no_speech_prob >= _NO_SPEECH_PROB_THRESHOLD)
        )
        if uncertain:
            low.update(_norm(w) for w in seg.text.split())
    return low


@dataclass
class EngineStatus:
    state: str = "idle"  # idle | recording | transcribing | cleaning | error
    committed_text: str = ""

    def to_dict(self) -> dict:
        return {"state": self.state, "text": self.committed_text}


class DictationEngine:
    def __init__(self, config, transcriber, cleaner=None, injector=None,
                 notify=None, tray=None, local_engine=None, overlay=None,
                 history=None):
        self._config = config
        self._transcriber = transcriber
        self._cleaner = cleaner
        self._injector = injector
        self._notify = notify
        self._tray = tray
        self._local_flag = local_engine
        self._overlay = overlay
        self._history = history
        self.on_history_update = None

        self._slice_q: queue.Queue[bytes | None] = queue.Queue()
        self._committed: list[str] = []
        self._typed_text = ""
        # Live-mode slice text not typed yet because a modifier key was
        # held (typing then would send Alt+letter shortcuts); it is typed
        # with the next slice instead of blocking the worker.
        self._live_pending = ""
        self._typed_context: dict | None = None
        self._typed_chars = 0
        self._full_audio: bytes | None = None
        self._last_disputes: list = []
        self._active = threading.Event()
        self._stop_capture = threading.Event()
        self._busy = threading.Event()
        self._worker: threading.Thread | None = None
        self._status = EngineStatus()
        self._lock = threading.Lock()
        self._pending_period = False
        self._last_level_report = 0.0
        self._hold_active = False
        # Set while no background (pause) check is running; the final pass
        # waits on it instead of racing an in-flight check for the CPU.
        self._prefetch_idle = threading.Event()
        self._prefetch_idle.set()
        # Last state sent to the overlay, and whether the box is showing
        # "Transcribing…" between release and the end of the finish step.
        self._overlay_last = "idle"
        self._finishing = False
        self._mode = getattr(config, "mode", "hold")
        self._target_app = ""

    @property
    def _local(self) -> bool:
        """True when transcription runs on this computer. Derived from the
        current transcriber (it can be swapped at runtime from Settings), so
        Groq-only options are never sent to a local engine."""
        return bool(self._local_flag
                    or getattr(self._transcriber, "is_local", False))

    # ------------------------------------------------------------- lifecycle
    def start(self, mode: str | None = None) -> bool:
        """Begin a dictation. `mode` ("hold" or "tap") governs this session's
        behavior — whether live slice typing is deferred until release
        (hold) or typed as you speak with silence-based auto-stop (tap).
        Two independent hotkeys can each call this with their own fixed
        mode; when omitted (offline callers like dictate_bytes()/tests),
        falls back to the config's mode default.
        """
        if self._busy.is_set():
            log.warning("Engine busy; ignoring start")
            return False
        self._mode = mode or getattr(self._config, "mode", "hold")
        self._busy.set()
        self._stop_capture.clear()
        self._active.set()
        self._pending_period = False
        # Fresh per-dictation state: without this, words from a previous
        # session stay in _committed and leak into the next prompt/merge.
        self._committed = []
        self._typed_text = ""
        self._live_pending = ""
        self._typed_context = None
        self._typed_chars = 0
        self._full_audio = None
        self._last_disputes = []
        self._finishing = False
        # Belt-and-suspenders: in hold mode the engine defers live slice
        # typing for the whole recording even if the controller's
        # set_hold_active(True) lands late. Typing while Ctrl+Win is held
        # would reach the app as shortcuts (no visible text) yet inflate
        # _typed_text — which previously let the final diff backspace far
        # beyond this dictation's own text.
        self._hold_active = self._mode == "hold"
        # Save the foreground window so inject_text/paste_text can restore
        # focus to the target app before typing (the keyboard hook may leave
        # focus on the overlay or tray).
        from src.inject import (foreground_app_name, foreground_window_handle,
                                set_target_hwnd)
        set_target_hwnd(foreground_window_handle())
        self._target_app = foreground_app_name()  # for the dashboard's Top apps
        self._worker = threading.Thread(target=self._worker_loop, daemon=True)
        self._worker.start()
        return True

    def stop(self) -> None:
        self._stop_capture.set()
        # Wait only for the capture loop to exit (recording stopped), not for
        # the worker's finalize/typing pass — that finishes in the background so
        # the hotkey hook thread is never blocked for the whole cleanup.
        if self._active.is_set():
            self._active.wait(timeout=10)

    @property
    def status(self) -> EngineStatus:
        return self._status

    def set_hold_active(self, active: bool) -> None:
        """Record whether the hotkey combo is held (hold mode).

        Event-driven (set by the hotkey controller from key events), so it
        clears the instant the key-up is seen — unlike GetAsyncKeyState, which
        can keep reporting a suppressed Win key as down for a long time. The
        engine defers live slice typing and gate final typing on this flag
        instead of polling the physical modifier state.
        """
        self._hold_active = active

    # ---------------------------------------------------------- capture loop
    def capture(self) -> None:
        """Read mic in a loop, emitting slices of SLICE_SECS + overlap.

        Also retains every frame so the full utterance can be re-transcribed
        on release (chunked, overlap-merged) for an accurate final text.
        In hold mode recording ends only on hotkey release (or MAX_RECORD_SECS);
        in tap mode a long silence auto-stops the capture.
        """
        if sd is None:
            log.error("Microphone capture unavailable: %s "
                      "(on Ubuntu install libportaudio2)", _SD_IMPORT_ERROR)
            self._stop_capture.set()
            raise RuntimeError(f"sounddevice unavailable: {_SD_IMPORT_ERROR}")
        rate = self._config.sample_rate
        hold_mode = self._mode == "hold"
        chunk = int(rate * 0.03)
        buffer: list[np.ndarray] = []
        all_frames: list[np.ndarray] = []
        n_buffer = 0
        slice_secs = float(getattr(self._config, "slice_secs", SLICE_SECS) or SLICE_SECS)
        slice_len = int(rate * slice_secs)
        hold_len = int(rate * (slice_secs + OVERLAP_SECS))
        silence_run = 0
        total = 0
        had_speech = False
        max_len = int(rate * MAX_RECORD_SECS)

        prefetch_stop = self._start_prefetch(all_frames, rate)
        try:
            with sd.InputStream(samplerate=rate, channels=1, dtype="int16",
                                blocksize=chunk) as stream:
                self._overlay_state("recording")
                while not self._stop_capture.is_set() and self._active.is_set():
                    data, _ = stream.read(chunk)
                    buffer.append(data.copy())
                    all_frames.append(data.copy())
                    n_buffer += len(data)
                    total += len(data)

                    silent = _is_silent(data, rate)
                    if silent:
                        silence_run += len(data)
                    else:
                        silence_run = 0
                        had_speech = True
                    self._report_level(data)

                    if had_speech and silence_run > int(rate * SILENCE_PERIOD_SECS) \
                            and not self._pending_period:
                        self._pending_period = True

                    if not hold_mode and had_speech \
                            and silence_run > int(rate * MAX_SILENCE_SECS):
                        self._stop_capture.set()

                    if n_buffer >= slice_len:
                        window = np.concatenate(buffer)
                        if len(window) > hold_len:
                            window = window[-hold_len:]
                        self._slice_q.put(_to_wav(window, rate))
                        buffer = []
                        n_buffer = 0

                    if total > max_len:
                        self._stop_capture.set()

                if buffer and had_speech:
                    self._slice_q.put(_to_wav(np.concatenate(buffer), rate))

        finally:
            # Runs even if the microphone fails mid-recording, so what was
            # recorded is still finished and the box/engine never stay stuck.
            if prefetch_stop is not None:
                prefetch_stop.set()
            if had_speech and all_frames:
                self._full_audio = _to_wav(np.concatenate(all_frames), rate)
            else:
                self._full_audio = None
            self._slice_q.put(None)
            self._active.clear()
            # Show "Transcribing…" the moment recording stops, so the user sees
            # the release was taken even while leftover work runs first. Every
            # way the finish step ends moves the box on (done/idle), and
            # _worker_loop resets it as a last resort.
            if had_speech and self._full_audio is not None and self._post_process():
                self._finishing = True
                self._overlay_state("transcribing", self._status.committed_text)
            else:
                self._overlay_state("idle")

    def _start_prefetch(self, frames: list, rate: int):
        """While recording, keep decoding the finished part of the audio in
        the background (local engine only), so the check after release only
        has the last few seconds left. Returns an Event that stops it."""
        prefetch = getattr(self._transcriber, "prefetch", None)
        if prefetch is None or not self._post_process():
            return None
        stop = threading.Event()
        # Pause checks only in hold mode: in live typing the extra decodes
        # would compete with the live pieces and make them lag.
        at_pauses = self._mode == "hold"

        def last_voiced(snap: list) -> int:
            for i in range(len(snap) - 1, -1, -1):
                if not _is_silent(snap[i], rate):
                    return i
            return -1

        def run() -> None:
            checked_voiced = -1        # last voiced frame covered by a pause check
            last_run = time.monotonic()
            while not stop.wait(PREFETCH_POLL_SECS):
                try:
                    snap = list(frames)
                    if not snap:
                        continue
                    lv = last_voiced(snap)
                    frame_secs = len(snap[-1]) / rate
                    paused = lv >= 0 and (len(snap) - 1 - lv) * frame_secs >= PAUSE_SECS
                    if at_pauses and paused and lv != checked_voiced:
                        include_last = True
                        checked_voiced = lv
                    elif time.monotonic() - last_run >= PREFETCH_EVERY_SECS:
                        include_last = False
                    else:
                        continue
                    # Hotkey released: the final pass is about to start, and
                    # a check now would only fight it for the processor.
                    if stop.is_set() or self._stop_capture.is_set():
                        break
                    last_run = time.monotonic()
                    pcm = trim_silence(np.concatenate(snap), rate)
                    t0 = time.monotonic()
                    self._prefetch_idle.clear()
                    try:
                        n = prefetch(_to_wav(pcm, rate), include_last=include_last)
                    finally:
                        self._prefetch_idle.set()
                    if n:
                        log.info("Checked %d part(s) while recording%s (%.1fs)", n,
                                 " at a pause" if include_last else "",
                                 time.monotonic() - t0)
                except Exception as e:
                    log.debug("Background check failed: %s", e)

        threading.Thread(target=run, daemon=True, name="prefetch").start()
        return stop

    # ------------------------------------------------------------ worker loop
    def _worker_loop(self) -> None:
        try:
            while True:
                try:
                    item = self._slice_q.get(timeout=1.0)
                except queue.Empty:
                    if not self._active.is_set():
                        break
                    continue
                if item is None:
                    break
                if self._skip_late_slice():
                    log.info("Skipped a live piece after release "
                             "(the full check covers it)")
                    continue
                self._process_slice(item)
            self._finalize(self._full_audio)
        finally:
            self._finishing = False
            if self._overlay_last in _WORKING_STATES:
                # Nothing moved the box on (an unexpected failure): never
                # leave it stuck on "Transcribing…".
                log.warning("Box left on %r after finishing; resetting",
                            self._overlay_last)
                self._status.state = "idle"
                self._overlay_state("idle")
                self._notify_tray()
            self._busy.clear()

    def _skip_late_slice(self) -> bool:
        """Hold mode never types live pieces, so once the hotkey is released
        a piece still in the queue only delays the full check that replaces
        it. Skipped only when that check will run (local engine, "Check and
        fix after speaking" on) and earlier pieces already heard speech, so
        the result box and the fallback text are never empty."""
        if self._mode != "hold" or not self._stop_capture.is_set():
            return False
        if not self._post_process() or not self._injector:
            return False
        if getattr(self._transcriber, "prefetch", None) is None:
            return False
        with self._lock:
            return bool(self._committed)

    def _process_slice(self, wav_bytes: bytes) -> None:
        self._status.state = "transcribing"
        self._notify_tray()
        prompt = self._context_prompt()
        kwargs: dict = {"language": self._config.language, "prompt": prompt}
        if not self._local:
            # Verbose gets Whisper's own per-segment no_speech_prob back, so a
            # slice that Whisper itself flags as "probably not speech" (the
            # classic silence/noise hallucination trigger) can be dropped
            # instead of typed.
            kwargs["verbose"] = True
        result = None
        for attempt in range(2):
            try:
                result = self._transcriber.transcribe_bytes(wav_bytes, **kwargs)
                break
            except Exception as e:
                if attempt == 0 and _is_rate_limit(e):
                    delay = _retry_delay(self._transcriber)
                    log.warning("Rate limited; retrying slice in %.1fs", delay)
                    time.sleep(delay)
                    continue
                log.warning("Slice transcription failed: %s", e)
                self._status.state = "error"
                self.notify("Waveform",
                            "Transcription failed. Check rate limits / network.")
                self._notify_tray()
                return
        if result is None:
            return

        if isinstance(result, str):
            text = result
            no_speech_probs: list[float] = []
        else:  # TranscriptResult with confidence metadata
            text = result.text
            no_speech_probs = [s.no_speech_prob for s in result.segments
                               if s.no_speech_prob is not None]

        if text.strip() and no_speech_probs and \
                all(p >= _NO_SPEECH_PROB_THRESHOLD for p in no_speech_probs):
            log.info("Slice flagged as no-speech by Whisper (p>=%.1f); "
                     "ignoring: %r", _NO_SPEECH_PROB_THRESHOLD, text)
            return

        if self._local:
            # optional watermark is handled at display layer in M2+; skip here
            pass

        # Whisper loops a phrase on silence/echo; collapse adjacent repeats
        # before any merge so the loop never becomes committed text.
        text = collapse_adjacent_repeats(text)

        appended = ""
        with self._lock:
            # A transcript that is only words we already sent as the Whisper
            # prompt is the model echoing the prompt back, not new speech.
            # Real speech that merely matches glossary/hint words is NOT an
            # echo — the user legitimately says those words. A transcript
            # that is nothing but a known Whisper hallucination filler (e.g.
            # "Thank you.") is dropped the same way -- only when it's the
            # slice's ENTIRE content, never as part of a real sentence.
            if text.strip() and self._is_prompt_echo(text, prompt):
                log.info("Slice is a prompt echo; ignoring: %r", text)
            elif text.strip() and is_hallucinated_filler(text):
                log.info("Slice looks like a Whisper hallucination filler; "
                         "ignoring: %r", text)
            else:
                old_committed = self._committed
                # 0.4s of audio overlap is only a few words; cap the overlap
                # search so a coincidental longer match can never swallow real
                # content.
                committed, appended = merge_segments(self._committed, text,
                                                     max_overlap=8)
                # The tail to be typed may itself be only prompt words echoed
                # back after the overlap match ("real words" + prompt echo).
                # Anything past the overlap was already covered by committed,
                # so dropping an all-echo tail loses no new speech.
                if appended.strip() and self._is_prompt_echo(appended, prompt):
                    log.info("Slice tail is a prompt echo; dropping: %r",
                             appended)
                    committed = old_committed
                    appended = ""
                elif appended.strip() and is_hallucinated_filler(appended):
                    log.info("Slice tail looks like a Whisper hallucination "
                             "filler; dropping: %r", appended)
                    committed = old_committed
                    appended = ""
                self._committed = committed
                if self._pending_period:
                    self._committed = ensure_period(self._committed)
                    self._pending_period = False
                    appended = (appended + " " if appended else "") + "."
            committed_text = " ".join(self._committed)
        if self._injector and appended:
            if self._hold_active or self._mode == "hold":
                # Hold mode never types slices live: everything is typed at
                # finalize by the early-type, which runs right after the user
                # releases. Typing a slice here — even one transcribed after
                # the release — used to set _typed_text = committed_text,
                # claiming the WHOLE committed text was on screen when only
                # this tail was typed. That made the early-type skip (it saw
                # raw.startswith(typed)) and the final diff skip (to_delete
                # exceeded the session ledger), so most of the dictation never
                # appeared and the screen did not match the corrected text.
                # Deferring keeps _typed_text == "" so the early-type types
                # the full raw text at release, bounded by the ledger.
                log.info("Deferring slice text (%d chars) while hotkey held",
                         len(appended))
            else:
                sep = "" if (not self._typed_text or self._typed_text.endswith(" ")
                             or appended.startswith(" ")) else " "
                if self._live_pending:
                    nxt = "" if (self._live_pending.endswith(" ")
                                 or appended.startswith(" ")) else " "
                    appended = self._live_pending + nxt + appended
                    self._live_pending = ""
                    sep = "" if (not self._typed_text or self._typed_text.endswith(" ")
                                 or appended.startswith(" ")) else " "
                appended = self._fragment_rules(appended)
                if not appended.strip():
                    appended = ""
                if not appended:
                    pass
                elif _modifiers_held():
                    # Don't stall this worker for the inject timeout (that
                    # made every later slice queue up behind it); keep the
                    # text and type it with the next slice. Anything still
                    # pending at the end is reconciled by the final diff,
                    # which only trusts _typed_text.
                    self._live_pending = appended
                    log.info("Modifier key held; holding %d chars for the "
                             "next slice", len(appended))
                elif self._injector.inject_text(sep + appended):
                    self._typed_chars += len(sep + appended)
                    # Track the literal screen text, never the whole committed
                    # text: committed may contain deferred content that is not
                    # on screen, and the final diff must only ever delete what
                    # was actually typed by this session.
                    self._typed_text = self._typed_text + sep + appended
                else:
                    log.error("Slice inject_text timed out; ledger and "
                             "on-screen bookkeeping not advanced for this "
                             "slice's text")
                if appended and not self._live_pending:
                    log.info("Typed slice text (%d chars); session ledger=%d",
                             len(sep + appended), self._typed_chars)
        elif not self._injector:
            # No injection target (offline/eval): keep the bookkeeping text
            # aligned with committed so status/finalize stay consistent.
            self._typed_text = committed_text
        self._status.committed_text = committed_text
        if self._active.is_set():
            self._status.state = "recording"
        else:
            # A piece finished after release: keep "Transcribing…" up rather
            # than flashing the box back to idle before the final check.
            self._status.state = "transcribing" if self._finishing else "idle"
        self._overlay_state(self._status.state, committed_text)
        self._notify_tray()

    def _is_prompt_echo(self, text: str, prompt: str | None) -> bool:
        """True when `text` is Whisper echoing prompt content back, not speech.

        Two signals:
          1. The whole text appears contiguously in the last committed words —
             a re-decode returned nothing new (the overlap the merge would
             otherwise deduplicate). Scattered word re-use is real speech and
             is kept, because dropping it loses the new words mixed in.
          2. The text is (almost) identical to the whole prompt (domain hint +
             glossary + committed tail) — silence-induced regurgitation. The
             prompt must be reasonably long and the text long enough that a
             high ratio is a genuine echo, never a short glossary phrase.
        Glossary/hint words by themselves are never an echo: the user speaks
        them for real, so matching them must not drop dictation.
        """
        tokens = tokenize(text)
        if not tokens:
            return True
        tail = tokenize(" ".join(self._committed[-_ECHO_TAIL_WORDS:]))
        if _is_contiguous_run(tokens, tail):
            return True
        if prompt:
            p = tokenize(prompt)
            if (len(tokens) >= 5 and len(p) >= 6 and
                    difflib.SequenceMatcher(None, tokens, p).ratio()
                    >= _FULL_PROMPT_ECHO_RATIO):
                return True
        return False


    # -------------------------------------------------------------- overlay
    def set_overlay(self, overlay) -> None:
        self._overlay = overlay

    def _overlay_state(self, state: str, text: str = "") -> None:
        self._overlay_last = state
        if not self._overlay:
            return
        try:
            self._overlay.set_state(state, text)
        except Exception as e:
            log.debug("Overlay update failed: %s", e)

    def _report_level(self, data: np.ndarray) -> None:
        """Throttled mic-level feed for the overlay waveform."""
        if not self._overlay:
            return
        now = time.monotonic()
        if now - self._last_level_report < _LEVEL_REPORT_EVERY:
            return
        self._last_level_report = now
        rms = np.sqrt(np.mean(np.square(data.astype(np.float32) / 32768.0)))
        db = 20.0 * np.log10(max(rms, 1e-8))
        try:
            self._overlay.set_level(float(max(db, -70.0)))
        except Exception as e:
            log.debug("Overlay level update failed: %s", e)

    def _app_hint(self) -> str | None:
        """Foreground window title for the cleanup tone hint ("" = no hint)."""
        if not getattr(self._config, "app_tone", True):
            return ""
        try:
            from src.inject import foreground_window_title
            title = foreground_window_title().strip()
        except Exception as e:
            log.debug("Could not read foreground window title: %s", e)
            return ""
        if not title or len(title) > 60:
            return ""
        lowered = title.lower()
        if any(tok in lowered for tok in ("dictat", "settings", "voiceflow", "waveform")):
            return ""
        return title

    def _context_matches(self, baseline: dict, now: dict) -> tuple[bool, bool]:
        """Compare two capture_typing_context() snapshots.

        Returns (window_ok, caret_ok). window_ok is False when focus moved to
        a different window; caret_ok is False when the caret moved more than
        a couple pixels within the same window. Shared by every point in this
        engine that is about to type or backspace based on a snapshot taken
        before a slow call (LLM cleanup/polish) — never act on a stale one.
        """
        window_ok = now["hwnd"] == baseline["hwnd"]
        caret_ok = True
        if window_ok and baseline["caret"] is not None and now["caret"] is not None:
            bx, by = baseline["caret"]
            nx, ny = now["caret"]
            if nx < bx - 2 or nx > bx + 2 or ny < by - 2 or ny > by + 2:
                caret_ok = False
        return window_ok, caret_ok

    def _finalize(self, wav_bytes: bytes | None) -> None:
        with self._lock:
            raw = " ".join(self._committed)
            typed = self._typed_text
        try:
            self._finalize_impl(wav_bytes, raw, typed)
        except Exception as e:
            # Guarantees the overlay/tray never get orphaned mid-state (e.g.
            # stuck on "Cleaning...") if something unexpected throws partway
            # through finalize — _worker_loop's finally already clears _busy
            # either way, so there's nothing to gain from letting this
            # propagate further than a log line.
            log.exception("Finalize failed unexpectedly: %s", e)
            self._status.state = "idle"
            self._overlay_state("idle")
            self._notify_tray()

    def _finalize_impl(self, wav_bytes: bytes | None, raw: str, typed: str) -> None:
        # Collapse loops/echoes in the streaming text before it is typed, so
        # whatever gets typed first is already as clean as possible.
        raw = strip_trailing_repeat(collapse_adjacent_repeats(raw))

        baseline = None
        pre_cleaned = False
        quick = None
        post = self._post_process()
        auto_clean = self._auto_clean()
        if not post:
            self._finish_quick(wav_bytes, raw, typed)
            return
        if (self._injector and wav_bytes and raw and not self._hold_active
                and not typed):
            # Nothing is on screen yet (hold mode never types live): run the
            # full-audio pass (and cleanup) BEFORE typing anything, so the
            # very first text the user sees is already the accurate one,
            # typed once, instead of the slice draft visibly swapped out.
            self._wait_hold_release()
            from src.inject import capture_typing_context
            baseline = capture_typing_context()
            quick_base = self._pick_final(self._full_pass(wav_bytes), raw)
            quick_base = strip_trailing_repeat(collapse_adjacent_repeats(quick_base))
            if quick_base[-1] not in PUNCT:
                quick_base += "."
            quick_base = self._apply_corrections(quick_base)

            quick = quick_base
            if auto_clean:
                self._status.state = "cleaning"
                self._overlay_state("cleaning", self._status.committed_text)
                self._notify_tray()
                try:
                    quick = self._cleaner.clean(quick_base, app_hint=self._app_hint())
                except Exception as e:
                    log.warning("Pre-type cleanup failed, using raw: %s", e)
                    quick = quick_base
            if not quick or not quick.strip():
                quick = quick_base
            elif quick[-1] not in PUNCT:
                quick += "."

            now = capture_typing_context()
            window_ok, caret_ok = self._context_matches(baseline, now)
            typed_ok = False
            if window_ok and caret_ok:
                self._overlay_state("updating", self._status.committed_text)
                typed_ok = self._put_text(quick)
                if not typed_ok:
                    log.error("Pre-type failed (%s)", "Windows kept focus elsewhere"
                              if IS_WINDOWS else "focus stayed elsewhere")
                    self._injector_copy(quick)
                    self._notice(_NOTICE_NO_FOCUS)
            else:
                self._notice(self._skip_reason(window_ok, caret_ok))
            if typed_ok:
                typed = quick
                self._typed_chars = len(quick)
                log.info("Pre-typed %s text (%d chars)",
                         "cleaned" if auto_clean else "checked", len(quick))
            else:
                # Focus/caret moved during the cleanup call: don't type stale
                # text into a window the user may have left. The cleaned text
                # still lands in the review panel (Polish/Send/Clipboard) via
                # committed_text below, so nothing is lost.
                log.warning("Pre-type skipped (window=%s caret=%s); text kept "
                            "in review panel only", window_ok, caret_ok)
                typed = ""
                self._typed_chars = 0
            pre_cleaned = True

        elif self._injector and wav_bytes and raw and not self._hold_active:
            from src.inject import capture_typing_context
            # Snapshot where the caret/focus is now; the final correction may
            # only touch this window/position seconds later (after the full
            # re-transcription + cleanup).
            baseline = capture_typing_context()
            # Type the streaming transcript now so text appears immediately
            # instead of after the expensive full re-transcription + cleanup.
            # Verbatim (no period) so the final diff_plan baseline matches the
            # proven tap-mode path; the passes below refine it via diff.
            if raw.startswith(typed):
                tail = raw[len(typed):]
            elif not typed:
                tail = raw
            else:
                tail = ""  # can't cleanly append; the final diff reconciles
            if tail:
                try:
                    ok = self._injector.inject_text(tail)
                except Exception as e:
                    log.warning("Early finalize typing failed: %s", e)
                    ok = False
                if ok:
                    self._typed_chars += len(tail)
                    typed = raw
                else:
                    log.error("Early-type inject_text did not complete; "
                             "ledger and on-screen bookkeeping not advanced")
            log.info("Early-type: typed=%d raw=%d tail=%d ledger=%d",
                     len(typed), len(raw), len(tail), self._typed_chars)

        if pre_cleaned:
            # `quick` already is the full-pass transcript, cleaned.
            final = quick
        else:
            # The slices are only a live preview: 3s windows give Whisper too
            # little context, and stitching them drops/duplicates words at the
            # seams. The single whole-recording pass replaces them outright.
            final = self._pick_final(
                self._full_pass(wav_bytes) if wav_bytes else "", raw)

            # Final safety net: collapse adjacent loops and drop trailing
            # echoes anywhere in the assembled text before cleanup/typing.
            final = strip_trailing_repeat(collapse_adjacent_repeats(final))

            if not final.strip():
                self._status.state = "idle"
                self._overlay_state("idle")
                self._notify_tray()
                return
            if final[-1] not in PUNCT:
                final += "."

            final = self._apply_corrections(final)

            if auto_clean:
                self._status.state = "cleaning"
                self._overlay_state("cleaning", self._status.committed_text)
                self._notify_tray()
                try:
                    final = self._cleaner.clean(final, app_hint=self._app_hint())
                except Exception as e:
                    log.warning("Cleanup failed, using raw transcript: %s", e)

        if self._injector and wav_bytes:
            # Hold off the final typing while the hotkey is held (e.g. the user
            # already re-pressed for the next dictation while this finalize
            # finishes — typing into a held Ctrl+Win would become shortcuts).
            # This is event-driven, so it clears the instant the key-up is seen
            # instead of waiting out a stuck physical Win key.
            self._wait_hold_release()
            to_delete, to_type = diff_plan(typed, final)
            if to_delete or to_type:
                window_ok = caret_ok = ledger_ok = True
                from src.inject import capture_typing_context
                now = capture_typing_context()
                if baseline is not None:
                    window_ok, caret_ok = self._context_matches(baseline, now)
                if to_delete > self._typed_chars:
                    ledger_ok = False
                log.info("Final correction: raw=%d typed=%d final=%d prefix=%d "
                         "to_delete=%d to_type=%d ledger=%d window=%s caret=%s",
                         len(raw), len(typed), len(final),
                         len(typed) - to_delete, to_delete, len(to_type),
                         self._typed_chars, window_ok, caret_ok)
                if window_ok and caret_ok and ledger_ok:
                    # Visible "don't type" state while the old text is swapped
                    # for the clean one (several seconds on long dictations).
                    self._overlay_state("updating", self._status.committed_text)
                    ok, typed = self._swap_on_screen(typed, final, to_delete,
                                                     to_type, "Correction")
                    if ok:
                        self._typed_context = now
                else:
                    # The screen no longer matches the engine's bookkeeping (focus
                    # moved, caret moved, or the bookkeeping claims more text than
                    # this dictation actually typed). Backspacing now could destroy
                    # pre-existing text (e.g. a previous dictation), so leave the
                    # screen untouched.
                    log.warning("Correction skipped (window=%s caret=%s ledger=%s); "
                                "on-screen text left as-is", window_ok, caret_ok,
                                ledger_ok)
                    self._notice(self._skip_reason(window_ok, caret_ok))
            # `typed` now accurately reflects the actual on-screen text —
            # whether the correction applied, was a no-op, or was skipped.
            # Later on-demand actions (Polish/Send) must diff against this,
            # not committed_text: committed_text may already hold the cleaned
            # text even when the on-screen correction above was skipped, and
            # diffing against the wrong "before" state corrupts the screen
            # (deletes too few/wrong characters, then appends the new tail
            # onto what's left — the polished-and-unpolished-text-mashed-
            # together bug).
            self._typed_text = typed

        self._status.state = "idle"
        self._status.committed_text = final
        self._overlay_state("done", final)
        self._notify_tray()
        log.info("Dictation finalized: %r", final)
        if self._history is not None and final.strip():
            try:
                self._history.record(final, duration=self._speech_secs(wav_bytes),
                                     app=getattr(self, "_target_app", "") or None)
            except Exception as e:
                log.debug("History record failed: %s", e)
            if self.on_history_update:
                try:
                    self.on_history_update()
                except Exception as e:
                    log.debug("History-update callback failed: %s", e)

    def polish(self) -> str | None:
        """On-demand polish of the finalized text (overlay "Polish" button).

        Runs the LLM polish pass over the current final text and replaces the
        on-screen text with the polished version using the same guarded diff as
        _finalize: the foreground window and caret must be unchanged, and the
        deletion is bounded by what this session actually typed. Returns the
        polished text, or None when polish is unavailable, refused, or failed.
        """
        if not self._cleaner:
            log.warning("Polish unavailable: cleanup is disabled")
            return None
        if self._active.is_set() or self._busy.is_set():
            log.info("Polish refused: a dictation is in progress")
            return None
        final = self._status.committed_text
        if not final or not final.strip():
            return None
        on_screen = self._typed_text  # what's ACTUALLY on screen right now —
                                      # committed_text may already be cleaned
                                      # even if a prior correction never made
                                      # it to the screen (guard skip).
        from src.inject import capture_typing_context
        baseline = capture_typing_context()
        self._status.state = "cleaning"
        self._notify_tray()
        try:
            polished = self._cleaner.polish(
                final, app_hint=self._app_hint(),
                model=getattr(self._config, "polish_model", None) or None)
        except Exception as e:
            log.warning("Polish pass failed, keeping cleaned text: %s", e)
            self._status.state = "idle"
            self._notify_tray()
            return None
        if not polished or not polished.strip():
            self._status.state = "idle"
            self._notify_tray()
            return final
        if polished.strip() != final.strip() and polished[-1] not in PUNCT:
            polished += "."
        if self._injector:
            to_delete, to_type = diff_plan(on_screen, polished)
            now = capture_typing_context()
            window_ok, caret_ok = self._context_matches(baseline, now)
            ledger_ok = True
            if to_delete > self._typed_chars:
                ledger_ok = False
            log.info("Polish correction: on_screen=%d polished=%d prefix=%d "
                     "to_delete=%d to_type=%d ledger=%d window=%s caret=%s",
                     len(on_screen), len(polished), len(on_screen) - to_delete,
                     to_delete, len(to_type), self._typed_chars,
                     window_ok, caret_ok)
            if window_ok and caret_ok and ledger_ok:
                ok, self._typed_text = self._swap_on_screen(
                    on_screen, polished, to_delete, to_type, "Polish")
                if ok:
                    self._typed_context = now
            else:
                log.warning("Polish skipped (window=%s caret=%s ledger=%s); "
                            "on-screen text left as-is", window_ok, caret_ok,
                            ledger_ok)
                self._notice(self._skip_reason(window_ok, caret_ok))
        self._status.committed_text = polished
        self._status.state = "idle"
        self._notify_tray()
        log.info("Polished final text: %r", polished)
        return polished

    def send(self) -> str | None:
        """Type the last polished text at the current caret position.

        If the caret is still where the engine last left it (same window,
        same spot), this replaces that on-screen text via a guarded diff --
        same as Polish -- instead of blindly pasting on top of it (which
        doubled the text: the old on-screen copy plus a fresh paste of the
        same content). If the caret has moved to a genuinely different
        window/spot (or no prior on-screen state is known), falls back to a
        plain paste of the full text, since there's nothing of ours there to
        replace. Returns the text typed, or None when no polished text is
        available.
        """
        if not self._cleaner:
            log.warning("Send unavailable: cleanup is disabled")
            return None
        polished = self._status.committed_text
        if not polished or not polished.strip():
            log.info("Send: no polished text yet; run Polish first")
            return None
        if self._injector:
            from src.inject import capture_typing_context
            now = capture_typing_context()
            same_spot = False
            if self._typed_context is not None:
                window_ok, caret_ok = self._context_matches(self._typed_context, now)
                same_spot = window_ok and caret_ok
            if same_spot:
                to_delete, to_type = diff_plan(self._typed_text, polished)
                if to_delete > self._typed_chars:
                    same_spot = False  # bookkeeping doesn't add up; don't backspace blind
            if same_spot:
                ok, self._typed_text = self._swap_on_screen(
                    self._typed_text, polished, to_delete, to_type, "Send")
            else:
                # Somewhere new: nothing of ours to replace, just insert it.
                self._typed_chars = 0
                ok, inserted = self._swap_on_screen("", polished, 0, polished, "Send")
                if ok:
                    self._typed_text = inserted
            if ok:
                self._typed_context = now
                log.info("Send: typed polished text (%d chars)", len(polished))
            else:
                log.warning("Send: text not typed (%d chars)", len(polished))
        self._status.state = "idle"
        self._notify_tray()
        return polished

    def copy_to_clipboard(self) -> str | None:
        """Copy the last polished text to the system clipboard.

        Returns the text copied, or None when no polished text is available.
        """
        if not self._cleaner:
            log.warning("Clipboard unavailable: cleanup is disabled")
            return None
        polished = self._status.committed_text
        if not polished or not polished.strip():
            log.info("Clipboard: no polished text yet")
            return None
        if IS_WINDOWS:
            import pyperclip
            pyperclip.copy(polished)
        else:
            from src import clipboard as clipboard_io
            if not clipboard_io.copy(polished):
                log.warning("Clipboard: copy failed")
                return None
        log.info("Clipboard: copied polished text (%d chars)", len(polished))
        return polished

    def _wait_hold_release(self, timeout: float = 2.0) -> None:
        """Block until the hotkey is released (or a short timeout elapses).

        Event-driven counterpart of the old physical wait_for_modifiers_up:
        typing while the combo is held would reach the app as shortcuts, but
        the physical check could be fooled by a stuck Win key for the whole
        timeout. This polls the engine's hold flag, which the hotkey controller
        clears on the key-up event — normally zero delay.
        """
        deadline = time.monotonic() + timeout
        while self._hold_active and time.monotonic() < deadline:
            time.sleep(0.02)

    # ------------------------------------------------- full-audio transcription
    def _context_prompt(self, tail: int = 15, include_tail: bool = True) -> str | None:
        """Whisper context prompt = domain hint + glossary + last committed words.

        `include_tail=False` leaves out the committed words (used by the
        whole-recording pass, where they aren't "previous" text).

        Whisper uses this to bias recognition toward the right words (e.g.
        "login system" instead of "logging system", or a custom name like
        "Razorpay" instead of a mis-hearing). Kept short — a long prompt can be
        echoed back verbatim, so the user-specific bias (hint + glossary) wins
        over the committed-words tail when the prompt gets too long.
        """
        parts: list[str] = []
        hint = getattr(self._config, "domain_hint", "") or ""
        if hint.strip():
            parts.append(hint.strip())
        seen: set[str] = set()
        terms: list[str] = []
        for t in (getattr(self._config, "glossary", None) or []):
            term = str(t).strip()
            if term and term.lower() not in seen:
                seen.add(term.lower())
                terms.append(term)
        if terms:
            parts.append(" ".join(terms))
        has_tail = include_tail and bool(self._committed)
        if has_tail:
            parts.append(" ".join(self._committed[-tail:]))
        if not parts:
            return None
        prompt = " ".join(parts)
        if len(prompt) > MAX_PROMPT_CHARS and not has_tail:
            cut = prompt[:MAX_PROMPT_CHARS]
            idx = cut.rfind(" ")
            prompt = (cut[:idx] if idx > 0 else cut).strip()
        elif len(prompt) > MAX_PROMPT_CHARS:
            # keep the hint + glossary bias, drop the committed-words tail;
            # if the glossary alone is still too long, trim whole terms.
            head = " ".join(parts[:-1]) if len(parts) > 1 else parts[0]
            if len(head) > MAX_PROMPT_CHARS:
                cut = head[:MAX_PROMPT_CHARS]
                idx = cut.rfind(",")
                if idx > 0:
                    cut = cut[:idx]
                prompt = cut.strip()
            else:
                prompt = head
        return prompt or None

    def _full_pass(self, wav_bytes: bytes) -> str:
        """Accurate transcript of the whole recording ("" on failure).

        Runs the primary decode (plus the optional verify decode and its
        reconciliation). Any failure returns "" so the caller falls back to
        the streaming slice transcript.
        """
        self._status.state = "transcribing"
        self._overlay_state("transcribing", self._status.committed_text)
        self._notify_tray()
        # A pause check still running would decode at the same time as this
        # pass and slow both down; let it finish -- its pieces are cached and
        # usually reused below.
        if not self._prefetch_idle.is_set():
            t0 = time.monotonic()
            self._prefetch_idle.wait(timeout=5.0)
            log.info("Waited %.1fs for the pause check to finish",
                     time.monotonic() - t0)
        try:
            if not self._verify_enabled():
                full_text, _ = self._transcribe_full_audio(wav_bytes)
                return full_text.strip()
            # Primary and verify are independent decodes of the SAME audio,
            # so run them concurrently. A primary failure is fatal to this
            # pass (handled below); a verify failure alone must not discard a
            # good primary result.
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                primary_future = pool.submit(self._transcribe_full_audio, wav_bytes)
                verify_future = pool.submit(self._transcribe_full_audio, wav_bytes,
                                            model=self._verify_model())
                full_text, primary_low = primary_future.result()
                try:
                    verify_text, verify_low = verify_future.result()
                except Exception as e:
                    log.warning("Verify pass failed, using primary: %s", e)
                    verify_text, verify_low = "", set()
            if not full_text.strip():
                return ""
            return self._reconcile(full_text, primary_low,
                                   verify_text, verify_low).strip()
        except Exception as e:
            log.warning("Full-audio transcription failed, using merged slices: %s", e)
            return ""

    # ------------------------------------------------------ on-screen swaps
    def _swap_on_screen(self, on_screen: str, new_text: str, to_delete: int,
                        to_type: str, what: str) -> tuple[bool, str]:
        """Replace the last `to_delete` typed chars with `to_type` as one
        guarded step. Returns (ok, text now actually on screen).

        On failure the screen is never left silently wrong: the missing text
        goes to the clipboard and the overlay says what happened.
        """
        replace = getattr(self._injector, "replace", None)
        if replace is None:  # minimal injector (no atomic swap): two steps
            delete_ok = (not to_delete) or self._injector.delete_chars(to_delete)
            paste_ok = delete_ok and ((not to_type) or self._injector.paste_text(to_type))
            if delete_ok and paste_ok:
                self._typed_chars = max(0, self._typed_chars - to_delete) + len(to_type)
                return True, new_text
            log.error("%s only partially applied (delete_ok=%s paste_ok=%s)",
                      what, delete_ok, paste_ok)
            return False, on_screen
        from src.inject import REPLACE_NO_FOCUS, REPLACE_OK
        outcome = replace(to_delete, to_type)
        if outcome == REPLACE_OK:
            self._typed_chars = max(0, self._typed_chars - to_delete) + len(to_type)
            return True, new_text
        if outcome == REPLACE_NO_FOCUS:
            log.error("%s not typed: %s; clean text copied to the clipboard",
                      what, "Windows kept focus elsewhere"
                      if IS_WINDOWS else "focus stayed elsewhere")
            self._injector_copy(new_text)
            self._notice(_NOTICE_NO_FOCUS)
            return False, on_screen
        # The old text was removed but the new text couldn't be pasted: put
        # exactly the missing part on the clipboard so Ctrl+V completes it.
        log.error("%s: old text removed but the paste failed; missing %d chars "
                  "copied to the clipboard", what, len(to_type))
        self._typed_chars = max(0, self._typed_chars - to_delete)
        self._injector_copy(to_type)
        self._notice(_NOTICE_PASTE_FAILED)
        kept = len(on_screen) - to_delete
        return False, on_screen[:kept] if kept > 0 else ""

    def _injector_copy(self, text: str) -> None:
        copy = getattr(self._injector, "copy_to_clipboard", None)
        if copy is not None and text:
            try:
                copy(text)
            except Exception as e:
                log.warning("Clipboard fallback failed: %s", e)

    @staticmethod
    def _skip_reason(window_ok: bool, caret_ok: bool) -> str:
        if not window_ok:
            return "Not typed \u2014 you switched windows. Use Send or Copy."
        if not caret_ok:
            return "Not typed \u2014 the cursor moved. Use Send or Copy."
        return "Not typed \u2014 the text on screen changed. Use Send or Copy."

    def _notice(self, message: str) -> None:
        """Tell the user why their text didn't land (overlay card, else toast)."""
        overlay = self._overlay
        if overlay is not None and hasattr(overlay, "set_notice"):
            try:
                overlay.set_notice(message)
                return
            except Exception as e:
                log.debug("Overlay notice failed: %s", e)
        self.notify("Waveform", message)

    @staticmethod
    def _speech_secs(wav_bytes: bytes | None) -> float | None:
        """Speaking time of the recording (edge silence trimmed), for WPM."""
        if not wav_bytes:
            return None
        try:
            pcm, rate = pcm_from_wav(wav_bytes)
            return round(len(trim_silence(pcm, rate)) / rate, 2) if rate else None
        except Exception:
            return None

    def _pick_final(self, full: str, raw: str) -> str:
        """Prefer the whole-recording pass, unless it came back far shorter
        than the live slices heard -- a sign Whisper skipped a stretch of
        long audio. The slices then keep the content instead of losing it."""
        full_n, raw_n = len(tokenize(full)), len(tokenize(raw))
        log.info("Full pass: %d words (live slices: %d words)", full_n, raw_n)
        if full and raw_n >= MIN_WORDS_FOR_DROP_CHECK                 and full_n < DROP_RATIO * raw_n:
            log.warning("Full pass looks truncated (%d vs %d words); "
                        "using the live slice transcript", full_n, raw_n)
            return raw
        return full or raw

    def _put_text(self, text: str) -> bool:
        """Insert a whole finished text at the caret: pasted when long (on
        Linux, typing it letter by letter took seconds), typed otherwise."""
        paste = getattr(self._injector, "paste_text", None)
        if (not IS_WINDOWS and paste is not None
                and len(text) >= PASTE_MIN_CHARS):
            t0 = time.monotonic()
            ok = paste(text)
            log.info("Pasted %d chars in %.2fs", len(text), time.monotonic() - t0)
            return ok
        return self._injector.inject_text(text)

    def _filler_level(self) -> str:
        level = getattr(self._config, "filler_level", "light")
        return level if level in ("off", "light", "strong") else "light"

    def _post_process(self) -> bool:
        """Settings > "Check and fix after speaking"."""
        return bool(getattr(self._config, "post_process", True))

    def _auto_clean(self) -> bool:
        """AI cleanup of every dictation (Groq). Off = the cleaner is only
        used by the Polish button."""
        return bool(self._cleaner) and bool(
            getattr(self._config, "cleanup_model", None))

    def _fragment_rules(self, text: str) -> str:
        """Local rules for a live-typed piece (no mid-sentence capitals)."""
        from src.text_rules import clean_fragment
        try:
            return clean_fragment(text, self._filler_level(),
                                  getattr(self._config, "correction_map", None))
        except Exception as e:
            log.warning("Text rules failed on a slice: %s", e)
            return text

    def _apply_corrections(self, text: str) -> str:
        """Local cleanup rules (word-fix list, filler sounds, stutters,
        capitals) + fuzzy glossary fix-ups, before any AI cleanup."""
        from src.text_rules import clean as rules_clean
        try:
            text = rules_clean(text, self._filler_level(),
                               getattr(self._config, "correction_map", None))
        except Exception as e:
            log.warning("Text rules failed: %s", e)
        from src.merge import fuzzy_glossary_replace
        glossary = getattr(self._config, "glossary", None) or []
        return fuzzy_glossary_replace(text, glossary)

    def _finish_quick(self, wav_bytes: bytes | None, raw: str, typed: str) -> None:
        """"Check and fix after speaking" is off: what was heard live is the
        result. Hold mode types it once (with the local rules); live mode
        only types any piece still pending. No re-check, no AI cleanup, no
        result box."""
        if self._injector and wav_bytes and raw and not self._hold_active:
            if not typed:
                self._wait_hold_release()
                text = self._apply_corrections(raw)
                if text and text[-1] not in PUNCT:
                    text += "."
                if text and self._put_text(text):
                    self._typed_chars += len(text)
                    typed = text
                elif text:
                    self._injector_copy(text)
                    self._notice(_NOTICE_NO_FOCUS)
            elif self._live_pending:
                sep = "" if typed.endswith(" ") else " "
                tail = sep + self._live_pending
                self._live_pending = ""
                if self._injector.inject_text(tail):
                    self._typed_chars += len(tail)
                    typed += tail
            self._typed_text = typed
        final = (typed or self._apply_corrections(raw)).strip()
        log.info("Quick finish (no re-check): %d chars", len(final))
        self._status.state = "idle"
        self._status.committed_text = final
        self._overlay_state("idle")
        self._notify_tray()
        if final:
            log.info("Dictation finalized: %r", final)
        if self._history is not None and final:
            try:
                self._history.record(final, duration=self._speech_secs(wav_bytes),
                                     app=getattr(self, "_target_app", "") or None)
            except Exception as e:
                log.debug("History record failed: %s", e)
            if self.on_history_update:
                try:
                    self.on_history_update()
                except Exception as e:
                    log.debug("History-update callback failed: %s", e)

    def _final_model(self) -> str | None:
        return getattr(self._config, "final_model", None) or None

    def _transcribe_full_audio(self, wav_bytes: bytes, model: str | None = None,
                               ) -> tuple[str, set[str]]:
        """One-call transcription of the whole recording.

        Whisper is far more accurate with the whole utterance than with short
        stitched windows (no context loss or seam errors), and recordings are
        capped at MAX_RECORD_SECS, well within the API's file limits. Leading
        and trailing silence is trimmed first, since Whisper tends to
        hallucinate filler ("Thank you.") on silent stretches. Decoded at
        temperature 0 with a hint+glossary prompt only: feeding the streaming
        transcript as "previous text" would show Whisper the END of the
        utterance before its start, a known cause of echoed/invented words.

        Returns (text, low_conf_words). `model` overrides the decode model
        (used by the verify pass); `low_conf_words` holds normalized words
        from segments whose average log probability suggests an uncertain
        decode — useful for adjudicating disagreements.
        """
        pcm, rate = pcm_from_wav(wav_bytes)
        pcm = trim_silence(pcm, rate)
        if len(pcm) == 0:
            return "", set()
        kwargs: dict = {
            "language": self._config.language,
            "prompt": self._context_prompt(include_tail=False),
        }
        if not self._local:
            kwargs["verbose"] = True
            kwargs["temperature"] = 0.0
            final_model = model or self._final_model()
            if final_model:
                kwargs["model"] = final_model
        result = self._transcriber.transcribe_bytes(_to_wav(pcm, rate), **kwargs)
        low_conf: set[str] = set()
        if isinstance(result, str):
            text = result
        else:  # TranscriptResult with confidence metadata
            text = result.text
            low_conf.update(_low_conf_words(result))
        text = strip_trailing_repeat(collapse_adjacent_repeats(text))
        if text.strip() and is_hallucinated_filler(text):
            log.info("Full pass looks like a Whisper hallucination filler; "
                     "ignoring: %r", text)
            text = ""
        return text.strip(), low_conf

    # -------------------------------------------------- verify / reconciliation
    def _verify_enabled(self) -> bool:
        """Verify pass needs a second decode + an LLM to adjudicate disputes."""
        return (bool(getattr(self._config, "verify", False))
                and not self._local
                and self._cleaner is not None)

    def _verify_model(self) -> str:
        verify_model = getattr(self._config, "verify_model", None)
        if verify_model:
            return verify_model
        # The "other" large model relative to whatever the final pass uses.
        primary = (self._final_model()
                   or getattr(self._config, "whisper_model", "") or "")
        if primary == "whisper-large-v3-turbo":
            return "whisper-large-v3"
        return "whisper-large-v3-turbo"

    def _reconcile(self, full_text: str, primary_low: set[str],
                   verify_text: str, verify_low: set[str]) -> str:
        """Cross-check the primary full pass against a second model decode.

        Where the two transcripts substitute different wording for the same
        audio, the cleanup LLM picks the wording that fits the context; the
        chosen candidate is spliced into the primary text. Any failure keeps
        the primary text (never a fabricated third option).

        Takes both decodes already computed (the caller runs the primary and
        verify transcriptions concurrently, since they're independent decodes
        of the same audio — this method only does the comparison/adjudication
        step, which genuinely depends on both being done).
        """
        if not verify_text or not verify_text.strip():
            self._last_disputes = []
            return full_text

        disputes = find_disputed_blocks(full_text, verify_text,
                                        primary_low=primary_low,
                                        verify_low=verify_low)
        self._last_disputes = disputes
        if not disputes:
            return full_text
        log.info("Verify pass found %d disputed block(s)", len(disputes))
        try:
            choices = self._cleaner.reconcile(disputes)
        except Exception as e:
            log.warning("Reconcile failed, keeping primary: %s", e)
            choices = {}
        reconciled = apply_disputes(full_text, disputes, choices)
        if reconciled != full_text:
            log.info("Reconciled %d dispute(s) into final transcript",
                     sum(1 for _ in disputes))
        return reconciled

    def dictate_bytes(self, audio_bytes: bytes) -> str:
        """Offline one-shot dictation of a WAV payload (used by eval/tests).

        Feeds the real capture-slicing + worker + chunked-finalize pipeline and
        returns the final committed text.
        """
        pcm, rate = pcm_from_wav(audio_bytes)
        if len(pcm) == 0:
            return ""
        if not self.start():
            return ""
        for wav in slice_audio(pcm, rate):
            self._slice_q.put(wav)
        self._full_audio = _to_wav(pcm, rate)
        self._slice_q.put(None)
        self._worker.join(timeout=120)
        return self._status.committed_text

    # ------------------------------------------------------------------ misc
    def _notify_tray(self) -> None:
        if self._tray:
            try:
                self._tray.set_state(self._status.state)
            except Exception:
                pass

    def notify(self, title: str, msg: str) -> None:
        if self._notify:
            try:
                self._notify(title, msg)
            except Exception as e:
                log.warning("Toast failed: %s", e)

    def set_tray(self, tray) -> None:
        self._tray = tray

    def set_cleaner_mode(self, enabled: bool) -> None:
        """Enable or disable the LLM cleanup pass at runtime."""
        if enabled and self._transcriber:
            from src.cleanup import CleanupClient
            from src.config import get_api_key, load_settings
            settings = load_settings()
            api_key = get_api_key()
            if api_key and settings.cleanup_model:
                self._cleaner = CleanupClient(
                    api_key, model=settings.cleanup_model,
                    mode=settings.cleanup_mode,
                    glossary=settings.glossary,
                    correction_map=settings.correction_map)
        else:
            self._cleaner = None

    def set_clients(self, transcriber, cleaner) -> None:
        """Swap in freshly built API clients (e.g. after a new API key is
        saved), so the change applies to the next dictation without a
        restart. A dictation already in flight keeps the clients it started
        with; that's harmless since each call reads the attribute anew."""
        self._transcriber = transcriber
        self._cleaner = cleaner


def slice_audio(pcm: np.ndarray, rate: int) -> list[bytes]:
    """Cut a full PCM buffer into the same overlapping slice windows the live
    capture loop emits: a window every SLICE_SECS of new audio, each window
    holding the last SLICE_SECS + OVERLAP_SECS of audio.
    """
    slice_len = int(rate * SLICE_SECS)
    hold_len = int(rate * (SLICE_SECS + OVERLAP_SECS))
    if len(pcm) == 0:
        return []
    out: list[bytes] = []
    i = 0
    while i < len(pcm):
        end = min(i + slice_len, len(pcm))
        window = pcm[max(0, end - hold_len):end]
        out.append(_to_wav(window, rate))
        if end == len(pcm):
            break
        i = end
    return out


def pcm_from_wav(wav_bytes: bytes) -> tuple[np.ndarray, int]:
    """Decode a WAV payload to (mono int16 PCM, sample_rate)."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as w:
        rate = w.getframerate()
        nch = w.getnchannels()
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
        if nch > 1:
            pcm = pcm[::nch]
    return pcm, rate


def _modifiers_held() -> bool:
    """Non-blocking: is Ctrl/Alt/Shift/Win physically held right now?"""
    try:
        from src.inject import modifiers_down
        return bool(modifiers_down())
    except Exception:
        return False


def _is_rate_limit(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    return "ratelimit" in name or "rate limit" in str(exc).lower()


def _retry_delay(transcriber) -> float:
    rl = getattr(transcriber, "last_rate_limit", None)
    if rl and getattr(rl, "retry_after", None):
        return max(float(rl.retry_after), 1.0)
    return 2.0


def _is_silent(data: np.ndarray, rate: int) -> bool:
    if len(data) == 0:
        return True
    rms = np.sqrt(np.mean(np.square(data.astype(np.float32) / 32768.0)))
    db = 20.0 * np.log10(max(rms, 1e-8))
    return db < -40.0


def trim_silence(pcm: np.ndarray, rate: int, frame_secs: float = 0.03,
                 pad_secs: float = TRIM_PAD_SECS) -> np.ndarray:
    """Drop leading/trailing silence (same -40 dB gate as capture), keeping
    `pad_secs` around the speech so word edges aren't clipped. Audio with no
    frame above the gate is returned unchanged rather than emptied.
    """
    frame = max(1, int(rate * frame_secs))
    n = len(pcm) // frame
    if n == 0:
        return pcm
    voiced = [i for i in range(n)
              if not _is_silent(pcm[i * frame:(i + 1) * frame], rate)]
    if not voiced:
        return pcm
    pad = int(rate * pad_secs)
    start = max(0, voiced[0] * frame - pad)
    end = min(len(pcm), (voiced[-1] + 1) * frame + pad)
    return pcm[start:end]


def _to_wav(audio: np.ndarray, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(audio.tobytes())
    return buf.getvalue()


def warm_up_transcriber(transcriber) -> None:
    """Fire a tiny throwaway transcription request in the background right
    after startup.

    The first real dictation of a session has consistently taken ~10-14s
    longer than every one after it (confirmed: not network/DNS/TLS -- all
    under 200ms measured directly -- and not audio device init, also under
    200ms measured directly). Whatever the actual cause (a cold path
    somewhere between this process and Groq's inference, security software
    scrutinizing this process's first outbound connection, etc.), the fix
    that works regardless of the exact cause is the same: pay that one-time
    cost silently at launch, before the user is waiting on it, instead of
    during their first real dictation. Runs on a daemon thread; any failure
    here is harmless and silent -- it's not on the critical path for
    anything.
    """
    def _warm() -> None:
        try:
            silence = np.zeros(int(16000 * 0.3), dtype="int16")
            transcriber.transcribe_bytes(_to_wav(silence, 16000))
            log.debug("Transcriber warm-up request completed")
        except Exception as e:
            log.debug("Transcriber warm-up failed (harmless): %s", e)

    threading.Thread(target=_warm, daemon=True, name="warmup").start()


def _is_contiguous_run(tokens: list[str], tail: list[str]) -> bool:
    """True when the whole `tokens` list appears verbatim inside `tail`.

    The old subsequence test matched scattered words (greedy iterator), so
    real speech that merely reused recently-committed words in a new order
    was dropped as an "echo". Whisper regurgitation is contiguous — only a
    run that covers the entire text and repeats nothing new is an echo.
    """
    if len(tokens) < MIN_REPEAT_WORDS or len(tokens) > len(tail):
        return False
    nt = [_norm(w) for w in tokens]
    ntail = [_norm(w) for w in tail]
    for i in range(len(ntail) - len(nt) + 1):
        if ntail[i:i + len(nt)] == nt:
            return True
    return False