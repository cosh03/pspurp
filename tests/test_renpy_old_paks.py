"""A Ren'Py game converted again keeps the music of its saves: the converter gets the builds before it (renpy_old_paks),
and nothing of them is lost when a rebuild fails, is stopped, or the game's files were away."""
import hashlib
import math
import os
import shutil
import struct
import wave
import zipfile

import pytest

from conftest import needs_ffmpeg
from pspurp.core import backup, backup_items, game_updates, import_game, itch, renpy_convert as RC, renpy_old_paks as OP, storage
from pspurp.core.errors import Cancelled, PSPURPError
from pspurp.core.library import Library
from pspurp.core.systems import renpy as R
from test_renpy import make_novel, on  # noqa: F401 - fixture

pytestmark = needs_ffmpeg
SONGS = {"calm": 1.0, "storm": 2.0, "town": 3.0}


def make_zip(tmp_path, songs, name="novel"):
    root = tmp_path / f"src-{name}"
    g = make_novel(root / "TinyNovel-1.0-pc")
    lines = []
    for n in songs:
        with wave.open(str(g / f"{n}.wav"), "wb") as w:
            w.setnchannels(1), w.setsampwidth(2), w.setframerate(22050)
            w.writeframes(b"".join(struct.pack("<h", int(9000 * math.sin(i * .1 * SONGS[n])))
                                   for i in range(int(22050 * SONGS[n]))))
        lines.append(f'    play music "{n}.wav"\n    e "{n}"\n')
    s = g / "script.rpy"
    s.write_text(s.read_text().replace('    e "Hello from the PSP."\n', "".join(lines)))
    z = tmp_path / f"{name}.zip"
    with zipfile.ZipFile(z, "w") as zf:
        for p in sorted(root.rglob("*")):
            if p.is_file():
                zf.write(p, p.relative_to(root).as_posix())
    return z


def read(pak):
    """name -> (bytes, size) of a data.pak, in its order"""
    with open(pak, "rb") as f:
        ents = OP._entries(f)
        out = {}
        for n, (off, size) in ents.items():
            f.seek(off)
            out[n] = f.read(size)
    return out


def sounds(pak):
    return [n for n in read(pak) if n.startswith("aud/")]


def make_old(pak):
    """The build as converters before the sound names wrote it: numbered sounds, another script length. Returns
    (its build number, {number: the sound's name now}). Numbers follow the length, which is the script's order here."""
    files = read(pak)
    files.pop(OP.OLD_NAMES, None)
    order = sorted((n for n in files if n.startswith("aud/")), key=lambda n: len(files[n]))
    names = {n: f"aud/{i + 7:04d}{n[-4:]}" for i, n in enumerate(order)}
    files["script.bin"] += b"\0" * 16
    out, idx, body = [(names.get(n, n), d) for n, d in files.items()], b"", b""
    at = 12 + sum(10 + len(n.encode()) for n, _d in out)
    for n, d in out:
        idx += struct.pack("<H", len(n.encode())) + n.encode() + struct.pack("<II", at + len(body), len(d))
        body += d
    pak.unlink()                     # (its bytes are shared with the cache: a new file)
    pak.write_bytes(struct.pack("<4sII", b"RPK1", len(out), len(idx)) + idx + body)
    return len(files["script.bin"]), {names[n][4:8]: n for n in order}


def told(pak):
    """what a build knows of older ones: {build: {number: name}}"""
    out = {}
    for block in read(pak).get(OP.OLD_NAMES, b"").decode().split("@")[1:]:
        head, *rows = block.split("\n")
        out[int(head)] = dict(r.split(" ") for r in rows if r)
    return out


def notes(lib, gid):
    return sorted((lib.entry_dir(gid) / OP.DIR).glob("*"))


@pytest.fixture
def game(tmp_path, lib, on):  # noqa: F811
    z = make_zip(tmp_path, SONGS)
    rec = import_game(z, lib)
    pak = lib.game_dir(rec.id) / RC.PAK
    assert len(sounds(pak)) == 3 and OP.OLD_NAMES not in read(pak)       # a new game: nothing older
    build, names = make_old(pak)
    return rec.id, pak, z, build, names


def test_a_rebuild_gives_the_converter_the_build_it_replaces(lib, game, tmp_path):
    gid, pak, z, build, names = game
    storage.restore_from_path(lib, gid, z)
    assert told(pak) == {build: names} and sorted(names.values()) == sorted(sounds(pak))
    # a game added again is no rebuild, and must not get this one's numbers from the cache
    assert not told(lib.game_dir(import_game(z, lib).id) / RC.PAK)
    # again and again: the first build is still known
    for _ in range(2):
        storage.restore_from_path(lib, gid, z)
        assert told(pak)[build] == names
    # another version of the game: a sound more in front, one gone
    z2 = make_zip(tmp_path, ["storm", "town"], "novel2")
    storage.restore_from_path(lib, gid, z2, accept_different=True)
    assert told(pak)[build] == names and len(sounds(pak)) == 2           # (the one that is gone may come back)
    # ... and the sound is back: the note of the first build still knows its number
    storage.restore_from_path(lib, gid, z, accept_different=True)
    assert told(pak)[build] == names


def test_what_is_kept_says_the_same_as_the_whole_build(lib, game, tmp_path):
    gid, pak, z, build, names = game
    size = pak.stat().st_size
    OP.keep(lib.entry_dir(gid))
    kept = notes(lib, gid)[0]
    assert kept.stat().st_size < min(size, 4096) and [p.name for p in kept.parent.iterdir()] == [kept.name]
    whole = {n: hashlib.sha1(d).hexdigest() for n, d in read(pak).items() if n.startswith("aud/")}
    assert dict(r.split(" ") for r in read(kept)[OP.SUMS].decode().splitlines()) == whole and len(whole) == 3
    assert OP.note(lib.entry_dir(gid)) and not OP.note(lib.entry_dir(gid), new_only=True)       # not made twice
    out = tmp_path / "out"
    src = tmp_path / "src-novel" / "TinyNovel-1.0-pc"
    RC.convert(src, out, old_paks=[kept])
    assert told(out / RC.PAK) == {build: names}
    assert backup_items.settings_item(OP.DIR)


def other_settings(convert):
    """the converter's worker, asked for music at another bit rate"""
    return lambda args, *a, **k: convert(args + ["--music-kbps", "128"] if args[0] == "convert" else args, *a, **k)


def test_a_note_finds_sounds_made_with_other_settings(lib, game, tmp_path, monkeypatch):
    gid, pak, z, build, names = game
    old = {n: d for n, d in read(pak).items() if n.startswith("aud/")}
    storage.free_up(lib, gid, storage.NONE)
    monkeypatch.setattr(RC, "_run", other_settings(RC._run))
    storage.restore_from_path(lib, gid, z)
    assert not {d for n, d in read(pak).items() if n.startswith("aud/")} & set(old.values())     # all other bytes
    assert told(pak) == {build: names}


def test_a_note_without_prints_is_made_again(lib, game, monkeypatch):
    gid, pak, z, build, names = game
    entry = lib.entry_dir(gid)

    def broken(args, *a, **k):
        raise (Cancelled() if stop else PSPURPError("no ffmpeg"))

    with monkeypatch.context() as m:
        m.setattr(RC, "_run", broken)
        stop = True
        with pytest.raises(Cancelled):
            storage.free_up(lib, gid, storage.NONE)
        assert pak.is_file() and not notes(lib, gid)
        stop = False
        OP.keep(entry)
        plain, = notes(lib, gid)
        assert OP.WAVES not in read(plain) and OP.SUMS in read(plain)
        assert not OP.note(entry, new_only=True)
    OP.keep(entry)
    full, = notes(lib, gid)                       # in place of the other
    assert full.name.endswith(OP.FULL) and OP.WAVES in read(full)
    with monkeypatch.context() as m:              # never the lesser one beside it
        m.setattr(RC, "_run", broken)
        assert not OP.note(entry)


def test_the_backup_before_an_update_makes_no_prints(lib, game, places, tmp_path, monkeypatch):
    """The Updates window waits for it on the UI thread; the next backup makes them."""
    gid, pak, z, build, names = game
    calls, real = [], RC.sound_waves
    monkeypatch.setattr(RC, "sound_waves", lambda *a: (calls.append(1), real(*a))[1])
    backup.create_backup(backup.SETTINGS, tmp_path / "bk", places, reason="before-update")
    plain, = notes(lib, gid)
    assert not calls and OP.SUMS in read(plain)
    backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    full, = notes(lib, gid)
    assert calls == [1] and OP.WAVES in read(full)
    backup.create_backup(backup.SETTINGS, tmp_path / "bk", places, reason="before-update")
    assert calls == [1] and notes(lib, gid) == [full]
    # a build that has only what it knows of older ones: written once
    storage.restore_from_path(lib, gid, z)
    OP.keep(lib.entry_dir(gid))
    was = {p: p.stat().st_mtime_ns for p in notes(lib, gid)}
    monkeypatch.setattr(OP, "write", lambda e, n: n and pytest.fail("written again"))
    OP.keep(lib.entry_dir(gid))
    assert len(was) == 2


@pytest.mark.parametrize("how", ["fails", "stopped", "wrong game", "disk full"])
def test_a_rebuild_that_does_not_end_loses_nothing(lib, game, monkeypatch, how):
    gid, pak, z, build, names = game
    before = pak.read_bytes()
    given = []
    real = RC._run

    def run(args, *a, **k):
        if args[0] == "convert":
            given.append([args[i + 1] for i, x in enumerate(args) if x == "--old-pak"])
            assert pak.read_bytes() == before
            if how == "fails":
                raise PSPURPError("The Ren'Py converter stopped with an error: x")
            if how == "stopped":
                raise Cancelled()
        return real(args, *a, **k)

    with monkeypatch.context() as m:
        m.setattr(RC, "_run", run)
        if how == "wrong game":
            m.setattr(storage, "compare_index", lambda *a: "different")
            lib.get(gid).origin = {}
        if how == "disk full":
            replace = OP.os.replace

            def full(a, b):
                if OP.DIR in str(b):
                    raise OSError(28, "No space left on device")
                replace(a, b)
            m.setattr(OP.os, "replace", full)
        with pytest.raises((PSPURPError, Cancelled, OSError)):
            storage.restore_from_path(lib, gid, z)
    assert given == [[str(pak.resolve())]]
    assert pak.read_bytes() == before and [g.id for g in lib.games()] == [gid]
    assert not list(lib.entry_dir(gid).rglob("*.part"))
    storage.restore_from_path(lib, gid, z)
    assert told(pak) == {build: names}


def test_files_removed_from_this_pc_and_added_back(lib, game, monkeypatch):
    gid, pak, z, build, names = game
    storage.free_up(lib, gid, storage.NONE)
    assert not pak.exists() and len(list((lib.entry_dir(gid) / OP.DIR).glob("*.pak"))) == 1
    storage.restore_from_path(lib, gid, z)
    assert told(pak) == {build: names}


def test_files_removed_on_a_full_disk_keep_the_note(lib, game, monkeypatch):
    """No room for it before the files go: it is written after."""
    gid, pak, z, build, names = game
    link = RC.cache_root() / "0123" / RC.PAK               # (as a conversion leaves it: one file, two names)
    link.parent.mkdir(parents=True)
    os.link(pak, link)
    others = [p for p in RC.cache_root().glob("*/data.pak") if p != link]
    replace, tries = OP.os.replace, []

    def full(a, b):
        if OP.DIR in str(b):
            tries.append(pak.exists())
            if pak.exists() or link.exists():
                raise OSError(28, "No space left on device")
        replace(a, b)

    with monkeypatch.context() as m:
        m.setattr(OP.os, "replace", full)
        storage.free_up(lib, gid, storage.NONE)
    assert tries == [True, False] and not pak.exists() and len(notes(lib, gid)) == 1
    assert others and all(p.exists() for p in others)
    storage.restore_from_path(lib, gid, z)
    assert told(pak) == {build: names}


def test_a_note_that_cant_be_written_keeps_the_files(lib, game):
    gid, pak, z, build, names = game
    (lib.entry_dir(gid) / OP.DIR).write_text("in the way")
    with pytest.raises(OSError):
        storage.free_up(lib, gid, storage.NONE)
    assert pak.is_file() and lib.get(gid).files_state != storage.NONE


@pytest.fixture
def places(lib, app_home, tmp_path):
    from pathlib import Path
    Path(app_home).mkdir(parents=True, exist_ok=True)
    return backup.Places(Path(app_home), lib.root, tmp_path / "cache")


@pytest.mark.parametrize("kind", [backup.SETTINGS, backup.COMPLETE])
def test_an_older_backup_drops_no_notes(lib, game, places, tmp_path, monkeypatch, kind):
    """Restoring a backup without old-sounds, over a game whose files are away or are another build."""
    gid, pak, z, build, names = game
    with monkeypatch.context() as m:
        m.setattr(OP, "keep", lambda *a, **k: None)        # as an older PSPURP made it
        info = backup.create_backup(kind, tmp_path / "bk", places)
    storage.free_up(lib, gid, storage.NONE)
    had = [p.name for p in notes(lib, gid)]
    backup.restore(info.path, places, safety_folder=tmp_path / "safety")
    assert had and [p.name for p in notes(lib, gid)] == had


def test_a_complete_backup_over_another_build_keeps_its_note(lib, game, places, tmp_path):
    gid, pak, z, build, names = game
    numbered = pak.read_bytes()
    pak.unlink()
    storage.restore_from_path(lib, gid, z)                 # a build without numbers goes into the backup
    info = backup.create_backup(backup.COMPLETE, tmp_path / "bk", places)
    pak.unlink()
    pak.write_bytes(numbered)
    backup.restore(info.path, places, safety_folder=tmp_path / "safety")
    assert pak.read_bytes() != numbered and len(notes(lib, gid)) == 1
    lib2 = Library(lib.root)
    storage.restore_from_path(lib2, gid, z)
    assert told(pak)[build] == names


def test_a_settings_backup_carries_the_note_to_another_pc(lib, game, places, tmp_path):
    gid, pak, z, build, names = game
    info = backup.create_backup(backup.SETTINGS, tmp_path / "bk", places)
    assert pak.is_file()
    shutil.rmtree(lib.root)
    backup.restore(info.path, places, safety_folder=tmp_path / "safety")
    assert not pak.exists()
    storage.restore_from_path(Library(lib.root), gid, z)
    assert told(pak) == {build: names}


def test_no_or_a_damaged_old_build_still_converts(lib, game):
    gid, pak, z, build, names = game
    fine = sounds(pak)
    huge = struct.pack("<4sII", b"RPK1", 1, 0xFFFFFFF0) + b"\0" * 40
    for damage in (b"RPK2" + b"\xff" * 40, huge, b"x", b"", None):
        pak.unlink()                 # (its bytes are shared with the cache: a new file)
        if damage is not None:
            pak.write_bytes(damage)
        storage.restore_from_path(lib, gid, z)
        assert len(sounds(pak)) == len(fine) and not told(pak)
    assert not (lib.entry_dir(gid) / OP.DIR).exists()


def test_builds_put_into_the_folder_by_hand_count_too(lib, game, tmp_path):
    gid, pak, z, build, names = game
    d = lib.entry_dir(gid) / OP.DIR
    d.mkdir()
    shutil.copyfile(pak, d / "from-the-psp.pak")
    (d / "readme.pak").write_text("no pak")
    pak.unlink()
    storage.restore_from_path(lib, gid, z)
    assert told(pak) == {build: names}


def test_update_and_download_again_give_the_old_build(lib, game, monkeypatch):
    """Every way that puts a new conversion in place of a game: here the itch.io ones."""
    from types import SimpleNamespace
    gid, pak, z, build, names = game
    rec = lib.get(gid)
    rec.itch_url, rec.itch_game_id = "https://x.itch.io/novel", 5
    seen = []

    def fake(client, game, up, library, **k):
        seen.append([p.name for p in OP.current()])
        raise PSPURPError("no net")

    up = SimpleNamespace(id=1, updated_at="", created_at="", filename="n.zip", size=1, build_id=0, ext=".zip")
    monkeypatch.setattr(itch, "download_and_import", fake)
    client = SimpleNamespace(uploads=lambda *a: [up], http=None)
    monkeypatch.setattr(itch, "preferred_upload", lambda *a, **k: up)
    with pytest.raises(PSPURPError, match="no net"):
        storage.redownload(client, lib, gid)
    for name, value in (("is_itch_download", True), ("_uploads", (5, [up], "")), ("available", {}),
                        ("pick_update", (up, "newer")), ("update_info", {"filename": "n.zip"})):
        monkeypatch.setattr(game_updates, name, lambda *a, _v=value, **k: _v)
    with pytest.raises(PSPURPError, match="no net"):
        game_updates.apply_update(client, lib, gid)
    assert seen == [["data.pak"], ["data.pak"]] and OP.current() == []
