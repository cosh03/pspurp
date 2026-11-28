"""Audio conversion (ffmpeg) and RTP fill."""
import subprocess
from pathlib import Path

import pytest

from conftest import HAS_FFMPEG, make_game, make_rtp, needs_ffmpeg, write_wav
from rpg_pocket.core import audio, rtp, paths
from rpg_pocket.core.audio import WAVE_IMA_ADPCM, WAVE_PCM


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
