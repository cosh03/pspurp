import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from pspurp.core.systems import ags_audio as A
from pspurp.core.systems.ags_repack import _toc_bytes, read_library

FF = shutil.which("ffmpeg")
needs_ff = pytest.mark.skipif(not FF, reason="ffmpeg missing")


def _tone(seconds, channels=2, rate=44100, fmt="ogg"):
    return subprocess.run([FF, "-v", "error", "-f", "lavfi", "-i", f"sine=f=440:d={seconds}:r={rate}",
                           "-ac", str(channels), "-f", fmt] + (["-c:a", "libvorbis"] if fmt == "ogg" else [])
                          + ["pipe:1"], capture_output=True, check=True).stdout


def _library(path: Path, files: dict):
    names = list(files)
    head = len(_toc_bytes([path.name], [(n, 0, 0) for n in names]))
    body, assets, off = b"", [], head
    for n in names:
        assets.append((n, off, len(files[n])))
        body += files[n]
        off += len(files[n])
    path.write_bytes(_toc_bytes([path.name], assets) + body)


def _decode_file(p: Path) -> int:   # samples; from a file (ffmpeg drops the end trim on pipes)
    out = subprocess.run([FF, "-v", "error", "-i", str(p), "-f", "s16le", "-"], capture_output=True).stdout
    return len(out)


@needs_ff
def test_mp3_exact_length(tmp_path):
    pcm = A.decode_pcm(FF, _tone(1.2345, 2, 48000), 2)          # resampled to 44.1 kHz
    mp3 = A.encode_mp3(FF, pcm, 2, 256)
    t = A.lame_tag(mp3)
    assert t["frames"] * 1152 - t["delay"] - t["padding"] == len(pcm) // 4
    (tmp_path / "x.mp3").write_bytes(mp3)
    assert _decode_file(tmp_path / "x.mp3") == len(pcm)


@needs_ff
def test_clip_info_and_plan():
    c = A.clip_info("a.ogg", 0, _tone(2.0, 1))
    assert (c.kind, c.channels, c.rate) == ("ogg", 1, 44100) and abs(c.seconds - 2.0) < 0.01
    w = A.clip_info("b.wav", 0, _tone(1.0, 2, fmt="wav"))
    assert (w.kind, w.channels) == ("wav", 2) and w.samples == 44100
    long = A.Clip("m.ogg", 0, 10, "ogg", 44100, 2, 44100 * 60)
    short = [A.Clip(f"s{i}.ogg", 0, 10, "ogg", 44100, 2, 44100 * (i + 1)) for i in range(5)]
    # small game: everything short fits
    assert A.plan(short + [long], 0) == {s.name for s in short}
    # big game: only the minimum budget, shortest first
    pick = A.plan(short + [long], 10 ** 9, min_budget=short[0].pcm_size() + short[1].pcm_size())
    assert pick == {"s0.ogg", "s1.ogg"}


@needs_ff
def test_card_copy_keeps_names(tmp_path):
    g = tmp_path / "g" / "game"
    g.mkdir(parents=True)
    files = {"au0001.ogg": _tone(0.5), "au0002.ogg": _tone(30.0), "au0003.mid": b"MThd" + bytes(20)}
    _library(g / "audio.vox", files)
    done = A.make_card_copies(g, other_bytes=140 * 1024 * 1024)
    assert done == ["audio.vox"]
    cf = A.card_files(g)
    p = cf["audio.vox"][0]
    _parts, assets = read_library(p)
    assert [a[0] for a in assets] == list(files)
    data = p.read_bytes()
    kinds = {n: data[o:o + 4] for n, o, _s in assets}
    assert kinds["au0001.ogg"] == b"RIFF"                        # short: PCM
    assert kinds["au0002.ogg"][:2] == b"\xff\xfb"                # long: MP3
    assert kinds["au0003.mid"] == b"MThd"                        # passed through
    assert A.stale(g) == []


def _library_v6(path: Path, files: dict, shift: int = 20):
    """A version-6 single-file library (AGS 2.x format, still used for some games' audio.vox)."""
    names = list(files)
    head = b"CLIB\x1a" + bytes([6, shift, 0]) + struct.pack("<H", len(names)) + bytes(13)
    for n in names:
        head += bytes((b + shift) & 0xFF for b in n.encode()).ljust(13, b"\0")[:13]   # padding stays 0
    head += b"".join(struct.pack("<I", len(files[n])) for n in names) + bytes(2 * len(names))
    path.write_bytes(head + b"".join(files[n] for n in names))


def test_v6_library_table_of_contents(tmp_path):
    files = {"au000001.ogg": b"OggS" + bytes(40), "au000002.wav": b"RIFF" + bytes(10)}
    _library_v6(tmp_path / "audio.vox", files)
    parts, assets = read_library(tmp_path / "audio.vox")
    assert parts == ["audio.vox"] and [a[0] for a in assets] == list(files)
    data = (tmp_path / "audio.vox").read_bytes()
    assert [data[o:o + s] for _n, o, s in assets] == list(files.values())


@needs_ff
def test_v6_audio_library_gets_a_card_copy(tmp_path):
    g = tmp_path / "g" / "game"
    g.mkdir(parents=True)
    _library_v6(g / "audio.vox", {"au000001.ogg": _tone(0.5), "au000002.ogg": _tone(30.0)})
    assert A.make_card_copies(g, other_bytes=140 * 1024 * 1024) == ["audio.vox"]
    _parts, assets = read_library(A.card_files(g)["audio.vox"][0])
    assert [a[0] for a in assets] == ["au000001.ogg", "au000002.ogg"]
