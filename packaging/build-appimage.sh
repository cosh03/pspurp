#!/usr/bin/env bash
# Build the Linux AppImage: PyInstaller onedir + appimagetool (pinned, sha256-checked).
#   packaging/build-appimage.sh            (uses `python` from PATH; set PYTHON=... to override)
# Output: dist/RPG-Pocket-<version>-linux-x86_64.AppImage
set -euo pipefail
cd "$(dirname "$0")/.."
PYTHON=${PYTHON:-python}
CACHE=${RPGP_TOOLS_CACHE:-$HOME/.cache/rpg-pocket-tools}
WORK=${RPGP_BUILD_DIR:-build}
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

VERSION=$("$PYTHON" -c "from rpg_pocket.core.version import APP_VERSION; print(APP_VERSION)")
[ -x rpg_pocket/bin/ffmpeg ] || "$PYTHON" packaging/fetch-tools.py

RPGP_ONEDIR=1 "$PYTHON" -m PyInstaller --noconfirm --workpath "$WORK/pyi" --distpath "$WORK/pyi-dist" \
    packaging/rpg-pocket.spec

APPDIR="$WORK/RPG-Pocket.AppDir"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr"
cp -a "$WORK/pyi-dist/rpg-pocket" "$APPDIR/usr/lib-rpg-pocket"
cat > "$APPDIR/AppRun" <<'EOF'
#!/bin/sh
HERE="$(dirname "$(readlink -f "$0")")"
exec "$HERE/usr/lib-rpg-pocket/rpg-pocket" "$@"
EOF
chmod +x "$APPDIR/AppRun"
cp rpg_pocket/assets/icon-256.png "$APPDIR/rpg-pocket.png"
cp rpg_pocket/assets/icon-256.png "$APPDIR/.DirIcon"
cat > "$APPDIR/rpg-pocket.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=RPG Pocket
Comment=Put RPG Maker 2000/2003 games on your PSP
Exec=rpg-pocket
Icon=rpg-pocket
Categories=Game;Utility;
Terminal=false
X-AppImage-Version=$VERSION
EOF

OUT="dist/RPG-Pocket-$VERSION-linux-x86_64.AppImage"
# APPIMAGE_EXTRACT_AND_RUN: works without FUSE (CI containers)
ARCH=x86_64 APPIMAGE_EXTRACT_AND_RUN=1 "$TOOL" --no-appstream --runtime-file "$RUNTIME" "$APPDIR" "$OUT"
ls -la "$OUT"
