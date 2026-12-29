#!/usr/bin/env bash
# Build the Linux AppImage: PyInstaller onedir + appimagetool (pinned, sha256-checked).
#   packaging/build-appimage.sh            (uses `python` from PATH; set PYTHON=... to override)
# Output: dist/PSPURP-<version>-linux-x86_64.AppImage
set -euo pipefail
cd "$(dirname "$0")/.."
PYTHON=${PYTHON:-python}
CACHE=${PSPURP_TOOLS_CACHE:-$HOME/.cache/pspurp-tools}
WORK=${PSPURP_BUILD_DIR:-build}
mkdir -p "$CACHE" "$WORK" dist

fetch() {  # url sha256 -> path in cache
    local url=$1 sha=$2 f="$CACHE/$(basename "$1")"
    if ! echo "$sha  $f" | sha256sum -c --status 2>/dev/null; then
        curl -fsSL -o "$f" "$url"
        echo "$sha  $f" | sha256sum -c --status || { echo "sha256 mismatch: $url" >&2; exit 1; }
    fi
    chmod +x "$f"
    echo "$f"
}
TOOL=$(fetch https://github.com/AppImage/appimagetool/releases/download/1.9.1/appimagetool-x86_64.AppImage \
             ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0)
RUNTIME=$(fetch https://github.com/AppImage/type2-runtime/releases/download/20251108/runtime-x86_64 \
             2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d)

VERSION=$("$PYTHON" -c "from pspurp.core.version import APP_VERSION; print(APP_VERSION)")
[ -x pspurp/bin/ffmpeg ] || "$PYTHON" packaging/fetch-tools.py
"$PYTHON" packaging/build-midi.py   # pspurp/bin/midisynth + its sound font: MIDI music of AGS games
"$PYTHON" packaging/build-gdlua.py  # pspurp/bin/gdlua: compiles the scripts of Godot games
packaging/build-relay.sh   # pspurp/bin/usbhostfs_pc: the PC side of the USB link (static libusb)
packaging/build-dbus.sh    # libdbus for Qt, without libsystemd

PSPURP_ONEDIR=1 PSPURP_LIBDBUS="$(cd "$WORK/dbus" && pwd)/libdbus-1.so.3" \
    "$PYTHON" -m PyInstaller --noconfirm --workpath "$WORK/pyi" --distpath "$WORK/pyi-dist" packaging/pspurp.spec
"$PYTHON" packaging/check_bundle.py "$WORK/pyi-dist/pspurp"   # nothing may be missing on the user's system

APPDIR="$WORK/PSPURP.AppDir"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr"
cp -a "$WORK/pyi-dist/pspurp" "$APPDIR/usr/lib-pspurp"
cat > "$APPDIR/AppRun" <<'EOF'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
exec "$HERE/usr/lib-pspurp/pspurp" "$@"
EOF
chmod +x "$APPDIR/AppRun"
cp pspurp/assets/icon-256.png "$APPDIR/pspurp.png"
cp pspurp/assets/icon-256.png "$APPDIR/.DirIcon"
for n in 16 32 48 64 128 256 512; do   # pixel phoenix, hand-made / integer-scaled sizes
  mkdir -p "$APPDIR/usr/share/icons/hicolor/${n}x${n}/apps"
  cp "pspurp/assets/icon-$n.png" "$APPDIR/usr/share/icons/hicolor/${n}x${n}/apps/pspurp.png"
done
cat > "$APPDIR/pspurp.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=PSPURP
GenericName=PSP Ultimate Revival Project
Comment=Put RPG Maker 2000/2003 games and more on your PSP
Exec=pspurp
Icon=pspurp
Categories=Game;Utility;
Terminal=false
X-AppImage-Version=$VERSION
EOF

OUT="dist/PSPURP-$VERSION-linux-x86_64.AppImage"
# APPIMAGE_EXTRACT_AND_RUN: works without FUSE (CI containers)
ARCH=x86_64 APPIMAGE_EXTRACT_AND_RUN=1 "$TOOL" --no-appstream --runtime-file "$RUNTIME" "$APPDIR" "$OUT"
ls -la "$OUT"
