"""Library store and the add-game pipeline."""
import json
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from conftest import make_game, make_rtp, needs_ffmpeg
from pspurp.core import names, pbp
from pspurp.core.errors import Cancelled, PSPURPError, UnsupportedGameError
from pspurp.core.importer import fill_rtp_for, import_game
from pspurp.core.jobs import CancelToken
from pspurp.core.library import GameStatus, Library
from pspurp.core.settings import Layout, Settings


def test_folder_names():
    assert names.ascii_folder_name("Space Funeral!") == "SpaceFuneral"
    assert names.ascii_folder_name("ゆめにっき") == "Game"
    assert names.ascii_folder_name("Café del Mar") == "CafeDelMar"
    assert names.readable_folder_name('A<b>:c"/d\\e|f?g*  ...') == "Abcdefg"
    assert names.readable_folder_name("x" * 60) == "x" * 40
    assert names.readable_folder_name("Trailing dots... ") == "Trailing dots"
    assert names.readable_folder_name("ゆめにっき") == "ゆめにっき"
    assert names.dedupe("Ebb", ["ebb"], 24) == "Ebb2"
    assert names.dedupe("Space Funeral", ["Space Funeral", "space funeral 2"], 40) == "Space Funeral 3"


def test_settings_roundtrip(app_home, tmp_path):
    s = Settings.load()
    assert s.layout == Layout.PSPURP and s.check_updates
    s.layout = Layout.PER_GAME
    s.rtp_dir = str(tmp_path)
    s.save()
    s2 = Settings.load()
    assert s2.layout == Layout.PER_GAME and s2.rtp_path == tmp_path
    assert (app_home / "settings.json").exists()


def test_import_folder(lib, game_dir):
    steps = []
    rec = import_game(game_dir, lib, progress=lambda f, m: steps.append((f, m)))
    assert rec.title == "Tiny Quest" and rec.folder == "TinyQuest" and rec.launcher_folder == "Tiny Quest"
    assert rec.disc_id.startswith("PSPU") and len(rec.disc_id) == 9
    assert rec.status == GameStatus.NEEDS_RTP  # no FullPackageFlag and no RTP folder
    assert (lib.game_dir(rec.id) / "RPG_RT.ldb").exists()
    assert not (lib.game_dir(rec.id) / "RPG_RT.exe.old").exists()
    assert Image.open(lib.icon0_path(rec.id)).size == (144, 80)
    assert Image.open(lib.pic1_path(rec.id)).size == (480, 272)
    assert rec.icon_source == "Title/TitleScr.png"
    assert rec.content_hash and rec.size_bytes > 0
    assert steps[-1][0] == 1.0 and all(0 <= f <= 1 or f == -1 for f, _ in steps)
    assert not any(lib.tmp_dir.iterdir())
    # persisted
    lib2 = Library(lib.root)
    assert lib2.get(rec.id).title == "Tiny Quest"


def test_import_excludes_windows_extras_and_keeps_saves_as_backup(lib, game_dir):
    (game_dir / "RPG_RT.exe.old").write_bytes(b"x")
    (game_dir / "Harmony.dll").write_bytes(b"x")
    (game_dir / "Game.r3proj").write_bytes(b"x")
    (game_dir / "[Documents]").mkdir()
    (game_dir / "[Documents]" / "a.txt").write_text("x")
    (game_dir / "Save01.lsd").write_bytes(b"LcfSaveData")
    rec = import_game(game_dir, lib)
    gd = lib.game_dir(rec.id)
    assert not (gd / "Harmony.dll").exists() and not (gd / "Game.r3proj").exists()
    assert not (gd / "[Documents]").exists()
    assert not (gd / "Save01.lsd").exists()
    backups = list(lib.saves_dir(rec.id).iterdir())
    assert len(backups) == 1 and (backups[0] / "Save01.lsd").exists()


def test_import_zip_with_full_package(lib, tmp_path):
    # a real "full package": says so and references only files it has (Hero1/Battle1 would be RTP files)
    g = make_game(tmp_path / "src" / "Zipped", title="Zipped Game", full_package=True, refs=("Own",))
    z = tmp_path / "game.zip"
    with zipfile.ZipFile(z, "w") as zf:
        for p in g.rglob("*"):
            zf.write(p, Path("Zipped") / p.relative_to(g))
    rec = import_game(z, lib)
    assert rec.title == "Zipped Game" and rec.status == GameStatus.READY and rec.source == "game.zip"


def test_import_nested_archive(lib, tmp_path):
    g = make_game(tmp_path / "src" / "Inner", title="Inner", full_package=True)
    inner = tmp_path / "inner.zip"
    with zipfile.ZipFile(inner, "w") as zf:
        for p in g.rglob("*"):
            zf.write(p, Path("Inner") / p.relative_to(g))
    outer = tmp_path / "outer.zip"
    with zipfile.ZipFile(outer, "w") as zf:
        zf.write(inner, "download/inner.zip")
        zf.writestr("download/readme.txt", "hi")
    assert import_game(outer, lib).title == "Inner"


def test_import_unsupported(lib, tmp_path):
    d = tmp_path / "vx"
    d.mkdir()
    (d / "Game.rgss2a").write_bytes(b"")
    with pytest.raises(UnsupportedGameError):
        import_game(d, lib)
    assert lib.games() == []
    assert list((lib.root / "games").iterdir()) == []


def test_import_cancel_leaves_nothing(lib, game_dir):
    t = CancelToken()
    calls = []

    def prog(f, m):
        calls.append(m)
        if len(calls) == 3:
            t.cancel()
    with pytest.raises(Cancelled):
        import_game(game_dir, lib, progress=prog, cancel=t)
    assert lib.games() == [] and list((lib.root / "games").iterdir()) == []


def test_duplicate_titles_get_unique_folders_and_disc_ids(lib, game_dir):
    a = import_game(game_dir, lib)
    b = import_game(game_dir, lib)
    assert a.folder != b.folder and a.launcher_folder != b.launcher_folder and a.disc_id != b.disc_id
    assert b.launcher_folder == "Tiny Quest 2" and b.folder == "TinyQuest2"


@needs_ffmpeg
def test_import_with_rtp(lib, game_dir, tmp_path):
    r = make_rtp(tmp_path / "rtp")
    rec = import_game(game_dir, lib, rtp_dir=r)
    assert rec.status == GameStatus.READY
    assert sorted(rec.rtp_added) == ["CharSet/Hero1.png", "Music/Battle1.wav"]


@needs_ffmpeg
def test_fill_rtp_later(lib, game_dir, tmp_path):
    rec = import_game(game_dir, lib)
    assert rec.status == GameStatus.NEEDS_RTP
    old_hash = rec.content_hash
    rec = fill_rtp_for(lib, rec.id, make_rtp(tmp_path / "rtp"))
    assert rec.status == GameStatus.READY and rec.content_hash != old_hash


def test_edit_title_icon_background_notes(lib, game_dir):
    rec = import_game(game_dir, lib)
    eb1 = lib.eboot_path(rec.id).read_bytes()
    lib.set_title(rec.id, "New Name")
    assert pbp.Pbp.read(lib.eboot_path(rec.id)).sfo.values["TITLE"] == "New Name"
    icon_before = lib.icon0_path(rec.id).read_bytes()
    lib.set_icon(rec.id, "CharSet/Own.png", (0, 0, 48, 32))
    assert lib.icon0_path(rec.id).read_bytes() != icon_before
    assert lib.get(rec.id).icon_box == [0, 0, 48, 32]
    lib.set_background(rec.id, "System/System1.png")
    eb2 = pbp.Pbp.read(lib.eboot_path(rec.id))
    assert eb2.sections["ICON0.PNG"] == lib.icon0_path(rec.id).read_bytes()
    assert eb2.sections["PIC1.PNG"] == lib.pic1_path(rec.id).read_bytes()
    assert eb2.build() != eb1
    lib.set_notes(rec.id, "great")
    assert Library(lib.root).get(rec.id).notes == "great"
    with pytest.raises(PSPURPError):
        lib.set_title(rec.id, "  ")


def test_game_without_title_screen_gets_text_icon(lib, tmp_path):
    g = make_game(tmp_path / "g", title="No Title")
    for p in (g / "Title").iterdir():
        p.unlink()
    rec = import_game(g, lib)
    assert rec.icon_source == "" and Image.open(lib.icon0_path(rec.id)).size == (144, 80)


def test_list_game_images(lib, game_dir):
    from pspurp.core.images import list_game_images
    rec = import_game(game_dir, lib)
    imgs = [p.relative_to(lib.game_dir(rec.id)).as_posix() for p in list_game_images(lib.game_dir(rec.id))]
    assert imgs[0] == "Title/TitleScr.png" and "CharSet/Own.png" in imgs


def test_remove_and_move(lib, game_dir, tmp_path):
    a = import_game(game_dir, lib)
    b = import_game(game_dir, lib)
    lib.remove(a.id)
    assert a.id not in lib and not lib.entry_dir(a.id).exists()
    new = lib.move_to(tmp_path / "moved")
    assert new.get(b.id).title == "Tiny Quest" and new.game_dir(b.id).is_dir()
    assert not lib.root.exists()
    with pytest.raises(PSPURPError):
        new.move_to(new.root / "inside")


def test_move_to_nonempty_refused(lib, tmp_path):
    d = tmp_path / "full"
    d.mkdir()
    (d / "x").write_text("x")
    with pytest.raises(PSPURPError):
        lib.move_to(d)


def test_moved_library_picture_paths_are_remapped(tmp_path):
    import json
    from pspurp.core.library import Library
    root = tmp_path / "lib"
    gdir = root / "games" / "abc123" / "game"
    gdir.mkdir(parents=True)
    (root / "games" / "abc123" / "cover.png").write_bytes(b"x")
    old = str(tmp_path / "old-app" / "Library" / "games" / "abc123" / "cover.png")
    (root / "library.json").write_text(json.dumps({"games": [
        {"id": "abc123", "title": "T", "folder": "T", "launcher_folder": "T", "kind": "Game Boy", "source": "", "added": "", "icon_source": old, "background_source": old}]}))
    lib = Library(root)
    rec = lib.get("abc123")
    assert rec.icon_source == str(root / "games" / "abc123" / "cover.png")
    assert rec.background_source == rec.icon_source


def test_a_library_with_a_swap_under_way_isnt_moved(lib, tmp_path):
    """Its tmp folder holds the only copy of a game's files then; moving doesn't take that along."""
    from pspurp.core import swap_journal
    j = swap_journal.SwapJournal(lib.root, "0badc0de", inside=True)
    with pytest.raises(PSPURPError):
        lib.move_to(tmp_path / "Moved")
    assert j.base.is_dir() and not (tmp_path / "Moved").exists()
    j.commit()
    j.close()
    assert lib.move_to(tmp_path / "Moved").root.is_dir()


def test_moving_the_library_keeps_the_card_mirror_sparse(lib, tmp_path):
    """The mirror's placeholders have the size of the card's files but take no room: they did after a move."""
    from pspurp.core import shadow
    p = lib.root / "psp-shadow/0123/card/PSP/MUSIC/ü long.mp3"
    shadow.write_placeholder(p, "PSP/MUSIC/ü long.mp3", 50_000_000, "ab" * 32, 1_770_000_000)
    save = p.with_name("x.sav")
    save.write_bytes(b"save" * 1000)
    before = p.read_bytes()
    seen = []
    new = lib.move_to(tmp_path / "Moved", progress=lambda f, *_a: seen.append(f))
    q = new.root / p.relative_to(lib.root)
    assert q.read_bytes() == before and q.stat().st_mtime == 1_770_000_000 and not p.exists()
    assert shadow.placeholder_info(q) == {"rel": "PSP/MUSIC/ü long.mp3", "sha": "ab" * 32}
    assert (new.root / save.relative_to(lib.root)).read_bytes() == b"save" * 1000
    assert max(seen) <= 1
    if hasattr(q.stat(), "st_blocks"):
        assert q.stat().st_blocks * 512 < 1_000_000
