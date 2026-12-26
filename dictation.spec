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

# Silver card shown from the first moment the exe runs (it also covers the
# few seconds it takes to install itself), closed once the window is up.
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
    name="Waveform",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    # Run elevated so the global keyboard hook + SendInput can also reach
    # admin/elevated windows (else dictation silently fails there).
    uac_admin=True,
    icon="assets\\app.ico",
)