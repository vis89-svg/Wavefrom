"""Parakeet engine: model detection, settings migration, fallback while loading.

No model download or sherpa-onnx inference happens here; a separate
benchmark (run manually) covers real decoding."""
import io
import time
import json
import wave

import numpy as np

import src.parakeet_engine as pe


def _wav(samples: np.ndarray, rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.astype(np.int16).tobytes())
    return buf.getvalue()


def test_is_parakeet():
    assert pe.is_parakeet("parakeet-en") and pe.is_parakeet("parakeet-multi")
    assert not pe.is_parakeet("small") and not pe.is_parakeet(None)


def test_models_dir_respects_xdg(monkeypatch, tmp_path):
    monkeypatch.setattr(pe, "IS_WINDOWS", False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert pe.models_dir() == tmp_path / "waveform" / "models"


def test_model_ready_needs_every_file(monkeypatch, tmp_path):
    monkeypatch.setattr(pe, "models_dir", lambda: tmp_path)
    spec = pe.MODELS["parakeet-en"]
    folder = tmp_path / spec.folder
    folder.mkdir()
    assert not pe.model_ready("parakeet-en")
    for name in ("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx",
                 "tokens.txt"):
        (folder / name).write_bytes(b"x")
    assert not pe.model_ready("parakeet-en")  # VAD still missing
    (tmp_path / pe.VAD_FILE).write_bytes(b"x")
    assert pe.model_ready("parakeet-en")


def test_pcm_float_resamples_and_scales():
    out = pe._pcm_float(_wav(np.full(8000, 16384), rate=8000))
    assert len(out) == 16000
    assert abs(float(out.mean()) - 0.5) < 1e-3


def test_uses_fallback_until_model_is_ready(monkeypatch):
    monkeypatch.setattr(pe.ParakeetEngine, "_load", lambda self: None)

    class Groq:
        def __init__(self):
            self.kwargs = None

        def transcribe_bytes(self, audio, **kw):
            self.kwargs = kw
            return "from groq"

    groq = Groq()
    eng = pe.ParakeetEngine("parakeet-en", fallback=groq)
    assert eng.is_local and not eng.ready
    text = eng.transcribe_bytes(_wav(np.zeros(16000)), language="en",
                                prompt="p", verbose=True)
    assert text == "from groq"
    assert "verbose" not in groq.kwargs  # Groq-only flags not forwarded blindly


def test_get_engine_is_shared_and_refreshes_fallback(monkeypatch):
    monkeypatch.setattr(pe.ParakeetEngine, "_load", lambda self: None)
    monkeypatch.setattr(pe, "_engines", {})
    a = pe.get_engine("parakeet-en", fallback="old")
    b = pe.get_engine("parakeet-en", fallback="new")
    assert a is b and b._fallback == "new"


def test_v4_settings_move_to_parakeet(tmp_path, monkeypatch):
    import src.config as config
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"version": 4, "local_engine": False,
                                "local_model": "small", "language": "en"}))
    monkeypatch.setattr(config, "SETTINGS_FILE", path)
    s = config.load_settings()
    assert s.local_engine is True and s.local_model == "parakeet-en"
    assert json.loads(path.read_text())["version"] == config.SETTINGS_VERSION


def test_v4_migration_keeps_a_chosen_local_whisper(tmp_path, monkeypatch):
    import src.config as config
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"version": 4, "local_engine": True,
                                "local_model": "medium"}))
    monkeypatch.setattr(config, "SETTINGS_FILE", path)
    s = config.load_settings()
    assert s.local_engine is True and s.local_model == "medium"


def test_chunks_merge_pad_and_cap_at_pauses():
    rate = pe.SAMPLE_RATE
    spans = [(1 * rate, 3 * rate), (3 * rate + 1000, 6 * rate),   # one phrase
             (8 * rate, 12 * rate), (20 * rate, 22 * rate)]
    chunks = pe.ParakeetEngine._chunks(spans, 30 * rate)
    # every chunk <= CHUNK_SECS, boundaries only between speech spans
    assert all(b - a <= pe.CHUNK_SECS * rate for a, b in chunks)
    assert chunks[0][0] == 1 * rate - pe._PAD
    assert chunks[-1] == (20 * rate - pe._PAD, 22 * rate + pe._PAD)
    covered = lambda x: any(a <= x < b for a, b in chunks)
    assert all(covered(a) and covered(b - 1) for a, b in spans)


def test_without_fallback_reports_download_instead_of_hanging(monkeypatch, tmp_path):
    import time
    monkeypatch.setattr(pe.ParakeetEngine, "_load", lambda self: None)
    monkeypatch.setattr(pe, "models_dir", lambda: tmp_path)  # model absent
    notes = []
    eng = pe.ParakeetEngine("parakeet-en", fallback=None,
                            notify=lambda t, m: notes.append(m))
    eng._progress = 0.42
    t0 = time.monotonic()
    try:
        eng.transcribe_bytes(_wav(np.zeros(16000)))
    except RuntimeError as e:
        assert "downloading 42%" in str(e)
    else:
        raise AssertionError("expected RuntimeError")
    assert time.monotonic() - t0 < 1.0
    assert notes and "42%" in notes[0]


def test_groq_off_forces_local_engine_and_no_cleanup(monkeypatch):
    import src.main as main
    from src.config import Settings
    monkeypatch.setattr(pe.ParakeetEngine, "_load", lambda self: None)
    monkeypatch.setattr(pe, "_engines", {})
    s = Settings(groq_enabled=False, local_engine=False, cleanup_model="x")
    transcriber, cleaner, _ = main._build_pipeline(s, "gsk_test", inject=False)
    assert isinstance(transcriber, pe.ParakeetEngine)
    assert transcriber._fallback is None and cleaner is None
    assert not s.use_cloud


def test_groq_on_keeps_cloud_engine_and_cleanup():
    import src.main as main
    from src.config import Settings
    from src.transcribe import TranscriptionClient
    s = Settings(groq_enabled=True, local_engine=False)
    transcriber, cleaner, _ = main._build_pipeline(s, "gsk_test", inject=False)
    assert isinstance(transcriber, TranscriptionClient) and cleaner is not None


def test_prefetch_at_pause_caches_the_whole_short_clip(monkeypatch, tmp_path):
    monkeypatch.setattr(pe.ParakeetEngine, "_load", lambda self: None)
    eng = pe.ParakeetEngine("parakeet-en", fallback=None)
    eng._ready.set()
    calls = []
    eng._decode = lambda samples: calls.append(len(samples)) or "hello there"
    eng._speech_spans = lambda samples: [(0, len(samples))]
    audio = _wav((np.sin(np.arange(16000 * 3) / 5) * 0.3))
    assert eng.prefetch(audio) == 0                      # not paused: nothing
    assert eng.prefetch(audio, include_last=True) == 1   # paused: decoded
    assert eng.transcribe_bytes(audio) == "hello there"  # release: reused
    assert len(calls) == 1


class _Resp:
    def __init__(self, data, status=200, total=None):
        self._data, self.status = data, status
        self.headers = {"Content-Length": str(len(data) if total is None else total)}

    def read(self, n):
        out, self._data = self._data[:n], self._data[n:]
        return out

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_download_resumes_and_retries(monkeypatch, tmp_path):
    import src.parakeet_engine as P
    body = bytes(range(256)) * 40            # 10 KB
    calls = []

    def fake_urlopen(req, timeout=None):
        rng = req.get_header("Range")
        calls.append(rng)
        if len(calls) == 1:                  # first try: drops half way
            return _Resp(body[:4000], total=len(body))
        start = int(rng.split("=")[1].rstrip("-"))
        return _Resp(body[start:], status=206)

    monkeypatch.setattr(P.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(P.time, "sleep", lambda s: None)
    dest = tmp_path / "model.tar.bz2"
    P._download("http://x/model", dest)
    assert dest.read_bytes() == body
    assert calls == [None, "bytes=4000-"]    # second try resumed, not restarted
    assert not (tmp_path / "model.tar.bz2.part").exists()


def test_download_keeps_partial_file_for_next_start(monkeypatch, tmp_path):
    import src.parakeet_engine as P
    body = b"x" * 5000

    def broken(req, timeout=None):
        if req.get_header("Range"):
            raise OSError("network down")
        return _Resp(body[:2000], total=len(body))

    monkeypatch.setattr(P.urllib.request, "urlopen", broken)
    monkeypatch.setattr(P.time, "sleep", lambda s: None)
    dest = tmp_path / "m.bin"
    try:
        P._download("http://x/m", dest, tries=3)
        raise AssertionError("should have failed")
    except OSError:
        pass
    assert (tmp_path / "m.bin.part").stat().st_size == 2000   # kept to resume


def test_retry_reloads_after_an_error(monkeypatch):
    import src.parakeet_engine as P
    t = P.ParakeetEngine.__new__(P.ParakeetEngine)
    import threading
    t._lock, t._ready, t._error = threading.Lock(), threading.Event(), "boom"
    started = []
    monkeypatch.setattr(P.ParakeetEngine, "_load", lambda self: started.append(1))
    t.retry()
    for _ in range(100):
        if started:
            break
        time.sleep(0.01)
    assert started == [1] and t._error is None
    t._error = None
    t.retry()                                # nothing to retry
    time.sleep(0.05)
    assert started == [1]


def test_download_reports_100_percent_at_the_end(monkeypatch, tmp_path):
    import src.parakeet_engine as P
    body = b"y" * 3000
    monkeypatch.setattr(P.urllib.request, "urlopen",
                        lambda req, timeout=None: _Resp(body))
    seen = []
    P._download("http://x/m", tmp_path / "m.bin", progress=seen.append)
    assert seen and seen[-1] == 1.0


def test_short_pauses_still_cut_chunks_at_the_limit():
    """Phrases with pauses under twice the padding used to be glued into
    one chunk past CHUNK_SECS (65 s of fast speech became one piece)."""
    R = pe.SAMPLE_RATE
    spans, t = [], 0.0
    for _ in range(20):
        spans.append((int(t * R), int((t + 3) * R)))
        t += 3.3                                 # 0.3 s pauses
    chunks = pe.ParakeetEngine._chunks(spans, int(t * R))
    assert len(chunks) > 1
    assert all(b - a <= pe.CHUNK_SECS * R for a, b in chunks)
    assert chunks[0][0] == 0
    for (a1, b1), (a2, b2) in zip(chunks, chunks[1:]):
        assert b1 <= a2                          # no overlap, cut in a pause
    for a, b in spans:                           # every phrase kept whole
        assert any(ca <= a and b <= cb for ca, cb in chunks)


def test_extract_one_pass_matches_and_skips_samples(tmp_path):
    import tarfile
    src = tmp_path / "src" / "model-folder"
    (src / "test_wavs").mkdir(parents=True)
    (src / "encoder.int8.onnx").write_bytes(b"E" * 5000)
    (src / "tokens.txt").write_text("a 0\nb 1\n")
    (src / "test_wavs" / "0.wav").write_bytes(b"W" * 100)
    archive = tmp_path / "m.tar.bz2"
    with tarfile.open(archive, "w:bz2") as tar:
        tar.add(src, arcname="model-folder")
    opened = []
    real_open = tarfile.open

    def spy(*a, **k):
        opened.append(a[1] if len(a) > 1 else k.get("mode"))
        return real_open(*a, **k)

    tarfile.open = spy
    try:
        pe._extract_one_pass(archive, tmp_path / "out")
    finally:
        tarfile.open = real_open
    out = tmp_path / "out" / "model-folder"
    assert opened == ["r|bz2"]                    # streamed: read once
    assert (out / "encoder.int8.onnx").read_bytes() == b"E" * 5000
    assert (out / "tokens.txt").read_text() == "a 0\nb 1\n"
    assert not (out / "test_wavs" / "0.wav").exists()
