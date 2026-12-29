"""RPG Maker music as MP3 for the Media Engine (core/me_music.py): off by default, what the player reads, the gates."""
import json
import struct
import subprocess
from pathlib import Path

import pytest

from conftest import make_fake_engine, make_game, needs_ffmpeg, write_wav
from pspurp.core import audio, me_music, paths, report, sync
from pspurp.core.audio import WAVE_IMA_ADPCM
from pspurp.core.importer import import_game
from pspurp.core.settings import Layout
from test_audio_rtp import _ogg


@pytest.fixture
def on(app_home, monkeypatch):
    monkeypatch.setenv("PSPURP_ME_MUSIC", "1")
    _engine(app_home, me_music.ENGINE_BUILD)
    return app_home


def _engine(home: Path, build: int) -> None:
    """An engine in the app's data that counts as the one in use."""
    make_fake_engine(home / "engine" / "EBOOT.PBP")
    (home / "engine" / "engine.json").write_text(json.dumps({"build": build}))
    pytest.MonkeyPatch().setattr(paths, "bundled_engine_eboot", lambda: home / "none" / "EBOOT.PBP")


@pytest.fixture(autouse=True)
def _real_paths():
    real = paths.bundled_engine_eboot
    yield
    paths.bundled_engine_eboot = real


def _game(dest: Path) -> Path:
    """A game without music of its own."""
    g = make_game(dest)
    (g / "Music" / "Theme.mid").unlink()
    return g


def _tone(path: Path, *args, seconds=3.0, rate=44100, channels=2) -> Path:
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"sine=f=440:d={seconds}:r={rate}",
                    "-ac", str(channels), *args, str(path)], check=True)
    return path


def _tag(mp3: Path) -> dict:
    """The frames as the player reads them (src/mp3_pspurp_tag.h): at the start, latin1, inside 512 bytes."""
    b = mp3.read_bytes()[:512]
    out, at = {}, 10
    if b[:3] != b"ID3":
        return out
    end = 10 + (b[8] << 7 | b[9])
    assert b[3:8] == b"\3\0\0\0\0" and end <= 512
    while at < end:
        size = struct.unpack(">I", b[at + 4:at + 8])[0]
        assert b[at:at + 4] == b"TXXX" and b[at + 10] == 0
        k, v = b[at + 11:at + 10 + size].split(b"\0")
        out[k.decode()] = v.decode()
        at += 10 + size
    assert at == end and mp3.read_bytes()[end] == 0xFF
    return out


def _samples(path: Path) -> int:
    r = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(path), "-ac", "1", "-f", "s16le", "-"], check=True,
                       capture_output=True)
    return len(r.stdout) // 2


@needs_ffmpeg
def test_off_by_default(tmp_path, app_home, monkeypatch):
    monkeypatch.delenv("PSPURP_ME_MUSIC", raising=False)
    assert me_music.ENABLED is False and not me_music.wanted()
    g = _game(tmp_path / "g")
    _ogg(g / "Music" / "Song.ogg", {})
    _tone(g / "Music" / "Own.mp3")
    assert not audio.convert_game_audio(g).failed
    assert sorted(p.name for p in (g / "Music").iterdir()) == ["Own.wav", "Song.wav"]
    assert audio.wav_info(g / "Music" / "Own.wav").format_tag == WAVE_IMA_ADPCM
    assert not me_music.used_by(g)


@needs_ffmpeg
def test_game_gets_mp3(tmp_path, on):
    g = _game(tmp_path / "g")
    m = g / "Music"
    _ogg(m / "Loop.ogg", {"LOOPSTART": 48000, "LOOPLENGTH": 96000}, rate=48000)
    _tone(m / "Fits.mp3", "-b:a", "128k")
    _tone(m / "Low.mp3", "-b:a", "64k", rate=22050)
    _tone(m / "Big.MP3", "-b:a", "320k")
    _tone(m / "Mono.flac", channels=1)
    _tone(m / "Wave.wav")
    _tone(g / "Sound" / "Zap.mp3", seconds=0.3)
    write_wav(m / "Short.wav", 22050)
    (m / "Tune.mid").write_bytes(b"MThd")
    fits, low = (m / "Fits.mp3").read_bytes(), _samples(m / "Low.mp3")
    assert not audio.convert_game_audio(g).failed
    assert sorted(p.name for p in m.iterdir()) == ["Big.MP3", "Fits.mp3", "Loop.mp3", "Low.mp3", "Mono.mp3", "Short.wav",
                                                   "Tune.mid", "Wave.mp3"]
    assert (m / "Fits.mp3").read_bytes() == fits
    assert (g / "Sound" / "Zap.wav").exists()
    assert (g / me_music.CFG).read_text() == "me_music=1\n"
    assert _tag(m / "Loop.mp3") == {"PSPURP_LOOP": "44100 132300"}
    assert _tag(m / "Wave.mp3") == {"PSPURP_FROM": "wav"}
    assert _tag(m / "Low.mp3") == {}
    for name, kbps, seconds in (("Loop.mp3", 160, 4), ("Low.mp3", 160, 3), ("Big.MP3", 160, 3), ("Mono.mp3", 96, 3), ("Wave.mp3", 160, 3)):
        i = me_music.mp3_info(m / name)
        assert (i.rate, i.mpeg1) == (44100, True) and abs(i.kbps - kbps) <= 8, name
        assert i.channels == (1 if name == "Mono.mp3" else 2), name
        assert _samples(m / name) == i.samples, name
        # ffmpeg itself reads a 22 kHz MP3 529 samples too long: what counts is that nothing is lost or added here
        assert abs(i.samples - (low * 2 if name == "Low.mp3" else seconds * 44100)) <= (8 if name == "Low.mp3" else 0), name
    # nothing left to do, and nothing to complain about
    assert not audio.convert_game_audio(g).converted
    assert not [i for i in report.build_report(g).issues if i.code == "unsupported_audio"]
    (g / me_music.CFG).unlink()
    assert [i for i in report.build_report(g).issues if i.code == "unsupported_audio"]


@needs_ffmpeg
@pytest.mark.parametrize("tags, want", [
    ({"LOOPSTART": 44100}, "44100 176400"),                             # no end: up to the end of the song
    ({"LOOPSTART": 44100, "LOOPLENGTH": 10**9}, "44100 176400"),        # past the end: clamped
    ({"LOOPSTART": 10**9}, "176400 176400"),                            # empty loop: silence after the song
    ({"LOOPSTART": 0, "LOOPLENGTH": 0}, None),                          # would silence the whole song: no loop
])
def test_loop_rules(tmp_path, on, tags, want):
    g = _game(tmp_path / "g")
    _ogg(g / "Music" / "Song.ogg", tags)
    audio.convert_game_audio(g)
    assert _tag(g / "Music" / "Song.mp3").get("PSPURP_LOOP") == want


@needs_ffmpeg
def test_song_in_two_formats_stays_wav(tmp_path, on):
    """The engine takes .mid and .wav before .mp3, so the converted song must be a WAV next to them."""
    g = _game(tmp_path / "g")
    m = g / "Music"
    _ogg(m / "Song.ogg", {})
    (m / "song.mid").write_bytes(b"MThd")
    _tone(m / "Other.mp3")
    (m / "Other.mid").write_bytes(b"MThd")
    audio.convert_game_audio(g)
    assert sorted(p.name for p in m.iterdir()) == ["Other.mid", "Other.wav", "Song.wav", "song.mid"]
    assert not me_music.used_by(g)


@needs_ffmpeg
def test_broken_music_is_reported(tmp_path, on):
    g = _game(tmp_path / "g")
    (g / "Music" / "Bad.ogg").write_bytes(b"OggS nothing")
    res = audio.convert_game_audio(g)
    assert list(res.failed) == ["Music/Bad.ogg"] and (g / "Music" / "Bad.ogg").exists()
    assert len(list((g / "Music").iterdir())) == 1 and not me_music.used_by(g)


@needs_ffmpeg
def test_later_files_follow_the_game(tmp_path, on, monkeypatch):
    """Switched off again: a game that has MP3 music gets MP3, the others do not."""
    monkeypatch.setenv("PSPURP_ME_MUSIC", "0")
    a, b = _game(tmp_path / "a"), _game(tmp_path / "b")
    me_music.mark(a)
    for g in (a, b):
        audio.convert_path_in_place(_ogg(g / "Music" / "New.ogg", {}), g)
    assert (a / "Music" / "New.mp3").exists() and (b / "Music" / "New.wav").exists()


def test_old_engine_makes_no_mp3(on):
    assert me_music.wanted()
    _engine(on, me_music.ENGINE_BUILD - 1)
    assert not me_music.wanted()


def test_mp3_info_other_files(tmp_path):
    for i, data in enumerate((b"", b"ID3", b"RIFF" + b"\0" * 60, b"\xff\xfb\x90\x00" + b"\0" * 3000, b"\0" * 5000)):
        p = tmp_path / f"{i}.mp3"
        p.write_bytes(data)
        assert me_music.mp3_info(p) is None and not me_music.fits(p)


@needs_ffmpeg
def test_sync_needs_the_player(tmp_path, on, lib, card):
    src = _game(tmp_path / "src" / "Game")
    _ogg(src / "Music" / "Song.ogg", {})
    rec = import_game(src, lib)
    assert me_music.used_by(lib.game_dir(rec.id))
    files = sync.staged_files(lib, rec.id, Layout.PER_GAME)
    assert {"Music/Song.mp3", me_music.CFG} <= set(files) and next(iter(files)) == "EBOOT.PBP"
    _engine(on, me_music.ENGINE_BUILD - 1)
    plan = sync.plan_sync(lib, card, Layout.PER_GAME, [rec.id])
    assert "newer RPG Maker player" in plan.left_out[rec.id] and not plan.actions
    _engine(on, me_music.ENGINE_BUILD)
    assert not sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [rec.id])).failed
    assert list(card.rglob("Song.mp3")) and list(card.rglob(me_music.CFG))
