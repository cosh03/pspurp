"""Glyphs of the engine's built-in bitmap fonts (PSP build: ttyp0, Shinonome gothic/mincho, rmg2000;
no WenQuanYi/Baekmuk). Generated from the EasyRPG Player tree's src/generated/*.h; half = 6 px, full = 12 px wide."""
from __future__ import annotations

import base64
import zlib
from functools import lru_cache

_HALF = (
    "eNrtVstKw0AU9Z47k8nDIBEUSYvixoXixo3g3r8QQfoD/oobd/5D/0HXLkXoZ7gWvZNMaNqmeVgLQTshzOvemTPnPma2aFM2"
    "5d+U3SYBbrnQSVney9tAhSBWA7zTUyK5N0iM+8MuuFtaBaTHyYPuiOjlQNmdQJCaLbZLNbjucVQw1mqdZVbgDhYrZAFgDZ6J"
    "ui4vcxkujWLuyBXiXrXbuUF1WAd9RlO1S3LKO/q54Wahwi91Lur1TKMJjCM1jH8h7whQxUommB1sLsCbORVuOi8vymXjIUXy"
    "STaGTfVaTzPCaK8Zc0JXthLJMZko7f0lGdSQxaQCioPE0pBde9CMQcFUrBdYdcscy012Z/IcjVN/exoT50SRomFq555AKY3o"
    "RmKBeCJt2cJ7B+2/fuTADD1nrOfKw7f7P/Eq+TrL3USOq+kzc99HF+MTf7Wlb78BWe8f0Q=="
)
_FULL = (
    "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"
)


def _decode(blob: str) -> frozenset:
    data = zlib.decompress(base64.b64decode(blob))
    out, cur, val, shift = [], 0, 0, 0
    for b in data:
        val |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            cur += val
            out.append(cur)
            val, shift = 0, 0
    return frozenset(out)


@lru_cache(maxsize=1)
def tables() -> tuple[frozenset, frozenset]:
    return _decode(_HALF), _decode(_FULL)
