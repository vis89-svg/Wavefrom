"""Tests for the first-run setup window and runtime client swapping."""
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from src.streaming import DictationEngine
from src.config import Config
from src.ui.setup_window import SetupWindow, _pretty_hotkey

_app = QApplication.instance() or QApplication([])


def _wait_for(cond, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        _app.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_pretty_hotkey():
    assert _pretty_hotkey("ctrl+win") == "Ctrl + Win"


def test_valid_key_is_saved_and_unlocks_try_step():
    saved, hooks = [], []
    win = SetupWindow("ctrl+win", on_key_saved=lambda: hooks.append(1),
                      save_key=saved.append,
                      check_key=lambda k: (True, "Key works and is saved."))
    assert not win._try_box.isEnabled()
    win._key_edit.setText("  gsk_test  ")
    win._on_save_key()
    assert _wait_for(lambda: win._done_btn.isEnabled())
    assert saved == ["gsk_test"]
    assert hooks == [1]
    assert win._try_box.isEnabled()
    win._try_box.setPlainText("Typed by hand")
    assert win._try_status.text() == ""     # typing alone doesn't pass
    win._try_box.clear()
    win._dictated = True                    # a real dictation finished
    win._try_box.setPlainText("Hello, this is my first dictation.")
    assert "It works" in win._try_status.text()


def test_rejected_key_is_not_saved():
    saved = []
    win = SetupWindow("ctrl+win", save_key=saved.append,
                      check_key=lambda k: (False, "Groq rejected this key."))
    win._key_edit.setText("gsk_bad")
    win._on_save_key()
    assert _wait_for(lambda: win._save_btn.isEnabled())
    assert saved == []
    assert "rejected" in win._key_status.text()
    assert not win._done_btn.isEnabled()
    assert not win._try_box.isEnabled()


def test_empty_key_shows_hint_without_checking():
    calls = []
    win = SetupWindow("ctrl+win", check_key=lambda k: calls.append(k) or (True, ""))
    win._on_save_key()
    assert calls == []
    assert "Paste your key" in win._key_status.text()


def test_engine_set_clients_swaps_transcriber_and_cleaner():
    engine = DictationEngine(Config(), transcriber="old-t", cleaner="old-c")
    engine.set_clients("new-t", None)
    assert engine._transcriber == "new-t"
    assert engine._cleaner is None


def test_local_flow_pages_and_model_progress():
    win = SetupWindow("ctrl+win", local=True, open_mic=False,
                      keyboard_problem=lambda: "",
                      model_status=lambda: "downloading 50%")
    assert win.page_names() == ["welcome", "model", "mic", "try", "ready"]
    assert win._done_btn.isEnabled() and win._try_box.isEnabled()
    win._go(1)
    assert win._m_text.text() == f"{win._model_mb // 2} of {win._model_mb} MB"


def test_keyboard_step_only_when_access_is_blocked():
    win = SetupWindow("ctrl+win", local=True, open_mic=False,
                      keyboard_problem=lambda: "blocked")
    assert "keyboard" in win.page_names()


def test_mic_states_follow_level():
    win = SetupWindow("ctrl+win", local=True, open_mic=False,
                      keyboard_problem=lambda: "")
    win._go(win.page_names().index("mic"))
    assert win.mic_state == "listening"
    win.feed_level(-40)
    win._mic_tick()
    assert win.mic_state == "quiet"
    win.feed_level(-20)
    win._mic_tick()
    assert win.mic_state == "good"


def test_low_space_blocks_next(monkeypatch):
    import src.ui.setup_window as S
    monkeypatch.setattr(S, "free_space_ok", lambda *a, **k: False)
    monkeypatch.setattr(S, "_model_info", lambda: (482, lambda: False))
    win = SetupWindow("ctrl+win", local=True, open_mic=False,
                      keyboard_problem=lambda: "")
    win._finish_check()
    assert not win._next.isEnabled()
    assert "Not enough space" in win._chk_text.text()


def test_needs_setup(tmp_path, monkeypatch):
    import src.config as C
    from src.ui import setup_window as S
    monkeypatch.setattr(C, "BASE_DIR", tmp_path)
    assert S.needs_setup()
    assert S.needs_setup(use_cloud=True, api_key="")
    S.mark_setup_done()
    assert not S.needs_setup()
    assert S.needs_setup(use_cloud=True, api_key="")


def test_needs_setup_ignores_empty_history(tmp_path, monkeypatch):
    """A fresh install already has an empty history.db (the app creates it
    at start) and must still show setup; an older install with saved
    dictations but no marker must not."""
    import sqlite3
    import src.config as C
    from src.ui import setup_window as S
    monkeypatch.setattr(C, "BASE_DIR", tmp_path)
    db = tmp_path / "history.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE dictations (id INTEGER PRIMARY KEY, ts TEXT, text TEXT)")
    conn.commit()
    assert S.needs_setup()
    conn.execute("INSERT INTO dictations (ts, text) VALUES ('t', 'hello')")
    conn.commit()
    conn.close()
    assert not S.needs_setup()
    db.write_bytes(b"not a database")
    assert S.needs_setup()


def test_closing_setup_opens_the_app_once(tmp_path, monkeypatch):
    """On first run only the setup window shows; the main window opens when
    setup is finished or closed early, and only once."""
    import src.config as C
    monkeypatch.setattr(C, "BASE_DIR", tmp_path)
    for finish in (True, False):
        opened = []
        win = SetupWindow("ctrl+win", local=True, open_mic=False,
                          keyboard_problem=lambda: "",
                          on_close=lambda: opened.append(1))
        win.show()
        if finish:
            win._finish()
        else:
            win.close()
        win.close()
        assert opened == [1]


def _local_win(**kw):
    kw.setdefault("keyboard_problem", lambda: "")
    return SetupWindow("ctrl+win", local=True, open_mic=False, **kw)


def _click_next(win):
    win._next.click()
    _app.processEvents()


def test_no_back_arrow_on_any_page():
    win = _local_win(model_status=lambda: "ready")
    assert not hasattr(win, "_back")
    for i in range(len(win.page_names())):
        win._go(i)
        assert win.current_page() == win.page_names()[i]


def test_model_page_locks_next_until_the_model_is_ready():
    st = {"v": "downloading 40%"}
    win = _local_win(model_status=lambda: st["v"])
    win._go(win.page_names().index("model"))
    assert not win._next.isEnabled()
    _click_next(win)
    assert win.current_page() == "model"      # can't skip the download
    st["v"] = "downloading 99%"
    win._model_tick()
    assert win._m_inst_fx.opacity() == 0       # still downloading
    st["v"] = "downloading 100%"
    win._model_tick()
    mb = win._model_mb
    assert win._m_text.text() == f"{mb} of {mb} MB"
    assert win._m_inst_fx.opacity() == 1       # "Installing..." shows
    assert not win._next.isEnabled()
    st["v"] = "loading"                        # recognizer building
    win._model_tick()
    assert not win._next.isEnabled()
    st["v"] = "ready"
    win._model_tick()
    assert _wait_for(lambda: win._next.isEnabled())   # fades in after it
    _click_next(win)
    assert win.current_page() == "mic"


def test_model_error_offers_try_again():
    st = {"v": "error: connection reset"}
    retries = []
    win = _local_win(model_status=lambda: st["v"],
                     retry_model=lambda: (retries.append(1),
                                          st.update(v="downloading 60%")))
    win._go(win.page_names().index("model"))
    assert not win._m_retry.isHidden()
    assert not win._next.isEnabled()
    win._m_retry.click()
    assert retries == [1]
    assert win._m_retry.isHidden()
    assert win._m_text.text().startswith(f"{round(0.6 * win._model_mb)} of")


def test_mic_page_locks_next_until_a_voice_is_heard():
    win = _local_win()
    win._go(win.page_names().index("mic"))
    assert not win._next.isEnabled()
    win.feed_level(-40)
    win._mic_tick()
    assert not win._next.isEnabled()          # too quiet doesn't count
    win.feed_level(-20)
    win._mic_tick()
    assert win._next.isEnabled()
    win.feed_level(-90)                       # going quiet again keeps it
    for _ in range(80):
        win._mic_tick()
    assert win._next.isEnabled()


def test_try_page_locks_next_until_a_real_dictation():
    win = _local_win()
    win._go(win.page_names().index("try"))
    assert not win._next.isEnabled()
    win._try_box.setPlainText("typed by hand")
    assert not win._next.isEnabled()
    win._try_box.clear()
    win.note_dictation()
    win._try_box.setPlainText("Hello from my voice.")
    assert win._next.isEnabled()
    _click_next(win)
    assert win.current_page() == "ready"


def test_keyboard_page_locks_next_until_access_works():
    blocked = {"v": "blocked"}
    win = _local_win(keyboard_problem=lambda: blocked["v"])
    win._go(win.page_names().index("keyboard"))
    assert not win._next.isEnabled()
    win._recheck_keyboard()
    assert not win._next.isEnabled()
    blocked["v"] = ""
    win._recheck_keyboard()
    assert win._next.isEnabled()


def test_closing_early_keeps_setup_for_next_start(tmp_path, monkeypatch):
    import src.config as C
    from src.ui import setup_window as S
    monkeypatch.setattr(C, "BASE_DIR", tmp_path)
    win = _local_win(model_status=lambda: "ready")
    win.show()
    win.close()
    assert S.needs_setup()
    win = _local_win(model_status=lambda: "ready")
    win.show()
    win._finish()
    assert not S.needs_setup()


def test_after_windows_install_setup_starts_at_speech_model():
    """The Windows installer already showed the welcome and system check."""
    win = SetupWindow("ctrl+win", local=True, open_mic=False,
                      model_status=lambda: "downloading 10%",
                      keyboard_problem=lambda: "", skip_welcome=True)
    assert win.current_page() == "model"
    assert win._brand.isVisibleTo(win)
    win.close()
