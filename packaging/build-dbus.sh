#!/usr/bin/env bash
# Linux only: libdbus-1.so.3 without libsystemd (pinned, sha256-checked) -> <build dir>/dbus/libdbus-1.so.3, for the
# AppImage. QtGui always needs libdbus. A distribution's own build links libsystemd, which systems with OpenRC, runit …
# do not have; libdbus uses it only in a D-Bus server started by systemd, never in a program like this one.
# Needs a C compiler and make. Called by build-appimage.sh.
set -euo pipefail
cd "$(dirname "$0")/.."
CACHE=${PSPURP_TOOLS_CACHE:-$HOME/.cache/pspurp-tools}
WORK=${PSPURP_BUILD_DIR:-build}/dbus
mkdir -p "$CACHE" "$WORK"
TAR="$CACHE/dbus-1.14.10.tar.xz"
SHA=ba1f21d2bd9d339da2d4aa8780c09df32fea87998b73da24f49ab9df1e36a50f
if ! echo "$SHA  $TAR" | sha256sum -c --status 2>/dev/null; then
    curl -fsSL --retry 3 -o "$TAR" https://dbus.freedesktop.org/releases/dbus/dbus-1.14.10.tar.xz
    echo "$SHA  $TAR" | sha256sum -c --status || { echo "sha256 mismatch: dbus" >&2; exit 1; }
fi
if [ ! -f "$WORK/libdbus-1.so.3" ]; then
    rm -rf "$WORK/dbus-1.14.10"
    tar -xJf "$TAR" -C "$WORK"
    # The paths are those of every distribution (socket, machine id, dbus-launch). Expat is for the D-Bus server only,
    # which is not built: the two variables answer configure's search for it. X11_AUTOLAUNCH, as distributions have it:
    # a session without a bus gets one from the system's dbus-launch (the library itself needs no X11).
    (cd "$WORK/dbus-1.14.10" && EXPAT_CFLAGS=" " EXPAT_LIBS=" " CPPFLAGS=-DDBUS_ENABLE_X11_AUTOLAUNCH=1 \
        ./configure --quiet --prefix=/usr --sysconfdir=/etc \
        --localstatedir=/var --runstatedir=/run --with-system-socket=/run/dbus/system_bus_socket \
        --disable-static --disable-systemd --disable-selinux --disable-apparmor --disable-libaudit --disable-tests \
        --disable-doxygen-docs --disable-xml-docs --without-x && make -s -C dbus -j"$(nproc)" libdbus-1.la) >/dev/null
    cp "$WORK/dbus-1.14.10/COPYING" "$WORK/libdbus-License.txt"
    strip -o "$WORK/libdbus-1.so.3" "$WORK/dbus-1.14.10/dbus/.libs/libdbus-1.so.3"
fi
ls -la "$WORK/libdbus-1.so.3"
