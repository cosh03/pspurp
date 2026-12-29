"""Godot (experimental, always on): detection of projects / .pck / exe with an embedded pck / web exports, refusals,
the gdconvert worker boundary (a fake worker speaking the JSON-lines contract), the kept source and reconverts
(converter update, texture budget), gdrt.ini options, GDRE's pinned download, the card layouts, itch picks, and one
real conversion through the pinned converter (tests/fixtures/godot/hello4)."""
import hashlib
import io
import json
import os
import shutil
import struct
import sys
import textwrap
import zipfile
from pathlib import Path

import pytest

from conftest import make_fake_engine
from pspurp.core import (Layout, godot_convert as GC, import_game, importer, itch, psp_snapshot, pspurp, storage, sync,
                         systems)
from pspurp.core.errors import PSPURPError, UnsupportedGameError
from pspurp.core.systems import godot as G

FIXTURE = Path(__file__).parent / "fixtures" / "godot" / "hello4"
PROJECT = textwrap.dedent('''\
    config_version=5

    [application]

    config/name="Tiny \\"Godot\\" Game"
    run/main_scene="res://main.tscn"
    ''')


def make_project(d: Path, text: str = PROJECT) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    (d / "project.godot").write_text(text)
    (d / "main.tscn").write_text('[gd_scene format=3]\n[node name="Main" type="Node2D"]\n')
    (d / ".godot").mkdir(exist_ok=True)
    (d / ".godot" / "cache.bin").write_bytes(b"x" * 100)
    return d


def make_pck(p: Path, files: dict = None) -> Path:
    """A minimal pck header (GDPC + format/version); the fake worker never reads it."""
    p.parent.mkdir(parents=True, exist_ok=True)
    body = b"GDPC" + struct.pack("<IIII", 2, 4, 2, 0) + b"\0" * 64
    p.write_bytes(body)
    return p


def make_exe(p: Path, ext_pck: bool = True) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    pck = b"GDPC" + b"\0" * 200
    data = b"MZ" + b"\0" * 4000 + (pck + struct.pack("<Q", len(pck)) + b"GDPC" if ext_pck else b"")
    p.write_bytes(data)
    return p


FAKE_WORKER = r'''
import json, os, sys
argv = sys.argv[1:]
vendor, src, out = argv[0], argv[1], argv[2]
rest = [a for a in argv[3:] if a != "--json"]
opts = dict(zip(rest[0::2], rest[1::2]))
mode = os.environ.get("FAKE_GODOT", "ok")
os.makedirs(out, exist_ok=True)
def ev(**k):
    print(json.dumps(k), flush=True)
ev(event="progress", stage="detect", pct=0, msg="")
open(os.path.join(os.environ["FAKE_GODOT_LOG"]), "a").write(json.dumps(argv) + "\n")
if mode.startswith("unsupported:") or mode.startswith("needs:"):
    json.dump({"format": 1, "verdict": "fail", "reason": mode, "message": "converter words", "detail": src},
              open(os.path.join(out, "godot.json"), "w"))
    ev(event="error", reason=mode, message="converter words", detail=src)
    sys.exit(2)
if mode == "crash":
    open(os.path.join(out, "gdconvert.log"), "w").write("Traceback: boom\n")
    ev(event="error", reason="crash", message="Couldn't convert", detail="boom", log=os.path.join(out, "gdconvert.log"))
    sys.exit(1)
ev(event="progress", stage="import", pct=50, msg="")
budget = float(opts.get("--budget", 18))
open(os.path.join(out, "psp_assets.pak"), "wb").write(b"LPAK" + b"\0" * 64)
open(os.path.join(out, "music.mp3"), "wb").write(b"ID3" + b"\0" * 32 + os.environ.get("GDPSP_MUSIC_KBPS", "").encode())
open(os.path.join(out, "icon.png"), "wb").write(open(os.environ["FAKE_GODOT_ICON"], "rb").read())
open(os.path.join(out, "report.json"), "w").write("{}")
open(os.path.join(out, "gdconvert.log"), "w").write("ok\n")
info = {"format": 1, "abi": int(os.environ.get("FAKE_GODOT_ABI", "1")), "converter": os.environ.get("GDCONVERT_COMMIT", ""),
        "source": {"path": src, "kind": "pck" if src.endswith(".pck") else "project", "engine": "4.2.0"},
        "options": {"budget_mb": budget, "scale_mode": "auto", "screen_fit": "auto"}, "title": "Converted Title",
        "icon": "icon.png", "godot": 4, "engine": "4.2.0", "verdict": "warn" if mode == "warn" else "ok",
        "missing": ["Tween.parallel", "node:Light2D"] if mode == "warn" else [], "budget_mb": budget,
        "viewport": [320, 180], "controls": {"actions": ["jump", "move left"], "psp_map": {"cross": ["jump"]}},
        "bytecode": True, "card_files": ["psp_assets.pak", "music.mp3"], "card_bytes": 2 * 1024 * 1024, "card_kb": 2048,
        "log": os.path.join(out, "gdconvert.log")}
json.dump(info, open(os.path.join(out, "godot.json"), "w"))
ev(event="progress", stage="pack", pct=100, msg="")
ev(event="done", ok=True, verdict=info["verdict"], title=info["title"], engine="4.2.0", missing=info["missing"],
   card_bytes=info["card_bytes"], godot_json=os.path.join(out, "godot.json"))
'''


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """gdconvert replaced by FAKE_WORKER (same CLI + JSON-lines contract); returns the list of argv it was run with."""
    from PIL import Image
    script = tmp_path / "fakeworker" / "w.py"
    script.parent.mkdir()
    script.write_text(FAKE_WORKER)
    icon = tmp_path / "fakeworker" / "icon.png"
    Image.new("RGB", (64, 64), (200, 40, 40)).save(icon)
    log = tmp_path / "fakeworker" / "calls.jsonl"
    log.write_text("")
    monkeypatch.setenv("FAKE_GODOT_LOG", str(log))
    monkeypatch.setenv("FAKE_GODOT_ICON", str(icon))
    monkeypatch.setattr(GC, "_worker_cmd", lambda: [sys.executable, "-I", str(script)])
    monkeypatch.setattr(GC, "available", lambda: True)
    monkeypatch.setattr(GC, "converter_version", lambda: "bbbbbbbbbbbb")
    monkeypatch.setattr(GC, "pin", lambda: {"commit": "bbbbbbbbbbbb", "history": ["aaaaaaaaaaaa", "bbbbbbbbbbbb"]})
    monkeypatch.setattr(GC, "player_abi", lambda: 1)

    def calls():
        return [json.loads(x) for x in log.read_text().splitlines() if x.strip()]
    return calls


# ---------------------------------------------------------------------------------------------- detection
def test_detect_project_pck_exe_web_and_names(tmp_path):
    p = make_project(tmp_path / "proj" / "inner" / "Game")
    det = G.GODOT.detect(tmp_path / "proj")
    assert det.system == "godot" and det.extra == {"kind": "project", "input": "."} and det.root == p
    assert det.title == 'Tiny "Godot" Game' and not det.title_auto

    d = tmp_path / "pck"
    make_pck(d / "My_Game.pck")
    det = G.GODOT.detect(d)
    assert det.extra == {"kind": "pck", "input": "My_Game.pck"} and det.title == "My Game" and det.title_auto
    (d / "fake.pck").write_bytes(b"nope")                 # a .pck without the magic is ignored
    assert G.GODOT.detect(d).extra["input"] == "My_Game.pck"

    w = tmp_path / "web"
    make_pck(w / "game" / "index.pck")
    (w / "game" / "index.html").write_text("<script src=index.js></script>")
    det = G.GODOT.detect(w)
    assert det.extra == {"kind": "web", "input": "game/index.pck"} and det.title == "Game"
    assert any("browser" in n for n in det.notes)

    e = tmp_path / "exe"
    make_exe(e / "Cool Game.exe")
    make_exe(e / "crashpad.exe", ext_pck=False)
    det = G.GODOT.detect(e)
    assert det.extra == {"kind": "exe", "input": "Cool Game.exe"} and det.title == "Cool Game"
    assert G.has_embedded_pck(e / "Cool Game.exe") and not G.has_embedded_pck(e / "crashpad.exe")
    # packs the game loads at runtime in a subfolder: the executable with the main pack is the game
    make_pck(e / "pack" / "_ch000.pck")
    make_pck(e / "pack" / "translation_fr.pck")
    assert G.GODOT.detect(e).extra == {"kind": "exe", "input": "Cool Game.exe"}
    make_pck(e / "Cool Game.pck")                          # a separate pck beside it wins (same depth)
    assert G.GODOT.detect(e).extra == {"kind": "pck", "input": "Cool Game.pck"}

    assert G.GODOT.detect(tmp_path / "proj" / "inner" / "Game" / ".godot") is None
    assert systems.detect_from_names(["x/project.godot"]) == "godot"
    assert systems.detect_from_names(["Game/Game.pck", "Game/Game.exe"]) == "godot"
    assert systems.detect(e).system == "godot"


def test_godot2_project_is_refused(tmp_path):
    d = tmp_path / "old"
    d.mkdir()
    (d / "engine.cfg").write_text('[application]\nname="Old"\nmain_scene="res://a.scn"\n')
    with pytest.raises(UnsupportedGameError) as e:
        systems.detect(d)
    assert str(e.value) == GC.MESSAGES["unsupported:godot2"] and e.value.engine == "Godot"


def test_single_file_exe_and_project_file_are_games(tmp_path):
    from pspurp.core import importer
    exe = make_exe(tmp_path / "dl" / "Game.x86_64")
    root = importer._single_file(exe, tmp_path / "work")
    assert root is not None and (root / "Game.x86_64").is_file()
    proj = make_project(tmp_path / "p")
    assert importer._single_file(proj / "project.godot", tmp_path / "work2") == proj


# ------------------------------------------------------------------------------------------- import + convert
def test_import_keeps_the_source_and_installs_only_card_files(tmp_path, lib, fake):
    src = make_project(tmp_path / "Tiny")
    rec = import_game(src, lib)
    assert (rec.system, rec.title, rec.rom, rec.kind) == ("godot", 'Tiny "Godot" Game', "psp_assets.pak", "Godot")
    gdir = lib.game_dir(rec.id)
    assert {p.name for p in gdir.iterdir()} == {"psp_assets.pak", "music.mp3", "godot.json", "icon.png"}
    info = GC.read_info(gdir)
    assert "path" not in info["source"] and "log" not in info               # no paths of this PC on the card
    kept = GC.source_dir(gdir)
    assert (kept / "project.godot").is_file() and not (kept / ".godot").exists()
    assert GC.kept_source(gdir) == kept
    assert {p.name for p in GC.pc_dir(gdir).iterdir()} == {"report.json", "gdconvert.log", "source.json"}
    assert not list(gdir.parent.glob("convert-*"))
    assert rec.experimental and G.GODOT.title_screen(gdir).name == "icon.png"
    codes = [i.code for i in rec.compat.issues]
    assert codes[0] == "godot_experimental" and "godot_info" in codes
    assert any("Godot 4.2.0" in n and "2.0 MB" in n for n in rec.import_notes)
    args = fake()[0]
    assert args[1] == str(kept) and "--json" in args and "--work" in args and "--gdre" not in args
    assert G.GODOT.build_state(gdir) == ""


def test_warn_verdict_is_flagged_might_not_work(tmp_path, lib, fake, monkeypatch):
    monkeypatch.setenv("FAKE_GODOT", "warn")
    rec = import_game(make_project(tmp_path / "W"), lib)
    assert any(n.startswith("Might not work: Not in the PSP player yet: Tween.parallel, Light2D") for n in rec.import_notes)
    issue = next(i for i in rec.compat.issues if i.code == "godot_might_not_work")
    assert issue.severity.value == "warning" and issue.files == ["Tween.parallel", "node:Light2D"]


@pytest.mark.parametrize("reason", ["unsupported:csharp", "unsupported:gdextension", "unsupported:3d",
                                    "unsupported:godot2", "unsupported:encrypted"])
def test_refusals_are_one_plain_sentence_and_leave_nothing(tmp_path, lib, fake, monkeypatch, reason):
    monkeypatch.setenv("FAKE_GODOT", reason)
    monkeypatch.delenv(GC.CSLUA_ENV, raising=False)
    with pytest.raises(UnsupportedGameError) as e:
        import_game(make_project(tmp_path / "R"), lib)
    # no C# tools on this PC: a C# game reads as "needs the C# tools", not "can't run"
    want = "needs:cslua" if reason == "unsupported:csharp" else reason
    assert str(e.value) == GC.MESSAGES[want] and e.value.reason == reason
    assert lib.games() == [] and not list((lib.root / "games").glob("*"))


def fake_cslua(root: Path, version: str = "11.0.0-rc.3") -> Path:
    """a cs2lua toolchain in the $CSLUA_HOME layout (empty files; what setup_cslua copies + some it leaves)"""
    files = ["dotnet/dotnet", "dotnet/LICENSE.txt", "dotnet/host/fxr/11.0.0/libhostfxr.so",
             f"dotnet/shared/Microsoft.NETCore.App/{version}/System.Runtime.dll",
             "dotnet/shared/Microsoft.NETCore.App/8.0.1/System.Runtime.dll", "dotnet/sdk/11.0.100/big.dll",
             "dotnet/packs/x/y.dll", "refs/3.5/GodotSharp.dll", "CSharp.lua/CoreSystem.Lua/All.lua",
             "/".join(GC.CSLUA_LAUNCHER), "/".join(GC.CSLUA_LAUNCHER[:-1]) + "/CSharp.lua.Launcher.pdb",
             "/".join(GC.CSLUA_LAUNCHER[:-1]) + "/Microsoft.CodeAnalysis.dll"]
    for f in files:
        (root / f).parent.mkdir(parents=True, exist_ok=True)
        (root / f).write_bytes(b"x")
    (root.joinpath(*GC.CSLUA_LAUNCHER[:-1]) / "CSharp.lua.Launcher.runtimeconfig.json").write_text(json.dumps(
        {"runtimeOptions": {"framework": {"name": "Microsoft.NETCore.App", "version": version}}}))
    return root


def test_csharp_tools_are_found_passed_to_the_worker_and_change_the_refusal(tmp_path, app_home, fake, monkeypatch):
    monkeypatch.delenv(GC.CSLUA_ENV, raising=False)
    assert GC.cslua_home() is None
    # never cs2lua's developer default: CSLUA_HOME always names the app's own folder
    assert GC._env()["CSLUA_HOME"] == str(GC.cslua_dir()) and GC.cslua_dir() == Path(app_home) / "tools" / "cslua"
    (GC.cslua_dir() / "dotnet").mkdir(parents=True)
    (GC.cslua_dir() / "dotnet" / "dotnet").write_bytes(b"x")
    assert GC.cslua_home() is None                                   # half a toolchain is none
    fake_cslua(GC.cslua_dir())
    assert GC.cslua_home() == GC.cslua_dir() and GC._env()["CSLUA_HOME"] == str(GC.cslua_dir())
    assert str(GC.refusal("unsupported:csharp")) == GC.MESSAGES["unsupported:csharp"]    # Godot 4 .NET then
    other = fake_cslua(tmp_path / "own")
    monkeypatch.setenv(GC.CSLUA_ENV, str(other))
    assert GC.cslua_home() == other and GC._env()["CSLUA_HOME"] == str(other)
    monkeypatch.setenv(GC.CSLUA_ENV, str(tmp_path / "nothing"))
    assert GC.cslua_home() is None and GC._env()["CSLUA_HOME"] == str(GC.cslua_dir())
    e = GC.refusal("unsupported:csharp")
    assert str(e) == GC.MESSAGES["needs:cslua"] and e.reason == "unsupported:csharp"


def test_setup_cslua_copies_only_what_a_conversion_runs(tmp_path):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "packaging"))
    try:
        import setup_cslua
    finally:
        sys.path.pop(0)
    src = fake_cslua(tmp_path / "full")
    assert setup_cslua.main(["--from", str(src), "--to", str(tmp_path / "min")]) == 0
    got = sorted(p.relative_to(tmp_path / "min").as_posix() for p in (tmp_path / "min").rglob("*") if p.is_file())
    launcher = "/".join(GC.CSLUA_LAUNCHER[:-1])
    assert got == sorted([f"{launcher}/CSharp.lua.Launcher.dll", f"{launcher}/CSharp.lua.Launcher.runtimeconfig.json",
                          f"{launcher}/Microsoft.CodeAnalysis.dll", "dotnet/LICENSE.txt", "dotnet/dotnet",
                          "dotnet/host/fxr/11.0.0/libhostfxr.so",
                          "dotnet/shared/Microsoft.NETCore.App/11.0.0-rc.3/System.Runtime.dll", "refs/3.5/GodotSharp.dll"])
    with pytest.raises(SystemExit, match="exists"):
        setup_cslua.main(["--from", str(src), "--to", str(tmp_path / "min")])
    assert setup_cslua.main(["--from", str(src), "--to", str(tmp_path / "min"), "--force"]) == 0
    with pytest.raises(SystemExit, match="runtimeconfig|missing|No such"):
        setup_cslua.main(["--from", str(tmp_path / "min" / "refs"), "--to", str(tmp_path / "x")])
    assert not (tmp_path / "x").exists()


def test_pin_history_keeps_earlier_side_branch_pins_below_the_new_one():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "packaging"))
    try:
        import sync_godot_converter as S
    finally:
        sys.path.pop(0)
    old = {"commit": "894a193b8f01aaaa", "history": ["a", "b", "d48facf", "894a193b8f01"]}
    assert S.merged_history(old, ["a", "b", "d48facf", "e", "f"]) == ["894a193b8f01", "a", "b", "d48facf", "e", "f"]
    assert S.merged_history({}, ["a", "b"]) == ["a", "b"]
    assert S.merged_history({"commit": "b", "history": ["a", "b"]}, ["a", "b", "c"]) == ["a", "b", "c"]
    # the shipped pin: the previous side-branch pin (894a193, d48facf + psp_map fix) ranks below the current one
    hist = GC.pin()["history"]
    assert "894a193b8f01" in hist and hist.index("894a193b8f01") < GC.build_rank(GC.converter_version())


def test_vendored_converter_has_the_csharp_runtime_files():
    vd = GC.vendor_dir()
    assert (vd / "transpiler" / "cs2lua" / "driver.py").is_file() and (vd / "third_party" / "cslua" / "LICENSE").is_file()
    assert (vd / "third_party" / "cslua" / "CoreSystem.Lua" / "All.lua").is_file()
    assert (vd / "third_party" / "cslua" / "gscore").is_dir() and not (vd / "third_party" / "cslua" / "patches").exists()


def test_converter_crash_names_its_log(tmp_path, lib, fake, monkeypatch):
    """an import that fails removes its work folder: the log named in the message is a copy that stays"""
    monkeypatch.setenv("FAKE_GODOT", "crash")
    with pytest.raises(GC.ConvertFailed) as e:
        import_game(make_project(tmp_path / "C"), lib)
    log = Path(e.value.log)
    assert log.parent == GC.paths.app_data_dir() / "convert-logs" and log.read_text() == "Traceback: boom\n"
    assert str(e.value) == f"Couldn't convert this Godot game: the converter stopped with an error. Details: {log}"
    assert not list(Path(lib.root).rglob("convert-*"))


def test_converter_without_a_log_keeps_its_output(tmp_path, monkeypatch):
    script = tmp_path / "w.py"
    script.write_text("print('no module named x')\nraise SystemExit(1)\n")
    with pytest.raises(GC.ConvertFailed) as e:
        GC.convert(tmp_path, tmp_path / "out", tmp_path / "work", cmd=[sys.executable, "-I", str(script)])
    assert "no module named x" in Path(e.value.log).read_text()


def test_a_stopped_conversion_keeps_its_log(tmp_path, monkeypatch):
    def slow(*a, **k):
        (tmp_path / "out" / "gdconvert.log").write_text("half way\n")
        raise GC.ConvertFailed("The Godot converter took too long and was stopped.")
    monkeypatch.setattr(GC, "run_worker", slow)
    with pytest.raises(GC.ConvertFailed) as e:
        GC.convert(tmp_path, tmp_path / "out", tmp_path / "work", cmd=["x"])
    assert Path(e.value.log).read_text() == "half way\n" and str(e.value).startswith("The Godot converter took too long")


@pytest.mark.parametrize("detail,why", [("RuntimeError: GDRE recovered no project.godot (exit 0)", "its files couldn't be unpacked"),
                                        ("OSError: [Errno 28] No space left on device", "the disk is full"),
                                        ("RuntimeError: gdlua bytecode step failed (exit 1)", "its scripts couldn't be compiled"),
                                        ("KeyError: 'x'", "the converter stopped with an error"), ("", "the converter stopped with an error")])
def test_reason_of_a_failed_conversion(detail, why):
    assert GC._why(detail) == why


def test_kept_logs_are_the_newest_few(tmp_path):
    from pspurp.core import workdirs as W
    src = tmp_path / "a.log"
    src.write_bytes(b"x" * W.LOG_MAX + b"the end")
    other = W.keep_log("renpy", src)
    got = []
    for i in range(W.LOGS_KEPT + 2):
        got.append(Path(W.keep_log("godot", src)))
        os.utime(got[-1], (1000 + i, 1000 + i))
    assert [p.exists() for p in got] == [False, False] + [True] * W.LOGS_KEPT and Path(other).exists()
    assert got[-1].stat().st_size == W.LOG_MAX and got[-1].read_bytes().endswith(b"the end")
    assert W.keep_log("godot", tmp_path / "none.log") == "" and W.log_note("") == ""


def test_output_since_keeps_older_builds_current(tmp_path, lib, fake, monkeypatch):
    """A new pin that says so (PIN.json output_since) doesn't make the next sync convert the whole library again."""
    rec = import_game(make_project(tmp_path / "Old"), lib)
    gdir = lib.game_dir(rec.id)
    info = GC.read_info(gdir)
    pin = {"commit": "bbbbbbbbbbbb", "history": ["111111111111", "aaaaaaaaaaaa", "a2a2a2a2a2a2", "bbbbbbbbbbbb"]}

    def state(conv, since, **more):
        monkeypatch.setattr(GC, "pin", lambda: dict(pin, **({"output_since": since} if since else {})))
        (gdir / GC.INFO_FILE).write_text(json.dumps(dict(info, converter=conv, **more)))
        assert bool(G.GODOT.card_copies_due(gdir)) == bool(GC.build_state(gdir))
        return GC.build_state(gdir)
    assert state("aaaaaaaaaaaa", "") == GC.OUTDATED                             # no word on it: only the pinned one is current
    assert state("aaaaaaaaaaaa", "aaaaaaaaaaaa") == state("a2a2a2a2a2a2", "aaaaaaaaaaaa") == state("bbbbbbbbbbbb", "aaaaaaaaaaaa") == ""
    assert state("111111111111", "aaaaaaaaaaaa") == GC.OUTDATED
    assert state("aaaaaaaaaaaa", "feedfeedfeed") == GC.OUTDATED                 # a commit this app doesn't know: ignored
    assert state("feedfeedfeed", "aaaaaaaaaaaa") == ""                          # an unknown build is never called older
    assert state("aaaaaaaaaaaa", "aaaaaaaaaaaa", abi=9) == GC.TOO_OLD           # another ABI always counts
    GC.write_options(gdir, {"budget_mb": 12})
    assert state("aaaaaaaaaaaa", "aaaaaaaaaaaa") == GC.OUTDATED                 # so does another texture budget


def test_exports_get_gdre_first(tmp_path, lib, fake, monkeypatch):
    got = []
    monkeypatch.setattr(GC, "ensure_gdre", lambda progress=None, cancel=None: got.append(1) or tmp_path / "gdre")
    d = tmp_path / "exp"
    make_pck(d / "Game.pck")
    rec = import_game(d, lib)
    assert got == [1] and rec.system == "godot"
    args = fake()[0]
    assert args[args.index("--gdre") + 1] == str(tmp_path / "gdre")
    assert json.loads((GC.pc_dir(lib.game_dir(rec.id)) / "source.json").read_text()) == {"input": "Game.pck", "kind": "pck"}


# --------------------------------------------------------------------------------------- options + reconverts
def test_options_write_gdrt_ini_and_budget_needs_a_reconvert(tmp_path, lib, fake):
    rec = import_game(make_project(tmp_path / "O"), lib)
    gdir = lib.game_dir(rec.id)
    assert GC.read_options(gdir) == {"budget_mb": 0, "music_kbps": 96, "scale_mode": "", "screen_fit": "", "filter": ""}
    assert GC.write_options(gdir, {"scale_mode": "pixel", "filter": "nearest"}) == (True, False)
    ini = (gdir / "gdrt.ini").read_text()
    assert "scale_mode=pixel" in ini and "filter=nearest" in ini and "screen_fit" not in ini
    assert GC.read_options(gdir)["scale_mode"] == "pixel"
    assert GC.write_options(gdir, {"scale_mode": "pixel", "filter": "nearest"}) == (False, False)
    assert GC.built_budget(GC.read_info(gdir)) == GC.DEFAULT_BUDGET == 15        # always passed, never gdconvert's 18
    assert fake()[-1][fake()[-1].index("--budget") + 1] == "15"
    assert GC.write_options(gdir, {"budget_mb": 15}) == (False, False)          # the build's own budget: nothing to do
    assert GC.write_options(gdir, {"budget_mb": 12}) == (False, True)
    assert G.GODOT.build_state(gdir) == GC.OUTDATED
    with pytest.raises(ValueError):
        GC.write_options(gdir, {"budget_mb": 6})                                # an old-units choice is no choice now
    assert GC.write_options(gdir, {"scale_mode": "", "filter": ""}) == (True, True)
    assert not (gdir / "gdrt.ini").exists()

    # the next sync's card-copy step converts it again from the kept source, keeping the user's files
    (gdir / "save").mkdir()
    (gdir / "save" / "slot.cfg").write_text("x")
    (gdir / "controls.cfg").write_text("cross=act:jump\n")
    G.GODOT.prepare_card_copies(gdir)
    assert not (GC.pc_dir(gdir) / "reconvert-failed.json").exists(), (GC.pc_dir(gdir) / "reconvert-failed.json").read_text()
    assert G.GODOT.build_state(gdir) == "" and GC.built_budget(GC.read_info(gdir)) == 12
    assert (gdir / "save" / "slot.cfg").is_file() and (gdir / "controls.cfg").is_file()
    assert fake()[-1][fake()[-1].index("--budget") + 1] == "12"


def test_a_build_at_an_older_default_moves_to_the_default_unless_picked(tmp_path, lib, fake):
    """18 MB ran out of memory on a real Slim: builds made at 18 without a pick reconvert at 15; a hand pick stays."""
    rec = import_game(make_project(tmp_path / "D"), lib)
    gdir = lib.game_dir(rec.id)
    info = GC.read_info(gdir)
    info["budget_mb"] = info["options"]["budget_mb"] = 18.0                # converted by an app with the 18 default
    (gdir / GC.INFO_FILE).write_text(json.dumps(info))
    assert GC.wanted_budget(gdir) == 15 and GC.budget_pending(gdir) and G.GODOT.build_state(gdir) == GC.OUTDATED
    GC.write_options(gdir, {"budget_mb": 18})                               # picked by hand: kept, nothing to redo
    assert GC.wanted_budget(gdir) == 18 and not GC.budget_pending(gdir) and G.GODOT.build_state(gdir) == ""
    G.GODOT.prepare_card_copies(gdir)
    assert GC.built_budget(GC.read_info(gdir)) == 18 and len(fake()) == 1
    assert G.GODOT.card_copies_due(gdir) is None
    (GC.pc_dir(gdir) / GC.OPTIONS_FILE).unlink()
    assert G.GODOT.card_copies_due(gdir)
    G.GODOT.prepare_card_copies(gdir)                                       # the next sync converts it at 15
    assert G.GODOT.card_copies_due(gdir) is None
    assert fake()[-1][fake()[-1].index("--budget") + 1] == "15"
    assert GC.built_budget(GC.read_info(gdir)) == 15 and G.GODOT.build_state(gdir) == ""
    info = GC.read_info(gdir)
    info["budget_mb"] = info["options"]["budget_mb"] = 0                    # unknown budget: left alone
    (gdir / GC.INFO_FILE).write_text(json.dumps(info))
    assert not GC.budget_pending(gdir)


def test_every_later_conversion_keeps_the_options_of_the_first(tmp_path, lib, fake, monkeypatch):
    """Music at a lower rate (a game whose music fills the card), budget, scaling: a newer converter, "Convert again" and
    new files brought in by hand take them again; they are not back at the defaults."""
    monkeypatch.setenv(GC.MUSIC_ENV, "128")                  # something the shell says: not this game's
    rec = import_game(make_project(tmp_path / "S"), lib)
    g = lib.game_dir(rec.id)
    rate = lambda: (g / "music.mp3").read_bytes()[35:]       # noqa: E731
    assert GC.read_options(g)["music_kbps"] == 96 and not GC.build_state(g)
    assert GC.write_options(g, {"music_kbps": 32, "budget_mb": 18, "scale_mode": "pixel"}) == (True, True)
    assert G.GODOT.card_copies_due(g)
    G.GODOT.prepare_card_copies(g)

    def kept(n):
        assert len(fake()) == n and rate() == b"32" and not G.GODOT.card_copies_due(g)
        a, o = fake()[-1], GC.read_options(g)
        assert (o["music_kbps"], o["budget_mb"], o["scale_mode"]) == (32, 18, "pixel")
        assert GC.read_info(g)["options"]["music_kbps"] == 32
        assert a[a.index("--budget") + 1] == "18"
    kept(2)
    monkeypatch.setattr(GC, "converter_version", lambda: "cccccccccccc")                      # a newer converter
    monkeypatch.setattr(GC, "pin", lambda: {"commit": "cccccccccccc", "history": ["bbbbbbbbbbbb", "cccccccccccc"]})
    G.GODOT.prepare_card_copies(g)
    kept(3)
    lib.refresh(rec.id)
    storage.rebuild(None, lib, rec.id)                                                         # "Convert again"
    kept(4)
    GC.write_options(g, {"filter": "nearest"})                                                 # another option
    kept(4)
    storage.restore_from_path(lib, rec.id, tmp_path / "S", accept_different=True)              # new files: first at 96
    assert rate() == b"" and G.GODOT.card_copies_due(g)
    G.GODOT.prepare_card_copies(g)
    kept(6)
    (GC.pc_dir(g) / GC.OPTIONS_FILE).unlink()                # a build that came without the pick: its own rate counts
    assert GC.read_options(g)["music_kbps"] == 32
    assert GC.write_options(g, {"music_kbps": 96}) == (False, True) and GC.read_options(g)["music_kbps"] == 96     # back to the default
    GC.write_options(g, {"budget_mb": 12})
    assert GC.read_options(g)["music_kbps"] == 96
    with pytest.raises(ValueError):
        GC.write_options(g, {"music_kbps": 33})


@pytest.mark.parametrize("rate", [32, 96])
def test_a_folder_converted_before_stays_as_it_came(tmp_path, lib, fake, rate):
    """"Locate files" with a converted folder (no source) for a game with nothing picked: the old build's music rate is no
    pick, so the new files aren't converted over from the old source and their gdrt.ini stays."""
    rec = import_game(make_project(tmp_path / "S"), lib)
    g, p = lib.game_dir(rec.id), tmp_path / "pkg"
    shutil.copytree(g, p)
    info = GC.read_info(p)
    info["options"]["music_kbps"] = rate
    (p / GC.INFO_FILE).write_text(json.dumps(info))
    (p / "psp_assets.pak").write_bytes(b"LPAK" + b"\0" * 60 + b"NEWBUILD")
    (p / "gdrt.ini").write_text("scale_mode=pixel\n")
    storage.restore_from_path(lib, rec.id, p, accept_different=True)
    assert not G.GODOT.card_copies_due(g)
    G.GODOT.prepare_card_copies(g)
    assert len(fake()) == 1 and b"NEWBUILD" in (g / "psp_assets.pak").read_bytes()
    assert (g / "gdrt.ini").read_text() == "scale_mode=pixel\n" and GC.read_options(g)["music_kbps"] == rate


def test_old_unit_budgets_map_to_the_psp_ram_choices(tmp_path, lib, fake, monkeypatch):
    """Before godot-psp 1ae2e8d the converter counted 2 B/texel (6/8/12/16, default 12): an old pick or build maps to
    the choice with the same place in today's list (12/15/18/24 MB of PSP texture RAM)."""
    rec = import_game(make_project(tmp_path / "U"), lib)
    gdir = lib.game_dir(rec.id)
    opts = GC.pc_dir(gdir) / GC.OPTIONS_FILE
    for old, new in ((6, 12), (8, 15), (12, 18), (16, 24), (7, 0), (24, 0)):
        opts.write_text(json.dumps({"budget_mb": old}))                 # no "units": an older app's pick
        assert GC.read_options(gdir)["budget_mb"] == new, old
    GC.write_options(gdir, {"budget_mb": 15})
    assert json.loads(opts.read_text()) == {"budget_mb": 15, "units": "psp"} and GC.read_options(gdir)["budget_mb"] == 15
    opts.write_text(json.dumps({"budget_mb": 12}))                      # old 12 = a pick of today's 18: kept
    assert GC.read_options(gdir)["budget_mb"] == 18 and GC.budget_pending(gdir)
    assert G.GODOT.build_state(gdir) == GC.OUTDATED

    hist = ["aaaaaaaaaaaa", GC.TEX_UNITS_COMMIT, "bbbbbbbbbbbb"]
    monkeypatch.setattr(GC, "pin", lambda: {"commit": "bbbbbbbbbbbb", "history": hist})
    assert GC.built_budget({"converter": "aaaaaaaaaaaa", "budget_mb": 8}) == 15         # older converter: old units
    assert GC.built_budget({"converter": "aaaaaaaaaaaa", "options": {"budget_mb": 12.0}}) == 18
    assert GC.built_budget({"converter": GC.TEX_UNITS_COMMIT, "budget_mb": 12.0}) == 12  # from 1ae2e8d on: as is
    assert GC.built_budget({"converter": "bbbbbbbbbbbb", "budget_mb": 18.0}) == 18
    assert GC.built_budget({"converter": "cccccccccccc", "budget_mb": 8}) == 8           # unknown build: as is
    assert GC.built_budget({"budget_mb": "x"}) == 0


def test_older_converter_and_other_abi(tmp_path, lib, fake, monkeypatch):
    rec = import_game(make_project(tmp_path / "A"), lib)
    gdir = lib.game_dir(rec.id)
    info = GC.read_info(gdir)
    info["converter"] = "aaaaaaaaaaaa"
    (gdir / GC.INFO_FILE).write_text(json.dumps(info))
    assert G.GODOT.build_state(gdir) == GC.OUTDATED
    assert "converts it again from the game's files kept on this PC" in systems.base.rebuild_hint(rec, gdir)
    info["abi"] = 0 + 7
    (gdir / GC.INFO_FILE).write_text(json.dumps(info))
    assert G.GODOT.build_state(gdir) == GC.TOO_OLD

    # a failed reconvert is remembered (not retried at every plan) and blocks a game the PSP would refuse
    monkeypatch.setenv("FAKE_GODOT", "crash")
    assert "convert again" in G.GODOT.card_copies_due(gdir)                # what a dry run lists, nothing run
    n = len(fake())
    G.GODOT.prepare_card_copies(gdir)
    assert len(fake()) == n + 1
    n = len(fake())
    G.GODOT.prepare_card_copies(gdir)
    assert len(fake()) == n
    assert G.GODOT.card_copies_due(gdir) is None                            # failed for this converter: not due
    assert "couldn't be converted again" in G.GODOT.card_copy_problem(gdir)

    # Rebuild (game page / queue) converts it again from the kept source, in place
    monkeypatch.setenv("FAKE_GODOT", "ok")
    assert systems.base.rebuild_source(rec, gdir) == "kept"
    assert storage.rebuild(None, lib, rec.id) == ""
    assert G.GODOT.build_state(gdir) == "" and G.GODOT.card_copy_problem(gdir) is None

    shutil.rmtree(GC.source_dir(gdir))
    assert systems.base.rebuild_source(rec, gdir) == "" and GC.kept_source(gdir) is None


# ---------------------------------------------------------------------------------------------- card layouts
def test_sync_launcher_and_per_game_layouts(tmp_path, lib, card, fake, monkeypatch):
    rec = import_game(make_project(tmp_path / "S"), lib)
    gdir = lib.game_dir(rec.id)
    GC.write_options(gdir, {"screen_fit": "integer"})
    lib.refresh(rec.id)
    eb = make_fake_engine(tmp_path / "fake-launcher" / "EBOOT.PBP")
    monkeypatch.setattr(pspurp, "launcher_eboot", lambda: eb)
    res = sync.run_sync(sync.plan_sync(lib, card, Layout.PSPURP, [rec.id], []))
    assert not res.failed, res.failed
    base = card / "PSP" / "GAME" / "PSPURP"
    for n in ("EBOOT.PBP", "rt.pak"):
        assert (base / "players" / "godot" / n).read_bytes() == systems.base.bundled_runtime("godot", n).read_bytes()
    entry = next(e for e in json.loads((base / "library" / "index.json").read_text())["games"] if e["system"] == "godot")
    gid = entry["id"]
    eboot = "ms0:/PSP/GAME/PSPURP/players/godot/EBOOT.PBP"
    assert entry["launch"] == {"eboot": eboot, "argv0": eboot, "args": [f"ms0:/PSP/GAME/PSPURP/games/{gid}"]}
    assert entry["saves_hint"].endswith(f"games/{gid}/save")
    g = base / "games" / gid
    assert {"psp_assets.pak", "music.mp3", "gdrt.ini", "godot.json", "pspurp.json"} <= {p.name for p in g.iterdir()}
    assert "screen_fit=integer" in (g / "gdrt.ini").read_text() and (g / "save").is_dir()
    assert not (g / "source").exists() and not (g / "rt.pak").exists()
    info = G.GODOT.detect_card_folder(g)
    assert info is not None and info.title == "Converted Title" and info.rom == "psp_assets.pak"
    (g / "save" / "a.save").write_bytes(b"s")
    (g / "log").mkdir()
    (g / "log" / "log.txt").write_text("x")
    assert [s.label for s in G.GODOT.save_files(g, card)] == ["save/a.save"]
    assert G.GODOT.is_user_file("save/a.save") and G.GODOT.is_user_file("log/log.txt")
    assert not G.GODOT.is_user_file("psp_assets.pak") and G.GODOT.is_card_extra("rt.pak")

    res = sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [rec.id], []))
    assert not res.failed, res.failed
    folder = card / "PSP" / "GAME" / lib.get(rec.id).folder
    assert (folder / "EBOOT.PBP").is_file() and (folder / "psp_assets.pak").is_file()
    assert (folder / "rt.pak").read_bytes() == systems.base.bundled_runtime("godot", "rt.pak").read_bytes()


def test_player_files_and_lists():
    assert pspurp.PLAYERS["godot"] == "godot" and "godot" in pspurp.INDEX_SYSTEMS
    assert set(pspurp.player_sources("godot", Path("x"))) == {"EBOOT.PBP", "rt.pak"}
    meta = json.loads(systems.base.bundled_runtime("runtimes.json").read_text())
    assert meta["godot"]["abi"] == GC.converter_abi() == GC.pin()["abi"]
    assert set(meta["godot"]["files"]) == {"EBOOT.PBP", "rt.pak"}
    assert GC.available() and GC.converter_version() == GC.pin()["commit"][:12]
    assert GC.build_rank(GC.converter_version()) == len(GC.pin()["history"]) - 1
    assert systems.get("godot").label == "Godot (experimental)" and systems.by_manifest_kind("godot").id == "godot"


# ------------------------------------------------------------------------------------------------------ GDRE
def test_gdre_is_downloaded_once_checked_and_unpacked(tmp_path, monkeypatch, app_home):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        i = zipfile.ZipInfo("gdre_tools.x86_64")
        i.external_attr = 0o755 << 16
        z.writestr(i, b"#!/bin/sh\necho gdre\n")
        z.writestr("gdre_tools.pck", b"GDPC")
        z.writestr("../evil.txt", b"x")
    data = buf.getvalue()
    sha = hashlib.sha256(data).hexdigest()
    monkeypatch.setattr(GC, "_platform", lambda: "linux")
    monkeypatch.delenv(GC.GDRE_ENV, raising=False)
    monkeypatch.setitem(GC.GDRE_ASSETS, "linux", ("linux.zip", sha, len(data)))
    fetched = []

    def fetch(url, dest, progress, cancel):
        fetched.append(url)
        Path(dest).write_bytes(data)
    assert GC.gdre_path() is None
    p = GC.ensure_gdre(fetch=fetch)
    assert p.name == "gdre_tools.x86_64" and p.parent == GC.gdre_dir() and p.stat().st_mode & 0o111
    assert fetched == [GC._GDRE_BASE + "linux.zip"] and "v2.7.4" in fetched[0]
    assert not (GC.gdre_dir().parent / "evil.txt").exists()
    assert GC.ensure_gdre(fetch=fetch) == p and len(fetched) == 1           # once
    shutil.rmtree(GC.gdre_dir())
    shutil.rmtree(Path(app_home) / "cache", ignore_errors=True)
    monkeypatch.setitem(GC.GDRE_ASSETS, "linux", ("linux.zip", "0" * 64, len(data)))
    with pytest.raises(PSPURPError) as e:
        GC.ensure_gdre(fetch=fetch)
    assert "GDRE Tools" in str(e.value) and GC.gdre_path() is None


# ------------------------------------------------------------------------------------------------------ itch
def test_itch_feed_tags_and_upload_pick():
    assert itch.SOURCES_BY_KEY["godot"].system == "godot" and "godot" in [s.key for s in itch.SOURCES]
    assert itch.guess_system([], ["Made with Godot"]) == "godot"
    assert itch.guess_system([itch.Upload(1, "game.pck")]) == "godot"
    ups = [itch.Upload(1, "game-mac.zip", platforms=["osx"]), itch.Upload(2, "game-web.zip", type="html"),
           itch.Upload(3, "game-linux.zip", platforms=["linux"]), itch.Upload(4, "game-win.zip", platforms=["windows"]),
           itch.Upload(5, "game.pck"), itch.Upload(6, "game.apk", platforms=["android"]),
           itch.Upload(7, "soundtrack.zip", type="soundtrack")]
    assert [u.id for u in itch.pick_uploads(ups, "godot")] == [5, 4, 3, 2, 1]
    assert "Godot" in itch.pick_hint("godot") and "Godot pack" in itch.recommend_reason(ups[3], "godot")


# --------------------------------------------------------------------------------------- the real converter
def test_real_conversion_of_a_small_project(tmp_path, lib, monkeypatch):
    """hello4 (from godot-psp's tests) through the pinned converter in the -I worker, with no gdlua (source Lua)."""
    pytest.importorskip("PIL")
    monkeypatch.setenv("GDLUA", "none")
    monkeypatch.setattr(GC.paths, "find_tool", lambda name: None if name == "gdlua" else shutil.which(name))
    seen = []
    rec = import_game(FIXTURE, lib, progress=lambda f, m: seen.append(m))
    gdir = lib.game_dir(rec.id)
    info = GC.read_info(gdir)
    assert rec.system == "godot" and info["verdict"] in ("ok", "warn") and info["abi"] == GC.converter_abi()
    assert info["converter"][:12] == GC.converter_version() and info["godot"] == 4
    assert (gdir / "psp_assets.pak").stat().st_size > 1000 and G.GODOT.build_state(gdir) == ""
    assert "move_left" in info["controls"]["actions"]
    assert any("Converting" in m for m in seen)


def outside_pck(p: Path, far: bytes = b"D:/Games/Hello/") -> Path:
    """hello4 as a pack whose scripts lie under a path of the developer's PC (Godot 3 pack, format 1)."""
    files = {}
    for f in sorted(FIXTURE.rglob("*")):
        if f.is_file():
            rel = f.relative_to(FIXTURE).as_posix().encode()
            files[(far if rel.endswith(b".gd") else b"res://") + rel] = f.read_bytes()
    assert any(n.startswith(far) for n in files)
    head = b"GDPC" + struct.pack("<IIII", 1, 3, 4, 2) + b"\0" * 64
    at, rows, blob = len(head) + 4 + sum(4 + len(n) + 32 for n in files), b"", b""
    for n, d in files.items():
        rows += struct.pack("<I", len(n)) + n + struct.pack("<QQ", at + len(blob), len(d)) + hashlib.md5(d).digest()
        blob += d
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(head + struct.pack("<I", len(files)) + rows + blob)
    return p


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in for GDRE is a script")
@pytest.mark.parametrize("ok", [False, True])
def test_real_conversion_of_a_pack_with_outside_paths(tmp_path, lib, monkeypatch, ok):
    """Files packed under D:/...: GDRE gets a corrected copy. When it still can't unpack the game the app says so and names a log that
    exists; the original stays as it was and nothing is left in the library."""
    pytest.importorskip("PIL")
    monkeypatch.setenv("GDLUA", "none")
    monkeypatch.setattr(GC.paths, "find_tool", lambda name: None if name == "gdlua" else shutil.which(name))
    seen = tmp_path / "given.pck"
    gdre = tmp_path / "gdre"
    gdre.write_text(f"#!{sys.executable}\nimport shutil, sys\na = dict(x[2:].split('=', 1) for x in sys.argv if '=' in x)\n"
                    f"shutil.copyfile(a['recover'], {str(seen)!r})\n"
                    + (f"shutil.copytree({str(FIXTURE)!r}, a['output'], dirs_exist_ok=True)\n" if ok else "sys.exit(1)\n"))
    gdre.chmod(0o755)
    monkeypatch.setattr(GC, "ensure_gdre", lambda progress=None, cancel=None: gdre)
    src = outside_pck(tmp_path / "dl" / "Hello.pck")
    before = src.read_bytes()
    if ok:
        rec = import_game(src.parent, lib)
        assert GC.read_info(lib.game_dir(rec.id))["verdict"] in ("ok", "warn")
        assert (GC.source_dir(lib.game_dir(rec.id)) / "Hello.pck").read_bytes() == before
    else:
        with pytest.raises(GC.ConvertFailed) as e:
            import_game(src.parent, lib)
        log = Path(e.value.log)
        assert str(e.value) == f"Couldn't convert this Godot game: its files couldn't be unpacked. Details: {log}"
        text = log.read_text()
        assert "outside path in the pack: D:/Games/Hello/" in text and "GDRE recovered no project.godot" in text
        assert not lib.games() and not list(Path(lib.root).rglob("convert-*"))
    assert src.read_bytes() == before and b"D:/Games/" not in seen.read_bytes()


def test_psp_1000_gets_a_memory_warning(tmp_path, lib, fake):
    from pspurp.core import psp_device as D
    rec = import_game(make_project(tmp_path / "M"), lib)
    fat, slim = D.model_by_key("1000"), D.model_by_key("2000")
    assert D.godot_memory_verdict(slim).level == "ok" and D.godot_memory_verdict(None) is None
    v = D.godot_memory_verdict(fat)
    assert v.level == "too_big" and "PSP-2000 or later" in v.text
    assert [t for t, _ in D.library_memory_warnings(lib, fat)] == [rec.title]
    assert D.library_memory_warnings(lib, slim) == []


def test_files_coming_back_bring_the_source_and_keep_the_options(tmp_path, lib, fake):
    """"Locate files" (and an itch update) took only the converted game over: no reconverts from then on, or ones
    from the old version's source."""
    src = make_project(tmp_path / "L")
    rec = import_game(src, lib)
    entry, gdir = lib.entry_dir(rec.id), lib.game_dir(rec.id)
    GC.write_options(gdir, {"budget_mb": 12})
    (entry / "source" / "old.txt").write_text("of the old version")
    (src / "new.txt").write_text("of the new version")
    storage.restore_from_path(lib, rec.id, src, accept_different=True)
    assert (entry / "source" / "new.txt").is_file() and not (entry / "source" / "old.txt").exists()
    assert GC.kept_source(gdir) is not None and (entry / "godot" / "source.json").is_file()
    assert GC.read_options(gdir)["budget_mb"] == 12 and len(lib.games()) == 1
    storage.free_up(lib, rec.id, storage.NONE)
    storage.restore_from_path(lib, rec.id, src, accept_different=True)
    assert GC.kept_source(gdir) is not None and systems.base.rebuild_source(lib.get(rec.id), gdir)


def _tree(d: Path) -> dict:
    return {p.relative_to(d).as_posix(): p.read_bytes() for p in d.rglob("*") if p.is_file()}


def _swap_setup(tmp_path, lib):
    src = make_project(tmp_path / "S")
    rec = import_game(src, lib)
    entry = lib.entry_dir(rec.id)
    GC.write_options(lib.game_dir(rec.id), {"budget_mb": 12, "filter": "nearest"})
    (src / "new.txt").write_text("of the new version")
    return src, rec, entry, {n: _tree(entry / n) for n in ("game", "source", "godot")}


@pytest.mark.parametrize("fail_at", range(1, 8))
@pytest.mark.parametrize("putting_back_fails", [False, True])
def test_files_that_cant_be_swapped_in_leave_the_game_as_it_was(tmp_path, lib, fake, monkeypatch, fail_at,
                                                                putting_back_fails):
    from pspurp.core import swap_journal
    from pspurp.core.library import Library
    src, rec, entry, before = _swap_setup(tmp_path, lib)
    n, move, undo = [0], swap_journal.SwapJournal.move, swap_journal.SwapJournal.undo

    def flaky(self, a, b):
        n[0] += 1
        if n[0] == fail_at:
            raise PermissionError(13, "in use", str(a))
        move(self, a, b)
    monkeypatch.setattr(swap_journal.SwapJournal, "move", flaky)
    if putting_back_fails:
        monkeypatch.setattr(swap_journal.SwapJournal, "undo", lambda self: False)
    if fail_at <= 6:                                    # game, source, godot: aside and in
        with pytest.raises(OSError):
            storage.restore_from_path(lib, rec.id, src, accept_different=True)
        monkeypatch.setattr(swap_journal.SwapJournal, "undo", undo)
        again = Library(lib.root)                       # what couldn't be put back is at the next start
        assert {n: _tree(entry / n) for n in before} == before and rec.id in again
    else:
        storage.restore_from_path(lib, rec.id, src, accept_different=True)
        o = GC.read_options(lib.game_dir(rec.id))
        assert (entry / "source/new.txt").is_file() and o["budget_mb"] == 12 and o["filter"] == "nearest"
    assert not list((lib.root / "tmp").glob("swap-*")) and len(Library(lib.root).games()) == 1


@pytest.mark.parametrize("locked", range(1, 7))
def test_a_folder_locked_while_a_swap_is_put_back(tmp_path, lib, fake, monkeypatch, locked):
    """The rest is put back at the next start; what is back already isn't moved away again."""
    import os
    from pspurp.core import swap_journal
    from pspurp.core.library import Library
    src, rec, entry, before = _swap_setup(tmp_path, lib)
    n, real = [0], swap_journal._undo_step

    def step(s):
        n[0] += 1
        return False if n[0] == locked else real(s)

    def full(self):
        raise OSError(28, "disk full")
    with monkeypatch.context() as m:
        m.setattr(swap_journal.SwapJournal, "commit", full)
        m.setattr(swap_journal, "_undo_step", step)
        with pytest.raises(OSError):
            storage.restore_from_path(lib, rec.id, src, accept_different=True)
    assert n[0] >= locked and os.listdir(lib.root / "tmp")
    for _ in range(2):
        assert rec.id in Library(lib.root) and {n: _tree(entry / n) for n in before} == before
    assert not list((lib.root / "tmp").glob("swap-*"))


@pytest.mark.skipif(not hasattr(__import__("os"), "fork"), reason="needs fork")
def test_a_swap_killed_at_any_step_is_undone_at_the_next_start(tmp_path, lib, fake):
    import os
    from pspurp.core import swap_journal
    from pspurp.core.library import Library
    src, rec, entry, before = _swap_setup(tmp_path, lib)
    killed = 0
    for k in range(1, 40):
        pid = os.fork()
        if pid == 0:                                    # dies before or after its k-th step (noted, not taken; taken)
            n = [0]

            def die(fn):
                def f(*a, **kw):
                    n[0] += 1
                    if n[0] == k:
                        os._exit(9)
                    return fn(*a, **kw)
                return f
            from pspurp.core import library
            library.replace_retry = die(library.replace_retry)
            swap_journal.SwapJournal.move = die(swap_journal.SwapJournal.move)
            swap_journal.SwapJournal.commit = die(swap_journal.SwapJournal.commit)
            GC.write_options = die(GC.write_options)
            lib.save = lambda: None                     # (the steps counted are the swap's)
            try:
                new = [d.name for d in (lib.root / "games").iterdir()]
                storage.restore_from_path(lib, rec.id, src, accept_different=True)
            finally:
                os._exit(0 if len(new) else 1)
        if os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0:
            break
        killed += 1
        again = Library(lib.root)
        assert rec.id in again and {n: _tree(entry / n) for n in before} == before, k
        assert not list((lib.root / "tmp").glob("swap-*"))
    assert killed >= 13
    assert (entry / "source/new.txt").is_file()


def test_a_converted_copy_leaves_the_kept_source(tmp_path, lib, fake):
    """"Locate files" on a folder PSPURP converted before: it has no source, the only one there is stays."""
    import shutil
    rec = import_game(make_project(tmp_path / "C"), lib)
    entry, gdir = lib.entry_dir(rec.id), lib.game_dir(rec.id)
    before = _tree(entry / "source"), _tree(entry / "godot")
    shutil.copytree(gdir, tmp_path / "converted")
    storage.restore_from_path(lib, rec.id, tmp_path / "converted", accept_different=True)
    assert (_tree(entry / "source"), _tree(entry / "godot")) == before and GC.kept_source(gdir) is not None


def test_freeing_space_drops_the_kept_source(tmp_path, lib, fake):
    rec = import_game(make_project(tmp_path / "F"), lib)
    entry, gdir = lib.entry_dir(rec.id), lib.game_dir(rec.id)
    src = storage.dir_size(entry / "source")
    info = storage.space_info(lib, rec.id)
    assert src > 0 and info.psp_only == src and info.on_pc >= src + storage.dir_size(gdir)
    assert storage.free_up(lib, rec.id, storage.PSP_ONLY) == src
    assert not (entry / "source").exists() and (gdir / "psp_assets.pak").is_file()
    assert lib.get(rec.id).files_state == storage.PSP_ONLY and systems.base.rebuild_source(rec, gdir) == ""
    GC.write_options(gdir, {"budget_mb": 12})
    sync.prepare_card_copies(lib)                       # PSP version only: never reconverted
    assert GC.built_budget(GC.read_info(gdir)) == 15
    assert storage.free_up(lib, rec.id, storage.NONE) > 0
    assert not any((entry / n).exists() for n in ("game", "source", "godot"))


# ---------------------------------------------------------------------------------------------- a game's own player
def _rt_pak(p: Path, abi: int) -> None:
    from pspurp.third_party.godot_converter.common import lpak
    lpak.write(p, {"ABI": str(abi).encode(), "boot.lua": b"x" * 100})


def _own(lib, rec, abi=2, listed=True, rt=True, game_abi=2):
    """player/ in the game's library folder, as a game made for a newer player than the shared one comes"""
    g = lib.game_dir(rec.id)
    (g / "player").mkdir(exist_ok=True)
    make_fake_engine(g / "player" / "EBOOT.PBP")          # not the bundled player's program
    if rt:
        _rt_pak(g / "player" / "rt.pak", abi)
    info = GC.read_info(g)
    info["abi"] = game_abi
    if listed:
        info["card_files"] = info["card_files"] + ["player/EBOOT.PBP", "player/rt.pak"]
    (g / "godot.json").write_text(json.dumps(info))
    lib.refresh(rec.id)
    return g


@pytest.fixture
def stick(lib, card, tmp_path, monkeypatch):
    """sync(ids) -> plan, and where the launcher starts a game: "players/godot" or "games/<id>/player" """
    eb = make_fake_engine(tmp_path / "fake-launcher" / "EBOOT.PBP")
    monkeypatch.setattr(pspurp, "launcher_eboot", lambda: eb)

    class S:
        base = card / "PSP" / "GAME" / "PSPURP"

        def sync(self, *ids, layout=Layout.PSPURP, ok=True):
            plan = sync.plan_sync(lib, card, layout, list(ids), [])
            res = sync.run_sync(plan)
            assert not ok or not res.failed, res.failed
            return plan

        def starts(self, rec):
            gid = pspurp.card_id(rec.id)
            e = next(e for e in json.loads((self.base / "library" / "index.json").read_text())["games"] if e["id"] == gid)
            launch = e["launch"]
            assert launch["argv0"] == launch["eboot"] and launch["args"] == [f"ms0:/PSP/GAME/PSPURP/games/{gid}"]
            return launch["eboot"].replace("ms0:/PSP/GAME/PSPURP/", "").replace("/EBOOT.PBP", "").replace(gid, "<id>")
    return S()


def test_own_player_starts_instead_of_the_shared_one(tmp_path, lib, card, fake, stick):
    a = import_game(make_project(tmp_path / "A"), lib)
    b = import_game(make_project(tmp_path / "B", PROJECT + "\n[b]\n"), lib)
    assert a.id != b.id
    _own(lib, a)
    plan = stick.sync(a.id, b.id)                        # ABI 2 game, ABI 2 player, the bundled one is ABI 1
    assert not plan.warnings and len(fake()) == 2         # nothing converted again
    assert (stick.starts(a), stick.starts(b)) == ("games/<id>/player", "players/godot")
    own = stick.base / "games" / pspurp.card_id(a.id) / "player"
    assert GC.rt_pak_abi(own / "rt.pak") == 2
    for n in ("EBOOT.PBP", "rt.pak"):
        assert (stick.base / "players" / "godot" / n).read_bytes() == systems.base.bundled_runtime("godot", n).read_bytes()
    again = sync.plan_sync(lib, card, Layout.PSPURP, [a.id, b.id], [])
    assert again.is_empty, again.actions
    snap = psp_snapshot.record(lib, card, Layout.PSPURP, sync.card_status(lib, card, Layout.PSPURP))
    assert not psp_snapshot.pending(lib, snapshot=snap).updates
    shutil.copy2(systems.base.bundled_runtime("godot", "EBOOT.PBP"), lib.game_dir(a.id) / "player" / "EBOOT.PBP")
    lib.refresh(a.id)                                     # another build in its own folder: only that game goes again
    assert [x.game_id for x in sync.plan_sync(lib, card, Layout.PSPURP, [a.id, b.id], []).actions if x.game_id] == [a.id]
    shutil.rmtree(lib.game_dir(a.id) / "player")          # without it: another ABI than the shared player's
    lib.refresh(a.id)
    assert GC.build_state(lib.game_dir(a.id)) == GC.TOO_OLD


def test_own_player_through_a_shadow_sync(tmp_path, lib, card, fake, stick, monkeypatch):
    """the command line's sync writes the card through a shadow whose big files are empty: the index still names it"""
    from pspurp.core import cli
    from pspurp.core.settings import Settings
    rec = import_game(make_project(tmp_path / "S"), lib)
    _own(lib, rec)
    lib.save()
    st = Settings()
    st.library_dir, st.home_menu, st.layout = str(lib.root), False, Layout.PSPURP
    st.save()
    assert cli.main(["sync", "--card", str(card), "--only", rec.id]) == 0
    assert stick.starts(rec) == "games/<id>/player"


def test_first_sync_after_an_automatic_reconvert(tmp_path, lib, card, fake, stick):
    """The sync converts an old build again and sends the new files in the same run: the game's list (files.json) and
    record follow the conversion, else the copy stopped with "godot.json changed on the PC while copying"."""
    from pspurp.core import cli
    from pspurp.core.settings import Settings
    rec, other = import_game(make_project(tmp_path / "S"), lib), import_game(make_project(tmp_path / "T"), lib)
    g = lib.game_dir(rec.id)
    (g / GC.INFO_FILE).write_text(json.dumps(dict(GC.read_info(g), abi=7)))
    (g / GC.PAK).write_bytes(b"an older build")
    lib.refresh(rec.id)
    old, untouched = lib.get(rec.id).content_hash, lib.get(other.id).content_hash
    st = Settings()
    st.library_dir, st.home_menu, st.layout = str(lib.root), False, Layout.PSPURP
    st.save()
    n = len(fake())
    assert cli.main(["sync", "--card", str(card)]) == 0
    assert len(fake()) == n + 1 and GC.build_state(g) == ""
    now = type(lib)(lib.root)
    assert now.get(rec.id).content_hash != old and now.get(other.id).content_hash == untouched
    on = card / "PSP" / "GAME" / "PSPURP" / "games" / rec.id
    assert all((on / f).read_bytes() == (g / f).read_bytes() for f in now.file_index(rec.id))
    assert json.loads((on / "pspurp.json").read_text())["content_hash"] == now.get(rec.id).content_hash
    assert cli.main(["sync", "--card", str(card)]) == 0 and len(fake()) == n + 1


@pytest.fixture
def due(tmp_path, lib, card, fake, stick):
    """A game on the card whose library copy is due for an automatic conversion (another build, one more music file):
    .sync() = the command line's sync, .state() = (library folder, its list, record, the card's copy)"""
    from pspurp.core import cli
    from pspurp.core.settings import Settings
    rec = import_game(make_project(tmp_path / "S"), lib)
    g, entry = lib.game_dir(rec.id), lib.entry_dir(rec.id)
    (g / GC.PAK).write_bytes(b"an older build")
    (g / "gd").mkdir()
    (g / "gd/old.mp3").write_bytes(b"old music")
    (g / "controls.cfg").write_text("mine")
    (g / GC.INFO_FILE).write_text(json.dumps(dict(GC.read_info(g), card_files=[GC.PAK, "music.mp3", "gd/old.mp3"])))
    lib.refresh(rec.id)
    st = Settings()
    st.library_dir, st.home_menu, st.layout = str(lib.root), False, Layout.PSPURP
    st.save()
    assert cli.main(["sync", "--card", str(card)]) == 0
    (g / GC.INFO_FILE).write_text(json.dumps(dict(GC.read_info(g), converter="aaaaaaaaaaaa")))     # an older converter's
    lib.refresh(rec.id)
    lib.save()

    class D:
        id, game, root, on = rec.id, g, lib.root, card / "PSP" / "GAME" / "PSPURP" / "games" / rec.id

        def sync(self):
            return cli.main(["sync", "--card", str(card)])

        def now(self):
            return type(lib)(lib.root)

        def files(self):
            return {n: _tree(entry / n) for n in ("game", "source")}

        def there(self):                                 # (the button files are written apart from the game's)
            return {r: b for r, b in _tree(self.on).items() if r not in ("controls.cfg", "controls-base.cfg")}

        def report(self):
            return (entry / "godot/report.json").read_bytes()

        def listed(self):
            r = self.now().get(rec.id)
            return json.loads((entry / "files.json").read_text()), r.content_hash, r.size_bytes

        def left(self):
            return [p.name for p in (lib.root / "tmp").glob("swap-*")] + [p.name for p in entry.glob("convert-*")]
    return D()


def _flaky(monkeypatch, fail_at, exc=PermissionError(13, "in use")):
    """The n-th file move of an install fails; returns the counter."""
    from pspurp.core import swap_journal
    n, move = [0], swap_journal.SwapJournal.move

    def f(self, a, b):
        n[0] += 1
        if n[0] == fail_at:
            raise exc
        move(self, a, b)
    monkeypatch.setattr(swap_journal.SwapJournal, "move", f)
    return n


INSTALL_MOVES = 13        # aside: 3 card files, icon, godot.json, 2 PC files; in: 2 card files, icon, godot.json, 2 PC files


@pytest.mark.parametrize("fail_at", range(1, INSTALL_MOVES + 1))
def test_a_conversion_that_cant_be_put_in_place_leaves_the_old_version(due, fake, monkeypatch, fail_at):
    """A file in use (Windows: a virus scanner) at any step: the old version stays whole in the library and on the
    card, and the conversion is tried again later, not never."""
    files, listed, report = due.files(), due.listed(), due.report()
    on = {r: b for r, b in _tree(due.on).items() if r != "pspurp.json"}
    with monkeypatch.context() as m:
        n = _flaky(m, fail_at)
        calls = len(fake())
        assert due.sync() == 0
        assert n[0] == fail_at and len(fake()) == calls + 1          # tried once, not once more for every plan
    assert due.files() == files and due.report() == report and not due.left()
    assert due.listed() == listed
    after = _tree(due.on)
    assert after[GC.PAK] == b"an older build" and after["gd/old.mp3"] == b"old music" and set(on) <= set(after)
    assert not G.GODOT._reconvert_due(due.game)
    monkeypatch.setattr(G, "INSTALL_RETRY_S", -1)
    assert due.sync() == 0 and len(fake()) == calls + 2
    assert (due.game / GC.PAK).read_bytes()[:4] == b"LPAK" == (due.on / GC.PAK).read_bytes()[:4]
    assert not (due.game / "gd/old.mp3").exists() and not (due.on / "gd/old.mp3").exists()
    assert (due.game / "controls.cfg").read_text() == "mine" and not due.left()
    assert set(due.listed()[0]) == set(_tree(due.game)) and not G.GODOT._reconvert_due(due.game)


def test_an_install_has_that_many_moves(due, monkeypatch):
    n = _flaky(monkeypatch, 0)
    GC.reconvert(due.game)
    assert n[0] == INSTALL_MOVES


def test_a_full_disk_before_the_install_starts(due, monkeypatch):
    from pspurp.core import swap_journal
    files = due.files()

    def full(*_a, **_k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(swap_journal, "lock_file", full)
    with pytest.raises(GC.InstallError):
        GC.reconvert(due.game)
    assert due.files() == files and not due.left()


def test_an_install_killed_at_any_step_is_undone_at_the_next_start(due, fake):
    import os
    from pspurp.core import library, swap_journal
    files, listed = due.files(), due.listed()
    for k in range(1, 60):
        pid = os.fork()
        if pid == 0:
            n = [0]

            def die(fn):
                def f(*a, **kw):
                    n[0] += 1
                    if n[0] == k:
                        os._exit(9)
                    return fn(*a, **kw)
                return f
            library.replace_retry = die(library.replace_retry)
            swap_journal.SwapJournal.move = die(swap_journal.SwapJournal.move)
            swap_journal.SwapJournal.commit = die(swap_journal.SwapJournal.commit)
            try:
                GC.reconvert(due.game)
            finally:
                os._exit(0)
        if os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0:
            break
        due.now()
        assert due.files() == files and due.listed() == listed, k
        assert not list((due.root / "tmp").glob("swap-*"))
    assert k == 2 * INSTALL_MOVES + 2                    # each move before and after its note, the commit; then it ran through
    assert (due.game / GC.PAK).read_bytes()[:4] == b"LPAK"


def test_a_sync_never_takes_a_game_off_the_card_because_its_pak_is_gone(due, lib, card, monkeypatch, capsys):
    """The old version couldn't be put back either: the card keeps its copy, the next start puts the files back."""
    from pspurp.core import swap_journal
    files, on = due.files(), due.there()
    with monkeypatch.context() as m:
        _flaky(m, 9)                                     # all old files are aside, the new music is in, the new pak fails
        m.setattr(swap_journal.SwapJournal, "undo", lambda self: False)
        m.setattr(swap_journal, "recover", lambda _lib: False)
        m.setattr(GC, "card_files", lambda info, real=GC.card_files: real(info)[::-1])       # the pak last
        due.sync()
        assert not (due.game / GC.PAK).exists()
        assert due.there() == on
        plan = sync.plan_sync(due.now(), card, Layout.PSPURP, [due.id], [])
        assert not [a for a in plan.actions if a.game_id] and "was left as it is" in " ".join(plan.warnings)
        assert due.sync() == 0 and due.there() == on
    due.now()                                            # the next start
    assert due.files() == files and not list((due.root / "tmp").glob("swap-*"))
    assert due.sync() == 0 and (due.on / GC.PAK).is_file()


def test_a_deleted_pak_leaves_the_card_alone_and_the_other_games_sync(tmp_path, due, lib, card, fake):
    other = import_game(make_project(tmp_path / "T", PROJECT + "\n[b]\n"), lib)
    lib.save()
    shutil.rmtree(due.game.parent / "source")            # can't be converted again
    (due.game / GC.PAK).unlink()
    on = due.there()
    assert due.sync() == 0
    assert due.there() == on and (due.on.parent / other.id / GC.PAK).is_file()
    assert due.sync() == 0 and due.there() == on       # and not at the second sync either


def _in_use(m, test):
    """Windows: a file another program has open can't be moved or deleted; test(path) says which are open now."""
    import os
    from pspurp.core import library
    rep, unl = os.replace, os.unlink

    def replace(a, b, **k):
        if any(os.path.isfile(p) and test(str(p)) for p in (a, b)):
            raise PermissionError(13, "in use", str(a))
        return rep(a, b, **k)

    def unlink(p, *a, **k):
        if test(str(p)):
            raise PermissionError(13, "in use", str(p))
        return unl(p, *a, **k)
    m.setattr(os, "replace", replace)
    m.setattr(os, "unlink", unlink)
    m.setattr(os, "remove", unlink)
    m.setattr(library.time, "sleep", lambda _s: None)


def _new_pak_in_use(due):
    pak = str(due.game / GC.PAK)
    return lambda p: p == pak and Path(p).read_bytes()[:4] == b"LPAK"


def test_no_second_conversion_over_files_not_put_back(due, fake, monkeypatch, lib):
    """The new pak is in, the next move fails, and the pak can't be taken out again (a scanner has it open): nothing
    more goes in, by itself or by hand, until the old files are back."""
    from pspurp.core import swap_journal
    files, n = due.files(), len(fake())
    with monkeypatch.context() as m:
        _flaky(m, 11)
        _in_use(m, _new_pak_in_use(due))
        with pytest.raises(GC.InstallError, match="put back at the next sync"):
            GC.reconvert(due.game)
        assert len(fake()) == n + 1
        with pytest.raises(GC.InstallError, match="another program"):        # by hand: not even converted
            GC.reconvert(due.game)
        monkeypatch.setattr(G, "INSTALL_RETRY_S", -1)
        G.GODOT.prepare_card_copies(due.game)                                  # by itself: no try, none counted
        assert len(fake()) == n + 1 and not (due.game.parent / "godot/reconvert-failed.json").exists()
    due.now()
    assert due.files() == files and not swap_journal.unfinished(due.root)
    GC.reconvert(due.game)
    assert (due.game / GC.PAK).read_bytes()[:4] == b"LPAK" and GC.build_state(due.game) == ""


def test_a_mixed_copy_never_goes_to_the_card(due, fake, monkeypatch, capsys):
    """... and until then the card keeps its good copy; the first sync after the file is free puts things right,
    without a restart."""
    from pspurp.core import swap_journal
    from pspurp.core.export import export_for_psp
    from pspurp.core.library import Library
    on = due.there()
    with monkeypatch.context() as m:
        n = _flaky(m, 11)
        _in_use(m, _new_pak_in_use(due))
        assert due.sync() == 0 and n[0] == 11
        assert due.there() == on
        out = capsys.readouterr().out
        assert "Everything is in sync" not in out and "Not synced: “Tiny" in out and "Close that program" in out
        assert due.sync() == 0 and due.there() == on
        lib = Library(due.root)
        with pytest.raises(PSPURPError, match="couldn't be put back.*Tiny.*export again"):         # nor into an export
            export_for_psp(lib, [g.id for g in lib.games()], due.root.parent / "exp", Layout.PSPURP)
        assert not (due.root.parent / "exp").exists()
    assert due.sync() == 0                                                     # not in use any more
    assert (due.game / GC.PAK).read_bytes() == b"an older build" == (due.on / GC.PAK).read_bytes() and not swap_journal.unfinished(due.root)
    monkeypatch.setattr(G, "INSTALL_RETRY_S", -1)
    assert due.sync() == 0 and (due.on / GC.PAK).read_bytes()[:4] == b"LPAK"


def test_a_lasting_install_failure_is_tried_less_and_less_then_no_more(due, fake, monkeypatch, lib):
    from pspurp.core import swap_journal
    note, clock, n = due.game.parent / "godot/reconvert-failed.json", [1_000_000.0], len(fake())
    monkeypatch.setattr(G, "time", type("T", (), {"time": staticmethod(lambda: clock[0])}))
    with monkeypatch.context() as m:
        def refuse(self, a, b):
            raise PermissionError(13, "in use")
        m.setattr(swap_journal.SwapJournal, "move", refuse)
        tried = []
        for minute in range(0, 60 * 24, 5):                                    # a day of asking every five minutes
            clock[0] = 1_000_000.0 + minute * 60
            before = len(fake())
            G.GODOT.prepare_card_copies(due.game)
            if len(fake()) > before:
                tried.append(minute)
        assert tried == [0, 15, 40, 85, 170] and json.loads(note.read_text())["tries"] == G.INSTALL_TRIES
        m.setattr(GC, "converter_version", lambda: "cccccccccccc")            # a new converter: from the start again
        assert G.GODOT._reconvert_due(due.game)
        m.setattr(GC, "converter_version", lambda: "bbbbbbbbbbbb")
        assert not G.GODOT._reconvert_due(due.game)
        with pytest.raises(GC.InstallError):
            storage.rebuild(None, due.now(), due.id)                           # "Convert again" by hand, fails too
        assert G.GODOT._reconvert_due(due.game)
    storage.rebuild(None, due.now(), due.id)
    assert GC.build_state(due.game) == "" and not note.exists()


def test_a_full_disk_while_the_result_is_written_is_tried_again(due, fake, monkeypatch):
    files, write = due.files(), Path.write_text

    def full(self, *a, **k):
        if self.name == GC.INFO_FILE and self.parent.name == "out":
            raise OSError(28, "No space left on device")
        return write(self, *a, **k)
    with monkeypatch.context() as m:
        m.setattr(Path, "write_text", full)
        G.GODOT.prepare_card_copies(due.game)
    assert due.files() == files and not G.GODOT._reconvert_due(due.game)
    monkeypatch.setattr(G, "INSTALL_RETRY_S", -1)
    assert G.GODOT._reconvert_due(due.game)


def test_the_sync_says_which_game_it_left_alone(due, card, capsys):
    from pspurp.core import cli
    shutil.rmtree(due.game.parent / "source")
    (due.game / GC.PAK).unlink()
    for args in ([], ["-n"], ["--only", due.id]):
        capsys.readouterr()
        assert cli.main(["sync", "--card", str(card), *args]) == 0
        out = capsys.readouterr().out
        assert "Everything is in sync" not in out and "Not synced: “Tiny" in out and "is missing on this PC" in out, args
    assert cli.main(["sync", "--card", str(card), "-n", "--json"]) == 0
    left = json.loads(capsys.readouterr().out)["left_out"]
    assert [x["game_id"] for x in left] == [due.id] and "Add the game again" in left[0]["reason"]


@pytest.mark.parametrize("mode", ["crash", "unsupported:3d", "no pak"])
def test_a_failed_conversion_keeps_files_list_and_hash(due, fake, monkeypatch, mode):
    files, listed = due.files(), due.listed()
    if mode == "no pak":
        real = GC.convert

        def convert(src, out, *a, **k):
            info = real(src, out, *a, **k)
            (Path(out) / GC.PAK).unlink()
            return info
        monkeypatch.setattr(GC, "convert", convert)
    else:
        monkeypatch.setenv("FAKE_GODOT", mode)
    n = len(fake())
    assert due.sync() == 0
    assert len(fake()) == n + 1 and due.files() == files and due.listed() == listed and not due.left()
    assert (due.on / GC.PAK).read_bytes() == b"an older build"
    assert due.sync() == 0 and len(fake()) == n + 1      # the same converter isn't tried again


def test_own_player_of_another_abi_is_left_out(tmp_path, lib, card, fake, stick):
    rec = import_game(make_project(tmp_path / "S"), lib)
    g = _own(lib, rec, abi=3)
    assert GC.build_state(g) == GC.TOO_OLD and "player folder" in G.GODOT.card_copy_problem(g)


@pytest.mark.parametrize("listed", [True, False])
def test_own_player_game_is_not_converted_again(tmp_path, lib, card, fake, stick, listed, monkeypatch):
    rec = import_game(make_project(tmp_path / "S"), lib)
    g = _own(lib, rec, listed=listed)
    GC.write_options(g, {"budget_mb": 24})                # would be due for the bundled converter
    monkeypatch.setattr(GC, "converter_version", lambda: "cccccccccccc")
    monkeypatch.setattr(GC, "pin", lambda: {"commit": "cccccccccccc", "history": ["aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"]})
    assert GC.build_state(g) == "" and G.GODOT.card_copies_due(g) is None
    with pytest.raises(PSPURPError, match="its own version of the Godot player"):
        GC.reconvert(g)
    assert GC.own_player(g) and len(fake()) == 1
    stick.sync(rec.id)
    assert stick.starts(rec) == "games/<id>/player"


def test_half_an_own_player_is_not_started(tmp_path, lib, card, fake, stick, monkeypatch):
    rec = import_game(make_project(tmp_path / "S"), lib)
    stick.sync(rec.id)
    _own(lib, rec, rt=False, game_abi=1)
    stick.sync(rec.id)
    assert stick.starts(rec) == "players/godot"
    _own(lib, rec)
    real = sync._copy_verified

    def cut(sf, dst, *a):
        if dst.name == "rt.pak" and dst.parent.name == "player":
            raise OSError("cut")
        return real(sf, dst, *a)
    monkeypatch.setattr(sync, "_copy_verified", cut)
    stick.sync(rec.id, ok=False)
    assert stick.starts(rec) == "players/godot"
    monkeypatch.setattr(sync, "_copy_verified", real)
    stick.sync(rec.id)
    assert stick.starts(rec) == "games/<id>/player"


def test_own_player_comes_along_with_a_converted_folder(tmp_path, lib, card, fake, stick):
    rec = import_game(make_project(tmp_path / "S"), lib)
    g = _own(lib, rec)
    (g / "gd").mkdir()
    (g / "gd" / "song.mp3").write_bytes(b"ID3")
    info = GC.read_info(g)
    info["card_files"].append("gd/song.mp3")
    (g / "godot.json").write_text(json.dumps(info))
    shutil.copytree(g, tmp_path / "Converted")
    lib.remove(rec.id)
    new = import_game(tmp_path / "Converted", lib)
    d = lib.game_dir(new.id)
    assert set(GC.own_player(d)) == {"EBOOT.PBP", "rt.pak"} and (d / "gd" / "song.mp3").is_file()
    stick.sync(new.id)
    assert stick.starts(new) == "games/<id>/player"


def test_own_player_in_the_per_game_layout(tmp_path, lib, card, fake):
    rec = import_game(make_project(tmp_path / "S"), lib)
    g = _own(lib, rec)
    files = sync.staged_files(lib, rec.id, Layout.PER_GAME)
    assert files["rt.pak"].src == g / "player" / "rt.pak" and not any(r.startswith("player/") for r in files)
    assert lib.engine_for(rec.id) == g / "player" / "EBOOT.PBP"
    res = sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [rec.id], []))
    assert not res.failed, res.failed
    folder = next(p.parent for p in (card / "PSP" / "GAME").glob("*/psp_assets.pak"))
    assert GC.build_state(folder) == ""                   # compared with the rt.pak next to it
    assert sync.plan_sync(lib, card, Layout.PER_GAME, [rec.id], []).is_empty


def _damage(g, what):
    eb, rt = g / "player" / "EBOOT.PBP", g / "player" / "rt.pak"
    f, data = {"page instead of EBOOT": (eb, b"<html>" * 20), "EBOOT cut in its header": (eb, eb.read_bytes()[:20]),
               "EBOOT cut in half": (eb, eb.read_bytes()[:eb.stat().st_size // 2]), "page instead of rt": (rt, b"<html>" * 20),
               "rt cut": (rt, rt.read_bytes()[:-20])}[what]
    f.write_bytes(data)


@pytest.mark.parametrize("what", ["page instead of EBOOT", "EBOOT cut in its header", "EBOOT cut in half",
                                  "page instead of rt", "rt cut"])
def test_damaged_own_player_leaves_out_only_that_game(tmp_path, lib, card, fake, stick, what):
    a = import_game(make_project(tmp_path / "A"), lib)
    b = import_game(make_project(tmp_path / "B", PROJECT + "\n[b]\n"), lib)
    g = _own(lib, a, game_abi=1, abi=1)                   # the ABI of the shared player too: still not started there
    _damage(g, what)
    lib.refresh(a.id)
    n = len(fake())
    plan = sync.plan_sync(lib, card, Layout.PSPURP, [a.id, b.id], [])
    assert [x.game_id for x in plan.actions if x.game_id] == [b.id]
    assert len(plan.warnings) == 1 and "player folder of the game) is damaged" in plan.warnings[0]
    stick.sync(b.id)
    st = sync.card_status(lib, card, Layout.PSPURP)
    assert st.games[b.id].state == sync.SyncState.SYNCED
    psp_snapshot.pending(lib, snapshot=psp_snapshot.record(lib, card, Layout.PSPURP, st))
    with pytest.raises(PSPURPError):
        GC.reconvert(g)
    assert len(fake()) == n and systems.base.rebuild_source(lib.get(a.id), g) != "kept"


def test_own_player_comes_back_from_a_per_game_card(tmp_path, lib, card, fake, stick):
    rec = import_game(make_project(tmp_path / "S"), lib)
    _own(lib, rec)
    assert not sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [rec.id], [])).failed
    lib2 = type(lib)(tmp_path / "Other")                  # added on another PC
    new = importer.import_from_card(next(iter(sync.scan_all_games(card))), lib2)
    rec.files_state = "none"                              # "Copy back from PSP"
    shutil.rmtree(lib.game_dir(rec.id))
    lib.save()
    storage.restore_from_card(lib, rec.id, card)
    for d in (lib2.game_dir(new.id), lib.game_dir(rec.id)):
        assert GC.own_player(d) and GC.rt_pak_abi(d / "player" / "rt.pak") == 2 and GC.build_state(d) == ""
        assert not (d / "rt.pak").exists() and not (d / "EBOOT.PBP").exists()
    stick.sync(rec.id)
    assert stick.starts(rec) == "games/<id>/player"


def test_shared_player_of_a_per_game_card_stays_there(tmp_path, lib, card, fake, monkeypatch):
    rec = import_game(make_project(tmp_path / "S"), lib)
    assert not sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [rec.id], [])).failed
    lib2 = type(lib)(tmp_path / "Other")
    d = lib2.game_dir(importer.import_from_card(next(iter(sync.scan_all_games(card))), lib2).id)
    assert not (d / "player").exists() and not (d / "rt.pak").exists()
    _rt_pak(d / "rt.pak", 1)                              # one an older PSPURP took along: not the player it starts with
    monkeypatch.setattr(GC, "player_abi", lambda: 2)
    assert GC.build_state(d) == GC.TOO_OLD
