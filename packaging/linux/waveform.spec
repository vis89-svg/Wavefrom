# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the Linux (Ubuntu) build of Waveform.

Builds a one-directory bundle under dist/waveform/ that build_deb.sh packages
into /opt/waveform with a /usr/bin/waveform symlink, desktop entry and icon.
The Windows spec stays in dictation.spec untouched.
"""
from pathlib import Path
import os

from PyInstaller.utils.hooks import collect_all

# On-device Parakeet engine: sherpa-onnx ships its own native libraries
# (onnxruntime, the sherpa C++ core) that PyInstaller must copy verbatim.
_sherpa_datas, _sherpa_bins, _sherpa_hidden = collect_all("sherpa_onnx")

ROOT = Path(os.environ.get("WAVEFORM_ROOT", Path(SPECPATH).resolve().parents[2])).resolve()

datas = [
    (str(ROOT / ".env.example"), "."),
    (str(ROOT / "assets" / "logo_mark.png"), "assets"),
]
for font in sorted((ROOT / "assets" / "fonts").iterdir()):
    if font.is_file():
        datas.append((str(font), "assets/fonts"))

a = Analysis(
    [str(ROOT / "src" / "main.py")],
    pathex=[str(ROOT)],
    binaries=_sherpa_bins,
    datas=datas + _sherpa_datas,
    hiddenimports=[
        "PySide6.QtCore",
        "PySide6.QtGui",
        "PySide6.QtWidgets",
        "PySide6.QtDBus",
        "PySide6.QtNetwork",
        "Xlib",
        "Xlib.X",
        "Xlib.XK",
        "Xlib.display",
        "Xlib.protocol",
        "Xlib.ext.xtest",
        "pyperclip",
        "keyring",
        "dotenv",
        "sounddevice",
        "numpy",
        "PIL",
        "src.parakeet_engine",
        *_sherpa_hidden,
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter.test",
        "numpy.test",
        "pytest",
        "faster_whisper",
        "ctranslate2",
        "tokenizers",
        "huggingface_hub",
        "matplotlib",
        "scipy",
        "pandas",
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="waveform",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="waveform",
)
