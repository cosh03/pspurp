"""Audio conversion (ffmpeg) and RTP fill."""
import subprocess
from pathlib import Path

import pytest

from conftest import HAS_FFMPEG, make_game, make_rtp, needs_ffmpeg, write_wav
from pspurp.core import audio, rtp, paths
from pspurp.core.audio import WAVE_IMA_ADPCM, WAVE_PCM


def test_wav_info_and_rules(tmp_path):
    w = tmp_path / "a.wav"
    write_wav(w, 22050)
    i = audio.wav_info(w)
    assert i.format_tag == WAVE_PCM and i.rate == 22050
    assert not audio.needs_conversion(w, music=False)
    assert not audio.needs_conversion(w, music=True)  # small PCM music stays (to22k.sh rule)
    write_wav(w, 44100)
    assert audio.needs_conversion(w, music=False)
    big = tmp_path / "big.wav"
    write_wav(big, 22050, seconds=30)  # > 1 MB of PCM music -> ADPCM
    assert big.stat().st_size > 1 << 20
    assert audio.needs_conversion(big, music=True) and not audio.needs_conversion(big, music=False)
    mid = tmp_path / "a.mid"
    mid.write_bytes(b"MThd")
    assert not audio.needs_conversion(mid, music=True)
    mp3 = tmp_path / "a.mp3"
    mp3.write_bytes(b"ID3")
    assert audio.needs_conversion(mp3, music=True)
    bad = tmp_path / "renamed.wav"
    bad.write_bytes(b"ID3 not a wav")
    assert audio.wav_info(bad) is None and audio.needs_conversion(bad, music=False)


def test_find_ffmpeg_prefers_bundled(tmp_path, monkeypatch):
    pkg = tmp_path / "pkg"
    (pkg / "bin").mkdir(parents=True)
    exe = pkg / "bin" / "ffmpeg"
    exe.write_text("#!/bin/sh\n")
    monkeypatch.setattr(paths, "package_dir", lambda: pkg)
    assert audio.find_ffmpeg() == str(exe)


@needs_ffmpeg
def test_convert_game_audio(tmp_path):
    g = make_game(tmp_path / "g")
    write_wav(g / "Music" / "Loud.wav", 44100, seconds=0.5)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=440:d=0.5",
                    str(g / "Music" / "Song.ogg")], check=True)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=880:d=0.3",
                    str(g / "Sound" / "Zap.mp3")], check=True)
    res = audio.convert_game_audio(g)
    assert sorted(res.converted) == ["Music/Loud.wav", "Music/Song.ogg", "Sound/Zap.mp3"]
    assert not res.failed
    assert not (g / "Music" / "Song.ogg").exists() and not (g / "Sound" / "Zap.mp3").exists()
    for f, tag in (("Music/Song.wav", WAVE_IMA_ADPCM), ("Music/Loud.wav", WAVE_IMA_ADPCM), ("Sound/Zap.wav", WAVE_PCM)):
        i = audio.wav_info(g / f)
        assert i.rate == 22050 and i.format_tag == tag, f
    assert audio.wav_info(g / "Sound" / "Zap.wav").bits == 16
    # second run: everything is already PSP-safe
    again = audio.convert_game_audio(g)
    assert again.converted == [] and again.skipped >= 4


def _write_u8_wav(path: Path, rate: int = 22050) -> None:
    import wave
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(1)  # 8-bit unsigned PCM, like OFF's system sounds
        w.setframerate(rate)
        w.writeframes(bytes((128 + (i % 40) - 20) for i in range(2000)))


def test_8bit_wav_needs_conversion(tmp_path):
    w = tmp_path / "Type1.WAV"
    _write_u8_wav(w)
    i = audio.wav_info(w)
    assert i.format_tag == WAVE_PCM and i.rate == 22050 and i.bits == 8
    assert audio.needs_conversion(w, music=False) and audio.needs_conversion(w, music=True)


@needs_ffmpeg
def test_8bit_sound_becomes_16bit(tmp_path):
    g = make_game(tmp_path / "g")
    (g / "Sound").mkdir(exist_ok=True)
    _write_u8_wav(g / "Sound" / "Type1.WAV")
    res = audio.convert_game_audio(g)
    assert not res.failed and "Sound/Type1.WAV" in [r.replace("\\", "/") for r in res.converted]
    i = audio.wav_info(g / "Sound" / "Type1.WAV")
    assert i.format_tag == WAVE_PCM and i.rate == 22050 and i.bits == 16 and i.channels == 1
    assert audio.convert_game_audio(g).converted == []


@needs_ffmpeg
def test_convert_failure_is_reported(tmp_path):
    g = make_game(tmp_path / "g")
    (g / "Music" / "Broken.ogg").write_bytes(b"not audio at all")
    res = audio.convert_game_audio(g)
    assert "Music/Broken.ogg" in res.failed


def test_rtp_plan(tmp_path):
    g = make_game(tmp_path / "g", refs=("Hero1", "Battle1", "Own"))
    r = make_rtp(tmp_path / "rtp")
    assert rtp.looks_like_rtp(r)
    plan = rtp.plan_fill(g, rtp.RtpIndex.scan(r))
    got = sorted(f"{folder}/{p.name}" for folder, p in plan.missing)
    assert got == ["CharSet/Hero1.png", "Music/Battle1.wav"]


@needs_ffmpeg
def test_rtp_fill_converts_audio(tmp_path):
    g = make_game(tmp_path / "g", refs=("Hero1", "Battle1"))
    r = make_rtp(tmp_path / "rtp")
    res = rtp.fill_rtp(g, r)
    assert sorted(res.copied) == ["CharSet/Hero1.png", "Music/Battle1.wav"]
    assert (g / "CharSet" / "Hero1.png").exists()
    i = audio.wav_info(g / "Music" / "Battle1.wav")
    assert i.rate == 22050 and i.format_tag == WAVE_IMA_ADPCM
    assert not (g / "CharSet" / "Unused.png").exists()
    # nothing left to add
    assert rtp.plan_fill(g, rtp.RtpIndex.scan(r)).missing == []


def test_rtp_fill_creates_missing_folder(tmp_path):
    g = make_game(tmp_path / "g", refs=("Chip1",))
    r = make_rtp(tmp_path / "rtp")
    (r / "ChipSet" / "Chip1.png").write_bytes((r / "CharSet" / "Hero1.png").read_bytes())
    res = rtp.fill_rtp(g, r)
    assert res.copied == ["ChipSet/Chip1.png"] and (g / "ChipSet" / "Chip1.png").exists()


# -- loop tags of Ogg music (the player reads them back from the WAV) --

def _ogg(path: Path, tags: dict, codec="libvorbis", rate=44100, seconds=4) -> Path:
    args = [a for k, v in tags.items() for a in ("-metadata", f"{k}={v}")]
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"sine=f=440:d={seconds}:r={rate}",
                    "-ac", "2", "-c:a", codec, *args, str(path)], check=True)
    return path


def _chunks(wav: Path) -> dict:
    import struct
    b = wav.read_bytes()
    assert struct.unpack("<I", b[4:8])[0] == len(b) - 8  # RIFF size
    out, at = {}, 12
    while at < len(b):
        cid, size = b[at:at + 4], struct.unpack("<I", b[at + 4:at + 8])[0]
        out[cid] = b[at + 8:at + 8 + size]
        at += 8 + size + (size & 1)
    return out


def _wav_loop(wav: Path):
    import struct
    c = _chunks(wav)
    if b"smpl" not in c:
        return None
    assert list(c).index(b"smpl") < list(c).index(b"data")  # the player stops looking at the samples
    s = c[b"smpl"]
    assert len(s) == 60 and s[:4] == b"PSPU" and struct.unpack("<I", s[28:32])[0] == 1
    first, last = struct.unpack("<II", s[44:52])
    return first, (last + 1) & 0xFFFFFFFF


@needs_ffmpeg
@pytest.mark.parametrize("tags, loop", [
    ({"LOOPSTART": 44100, "LOOPLENGTH": 88200}, (22050, 66150)),
    ({"loopstart": 44100, "LoopEnd": 88200}, (22050, 44100)),
    ({"LOOPSTART": 44100}, (22050, 88200)),                             # no end: up to the end of the file
    ({"LOOPSTART": 44100, "LOOPLENGTH": 44100, "LOOPEND": 9}, (22050, 44100)),   # the length wins
    ({"LOOPSTART": 44100, "LOOPLENGTH": 10**9}, (22050, 88200)),        # past the end: clamped
    ({"LOOPSTART": 10**9}, (88200, 88200)),                             # empty loop: silence after the song
    ({"LOOPSTART": 0, "LOOPLENGTH": 0}, None),                          # would silence the whole song: no loop
    ({"LOOPSTART": 0, "LOOPEND": 0}, None),
    ({"LOOPSTART": "yes", "LOOPLENGTH": "all"}, None),                  # text instead of numbers: no loop
    ({"LOOPSTART": "intro", "LOOPLENGTH": 88200}, None),
    ({"LOOPSTART": 44100, "LOOPLENGTH": "long"}, None),
    ({"LOOPSTART": 44100, "LOOPEND": "end"}, None),
    ({"LOOPSTART": -5}, None),
    ({"LOOPLENGTH": 88200}, None),
    ({"TITLE": "LOOPSTART"}, None),
])
def test_music_keeps_ogg_loop(tmp_path, tags, loop):
    g = make_game(tmp_path / "g")
    out = audio.convert_path_in_place(_ogg(g / "Music" / "Song.ogg", tags), g)
    assert out.name == "Song.wav" and _wav_loop(out) == loop
    assert audio.wav_info(out).format_tag == WAVE_IMA_ADPCM and not audio.needs_conversion(out, music=True)
    assert not list(out.parent.glob("*.loop")) and not list(out.parent.glob("*tmp*"))


@needs_ffmpeg
def test_loop_samples_unchanged_and_opus_and_effects(tmp_path):
    g = make_game(tmp_path / "g")
    a = audio.convert_path_in_place(_ogg(g / "Music" / "A.ogg", {}), g)
    b = audio.convert_path_in_place(_ogg(g / "Music" / "B.ogg", {"LOOPSTART": 100}), g)
    ca, cb = _chunks(a), _chunks(b)
    assert _wav_loop(a) is None and _wav_loop(b) == (50, 88200)
    assert ca[b"data"] == cb[b"data"] and ca[b"fact"] == cb[b"fact"]
    # Opus counts at 48 kHz, also when the file says it came from 44.1
    o = audio.convert_path_in_place(_ogg(g / "Music" / "O.opus", {"LOOPSTART": 48000, "LOOPLENGTH": 48000}, "libopus"), g)
    assert _wav_loop(o) == (22050, 44100)
    # effects never loop
    s = audio.convert_path_in_place(_ogg(g / "Sound" / "S.ogg", {"LOOPSTART": 100}), g)
    assert _wav_loop(s) is None


def test_ogg_loop_broken_files(tmp_path):
    p = tmp_path / "x.ogg"
    for data in (b"", b"OggS", b"RIFF" + b"\0" * 60, b"OggS" + b"\0" * 22 + b"\x01\x1e\x01vorbis" + b"\0" * 23):
        p.write_bytes(data)
        assert audio.ogg_loop(p) is None
