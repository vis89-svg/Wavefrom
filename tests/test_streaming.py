"""Tests for the streaming engine with mocked transcriber + injector."""
import io
import math
import threading
import time
import wave

import numpy as np

import src.streaming as streaming
from src.config import Config
from src.streaming import (DictationEngine, _is_silent, _to_wav, pcm_from_wav,
                           slice_audio)


PRIMARY_FINAL_MODEL = "whisper-large-v3"  # Config().final_model


class FakeTranscriber:
    def __init__(self, map_by_slice):
        self._map = map_by_slice
        self.calls = []
        self.kwargs = []
        self._lock = threading.Lock()
        self._next_idx = 0

    def transcribe_bytes(self, audio_bytes, **kwargs):
        # The engine now runs the primary and verify full-audio passes
        # concurrently, so this must be safe to call from two threads at
        # once. Verify calls always pass an explicit `model=` override
        # (primary/slice calls never do) — routing them to the last map
        # entry, rather than "whichever call happens to arrive first gets
        # the next index", keeps which canned response is primary vs.
        # verify deterministic regardless of thread scheduling. The primary
        # full pass also passes `model=` (the final_model), so only a model
        # other than that one counts as a verify call.
        with self._lock:
            self.calls.append(len(audio_bytes))
            self.kwargs.append(kwargs)
            if kwargs.get("model") not in (None, PRIMARY_FINAL_MODEL):
                return self._map[-1]
            idx = self._next_idx
            self._next_idx += 1
        return self._map[min(idx, len(self._map) - 1)]


class FakeInjector:
    def __init__(self):
        self.parts = []
        self.deleted = 0

    def inject_text(self, text):
        self.parts.append(text)
        return True

    def paste_text(self, text):
        self.parts.append(text)
        return True

    def delete_chars(self, n):
        self.deleted += n
        return True

    @property
    def typed(self):
        out = ""
        for p in self.parts:
            if out and not out.endswith(" ") and not p.startswith(" "):
                out += " "
            out += p
        return out


def make_config():
    return Config(
        groq_api_key="test-key",
        hotkey="ctrl+space",
        sample_rate=16000,
        local_engine=True,
        toasts=False,
        tray=False,
    )


def make_engine(transcriber, injector=None):
    config = make_config()
    engine = DictationEngine(config, transcriber, cleaner=None, injector=injector,
                             notify=None, tray=None, local_engine=None)
    return engine


def test_silence_vs_speech():
    rate = 16000
    assert _is_silent(np.zeros(rate, dtype=np.int16), rate)
    tone = (np.sin(np.arange(rate) / 8) * 8000).astype(np.int16)
    assert not _is_silent(tone, rate)


def test_to_wav_payload():
    rate = 16000
    tone = (np.sin(np.arange(int(rate * 0.1)) / 8) * 5000).astype(np.int16)
    payload = _to_wav(tone, rate)
    assert payload[:4] == b"RIFF"
    import wave
    import io

    with wave.open(io.BytesIO(payload), "rb") as w:
        assert w.getframerate() == rate
        assert w.getnframes() == len(tone)


def test_worker_slices_merge_and_type():
    transcriber = FakeTranscriber([
        "hello world",
        "world this is streaming",
        "this is streaming dictation",
        "hello world this is streaming dictation",   # full pass
    ])
    injector = FakeInjector()
    engine = make_engine(transcriber, injector)

    engine.start()
    engine._full_audio = _to_wav(np.zeros(16000 * 15, dtype=np.int16), 16000)
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine.set_hold_active(False)  # hotkey released
    engine._slice_q.put(None)  # finalize
    engine._worker.join(timeout=5)

    assert engine._committed == ["hello", "world", "this", "is", "streaming", "dictation"]
    typed = injector.typed
    # Hold mode: the checked text is typed once, already final.
    assert injector.parts == ["Hello world this is streaming dictation."]


def test_finalize_full_audio_merges_missed_content():
    # The slice pass never hears "this is streaming"; only the full-audio pass
    # does. The union final text must keep it (no content replacement).
    transcriber = FakeTranscriber([
        "hello world goodbye",
        "hello world this is streaming goodbye",
    ])
    injector = FakeInjector()
    engine = make_engine(transcriber, injector)

    engine.start()
    engine._full_audio = _to_wav(np.zeros(16000 * 15, dtype=np.int16), 16000)
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine.set_hold_active(False)  # hotkey released
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    assert "this is streaming" in engine.status.committed_text
    assert "Hello world this is streaming goodbye." == engine.status.committed_text
    # Typed once, already complete: nothing to delete and retype.
    assert injector.parts == ["Hello world this is streaming goodbye."]
    assert injector.deleted == 0


def test_finalize_cleanup_replaces_text():
    # Cleanup runs BEFORE typing (hold mode, nothing on screen yet), so the
    # cleaned text is typed once. The full-audio pass here finds nothing new
    # (same content, re-cleaned to the same fixed string by FakeCleaner), so
    # no correction/backspacing should happen at all — this is the exact
    # flicker bug being fixed: no more delete-then-retype when nothing changed.
    transcriber = FakeTranscriber(["um hello world"])
    injector = FakeInjector()
    engine = make_engine(transcriber, injector)

    class FakeCleaner:
        def clean(self, raw: str, app_hint: str | None = None) -> str:
            return "hello world, everyone here."

    engine._cleaner = FakeCleaner()
    engine.start()
    engine._full_audio = _to_wav(np.zeros(16000 * 15, dtype=np.int16), 16000)
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine.set_hold_active(False)  # hotkey released
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    assert engine.status.committed_text == "hello world, everyone here."
    assert injector.deleted == 0
    assert injector.parts == ["hello world, everyone here."]


def test_finalize_full_pass_runs_before_pre_type():
    # Long recording + cleaner: the streaming slices miss "this is streaming"
    # (only the full-audio pass hears it). The quick-cleaned text is typed
    # immediately (pre-type), and once the heavy pass genuinely recovers new
    # content, a real correction follows — unlike the no-op case in
    # test_finalize_cleanup_replaces_text, this one SHOULD backspace/retype.
    transcriber = FakeTranscriber([
        "hello world goodbye",                        # slice
        "hello world this is streaming goodbye",      # full-audio chunk
    ])
    injector = FakeInjector()
    engine = make_engine(transcriber, injector)

    class FakeCleaner:
        def clean(self, raw: str, app_hint: str | None = None) -> str:
            return raw.replace("goodbye", "farewell")

    engine._cleaner = FakeCleaner()
    engine.start()
    engine._full_audio = _to_wav(np.zeros(16000 * 15, dtype=np.int16), 16000)
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine.set_hold_active(False)
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    # The full-audio pass runs BEFORE the pre-type, so the first (and only)
    # text typed already contains what the slices missed: no correction.
    assert injector.parts == ["Hello world this is streaming farewell."]
    assert injector.deleted == 0
    assert engine.status.committed_text == "Hello world this is streaming farewell."


def test_slice_failure_records_error_and_notifies():
    class BrokenTranscriber:
        def transcribe_bytes(self, audio_bytes, **kwargs):
            raise RuntimeError("429 rate limited")

    toasts = []

    engine = make_engine(BrokenTranscriber(), None)
    engine._notify = lambda title, msg: toasts.append((title, msg))
    engine.start()
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    assert any("Transcription failed" in msg for _t, msg in toasts)
    # with nothing committed, finalize returns to idle without crashing
    assert engine.status.state == "idle"


def test_slice_retries_once_on_rate_limit(monkeypatch):
    class FlakyTranscriber:
        def __init__(self):
            self.calls = 0

        def transcribe_bytes(self, audio_bytes, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("429 rate limited")
            return "hello world"

    t = FlakyTranscriber()
    engine = make_engine(t, None)
    monkeypatch.setattr("src.streaming.time.sleep", lambda s: None)
    engine.start()
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    assert t.calls == 2
    assert engine._committed == ["hello", "world"]
    assert engine.status.state == "idle"


def test_chunked_final_union_recovers_dropped_sentence():
    # Slices omit "this is a test"; the full-audio chunk has it. The union of
    # both passes must keep it — a dropped sentence is never lost.
    transcriber = FakeTranscriber([
        "hello world",                              # slice 1
        "world goodbye world",                      # slice 2
        "hello world this is a test goodbye world", # full-audio chunk
    ])
    engine = make_engine(transcriber, None)

    engine.start()
    engine._full_audio = _to_wav(np.zeros(16000 * 15, dtype=np.int16), 16000)
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    assert engine.status.committed_text == "Hello world this is a test goodbye world."


def test_full_audio_is_one_call_with_final_model():
    rate = 16000
    transcriber = FakeTranscriber(["hello world this is a test goodbye"])
    engine = make_engine(transcriber, None)
    engine.start()
    engine._full_audio = _to_wav(np.zeros(int(rate * 42), dtype=np.int16), rate)
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    # 42s -> a single whole-recording call: no seams to stitch
    assert len(transcriber.calls) == 1
    assert transcriber.kwargs[0]["model"] == "whisper-large-v3"
    assert transcriber.kwargs[0]["temperature"] == 0.0
    assert engine.status.committed_text == "Hello world this is a test goodbye."


def test_short_recording_still_gets_full_pass():
    # Short dictations used to keep the stitched slice text; the full pass
    # must now replace it regardless of length.
    transcriber = FakeTranscriber(["hello word", "hello world"])
    engine = make_engine(transcriber, None)
    engine.start()
    engine._full_audio = _to_wav(np.zeros(16000 * 3, dtype=np.int16), 16000)
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    assert len(transcriber.calls) == 2
    assert engine.status.committed_text == "Hello world."


def test_trim_silence_keeps_speech_with_padding():
    rate = 16000
    tone = (np.sin(np.arange(rate) / 8) * 8000).astype(np.int16)
    pcm = np.concatenate([np.zeros(rate * 2, dtype=np.int16), tone,
                          np.zeros(rate * 3, dtype=np.int16)])
    out = streaming.trim_silence(pcm, rate)
    pad = int(rate * streaming.TRIM_PAD_SECS)
    assert abs(len(out) - (rate + 2 * pad)) <= int(rate * 0.03) * 2
    # all-silent audio is left alone rather than emptied
    silent = np.zeros(rate, dtype=np.int16)
    assert len(streaming.trim_silence(silent, rate)) == rate


class _FakeStream:
    def __init__(self, chunk, speak_chunks, silent_chunks, resume_speak=0):
        self._chunk = chunk
        self._speak = speak_chunks
        self._silent = silent_chunks
        self._resume = resume_speak

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n):
        if self._speak > 0:
            self._speak -= 1
            return (np.sin(np.arange(n) / 8) * 8000).astype(np.int16), None
        if self._silent > 0:
            self._silent -= 1
            return np.zeros(n, dtype=np.int16), None
        if self._resume > 0:
            self._resume -= 1
            return (np.sin(np.arange(n) / 8) * 8000).astype(np.int16), None
        raise StopIteration


def test_hold_mode_ignores_silence_autostop(monkeypatch):
    rate = 16000
    chunk = int(rate * 0.03)
    engine = make_engine(FakeTranscriber(["hello world"]))
    monkeypatch.setattr("src.streaming.sd.InputStream",
                        lambda **kw: _FakeStream(chunk, speak_chunks=10,
                                                 silent_chunks=120))
    engine.start()
    try:
        engine.capture()
    except StopIteration:
        pass
    # 120 silent chunks (~3.6s) exceeds MAX_SILENCE_SECS, but hold mode must
    # keep recording (only hotkey release / MAX_RECORD_SECS ends capture).
    assert not engine._stop_capture.is_set()


def test_hold_mode_capture_survives_pause_then_resumes(monkeypatch):
    rate = 16000
    chunk = int(rate * 0.03)
    engine = make_engine(FakeTranscriber(["hello world"]))
    # Speak, then ~4s of silence (far beyond SILENCE_PERIOD_SECS), then speak
    # again. Hold mode must still be recording after the resumed speech.
    monkeypatch.setattr("src.streaming.sd.InputStream",
                        lambda **kw: _FakeStream(chunk, speak_chunks=10,
                                                 silent_chunks=134,
                                                 resume_speak=10))
    engine.start()
    try:
        engine.capture()
    except StopIteration:
        pass
    assert not engine._stop_capture.is_set()


def test_pause_period_does_not_drop_post_pause_content():
    # A >1s pause sets _pending_period (a "." is typed at the pause). The
    # resumed speech slice must still be merged and kept — content spoken after
    # the pause is never lost.
    transcriber = FakeTranscriber([
        "",                     # silence during the pause
        "and then more",        # speech resumed after the pause
    ])
    engine = make_engine(transcriber, None)
    engine._committed = ["hello", "world"]
    engine._pending_period = True

    engine._process_slice(_to_wav(np.zeros(1600, dtype=np.int16), 16000))
    engine._process_slice(_to_wav(np.zeros(1600, dtype=np.int16), 16000))

    assert " ".join(engine._committed) == "hello world . and then more"


def test_tap_mode_stops_after_silence(monkeypatch):
    rate = 16000
    chunk = int(rate * 0.03)
    engine = make_engine(FakeTranscriber(["hello world"]))
    engine._config.mode = "tap"
    monkeypatch.setattr("src.streaming.sd.InputStream",
                        lambda **kw: _FakeStream(chunk, speak_chunks=10,
                                                 silent_chunks=200))
    engine.start()
    engine.capture()
    assert engine._stop_capture.is_set()


def test_slice_audio_matches_capture_windows():
    rate = 16000
    pcm = np.zeros(int(rate * 7.0), dtype=np.int16)
    slices = slice_audio(pcm, rate)
    n_expected = math.ceil(7.0 / streaming.SLICE_SECS)
    assert len(slices) == n_expected
    sizes = []
    for s in slices:
        with wave.open(io.BytesIO(s), "rb") as w:
            sizes.append(w.getnframes())
    # first window is SLICE_SECS (no backlog yet); later windows are capped at
    # SLICE_SECS + OVERLAP_SECS of retained audio.
    assert sizes[0] == int(rate * streaming.SLICE_SECS)
    assert sizes[1] == int(rate * (streaming.SLICE_SECS + streaming.OVERLAP_SECS))


def test_pcm_from_wav_roundtrip():
    rate = 16000
    tone = (np.sin(np.arange(1000) / 8) * 5000).astype(np.int16)
    pcm, r = pcm_from_wav(_to_wav(tone, rate))
    assert r == rate
    assert np.array_equal(pcm, tone)


def test_domain_hint_biases_slice_and_full_audio_prompts():
    # The optional domain hint is prepended to the Whisper context prompt for
    # both the per-slice calls and the final full-audio chunk calls.
    transcriber = FakeTranscriber([
        "hello world",                       # slice
        "hello world this is streaming",     # full-audio chunk
    ])
    engine = make_engine(transcriber, None)
    engine._config.domain_hint = "software development"

    engine.start()
    engine._full_audio = _to_wav(np.zeros(16000 * 15, dtype=np.int16), 16000)
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    # slice prompt: hint only (nothing committed yet)
    assert transcriber.kwargs[0]["prompt"] == "software development"
    # full-audio prompt: hint only. The committed words are the END of the
    # utterance, not text preceding it, so they must not bias the full pass.
    assert transcriber.kwargs[1]["prompt"] == "software development"
    assert engine.status.state == "idle"


def test_no_hint_and_empty_committed_omits_prompt():
    transcriber = FakeTranscriber(["hello world"])
    engine = make_engine(transcriber, None)

    engine.start()
    engine._full_audio = _to_wav(np.zeros(16000 * 15, dtype=np.int16), 16000)
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    assert transcriber.kwargs[0]["prompt"] is None


def test_glossary_biases_slice_and_full_audio_prompts():
    transcriber = FakeTranscriber([
        "hello world",                       # slice
        "hello world this is streaming",     # full-audio chunk
    ])
    engine = make_engine(transcriber, None)
    engine._config.domain_hint = "software development"
    engine._config.glossary = ["Razorpay", "Lorem Ipsum"]

    engine.start()
    engine._full_audio = _to_wav(np.zeros(16000 * 15, dtype=np.int16), 16000)
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    for prompt in transcriber.kwargs[0]["prompt"], transcriber.kwargs[1]["prompt"]:
        assert "Razorpay" in prompt
        assert "Lorem Ipsum" in prompt
    # hint comes first, glossary after, then committed words
    assert transcriber.kwargs[0]["prompt"].split(" Razorpay ")[0] == "software development"


def test_prompt_capped_when_glossary_long(monkeypatch):
    from src.streaming import MAX_PROMPT_CHARS

    transcriber = FakeTranscriber(["hello world"])
    engine = make_engine(transcriber, None)
    engine._config.glossary = [f"term{i}" for i in range(100)]
    engine._committed = ["word"] * 50

    prompt = engine._context_prompt()
    assert prompt is not None
    assert len(prompt) <= MAX_PROMPT_CHARS
    # the committed-words tail is dropped before the glossary bias is
    assert "word" not in prompt


class FakeCleaner:
    def __init__(self, choices=None):
        self.choices = choices or {}
        self.reconciled = None

    def clean(self, raw, app_hint: str | None = None):
        return raw

    def reconcile(self, disputes):
        self.reconciled = disputes
        return self.choices


def test_verify_pass_reconciles_substitution():
    # slice: "hello world"; primary full pass mis-hears "four web apps are";
    # verify pass hears "whole app is" and reconciliation picks B.
    transcriber = FakeTranscriber([
        "hello world",                          # slice
        "hello the four web apps are gone",     # primary full chunk
        "hello the whole app is gone",          # verify chunk (alt model)
    ])
    engine = make_engine(transcriber, None)
    engine._config.verify = True
    engine._cleaner = FakeCleaner(choices={0: "B"})

    engine.start()
    engine._full_audio = _to_wav(np.zeros(16000 * 15, dtype=np.int16), 16000)
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    # 3 transcribe calls: slice + primary chunk + verify chunk. Primary and
    # verify now run concurrently, so find the verify call by its distinct
    # model/temperature rather than assuming a fixed arrival index.
    assert len(transcriber.calls) == 3
    verify_calls = [kw for kw in transcriber.kwargs
                    if kw.get("model") == "whisper-large-v3-turbo"]
    assert len(verify_calls) == 1
    assert verify_calls[0]["temperature"] == 0.0
    assert len(engine._last_disputes) == 1
    # reconciled: verify wording chosen, hallucinated "four web apps" gone
    assert "whole app is gone" in engine.status.committed_text
    assert "four web apps" not in engine.status.committed_text


def test_verify_skipped_when_disabled():
    transcriber = FakeTranscriber([
        "hello world",
        "hello the four web apps are gone",
    ])
    engine = make_engine(transcriber, None)
    engine._config.verify = False
    engine._cleaner = FakeCleaner()

    engine.start()
    engine._full_audio = _to_wav(np.zeros(16000 * 15, dtype=np.int16), 16000)
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    assert len(transcriber.calls) == 2  # no verify chunk
    assert engine._last_disputes == []
    assert "four web apps" in engine.status.committed_text


def test_verify_reconcile_failure_keeps_primary():
    # If reconciliation throws, the primary wording must survive untouched.
    transcriber = FakeTranscriber([
        "hello world",
        "hello the four web apps are gone",
        "hello the whole app is gone",
    ])
    engine = make_engine(transcriber, None)
    engine._config.verify = True

    class BoomCleaner:
        def clean(self, raw, app_hint=None):
            return raw

        def reconcile(self, disputes):
            raise RuntimeError("boom")

    engine._cleaner = BoomCleaner()
    engine.start()
    engine._full_audio = _to_wav(np.zeros(16000 * 15, dtype=np.int16), 16000)
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    assert len(engine._last_disputes) == 1
    assert "four web apps" in engine.status.committed_text


# ------------------------------------------------------- echo / past-content leak


def test_start_resets_state_between_dictations():
    # start() must clear all per-dictation state so nothing from a previous
    # session leaks into the next prompt/merge.
    engine = make_engine(FakeTranscriber(["x"]), None)
    engine._committed = ["stale", "words"]
    engine._typed_text = "stale words"
    engine._full_audio = b"old"
    engine._last_disputes = ["old"]
    engine.start()
    assert engine._committed == []
    assert engine._typed_text == ""
    assert engine._full_audio is None
    assert engine._last_disputes == []
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)


def test_two_dictations_do_not_contaminate_each_other():
    # Dictation 2 must never contain words from dictation 1.
    engine = make_engine(FakeTranscriber(["first session words here"]), None)
    engine.start()
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)
    assert " ".join(engine._committed) == "first session words here"

    engine._transcriber = FakeTranscriber(["second session"])
    engine.start()
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)
    assert " ".join(engine._committed) == "second session"
    assert engine.status.committed_text == "Second session."
    assert "first" not in engine.status.committed_text
    assert "session" not in engine.status.committed_text.replace("Second session", "")


def test_prompt_echo_slice_is_not_retyped():
    # A transcript that is only the words we sent as the Whisper prompt is the
    # model echoing the prompt back — nothing new, nothing typed.
    words = ("the quick brown fox jumps over the lazy dog and runs away "
             "into the forest").split()
    engine = make_engine(FakeTranscriber([" ".join(words)]), None)
    engine._committed = list(words)
    engine._typed_text = " ".join(words)

    engine._process_slice(_to_wav(np.zeros(1600, dtype=np.int16), 16000))

    assert engine._committed == list(words)
    assert engine._typed_text == " ".join(words)


def test_slice_tail_that_is_prompt_echo_is_not_typed():
    # "brown fox jumps over" re-covers already-typed words (overlap); the tail
    # "the quick brown fox" is a prompt echo and must not be typed/committed.
    engine = make_engine(FakeTranscriber(
        ["brown fox jumps over the quick brown fox"]), None)
    engine._committed = ["the", "quick", "brown", "fox", "jumps", "over"]
    engine._typed_text = "the quick brown fox jumps over"

    engine._process_slice(_to_wav(np.zeros(1600, dtype=np.int16), 16000))

    assert engine._committed == ["the", "quick", "brown", "fox", "jumps", "over"]
    assert engine._typed_text == "the quick brown fox jumps over"


def test_slice_with_adjacent_loop_is_collapsed():
    # Whisper looping "we are done" back to back must type only one copy.
    injector = FakeInjector()
    engine = make_engine(FakeTranscriber(["we are done we are done"]), injector)
    engine._config.mode = "tap"
    engine._mode = "tap"  # _process_slice() is called directly, bypassing start()

    engine._process_slice(_to_wav(np.zeros(1600, dtype=np.int16), 16000))

    assert " ".join(engine._committed) == "we are done"
    assert injector.typed.strip() == "we are done"


def test_slice_short_stutter_is_preserved():
    # Real 1-2 word stutters are speech, never collapsed or dropped.
    injector = FakeInjector()
    engine = make_engine(FakeTranscriber(["no no no and then we left"]), injector)
    engine._config.mode = "tap"
    engine._mode = "tap"  # _process_slice() is called directly, bypassing start()

    engine._process_slice(_to_wav(np.zeros(1600, dtype=np.int16), 16000))

    assert " ".join(engine._committed) == "no no no and then we left"
    assert injector.typed.strip() == "no no no and then we left"


def test_full_audio_chunk_trailing_echo_is_stripped():
    # A full-audio chunk that ends by echoing its own head must be deduped
    # before it becomes mid-text when chunk windows are stitched.
    transcriber = FakeTranscriber([
        "we go to the store every day we go to the store",
    ])
    engine = make_engine(transcriber, None)
    engine.start()
    engine._full_audio = _to_wav(np.zeros(16000 * 15, dtype=np.int16), 16000)
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    assert engine.status.committed_text == "We go to the store every day."
    assert "we go to the store every day we go to the store" not in (
        engine.status.committed_text)


def test_final_strips_trailing_echo_from_slice_text():
    # A slice-level transcript with a trailing echo survives the slice pass
    # (it is not a subsequence of the empty prompt); the final assembly must
    # strip the echo before typing.
    transcriber = FakeTranscriber([
        "we go to the store every day we go to the store",
    ])
    engine = make_engine(transcriber, None)
    engine.start()
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    assert engine.status.committed_text == "We go to the store every day."


def test_final_collapses_adjacent_loop():
    transcriber = FakeTranscriber([
        "the end is near the end is near",
    ])
    engine = make_engine(transcriber, None)
    engine.start()
    engine._full_audio = _to_wav(np.zeros(16000 * 15, dtype=np.int16), 16000)
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    assert engine.status.committed_text == "The end is near."


def test_modifiers_held_defer_partials_then_final_diff_types_missing_tail():
    # Bug 1 regression: in hold mode the user holds Ctrl+Win for the WHOLE
    # dictation, so every partial is deferred. _typed_text must reflect only
    # what was actually typed; the final diff must type everything missing.
    # (Old code updated _typed_text even when typing was skipped, so the final
    # diff saw no difference and the dictation was lost entirely.)
    transcriber = FakeTranscriber(["hello world", "this is dictation",
                                   "hello world this is dictation"])  # full pass
    injector = FakeInjector()
    engine = make_engine(transcriber, injector)

    engine.set_hold_active(True)
    engine.start()
    # Short audio (<12s) keeps the finalize on the streaming transcript.
    engine._full_audio = _to_wav(np.zeros(16000 * 5, dtype=np.int16), 16000)
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))

    assert injector.parts == []            # nothing typed while modifiers held
    assert engine._typed_text == ""        # bookkeeping matches reality

    # Modifiers released at finalize: the diff must type the whole text.
    engine.set_hold_active(False)
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    assert injector.parts == ["Hello world this is dictation."]


def test_glossary_words_in_speech_are_not_dropped_as_echo():
    # Bug 2 regression: real speech made of glossary terms must NOT be flagged
    # as a "prompt echo". The old guard matched against the WHOLE prompt (hint
    # + glossary + committed tail), silently dropping genuine dictation like
    # "superintendent intimated institution" or "regular feed".
    config = make_config()
    config.glossary = ["superintendent", "intimated", "institution"]
    config.domain_hint = "superintendent intimated institution"
    injector = FakeInjector()
    engine = make_engine(
        FakeTranscriber(["superintendent intimated institution"]), injector)
    engine._config = config
    engine._config.mode = "tap"
    engine._mode = "tap"  # _process_slice() is called directly, bypassing start()
    engine._committed = ["the", "meeting", "is", "at", "ten"]
    engine._typed_text = "the meeting is at ten"

    engine._process_slice(_to_wav(np.zeros(1600, dtype=np.int16), 16000))

    assert engine._committed == ["the", "meeting", "is", "at", "ten",
                                 "superintendent", "intimated", "institution"]
    assert "superintendent intimated institution" in injector.typed


def test_stop_never_started_returns_immediately():
    # Regression: stop() racing ahead of start() used to wait 10s on an event
    # that would never be set, stalling the hotkey hook thread.
    transcriber = FakeTranscriber(["x"])
    engine = make_engine(transcriber, None)
    engine.stop()
    assert engine._stop_capture.is_set()
    assert not engine._active.is_set()


def test_start_refused_while_busy():
    # Regression: a new dictation must never reset _committed/_typed_text while
    # the previous worker is still finalizing.
    transcriber = FakeTranscriber(["x"])
    engine = make_engine(transcriber, None)
    assert engine.start() is True
    assert engine.start() is False
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)
    assert engine.start() is True
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)


def test_finalize_hold_mode_types_checked_text_once():
    # Hold-mode deferral leaves _typed_text empty; finalize runs the full
    # pass first and types the final text once -- no draft, no retype.
    transcriber = FakeTranscriber(["hello world"])  # full pass agrees
    injector = FakeInjector()
    engine = make_engine(transcriber, injector)
    engine._committed = ["hello", "world"]
    engine._typed_text = ""

    wav = _to_wav(np.zeros(16000, dtype=np.int16), 16000)
    engine._finalize(wav)

    assert injector.parts == ["Hello world."]
    assert injector.deleted == 0
    assert engine.status.committed_text == "Hello world."


def test_finalize_early_type_then_cleanup_refines():
    # Hold mode + a cleaner + nothing on screen yet: cleanup runs BEFORE
    # typing, so only the already-cleaned text is typed once. No raw type,
    # no backspace/retype.
    transcriber = FakeTranscriber(["irrelevant"])
    injector = FakeInjector()
    engine = make_engine(transcriber, injector)

    class FakeCleaner:
        def clean(self, raw: str, app_hint: str | None = None) -> str:
            return "hello world, everyone here."

    engine._cleaner = FakeCleaner()
    engine._committed = ["um", "hello", "world"]
    engine._typed_text = ""

    wav = _to_wav(np.zeros(16000, dtype=np.int16), 16000)
    engine._finalize(wav)

    assert injector.parts == ["hello world, everyone here."]
    assert injector.deleted == 0


# ------------------------------------------------------- hold-mode deferral belt


def test_start_sets_hold_active_in_hold_mode():
    # Belt: in hold mode the engine defers live slice typing for the whole
    # recording even if the controller's set_hold_active(True) lands late.
    engine = make_engine(FakeTranscriber(["x"]))
    engine._config.mode = "hold"
    engine.start()
    assert engine._hold_active is True
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)


def test_start_clears_hold_active_in_tap_mode():
    # Tap mode records into live typing, so the belt must NOT defer.
    engine = make_engine(FakeTranscriber(["x"]))
    engine._config.mode = "tap"
    engine.start()
    assert engine._hold_active is False
    engine._slice_q.put(None)
    engine._worker.join(timeout=5)


def test_hold_mode_post_release_slice_is_deferred_not_live_typed():
    # Bug regression: the tail slice transcribed right AFTER the release used
    # to be typed live, and its _typed_text = committed_text update claimed the
    # ENTIRE committed text was on screen when only the tail was typed. The
    # early-type then typed nothing (raw.startswith(typed)) and the final diff
    # skipped (to_delete > session ledger), so most of the dictation never got
    # typed and the screen did not match the corrected text. Hold mode must
    # defer every slice — even post-release — and let the finalize early-type
    # type the full text, bounded by the ledger.
    transcriber = FakeTranscriber(["hello world this is", "this is a test",
                                   "hello world this is a test"])  # full pass
    injector = FakeInjector()
    engine = make_engine(transcriber, injector)
    engine._config.mode = "hold"

    engine.start()                    # belt sets _hold_active True
    engine._full_audio = _to_wav(np.zeros(16000 * 5, dtype=np.int16), 16000)
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))

    engine.set_hold_active(False)     # release; the next slice arrives post-release
    engine._slice_q.put(_to_wav(np.zeros(0, dtype=np.int16), 16000))

    assert injector.parts == []       # nothing typed live, even after release
    assert engine._typed_text == ""   # bookkeeping never claims committed text

    engine._slice_q.put(None)
    engine._worker.join(timeout=5)

    assert injector.parts == ["Hello world this is a test."]


def test_tap_mode_typed_text_tracks_actual_screen_text():
    # Bookkeeping regression: _typed_text must equal the literal text injected
    # (each appended slice), never the whole committed text. Deferred content
    # may be in committed but absent from the screen, and the final diff only
    # ever deletes what this session actually typed.
    transcriber = FakeTranscriber(["hello world", "world this is streaming"])
    injector = FakeInjector()
    engine = make_engine(transcriber, injector)
    engine._config.mode = "tap"
    engine._mode = "tap"  # _process_slice() is called directly, bypassing start()

    engine._process_slice(_to_wav(np.zeros(1600, dtype=np.int16), 16000))
    engine._process_slice(_to_wav(np.zeros(1600, dtype=np.int16), 16000))

    assert injector.parts == ["hello world", " this is streaming"]
    assert engine._typed_text == "hello world this is streaming"
    assert engine._typed_chars == len("hello world this is streaming")


# ------------------------------------------------------------- echo tightening


def test_scattered_word_reuse_is_not_dropped_as_echo():
    # Bug regression: the old subsequence check matched scattered words, so
    # real speech that merely reused committed words in a new order was
    # dropped. Only a CONTIGUOUS repeat of the tail is an echo.
    engine = make_engine(FakeTranscriber(["dog the fox jumps"]), None)
    engine._committed = ["the", "quick", "brown", "fox", "jumps",
                         "over", "the", "lazy", "dog"]
    engine._typed_text = "the quick brown fox jumps over the lazy dog"

    engine._process_slice(_to_wav(np.zeros(1600, dtype=np.int16), 16000))

    # "dog the fox jumps" re-uses committed words but is not contiguous in the
    # tail — it is real speech and must be kept, not dropped as an echo.
    assert engine._committed == ["the", "quick", "brown", "fox", "jumps",
                                 "over", "the", "lazy", "dog",
                                 "the", "fox", "jumps"]


def test_real_speech_matching_short_prompt_is_not_dropped_as_echo():
    # Bug regression: the full-prompt ratio check flagged a slice that closely
    # matched a SHORT prompt (few hint/glossary/committed words). A long-enough
    # prompt requirement keeps genuine dictation of glossary topics.
    engine = make_engine(FakeTranscriber(["testing the report is due again"]),
                         None)
    engine._committed = ["testing", "the", "report", "is", "due"]
    engine._typed_text = "testing the report is due"

    engine._process_slice(_to_wav(np.zeros(1600, dtype=np.int16), 16000))

    assert " ".join(engine._committed) == "testing the report is due again"


# ------------------------------------------------------- safe final correction


def test_finalize_never_deletes_more_than_session_typed():
    # Bug regression: bookkeeping claimed text "on screen" that this dictation
    # never actually typed (live slice text went out as Ctrl+Win shortcuts).
    # The old final diff backspaced it all, eating the PREVIOUS dictation's
    # text. The ledger bounds the correction to what this session injected.
    transcriber = FakeTranscriber(["irrelevant"])
    injector = FakeInjector()
    engine = make_engine(transcriber, injector)

    class FakeCleaner:
        def clean(self, raw: str, app_hint: str | None = None) -> str:
            return "the real cleaned final text."

    engine._cleaner = FakeCleaner()
    engine._committed = ["hello", "world"]
    engine._typed_text = "hello world"     # engine *thinks* it's on screen
    engine._typed_chars = 0                # but nothing was actually typed

    wav = _to_wav(np.zeros(16000, dtype=np.int16), 16000)
    engine._finalize(wav)

    assert injector.deleted == 0           # the previous text is untouched
    assert injector.parts == []            # no correction typed anywhere


def _scenario_broken_ledger():
    transcriber = FakeTranscriber(["irrelevant"])
    injector = FakeInjector()
    engine = make_engine(transcriber, injector)

    class FakeCleaner:
        def clean(self, raw: str, app_hint: str | None = None) -> str:
            return "cleaned final text."

    engine._cleaner = FakeCleaner()
    engine._committed = ["um", "hello"]
    engine._typed_text = ""
    wav = _to_wav(np.zeros(16000, dtype=np.int16), 16000)
    return engine, injector, wav


def test_correction_skipped_when_foreground_window_changes(monkeypatch):
    # Hold mode + cleaner + nothing on screen yet hits the quick-clean path:
    # cleanup runs before typing, then the context is re-checked right before
    # typing. Focus moved during cleanup, so nothing is typed at all (never
    # type stale/cleaned text into a window the user may have left) — the
    # cleaned text still ends up in committed_text for the review panel.
    from src import inject as inject_mod
    snapshots = iter([
        {"hwnd": 100, "caret": (500, 100)},   # baseline, before cleanup
        {"hwnd": 200, "caret": (500, 100)},   # focus moved during cleanup
        {"hwnd": 200, "caret": (500, 100)},   # still moved at correction time
    ])
    monkeypatch.setattr(inject_mod, "capture_typing_context",
                        lambda: next(snapshots))

    engine, injector, wav = _scenario_broken_ledger()
    engine._finalize(wav)

    assert injector.parts == []             # nothing typed anywhere
    assert injector.deleted == 0
    assert engine.status.committed_text == "cleaned final text."


# ------------------------------------------------------- on-demand polish pass


def _engine_with_polish_cleaner(injector, polish_model=None):
    transcriber = FakeTranscriber(["irrelevant"])
    engine = make_engine(transcriber, injector)
    if polish_model is not None:
        engine._config.polish_model = polish_model

    class FakeCleaner:
        def polish(self, raw, app_hint=None, model=None):
            return "hello world, everyone here."

    engine._cleaner = FakeCleaner()
    return engine


def test_engine_polish_replaces_text_via_guarded_diff(monkeypatch):
    from src import inject as inject_mod
    snapshots = iter([
        {"hwnd": 100, "caret": (500, 100)},
        {"hwnd": 100, "caret": (500, 100)},
    ])
    monkeypatch.setattr(inject_mod, "capture_typing_context",
                        lambda: next(snapshots))

    injector = FakeInjector()
    engine = _engine_with_polish_cleaner(injector)
    engine._committed = ["hello", "world"]
    engine._typed_text = "hello world"
    engine._typed_chars = len("hello world")
    engine._status.committed_text = "hello world"

    result = engine.polish()

    assert result == "hello world, everyone here."
    assert engine.status.committed_text == result
    assert injector.deleted == 0                      # shared prefix kept
    assert injector.parts == [", everyone here."]


def test_engine_polish_returns_none_without_cleaner():
    injector = FakeInjector()
    engine = make_engine(FakeTranscriber(["x"]), injector)
    engine._status.committed_text = "hello"
    assert engine.polish() is None
    assert injector.parts == []


def test_engine_polish_passes_configured_model(monkeypatch):
    from src import inject as inject_mod
    monkeypatch.setattr(inject_mod, "capture_typing_context",
                        lambda: {"hwnd": 100, "caret": (500, 100)})

    injector = FakeInjector()
    engine = _engine_with_polish_cleaner(injector, polish_model="qwen/qwen3.6-27b")
    seen = {}

    class RecordingCleaner:
        def polish(self, raw, app_hint=None, model=None):
            seen["model"] = model
            return raw

    engine._cleaner = RecordingCleaner()
    engine._committed = ["hello", "world"]
    engine._typed_text = "hello world"
    engine._typed_chars = len("hello world")
    engine._status.committed_text = "hello world"

    engine.polish()
    assert seen["model"] == "qwen/qwen3.6-27b"


def test_engine_polish_skipped_when_window_changes(monkeypatch):
    from src import inject as inject_mod
    snapshots = iter([
        {"hwnd": 100, "caret": (500, 100)},
        {"hwnd": 200, "caret": (500, 100)},   # focus moved during the LLM call
    ])
    monkeypatch.setattr(inject_mod, "capture_typing_context",
                        lambda: next(snapshots))

    injector = FakeInjector()
    engine = _engine_with_polish_cleaner(injector)
    engine._committed = ["hello", "world"]
    engine._typed_text = "hello world"
    engine._typed_chars = len("hello world")
    engine._status.committed_text = "hello world"

    result = engine.polish()

    assert result == "hello world, everyone here."   # text still produced
    assert injector.parts == []                       # but nothing typed
    assert injector.deleted == 0                      # screen left untouched


def test_correction_skipped_when_caret_moves(monkeypatch):
    # Same as the window-change case, but the caret moved within the same
    # window (e.g. the user clicked elsewhere / pressed Home) during cleanup.
    from src import inject as inject_mod
    snapshots = iter([
        {"hwnd": 100, "caret": (500, 100)},   # baseline, before cleanup
        {"hwnd": 100, "caret": (30, 100)},    # user clicked elsewhere / Home
        {"hwnd": 100, "caret": (30, 100)},    # still moved at correction time
    ])
    monkeypatch.setattr(inject_mod, "capture_typing_context",
                        lambda: next(snapshots))

    engine, injector, wav = _scenario_broken_ledger()
    engine._finalize(wav)

    assert injector.parts == []             # nothing typed anywhere
    assert injector.deleted == 0
    assert engine.status.committed_text == "cleaned final text."


# ------------------------------------------------------- send / clipboard

def test_engine_send_when_no_polish():
    injector = FakeInjector()
    engine = make_engine(FakeTranscriber(["x"]), injector)
    engine._status.committed_text = ""
    assert engine.send() is None
    assert injector.parts == []


def test_engine_send_types_polished_text(monkeypatch):
    from src import inject as inject_mod
    monkeypatch.setattr(inject_mod, "capture_typing_context",
                        lambda: {"hwnd": 100, "caret": (500, 100)})

    injector = FakeInjector()
    engine = make_engine(FakeTranscriber(["irrelevant"]), injector)
    engine._cleaner = type("Cleaner", (), {"polish": lambda self, raw, ah, m: raw})()
    engine._status.committed_text = "hello world, everyone here."

    result = engine.send()
    assert result == "hello world, everyone here."
    assert "hello world, everyone here." in injector.parts


def test_engine_copy_to_clipboard_when_no_polish():
    injector = FakeInjector()
    engine = make_engine(FakeTranscriber(["x"]), injector)
    engine._cleaner = type("Cleaner", (), {"polish": lambda self, raw, ah, m: raw})()
    engine._status.committed_text = ""
    assert engine.copy_to_clipboard() is None


def test_engine_copy_to_clipboard_copies_text(monkeypatch):
    from unittest.mock import patch
    monkeypatch.setattr("pyperclip.copy", lambda x: None)

    injector = FakeInjector()
    engine = make_engine(FakeTranscriber(["x"]), injector)
    engine._cleaner = type("Cleaner", (), {"polish": lambda self, raw, ah, m: raw})()
    engine._status.committed_text = "hello world, everyone here."

    with patch("pyperclip.copy") as mock_copy:
        result = engine.copy_to_clipboard()
        assert result == "hello world, everyone here."
        mock_copy.assert_called_once_with("hello world, everyone here.")

def test_truncated_full_pass_falls_back_to_slices():
    engine = make_engine(FakeTranscriber(["unused"]), None)
    raw = " ".join(f"word{i}" for i in range(50))
    assert engine._pick_final("word0 word1 word2", raw) == raw  # 3 vs 50 words
    full = " ".join(f"word{i}" for i in range(45))
    assert engine._pick_final(full, raw) == full  # close enough: keep full pass
    assert engine._pick_final("", raw) == raw
    assert engine._pick_final("hi there", "hi") == "hi there"  # short: no check


def test_live_slice_waits_for_modifier_release_without_blocking(monkeypatch):
    # A held modifier (e.g. Alt from Alt+A) must not stall the worker: the
    # slice text is held and typed together with the next slice.
    import src.streaming as streaming
    injector = FakeInjector()
    engine = make_engine(FakeTranscriber(["hello there", "hello there general kenobi"]),
                         injector)
    engine._config.mode = "tap"
    engine._mode = "tap"
    held = {"on": True}
    monkeypatch.setattr(streaming, "_modifiers_held", lambda: held["on"])

    engine._process_slice(_to_wav(np.zeros(1600, dtype=np.int16), 16000))
    assert injector.parts == [] and engine._live_pending.strip() == "hello there"
    assert engine._typed_text == ""

    held["on"] = False
    engine._process_slice(_to_wav(np.zeros(1600, dtype=np.int16), 16000))
    assert injector.typed.strip() == "hello there general kenobi"
    assert engine._typed_text.strip() == "hello there general kenobi"
    assert engine._live_pending == ""


def test_local_mode_follows_the_transcriber():
    # Groq-only request options must never reach an on-device engine, even
    # when it was swapped in at runtime from Settings.
    class Local(FakeTranscriber):
        is_local = True

    engine = make_engine(FakeTranscriber(["x"]))
    assert not engine._local
    engine.set_clients(Local(["x"]), None)
    assert engine._local


def test_quick_finish_skips_recheck_and_result_box():
    # "Check and fix after speaking" off: hold mode types what the live
    # pieces heard (with the local rules) once; no full pass at all.
    transcriber = FakeTranscriber(["SHOULD NOT BE USED"])
    injector = FakeInjector()
    engine = make_engine(transcriber, injector)
    engine._config.post_process = False
    engine._committed = ["uh", "hello", "hello", "world"]
    engine._typed_text = ""

    engine._finalize(_to_wav(np.zeros(16000, dtype=np.int16), 16000))

    assert transcriber.calls == []
    assert injector.parts == ["Hello world."]
    assert engine.status.committed_text == "Hello world."


def test_quick_finish_live_mode_types_only_pending_text():
    transcriber = FakeTranscriber(["unused"])
    injector = FakeInjector()
    engine = make_engine(transcriber, injector)
    engine._config.post_process = False
    engine._mode = "tap"
    engine._committed = ["hello", "world", "again"]
    engine._typed_text = "hello world"
    engine._live_pending = "again"

    engine._finalize(_to_wav(np.zeros(16000, dtype=np.int16), 16000))

    assert transcriber.calls == []
    assert injector.parts == [" again"]
    assert engine.status.committed_text == "hello world again"


def test_live_slice_drops_filler_sounds_before_typing():
    transcriber = FakeTranscriber(["um hello world"])
    injector = FakeInjector()
    engine = make_engine(transcriber, injector)
    engine._config.mode = "tap"
    engine._mode = "tap"
    engine._process_slice(_to_wav(np.zeros(1600, dtype=np.int16), 16000))
    assert injector.parts == ["hello world"]
    assert engine._typed_text == "hello world"


# --- 1.3.3: nothing competes with the final check after release ----------

class _PrefetchTranscriber(FakeTranscriber):
    def prefetch(self, audio_bytes, include_last=False):
        return 0


def test_late_slice_skipped_after_release_in_hold_mode():
    engine = make_engine(_PrefetchTranscriber(["x"]), FakeInjector())
    engine._mode = "hold"
    engine._committed = ["hello"]
    assert not engine._skip_late_slice()          # still recording
    engine._stop_capture.set()
    assert engine._skip_late_slice()              # released: full check covers it


def test_late_slice_kept_when_nothing_heard_yet():
    engine = make_engine(_PrefetchTranscriber(["x"]), FakeInjector())
    engine._mode = "hold"
    engine._stop_capture.set()
    engine._committed = []
    assert not engine._skip_late_slice()


def test_late_slice_kept_in_tap_mode_and_without_prefetch():
    engine = make_engine(_PrefetchTranscriber(["x"]), FakeInjector())
    engine._mode = "tap"
    engine._stop_capture.set()
    engine._committed = ["hello"]
    assert not engine._skip_late_slice()
    engine = make_engine(FakeTranscriber(["x"]), FakeInjector())  # cloud engine
    engine._mode = "hold"
    engine._stop_capture.set()
    engine._committed = ["hello"]
    assert not engine._skip_late_slice()


def test_full_pass_waits_for_running_pause_check():
    engine = make_engine(FakeTranscriber(["final text"]), FakeInjector())
    engine._prefetch_idle.clear()                  # a pause check is running
    threading.Timer(0.3, engine._prefetch_idle.set).start()
    t0 = time.monotonic()
    engine._full_pass(_to_wav(np.zeros(1600, dtype=np.int16), 16000))
    assert time.monotonic() - t0 >= 0.25


# --- 1.3.3: "Transcribing…" shows on release and the box never sticks ------

class _Overlay:
    def __init__(self, fail=False):
        self.states, self.fail = [], fail

    def set_state(self, state, text=""):
        self.states.append(state)
        if self.fail:
            raise RuntimeError("overlay broke")

    def set_level(self, db):
        pass


_TONE = (np.sin(np.arange(480) / 3) * 8000).astype(np.int16).reshape(-1, 1)
_QUIET = np.zeros((480, 1), dtype=np.int16)


def _fake_sd(engine, frames, fail_after=None):
    """Microphone that plays `frames` then 'releases' the hotkey (or raises
    after `fail_after` reads, like an unplugged mic)."""
    class Stream:
        n = 0
        def __init__(self, **kw): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, chunk):
            if fail_after is not None and Stream.n >= fail_after:
                raise OSError("microphone unplugged")
            f = frames[min(Stream.n, len(frames) - 1)]
            Stream.n += 1
            if Stream.n >= len(frames):
                engine._stop_capture.set()
            return f.copy(), False
    class SD:
        InputStream = Stream
    return SD


def _engine_with_overlay(transcriber, overlay=None, post=True, mode="hold"):
    engine = make_engine(transcriber, FakeInjector())
    engine._overlay = overlay or _Overlay()
    engine._config.post_process = post
    engine._mode = mode
    engine._active.set()
    return engine


def test_release_shows_transcribing_straight_away(monkeypatch):
    engine = _engine_with_overlay(FakeTranscriber(["x"]))
    monkeypatch.setattr(streaming, "sd", _fake_sd(engine, [_TONE] * 20))
    engine.capture()
    assert engine._overlay.states == ["recording", "transcribing"]  # no idle gap


def test_release_with_no_speech_goes_idle(monkeypatch):
    engine = _engine_with_overlay(FakeTranscriber(["x"]))
    monkeypatch.setattr(streaming, "sd", _fake_sd(engine, [_QUIET] * 20))
    engine.capture()
    assert engine._overlay.states[-1] == "idle"


def test_release_with_check_after_speaking_off_goes_idle(monkeypatch):
    engine = _engine_with_overlay(FakeTranscriber(["x"]), post=False)
    monkeypatch.setattr(streaming, "sd", _fake_sd(engine, [_TONE] * 20))
    engine.capture()
    assert engine._overlay.states[-1] == "idle"


def test_mic_failure_mid_recording_still_finishes(monkeypatch):
    engine = _engine_with_overlay(FakeTranscriber(["x"]))
    monkeypatch.setattr(streaming, "sd", _fake_sd(engine, [_TONE] * 20, fail_after=10))
    try:
        engine.capture()
    except OSError:
        pass
    assert not engine._active.is_set()            # engine not stuck "recording"
    assert engine._full_audio is not None          # what was said is kept
    assert engine._overlay.states[-1] == "transcribing"


def test_mic_missing_at_start_goes_idle(monkeypatch):
    engine = _engine_with_overlay(FakeTranscriber(["x"]))
    class SD:
        class InputStream:
            def __init__(self, **kw):
                raise OSError("no microphone")
    monkeypatch.setattr(streaming, "sd", SD)
    try:
        engine.capture()
    except OSError:
        pass
    assert not engine._active.is_set()
    assert engine._overlay.states[-1] == "idle"


def test_late_piece_after_release_keeps_transcribing():
    engine = _engine_with_overlay(FakeTranscriber(["hello there"]), mode="tap")
    engine._active.clear()
    engine._finishing = True
    engine._process_slice(_to_wav(np.zeros(1600, dtype=np.int16), 16000))
    assert engine._overlay.states[-1] == "transcribing"


def _run_finish(engine, committed=("hello", "world"), audio=True):
    engine._committed = list(committed)
    engine._full_audio = _to_wav(np.zeros(16000, dtype=np.int16), 16000) if audio else None
    engine._active.clear()
    engine._finishing = True
    engine._overlay_state("transcribing")
    engine._busy.set()
    engine._slice_q.put(None)
    engine._worker_loop()
    return engine._overlay.states[-1]


def test_finish_success_ends_done():
    engine = _engine_with_overlay(FakeTranscriber(["hello world"]))
    assert _run_finish(engine) == "done"
    assert not engine._busy.is_set()


class _BrokenTranscriber(FakeTranscriber):
    def transcribe_bytes(self, audio_bytes, **kwargs):
        raise RuntimeError("speech model crashed")


def test_finish_when_check_fails_ends_done_with_live_text():
    engine = _engine_with_overlay(_BrokenTranscriber([]))
    assert _run_finish(engine) == "done"
    assert engine.status.committed_text.lower().startswith("hello world")


def test_finish_when_something_unexpected_breaks_ends_idle(monkeypatch):
    engine = _engine_with_overlay(FakeTranscriber(["hello world"]))
    monkeypatch.setattr(engine, "_apply_corrections",
                        lambda t: (_ for _ in ()).throw(ValueError("boom")))
    assert _run_finish(engine) == "idle"


def test_finish_with_check_after_speaking_off_ends_idle():
    engine = _engine_with_overlay(FakeTranscriber(["hello world"]), post=False)
    assert _run_finish(engine) == "idle"


def test_finish_with_nothing_heard_ends_idle():
    engine = _engine_with_overlay(FakeTranscriber([""]))
    assert _run_finish(engine, committed=(), audio=False) == "idle"


def test_finish_with_cleanup_failure_ends_done():
    engine = _engine_with_overlay(FakeTranscriber(["hello world"]))

    class BadCleaner:
        def clean(self, raw, app_hint=None):
            raise RuntimeError("Groq down")
    engine._cleaner = BadCleaner()
    engine._config.cleanup_model = "some-model"
    assert _run_finish(engine) == "done"


def test_last_resort_reset_when_finish_itself_crashes(monkeypatch):
    engine = _engine_with_overlay(FakeTranscriber(["hello world"]))

    def crash(wav):
        raise SystemError("unexpected")
    monkeypatch.setattr(engine, "_finalize", crash)
    try:
        _run_finish(engine)
    except SystemError:
        pass
    assert engine._overlay.states[-1] == "idle"   # never stuck on Transcribing…
    assert not engine._busy.is_set()              # next dictation can start


def test_broken_overlay_does_not_break_dictation():
    engine = _engine_with_overlay(FakeTranscriber(["hello world"]),
                                  overlay=_Overlay(fail=True))
    _run_finish(engine)
    assert engine.status.committed_text == "Hello world."
    assert not engine._busy.is_set()
