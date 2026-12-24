#!/usr/bin/env bash
# Build the Ubuntu/Debian installer for Waveform:
#   dist/Waveform_<version>_<arch>.deb
#
# Requires: Python with project requirements + pyinstaller, dpkg-deb, PIL.
# Usage: bash packaging/linux/build_deb.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
PYTHON="${PYTHON:-python3}"
VERSION="${VERSION:-$(sed -n 's/^VERSION = "\(.*\)"/\1/p' "$ROOT/src/version.py")}"
ARCH="${DEB_ARCH:-$(dpkg --print-architecture)}"
OUT_DIR="${OUT_DIR:-$ROOT/dist}"
BUILD_DIR="${BUILD_DIR:-$ROOT/build/linux-deb}"
PKG_NAME="waveform-dictation"

if [ -z "$VERSION" ]; then
    echo "Could not determine version from src/version.py" >&2
    exit 1
fi
if ! command -v dpkg-deb >/dev/null 2>&1; then
    echo "dpkg-deb is required (sudo apt install dpkg-dev)" >&2
    exit 1
fi

rm -rf "$BUILD_DIR"
mkdir -p "$BUILD_DIR/dist" "$BUILD_DIR/work" "$OUT_DIR"

# Run PyInstaller from the build directory, not the repo root: the repo ships
# a Windows-only vendored PyInstaller folder that would otherwise shadow the
# Linux PyInstaller package installed in site-packages.
export WAVEFORM_ROOT="$ROOT"
cd "$BUILD_DIR"
if "$PYTHON" -c "import PyInstaller" >/dev/null 2>&1; then
    "$PYTHON" -m PyInstaller --noconfirm --clean \
        --distpath "$BUILD_DIR/dist" --workpath "$BUILD_DIR/work" \
        "$SCRIPT_DIR/waveform.spec"
elif command -v pyinstaller >/dev/null 2>&1; then
    pyinstaller --noconfirm --clean \
        --distpath "$BUILD_DIR/dist" --workpath "$BUILD_DIR/work" \
        "$SCRIPT_DIR/waveform.spec"
else
    echo "PyInstaller is not installed; run: $PYTHON -m pip install pyinstaller" >&2
    exit 1
fi

BUNDLE="$BUILD_DIR/dist/waveform"
if [ ! -x "$BUNDLE/waveform" ]; then
    echo "PyInstaller build did not produce $BUNDLE/waveform" >&2
    exit 1
fi

DEBROOT="$BUILD_DIR/debroot"
install -d "$DEBROOT/DEBIAN" \
    "$DEBROOT/opt/waveform" \
    "$DEBROOT/usr/bin" \
    "$DEBROOT/usr/share/applications" \
    "$DEBROOT/usr/share/icons/hicolor" \
    "$DEBROOT/usr/share/doc/$PKG_NAME"

cp -a "$BUNDLE/." "$DEBROOT/opt/waveform/"
chmod 0755 "$DEBROOT/opt/waveform/waveform"
ln -s /opt/waveform/waveform "$DEBROOT/usr/bin/waveform"
install -m 0644 "$SCRIPT_DIR/waveform.desktop" \
    "$DEBROOT/usr/share/applications/waveform.desktop"
install -m 0644 "$ROOT/README.md" \
    "$DEBROOT/usr/share/doc/$PKG_NAME/README.md"

# Generate the hicolor icon sizes from the bundled 256px app icon.
"$PYTHON" - "$ROOT/assets/app.png" "$DEBROOT/usr/share/icons/hicolor" <<'PY'
import sys
from pathlib import Path
from PIL import Image

source = Image.open(sys.argv[1]).convert("RGBA")
base = Path(sys.argv[2])
for size in (16, 24, 32, 48, 64, 128, 256):
    target = base / f"{size}x{size}" / "apps" / "waveform.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    source.resize((size, size), Image.Resampling.LANCZOS).save(target)
PY

INSTALLED_KB="$(du -sk "$DEBROOT/opt/waveform" | cut -f1)"
cat > "$DEBROOT/DEBIAN/control" <<EOF
Package: $PKG_NAME
Version: $VERSION
Section: utils
Priority: optional
Architecture: $ARCH
Maintainer: XgenF1 <vis89-svg@users.noreply.github.com>
Installed-Size: $INSTALLED_KB
Depends: libportaudio2, libnotify-bin, passwd, udev, libx11-6, libxext6, libxcb-cursor0, libxcb-icccm4, libxcb-image0, libxcb-keysyms1, libxcb-render-util0, libxkbcommon-x11-0, libgl1, libegl1, libfontconfig1, xclip | xsel
Recommends: wl-clipboard
Description: Push-to-talk voice dictation app
 Waveform is a push-to-talk dictation app: hold a hotkey, speak, release,
 and your words appear as clean, punctuated text wherever your cursor is.
 It uses Groq's Whisper and LLM APIs and includes a streaming overlay,
 history, system tray, autostart and optional offline local transcription.
EOF

cat > "$DEBROOT/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e
# Global hotkeys and typing work like on Windows by reading /dev/input and
# writing /dev/uinput, which Ubuntu grants to the 'input' group. Make sure
# uinput is group-accessible and add the installing user to the group.
mkdir -p /etc/udev/rules.d
cat > /etc/udev/rules.d/60-waveform-uinput.rules <<'RULE'
KERNEL=="uinput", SUBSYSTEM=="misc", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"
RULE
if command -v udevadm >/dev/null 2>&1; then
    udevadm control --reload-rules >/dev/null 2>&1 || true
    udevadm trigger --subsystem-match=misc --sysname-match=uinput >/dev/null 2>&1 || true
fi
modprobe uinput >/dev/null 2>&1 || true
TARGET_USER="${SUDO_USER:-}"
if [ -z "$TARGET_USER" ] && [ -n "${PKEXEC_UID:-}" ]; then
    TARGET_USER="$(getent passwd "$PKEXEC_UID" | cut -d: -f1)"
fi
if [ -n "$TARGET_USER" ] && [ "$TARGET_USER" != "root" ]; then
    if ! id -nG "$TARGET_USER" | tr ' ' '\n' | grep -qx input; then
        usermod -aG input "$TARGET_USER" || true
        echo "Waveform: added $TARGET_USER to the 'input' group for global"
        echo "hotkeys and typing. Log out and back in to activate it."
    fi
else
    echo "Waveform: run 'sudo usermod -aG input \$USER' and log out/in"
    echo "to enable global hotkeys and typing."
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -q -t /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database -q /usr/share/applications >/dev/null 2>&1 || true
fi
exit 0
EOF
cat > "$DEBROOT/DEBIAN/postrm" <<'EOF'
#!/bin/sh
set -e
if [ "$1" = "purge" ] || [ "$1" = "remove" ]; then
    rm -f /etc/udev/rules.d/60-waveform-uinput.rules
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -q -t /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database -q /usr/share/applications >/dev/null 2>&1 || true
fi
exit 0
EOF
chmod 0755 "$DEBROOT/DEBIAN/postinst" "$DEBROOT/DEBIAN/postrm"

OUT_FILE="$OUT_DIR/Waveform_${VERSION}_${ARCH}.deb"
dpkg-deb --root-owner-group --build "$DEBROOT" "$OUT_FILE" >/dev/null
echo "Built $OUT_FILE"
