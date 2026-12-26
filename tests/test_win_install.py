"""Tests for the Windows installer (src/win_install.py, src/win_setup.py).

The path and file logic runs everywhere; the registry, shortcut and full
install tests run only on Windows (the GitHub Windows build runs them).
"""
import sys
from pathlib import Path

import pytest

from src import win_install as wi

on_windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")


def _places(tmp_path: Path) -> wi.Places:
    return wi.Places(install_dir=tmp_path / "Programs" / "Waveform",
                     start_menu=tmp_path / "StartMenu",
                     desktop=tmp_path / "Desktop")


def test_default_place_is_the_old_install_folder(monkeypatch, tmp_path):
    # Same folder the Inno installer used, so History and settings carry over.
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert wi.default_places().install_dir == tmp_path / "Programs" / "Waveform"


def test_uninstall_entry_points_at_the_installed_exe(tmp_path):
    p = _places(tmp_path)
    e = wi.uninstall_entry(p, 90 * 1024 * 1024)
    assert e["DisplayName"] == "Waveform"
    assert e["UninstallString"] == f'"{p.exe}" --uninstall'
    assert e["EstimatedSize"] == 90 * 1024
    assert e["NoModify"] == 1 and e["DisplayIcon"].startswith(str(p.exe))


def _app(root: Path, version: bytes) -> Path:
    """A fake app folder like dist/Waveform."""
    app = root / "app"
    (app / "_internal" / "sub").mkdir(parents=True)
    (app / "Waveform.exe").write_bytes(version)
    (app / "_internal" / "lib.dll").write_bytes(version * 100)
    (app / "_internal" / "sub" / "data.bin").write_bytes(version * 50)
    return app


def test_copy_app_installs_a_fresh_folder(tmp_path):
    dest = tmp_path / "Programs" / "Waveform"
    dest.mkdir(parents=True)
    seen = []
    wi.copy_app(_app(tmp_path, b"v2"), dest, lambda f, t: seen.append(f))
    assert (dest / "Waveform.exe").read_bytes() == b"v2"
    assert (dest / "_internal" / "sub" / "data.bin").read_bytes() == b"v2" * 50
    assert not (dest / ".installing").exists()
    assert seen and seen == sorted(seen) and seen[-1] == 1.0


def test_update_replaces_app_but_keeps_history_and_settings(tmp_path):
    dest = tmp_path / "Programs" / "Waveform"
    (dest / "_internal").mkdir(parents=True)
    (dest / "Waveform.exe").write_bytes(b"v1")
    (dest / "_internal" / "stale.dll").write_bytes(b"old")
    (dest / "history.db").write_bytes(b"my dictations")
    (dest / "settings.json").write_text('{"user_name": "Vishag"}')
    (dest / "logs").mkdir()
    (dest / "logs" / "dictation.log").write_text("log")
    wi.copy_app(_app(tmp_path, b"v2"), dest)
    assert (dest / "Waveform.exe").read_bytes() == b"v2"
    assert not (dest / "_internal" / "stale.dll").exists()     # old files gone
    assert (dest / "history.db").read_bytes() == b"my dictations"
    assert "Vishag" in (dest / "settings.json").read_text()
    assert (dest / "logs" / "dictation.log").read_text() == "log"


def test_update_over_the_old_one_file_version(tmp_path):
    # 1.4.x installed a single Waveform.exe; the folder version replaces it.
    dest = tmp_path / "Programs" / "Waveform"
    dest.mkdir(parents=True)
    (dest / "Waveform.exe").write_bytes(b"onefile")
    wi.copy_app(_app(tmp_path, b"v2"), dest)
    assert (dest / "Waveform.exe").read_bytes() == b"v2"
    assert (dest / "_internal" / "lib.dll").exists()


def test_failed_copy_leaves_the_old_install_working(tmp_path, monkeypatch):
    dest = tmp_path / "Programs" / "Waveform"
    dest.mkdir(parents=True)
    (dest / "Waveform.exe").write_bytes(b"v1")
    real = wi.shutil.copy2
    calls = {"n": 0}

    def flaky(a, b, *k, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        return real(a, b, *k, **kw)
    monkeypatch.setattr(wi.shutil, "copy2", flaky)
    with pytest.raises(OSError):
        wi.copy_app(_app(tmp_path, b"v2"), dest)
    assert (dest / "Waveform.exe").read_bytes() == b"v1"      # untouched


def test_install_app_refuses_an_empty_payload(tmp_path):
    (tmp_path / "app").mkdir()
    with pytest.raises(FileNotFoundError):
        wi.install_app(tmp_path / "app", _places(tmp_path))


def test_has_old_data(tmp_path):
    p = _places(tmp_path)
    p.install_dir.mkdir(parents=True)
    assert not wi.has_old_data(p)
    (p.install_dir / "settings.json").write_text("{}")
    assert wi.has_old_data(p)


def test_uninstall_keeps_data_unless_asked(tmp_path):
    p = _places(tmp_path)
    keep = wi.uninstall_command(p, delete_data=False)
    assert "_internal" in keep and "Waveform.exe" in keep
    assert f'rmdir /s /q "{p.install_dir}"' not in keep
    assert wi.uninstall_command(p, delete_data=True) == f'rmdir /s /q "{p.install_dir}"'


def test_installer_finds_its_payload():
    from src.win_setup import payload_dir
    assert payload_dir().name == "app"


@on_windows
def test_registry_entry_round_trip():
    key = r"Software\WaveformTest\Uninstall"
    try:
        wi.write_uninstall_entry({"DisplayName": "Waveform", "NoModify": 1}, key)
        assert wi.read_value(key, "DisplayName") == "Waveform"
        assert wi.read_value(key, "NoModify") == "1"
    finally:
        wi.delete_key(key)
        wi.delete_key(r"Software\WaveformTest")
    assert wi.read_value(key, "DisplayName") is None


@on_windows
def test_shortcut_is_created(tmp_path):
    target = tmp_path / "Waveform.exe"
    target.write_bytes(b"exe")
    link = tmp_path / "menu" / "Waveform.lnk"
    wi.make_shortcut(link, target)
    assert link.is_file()


@on_windows
def test_full_install_into_temp_folders(tmp_path, monkeypatch):
    p = _places(tmp_path)
    written = {}
    monkeypatch.setattr(wi, "close_running", lambda *a, **k: None)
    monkeypatch.setattr(wi, "write_uninstall_entry", lambda v, *a: written.update(v))
    monkeypatch.setattr(wi, "read_value", lambda *a: None)
    exe = wi.install_app(_app(tmp_path, b"v2"), p)
    assert exe == p.exe and exe.read_bytes() == b"v2"
    assert all(link.is_file() for link in p.shortcuts)
    assert written["UninstallString"] == f'"{p.exe}" --uninstall'
