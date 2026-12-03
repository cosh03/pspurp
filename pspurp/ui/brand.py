"""The PSPURP phoenix and wordmark (pixel art in pspurp/assets).

Pixel-art rule: only integer nearest-neighbour scaling. The 16/32/48/64 sizes are hand-made; anything else is
the largest integer multiple that fits, padded (transparent) to the asked size.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QGuiApplication, QIcon, QImage, QPainter, QPixmap

from ..core import paths

HAND_MADE = (16, 32, 48, 64)
ICON_SIZES = (16, 32, 48, 64, 128, 256, 512)


def _asset(name: str) -> str:
    return str(paths.package_dir() / "assets" / name)


def _image(px: int) -> QImage:
    """The phoenix at ``px`` physical pixels: a hand-made size, or an integer upscale of the best fit, padded."""
    if px in ICON_SIZES:
        return QImage(_asset(f"icon-{px}.png"))
    small = [n for n in HAND_MADE if n <= px]
    base = small[-1] if small else 16
    k = max(1, px // 64) if base == 64 else 1
    src = QImage(_asset(f"icon-{base}.png"))
    if k > 1:
        src = src.scaled(base * k, base * k, Qt.AspectRatioMode.IgnoreAspectRatio,
                         Qt.TransformationMode.FastTransformation)
    out = QImage(px, px, QImage.Format.Format_ARGB32_Premultiplied)
    out.fill(Qt.GlobalColor.transparent)
    p = QPainter(out)
    p.drawImage((px - src.width()) // 2, (px - src.height()) // 2, src)
    p.end()
    return out


def _dpr() -> float:
    app = QGuiApplication.instance()
    screen = app.primaryScreen() if app else None
    return screen.devicePixelRatio() if screen else 1.0


def phoenix(size: int) -> QPixmap:
    """The phoenix at ``size`` logical pixels, sharp on HiDPI screens."""
    d = _dpr()
    pm = QPixmap.fromImage(_image(max(1, round(size * d))))
    pm.setDevicePixelRatio(d)
    return pm


def lockup(scale: int = 1) -> QPixmap:
    """The horizontal phoenix + "PSPURP" lockup (284x64 at scale 1), integer-scaled for the screen."""
    d = _dpr()
    k = max(1, int(scale * d))
    img = QImage(_asset("logo-horizontal.png"))
    if k > 1:
        img = img.scaled(img.width() * k, img.height() * k, Qt.AspectRatioMode.IgnoreAspectRatio,
                         Qt.TransformationMode.FastTransformation)
    pm = QPixmap.fromImage(img)
    pm.setDevicePixelRatio(k / scale)
    return pm


WORDMARK_SIZE = (91, 21)   # wordmark-1x.png (packaging/make_wordmark.py; same art as the launcher's top bar)


def wordmark(scale: int = 1) -> QPixmap:
    """The pixel "PSPURP" wordmark at ``scale`` x its 91x21 art (logical px), integer-scaled for the screen:
    wordmark-2x.png when the physical scale is even, else wordmark-1x.png, nearest-neighbour only."""
    k = max(1, round(scale * _dpr()))
    base = 2 if k % 2 == 0 else 1
    img = QImage(_asset(f"wordmark-{base}x.png"))
    if k > base:
        f = k // base
        img = img.scaled(img.width() * f, img.height() * f, Qt.AspectRatioMode.IgnoreAspectRatio,
                         Qt.TransformationMode.FastTransformation)
    pm = QPixmap.fromImage(img)
    pm.setDevicePixelRatio(k / scale)
    return pm


def app_icon() -> QIcon:
    icon = QIcon()
    for n in ICON_SIZES:
        icon.addFile(_asset(f"icon-{n}.png"))
    return icon
