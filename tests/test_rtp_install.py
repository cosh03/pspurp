"""RTP packs: download/unpack into app data (fixture + the real installer when cached), idempotence,
pack choice by engine, alias names by language, missing-file detection for FullPackageFlag games, and the
library-wide fix."""
import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from pspurp.core import Settings, fix_all_rtp, games_needing_rtp, import_game, rtp, rtp_install
from pspurp.core.errors import PSPURPError

from conftest import make_game, write_wav

REAL = Path.home() / ".cache" / "pspurp-rtp-research"


def fixture_zip(path: Path) -> bytes:
    """A zip that unpacks to an RTP-looking tree (stands in for the NSIS installer in tests)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        png = io.BytesIO()
        Image.new("RGB", (24, 32), (9, 9, 9)).save(png, "PNG")
        for name in ("CharSet/Hero1.png", "CharSet/Warrior1.png", "ChipSet/World.png", "System/System.png", "Title/Title.png"):
            z.writestr("RTP/" + name, png.getvalue())
        wav = io.BytesIO()
        tmp = path.parent / "tmp.wav"
        write_wav(tmp, 22050)
        for name in ("Sound/Decision1.wav", "Sound/Open1.wav", "Sound/Bite.wav", "Music/Battle1.wav"):
            z.writestr("RTP/" + name, tmp.read_bytes())
        z.writestr("RTP/uninst.exe", b"MZ nope")
        z.writestr("RTP/$PLUGINSDIR/x.dll", b"nope")
    return buf.getvalue()


@pytest.fixture
def fake_pack(app_home, tmp_path, monkeypatch):
    """Point the 2000-en pack at a fixture zip served by a fake fetch; returns (fetch, calls)."""
    data = fixture_zip(tmp_path / "fx.zip")
    calls = []

    def fetch(url, dest, progress, cancel):
        calls.append(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        if progress:
            progress(1.0, "Downloading… done")

    sha = hashlib.sha256(data).hexdigest()
    monkeypatch.setitem(rtp_install.PACKS, "2000-en",
                        rtp_install.pack_with("2000-en", sha256=sha, download_bytes=len(data), url="https://x/rtp2000.exe"))
    return fetch, calls


def test_install_unpacks_only_rtp_folders_and_is_idempotent(fake_pack, app_home):
    fetch, calls = fake_pack
    steps = []
    info = rtp_install.install_pack("2000-en", lambda f, m: steps.append((f, m)), None, fetch)
    assert info.path == app_home / "rtp" / "2000-en"
    assert rtp.looks_like_rtp(info.path)
    assert (info.path / "Sound" / "Decision1.wav").is_file()
    assert not (info.path / "uninst.exe").exists() and not (info.path / "$PLUGINSDIR").exists()
    assert info.file_count == 9 and info.size_bytes > 0
    m = json.loads((info.path / "manifest.json").read_text())
    assert m["key"] == "2000-en" and m["download_sha256"] == rtp_install.PACKS["2000-en"].sha256
    assert steps[-1][0] == 1.0
    # second call: nothing downloaded, same pack
    again = rtp_install.install_pack("2000-en", None, None, fetch)
    assert again.installed == info.installed and len(calls) == 1
    assert [p.key for p in rtp_install.installed_packs()] == ["2000-en"]
    assert rtp_install.installed_dir("RPG Maker 2000") == info.path
    assert rtp_install.installed_dir("RPG Maker 2003") is None
    # re-download: the cached download is reused, folder rebuilt
    rtp_install.install_pack("2000-en", None, None, fetch, force=True)
    assert len(calls) == 1 and rtp.looks_like_rtp(info.path)
    rtp_install.remove_pack("2000-en")
    assert rtp_install.installed_packs() == []


def test_changed_vendor_file_is_refused_with_plain_message(fake_pack, monkeypatch):
    fetch, _ = fake_pack
    monkeypatch.setitem(rtp_install.PACKS, "2000-en", rtp_install.pack_with("2000-en", sha256="0" * 64))
    with pytest.raises(rtp_install.RtpDownloadError) as e:
        rtp_install.install_pack("2000-en", None, None, fetch)
    assert "choose its folder in Settings" in str(e.value)
    assert rtp_install.installed_packs() == []


def test_pack_choice_by_engine_and_manual_fallback(app_home, tmp_path):
    assert rtp_install.pack_for("RPG Maker 2000").key == "2000-en"
    assert rtp_install.pack_for("RPG Maker 2003").key == "2003-en"
    assert rtp_install.rtp_dir_for("RPG Maker 2003", None) is None
    manual = tmp_path / "myrtp"
    manual.mkdir()
    assert rtp_install.rtp_dir_for("RPG Maker 2003", manual) == manual
    assert rtp_install.total_download_bytes() == sum(p.download_bytes for p in rtp_install.PACKS.values())


def test_alias_names_follow_the_game_language():
    bite = next(e for e in rtp.rtp_names("RPG Maker 2003") if e.folder == "Sound" and e.official == "bite")
    assert rtp.names_to_look_for(bite, 932) == ["bite", "噛む"]           # Japanese game: official + Japanese
    assert rtp.names_to_look_for(bite, 1252) == ["bite", "bloodsuck"]      # Western: official + English translations
    assert "물다" in rtp.names_to_look_for(bite, 949)
    hero = next(e for e in rtp.rtp_names("RPG Maker 2000") if e.folder == "Monster" and e.official == "Warrior1")
    assert rtp.names_to_look_for(hero, 1252) == ["Warrior1", "Hero1"]      # Don Miguel name


def test_full_package_game_missing_rtp_sounds_is_detected(tmp_path):
    g = make_game(tmp_path / "g", is_2003=True, refs=("Decision1", "Open1", "Bite", "Own"), full_package=True)
    sounds = {m.name.lower() for m in rtp.missing_rtp_files(g) if m.folder == "Sound"}
    assert sounds == {"bite", "decision1", "open1"}
    (g / "Sound" / "Decision1.wav").write_bytes(b"RIFF")
    sounds = {m.name.lower() for m in rtp.missing_rtp_files(g) if m.folder == "Sound"}
    assert sounds == {"bite", "open1"}


def test_import_marks_full_package_game_that_needs_rtp(lib, tmp_path):
    g = make_game(tmp_path / "g", is_2003=True, refs=("Decision1", "Open1"), full_package=True)
    rec = import_game(g, lib)
    assert rec.full_package and rec.needs_rtp
    clean = make_game(tmp_path / "c", title="Clean", refs=("Own",), full_package=True)
    assert not import_game(clean, lib).needs_rtp
    assert [r.title for r in games_needing_rtp(lib)] == ["Tiny Quest"]


def test_import_fills_from_installed_pack_and_aliases(fake_pack, lib, tmp_path):
    fetch, _ = fake_pack
    rtp_install.install_pack("2000-en", None, None, fetch)
    # a 2000 game: "Hero1" is both the official CharSet name and the Don Miguel name of Monster/Warrior1;
    # the pack's CharSet/Hero1 is copied as is, and the fixture has no Monster folder
    g = make_game(tmp_path / "g", refs=("Hero1", "Decision1", "Own"))
    rec = import_game(g, lib)
    assert not rec.needs_rtp
    assert "Sound/Decision1.wav" in rec.rtp_added
    assert "CharSet/Hero1.png" in rec.rtp_added
    assert not any(a.startswith("CharSet/Warrior1") for a in rec.rtp_added)
    # a game that asks for a translated name gets the official file under that name
    g2 = make_game(tmp_path / "g2", title="Alias", refs=("Basis",))     # Don Miguel name of ChipSet/World
    rec2 = import_game(g2, lib)
    assert "ChipSet/Basis.png" in rec2.rtp_added and (lib.game_dir(rec2.id) / "ChipSet" / "Basis.png").is_file()


def test_official_and_alias_name_both_referenced_get_both_files(fake_pack, lib, tmp_path):
    # Dooms / iLL nATURED (EasyRPG sweep 2026-12-11): maps use ChipSet World (official) and Basis (Don Miguel);
    # only World was copied, so the PSP showed "Image not found: ChipSet/Basis" (no RTP there to map aliases)
    fetch, _ = fake_pack
    rtp_install.install_pack("2000-en", None, None, fetch)
    g = make_game(tmp_path / "g", title="Both", refs=("World", "Basis"))
    assert {m.name for m in rtp.missing_rtp_files(g) if m.folder == "ChipSet"} == {"World", "Basis"}
    rec = import_game(g, lib)
    assert {"ChipSet/World.png", "ChipSet/Basis.png"} <= set(rec.rtp_added) and not rec.needs_rtp
    d = lib.game_dir(rec.id) / "ChipSet"
    assert (d / "World.png").is_file() and (d / "Basis.png").is_file()
    # the game already ships World: only the alias is missing
    g2 = make_game(tmp_path / "g2", title="Half", refs=("World", "Basis"))
    (g2 / "ChipSet").mkdir()
    Image.new("RGB", (24, 32)).save(g2 / "ChipSet" / "World.png")
    assert [m.name for m in rtp.missing_rtp_files(g2) if m.folder == "ChipSet"] == ["Basis"]
    assert [i.name for i in rtp.plan_fill(g2, rtp.RtpIndex.scan(rtp_install.installed_dir("RPG Maker 2000"))).missing
            if i.folder == "ChipSet"] == ["Basis.png"]


def test_import_downloads_pack_when_allowed(fake_pack, lib, tmp_path, monkeypatch):
    fetch, calls = fake_pack
    monkeypatch.setattr(rtp_install, "_default_fetch", fetch)
    g = make_game(tmp_path / "g", refs=("Decision1",))
    rec = import_game(g, lib)                     # not allowed: flagged, nothing downloaded
    assert rec.needs_rtp and calls == []
    rec2 = import_game(make_game(tmp_path / "g2", title="Two", refs=("Open1",)), lib, auto_rtp=True)
    assert not rec2.needs_rtp and len(calls) == 1 and "Sound/Open1.wav" in rec2.rtp_added
    # the first game is fixed by "Fix all games"
    res = fix_all_rtp(lib)
    assert res.fixed == ["Tiny Quest"] and not res.failed
    assert not lib.get(rec.id).needs_rtp and games_needing_rtp(lib) == []


def test_fix_all_without_any_rtp_reports_plainly(lib, tmp_path):
    import_game(make_game(tmp_path / "g", refs=("Decision1",)), lib)
    res = fix_all_rtp(lib)
    assert list(res.failed) == ["Tiny Quest"] and "Settings" in res.failed["Tiny Quest"]
    with pytest.raises(PSPURPError):
        from pspurp.core import fill_rtp_for
        fill_rtp_for(lib, lib.games()[0].id)


def test_settings_auto_rtp_round_trip(app_home):
    s = Settings()
    assert s.auto_rtp is True
    s.auto_rtp = False
    s.save()
    assert Settings.load().auto_rtp is False


@pytest.mark.skipif(not (REAL / "rpg2003_rtp_installer.zip").is_file() or not (REAL / "rpg2000_rtp_installer.exe").is_file(),
                    reason="real vendor installers not in the cache")
def test_real_vendor_installers_unpack(app_home, tmp_path):
    """The real NSIS installers (zip + exe) open with the bundled 7-Zip; nothing is executed."""
    from pspurp.core.jobs import Reporter
    for key, name in (("2003-en", "rpg2003_rtp_installer.zip"), ("2000-en", "rpg2000_rtp_installer.exe")):
        pack = rtp_install.PACKS[key]
        tree = rtp_install._unpack(REAL / name, tmp_path / key, Reporter(None), None, pack.inner_name)
        assert rtp.looks_like_rtp(tree)
        assert (tree / "Sound" / "Decision1.wav").is_file()
        if key == "2003-en":
            assert (tree / "System2").is_dir() and (tree / "BattleWeapon").is_dir()
        # every official English name of the table is really in the pack
        idx = rtp.RtpIndex.scan(tree)
        have = {(f, b) for f, e in idx.files.items() for b in e}
        want = {(e.folder.lower(), e.official.lower()) for e in rtp.rtp_names("RPG Maker " + pack.engine)}
        assert want <= have
