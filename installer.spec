# -*- mode: python ; coding: utf-8 -*-
# Waveform_Installer.exe: the download for Windows. One file that carries the
# app folder (built first by dictation.spec into dist/Waveform) and shows the
# silver install window (src/win_setup.py). Build: pyinstaller installer.spec

a = Analysis(
    ["src\\win_setup.py"],
    pathex=["."],
    binaries=[],
    datas=[("dist\\Waveform", "app"),
           ("assets/logo_mark.png", "assets"),
           ("assets/fonts/*.ttf", "assets/fonts")],
    hiddenimports=["PySide6.QtCore", "PySide6.QtGui", "PySide6.QtWidgets"],
    hookspath=[],
    runtime_hooks=[],
    # The installer only needs Qt and the install code, not the speech stack.
    excludes=["tkinter", "numpy", "sounddevice", "sherpa_onnx", "pytest",
              "keyboard", "groq", "httpx", "sentry_sdk"],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data)

# Silver card shown while Windows unpacks the installer (a few seconds).
splash = Splash(
    "assets\\splash.png",
    binaries=a.binaries,
    datas=a.datas,
    text_pos=None,
    always_on_top=False,
)

exe = EXE(
    pyz,
    a.scripts,
    splash,
    splash.binaries,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name="Waveform_Installer",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon="assets\\app.ico",
)
