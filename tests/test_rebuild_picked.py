"""Rebuild with a file the user picks: only the same game goes into a library entry (storage._check_picked). A converted
game's files have the same few names in every game, so they say nothing."""
import json
import shutil
import zipfile
from types import SimpleNamespace

import pytest

from pspurp.core import PSPURPError, godot_convert as GC, storage
from pspurp.core.importer import import_game
from pspurp.core.systems import love
from test_godot import FIXTURE, fake  # noqa: F401
from test_gamemaker import pc_game


@pytest.mark.parametrize("a,b,same", [
    ("Moon", "Moon v1.2", True), ("Moon 1.0", "MOON 2.13.1", True), ("Moon-1.0", "Moon (version 3)", True),
    ("Moon-1.0-pc", "Moon-1.1-win", True), ("PC Moon", "Moon", False),
    ("Tiny Novel", "Tiny Novel 2", False), ("Moon", "Honeymoon Island", False), ("Slay", "Slay: Extended", False),
    ("moon_v0.9b", "moon_v0.9c", True), ("Moon 1.0a", "Moon", True), ("1.5", "2.5", False), ("Évasion", "évasion", True), ("Level5", "Level6", False)])
def test_a_version_is_no_other_name(a, b, same):
    assert (storage._name_key(a) == storage._name_key(b)) is same


@pytest.mark.parametrize("came,picked,ok", [
    ("moon-1.0-pc.zip", "moon-1.1-win.zip", True), ("moon.tar.bz2", "Moon", True), ("moon.zip", "sun.zip", False), ("", "sun.zip", False)])
def test_a_game_without_a_name_goes_by_the_files(tmp_path, came, picked, ok):
    rec = SimpleNamespace(title="Moon", origin={"filename": came}, source="", sys=SimpleNamespace(own_name=lambda d: ""))
    if ok:
        storage._check_picked(rec, tmp_path, tmp_path, tmp_path / picked)
    else:
        with pytest.raises(PSPURPError, match="can't tell whether this is “Moon”"):
            storage._check_picked(rec, tmp_path, tmp_path, tmp_path / picked)


@pytest.mark.parametrize("was,now", [("New Game Project", "New Game Project"), ("source", "source"), ("project", "project"), ("fixed", "fixed"),
                                     ("Untitled", "Untitled"), ("Project1", "Project1"), ("Untitled", "Bravo")])
def test_a_default_name_is_none(tmp_path, was, now):
    old, new = tmp_path / "old", tmp_path / "new"
    rec = SimpleNamespace(title="Alpha", origin={"filename": "alpha.zip"}, source="",
                          sys=SimpleNamespace(own_name=lambda d: was if d == old else now))
    with pytest.raises(PSPURPError, match="can't tell whether this is “Alpha”"):
        storage._check_picked(rec, old, new, tmp_path / "bravo.zip")
    storage._check_picked(rec, old, new, tmp_path / "alpha-1.1.zip")
    for name in ("game.zip", "windows.zip", "index.html", "win64.zip"):     # the file's name says nothing either
        rec.origin["filename"] = name
        with pytest.raises(PSPURPError, match="neither the game nor the file says its name"):
            storage._check_picked(rec, old, new, tmp_path / name)


def refused(lib, rec, path, text):
    before, n = lib.file_index(rec.id), len(lib.games())
    with pytest.raises(PSPURPError, match=text):
        storage.rebuild(None, lib, rec.id, path=path)
    assert lib.file_index(rec.id, refresh=True) == before and len(lib.games()) == n


def test_godot(lib, fake, tmp_path):
    def project(folder, name, more=""):
        shutil.copytree(FIXTURE, folder)
        f = folder / "project.godot"
        f.write_text("\n".join(f'config/name="{name}"' if x.startswith("config/name=") else x for x in f.read_text().splitlines()) + more)
        return folder
    rec = import_game(project(tmp_path / "a" / "Alpha", "Alpha Quest"), lib)
    g = lib.game_dir(rec.id)
    own = rec.sys.own_name(g)
    assert own == GC.read_info(g)["title"] and own
    info = GC.read_info(g)
    (g / GC.INFO_FILE).write_text(json.dumps(dict(info, title="Alpha Quest")))
    lib.refresh(rec.id)
    refused(lib, rec, project(tmp_path / "b" / "Bravo", "Bravo Racing"), "not “")


def test_godot_without_a_name(lib, tmp_path):
    """The real converter then gives its work folder's name ("source"): neither a title nor a name to compare."""
    def project(tag, stem):
        d = tmp_path / tag / stem
        shutil.copytree(FIXTURE, d)
        f = d / "project.godot"
        f.write_text("\n".join(x for x in f.read_text().splitlines() if not x.startswith("config/name=")))
        with open(d / "main.gd", "a") as g:                      # (the same files would be the same game)
            g.write(f"\nvar made_for_{tag} = 1\n")
        with zipfile.ZipFile(tmp_path / f"{stem}.zip", "w") as z:
            for p in sorted(x for x in d.rglob("*") if x.is_file()):
                z.write(p, p.relative_to(d.parent))
        return tmp_path / f"{stem}.zip"
    rec = import_game(project("one", "alpha"), lib)
    assert rec.title == "Alpha" and rec.sys.own_name(lib.game_dir(rec.id)) == "source"
    storage.free_up(lib, rec.id, storage.PSP_ONLY)
    refused(lib, rec, project("two", "bravo"), "can't tell whether this is “Alpha”")
    assert storage.rebuild(None, lib, rec.id, path=project("three", "alpha-1.1")) == ""


def test_love(lib, tmp_path):
    def cart(name, title, text="x"):
        p = tmp_path / name
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("main.lua", f"function love.draw() love.graphics.print('{text}', 1, 1) end\n")
            z.writestr("conf.lua", f"function love.conf(t) t.window.title = '{title}' end\n")
        return p
    rec = import_game(cart("alpha.love", "Alpha"), lib)
    (lib.game_dir(rec.id) / love.FIX_MARK).write_text("x")
    lib.refresh(rec.id)
    refused(lib, rec, cart("bravo.love", "Bravo"), "That's “Bravo”, not “Alpha”")
    assert storage.rebuild(None, lib, rec.id, path=cart("new.love", "Alpha v1.1", "newer")) == ""
    assert "newer" in (lib.game_dir(rec.id) / "game" / "main.lua").read_text() and len(lib.games()) == 1


def test_love_without_a_title(lib, tmp_path):
    def cart(name, text):
        p = tmp_path / name
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("main.lua", f"function love.draw() love.graphics.print('{text}', 1, 1) end\n")
            z.writestr("conf.lua", "function love.conf(t) t.window.title = 'Untitled' end\n")
        return p
    rec = import_game(cart("alpha.love", "a"), lib)
    (lib.game_dir(rec.id) / love.FIX_MARK).write_text("x")
    lib.refresh(rec.id)
    refused(lib, rec, cart("bravo.love", "b"), "can't tell")
    assert storage.rebuild(None, lib, rec.id, path=cart("alpha-1.1.love", "newer")) == ""


def test_gamemaker(lib, tmp_path):
    rec = import_game(pc_game(tmp_path / "one" / "Moon"), lib)
    assert rec.sys.own_name(lib.game_dir(rec.id)) == ""          # this small data.win has none: the folder's name decides
    refused(lib, rec, pc_game(tmp_path / "two" / "Sun", code=b"\2\0\0\0"), "can't tell whether this is “Moon”")
    assert storage.rebuild(None, lib, rec.id, path=pc_game(tmp_path / "three" / "Moon 1.2", code=b"\2\0\0\0")) == ""
