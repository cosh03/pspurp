"""Ren'Py (experimental, on by default): detection, the compatibility check's plain reasons, refusal, conversion through the pinned
converter, the PSPURP launcher / per-game card layouts, the itch.io list and the experimental switch."""
import json
import sys
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from conftest import make_fake_engine
from pspurp.core import Layout, import_game, itch, pspurp, renpy_convert as RC, sync
from pspurp.core.errors import PSPURPError, UnsupportedGameError
from pspurp.core.systems import renpy as R

SCRIPT = '''define e = Character("Eileen", color="#c8ffc8")
image bg room = "room.png"
label start:
    scene bg room
    with dissolve
    e "Hello from the PSP."
    menu:
        "Go left":
            jump left
        "Go right":
            e "Right it is."
    return
label left:
    e "Left."
    return
'''
OPTIONS = 'define config.name = _("Tiny Novel")\n'


@pytest.fixture
def on():
    R.set_enabled(True)
    itch.set_experimental(True)
    yield
    R.set_enabled(None)
    itch.set_experimental(False)


def make_novel(root: Path, gamedir: str = "game") -> Path:
    g = root / gamedir
    (g / "gui").mkdir(parents=True)
    (g / "images").mkdir()
    (g / "script.rpy").write_text(SCRIPT, encoding="utf-8")
    (g / "options.rpy").write_text(OPTIONS, encoding="utf-8")
    Image.new("RGB", (1280, 720), (40, 90, 160)).save(g / "images" / "room.png")
    Image.new("RGB", (1280, 720), (200, 60, 80)).save(g / "gui" / "main_menu.png")
    (root / "renpy").mkdir(exist_ok=True)
    return g


# ---- detection ---------------------------------------------------------------------------------------------
def test_find_game_dir_pc_mac_android(tmp_path):
    pc = make_novel(tmp_path / "pc" / "Novel-1.0-pc")
    assert RC.find_game_dir(tmp_path / "pc") == pc
    mac = tmp_path / "mac" / "Novel.app" / "Contents" / "Resources" / "autorun" / "game"
    mac.mkdir(parents=True)
    (mac / "scripts.rpa").write_bytes(b"RPA-3.0 0000000000000000 00000000\n")
    assert RC.find_game_dir(tmp_path / "mac") == mac
    apk = tmp_path / "apk" / "assets" / "x-game"
    apk.mkdir(parents=True)
    (apk / "x-script.rpyc").write_bytes(b"RENPY RPC2")
    assert RC.find_game_dir(tmp_path / "apk") == apk
    assert RC.find_game_dir(tmp_path / "nothing") is None
    assert RC.looks_like_renpy_names(["Novel-1.0-pc/game/archive.rpa", "Novel-1.0-pc/renpy/__init__.py"])
    assert not RC.looks_like_renpy_names(["game/data.win", "game.exe"])


def test_switched_off_explains_the_setting(tmp_path):
    R.set_enabled(False)
    try:
        make_novel(tmp_path / "n")
        with pytest.raises(UnsupportedGameError) as e:
            R.RENPY.detect(tmp_path / "n")
        assert "Ren'Py visual novels" in str(e.value)
        assert not R.RENPY.detect_names(["x/game/script.rpyc"])
    finally:
        R.set_enabled(None)


# ---- the check's verdicts in plain language ------------------------------------------------------------------
def _analysis(reasons, verdict="MOSTLY", **extra):
    r = {"gamedir": "/g/game", "verdict": verdict, "reasons": reasons, "renpy_version": "8.3.4",
         "decompiled": [3, 3], "assets": {"game_mb": 12, "live2d_files": 0},
         "scan": {"resolution": [1920, 1080], "script_lines": 900, "counts": {}, "custom_screens": [],
                  "call_screen_targets": {}}}
    for k, v in extra.items():
        (r["scan"] if k in ("counts", "custom_screens", "call_screen_targets") else r)[k] = v
    return r


def test_check_result_no_only_for_certain_blockers():
    # the survey's NO rules (custom-screen gameplay, heavy Python) are suspicions: MOSTLY, flagged risky
    sus = RC.CheckResult.from_analysis(_analysis([
        "custom-screen driven gameplay (31 call screen, 34 interactive custom screens)",
        "heavy Python (16 classes, 1214 py lines)", "shader/blur/matrixcolor (360)"], "NO"))
    assert sus.ok and sus.verdict == "MOSTLY" and sus.risky and sus.blockers == []
    assert sus.codes == ["screen_gameplay", "heavy_python", "shaders"] and sus.survey_verdict == "NO"
    assert "31 calls, 34 screens" in sus.degraded[0] and "may not be fully playable" in sus.summary()
    assert sus.analyzer.startswith("renpy-" + RC.RULES_VERSION + "-")
    # certain: Live2D in the script, a called drag screen, compiled modules imported, 3D models shown
    live = RC.CheckResult.from_analysis(_analysis(["Live2D"], "NO", counts={"live2d": 4}))
    assert not live.ok and live.codes == ["live2d"] and "Live2D models (4" in live.blockers[0]
    msg = live.refusal("Big Game")
    assert msg.startswith("“Big Game” can't run on the PSP") and "Live2D" in msg
    drag = RC.CheckResult.from_analysis(_analysis(
        ["drag&drop (5)"], "NO", counts={"drag": 5}, call_screen_targets={"puzzle": 2, "phone": 1},
        custom_screens=[{"name": "puzzle", "interactive": True, "drag": True},
                        {"name": "phone", "interactive": True, "drag": True},      # a draggable viewport only
                        {"name": "toy", "interactive": True, "drag": True}],
        certain={"drag_screens": ["puzzle", "toy"]}))
    assert drag.verdict == "NO" and drag.codes == ["drag_called"] and "puzzle" in drag.blockers[0]
    assert "phone" not in drag.blockers[0]
    shown = RC.CheckResult.from_analysis(_analysis(["drag&drop (5)"], "NO", counts={"drag": 5},
                                                   custom_screens=[{"name": "toy", "drag": True}]))
    assert shown.verdict == "MOSTLY" and shown.codes == ["drag"]
    chat = RC.CheckResult.from_analysis(_analysis([], certain={"python_speakers": ["mc", "r", "v"]}))
    assert chat.verdict == "MOSTLY" and chat.risky and chat.codes == ["python_speakers"]
    assert "can't be played as intended" in chat.summary()
    mods = RC.CheckResult.from_analysis(_analysis([], certain={"native_imported": ["fastmath"],
                                                               "models_named": ["ship.glb"]}))
    assert mods.verdict == "NO" and mods.codes == ["model3d", "python_modules"]
    # unreadable scripts: certain; an old Ren'Py whose scripts were read is only "untested"
    none = RC.CheckResult.from_analysis({"verdict": "UNKNOWN", "reasons": ["no script could be read"],
                                         "gamedir": "/g/game", "decompiled": [4, 0], "scan": {}})
    assert none.verdict == "NO" and none.codes == ["no_script"]
    old = _analysis([], renpy_version="6.15.7", decompiled=[0, 0], has_rpy_source=True)
    assert RC.CheckResult.from_analysis(old).codes == ["untested_version"]
    old["scan"]["script_lines"] = 0
    old["has_rpy_source"], old["decompiled"] = False, [5, 0]
    assert RC.CheckResult.from_analysis(old).codes == ["renpy_version"]
    assert RC.CheckResult.from_analysis({"verdict": "UNKNOWN", "reasons": ["no game folder"]}).codes == ["no_game"]
    # MOSTLY / FULL in plain words
    mostly = RC.CheckResult.from_analysis(_analysis([
        "movies (2 files, 0 MB; needs PSP AVC re-encode)", "fancy ATL (27)", "libs: Kinetic Text Tags (text effects)"]))
    assert mostly.ok and not mostly.risky and mostly.blockers == []
    assert mostly.degraded == ["Movies (2 files) are converted to PSP video.",
                               "Complex animations (27) are simplified.",
                               "Add-on libraries (Kinetic Text Tags (text effects)) don't run; their effects are left out."]
    assert RC.CheckResult.from_analysis(_analysis([], "FULL")).verdict == "FULL"


SURVEY = Path.home() / "renpy-study" / "survey" / "results"


@pytest.mark.skipif(not (SURVEY / "syrup.json").is_file(), reason="renpy-study survey results not present")
def test_survey_games_strict_verdicts():
    got = {n: RC.CheckResult.from_analysis(json.loads((SURVEY / f"{n}.json").read_text()))
           for n in ("syrup", "hotsprings", "stp", "tinybunny", "sc2vn")}
    assert got["syrup"].verdict == got["hotsprings"].verdict == "FULL"
    assert got["stp"].verdict == "MOSTLY" and not got["stp"].risky
    # custom-screen gameplay / heavy Python are suspicions: MOSTLY, flagged risky (never NO)
    assert got["tinybunny"].verdict == got["sc2vn"].verdict == "MOSTLY"
    assert got["tinybunny"].risky and got["sc2vn"].risky


def test_parse_report():
    text = ("game: Tiny Novel  (/x/game)\nscreen 1280x720 -> scale 0.375\n"
            "statements in labels: 120, compiled fully: 118 (98.3%)\nconvert time 2.5 s\n\n"
            "unsupported / approximated (count, first example):\n     67  transition approximated by dissolve: vpunch\n"
            "      2  ATL parallel: parallel:\n\nimage tags (entries):\n  bg(1)\n")
    r = RC.parse_report(text)
    assert (r.name, r.statements, r.compiled, r.seconds) == ("Tiny Novel", 120, 118, 2.5)
    assert r.unsupported == [[67, "transition approximated by dissolve", "vpunch"], [2, "ATL parallel", "parallel:"]]
    assert round(r.coverage, 1) == 98.3


# ---- import → convert → card ---------------------------------------------------------------------------------
@pytest.fixture
def novel_zip(tmp_path):
    src = tmp_path / "src"
    make_novel(src / "TinyNovel-1.0-pc")
    z = tmp_path / "TinyNovel-1.0-pc.zip"
    with zipfile.ZipFile(z, "w") as zf:
        for p in sorted(src.rglob("*")):
            if p.is_file():
                zf.write(p, p.relative_to(src).as_posix())
    return z


def test_import_converts_and_syncs_to_both_layouts(tmp_path, lib, card, on, novel_zip, monkeypatch):
    rec = import_game(novel_zip, lib)
    assert (rec.system, rec.title, rec.rom) == ("renpy", "Tiny Novel", "data.pak")
    gdir = lib.game_dir(rec.id)
    assert {p.name for p in gdir.iterdir()} == {"data.pak", "title.png", RC.INFO_FILE}
    assert (gdir / "data.pak").read_bytes()[:3] == b"RPK"
    codes = [i.code for i in rec.compat.issues]
    assert codes[0] == "renpy_experimental" and "renpy_verdict" in codes and "renpy_coverage" in codes
    assert rec.experimental and R.RENPY.title_screen(gdir).name == "title.png"
    info = json.loads((gdir / RC.INFO_FILE).read_text())
    assert info["check"]["verdict"] == "FULL" and info["convert"]["statements"] > 0

    # the same download again: converted once, taken from the cache
    rec2 = import_game(novel_zip, lib)
    assert any("from the cache" in n for n in rec2.import_notes)

    # PSPURP launcher layout: shared player + index entry that starts it with the game folder
    eb = make_fake_engine(tmp_path / "fake-launcher" / "EBOOT.PBP")
    monkeypatch.setattr(pspurp, "launcher_eboot", lambda: eb)
    res = sync.run_sync(sync.plan_sync(lib, card, Layout.PSPURP, [rec.id], []))
    assert not res.failed, res.failed
    base = card / "PSP" / "GAME" / "PSPURP"
    assert (base / "players" / "renpy" / "EBOOT.PBP").read_bytes() == R.RENPY.engine_eboot().read_bytes()
    entry = next(e for e in json.loads((base / "library" / "index.json").read_text())["games"]
                 if e["system"] == "renpy")
    gid = entry["id"]
    assert entry["launch"] == {"eboot": "ms0:/PSP/GAME/PSPURP/players/renpy/EBOOT.PBP",
                               "argv0": "ms0:/PSP/GAME/PSPURP/players/renpy/EBOOT.PBP",
                               "args": [f"ms0:/PSP/GAME/PSPURP/games/{gid}"]}
    assert entry["saves_hint"].endswith(f"games/{gid}/saves")
    gfolder = base / "games" / gid
    assert (gfolder / "data.pak").is_file() and (gfolder / "saves").is_dir()
    info = R.RENPY.detect_card_folder(gfolder)
    assert info is not None and info.title == "Tiny Novel" and info.rom == "data.pak"

    # a save the player wrote is the player's: backed up, never deleted
    (gfolder / "saves" / "1.sav").write_bytes(b"save")
    assert [s.label for s in R.RENPY.save_files(gfolder, card)] == ["saves/1.sav"]
    assert R.RENPY.is_user_file("saves/1.sav") and R.RENPY.is_user_file("lastrun.log")

    # per-game layout: the player is the game's own EBOOT
    res = sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [rec2.id], []))
    assert not res.failed, res.failed
    folder = card / "PSP" / "GAME" / lib.get(rec2.id).folder
    assert (folder / "EBOOT.PBP").is_file() and (folder / "data.pak").is_file()


def test_no_games_are_refused_with_the_reason(tmp_path, lib, on, novel_zip, monkeypatch):
    no = RC.CheckResult.from_analysis(_analysis(["Live2D"], "NO", counts={"live2d": 2}))
    monkeypatch.setattr(RC, "check", lambda *a, **k: no)
    converted = []
    monkeypatch.setattr(RC, "convert", lambda *a, **k: converted.append(a))
    with pytest.raises(UnsupportedGameError) as e:
        import_game(novel_zip, lib)
    assert "Live2D" in str(e.value) and "can't run on the PSP" in str(e.value)
    assert converted == [] and lib.games() == []


# ---- itch.io --------------------------------------------------------------------------------------------------
def test_itch_renpy_list_and_uploads(on):
    assert "renpy" in {s.key for s in itch.SOURCES}
    U = itch.Upload
    ups = [U(1, "novel-web.zip", 9, type="html"), U(2, "novel.apk", 50, platforms=["android"]),
           U(3, "novel-mac.zip", 40, platforms=["osx"]), U(4, "novel-pc.zip", 60, platforms=["windows", "linux"]),
           U(5, "ost.zip", 30, type="soundtrack")]
    sysid, picked = itch.plan_uploads(ups, ["Ren'Py", "Visual Novel"])
    assert sysid == "renpy"
    assert [u.id for u in picked][:3] == [4, 3, 2] and 5 not in [u.id for u in picked]
    assert itch.runnable_system(["renpy"]) == "Ren'Py"
    itch.set_experimental(False)
    assert "renpy" not in {s.key for s in itch.SOURCES} and itch.runnable_system(["renpy"]) == ""
    assert "renpy" in itch.SOURCES_BY_KEY      # games already tagged with the list still show their chip


def test_settings_switch_reaches_core(qtbot):
    from pspurp.core.settings import Settings
    from pspurp.ui.context import AppContext
    from pspurp.ui.settings_page import SettingsPage
    ctx = AppContext(Settings())
    try:
        page = SettingsPage(ctx)
        qtbot.addWidget(page)
        # on by default (labelled experimental), the setting hides it
        assert page.experimental_cb.isChecked() and R.enabled() and itch.experimental_on()
        assert page.share_compat_cb.isChecked()
        page.experimental_cb.setChecked(False)
        assert not ctx.settings.renpy_games and not R.enabled() and not itch.experimental_on()
        assert not Settings.load().renpy_games
        page.experimental_cb.setChecked(True)
        assert R.enabled() and itch.experimental_on() and Settings.load().renpy_games
        page.share_compat_cb.setChecked(False)
        assert Settings.load().share_compat is False
    finally:
        R.set_enabled(None)
        itch.set_experimental(False)


def test_converted_folder_comes_back_from_the_card(tmp_path, lib, on, novel_zip):
    rec = import_game(novel_zip, lib)
    folder = tmp_path / "card-copy" / "414308560f6d"
    folder.mkdir(parents=True)
    for p in lib.game_dir(rec.id).iterdir():
        (folder / p.name).write_bytes(p.read_bytes())
    (folder / "saves").mkdir()
    back = import_game(folder, lib)
    assert (back.system, back.title, back.rom) == ("renpy", "Tiny Novel", "data.pak")
    assert (lib.game_dir(back.id) / "data.pak").read_bytes() == (folder / "data.pak").read_bytes()


def test_archive_names_outside_the_game_are_refused(tmp_path, lib, on):
    import pickle
    import zlib
    root = tmp_path / "Evil-1.0-pc"
    g = make_novel(root)
    idx = zlib.compress(pickle.dumps({"../../escape.rpyc": [(0, 4, "")]}, protocol=2))
    head = b"RPA-3.0 %016x %08x\n" % (60, 0)
    (g / "archive.rpa").write_bytes(head.ljust(60, b"\0") + idx)
    with pytest.raises(Exception) as e:
        import_game(root, lib)
    assert "unsafe file name" in str(e.value)
    assert not (tmp_path / "escape.rpyc").exists() and lib.games() == []


def test_cache_keeps_few_paks_and_drops_stale_work(tmp_path, monkeypatch):
    import os
    import time
    root = RC.cache_root()
    for i in range(5):
        d = root / f"k{i}"
        (d / "out-dead").mkdir(parents=True)
        (d / RC.PAK).write_bytes(b"RPK2")
        old = time.time() - 10 * 3600
        os.utime(d / "out-dead", (old, old))
        os.utime(d, (time.time() - i, time.time() - i))
    RC._prune_cache(keep=2, entries=4)
    assert sorted(p.name for p in root.iterdir()) == ["k0", "k1", "k2", "k3"]
    assert [d.name for d in sorted(root.iterdir()) if (d / RC.PAK).exists()] == ["k0", "k1"]
    assert not any((root / f"k{i}" / "out-dead").exists() for i in range(4))


def test_decompiler_loads_next_to_qt():
    """The packaged app has PySide6 loaded in the Ren'Py worker; its import hook looks at every module's source and
    looped on unrpyc's stand-in renpy package, so no game converted (forum report, 2026-12-10)."""
    import subprocess
    import sys
    code = ("import sys, inspect, PySide6.QtCore; sys.path.insert(0, sys.argv[1]); import unrpyc; "
            "from decompiler.renpycompat import renpy; inspect.unwrap(renpy.ast); "
            "assert not hasattr(renpy, '__wrapped__') and renpy.ast.Say is not None; print('ok')")
    r = subprocess.run([sys.executable, "-c", code, str(RC.vendor_dir() / "third_party" / "unrpyc")],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr[-800:]


def test_converter_failure_names_a_log_that_stays(tmp_path, monkeypatch):
    script = tmp_path / "w.py"
    script.write_text("import sys, time\nprint('line one\\nValueError: bad label')\nsys.stdout.flush()\n"
                      "time.sleep(60 if sys.argv[-1] == 'slow' else 0)\nraise SystemExit(1)\n")
    monkeypatch.setattr(RC, "_worker_cmd", lambda: [sys.executable, "-I", str(script)])
    for arg, timeout, text in (("x", 60, "stopped with an error: ValueError: bad label. Details: "), ("slow", 1, "was stopped. Details: ")):
        with pytest.raises(PSPURPError) as e:
            RC._run([arg], tmp_path, timeout, None)
        head, log = str(e.value).split("Details: ")
        assert text in str(e.value) and "line one" in Path(log).read_text()
        assert not list(tmp_path.glob("worker-*.log"))


def test_converter_ships_default_font(monkeypatch):
    """Ren'Py's default font (DejaVu Sans) is vendored next to convert.py: games that ship no font must convert on
    Windows and on distros without /usr/share/fonts/TTF/DejaVuSans.ttf."""
    import importlib.util
    import pathlib
    import sys
    proto = RC.vendor_dir() / "proto"
    assert (proto / "DejaVuSans.ttf").is_file() and (proto / "DejaVuSans-LICENSE.txt").is_file()
    monkeypatch.syspath_prepend(str(proto))
    spec = importlib.util.spec_from_file_location("pspurp_test_convert", proto / "convert.py")
    conv = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "pspurp_test_convert", conv)
    spec.loader.exec_module(conv)
    real_exists = pathlib.Path.exists
    monkeypatch.setattr(pathlib.Path, "exists",
                        lambda self: False if str(self).startswith("/usr/share/fonts") else real_exists(self))
    glyphs, asc, desc = conv.font_glyphs("Ab", b"", 13)
    assert len(glyphs) == 2 and asc > 0


def test_newer_build_on_the_card_is_never_replaced_and_old_builds_get_a_rebuild_hint(tmp_path, lib, card, on,
                                                                                    novel_zip, monkeypatch):
    rec = import_game(novel_zip, lib)
    gdir = lib.game_dir(rec.id)
    hist = RC.pin()["history"]
    assert hist[-1] == RC.converter_version() and RC.build_rank(hist[0]) == 0
    assert RC.build_rank("0123456789ab") == -1
    # the library's copy was converted by an older build of the converter
    info = json.loads((gdir / RC.INFO_FILE).read_text())
    since = RC.pin().get("output_since") or hist[-1]
    older = hist[[h[:12] for h in hist].index(since[:12]) - 1]   # the last build before the current output
    info["convert"]["converter"] = info["check"]["converter"] = older
    (gdir / RC.INFO_FILE).write_text(json.dumps(info))
    lib.file_index(rec.id, refresh=True)
    assert "Rebuild for the PSP" in R.rebuild_hint(rec, gdir)
    eb = make_fake_engine(tmp_path / "fake-launcher" / "EBOOT.PBP")
    monkeypatch.setattr(pspurp, "launcher_eboot", lambda: eb)
    assert not sync.run_sync(sync.plan_sync(lib, card, Layout.PSPURP, [rec.id], [])).failed
    folder = card / "PSP/GAME/PSPURP/games" / pspurp.card_id(rec.id)
    # a newer conversion is put straight onto the card (another tool)
    (folder / "data.pak").write_bytes(b"RPK" + b"newer" * 1000)
    newer = dict(info)
    newer["convert"] = dict(info["convert"], converter=RC.converter_version())
    (folder / RC.INFO_FILE).write_text(json.dumps(newer))
    st = sync.card_status(lib, card, Layout.PSPURP)
    assert st.games[rec.id].state == sync.SyncState.SYNCED and rec.id in st.newer_on_card
    plan = sync.plan_sync(lib, card, Layout.PSPURP, [rec.id], [])
    assert not [a for a in plan.actions if a.game_id == rec.id]
    assert (folder / "data.pak").read_bytes().startswith(b"RPKnewer")
    # the other way round (the card's build is the older one): the library's newer build goes over it
    (folder / RC.INFO_FILE).write_text(json.dumps(dict(info, convert=dict(info["convert"], converter=hist[0]))))
    assert sync.card_status(lib, card, Layout.PSPURP).games[rec.id].state == sync.SyncState.OUTDATED
    # once rebuilt with this app's converter, no hint
    info["convert"]["converter"] = RC.converter_version()
    (gdir / RC.INFO_FILE).write_text(json.dumps(info))
    assert R.rebuild_hint(rec, gdir) == ""


def test_data_pak_replaced_on_the_card_by_a_newer_build_is_not_damage(tmp_path, lib, card, on, novel_zip,
                                                                      monkeypatch):
    """A newer conversion put on the card replaced only data.pak (pspurp.json / pspurp-renpy.json untouched): it is
    not "1 damaged file" to repair with the older library build. A cut file (same old time) still is damage."""
    import os
    import time as _t
    rec = import_game(novel_zip, lib)
    eb = make_fake_engine(tmp_path / "fake-launcher" / "EBOOT.PBP")
    monkeypatch.setattr(pspurp, "launcher_eboot", lambda: eb)
    assert not sync.run_sync(sync.plan_sync(lib, card, Layout.PSPURP, [rec.id], [])).failed
    pak = card / "PSP/GAME/PSPURP/games" / pspurp.card_id(rec.id) / "data.pak"
    old = pak.read_bytes()
    # damage: cut short, its time unchanged
    st = pak.stat()
    pak.write_bytes(old[: len(old) // 2])
    os.utime(pak, (st.st_atime, st.st_mtime))
    gs = sync.card_status(lib, card, Layout.PSPURP).games[rec.id]
    assert gs.state == sync.SyncState.OUTDATED and gs.damaged == 1
    # a newer build written later (bigger, newer time): in sync, never replaced by the library's copy
    pak.write_bytes(old + b"newer build" * 100)
    later = _t.time() + 600
    os.utime(pak, (later, later))
    st = sync.card_status(lib, card, Layout.PSPURP)
    assert st.games[rec.id].state == sync.SyncState.SYNCED and rec.id in st.newer_on_card
    assert not [a for a in sync.plan_sync(lib, card, Layout.PSPURP, [rec.id], []).actions if a.game_id == rec.id]


def test_risky_new_games_are_listed_but_not_pre_ticked(tmp_path, lib, card, on, novel_zip):
    from pspurp.core import pending as P
    from pspurp.core.settings import Settings
    rec = import_game(novel_zip, lib)
    gdir = lib.game_dir(rec.id)
    info = json.loads((gdir / RC.INFO_FILE).read_text())
    info["check"]["verdict"], info["check"]["codes"] = "MOSTLY", ["screen_gameplay"]
    (gdir / RC.INFO_FILE).write_text(json.dumps(info))
    assert R.doubtful(gdir) == "may not work on the PSP"
    (card / "PSP" / "GAME").mkdir(parents=True, exist_ok=True)
    s = Settings()
    s.layout, s.home_menu = Layout.PSPURP, None
    m = P.PendingChanges(lib, s)
    try:
        m.usb_connected(card, "STICK")
        assert m.wait_idle(60)
        it = m.item(f"game:{rec.id}")
        assert it is not None and not it.selected and "may not work" in it.detail
    finally:
        m.close()


def test_asset_cache_dir_and_pruning(tmp_path, monkeypatch):
    import collections
    import os
    import time
    monkeypatch.setattr(RC.shutil, "disk_usage", lambda p: collections.namedtuple("DU", "total used free")(1 << 40, 0, 1 << 40))
    assert RC._env()["RENPY_ASSET_CACHE"] == str(RC.asset_cache_root())
    root = RC.asset_cache_root()
    for i in range(4):
        d = root / "ab" / f"entry{i}"
        d.mkdir(parents=True)
        (d / "tex").write_bytes(b"x" * (600 << 10))
        os.utime(d, (time.time() - 100 + i, time.time() - 100 + i))
    stale = root / "ab" / ".tmp-dead"
    stale.mkdir()
    os.utime(stale, (time.time() - 10 * 3600,) * 2)
    RC._prune_assets(limit_mb=1)
    assert sorted(p.name for p in (root / "ab").iterdir()) == ["entry3"]


def test_asset_cache_limit_follows_free_space(monkeypatch):
    import collections
    root = RC.asset_cache_root()
    d = root / "cd" / "entry"
    d.mkdir(parents=True)
    (d / "out").write_bytes(b"x" * (1 << 20))
    DU = collections.namedtuple("DU", "total used free")
    monkeypatch.setattr(RC.shutil, "disk_usage", lambda p: DU(100 << 30, 0, 50 << 30))
    assert RC.asset_cache_limit() == RC.ASSET_CACHE_MB
    monkeypatch.setattr(RC.shutil, "disk_usage", lambda p: DU(100 << 30, 0, (RC.KEEP_FREE_MB + 200) << 20))
    assert RC.asset_cache_limit() == 201          # the cache's own MB count as reusable
    assert RC._env()["RENPY_ASSET_CACHE_MIN_FREE_MB"] == str(RC.KEEP_FREE_MB)
    monkeypatch.setattr(RC.shutil, "disk_usage", lambda p: DU(100 << 30, 0, 1 << 30))
    assert RC.asset_cache_limit() == 0 and "RENPY_ASSET_CACHE" not in RC._env()
    assert RC.asset_cache_bytes() == 1 << 20 and RC.clear_asset_cache() == 1 << 20 and RC.asset_cache_bytes() == 0


def test_speed_only_pin_does_not_ask_for_rebuilds(monkeypatch):
    hist = RC.pin()["history"]
    old, mid = hist[-3], hist[-2]
    info = lambda c: {"convert": {"converter": c}}         # noqa: E731
    full = {k: v for k, v in RC.pin().items() if k != "output_since"}     # the real pin may itself be speed-only
    monkeypatch.setattr(RC, "pin", lambda: full)
    assert RC.outdated_build(info(old)) and RC.outdated_build(info(mid))
    pin = dict(full, output_since=mid)
    monkeypatch.setattr(RC, "pin", lambda: pin)
    assert RC.outdated_build(info(old)) and not RC.outdated_build(info(mid))
    assert not RC.outdated_build(info(RC.converter_version()))


# ---- builds an older PSPURP converted: too old to start vs only outdated -----------------------------------------
def _fake_pak(folder: Path, fmt: int) -> None:
    """A minimal RPK2 data.pak whose script.bin (listed first) says format ``fmt``."""
    import struct
    folder.mkdir(parents=True, exist_ok=True)
    sb = b"RVN1" + struct.pack("<I", fmt) + b"\0" * 24
    idx_len = 2 + len("script.bin") + 8
    off = (16 + idx_len + 15) & ~15
    head = struct.pack("<4sIII", b"RPK2", 1, idx_len, 2) + struct.pack("<H", 10) + b"script.bin" + \
        struct.pack("<II", off, len(sb))
    (folder / RC.PAK).write_bytes(head + b"\0" * (off - len(head)) + sb)


def _set_pak_format(pak: Path, fmt: int) -> None:
    """Rewrite the script.bin format of a real converted data.pak in place."""
    import struct
    b = bytearray(pak.read_bytes())
    n, idx_len = struct.unpack_from("<II", b, 4)
    ln = struct.unpack_from("<H", b, 16)[0]
    assert bytes(b[18:18 + ln]) == b"script.bin"
    off = struct.unpack_from("<I", b, 18 + ln)[0]
    assert b[off:off + 4] == b"RVN1"
    struct.pack_into("<I", b, off + 4, fmt)
    pak.write_bytes(bytes(b))


def test_build_state_tells_too_old_from_outdated(tmp_path):
    hist = [h[:12] for h in RC.pin()["history"]]
    since = RC.pin()["player_format_since"]
    lo, hi = RC.player_formats()
    assert (lo, hi) == (3, 9) == RC.PLAYER_FORMATS and since in hist      # 9: parts of sounds, sounds named at run time
    owner_game = "82d03e2391f1"                      # the build the owner hit: script.bin format 2
    assert hist.index(owner_game) < hist.index(since)
    out = RC.pin().get("output_since") or RC.converter_version()
    mid = hist[hist.index(out[:12]) - 1]             # a format the player reads, before the current output
    info = lambda c: {"convert": {"converter": c}}    # noqa: E731
    nopak = tmp_path / "nopak"
    nopak.mkdir()
    # without a readable pak: the converter commit decides
    assert RC.build_state(info(owner_game), nopak) == RC.TOO_OLD
    assert RC.build_state(info(hist[0])) == RC.TOO_OLD
    assert RC.build_state(info(since), nopak) == RC.OUTDATED
    assert RC.build_state(info(mid), nopak) == RC.OUTDATED
    assert RC.build_state(info(RC.converter_version()), nopak) == ""
    assert RC.build_state(info("0123456789ab"), nopak) == ""        # unknown: never called old on a guess
    assert RC.build_state({}, nopak) == ""
    # the pak's own script.bin format wins over the commit
    old = tmp_path / "old"
    _fake_pak(old, 2)
    assert RC.script_format(old) == 2
    assert RC.build_state(info(RC.converter_version()), old) == RC.TOO_OLD
    ok = tmp_path / "ok"
    _fake_pak(ok, 6)
    assert RC.script_format(ok) == 6
    assert RC.build_state(info(owner_game), ok) == RC.OUTDATED
    assert RC.build_state(info(RC.converter_version()), ok) == ""
    stereo = tmp_path / "stereo"
    _fake_pak(stereo, 8)
    assert RC.script_format(stereo) == 8 and RC.build_state(info(RC.converter_version()), stereo) == ""
    # a shadow placeholder / junk: unreadable, the commit decides
    junk = tmp_path / "junk"
    junk.mkdir()
    (junk / RC.PAK).write_bytes(b"\0PSPURP-SHADOW\0" + b"\0" * 64)
    assert RC.script_format(junk) == -1 and RC.build_state(info(owner_game), junk) == RC.TOO_OLD
    # a loose script.bin (no pak)
    loose = tmp_path / "loose"
    loose.mkdir()
    (loose / "script.bin").write_bytes(b"RVN1\x02\0\0\0")
    assert RC.script_format(loose) == 2
    # the PSP page's notes
    assert R.build_note(RC.TOO_OLD) == "Needs a rebuild: converted by an older PSPURP, won't start on the PSP"
    assert R.build_note(RC.OUTDATED) == "Converted by an older PSPURP; rebuild to see more of it"
    assert R.build_note("") == ""


def test_rebuild_hint_and_source(tmp_path):
    from types import SimpleNamespace
    from pspurp.core import storage
    gdir = tmp_path / "g"
    _fake_pak(gdir, 2)
    (gdir / RC.INFO_FILE).write_text(json.dumps({"convert": {"converter": "82d03e2391f1"}}))
    download = tmp_path / "Novel.zip"
    download.write_bytes(b"zip")
    rec = SimpleNamespace(source=str(download), itch_url="https://x.itch.io/novel", title="Novel")
    assert R.build_state(gdir) == RC.TOO_OLD
    assert R.rebuild_source(rec) == "file"
    hint = R.rebuild_hint(rec, gdir)
    assert hint.startswith("Rebuild for the PSP") and "won't start" in hint and str(download) in hint
    download.unlink()
    assert R.rebuild_source(rec) == "itch" and "downloads it again from its itch.io page" in R.rebuild_hint(rec, gdir)
    rec.itch_url = ""
    assert R.rebuild_source(rec) == "" and R.NO_SOURCE in R.rebuild_hint(rec, gdir)

    class Lib:
        def get(self, _gid):
            return rec
    with pytest.raises(Exception) as e:
        storage.rebuild(None, Lib(), "x")
    assert "can't rebuild it by itself" in str(e.value) and "press Rebuild and pick the download" in str(e.value)
    rec.itch_url = "https://x.itch.io/novel"
    with pytest.raises(Exception) as e:
        storage.rebuild(None, Lib(), "x")
    assert "Sign in to itch.io" in str(e.value)
    _fake_pak(gdir, 6)
    assert R.build_state(gdir) == RC.OUTDATED and "shows more of it" in R.rebuild_hint(rec, gdir)


def test_rebuild_from_the_download_the_user_picks(tmp_path, lib, on, novel_zip):
    """A novel added from a file: the library knows only the file's name. The picked download goes into the same game
    (id, title, notes, backups stay); another novel's is refused and changes nothing."""
    from pspurp.core import storage
    rec = import_game(novel_zip, lib)
    assert rec.source == novel_zip.name and R.rebuild_source(rec) == ""
    lib.set_title(rec.id, "My title")
    lib.set_notes(rec.id, "mine")
    save = lib.entry_dir(rec.id) / "saves" / "20261201-101010" / "saves" / "1.sav"
    save.parent.mkdir(parents=True)
    save.write_bytes(b"save")
    make_novel(tmp_path / "b" / "Other")
    opt = tmp_path / "b" / "Other" / "game" / "options.rpy"
    opt.write_text(opt.read_text("utf-8").replace("Tiny Novel", "Big Romance"), encoding="utf-8")
    before = lib.file_index(rec.id)
    with pytest.raises(PSPURPError, match="That's “Big Romance”, not “My title”"):
        storage.rebuild(None, lib, rec.id, path=tmp_path / "b" / "Other")
    assert lib.file_index(rec.id) == before and len(lib.games()) == 1
    # a name inside another one is another game as well; a new version of the same is not
    opt.write_text(opt.read_text("utf-8").replace("Big Romance", "Tiny Novel 2"), encoding="utf-8")
    with pytest.raises(PSPURPError, match="That's “Tiny Novel 2”"):
        storage.rebuild(None, lib, rec.id, path=tmp_path / "b" / "Other")
    # the game's name comes from code: then it goes by its folder's
    opt.write_text(opt.read_text("utf-8").replace('_("Tiny Novel 2")', "game_name"), encoding="utf-8")
    with pytest.raises(PSPURPError, match="That's “Other”, not “My title”"):
        storage.rebuild(None, lib, rec.id, path=tmp_path / "b" / "Other")
    assert lib.file_index(rec.id) == before and len(lib.games()) == 1
    # an old build: made again from the picked file
    f = R._info_folder(lib.game_dir(rec.id)) / RC.INFO_FILE
    info = json.loads(f.read_text())
    info["convert"]["converter"] = info["check"]["converter"] = "82d03e2391f1"
    f.write_text(json.dumps(info))
    assert R.build_state(lib.game_dir(rec.id)) == RC.OUTDATED
    assert storage.rebuild(None, lib, rec.id, path=novel_zip) == ""
    now = lib.get(rec.id)
    assert R.build_state(lib.game_dir(rec.id)) == "" and len(lib.games()) == 1
    assert (now.title, now.notes) == ("My title", "mine") and save.read_bytes() == b"save"


def test_an_old_build_the_psp_has_already_isnt_unticked_for_its_title(tmp_path, lib, card, on, novel_zip, monkeypatch):
    """After an update of the app a converted game may differ from the card only in its title or controls: nothing
    old is copied, so it goes along (it stayed in the list for good, "press Rebuild first")."""
    from pspurp.core.pending import PendingChanges
    from pspurp.core.settings import Settings
    rec = import_game(novel_zip, lib)
    f = R._info_folder(lib.game_dir(rec.id)) / RC.INFO_FILE
    info = json.loads(f.read_text())
    info["convert"]["converter"] = info["check"]["converter"] = "82d03e2391f1"
    f.write_text(json.dumps(info))
    lib.file_index(rec.id, refresh=True)
    eb = make_fake_engine(tmp_path / "fake-launcher" / "EBOOT.PBP")
    monkeypatch.setattr(pspurp, "launcher_eboot", lambda: eb)
    assert not sync.run_sync(sync.plan_sync(lib, card, Layout.PSPURP, [rec.id], [])).failed
    lib.set_title(rec.id, "New title")
    s = Settings()
    s.layout, s.home_menu = Layout.PSPURP, None
    m = PendingChanges(lib, s)
    try:
        m.usb_connected(card, "STICK")
        assert m.wait_idle(120)
        it = next(i for i in m.items() if i.game_id == rec.id)
        assert it.selected and it.rebuild == RC.OUTDATED, it
        assert it.detail == ("Update its title, cover or controls. Converted by an older PSPURP; rebuild to see more "
                             "of it."), it.detail
        assert m.sync() and m.wait_idle(120) and not m.last_outcome.failed
        assert not [i for i in m.items() if i.game_id == rec.id]
    finally:
        m.close()


def test_old_builds_are_listed_unticked_with_a_rebuild_note(tmp_path, lib, card, on, novel_zip, monkeypatch):
    """The PSP page: a Ren'Py game an older PSPURP converted is offered unticked with the note and Rebuild; one the
    player refuses can't be ticked, an outdated one can. The copy on the PSP is marked under "On your PSP" too."""
    from pspurp.core.pending import Group, PendingChanges
    from pspurp.core.settings import Settings
    rec = import_game(novel_zip, lib)
    gdir = lib.game_dir(rec.id)
    folder = R._info_folder(gdir)
    info = json.loads((folder / RC.INFO_FILE).read_text())
    info["convert"]["converter"] = info["check"]["converter"] = "82d03e2391f1"
    (folder / RC.INFO_FILE).write_text(json.dumps(info))
    _set_pak_format(folder / RC.PAK, 2)
    lib.file_index(rec.id, refresh=True)
    assert R.build_state(gdir) == RC.TOO_OLD
    eb = make_fake_engine(tmp_path / "fake-launcher" / "EBOOT.PBP")
    monkeypatch.setattr(pspurp, "launcher_eboot", lambda: eb)
    s = Settings()
    s.layout = Layout.PSPURP
    s.home_menu = None
    m = PendingChanges(lib, s)
    try:
        m.usb_connected(card, "STICK")
        assert m.wait_idle(120)
        it = next(i for i in m.items() if i.game_id == rec.id and i.group == Group.NEW)
        assert not it.selected and it.rebuild == RC.TOO_OLD
        assert "Not copied: " in it.detail and "won't start on the PSP" in it.detail and "Rebuild it first" in it.detail
        assert not it.can_toggle
        m.set_selected(it.key, True)                      # not even when asked for (all of a group, an old tick)
        assert m.wait_idle(60) and not m.item(it.key).selected
        # only outdated (a format the player reads): the softer note, unticked until the owner ticks it
        _set_pak_format(folder / RC.PAK, 6)
        lib.file_index(rec.id, refresh=True)
        m.set_selected(it.key, False)
        m.library_changed(rec.id)
        assert m.wait_idle(60)
        new = m.item(it.key)
        assert not new.selected and new.can_toggle and new.rebuild == RC.OUTDATED
        assert "Converted by an older PSPURP; rebuild to see more of it" in new.detail
        for i in m.items():
            if i.can_toggle:
                m.set_selected(i.key, i.key == it.key)
        assert m.sync() and m.wait_idle(120)
        assert not m.last_outcome.failed, m.last_outcome.failed
        # the card's copy is one the player refuses: marked under "On your PSP"
        _set_pak_format(card / "PSP/GAME/PSPURP/games" / pspurp.card_id(rec.id) / RC.PAK, 2)
        m.usb_disconnected()
        m.usb_connected(card, "STICK")
        assert m.wait_idle(120)
        g = next(g for g in m.on_psp if g.game_id == rec.id)
        assert g.rebuild == RC.TOO_OLD and g.note == R.TOO_OLD_NOTE
    finally:
        m.close()


@pytest.mark.parametrize("fmt", [2, 99])
def test_a_build_the_player_refuses_never_replaces_the_one_on_the_card(tmp_path, lib, card, on, novel_zip,
                                                                      monkeypatch, fmt):
    """#754: every way to a sync (planned directly, the two-way proposal, a tick, a plan made before) leaves the
    working copy on the PSP alone while the library holds a build the player refuses; its saves still sync."""
    from pspurp.core import cli, twoway
    rec = import_game(novel_zip, lib)
    eb = make_fake_engine(tmp_path / "fake-launcher" / "EBOOT.PBP")
    monkeypatch.setattr(pspurp, "launcher_eboot", lambda: eb)
    assert not sync.run_sync(sync.plan_sync(lib, card, Layout.PSPURP, [rec.id], [])).failed
    folder = card / "PSP/GAME/PSPURP/games" / pspurp.card_id(rec.id)
    good = (folder / RC.PAK).read_bytes()
    pak = R._info_folder(lib.game_dir(rec.id)) / RC.PAK

    # a plan made while the library's build was fine (another one than the card's), run after it no longer is
    other = 5 if RC.script_format(pak.parent) != 5 else 6
    _set_pak_format(pak, other)
    lib.file_index(rec.id, refresh=True)
    before = twoway.plan_two_way(lib, card, Layout.PSPURP)
    sel = twoway.Selection.proposed(before)
    assert sel.game_on(before.get(rec.id))
    _set_pak_format(pak, fmt)
    lib.file_index(rec.id, refresh=True)
    res = twoway.run_two_way(before, sel, lib=lib)
    assert "won't start" in res.failed[rec.title] and (folder / RC.PAK).read_bytes() == good

    p = sync.plan_sync(lib, card, Layout.PSPURP, [rec.id], [])
    assert not any(a.game_id == rec.id for a in p.actions) and "won't start" in p.left_out[rec.id]

    (folder / "saves").mkdir(exist_ok=True)
    (folder / "saves/save1.bin").write_bytes(b"save")
    p = twoway.plan_two_way(lib, card, Layout.PSPURP)
    it = p.get(rec.id)
    assert it.game_action == twoway.Direction.TO_PSP and "won't start" in it.refused
    sel = twoway.Selection.proposed(p)
    assert not sel.games[it.key] and sel.save_dir(it) == twoway.Direction.TO_PC
    sel.games[it.key] = True
    assert not sel.game_on(it)
    assert not cli.select(p, only=[it], narrow=True).game_on(it)
    res = twoway.run_two_way(p, sel, lib=lib)
    assert not res.failed and (folder / RC.PAK).read_bytes() == good
    assert (lib.entry_dir(rec.id) / "saves").is_dir()            # the save came to this PC all the same

    _set_pak_format(pak, other)                             # built again: it goes
    lib.file_index(rec.id, refresh=True)
    p = twoway.plan_two_way(lib, card, Layout.PSPURP)
    assert not p.get(rec.id).refused and twoway.Selection.proposed(p).game_on(p.get(rec.id))
