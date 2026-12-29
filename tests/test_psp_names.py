from pspurp.core import names


def test_psp_storable_matches_hardware():
    # Street PSP over the link, 2026-12-10: created / refused by the PSP's FAT driver as UTF-8 bytes
    for ok in ("ascii.txt", "för.txt", "café é.txt", "ひらがな.txt"):
        assert names.psp_storable("PSP/GAME/x/" + ok) and names.psp_storable(ok, sjis=False)
    for utf8_bad in ("f排 x.txt", "Minuit ﾐ.txt", "日本語.txt"):
        assert not names.psp_storable(utf8_bad, sjis=False)
        assert names.psp_storable(utf8_bad)                     # #94: they go as Shift-JIS bytes instead
    for alias in ("Music/OFF - Minuit Ó fond la caisse.wav", "café日本語.txt", "Ó fond.txt"):
        assert not names.psp_storable(alias, sjis=False)
        assert names.psp_storable(alias)                        # an ASCII stand-in (form 3)
    for bad in ("Ó fond\ufffd.txt", "\udc83.txt", "弓" * 60):
        assert not names.psp_storable(bad)


def test_names_without_a_shift_jis_form_get_an_ascii_stand_in(tmp_path):
    # GitHub issue #1 (Yume Nikki): Shift-JIS trail bytes 0x5C / 0x7C; these ten files were left out of every sync.
    # The same pairs are in the player's builds/psp/tests/psp_names_test.cpp.
    pairs = {"スポット.xyz": "~u30b930dd30c330c8~.xyz", "2003弓.png": "2003~u5f13~.png", "十.txt": "~u5341~.txt",
             "FCカーソル１.WAV": "FC~u30ab30fc30bd30ebff11~.WAV", "所持金表示用.xyz": "~u6240630191d18868793a7528~.xyz",
             "Ó fond": "~u00d3~ fond", "café日本語": "caf~u00e965e5672c8a9e~", "纊": "~u7e8a~", "😀.png": "~ud83dde00~.png"}
    for name, alias in pairs.items():
        assert names.psp_bytes(name) == alias.encode() and names.fat_name(name) == alias, name
        assert names.from_psp_bytes(alias.encode()) == name and names.psp_name(alias) == name
        assert names.psp_name(alias.upper()).lower() == name.lower()        # an 8.3 name listed in capitals
        assert names.link_bytes(f"ms0:/G/{name}") == f"ms0:/G/{alias}".encode()
        assert not names.psp_storable(name, sjis=False) and names.real_name("a/" + alias) == "a/" + name
        assert not names.psp_storable(alias)            # a file really called that: it would read back as ``name``
    # not stand-ins: names the other forms cover, broken or split blocks, a separator inside, plain ASCII with "~"
    for plain in ("~u65e5672c~", "~u5341~~u5341~", "~u534~", "~ud83d~", "~u002f5341~", "~u0041~", "PROGRA~1", "~u~"):
        assert names.from_psp_bytes(plain.encode()) == plain and names.psp_name(plain) == plain
    fs = cardfs.MountedCardFS(tmp_path)
    rel = f"{GAME}/Picture/スポット.xyz"
    assert fs.push_batch([cardfs.PushItem(rel, b"s")]).ok
    assert (tmp_path / GAME / "Picture/~u30b930dd30c330c8~.xyz").read_bytes() == b"s"
    assert rel in fs.manifest("PSP") and fs.read_bytes(rel) == b"s" and fs.foreign_names == []
    assert card_names.has_fat_names(tmp_path / GAME) and card_names.scan(tmp_path) == []
    # a copy off the stick (import_from_card) has the real names again
    out = card_names.copy_psp_named(tmp_path / GAME, tmp_path / "pc")
    assert (out / "Picture/スポット.xyz").read_bytes() == b"s"
    assert fs.delete_batch([rel]).ok and rel not in fs.manifest("PSP")


def test_import_takes_stand_ins_back_and_loses_no_file(tmp_path):
    # a game folder copied off the stick by hand; one that holds both names keeps both files (only 十.wav syncs)
    from pspurp.core import importer, sync
    src = tmp_path / "src"
    for rel, data in {"Sound/~u5f13~1.wav": b"bow", "Sound/~u5341~.wav": b"literal", "Sound/十.wav": b"ten"}.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_bytes(data)
    importer._copy_game(src, tmp_path / "dst", lambda *a: None, None)
    got = {p.name: p.read_bytes() for p in (tmp_path / "dst/Sound").iterdir()}
    assert got == {"弓1.wav": b"bow", "~u5341~.wav": b"literal", "十.wav": b"ten"}
    assert sync.drop_unstorable({"Sound/" + n: 1 for n in got})[1] == ["Sound/~u5341~.wav"]
    # two spellings of one name: both files are kept
    src = tmp_path / "two/~u5341~"
    src.mkdir(parents=True)
    (src / "弓.wav").write_bytes(b"a")
    (src / "~u5f13~.wav").write_bytes(b"b")
    importer._copy_game(src.parent, tmp_path / "dst2", lambda *a: None, None)
    assert sorted(p.read_bytes() for p in (tmp_path / "dst2").rglob("*.wav")) == [b"a", b"b"]


def test_a_computers_copy_next_to_a_stand_in_is_called_spare(tmp_path):
    # PSPURP 0.5.8 wrote "弓.wav" as itself; a sync now writes the stand-in beside it
    g = tmp_path / GAME
    g.mkdir(parents=True)
    for n in ("弓.wav", "~u5f13~.wav", "十.wav"):
        (g / n).write_bytes(b"x")
    fixes = {f.old.rsplit("/", 1)[-1]: f for f in card_names.apply(tmp_path, card_names.scan(tmp_path))}
    assert set(fixes) == {"弓.wav", "十.wav"} and all((g / n).exists() for n in fixes)
    assert fixes["弓.wav"].stand_in == "~u5f13~.wav" and "spare" in fixes["弓.wav"].result
    assert not fixes["十.wav"].stand_in and "can't" in fixes["十.wav"].result
    assert card_names.summary(list(fixes.values())).endswith("0 can be renamed, 1 can't be stored on the PSP, "
                                                             "1 spare (the PSP uses another copy)")


def test_link_and_usb_storage_agree_on_stand_ins(tmp_path):
    card = tmp_path / "card"
    (card / "PSP/GAME").mkdir(parents=True)
    t, link = _fake_link(card)
    try:
        assert link.push_batch([cardfs.PushItem(f"{GAME}/表/弓1.wav", b"L")]).ok
        usb = cardfs.MountedCardFS(card)
        assert usb.read_bytes(f"{GAME}/表/弓1.wav") == b"L"
        assert usb.push_batch([cardfs.PushItem(f"{GAME}/表/ポーン.WAV", b"U")]).ok
        got = link.manifest("PSP/GAME/G")
        assert {f"{GAME}/表/弓1.wav", f"{GAME}/表/ポーン.WAV"} <= set(got) and set(got) == set(usb.manifest("PSP/GAME/G"))
        assert link.read_bytes(f"{GAME}/表/ポーン.WAV") == b"U"
    finally:
        t.close()


def test_sync_leaves_out_unstorable_names():
    from pspurp.core import sync
    files = {"game/main.lua": 1, "game/libs/README (Konfliktkopia f排 Simon).md": 2, "Music/för.wav": 3,
             "Music/OFF - Minuit Ó fond.wav": 4}
    kept, dropped = sync.drop_unstorable(files, sjis=False)       # a LÖVE game: its engine opens UTF-8 names only
    assert kept == {"game/main.lua": 1, "Music/för.wav": 3}
    assert dropped == ["Music/OFF - Minuit Ó fond.wav", "game/libs/README (Konfliktkopia f排 Simon).md"]
    kept, dropped = sync.drop_unstorable(files)                    # EasyRPG: Shift-JIS names and stand-ins too
    assert dropped == [] and len(kept) == 4
    assert sync.drop_unstorable({"a": 1})[0] == {"a": 1}


# ---- #94: names as a computer sees them on the stick (USB storage) vs what PSP programs open ---------------------
import json  # noqa: E402

import pytest  # noqa: E402

from pspurp.core import card_names, cardfs  # noqa: E402

GAME = "PSP/GAME/G"


def test_fat_name_is_the_utf8_bytes_read_as_shift_jis():
    assert names.fat_name("café.wav") == "cafﾃｩ.wav"
    assert names.fat_name("ひらがな.txt") == "縺ｲ繧峨′縺ｪ.txt"
    assert names.fat_name("Save01.lsd") == "Save01.lsd"
    for s in ("café é.txt", "för.txt", "ひらがな.txt", "a~b-c_d.txt"):
        assert names.psp_name(names.fat_name(s)) == s
    assert names.psp_name("café.wav") is None                         # a computer's own name: no PSP program opens it
    assert names.psp_name("ひらがな.txt") is None                       # its PSP name is the UTF-8 form
    assert names.fat_rel("Music/café.wav") == "Music/cafﾃｩ.wav" and names.fat_rel("x/Ó fond") == "x/~u00d3~ fond"
    assert names.psp_rel("Music/cafﾃｩ.wav") == "Music/café.wav" and names.psp_rel("Music/café.wav") is None
    assert names.repaired_name("café.wav") == "cafﾃｩ.wav"
    assert names.repaired_name("cafﾃｩ.wav") is None and names.repaired_name("Ó fond.txt") is None
    assert names.repaired_name("ひらがな.txt") == "縺ｲ繧峨′縺ｪ.txt"


def test_names_without_a_utf8_form_go_as_shift_jis():
    # #94: kanji / kana whose UTF-8 the PSP refuses are passed as their Shift-JIS bytes: on the stick they have their
    # real name, the link sends those bytes, the EasyRPG player converts them (player psp_names.cpp)
    cases = {"日本語": b"\x93\xfa\x96{\x8c\xea", "カナ.txt": b"\x83J\x83i.txt", "ゲーム.dat": b"\x83Q\x81[\x83\x80.dat",
             "ｶﾅ半角.txt": b"\xb6\xc5\x94\xbc\x8ap.txt", "f排 x": b"f\x94r x"}
    for name, raw in cases.items():
        assert names.psp_bytes(name) == raw, name
        assert names.fat_name(name) == name and names.psp_name(name) == name          # the real name on the stick
        assert names.from_psp_bytes(raw) == name and not names.link_unopenable(name)
    # UTF-8 first: what every engine opens (unchanged for names the PSP took before #94)
    assert names.psp_bytes("café/ひらがな") == "café/ひらがな".encode()
    assert names.psp_bytes("データ/セーブ.bin") == "データ".encode("cp932") + b"/" + "セーブ.bin".encode("cp932")
    assert names.psp_bytes("ファイル.png") == "ファイル.png".encode()        # mixed: each part its own form
    # neither form (a character outside Shift-JIS next to bytes that aren't Shift-JIS as UTF-8; 纊: an extension kanji,
    # two cp932 codes; 十 (8F 5C), 構 (8D 5C): a "\\" trail byte the link refuses): an ASCII stand-in
    for other in ("Ó fond", "café日本語", "\ue000漢", "纊", "十.txt", "構"):
        assert names.psp_bytes(other).isascii() and names.fat_name(other).startswith(("~u", "caf~u"))
    assert names.psp_bytes("弓" * 60) is None and names.fat_name("弓" * 60) is None       # too long for one
    # "ひらがな" as Shift-JIS (a computer wrote it as itself): its PSP name is the UTF-8 form, so no program opens these
    assert names.link_unopenable(names.from_psp_bytes("ひらがな".encode("cp932")))
    assert names.link_bytes("ms0:/PSP/GAME/日本語/a.txt") == b"ms0:/PSP/GAME/\x93\xfa\x96{\x8c\xea/a.txt"
    assert names.link_bytes("ms0:/x/Ó\ufffd") == "ms0:/x/Ó\ufffd".encode()  # the PSP refuses it, as before


def test_mounted_card_writes_the_psp_name_and_reads_it_back(tmp_path):
    fs = cardfs.MountedCardFS(tmp_path)
    r = fs.push_batch([cardfs.PushItem(f"{GAME}/Music/café.wav", b"c"),
                       cardfs.PushItem(f"{GAME}/ひらがな/a.txt", b"h"),
                       cardfs.PushItem(f"{GAME}/plain.txt", b"p")])
    assert r.ok
    g = tmp_path / GAME
    assert (g / "Music/cafﾃｩ.wav").read_bytes() == b"c" and not (g / "Music/café.wav").exists()
    assert (g / "縺ｲ繧峨′縺ｪ/a.txt").read_bytes() == b"h"
    m = fs.manifest("PSP")
    assert {f"{GAME}/Music/café.wav", f"{GAME}/ひらがな/a.txt", f"{GAME}/plain.txt"} <= set(m)
    assert fs.read_bytes(f"{GAME}/Music/café.wav") == b"c" and fs.stat(f"{GAME}/Music/café.wav").size == 1
    assert fs.foreign_names == []
    # a computer's own copy is out of the PSP's reach: not in the listing, reported; deleting still takes it
    (g / "Music/naïve.wav").write_bytes(b"n")
    m = fs.manifest("PSP")
    assert f"{GAME}/Music/naïve.wav" not in m and fs.foreign_names == [f"{GAME}/Music/naïve.wav"]
    assert fs.stat(f"{GAME}/Music/naïve.wav") is None
    assert fs.delete_batch([f"{GAME}/Music/naïve.wav", f"{GAME}/Music/café.wav"]).ok
    assert not any((g / "Music").iterdir())
    fs.rmdirs([f"{GAME}/Music"])
    assert not (g / "Music").exists()
    fs.rename(f"{GAME}/plain.txt", f"{GAME}/été.txt")
    assert (g / names.fat_name("été.txt")).read_bytes() == b"p"


def _fake_link(card, fat_names=True):
    from pspurp.core import psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    fake = FakePsp(card)
    fake.fat_names = fat_names
    t = pt.PspTransfer.connect(fake.connector)
    return t, cardfs.link_cardfs(t)


def test_link_and_usb_storage_agree_on_names(tmp_path):
    # the link passes UTF-8 to the PSP, whose FAT driver stores it as Shift-JIS: a file written over the link reads
    # back under the same name in USB storage mode, and the other way round
    card = tmp_path / "card"
    (card / "PSP/GAME").mkdir(parents=True)
    t, link = _fake_link(card)
    try:
        assert link.push_batch([cardfs.PushItem(f"{GAME}/Music/café.wav", b"L")]).ok
        assert (card / GAME / "Music/cafﾃｩ.wav").read_bytes() == b"L"
        usb = cardfs.MountedCardFS(card)
        assert usb.read_bytes(f"{GAME}/Music/café.wav") == b"L"
        assert usb.push_batch([cardfs.PushItem(f"{GAME}/Music/ひらがな.wav", b"U")]).ok
        got = link.manifest("PSP/GAME/G")
        assert {f"{GAME}/Music/café.wav", f"{GAME}/Music/ひらがな.wav"} <= set(got)
        assert link.read_bytes(f"{GAME}/Music/ひらがな.wav") == b"U"
        assert set(usb.manifest("PSP/GAME/G")) == set(got)
        # #94: kanji go as Shift-JIS bytes and have their real name on the stick, both ways
        assert link.push_batch([cardfs.PushItem(f"{GAME}/漢字/カナ.txt", b"K")]).ok
        assert (card / GAME / "漢字/カナ.txt").read_bytes() == b"K"
        assert usb.read_bytes(f"{GAME}/漢字/カナ.txt") == b"K"
        assert usb.push_batch([cardfs.PushItem(f"{GAME}/日本語/ｶﾅ半角.txt", b"J")]).ok
        assert (card / GAME / "日本語/ｶﾅ半角.txt").read_bytes() == b"J"
        got = link.manifest("PSP/GAME/G")
        assert {f"{GAME}/漢字/カナ.txt", f"{GAME}/日本語/ｶﾅ半角.txt"} <= set(got)
        assert link.read_bytes(f"{GAME}/日本語/ｶﾅ半角.txt") == b"J" and link.foreign_names == []
        assert set(usb.manifest("PSP/GAME/G")) == set(got)
    finally:
        t.close()


def _bad_card(root):
    """A stick a computer wrote to as itself (an older PSPURP in USB storage mode, a file manager)."""
    g = root / GAME
    (g / "Music").mkdir(parents=True)
    (g / "Music/café.wav").write_bytes(b"cafe")                 # fixable file
    (g / "Music/Ó fond.wav").write_bytes(b"jp")                   # the PSP can't hold this name at all
    (g / "Thé").mkdir()
    (g / "Thé/ré.txt").write_bytes(b"re")                        # fixable file in a fixable folder
    (g / "Save01.lsd").write_bytes(b"save")                      # fine already
    (g / "Music/cafﾃｩ.mid").write_bytes(b"ok")                  # fine already (written by the PSP)
    return g


def test_scan_lists_names_and_apply_renames_them(tmp_path):
    g = _bad_card(tmp_path)
    fixes = card_names.scan(tmp_path)
    by = {f.old: f for f in fixes}
    assert set(by) == {f"{GAME}/Music/café.wav", f"{GAME}/Music/Ó fond.wav", f"{GAME}/Thé", f"{GAME}/Thé/ré.txt"}
    assert by[f"{GAME}/Music/café.wav"].new == f"{GAME}/Music/cafﾃｩ.wav"
    assert by[f"{GAME}/Thé/ré.txt"].new == f"{GAME}/{names.fat_name('Thé')}/{names.fat_name('ré.txt')}"
    assert by[f"{GAME}/Thé"].is_dir and not by[f"{GAME}/Music/Ó fond.wav"].fixable
    assert "3 can be renamed, 1 can't" in card_names.summary(fixes)
    before = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == before   # scan is a dry run
    card_names.apply(tmp_path, fixes)
    assert by[f"{GAME}/Music/café.wav"].result == "renamed" and by[f"{GAME}/Thé"].result == "renamed"
    assert by[f"{GAME}/Music/Ó fond.wav"].result.startswith("skipped")
    fs = cardfs.MountedCardFS(tmp_path)
    m = fs.manifest("PSP")
    assert fs.read_bytes(f"{GAME}/Music/café.wav") == b"cafe" and fs.read_bytes(f"{GAME}/Thé/ré.txt") == b"re"
    assert f"{GAME}/Save01.lsd" in m and f"{GAME}/Music/café.mid" in m
    assert fs.foreign_names == [f"{GAME}/Music/Ó fond.wav"]                   # left as it was
    assert [f.old for f in card_names.scan(tmp_path)] == [f"{GAME}/Music/Ó fond.wav"]


def test_apply_when_the_right_name_exists_already(tmp_path):
    g = tmp_path / GAME
    (g / "Thé").mkdir(parents=True)
    (g / "same.txt").write_bytes(b"x")
    fixed = g / names.fat_name("Thé")
    fixed.mkdir()
    (g / "é.txt").write_bytes(b"same")                     # a later sync put the right one back: duplicate
    (g / names.fat_name("é.txt")).write_bytes(b"same")
    (g / "è.txt").write_bytes(b"mine")                     # differs: kept for the user
    (g / names.fat_name("è.txt")).write_bytes(b"other")
    (g / "Thé/a.txt").write_bytes(b"a")                    # folder: merged into the right one
    (g / "Thé/b.txt").write_bytes(b"b")
    (fixed / "b.txt").write_bytes(b"b")
    res = {f.old.rsplit("/", 1)[-1]: f.result for f in card_names.apply(tmp_path, card_names.scan(tmp_path))}
    assert res == {"é.txt": "duplicate removed", "è.txt": res["è.txt"], "Thé": "merged"}
    assert res["è.txt"].startswith("kept") and (g / "è.txt").read_bytes() == b"mine"
    assert not (g / "é.txt").exists() and not (g / "Thé").exists()
    assert (fixed / "a.txt").read_bytes() == b"a" and (fixed / "b.txt").read_bytes() == b"b"


def test_on_stick_finds_the_psp_name_or_the_written_one(tmp_path):
    (tmp_path / "Music").mkdir()
    (tmp_path / "Music/cafﾃｩ.wav").write_bytes(b"1")
    assert card_names.on_stick(tmp_path, "Music/café.wav") == tmp_path / "Music/cafﾃｩ.wav"
    (tmp_path / "Music/thé.wav").write_bytes(b"2")         # a local mirror (shadow) or a computer's own copy
    assert card_names.on_stick(tmp_path, "Music/thé.wav") == tmp_path / "Music/thé.wav"
    assert card_names.on_stick(tmp_path, "new/é") == tmp_path / "new" / names.fat_name("é")


def test_cli_names_dry_run_then_apply(tmp_path, capsys):
    from pspurp.core import cli
    _bad_card(tmp_path)
    opener = lambda card, link, write=True: cli.open_mounted(tmp_path, write)  # noqa: E731
    code = cli.main(["names", "--json"], opener=opener)
    d = json.loads(capsys.readouterr().out)
    assert code == 0 and not d["applied"] and len(d["names"]) == 4
    assert (tmp_path / GAME / "Music/café.wav").exists()                 # dry run: nothing renamed
    code = cli.main(["names", "--apply", "--force"], opener=opener)
    out = capsys.readouterr().out
    assert code == 0 and "[renamed]" in out and "can't be stored" in out
    assert (tmp_path / GAME / "Music/cafﾃｩ.wav").read_bytes() == b"cafe"


def test_cli_names_needs_usb_storage(tmp_path, capsys):
    from pspurp.core import cli
    t, link = _fake_link(tmp_path)
    try:
        op = lambda card, link_, write=True: cli.Conn(link, "link", "PSP (link)", "x")  # noqa: E731
        assert cli.main(["names"], opener=op) == cli.EXIT_ERR
        assert "USB drive" in capsys.readouterr().err
    finally:
        t.close()


def test_python_m_pspurp_names_runs_the_command_line(tmp_path):
    # "pspurp names" must not start the window: __main__ dispatches every cli command (cli.COMMANDS)
    import os
    import subprocess
    import sys
    from pathlib import Path
    from pspurp.core import cli
    sub = next(a for a in cli.build_parser()._actions if a.dest == "cmd")
    assert set(sub.choices) == set(cli.COMMANDS)
    _bad_card(tmp_path)
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONPATH=str(Path(__file__).resolve().parents[1]),
               HOME=str(tmp_path / "home"))
    r = subprocess.run([sys.executable, "-m", "pspurp", "names", "--json", "--card", str(tmp_path)],
                       capture_output=True, text=True, timeout=60, env=env, cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    assert len(json.loads(r.stdout)["names"]) == 4


def test_bytes_python_cp932_takes_but_the_psp_refuses():
    # HW 2026-12-11: "ゲーム" (UTF-8 ends in 0xA0 -> U+F8F0 in Python's cp932) can't be opened on the PSP as UTF-8;
    # #94: it goes as Shift-JIS instead
    for s in ("x\u0080y", "😀.png", "\uf8f0.txt"):
        assert not names.psp_storable(s, sjis=False) and names.fat_name(s).startswith(("~u", "x~u")), s
    assert not names.psp_storable("ゲーム.txt", sjis=False)
    assert names.fat_name("ゲーム.txt") == "ゲーム.txt" and names.psp_name("\uf8f0") is None
    assert names.repaired_name("ゲーム.txt") is None                 # a computer's "ゲーム" is the PSP's name already
    assert names.fat_name("café") == "cafﾃｩ"                      # unchanged for what the PSP takes
    from pspurp.core import sync
    assert sync.drop_unstorable({"Music/ゲーム.wav": 1, "a": 2}) == ({"Music/ゲーム.wav": 1, "a": 2}, [])
    assert sync.drop_unstorable({"Music/ゲーム.wav": 1, "a": 2}, sjis=False)[1] == ["Music/ゲーム.wav"]


def test_link_unopenable_and_unstorable_pushes_fail(tmp_path):
    assert names.link_unopenable("PSP/GAME/G/��.txt") and names.link_unopenable("PSP/GAME/G/na?ve.wav")
    assert not names.link_unopenable("PSP/GAME/G/café.wav")
    fs = cardfs.MountedCardFS(tmp_path)
    bad = "弓" * 60 + ".txt"
    r = fs.push_batch([cardfs.PushItem(f"{GAME}/{bad}", b"j"), cardfs.PushItem(f"{GAME}/ok.txt", b"o")])
    assert r.done == [f"{GAME}/ok.txt"] and "can't store" in r.failed[f"{GAME}/{bad}"]
    assert not (tmp_path / GAME / bad).exists()


def test_save_backup_off_a_mounted_stick_takes_the_psp_names(tmp_path, monkeypatch):
    # #94: a save kept under a non-ASCII sub-folder ("ひらがな/…") is "<fat name>/…" on a mounted stick; its backup in
    # the library uses the PSP's name, a shadow mirror's labels stay as they are
    from types import SimpleNamespace
    from pspurp.core import card_names, names, saves
    from pspurp.core.library import Library
    from pspurp.core.shadow import ShadowCard
    lib = Library(tmp_path / "lib")
    monkeypatch.setattr(lib, "get", lambda gid: None)
    monkeypatch.setattr(lib, "saves_dir", lambda gid: tmp_path / "lib" / "saves" / gid)
    for root in (tmp_path / "stick", ShadowCard(tmp_path / "shadow").card_root):
        label = names.fat_name("ひらがな") + "/" + names.fat_name("café.sav")
        f = root / "PSP" / "GAME" / "G" / label
        f.parent.mkdir(parents=True)
        f.write_bytes(b"s")
        cg = SimpleNamespace(path=root / "PSP" / "GAME" / "G", save_files=lambda f=f, label=label: [SimpleNamespace(path=f, label=label)])
        monkeypatch.setattr(saves, "_card_game", lambda lib_, gid, cr, cg=cg: cg)
        b = saves.backup_saves(lib, "g-" + root.name, root)
        want = "ひらがな/café.sav" if card_names.is_stick(root) else label
        assert b.files == [want], (root, b.files)
    assert card_names.is_stick(tmp_path / "stick") and not card_names.is_stick(tmp_path / "shadow" / "card" / "PSP")
    assert card_names.psp_rel_of("a/" + names.fat_name("é") + "/naïve") == "a/é/naïve"
