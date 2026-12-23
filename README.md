# Waveform

A free push-to-talk dictation app for Windows and Ubuntu/Linux: hold a hotkey, speak, release — your words appear as clean, correctly punctuated text wherever your cursor is. Built on Groq's free-tier Whisper + LLM APIs instead of a paid subscription.

## Features

- **Real-time streaming transcription** — text appears as you speak, not after you stop.
- **Two modes**: hold-to-talk (`ctrl+win` by default) or tap-to-toggle live typing (`ctrl+alt+d`).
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

- **Hotkeys**: `ctrl+win` (hold-to-talk) and `ctrl+alt+d` (tap-to-toggle) work globally on X11/Xorg without root; remap them in Settings as on Windows.
- **Clipboard**: install `xclip` or `xsel` on Xorg, or `wl-clipboard` on Wayland (`sudo apt install wl-clipboard`).
- **Notifications**: uses `notify-send` from `libnotify-bin` when available.
- **Autostart**: the Settings toggle writes `~/.config/autostart/waveform.desktop` (XDG autostart).
- **API key**: `keyring` stores it in the desktop keyring when a Secret Service backend is running (GNOME Keyring / KWallet); otherwise it falls back to `.env`.

### Wayland note

Ubuntu's default Wayland session has limitations because Wayland does not expose a global keyboard hook or permit synthetic input across arbitrary apps:

- XTEST (used by this app) can type into windows running through XWayland, and the X11 hotkey poller works while an XWayland app has focus.
- For typing into native Wayland apps, install `ydotool` (`sudo apt install ydotool`) and make sure its daemon is running; the app prefers `ydotool` automatically when available.
- For system-wide hotkeys and reliable text injection across all apps, log in with **Ubuntu on Xorg**.

### Tests on Linux

```bash
.venv/bin/pip install pytest
QT_QPA_PLATFORM=offscreen .venv/bin/pytest tests/
```

## Usage

| Action | Hotkey |
|---|---|
| Hold-to-talk (types once, cleaned, on release) | `ctrl+win` |
| Tap-to-toggle live typing | `ctrl+alt+d` |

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

To build the standalone `dictation.exe` and installer yourself:

```powershell
.\build.ps1                              # produces dist\dictation.exe
iscc voiceflow_install.iss               # produces Output\Waveform_Installer.exe (needs Inno Setup)
```

Releases are also built automatically by [GitHub Actions](.github/workflows/release.yml) — push a `v*` tag, or run the workflow manually from the Actions tab.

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
