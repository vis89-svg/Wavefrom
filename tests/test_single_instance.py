"""A second launch asks the running Waveform to show its window."""
import os
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from src import single_instance as si

_app = QApplication.instance() or QApplication([])


def _pump(cond, n=300):
    import time
    for _ in range(n):
        _app.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_second_launch_shows_the_running_window():
    app_id = f"waveform.test.{os.getpid()}"
    shown = []
    assert si.listen_for_show(app_id, lambda: shown.append(1))
    result = {}
    # The second launch blocks while it talks, so run it beside the event loop.
    t = threading.Thread(target=lambda: result.update(
        ok=si.ask_running_to_show(app_id, 2000)))
    t.start()
    assert _pump(lambda: shown == [1])
    t.join(3)
    assert result.get("ok") is True


def test_nobody_listening_falls_back_quickly():
    assert si.ask_running_to_show("waveform.test.nobody-here", 300) is False


def test_leftover_channel_from_a_crash_is_cleared():
    app_id = f"waveform.test.stale.{os.getpid()}"
    assert si.listen_for_show(app_id, lambda: None)
    # A new instance (after a crash) can take over the same channel.
    assert si.listen_for_show(app_id, lambda: None)
