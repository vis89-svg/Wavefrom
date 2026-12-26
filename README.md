# Waveform

A free push-to-talk dictation app for Windows and Ubuntu/Linux: hold a hotkey, speak, release — your words appear as clean, correctly punctuated text wherever your cursor is. Speech recognition runs on your own computer with NVIDIA's Parakeet model (unlimited and offline, no API key needed); Groq's Whisper and LLM APIs remain available for the cloud engine and AI cleanup.

## Features

- **On-device speech engine (default)**: NVIDIA Parakeet TDT 0.6B, run through [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx), with a Silero voice-activity gate so silence never turns into text. The model downloads once on first launch (~480 MB) to `~/.local/share/waveform/models` (Linux) or `%LOCALAPPDATA%\Waveform\models` (Windows), and Groq covers dictation until it's ready. On a 4-thread laptop CPU, 7 s of speech decodes in about 1.2 s. Switch engines in **Settings → Recognition → Speech engine**. Groq's free tier is now capped at 100 requests a day, which live typing uses up within minutes.
- **Real-time streaming transcription** — text appears as you speak, not after you stop.
- **Two modes**: hold-to-talk (`ctrl+win` by default) or tap-to-toggle live typing (`alt+a`).
- **AI cleanup** — removes filler words, fixes grammar/punctuation, corrects obvious mis-transcriptions, while never inventing or dropping content you actually said.
- **On-demand Polish** — a stronger editorial pass (via the floating review panel) for a final grammar/flow polish, with Send-to-cursor and copy-to-clipboard.
- **Accuracy safeguards** — a second, independent decode cross-checks longer dictations and an LLM adjudicates any disagreement; a hallucination-phrase filter drops Whisper's known "stock phrase on silence" artifacts (e.g. "thanks for watching").
- **Glossary & correction map** — teach it your names, jargon, and recurring mis-hearings.
- **History, system tray, floating overlay, autostart** — the everyday-use conveniences.
- **Optional fully offline mode** — local `faster-whisper` inference, no API calls, no internet required.

## Install

Grab the installer from the [latest release](https://github.com/vis89-svg/Wavefrom/releases/latest):

- **Windows**: `Waveform_Installer.exe` — per-user install (no admin rights needed for the installer itself).
- **Ubuntu/Linux**: `Waveform_<version>_amd64.deb` — see the Ubuntu section below.

You'll need a free [Groq API key](https://console.groq.com/keys) — the app links you straight there from Settings the first time you need one.

## Install on Ubuntu / Linux

The same app runs on Ubuntu/Linux. Windows keeps the original Win32 text injection, `keyboard` hotkeys, Credential Locker and Registry autostart; Linux uses X11 hotkeys, XTEST text injection, the system keyring and XDG autostart.

**Recommended session: X11 ("Ubuntu on Xorg").** At the Ubuntu login screen click the gear icon and choose *Ubuntu on Xorg* (it is also selectable from `Settings → System → Users` on some releases).

### Install the `.deb` (recommended)

Download `Waveform_<version>_amd64.deb` from the [latest release](https://github.com/vis89-svg/Wavefrom/releases/latest), then:

```bash
sudo apt install ./Waveform_*_amd64.deb
```

`apt` pulls in the required system libraries (`libportaudio2`, `libnotify-bin`, `xclip`, Qt's XCB dependencies). Launch **Waveform** from the Ubuntu app menu, or run `waveform` in a terminal. Settings, history, logs and `.env` are stored per-user in `~/.config/waveform`; uninstall with `sudo apt remove waveform-dictation`.

### Run from source instead

```bash
sudo apt install python3-venv python3-pip libportaudio2 libnotify-bin xclip
# For PySide6's xcb platform plugin (needed on Xorg):
sudo apt install libxcb-cursor0 libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-render-util0 libxkbcommon-x11-0

git clone https://github.com/vis89-svg/Wavefrom.git
cd Wavefrom
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env    # add GROQ_API_KEY, or paste it in Settings once running
.venv/bin/python -m src.main dictate
```

To build the Ubuntu installer yourself (needs `dpkg-dev` and PyInstaller):

```bash
python3 -m pip install pyinstaller
bash packaging/linux/build_deb.sh      # produces dist/Waveform_<version>_amd64.deb
```

- **Hotkeys & typing**: `ctrl+win` (hold-to-talk) and `alt+a` (tap-to-toggle) work globally in every app, on both Wayland and Xorg, just like on Windows. Waveform reads the keyboard from `/dev/input` and types through a `/dev/uinput` virtual keyboard, which needs your user in the `input` group. The `.deb` adds you automatically; otherwise run `sudo usermod -aG input $USER`, then log out and back in. Remap the hotkeys in Settings as on Windows.
- **Clipboard**: install `xclip` or `xsel` on Xorg, or `wl-clipboard` on Wayland (`sudo apt install wl-clipboard`).
- **Notifications**: uses `notify-send` from `libnotify-bin` when available.
- **Autostart**: the Settings toggle writes `~/.config/autostart/waveform.desktop` (XDG autostart).
- **API key**: `keyring` stores it in the desktop keyring when a Secret Service backend is running (GNOME Keyring / KWallet); otherwise it falls back to `.env`.

### Wayland note

Wayland gives ordinary apps no global keyboard hook or synthetic input, so Waveform works at the kernel level instead (evdev + uinput, the same mechanism as `ydotool`). Once you're in the `input` group, hotkeys and typing work in native Wayland apps, XWayland apps and terminals, with no need to switch to "Ubuntu on Xorg". Text is pasted with Shift+Insert, which also works in terminals. Characters that your layout can't type (emoji, accents, non-US layouts) are pasted rather than typed.

Without `input` group access the app falls back to X11 polling and XTEST, which on Wayland only reach XWayland windows.

### Tests on Linux

```bash
.venv/bin/pip install pytest
QT_QPA_PLATFORM=offscreen .venv/bin/pytest tests/
```

## Usage

| Action | Hotkey |
|---|---|
| Hold-to-talk (types once, cleaned, on release) | `ctrl+win` |
| Tap-to-toggle live typing | `alt+a` |

Both hotkeys are remappable in Settings. After a dictation finishes, a small review panel lets you Polish, Send, or copy the result.

## Building from source

```powershell
git clone https://github.com/vis89-svg/Wavefrom.git
cd Wavefrom
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python -m src.main dictate
```

Copy `.env.example` to `.env` and add your `GROQ_API_KEY` (or paste it into Settings once running — either goes to the OS credential store when available).

To build the Windows installer yourself:

```powershell
.\build.ps1                              # produces dist\Waveform_Installer.exe
```

The app is built as a folder (`dist\Waveform`, so it starts instantly) and
`Waveform_Installer.exe` carries it inside. The installer shows a silver
window (Install -> progress bar -> Open Waveform), installs per user to
`%LOCALAPPDATA%\Programs\Waveform` (no admin prompt; History and settings
from older versions are kept), adds Start menu / desktop shortcuts and a
Settings > Apps entry. Waveform then shows the same first-run walkthrough as
on Ubuntu.

Both installers are built by [GitHub Actions](.github/workflows/release.yml):
every push to `developer` builds them (download from the run's page); a `v*`
tag also publishes a release.

## Optional: fully offline mode

```powershell
.venv\Scripts\pip install -r requirements-optional.txt
```

Then enable `local_engine` in Settings — dictation runs entirely on-device via `faster-whisper`, no network calls.

## Tests

```powershell
.venv\Scripts\pip install pytest
.venv\Scripts\pytest tests/
```

## How it works

Mic audio is captured in short overlapping slices and transcribed as you speak (Groq `whisper-large-v3-turbo`), stitched together with an overlap-diff merge for the live "text appears as you talk" feel. On release, a longer dictation gets a second full-audio pass — optionally cross-checked against a second model — before an LLM cleanup pass produces the final text.
