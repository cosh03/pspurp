"""The system's certificates for https, in the packaged Linux app.

The OpenSSL in the package comes from the computer that built it (Ubuntu) and looks for them only in /usr/lib/ssl, which
Fedora, Arch and others don't have: every https address failed there, itch.io, GitHub and downloads alike (issue #4).
So OpenSSL is told where this system keeps them, in its own variables: our worker processes inherit them.
Qt (community chat) looks in the usual places by itself.
"""
from __future__ import annotations

import os
import sys

# one file with all of them, in the order of how many systems have it
FILES = (
    "/etc/ssl/certs/ca-certificates.crt",                   # Debian, Ubuntu, Arch, Alpine, Gentoo, Void, NixOS
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",    # Fedora, RHEL
    "/etc/ca-certificates/extracted/tls-ca-bundle.pem",     # Arch
    "/etc/ssl/ca-bundle.pem",                               # openSUSE
    "/var/lib/ca-certificates/ca-bundle.pem",               # openSUSE
    "/etc/pki/tls/certs/ca-bundle.crt",                     # older Fedora, RHEL
    "/etc/ssl/cert.pem",                                    # Alpine
)


def _usable(path: str) -> bool:
    try:
        return os.path.getsize(path) > 0 and os.access(path, os.R_OK)
    except OSError:
        return False


def _has_some(folder) -> bool:
    try:
        return bool(folder) and bool(os.listdir(folder))
    except OSError:
        return False


def find(env=os.environ, files=FILES) -> None:
    """Sets SSL_CERT_FILE when OpenSSL would find nothing. What the user set himself, and a place that works, stay."""
    if not (getattr(sys, "frozen", False) and sys.platform.startswith("linux")):
        return
    if env.get("SSL_CERT_FILE") or env.get("SSL_CERT_DIR"):
        return
    import ssl      # only here: the app's start stays as quick elsewhere
    paths = ssl.get_default_verify_paths()
    if (paths.cafile and _usable(paths.cafile)) or _has_some(paths.capath):
        return
    for path in files:
        if _usable(path):
            env["SSL_CERT_FILE"] = path
            return
