"""Real games from the local PSPURP workspace ($PSPURP_WORKSPACE, read-only). Skipped when absent. Slow-ish (real audio conversion)."""
import shutil
from pathlib import Path

import pytest

from conftest import PSP_EASYRPG, HAS_FFMPEG
from pspurp.core import audio, detect, pbp, sync
from pspurp.core.importer import import_game
from pspurp.core.library import GameStatus
from pspurp.core.settings import Layout

SF_ZIP = PSP_EASYRPG / "dl" / "spacefuneral" / "upload-5062406.bin"
SF_STAGED = PSP_EASYRPG / "release" / "PSP" / "GAME" / "SpaceFuneral"
KIDNAP_LZH = PSP_EASYRPG / "dl" / "kidnap" / "x" / "Kidnapped" / "Kidnapped.lzh"

real = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")


@real
@pytest.mark.skipif(not SF_ZIP.exists(), reason="Space Funeral download not present")
def test_space_funeral_zip(lib, card):
    before = SF_ZIP.stat().st_mtime_ns
    rec = import_game(SF_ZIP, lib)
    assert SF_ZIP.stat().st_mtime_ns == before
    assert rec.title.lower().startswith("space funeral") or rec.title
    gd = lib.game_dir(rec.id)
    assert not list(gd.glob("Music/*.mp3")) and not list(gd.glob("Sound/*.mp3"))
    for f in gd.glob("Music/*.wav"):
        assert audio.wav_info(f).rate == 22050
    assert not (gd / "Harmony.dll").exists()
    assert rec.icon_source.lower().startswith("title/")
    plan = sync.plan_sync(lib, card, Layout.PER_GAME, [rec.id])
    res = sync.run_sync(plan)
    assert not res.failed
    eb = next(card.glob("PSP/GAME/*/EBOOT.PBP"))
    assert pbp.Pbp.read(eb).sfo.values["TITLE"] == rec.title


@real
@pytest.mark.skipif(not SF_STAGED.exists(), reason="staged Space Funeral not present")
def test_already_staged_game_needs_no_conversion(lib):
    rec = import_game(SF_STAGED, lib)
    assert rec.audio_failed == {}
    # the old EBOOT next to the game is not part of the game data
    assert detect.detect_game(lib.game_dir(rec.id)).title == rec.title


@real
@pytest.mark.skipif(not KIDNAP_LZH.exists(), reason="Kidnapped.lzh not present")
def test_kidnapped_lzh(lib):
    rec = import_game(KIDNAP_LZH, lib)
    gd = lib.game_dir(rec.id)
    assert (gd / "RPG_RT.ldb").exists() and len(list(gd.glob("Map*.lmu"))) >= 4
    assert rec.status in (GameStatus.READY, GameStatus.WARNINGS, GameStatus.NEEDS_RTP)
