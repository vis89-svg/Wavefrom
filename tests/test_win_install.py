"""Tests for the Windows self-installer (src/win_install.py).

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


def test_installs_unless_running_the_installed_copy(tmp_path):
    p = _places(tmp_path)
    download = tmp_path / "Downloads" / "Waveform_Installer.exe"
    download.parent.mkdir(parents=True)
    download.write_bytes(b"exe")
    assert wi.needs_install(download, p)
    p.install_dir.mkdir(parents=True)
    p.exe.write_bytes(b"exe")
    assert not wi.needs_install(p.exe, p)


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


def test_copy_exe_replaces_an_older_copy(tmp_path):
    src = tmp_path / "new.exe"
    src.write_bytes(b"v2")
    dest = tmp_path / "Programs" / "Waveform" / "Waveform.exe"
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"v1")
    wi.copy_exe(src, dest)
    assert dest.read_bytes() == b"v2"
    assert not dest.with_suffix(".new").exists()


def test_not_frozen_never_installs():
    assert wi.run_setup_if_needed() is False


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
    src = tmp_path / "Downloads" / "Waveform_Installer.exe"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"exe")
    written = {}
    monkeypatch.setattr(wi, "close_running", lambda *a, **k: None)
    monkeypatch.setattr(wi, "write_uninstall_entry", lambda v, *a: written.update(v))
    monkeypatch.setattr(wi, "read_value", lambda *a: None)
    exe = wi.install(src, p)
    assert exe == p.exe and exe.read_bytes() == b"exe"
    assert all(link.is_file() for link in p.shortcuts)
    assert written["UninstallString"] == f'"{p.exe}" --uninstall'
