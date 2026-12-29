"""MIDI music of AGS games, played into plain sound at import.

The PSP player has a MIDI decoder but no instruments (and no memory for them), so a MIDI clip fails to open there and
the game is silent. The converter renders such clips on the PC with a sound font; :mod:`ags_audio` then stores them
like any other clip (PCM or MP3).

Two files in ``pspurp/bin`` (made by ``packaging/build-midi.py``, not committed): ``midisynth`` (our small program
around TinySoundFont, source in ``packaging/midisynth``) and ``FluidR3Mono_GM.sf3`` (MIT licence, 14 MB). Without them
the clips stay as they are.
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

from .. import paths
from ..jobs import check

FONT = "FluidR3Mono_GM.sf3"
RATE = 44100                 # midisynth's output, stereo
CHANNELS = 2
MAX_SECONDS = 15 * 60        # longer songs are refused (about 650 MB of memory while they are converted)
TIMEOUT = 300
GAIN = 0.8                   # leaves room for full chords; louder songs are turned down as a whole, never clipped
PEAK = 0.98


class MidiError(Exception):
    """This song cannot be played."""


class MidiRetry(MidiError):
    """Nothing is wrong with the song itself: another try can work."""


class MidiTooLong(MidiError):
    """Longer than the seconds that were allowed."""


def run_tool(cmd: list, data: bytes, cancel=None, timeout: Optional[float] = None) -> subprocess.CompletedProcess:
    """subprocess.run with ``data`` on stdin and both outputs caught, ended at once when the job is cancelled
    (``cancel``: a CancelToken) or after ``timeout`` seconds (subprocess.TimeoutExpired)."""
    check(cancel)
    kw = {"creationflags": 0x08000000} if os.name == "nt" else {}
    end = None if timeout is None else time.monotonic() + timeout
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
    got: list = []

    def talk() -> None:                 # not communicate(timeout=...): on Windows that blocks while the input is sent
        try:
            got.append(p.communicate(data))
        except BaseException as e:
            got.append(e)
    t = threading.Thread(target=talk, daemon=True)
    t.start()
    try:
        while t.is_alive():
            t.join(0.2)
            if t.is_alive():
                check(cancel)
                if end is not None and time.monotonic() > end:
                    raise subprocess.TimeoutExpired(cmd, timeout)
    except BaseException:
        p.kill()
        t.join(10)
        raise
    if isinstance(got[0], BaseException):
        p.kill()
        raise got[0]
    return subprocess.CompletedProcess(cmd, p.returncode, *got[0])


def is_midi(d: bytes) -> bool:
    return d[:4] == b"MThd"


def _font() -> Optional[Path]:
    p = paths.package_dir() / "bin" / FONT
    return p if p.is_file() else None


def available() -> bool:
    return paths.bundled_tool("midisynth") is not None and _font() is not None


def render(d: bytes, loop: bool, max_seconds: float = MAX_SECONDS, timeout: float = TIMEOUT, cancel=None) -> bytes:
    """s16le stereo PCM at 44.1 kHz of a MIDI file. ``loop``: exactly the song's length, so that a repeated clip stays
    in time; otherwise the last notes ring out."""
    tool, font = paths.bundled_tool("midisynth"), _font()
    if tool is None or font is None:
        raise MidiError("The MIDI converter is missing.")
    try:
        r = run_tool([tool, str(font), str(max_seconds), "1" if loop else "0"], d, cancel, timeout)
    except subprocess.TimeoutExpired:
        raise MidiRetry("the MIDI converter took too long") from None
    except OSError as e:
        raise MidiRetry(f"the MIDI converter did not start: {e}") from None
    if r.returncode in (6, -9, 137):        # its own "out of memory", or ended by the system for the same reason
        raise MidiRetry("the MIDI converter ran out of memory")
    if r.returncode == 5:
        raise MidiTooLong(f"longer than {max_seconds:.0f} seconds")
    if r.returncode != 0:
        raise MidiError(r.stderr.decode("utf-8", "replace").strip()[-300:] or f"midisynth stopped ({r.returncode})")
    import numpy as np      # here: the app start does not load it
    x = np.frombuffer(r.stdout, "<f4")
    peak = float(np.abs(x).max()) if x.size else 0.0
    if not np.isfinite(peak) or peak < 1e-4:
        raise MidiError("the MIDI file plays no sound")
    gain = min(GAIN, PEAK / peak)
    return np.rint(x * (gain * 32767.0)).astype("<i2").tobytes()
