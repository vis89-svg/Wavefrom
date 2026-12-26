from PyInstaller.utils.hooks import collect_all

_sherpa_datas, _sherpa_bins, _sherpa_hidden = collect_all('sherpa_onnx')

# -*- mode: python ; coding: utf-8 -*-

block_cipher = None

a = Analysis(
    ["src\\main.py"],
    pathex=["."],
    binaries=_sherpa_bins,
    datas=[(".env.example", "."), ("assets/logo_mark.png", "assets"),
           ("assets/fonts/*.ttf", "assets/fonts"), ("assets/fonts/Inter-OFL.txt", "assets/fonts")] + _sherpa_datas,
    hiddenimports=["keyboard", "PySide6.QtCore", "PySide6.QtGui", "PySide6.QtWidgets", "PySide6.QtDBus", "PySide6.QtNetwork", "sounddevice", "src.parakeet_engine", *_sherpa_hidden],
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter.test", "numpy.test", "pytest"],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

# Built as a folder (dist/Waveform/Waveform.exe + _internal), not one file:
# it starts straight away instead of unpacking ~300 MB on every launch.
# Waveform_Installer.exe (installer.spec) carries this folder and installs it.
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Waveform",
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
    # Runs as the normal user (no admin prompt on every launch), like on
    # Ubuntu. Dictation into windows opened "as administrator" needs
    # Waveform itself to be started as administrator.
    icon="assets\\app.ico",
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name="Waveform",
)
