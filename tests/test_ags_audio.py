import os
import shutil
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from pspurp.core.errors import Cancelled
from pspurp.core.jobs import CancelToken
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


# ------------------------------------------------------------------------------------------------ MIDI music
def _vlq(n: int) -> bytes:
    out = [n & 127]
    while n := n >> 7:
        out.append(128 | n & 127)
    return bytes(out[::-1])


def _midi(bars: int = 2, notes: bool = True) -> bytes:
    """Four quarter notes a bar at 120 bpm (2 s per bar), end-of-track exactly on the bar line."""
    t = b""
    for i in range(bars * 4):
        k = 60 + i % 5
        t += _vlq(0) + bytes([0x90, k, 100 if notes else 0]) + _vlq(480) + bytes([0x80, k, 0])
    t += b"\x00\xff\x2f\x00"
    return b"MThd" + struct.pack(">IHHH", 6, 0, 1, 480) + b"MTrk" + struct.pack(">I", len(t)) + t


@pytest.fixture
def synth(monkeypatch):
    """The converter program: the real one when it is built, else a stand-in with the same contract."""
    M = A.ags_midi
    if M.available():
        return M
    monkeypatch.setattr(M, "available", lambda: True)

    def render(d, loop, max_seconds=M.MAX_SECONDS, timeout=M.TIMEOUT, cancel=None):
        end = 2 * (d.count(b"\x90") // 4) * 44100
        if end > max_seconds * 44100:
            raise M.MidiTooLong("longer")
        if d == _midi(1, False):
            raise M.MidiError("the MIDI file plays no sound")
        return b"\x10\x20\x10\x20" * (end + (0 if loop else 4000))
    monkeypatch.setattr(M, "render", render)
    return M


def _clip_record(script_name: str, file_name: str, repeat: int) -> bytes:
    r = struct.pack("<i", 1) + script_name.encode().ljust(30, b"\0") + file_name.encode().ljust(15, b"\0")
    return r + bytes([1, 2, 5, repeat]) + bytes(64 - 4 - 30 - 15 - 4)


def _game(tmp_path) -> Path:
    g = tmp_path / "g" / "game"
    g.mkdir(parents=True)
    return g


@needs_ff
def test_midi_in_the_audio_library_becomes_sound(tmp_path, synth):
    g = _game(tmp_path)
    long = _midi(12)                                              # 24 s: too long for PCM
    _library(g / "audio.vox", {"au000001.mid": _midi(2), "au000002.mid": long, "au000003.mid": _midi(2)})
    _library(g / "Game.ags", {"game28.dta": bytes(8) + _clip_record("aTune", "au000001.mid", 1)
                              + _clip_record("aSting", "au000003.mid", 0)})
    assert A.make_card_copies(g, other_bytes=0) == ["audio.vox"]
    p = A.card_files(g)["audio.vox"][0]
    d = p.read_bytes()
    clip = {n: d[o:o + s] for n, o, s in read_library(p)[1]}
    assert list(clip) == ["au000001.mid", "au000002.mid", "au000003.mid"]        # the game asks for these names
    assert A._wav_info(clip["au000001.mid"])[:3] == (44100, 2, 4 * 44100)        # repeated: exactly two bars
    assert A._wav_info(clip["au000003.mid"])[2] > 4 * 44100                      # played once: rings out
    t = A.lame_tag(clip["au000002.mid"])
    assert t["frames"] * 1152 - t["delay"] - t["padding"] >= 24 * 44100
    assert A.stale(g) == []


@needs_ff
def test_midi_of_the_main_library_goes_beside_it(tmp_path, synth):
    """Games made before AGS 3.2 keep their MIDI music in the main library; loose files come first on the PSP."""
    g = _game(tmp_path)
    _library(g / "Game.ags", {"game28.dta": bytes(8), "music1.mid": _midi(2), "sound1.wav": _tone(0.1, fmt="wav"),
                              "music2.mid": _midi(2), "../evil.mid": _midi(2)})
    (g / "MUSIC2.MID").write_bytes(_midi(3))
    assert A.stale(g) == ["MUSIC2.MID", "Game.ags"]
    assert A.make_card_copies(g, other_bytes=0) == ["MUSIC2.MID", "Game.ags"]
    cf = A.card_files(g)
    assert set(cf) == {"music1.mid", "MUSIC2.MID"}                # not the main library: its sprites are repacked elsewhere
    assert A._wav_info(cf["music1.mid"][0].read_bytes())[2] == 4 * 44100          # "music1" repeats in these games
    assert A._wav_info(cf["MUSIC2.MID"][0].read_bytes())[2] == 6 * 44100          # the loose file is the one that plays
    assert not (tmp_path / "g" / "evil.mid").exists() and A.stale(g) == []
    # a changed game file: the old copies are not offered any more, and a clip that is gone is deleted
    _library(g / "Game.ags", {"game28.dta": bytes(9), "music3.mid": _midi(1)})
    assert set(A.card_files(g)) == {"MUSIC2.MID"}
    A.make_card_copies(g, other_bytes=0)
    assert set(A.card_files(g)) == {"MUSIC2.MID", "music3.mid"}
    assert not (tmp_path / "g" / "card" / "music1.mid").exists()


@needs_ff
def test_games_added_before_midi_was_converted(tmp_path, synth, monkeypatch):
    g = _game(tmp_path)
    _library(g / "audio.vox", {"a.ogg": _tone(0.5), "b.mid": _midi(1)})
    _library(g / "speech.vox", {"c.ogg": _tone(0.5)})
    A.make_card_copies(g, other_bytes=0)
    cd = tmp_path / "g" / "card"

    def older(**kw):
        meta = A._read_meta(cd)
        for v in meta.values():
            v.pop("midi_rev", None)
        meta["audio.vox"].update(kw)
        A._write_meta(cd, meta)
    older(kept=1)
    assert A.stale(g) == ["audio.vox"]                            # only the library with passed-through clips
    assert set(A.card_files(g)) == {"audio.vox", "speech.vox"}    # the old copy serves until then
    A.make_card_copies(g, other_bytes=0)
    assert A.stale(g) == []
    # a library that an older version could not read gets another try, once
    meta = A._read_meta(cd)
    meta["audio.vox"] = {"version": 1, "source": meta["audio.vox"]["source"], "failed": "table of contents unreadable"}
    A._write_meta(cd, meta)
    assert A.stale(g) == ["audio.vox"]
    monkeypatch.setattr(A, "convert_library", lambda *a: (_ for _ in ()).throw(A.AudioError("still broken")))
    assert A.make_card_copies(g, other_bytes=0) == [] and A.stale(g) == []


@needs_ff
def test_midi_without_the_converter_or_unplayable(tmp_path, synth, monkeypatch):
    g = _game(tmp_path)
    _library(g / "audio.vox", {"a.ogg": _tone(0.5), "b.mid": _midi(1), "c.mid": _midi(1, False)})
    _library(g / "Game.ags", {"game28.dta": bytes(8), "music1.mid": _midi(1)})
    with monkeypatch.context() as m:
        m.setattr(A.ags_midi, "available", lambda: False)
        assert A.make_card_copies(g, other_bytes=0) == ["audio.vox"]
        assert A.stale(g) == [] and set(A.card_files(g)) == {"audio.vox"}
        assert A._read_meta(tmp_path / "g" / "card")["audio.vox"]["midi_waiting"] == 2
        assert A.silent_midi(g) == 3
    assert A.stale(g) == ["audio.vox", "Game.ags"]                # the converter is there now
    A.make_card_copies(g, other_bytes=0)
    info = A._read_meta(tmp_path / "g" / "card")["audio.vox"]
    assert (info["pcm"], info["kept"], list(info["midi_failed"])) == (2, 1, ["c.mid"]) and A.silent_midi(g) == 1
    assert A.stale(g) == [] and set(A.card_files(g)) == {"audio.vox", "music1.mid"}


@pytest.mark.skipif(not A.ags_midi.available(), reason="midisynth not built (packaging/build-midi.py)")
def test_midisynth():
    import numpy as np
    M = A.ags_midi
    x = np.frombuffer(M.render(_midi(2), True), "<i2").reshape(-1, 2).astype(float)
    assert len(x) == 4 * 44100 and abs(x[-1]).max() <= 1          # to the sample, ends in silence
    s = np.abs(np.fft.rfft(x[:22050].mean(1) * np.hanning(22050)))
    assert abs(np.argmax(s) * 2 - 261.6) < 4 or abs(np.argmax(s) * 2 - 523.3) < 6          # middle C (or its octave)
    assert M.render(_midi(2), True) == M.render(_midi(2), True)
    assert len(M.render(_midi(2), False)) > 4 * 44100 * 4
    for bad in (b"MThd", b"MThd" + bytes(20), _midi(1)[:30], _midi(1, False), _midi(500)):
        with pytest.raises(M.MidiError):
            M.render(bad, False)


# ---- limits, full disk, cancel, another try
def _counting(monkeypatch, synth, fail=lambda n: None):
    """Counts the songs that are played; ``fail(count)`` may return an exception for one."""
    real, seen = synth.render, []

    def render(d, *a, **k):
        seen.append(d)
        e = fail(len(seen))
        if e is not None:
            raise e
        return real(d, *a, **k)
    monkeypatch.setattr(synth, "render", render)
    return seen


@needs_ff
def test_one_song_at_a_time_and_a_full_disk_costs_only_songs(tmp_path, synth, monkeypatch):
    g = tmp_path / "lib" / "games" / "x1" / "game"
    g.mkdir(parents=True)
    _library(g / "Game.ags", {"game28.dta": bytes(8), **{f"music{i}.mid": _midi(12) for i in range(1, 6)}})
    sizes, room = [], [1]
    real_encode = A.encode_mp3

    def encode(ff, pcm, ch, kbps, tmp=None, cancel=None):
        waiting = [p for p in (tmp_path / "lib" / "tmp").rglob("*") if p.is_file()]
        sizes.append(sum(p.stat().st_size for p in waiting))
        assert len(pcm) > 4_000_000                                       # the raw sound of a song ...
        return real_encode(ff, pcm, ch, kbps, tmp, cancel)
    monkeypatch.setattr(A, "encode_mp3", encode)
    real_write = Path.write_bytes

    def write(self, b):
        if self.suffix == ".mp3":
            room[0] += 1
            if room[0] in (4, 5):
                raise OSError(28, "No space left on device")
        return real_write(self, b)
    monkeypatch.setattr(Path, "write_bytes", write)
    A.make_card_copies(g, other_bytes=0)
    assert max(sizes) < 4_000_000 < 24 * 44100 * 4                        # ... never waits on the disk, only MP3s do
    assert set(A.card_files(g)) == {"music1.mid", "music2.mid", "music5.mid"} and A.silent_midi(g) == 2
    note, = A.midi_notes(g)
    assert note.startswith("2 MIDI songs were left out for now") and "disk is full" in note
    assert list((tmp_path / "lib" / "tmp").iterdir()) == []
    A.make_card_copies(g, other_bytes=0)                                  # there is room again
    assert len(A.card_files(g)) == 5 and A.midi_notes(g) == [] and A.stale(g) == []


@needs_ff
def test_disk_full_while_the_library_is_written(tmp_path, synth, monkeypatch):
    g = _game(tmp_path)
    _library(g / "audio.vox", {"a.ogg": _tone(0.5), "b.mid": _midi(1)})
    with monkeypatch.context() as m:
        def full(*a):
            raise OSError(28, "No space left on device")
        m.setattr(A, "convert_library", full)
        assert A.make_card_copies(g, other_bytes=0) == []
    assert A.card_files(g) == {} and A.silent_midi(g) == 1 and A.stale(g) == ["audio.vox"]
    assert A.make_card_copies(g, other_bytes=0) == ["audio.vox"] and A.stale(g) == [] and A.midi_notes(g) == []


@needs_ff
def test_the_librarys_disk_is_nearly_full(tmp_path, synth, monkeypatch):
    """No song may take the last space: the import itself still needs some."""
    g = _game(tmp_path)
    _library(g / "Game.ags", {"game28.dta": bytes(8), "music1.mid": _midi(12), "music2.mid": _midi(12)})
    usage = shutil.disk_usage(tmp_path)
    free = [A.DISK_RESERVE + 2 * 24 * 32000 + 100_000]                      # enough for the first song, held twice
    monkeypatch.setattr(A.shutil, "disk_usage", lambda p: usage._replace(free=free[0]))
    A.make_card_copies(g, other_bytes=0)
    assert set(A.card_files(g)) == {"music1.mid"} and "disk is full" in A.midi_notes(g)[0]
    free[0] = usage.total
    A.make_card_copies(g, other_bytes=0)
    assert set(A.card_files(g)) == {"music1.mid", "music2.mid"} and A.midi_notes(g) == []


@needs_ff
def test_limits_for_all_the_songs_of_a_game(tmp_path, synth, monkeypatch):
    g = _game(tmp_path)
    monkeypatch.setattr(A, "MIDI_MAX_SECONDS", 60)
    _library(g / "Game.ags", {"game28.dta": bytes(8), "music1.mid": _midi(12), "music2.mid": _midi(12),
                              "music3.mid": _midi(12), "music4.mid": _midi(2)})
    _library(g / "audio.vox", {"a.ogg": _tone(0.5), "b.mid": _midi(5)})
    A.make_card_copies(g, other_bytes=0)                                  # 10 + 24 + 24 s; 2 s are left
    assert set(A.card_files(g)) == {"audio.vox", "music1.mid", "music2.mid"}
    note, = A.midi_notes(g)
    assert note.startswith("2 MIDI songs were left out") and "more than" in note
    assert A.stale(g) == []                                               # it would end the same way

    g2 = _game(tmp_path / "2")
    clock = [1000.0]
    monkeypatch.setattr(A.time, "monotonic", lambda: clock[0])
    _library(g2 / "Game.ags", {"game28.dta": bytes(8), **{f"music{i}.mid": _midi(2) for i in range(1, 6)}})
    seen = _counting(monkeypatch, synth, lambda n: clock.__setitem__(0, clock[0] + A.MIDI_MAX_WORK * 0.4))
    A.make_card_copies(g2, other_bytes=0)
    assert len(seen) == 3 and len(A.card_files(g2)) == 3 and A.silent_midi(g2) == 2


@needs_ff
def test_a_song_that_timed_out_gets_another_try(tmp_path, synth, monkeypatch):
    g = _game(tmp_path)
    _library(g / "audio.vox", {"a.ogg": _tone(0.5), "b.mid": _midi(1), "c.mid": _midi(2), "d.mid": _midi(1, False)})
    busy = [True]
    seen = _counting(monkeypatch, synth,
                     lambda n: synth.MidiRetry("the MIDI converter took too long") if busy[0] and seen[-1] == _midi(2) else None)
    A.make_card_copies(g, other_bytes=0)
    assert A.silent_midi(g) == 2 and A.stale(g) == ["audio.vox"] and len(A.midi_notes(g)) == 2
    p = tmp_path / "g" / "card" / "audio.vox"
    first = p.stat().st_mtime_ns
    for n in range(2):                                                    # still busy: only this song is tried, and
        seen.clear()                                                      # the copy stays
        assert A.stale(g) == ["audio.vox"] and A.make_card_copies(g, other_bytes=0) == []
        assert seen == [_midi(2)] and p.stat().st_mtime_ns == first and set(A.card_files(g)) == {"audio.vox"}
    assert A.stale(g) == []                                               # three times: a week of rest
    now = A.time.time()
    monkeypatch.setattr(A.time, "time", lambda: now + A.RETRY_LATER + 60)
    assert A.stale(g) == ["audio.vox"]
    busy[0] = False
    assert A.make_card_copies(g, other_bytes=0) == ["audio.vox"] and A.stale(g) == []
    d = p.read_bytes()
    clip = {n: d[o:o + s] for n, o, s in read_library(p)[1]}
    assert A._wav_info(clip["c.mid"])[2] >= 4 * 44100 and A.silent_midi(g) == 1      # d.mid plays nothing: never again


def _slow_tool(tmp_path, seconds=60) -> str:
    p = tmp_path / "slow.py"
    p.write_text(f"#!{sys.executable}\nimport sys, time\nopen({str(tmp_path / 'started')!r}, 'w').close()\n"
                 f"time.sleep({seconds})\n")
    p.chmod(0o755)
    return str(p)


def _cancel_when(path: Path):
    tok = CancelToken()

    def wait():
        end = time.monotonic() + 30
        while not path.exists() and time.monotonic() < end:
            time.sleep(0.02)
        tok.cancel()
        tok.at = time.monotonic()
    threading.Thread(target=wait, daemon=True).start()
    return tok


@needs_ff
@pytest.mark.skipif(os.name == "nt", reason="needs a script as a program")
@pytest.mark.parametrize("which", ["midisynth", "ffmpeg"])
def test_cancel_ends_the_running_program(tmp_path, synth, monkeypatch, which):
    g = tmp_path / "lib" / "games" / "x1" / "game"
    g.mkdir(parents=True)
    _library(g / "audio.vox", {"a.ogg": _tone(0.5), "b.mid": _midi(1)})
    A.make_card_copies(g, other_bytes=0)
    cd = g.parent / "card"
    before = {p.name: p.read_bytes() for p in cd.iterdir()}
    _library(g / "speech.vox", {"c.mid": _midi(12)} if which == "midisynth" else {"c.ogg": _tone(0.5)})
    slow = _slow_tool(tmp_path)
    if which == "ffmpeg":
        monkeypatch.setattr(A, "_ffmpeg", lambda: slow)
    else:
        monkeypatch.undo()
        monkeypatch.setattr(A.ags_midi, "available", lambda: True)
        monkeypatch.setattr(A.ags_midi.paths, "bundled_tool", lambda n: slow)
        monkeypatch.setattr(A.ags_midi, "_font", lambda: tmp_path / "font")
    tok = _cancel_when(tmp_path / "started")
    with pytest.raises(Cancelled):
        A.make_card_copies(g, other_bytes=0, cancel=tok)
    assert time.monotonic() - tok.at < 5
    assert {p.name: p.read_bytes() for p in cd.iterdir()} == before       # nothing half done, the old copy serves
    assert list((tmp_path / "lib" / "tmp").iterdir()) == [] and set(A.card_files(g)) == {"audio.vox"}


@pytest.mark.skipif(os.name == "nt", reason="needs a script as a program")
@pytest.mark.parametrize("end, again", [("kill -9 $$", True), ("exit 6", True), ("exit 4", False)])
def test_a_converter_out_of_memory_is_a_song_to_try_again(tmp_path, monkeypatch, end, again):
    M, tool = A.ags_midi, tmp_path / "tool"
    tool.write_text(f"#!/bin/sh\ncat > /dev/null\n{end}\n")
    tool.chmod(0o755)
    monkeypatch.setattr(M.paths, "bundled_tool", lambda n: str(tool))
    monkeypatch.setattr(M, "_font", lambda: tmp_path / "font")
    with pytest.raises(M.MidiError) as e:
        M.render(_midi(1), True)
    assert isinstance(e.value, M.MidiRetry) == again


@pytest.mark.skipif(os.name == "nt", reason="needs a script as a program")
def test_a_converter_that_never_ends_is_a_song_to_try_again(tmp_path, monkeypatch):
    M, slow = A.ags_midi, _slow_tool(tmp_path)
    monkeypatch.setattr(M.paths, "bundled_tool", lambda n: slow)
    monkeypatch.setattr(M, "_font", lambda: tmp_path / "font")
    with pytest.raises(M.MidiRetry):
        M.render(_midi(1), True, timeout=0.5)
    monkeypatch.setattr(M.paths, "bundled_tool", lambda n: str(tmp_path / "missing"))
    with pytest.raises(M.MidiRetry):
        M.render(_midi(1), True)
