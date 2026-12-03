#!/usr/bin/env bash
# Linux only: build the pspurp-link relay (usbhostfs_pc) against a static libusb (pinned, sha256-checked,
# without udev) -> pspurp/bin/usbhostfs_pc. Needs a C compiler and make. Called by build-appimage.sh.
set -euo pipefail
cd "$(dirname "$0")/.."
CACHE=${PSPURP_TOOLS_CACHE:-$HOME/.cache/pspurp-tools}
WORK=${PSPURP_BUILD_DIR:-build}/relay
mkdir -p "$CACHE" "$WORK"
TAR="$CACHE/libusb-1.0.27.tar.bz2"
SHA=ffaa41d741a8a3bee244ac8e54a72ea05bf2879663c098c82fc5757853441575
if ! echo "$SHA  $TAR" | sha256sum -c --status 2>/dev/null; then
    curl -fsSL -o "$TAR" https://github.com/libusb/libusb/releases/download/v1.0.27/libusb-1.0.27.tar.bz2
    echo "$SHA  $TAR" | sha256sum -c --status || { echo "sha256 mismatch: libusb" >&2; exit 1; }
fi
PREFIX="$(cd "$WORK" && pwd)/libusb"
if [ ! -f "$PREFIX/lib/libusb-1.0.a" ]; then
    rm -rf "$WORK/libusb-1.0.27"
    tar -xjf "$TAR" -C "$WORK"
    (cd "$WORK/libusb-1.0.27" && ./configure --quiet --prefix="$PREFIX" --disable-udev --enable-static \
        --disable-shared && make -s -j"$(nproc)" && make -s install) >/dev/null
fi
S=packaging/usbhostfs_pc
${CC:-cc} -O2 -Wall -DPC_SIDE -D_FILE_OFFSET_BITS=64 -I"$S" -I"$PREFIX/include/libusb-1.0" \
    "$S/main.c" "$PREFIX/lib/libusb-1.0.a" -lpthread -static-libgcc -o pspurp/bin/usbhostfs_pc
strip pspurp/bin/usbhostfs_pc
cp "$S/LICENSE.psplink" pspurp/bin/usbhostfs_pc-License.txt
ls -la pspurp/bin/usbhostfs_pc
