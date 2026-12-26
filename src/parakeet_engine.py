"""On-device speech recognition with NVIDIA Parakeet (via sherpa-onnx).

The same approach as the Hex dictation app: a 0.6B-parameter Parakeet TDT
model runs locally on the CPU, so there is no API key, no rate limit and no
internet needed. On a 4-core laptop CPU it transcribes several seconds of
speech in well under a second.

Pieces:
  * Parakeet TDT 0.6B (int8 ONNX, from the sherpa-onnx model zoo):
      - "parakeet-en"    v2, English, best English accuracy (default)
      - "parakeet-multi" v3, 25 European languages
  * Silero VAD: a speech gate. A slice with no detected speech returns ""
    instead of being decoded, so silence/noise never becomes text.

Models download once (~480 MB) into the per-user data directory:
  Linux:   ~/.local/share/waveform/models   (or $XDG_DATA_HOME/waveform/models)
  Windows: %LOCALAPPDATA%\\Waveform\\models

Public API mirrors TranscriptionClient.transcribe_bytes() closely enough that
DictationEngine can use either; `is_local = True` tells it not to send the
Groq-only arguments (verbose/temperature/model).
"""
from __future__ import annotations

import hashlib
import io
import logging
import os
import shutil
import tarfile
import threading
import time
import http.client
import urllib.error
import urllib.request
import wave
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from src.platform_utils import IS_WINDOWS

log = logging.getLogger(__name__)

_RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models"


@dataclass(frozen=True)
class ModelSpec:
    key: str
    label: str
    archive: str  # tar.bz2 name on the sherpa-onnx release page
    folder: str   # top-level folder inside the archive
    size_mb: int


MODELS: dict[str, ModelSpec] = {
    "parakeet-en": ModelSpec(
        "parakeet-en", "Parakeet (English, best accuracy)",
        "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8.tar.bz2",
        "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8", 482),
    "parakeet-multi": ModelSpec(
        "parakeet-multi", "Parakeet (25 European languages)",
        "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8.tar.bz2",
        "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8", 488),
}
DEFAULT_MODEL = "parakeet-en"
VAD_FILE = "silero_vad.onnx"

SAMPLE_RATE = 16000
# Speech shorter than this (after VAD) is treated as no speech at all.
MIN_SPEECH_SECS = 0.15
# Parakeet's cost grows faster than linearly with clip length, so long
# recordings are decoded as VAD-bounded chunks of at most this many seconds
# (cut in pauses, never mid-word). Short clips are decoded whole.
CHUNK_SECS = 10.0
_PAD = int(0.2 * SAMPLE_RATE)  # context kept around each speech span


def is_parakeet(model_key: str | None) -> bool:
    return bool(model_key) and str(model_key).startswith("parakeet")


def models_dir() -> Path:
    if IS_WINDOWS:
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return base / "Waveform" / "models"
    data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(data_home) if data_home else Path.home() / ".local" / "share"
    return base / "waveform" / "models"


def _model_files(folder: Path) -> dict[str, Path] | None:
    """encoder/decoder/joiner/tokens inside an extracted model folder."""
    if not folder.is_dir():
        return None
    found: dict[str, Path] = {}
    for part in ("encoder", "decoder", "joiner"):
        hits = sorted(folder.glob(f"{part}*.onnx"))
        if not hits:
            return None
        found[part] = hits[0]
    tokens = folder / "tokens.txt"
    if not tokens.is_file():
        return None
    found["tokens"] = tokens
    return found


def model_ready(model_key: str = DEFAULT_MODEL) -> bool:
    spec = MODELS.get(model_key)
    d = models_dir()
    return bool(spec and _model_files(d / spec.folder)
                and (d / VAD_FILE).is_file())


DOWNLOAD_TRIES = 5


def _download(url: str, dest: Path, progress=None, tries: int = DOWNLOAD_TRIES,
              wait: float = 2.0) -> None:
    """Download to `dest` atomically (via a .part file).

    A dropped connection is retried a few times, and every try (and every
    later app start) resumes from the bytes already in the .part file
    instead of starting again from zero."""
    part = dest.with_name(dest.name + ".part")
    for attempt in range(1, tries + 1):
        try:
            _download_once(url, part, progress)
            break
        except (OSError, http.client.HTTPException) as e:
            if attempt == tries:
                raise
            log.warning("Download interrupted (%s); retrying (%d/%d)",
                        e, attempt, tries - 1)
            time.sleep(wait * attempt)
    os.replace(part, dest)


def _download_once(url: str, part: Path, progress=None) -> None:
    have = part.stat().st_size if part.exists() else 0
    headers = {"User-Agent": "Waveform"}
    if have:
        headers["Range"] = f"bytes={have}-"
    req = urllib.request.Request(url, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=60)
    except urllib.error.HTTPError as e:
        if e.code == 416 and have:   # the .part already holds the whole file
            return
        raise
    with resp:
        if have and resp.status == 206:
            done = have
            total = have + int(resp.headers.get("Content-Length") or 0)
            mode = "ab"
            log.info("Resuming download at %d MB", have >> 20)
        else:                        # no resume support: start over
            done = 0
            total = int(resp.headers.get("Content-Length") or 0)
            mode = "wb"
        last = 0.0
        with open(part, mode) as f:
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                now = time.monotonic()
                if progress and total and now - last > 0.5:
                    last = now
                    progress(done / total)
    if total and done != total:
        raise OSError(f"incomplete download of {url} ({done}/{total} bytes)")
    if progress:
        progress(1.0)   # the last update is throttled: always report 100%


def ensure_model(model_key: str = DEFAULT_MODEL, progress=None) -> None:
    """Download and unpack the model + VAD if missing. Safe to re-run; a
    half-finished download or extraction is never mistaken for a model."""
    spec = MODELS.get(model_key)
    if spec is None:
        raise ValueError(f"Unknown Parakeet model {model_key!r}")
    d = models_dir()
    d.mkdir(parents=True, exist_ok=True)
    if not (d / VAD_FILE).is_file():
        _download(f"{_RELEASES}/{VAD_FILE}", d / VAD_FILE)
    if _model_files(d / spec.folder):
        return
    log.info("Downloading speech model %s (~%d MB)...", spec.key, spec.size_mb)
    archive = d / spec.archive
    _download(f"{_RELEASES}/{spec.archive}", archive, progress)
    staging = d / (spec.folder + ".extracting")
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir()
    try:
        _extract_one_pass(archive, staging)
        extracted = staging / spec.folder
        if not _model_files(extracted):
            raise OSError("model archive is missing expected files")
        shutil.rmtree(d / spec.folder, ignore_errors=True)
        os.replace(extracted, d / spec.folder)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        archive.unlink(missing_ok=True)
    log.info("Speech model %s ready", spec.key)


def _extract_one_pass(archive: Path, dest: Path) -> None:
    """Unpack a .tar.bz2 reading it once, start to end. Listing the members
    first (getmembers) and then extracting decompresses the whole archive
    twice, which doubled the "Installing..." time on slower computers."""
    with tarfile.open(archive, "r|bz2") as tar:
        for m in tar:
            if "test_wavs" in m.name:   # sample audio we don't need
                continue
            try:
                tar.extract(m, dest, filter="data")
            except TypeError:           # Python without extraction filters
                tar.extract(m, dest)


def _pcm_float(audio_bytes: bytes) -> np.ndarray:
    """WAV bytes -> mono float32 samples at 16 kHz."""
    with wave.open(io.BytesIO(audio_bytes), "rb") as w:
        rate = w.getframerate()
        channels = w.getnchannels()
        width = w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if width != 2:
        raise ValueError(f"unsupported sample width {width}")
    pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        pcm = pcm.reshape(-1, channels).mean(axis=1)
    if rate != SAMPLE_RATE and len(pcm):
        # Linear resample; the app records at 16 kHz so this is a safety net.
        n = int(round(len(pcm) * SAMPLE_RATE / rate))
        pcm = np.interp(np.linspace(0, len(pcm) - 1, n),
                        np.arange(len(pcm)), pcm).astype(np.float32)
    return pcm


HOTWORD_SCORE = 1.5  # how strongly Custom words are favoured


def tokenize_hotword(phrase: str, vocab: set[str]) -> list[str] | None:
    """Split a Custom word/phrase into the model's word pieces (greedy
    longest match, '▁' marks a word start). None if it can't be spelled
    with the model's pieces."""
    out: list[str] = []
    for word in phrase.split():
        s = "\u2581" + word
        i = 0
        while i < len(s):
            for j in range(len(s), i, -1):
                if s[i:j] in vocab:
                    out.append(s[i:j])
                    i = j
                    break
            else:
                return None
    return out or None


class ParakeetEngine:
    """Local Parakeet transcriber. Loads (and if needed downloads) the
    model on a background thread at construction, so the app starts
    instantly; until it is ready, `fallback` (e.g. the Groq client) is used
    when provided."""

    is_local = True

    def __init__(self, model: str = DEFAULT_MODEL, fallback=None,
                 vad: bool = True, notify=None, num_threads: int | None = None,
                 hotwords=()):
        if model not in MODELS:
            log.warning("Unknown Parakeet model %r; using %s", model, DEFAULT_MODEL)
            model = DEFAULT_MODEL
        self._model_key = model
        self._fallback = fallback
        self._use_vad = vad
        self._notify = notify
        self._threads = num_threads or max(1, min(4, os.cpu_count() or 2))
        self._recognizer = None
        self._vad_config = None
        self._error: str | None = None
        self._progress = 0.0
        self._ready = threading.Event()
        self._last_wait_notice = 0.0
        self._lock = threading.Lock()
        # Text of already-decoded chunks, keyed by their exact audio, so the
        # final pass reuses what prefetch() decoded while the user talked.
        self._chunk_cache: "OrderedDict[bytes, tuple[str, tuple]]" = OrderedDict()
        self._cache_lock = threading.Lock()
        self._hotwords: tuple[str, ...] = tuple(
            w.strip() for w in (hotwords or ()) if w and w.strip())
        threading.Thread(target=self._load, daemon=True,
                         name="parakeet-load").start()

    # -------------------------------------------------------------- loading
    @property
    def ready(self) -> bool:
        return self._ready.is_set()

    @property
    def status(self) -> str:
        if self._ready.is_set():
            return "ready"
        if self._error:
            return f"error: {self._error}"
        if self._progress:
            return f"downloading {int(self._progress * 100)}%"
        return "loading"

    def wait_ready(self, timeout: float | None = None) -> bool:
        return self._ready.wait(timeout)

    def retry(self) -> None:
        """Try loading again after a failure (the setup's Try again). The
        download picks up where it stopped."""
        with self._lock:
            if self._ready.is_set() or not self._error:
                return
            self._error = None
        threading.Thread(target=self._load, daemon=True,
                         name="parakeet-load").start()

    def _set_progress(self, frac: float) -> None:
        self._progress = frac

    def _load(self) -> None:
        try:
            import sherpa_onnx
        except Exception as e:
            self._error = f"sherpa-onnx not installed ({e})"
            log.error("Parakeet unavailable: %s. Install with: pip install "
                      "sherpa-onnx", self._error)
            return
        try:
            if not model_ready(self._model_key):
                spec = MODELS[self._model_key]
                if self._notify:
                    self._notify("Waveform", f"Downloading the offline speech "
                                 f"model (~{spec.size_mb} MB, one time). "
                                 + ("Dictation uses Groq until it's ready."
                                    if self._fallback is not None else
                                    "Dictation starts working when it finishes."))
                ensure_model(self._model_key, self._set_progress)
                if self._notify:
                    self._notify("Waveform", "Offline speech model ready: "
                                 "dictation now runs on this computer.")
            t0 = time.monotonic()
            self._recognizer = self._build_recognizer(self._hotwords)
            if self._use_vad:
                cfg = sherpa_onnx.VadModelConfig()
                cfg.silero_vad.model = str(models_dir() / VAD_FILE)
                cfg.silero_vad.threshold = 0.4
                cfg.silero_vad.min_silence_duration = 0.25
                cfg.silero_vad.min_speech_duration = 0.1
                # Force a split in very long unbroken speech so a chunk
                # never grows past what decodes quickly.
                cfg.silero_vad.max_speech_duration = CHUNK_SECS
                cfg.sample_rate = SAMPLE_RATE
                cfg.num_threads = 1
                self._vad_config = cfg
            # Warm-up decode so the first real dictation isn't the slow one.
            self._decode(np.zeros(SAMPLE_RATE // 2, dtype=np.float32))
            self._ready.set()
            log.info("Parakeet %s loaded in %.1fs (%d threads)",
                     self._model_key, time.monotonic() - t0, self._threads)
        except Exception as e:
            self._error = str(e)
            log.error("Parakeet failed to load: %s", e)
            if self._notify:
                self._notify("Waveform", "Offline speech model failed to load"
                             + ("; using Groq instead." if self._fallback is not None
                                else ". Check your internet connection and "
                                     "restart Waveform.")
                             + " See the log for details.")

    # ------------------------------------------------------------ decoding
    def _hotwords_file(self, hotwords: tuple[str, ...]) -> str:
        """Write Custom words as model word pieces; '' when none usable."""
        if not hotwords:
            return ""
        files = _model_files(models_dir() / MODELS[self._model_key].folder)
        vocab = {line.split()[0] for line in
                 files["tokens"].read_text(encoding="utf-8").splitlines()
                 if line.strip()}
        lines = []
        for w in hotwords:
            pieces = tokenize_hotword(w, vocab)
            if pieces:
                lines.append(" ".join(pieces))
            else:
                log.debug("Custom word %r can't be used as a hint", w)
        if not lines:
            return ""
        path = models_dir() / f"hotwords-{self._model_key}.txt"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return str(path)

    def _build_recognizer(self, hotwords: tuple[str, ...]):
        import sherpa_onnx
        files = _model_files(models_dir() / MODELS[self._model_key].folder)
        hot_file = ""
        try:
            hot_file = self._hotwords_file(hotwords)
        except Exception as e:
            log.warning("Custom-word hints unavailable: %s", e)
        extra = {}
        if hot_file:
            # Beam search is what lets hints steer the result; ~40% slower
            # than greedy, so it is only used when there are Custom words.
            extra = dict(decoding_method="modified_beam_search",
                         hotwords_file=hot_file, hotwords_score=HOTWORD_SCORE)
        rec = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=str(files["encoder"]),
            decoder=str(files["decoder"]),
            joiner=str(files["joiner"]),
            tokens=str(files["tokens"]),
            num_threads=self._threads,
            sample_rate=SAMPLE_RATE,
            feature_dim=80,
            model_type="nemo_transducer",
            **(extra or dict(decoding_method="greedy_search")),
        )
        if hot_file:
            log.info("Parakeet: %d Custom word hint(s) active", len(hotwords))
        return rec

    def set_hotwords(self, hotwords) -> None:
        """Apply new Custom words. The recognizer is rebuilt in the
        background; the current one keeps working until the swap."""
        new = tuple(w.strip() for w in (hotwords or ()) if w and w.strip())
        if new == self._hotwords:
            return
        self._hotwords = new
        if not self._ready.is_set():
            return  # the initial load (still running) picks them up

        def rebuild():
            try:
                rec = self._build_recognizer(new)
            except Exception as e:
                log.warning("Applying Custom words failed: %s", e)
                return
            with self._lock:
                if self._hotwords == new:
                    self._recognizer = rec
        threading.Thread(target=rebuild, daemon=True,
                         name="parakeet-hotwords").start()

    def _decode(self, samples: np.ndarray) -> str:
        with self._lock:
            stream = self._recognizer.create_stream()
            stream.accept_waveform(SAMPLE_RATE, samples)
            self._recognizer.decode_stream(stream)
            return (stream.result.text or "").strip()

    def _decode_cached(self, samples: np.ndarray) -> tuple[str, bool]:
        key = hashlib.blake2b(samples.tobytes(), digest_size=16,
                              person=self._model_key.encode()[:16]).digest()
        hot = self._hotwords
        with self._cache_lock:
            cached = self._chunk_cache.get(key)
            if cached is not None and cached[1] == hot:
                self._chunk_cache.move_to_end(key)
                return cached[0], True
        text = self._decode(samples)
        with self._cache_lock:
            self._chunk_cache[key] = (text, hot)
            while len(self._chunk_cache) > 128:
                self._chunk_cache.popitem(last=False)
        return text, False

    def prefetch(self, audio_bytes: bytes, include_last: bool = False) -> int:
        """Decode the finished parts of a recording that is still going, so
        the final pass at release has (almost) nothing left. Every chunk but
        the last (which may still grow) is decoded and cached; with
        `include_last` (the speaker has paused) the last one is decoded too.
        If they then keep talking, that last chunk simply grows and is
        decoded again later, so the final text is exactly the same either
        way. Returns how many chunks were newly decoded."""
        if not self._ready.is_set() or not self._use_vad:
            return 0
        samples = _pcm_float(audio_bytes)
        if len(samples) < SAMPLE_RATE // 10:
            return 0
        if len(samples) <= CHUNK_SECS * SAMPLE_RATE * 1.2:
            # Short so far: the final pass decodes the clip whole.
            if not include_last:
                return 0
            _text, hit = self._decode_cached(samples)
            return int(not hit)
        chunks = self._chunks(self._speech_spans(samples), len(samples))
        new = 0
        for a, b in (chunks if include_last else chunks[:-1]):
            _text, hit = self._decode_cached(samples[a:b])
            new += not hit
        return new

    def _speech_spans(self, samples: np.ndarray) -> list[tuple[int, int]]:
        """(start, end) sample ranges of speech found by Silero VAD."""
        if self._vad_config is None:
            return [(0, len(samples))]
        import sherpa_onnx
        vad = sherpa_onnx.VoiceActivityDetector(
            self._vad_config, buffer_size_in_seconds=max(
                30.0, len(samples) / SAMPLE_RATE + 5.0))
        window = 512
        for i in range(0, len(samples), window):
            vad.accept_waveform(samples[i:i + window])
        vad.flush()
        spans = []
        while not vad.empty():
            seg = vad.front
            spans.append((int(seg.start), int(seg.start) + len(seg.samples)))
            vad.pop()
        return spans

    @staticmethod
    def _chunks(spans: list[tuple[int, int]], n: int) -> list[tuple[int, int]]:
        """Pad speech spans, merge overlaps, then group neighbours into
        chunks no longer than CHUNK_SECS (boundaries fall in pauses)."""
        limit = int(CHUNK_SECS * SAMPLE_RATE)
        padded = []
        prev_end = 0                      # previous span's unpadded end
        for a0, b0 in sorted(spans):
            a, b = max(0, a0 - _PAD), min(n, b0 + _PAD)
            if padded and a <= padded[-1][1]:
                if b - padded[-1][0] <= limit:
                    padded[-1] = (padded[-1][0], max(padded[-1][1], b))
                else:
                    # A short pause (under twice the padding) must not glue
                    # phrases past the chunk limit: cut in the middle of it.
                    mid = max(padded[-1][0] + 1, (prev_end + a0) // 2)
                    padded[-1] = (padded[-1][0], mid)
                    padded.append((mid, b))
            else:
                padded.append((a, b))
            prev_end = max(prev_end, b0)
        chunks: list[tuple[int, int]] = []
        for a, b in padded:
            if chunks and b - chunks[-1][0] <= limit:
                chunks[-1] = (chunks[-1][0], b)
            else:
                chunks.append((a, b))
        return chunks

    def transcribe_bytes(self, audio_bytes: bytes, filename: str = "audio.wav",
                         language: str | None = None, prompt: str | None = None,
                         **kwargs) -> str:
        """Transcribe WAV bytes. `prompt` is ignored (Parakeet has no
        prompting); Groq-only kwargs are accepted and ignored."""
        if not self._ready.is_set():
            if self._fallback is not None:
                return self._fallback.transcribe_bytes(
                    audio_bytes, filename=filename, language=language,
                    prompt=prompt)
            # Model on disk and just loading: worth a short wait. Still
            # downloading (or failed): say so now instead of hanging.
            loading = model_ready(self._model_key) and not self._error
            if not self._ready.wait(20 if loading else 0):
                msg = f"Offline speech model not ready yet ({self.status})"
                now = time.monotonic()
                if self._notify and now - self._last_wait_notice > 20:
                    self._last_wait_notice = now
                    self._notify("Waveform", msg + ".")
                raise RuntimeError(msg)
        samples = _pcm_float(audio_bytes)
        if len(samples) < SAMPLE_RATE // 10:
            return ""
        t0 = time.monotonic()
        spans = self._speech_spans(samples) if self._use_vad else []
        if self._use_vad and sum(b - a for a, b in spans) < MIN_SPEECH_SECS * SAMPLE_RATE:
            log.debug("Parakeet: no speech in %.1fs of audio",
                      len(samples) / SAMPLE_RATE)
            return ""
        if self._use_vad and len(samples) > CHUNK_SECS * SAMPLE_RATE * 1.2:
            chunks = self._chunks(spans, len(samples))
            reused = 0
            parts = []
            for a, b in chunks:
                text, hit = self._decode_cached(samples[a:b])
                reused += hit
                parts.append(text)
            text = " ".join(p for p in parts if p)
            if reused:
                log.info("Parakeet: reused %d of %d chunks decoded while "
                         "you were talking", reused, len(chunks))
        else:
            text, hit = self._decode_cached(samples)
            if hit:
                log.info("Parakeet: reused the check made while you paused")
        log.debug("Parakeet decoded %.1fs audio in %.2fs",
                  len(samples) / SAMPLE_RATE, time.monotonic() - t0)
        return text


_engines: dict[str, ParakeetEngine] = {}
_engines_lock = threading.Lock()


def get_engine(model: str = DEFAULT_MODEL, fallback=None,
               notify=None, hotwords=()) -> ParakeetEngine:
    """Shared engine per model, so rebuilding the pipeline (e.g. after
    saving Settings) never reloads the ~600 MB model. The fallback client is
    refreshed each call so a newly saved API key takes effect."""
    key = model if model in MODELS else DEFAULT_MODEL
    with _engines_lock:
        eng = _engines.get(key)
        if eng is None:
            eng = ParakeetEngine(key, fallback=fallback, notify=notify,
                                 hotwords=hotwords)
            _engines[key] = eng
        else:
            eng._fallback = fallback
            eng.set_hotwords(hotwords)
        return eng
