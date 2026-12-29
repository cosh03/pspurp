"""Adventure Game Studio: data found in / taken out of the .exe, header (title, resolution, depth), files kept and
dropped, compat notes, PSPURP launcher layout, itch picks."""
import json
import shutil
import struct

import pytest

from conftest import make_fake_engine
from pspurp.core import Layout, import_game, itch, pspurp, sync
from pspurp.core.systems import ags


def _cstr(s: str) -> bytes:
    return s.encode() + b"\0"


def game_dta(title: str = "Jammer", w: int = 320, h: int = 240, depth: int = 4, ver: int = 3060212) -> bytes:
    compiled = b"3.6.2.15"
    out = ags.GAME_SIG + struct.pack("<i", ver) + struct.pack("<i", len(compiled)) + compiled
    out += struct.pack("<i", 0)                                  # capabilities (data version >= 3.4.1)
    base = bytearray(52 + 400 + 256 + 1024 + 16 + 4 + 12)
    base[:len(title)] = title.encode()
    base += struct.pack("<i", depth) + bytes(24) + struct.pack("<iii", 8, w, h) + bytes(256)
    return out + bytes(base)


def clib_v30(assets: dict) -> bytes:
    """A version-30 AGS library (the format AGS 3.5+ writes) holding ``assets``."""
    names = list(assets)

    def header(offsets):
        hd = b"CLIB\x1a" + bytes([30, 0]) + struct.pack("<iI", 0, 1) + _cstr("game.ags") + struct.pack("<I", len(names))
        for n, off in zip(names, offsets):
            hd += _cstr(n) + bytes([0]) + struct.pack("<qq", off, len(assets[n]))
        return hd
    size = len(header([0] * len(names)))
    offs, pos = [], size
    for n in names:
        offs.append(pos)
        pos += len(assets[n])
    return header(offs) + b"".join(assets[n] for n in names)


def fake_exe(lib: bytes, ender: int = 8) -> bytes:
    stub = b"MZ" + bytes(70 * 1024)
    off = struct.pack("<q", len(stub)) if ender == 8 else struct.pack("<i", len(stub))
    return stub + lib + off + ags.TAIL_SIG


LIB = clib_v30({"game28.dta": game_dta(), "room1.crm": b"room data" * 10})


@pytest.mark.parametrize("ender", [8, 4])
def test_data_appended_to_exe_is_found(tmp_path, ender):
    exe = tmp_path / "Jammer.exe"
    exe.write_bytes(fake_exe(LIB, ender))
    info = ags.lib_info(exe)
    assert info is not None and info.offset == 70 * 1024 + 2 and info.version == 30 and info.is_base
    assert exe.read_bytes()[info.offset:info.end] == LIB
    h = ags.read_header(exe, info)
    assert (h.title, h.width, h.height, h.color_depth, h.compiled_with) == ("Jammer", 320, 240, 32, "3.6.2.15")
    (tmp_path / "plain.exe").write_bytes(b"MZ" + bytes(100 * 1024))
    assert ags.lib_info(tmp_path / "plain.exe") is None


def test_windows_build_import_keeps_data_and_vox(tmp_path, lib):
    src = tmp_path / "dl" / "Jammer"
    src.mkdir(parents=True)
    (src / "Jammer.exe").write_bytes(fake_exe(LIB))
    for n in ("audio.vox", "speech.vox", "music.vox", "english.tra", "Buccaneer.001"):
        (src / n).write_bytes(n.encode())
    (src / "acsetup.cfg").write_text("[misc]\ndatafile=Jammer.exe\ntitletext=Jammer\n")
    for n in ("SDL2.dll", "winsetup.exe", "agsfancyfx.dll", "agsblend.dll"):
        (src / n).write_bytes(b"MZ" + bytes(10))
    rec = import_game(src, lib)
    assert rec.system == "ags" and rec.title == "Jammer" and rec.rom == "Jammer.ags"
    g = lib.game_dir(rec.id)
    files = sorted(p.name for p in g.iterdir() if p.is_file())
    assert files == sorted(["Jammer.ags", "audio.vox", "speech.vox", "music.vox", "english.tra", "Buccaneer.001",
                            "acsetup.cfg"])
    assert (g / "Jammer.ags").read_bytes() == LIB
    assert "datafile=Jammer.ags" in (g / "acsetup.cfg").read_text()
    rep = rec.sys.report(g, rec.rom)
    codes = {i.code for i in rep.issues}
    assert {"ags_resolution", "ags_16bit"} <= codes and "ags_size" not in codes


def test_bare_exe_and_unsupported_plugins(tmp_path, lib):
    exe = tmp_path / "Jammer.exe"
    exe.write_bytes(fake_exe(LIB))
    rec = import_game(exe, lib)
    assert rec.system == "ags" and (lib.game_dir(rec.id) / "Jammer.ags").read_bytes() == LIB
    d = tmp_path / "w"
    d.mkdir()
    (d / "agsfancyfx.dll").write_bytes(b"x")
    (d / "AGSteam.dll").write_bytes(b"x")
    assert ags.plugin_dlls(d) == ["agsfancyfx.dll"]


def test_newer_engine_is_refused(tmp_path):
    (tmp_path / "game.ags").write_bytes(clib_v30({"game28.dta": game_dta(ver=4000000)}))
    with pytest.raises(Exception, match="newer than the PSP"):
        ags.AGS.detect(tmp_path)


def test_big_hires_game_notes(tmp_path):
    (tmp_path / "Bear.ags").write_bytes(clib_v30({"game28.dta": game_dta("Bear", 1280, 720)}))
    with open(tmp_path / "speech.vox", "wb") as f:
        f.truncate(ags.HUGE_GAME)
    rep = ags.AGS.report(tmp_path, "Bear.ags")
    sev = {i.code: i.severity.value for i in rep.issues}
    assert sev["ags_resolution"] == "warning" and sev["ags_size"] == "warning"


def test_pspurp_launcher_layout(tmp_path, lib, card, monkeypatch):
    eb = make_fake_engine(tmp_path / "fake-launcher" / "EBOOT.PBP")
    monkeypatch.setattr(pspurp, "launcher_eboot", lambda: eb)
    src = tmp_path / "dl"
    src.mkdir()
    (src / "Jammer.exe").write_bytes(fake_exe(LIB))
    (src / "audio.vox").write_bytes(b"vox")
    rec = import_game(src, lib)
    res = sync.run_sync(sync.plan_sync(lib, card, Layout.PSPURP, [rec.id]))
    assert not res.failed
    base = card / "PSP" / "GAME" / "PSPURP"
    assert (base / "players" / "ags" / "EBOOT.PBP").read_bytes() == ags.AGS.engine_eboot().read_bytes()
    e = json.loads((base / "library" / "index.json").read_text())["games"][0]
    assert e["system"] == "ags" and e["launch"]["eboot"] == "ms0:/PSP/GAME/PSPURP/players/ags/EBOOT.PBP"
    assert e["launch"]["args"] == [f"ms0:/PSP/GAME/PSPURP/games/{e['id']}"]       # argv[1] = the game folder
    gdir = base / "games" / e["id"]
    assert (gdir / "Jammer.ags").is_file() and (gdir / "audio.vox").is_file() and (gdir / "saves").is_dir()
    assert not (gdir / "EBOOT.PBP").exists()
    assert ags.AGS.is_user_file("saves/agssave.001") and ags.AGS.is_user_file("lastrun.log")


def test_per_game_layout_brands_the_player(tmp_path, lib, card):
    src = tmp_path / "dl"
    src.mkdir()
    (src / "Jammer.exe").write_bytes(fake_exe(LIB))
    rec = import_game(src, lib)
    assert not sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [rec.id])).failed
    folders = [d for d in (card / "PSP" / "GAME").iterdir() if (d / "Jammer.ags").is_file()]
    assert len(folders) == 1 and (folders[0] / "EBOOT.PBP").is_file()


def test_itch_source_and_picks():
    assert any(s.system == "ags" and s.path == "made-with-adventure-game-studio" and "tag-ags" in s.extra
               for s in itch.SOURCES)
    U = itch.Upload
    ups = [U(id=1, filename="game-mac.zip", size=9, platforms=["osx"]),
           U(id=2, filename="game-linux.tar.gz", size=9, platforms=["linux"]),
           U(id=3, filename="game-linux.zip", size=9, platforms=["linux"]),
           U(id=4, filename="game-win.zip", size=9, platforms=["windows"]),
           U(id=5, filename="web.zip", size=9, type="html"),
           U(id=6, filename="ost.zip", size=9, type="soundtrack")]
    assert itch.guess_system(ups, ["Adventure Game Studio"]) == "ags"
    assert [u.id for u in itch.pick_uploads(ups, "ags")] == [4, 3, 2, 5]


# ---- PSP card copy: sprites repacked to 16-bit + deflate --------------------------------------------------
SCOM = b"SCOM" + struct.pack("<i", 83) + bytes(4 * 7) + struct.pack("<I", 0xBEEFCAFE)   # empty compiled script


def game_dta_with_flags(flags: bytes, depth: int = 4, views: list = None) -> bytes:
    """Game data up to the sprite flags; with ``views`` ([[[pic, ...] per loop] per view]) also the (empty)
    inventory, cursors, interactions and scripts, then the views."""
    compiled = b"3.6.0.50"
    out = ags.GAME_SIG + struct.pack("<i", 50) + struct.pack("<i", len(compiled)) + compiled + struct.pack("<i", 0)
    base = bytearray(1796 + 2092)
    base[:6] = b"Sprite"
    struct.pack_into("<ii", base, 1760, 1, depth)                # numfonts, colour depth (bytes)
    struct.pack_into("<i", base, 1792, 1)                        # resolution type 320x200
    out += bytes(base) + bytes(110) + bytes(20) + struct.pack("<i", len(flags)) + flags
    if views is None:
        return out
    struct.pack_into("<i", base, 1732, len(views))               # numviews
    struct.pack_into("<i", base, 1796 + 2092 - 4, 1)             # has compiled scripts
    out = out[:-(len(base) + 110 + 20 + 4 + len(flags))] + bytes(base) + bytes(110) + bytes(20)
    out += struct.pack("<i", len(flags)) + flags + SCOM + SCOM + struct.pack("<i", 0)
    for loops in views:
        out += struct.pack("<H", len(loops))
        for frames in loops:
            out += struct.pack("<Hi", len(frames), 0)
            out += b"".join(struct.pack("<i", f) + bytes(24) for f in frames)
    return out + b"characters..."


def sprite_file_v11(sprites: list) -> bytes:
    """Uncompressed v11 sprite file; ``sprites`` = [None | (w, h, [ARGB ints])]."""
    out = struct.pack("<h", 11) + b" Sprite File " + bytes([0]) + struct.pack("<ii", 1234, len(sprites) - 1)
    for s in sprites:
        if s is None:
            out += b"\0\0"
            continue
        w, h, px = s
        out += bytes([4, 0]) + struct.pack("<hh", w, h) + struct.pack(f"<{len(px)}I", *px)
    return out


def test_sprites_repacked_for_the_card(tmp_path, lib, card, monkeypatch):
    import zlib
    from pspurp.core.systems import ags_repack
    monkeypatch.setattr(ags_repack, "MIN_SPRITE_FILE", 0)
    opaque = [0xFFFF0000, 0xFF00FF00, 0xFF0000FF, 0x00FF00FF]        # red, green, blue, magenta key
    # alpha sprite with only a few semi-transparent pixels (antialiased edges): 16-bit, >=128 opaque, <128 cut
    edges = [0x80FFFFFF, 0x7FFFFFFF, 0x00000000, 0xFF102030] + [0xFF102030] * 12
    soft = [0x80FFFFFF, 0x7FFFFFFF, 0x00000000, 0xFF102030]   # mostly semi-transparent: 32-bit as ARGB4444 (0x40)
    spr = sprite_file_v11([(32, 32, opaque * 256), None, (32, 32, edges * 64), (32, 32, soft * 256)])
    src = tmp_path / "dl"
    src.mkdir()
    (src / "Sprite.ags").write_bytes(clib_v30({"game28.dta": game_dta_with_flags(bytes([0, 0, 0x10, 0x10])),
                                               "acsprset.spr": spr * 1}))
    rec = import_game(src, lib)
    gdir = lib.game_dir(rec.id)
    assert (gdir / "Sprite.ags").read_bytes() == (src / "Sprite.ags").read_bytes()      # library keeps the original
    cards = ags.AGS.card_sources(gdir)
    assert "Sprite.ags" in cards
    packed = cards["Sprite.ags"][0].read_bytes()
    toc = {e[0]: e for e in ags.read_toc(cards["Sprite.ags"][0])}
    assert set(toc) == {"game28.dta", "acsprset.spr", "sprindex.dat"}
    s = packed[toc["acsprset.spr"][2]:][:toc["acsprset.spr"][3]]
    assert struct.unpack_from("<h", s, 0)[0] == 12 and struct.unpack_from("<ii", s, 16) == (1234, 3)
    idx = packed[toc["sprindex.dat"][2]:][:toc["sprindex.dat"][3]]
    assert idx[:8] == b"SPRINDEX" and struct.unpack_from("<iiii", idx, 8) == (11, 1234, 3, 4)
    offs = struct.unpack_from("<4q", idx, 24 + 8 + 8)          # after the header, widths and heights
    assert offs[1] == 0 and offs[0] == 28

    def pixels(off, want_bpp=2, want_fmt=0):
        bpp, fmt, palc, comp, w, h = struct.unpack_from("<BBBBhh", s, off)
        n = struct.unpack_from("<I", s, off + 8)[0]
        data = s[off + 12:off + 12 + n]
        assert (bpp, fmt, w, h) == (want_bpp, want_fmt, 32, 32) and comp == 3
        if fmt == ags_repack.SPR_FMT_ARGB4444:
            return struct.unpack("<4H", zlib.decompress(data)[:8])
        return struct.unpack("<4H" if bpp == 2 else "<4I", zlib.decompress(data)[:4 * bpp])
    assert pixels(offs[0]) == (0xF800, 0x07E0, 0x001F, 0xF81F)
    assert pixels(offs[2]) == (0xFFFF, 0xF81F, 0xF81F, 0x1106)
    assert pixels(offs[3], 4, ags_repack.SPR_FMT_ARGB4444) == (0x8FFF, 0x7FFF, 0x0000, 0xF123)
    res = sync.run_sync(sync.plan_sync(lib, card, Layout.PER_GAME, [rec.id]))
    assert not res.failed
    on_card = [d / "Sprite.ags" for d in (card / "PSP" / "GAME").iterdir() if (d / "Sprite.ags").is_file()]
    assert len(on_card) == 1 and on_card[0].read_bytes() == packed


def test_sync_never_removes_the_saves_folder(tmp_path):
    """Deleting replaced game files prunes the folders they emptied, but never the player's saves/ (AGS will not
    create it again and would fall back to saving next to the game)."""
    g = tmp_path / "game"
    (g / "saves").mkdir(parents=True)
    (g / "data").mkdir()
    (g / "data" / "old.bin").write_bytes(b"x")
    (g / "agssave.023").write_bytes(b"save")
    sync._delete_managed(g, ["data/old.bin", "saves/agssave.001", "agssave.023"], system="ags")
    assert not (g / "data").exists()
    assert (g / "saves").is_dir() and (g / "agssave.023").is_file()
    assert ags.AGS.is_user_file("lastrun.1.log") and ags.AGS.is_user_file("playersettings.dat")


def _packed_game(tmp_path, lib, monkeypatch):
    from pspurp.core.systems import ags_repack
    monkeypatch.setattr(ags_repack, "MIN_SPRITE_FILE", 0)
    opaque = [0xFFFF0000, 0xFF00FF00, 0xFF0000FF, 0x00FF00FF]
    spr = sprite_file_v11([(32, 32, opaque * 256)] * 4)
    src = tmp_path / "dl"
    src.mkdir()
    (src / "Game.ags").write_bytes(clib_v30({"game28.dta": game_dta_with_flags(bytes(4)), "acsprset.spr": spr}))
    rec = import_game(src, lib)
    return rec, lib.game_dir(rec.id)


def test_stale_card_copy_is_rebuilt_never_the_original(tmp_path, lib, card, monkeypatch):
    """A card copy from an older REPACK_VERSION is made again when a sync is planned; the plan copies the
    packed file, not the library's original."""
    from pspurp.core.systems import ags_repack
    rec, gdir = _packed_game(tmp_path, lib, monkeypatch)
    cd = ags_repack.card_dir(gdir)
    assert "Game.ags" in ags_repack.card_files(gdir)
    meta = json.loads((cd / ags_repack.CARD_META).read_text())
    meta["Game.ags"]["version"] = ags_repack.REPACK_VERSION - 1          # made by an older app
    (cd / ags_repack.CARD_META).write_text(json.dumps(meta))
    assert ags_repack.card_files(gdir) == {} and ags_repack.stale_card_copies(gdir) == ["Game.ags"]
    plan = sync.plan_sync(lib, card, Layout.PER_GAME, [rec.id])
    assert not plan.warnings
    packed = ags_repack.card_files(gdir)["Game.ags"]
    act = next(a for a in plan.actions if a.game_id == rec.id)
    assert act.copy["Game.ags"].src == packed[0] and act.copy["Game.ags"].size == packed[1]


def test_failed_card_copy_leaves_the_game_out_with_a_warning(tmp_path, lib, card, monkeypatch):
    from pspurp.core.systems import ags_repack
    rec, gdir = _packed_game(tmp_path, lib, monkeypatch)
    for p in ags_repack.card_dir(gdir).iterdir():
        p.unlink()

    def broken(*_a, **_k):
        raise ags_repack.RepackError("sprite file version 13 not supported")
    monkeypatch.setattr(ags_repack, "repack_library", broken)
    plan = sync.plan_sync(lib, card, Layout.PER_GAME, [rec.id])
    assert not any(a.game_id == rec.id for a in plan.actions)
    assert len(plan.warnings) == 1 and "Game.ags" in plan.warnings[0] and "not supported" in plan.warnings[0]
    # decided for this file and version: not tried again on every plan
    assert ags_repack.stale_card_copies(gdir) == []


def test_card_copy_read_order_and_big_animation_frames(tmp_path):
    """Every 32-bit game gets a card copy; records follow the view loops (ids kept by the index); frames of big
    animation loops (as the player detects them) are stored as ARGB4444 even above 200K pixels, other big
    soft-alpha sprites keep 32-bit."""
    import zlib
    from pspurp.core.systems import ags_repack
    big = lambda c: (640, 400, [0x80000000 | c] * (640 * 400))            # soft alpha: all half transparent
    sprites = [(32, 32, [0xFF102030] * 1024), big(0x112233), big(0x445566), big(0x778899), big(0xAABBCC),
               big(0xDDEEFF), None]
    views = [[[3, 1, 4, 2], [0, 0]]]
    dta = game_dta_with_flags(bytes([0, 0x10, 0x10, 0x10, 0x10, 0x10, 0]), views=views)
    assert ags_repack.read_views(dta) == views
    src = tmp_path / "Game.ags"
    src.write_bytes(clib_v30({"game28.dta": dta, "acsprset.spr": sprite_file_v11(sprites)}))
    assert ags_repack._wants_card_copy(src)                              # small, but 32-bit
    small16 = tmp_path / "G16.ags"
    small16.write_bytes(clib_v30({"game28.dta": game_dta_with_flags(bytes(1), depth=2),
                                  "acsprset.spr": sprite_file_v11([(32, 32, [0xFF102030] * 1024)])}))
    assert not ags_repack._wants_card_copy(small16)
    dst = tmp_path / "card.ags"
    ags_repack.repack_library(src, dst)
    packed = dst.read_bytes()
    toc = {e[0]: e for e in ags.read_toc(dst)}
    s = packed[toc["acsprset.spr"][2]:][:toc["acsprset.spr"][3]]
    idx = packed[toc["sprindex.dat"][2]:][:toc["sprindex.dat"][3]]
    n = 7
    offs = struct.unpack_from(f"<{n}q", idx, 24 + 4 * n)
    assert offs[3] < offs[1] < offs[4] < offs[2] < offs[0] < offs[5] and offs[6] == 0

    def rec(k):
        bpp, fmt, palc, comp, w, h = struct.unpack_from("<BBBBhh", s, offs[k])
        n = struct.unpack_from("<I", s, offs[k] + 8)[0]
        px = zlib.decompress(s[offs[k] + 12:offs[k] + 12 + n]) if comp == 3 else s[offs[k] + 12:offs[k] + 12 + n]
        return bpp, fmt, w, h, px[:4]
    assert rec(0)[:4] == (2, 0, 32, 32)
    for k, c in zip((1, 2, 3, 4), (0x112233, 0x445566, 0x778899, 0xAABBCC)):
        r, g, b = c >> 20 & 15, c >> 12 & 15, c >> 4 & 15     # the player's texture: ABGR4444, swizzled
        assert rec(k) == (4, ags_repack.SPR_FMT_ABGR4444_SWZ, 640, 400, struct.pack("<2H", *[0x8000 | b << 8 | g << 4 | r] * 2))
    assert rec(5) == (4, 0, 640, 400, struct.pack("<I", 0x80DDEEFF))


def test_rgb565_exact_matches_player_conversion():
    """Small 32-bit games: the card copy holds what the player's ConvertBitmap32To16 (keep_mask) makes: plain
    truncation, the whole pixel 0x00FF00FF -> mask, other colours landing on the mask -> 0xF83F."""
    import random
    from pspurp.core.systems import ags_repack
    rnd = random.Random(7)
    px = [0x00FF00FF, 0xFFFF00FF, 0x00F803F8, 0x12FB02FF, 0xFFFFFFFF, 0, 0xFF070307, 0x00FF04FF]
    px += [rnd.getrandbits(32) for _ in range(4096 - len(px))]

    def ref(c):
        if c == 0x00FF00FF:
            return 0xF81F
        o = ((c >> 16 & 0xFF) >> 3) << 11 | ((c >> 8 & 0xFF) >> 2) << 5 | (c & 0xFF) >> 3
        return 0xF83F if o == 0xF81F else o
    out = struct.unpack("<4096H", ags_repack.to_rgb565_exact(struct.pack("<4096I", *px), 64, 64))
    assert list(out) == [ref(c) for c in px]


def test_small_32bit_game_card_copy_is_exact(tmp_path):
    """A 32-bit game with a small sprite file: hard-edged alpha sprites stay 32-bit and gradients are not
    dithered (exactly the player's own load conversion)."""
    import zlib
    from pspurp.core.systems import ags_repack
    grad = [0xFF000000 | (x * 4 + y) << 16 | x << 8 | y for y in range(32) for x in range(32)]
    hard = [0xFF102030 if (x + y) & 1 else 0 for y in range(32) for x in range(32)]
    src = tmp_path / "Game.ags"
    src.write_bytes(clib_v30({"game28.dta": game_dta_with_flags(bytes([0, 0x10])),
                              "acsprset.spr": sprite_file_v11([(32, 32, grad), (32, 32, hard)])}))
    info = ags_repack.repack_library(src, tmp_path / "card.ags")
    assert info["exact"]
    dst = tmp_path / "card.ags"
    packed = dst.read_bytes()
    toc = {e[0]: e for e in ags.read_toc(dst)}
    s = packed[toc["acsprset.spr"][2]:][:toc["acsprset.spr"][3]]
    idx = packed[toc["sprindex.dat"][2]:][:toc["sprindex.dat"][3]]
    offs = struct.unpack_from("<2q", idx, 24 + 4 * 2)

    def rec(k):
        bpp, fmt, palc, comp, w, h = struct.unpack_from("<BBBBhh", s, offs[k])
        n = struct.unpack_from("<I", s, offs[k] + 8)[0]
        px = zlib.decompress(s[offs[k] + 12:offs[k] + 12 + n]) if comp == 3 else s[offs[k] + 12:offs[k] + 12 + n]
        return bpp, fmt, px
    assert rec(0) == (2, 0, ags_repack.to_rgb565_exact(struct.pack("<1024I", *grad), 32, 32))
    assert rec(1) == (4, 0, struct.pack("<1024I", *hard))


def test_abgr4444_swizzle_layout():
    """Texture-layout frames: texel (x, y) of a w x h sprite sits where the player's swz_put puts it."""
    import random
    from pspurp.core.systems import ags_repack
    rnd = random.Random(3)
    w, h = 21, 13
    px = [rnd.getrandbits(32) | 0x10000000 for _ in range(w * h)]
    q4 = lambda v: (v * 15 + 127) // 255                # nearest of the 16 levels the player expands (n * 0x11)
    out = ags_repack.to_abgr4444_swz(struct.pack(f"<{w * h}I", *px), w, h)
    sw, sh = 24, 16
    assert len(out) == sw * sh * 2
    rb = sw * 2
    for y in range(h):
        for x in range(w):
            c = px[y * w + x]
            a, r, g, b = (q4(c >> s & 0xFF) for s in (24, 16, 8, 0))
            o = (y & ~7) * rb + (x * 2 // 16) * 128 + (y & 7) * 16 + (x * 2) % 16
            assert struct.unpack_from("<H", out, o)[0] == (a << 12 | b << 8 | g << 4 | r if a else 0)


def test_4444_frames_take_the_nearest_level():
    """4444 card sprites keep the nearest of the 16 levels the player expands (n * 0x11), not the top nibble:
    a smooth dark fog of greys 13..17 truncated to 0 / 17 showed black contours (Winter's Night view 242)."""
    from pspurp.core.systems import ags_repack
    px = [0xFF0F0F0F, 0xFF111111, 0xF80D0D0D, 0x7F888888, 0x08FFFFFF, 0x09FFFFFF, 0xFFFFFFFF, 0x00FF00FF]
    want = [0xF111, 0xF111, 0xF111, 0x7888, 0x0000, 0x1FFF, 0xFFFF, 0x0000]   # ARGB4444
    out = struct.unpack("<8H", ags_repack.to_argb4444(struct.pack("<8I", *px), 8, 1))
    assert list(out) == want
    swz = struct.unpack("<8H", ags_repack.to_abgr4444_swz(struct.pack("<8I", *px), 8, 1)[:16])
    assert list(swz) == [(v & 0xF000) | (v & 0xF) << 8 | (v & 0xF0) | (v >> 8 & 0xF) for v in want]   # ABGR


def clib_v6(assets: dict, shift: int = 20) -> bytes:
    """A version-6 single-file library (AGS 2.x tools; still seen as audio.vox): name-shift byte, 13-byte names."""
    names = list(assets)
    hd = b"CLIB\x1a" + bytes([6, shift & 0xFF, 0]) + struct.pack("<H", len(names)) + bytes(13)
    for n in names:
        hd += bytes((b + shift) & 0xFF for b in n.encode()).ljust(13, b"\0")[:13]
    hd += b"".join(struct.pack("<I", len(assets[n])) for n in names) + bytes(2 * len(names))
    return hd + b"".join(assets[n] for n in names)


@pytest.mark.parametrize("shift", [0, 1, 0x7F, 0x80, 0xC8, 0xFF])
def test_v6_names_and_offsets(tmp_path, shift):
    files = {"au000001.ogg": b"OggS" + bytes(30), "thirteen_ch.x": b"MThd" + bytes(9), "s.wav": b"RIFF"}
    p = tmp_path / "audio.vox"
    p.write_bytes(clib_v6(files, shift))
    toc = ags.read_toc(p)
    assert [e[0] for e in toc] == list(files)
    data = p.read_bytes()
    assert [data[o:o + s] for _n, _part, o, s in toc] == list(files.values())


def test_v6_in_exe_and_damaged_v6(tmp_path):
    files = {"a.ogg": b"OggS" + bytes(20), "b.ogg": b"OggS" + bytes(8)}
    exe = tmp_path / "Game.exe"
    exe.write_bytes(fake_exe(clib_v6(files), ender=4))
    info = ags.lib_info(exe)
    toc = ags.read_toc(exe, info)
    data = exe.read_bytes()
    assert [data[info.offset + o:info.offset + o + s] for _n, _p, o, s in toc] == list(files.values())
    trunc = tmp_path / "t.vox"
    trunc.write_bytes(clib_v6(files)[:12])                      # header cut inside the password
    assert ags.read_toc(trunc) is None
    big = bytearray(clib_v6(files))
    struct.pack_into("<I", big, 10 + 13 + 2 * 13, 10 ** 9)      # first size far past the end of the file
    (tmp_path / "big.vox").write_bytes(bytes(big))
    assert ags.read_toc(tmp_path / "big.vox") is None
    short = clib_v6(files)[:-3]                                  # last asset cut short
    (tmp_path / "short.vox").write_bytes(short)
    assert ags.read_toc(tmp_path / "short.vox") is None


def test_v30_asset_past_the_end_is_damaged(tmp_path):
    p = tmp_path / "game.ags"
    p.write_bytes(LIB[:-5])
    assert ags.read_toc(p) is None


def test_v6_main_library_header(tmp_path):
    """A game in a v6 library now gets its header read: AGS 2.5+ data versions run, older ones are refused (the
    engine refuses below 2.5 too: kMGFErr_FormatVersionTooOld)."""
    ok = tmp_path / "ok.ags"
    ok.write_bytes(clib_v6({"ac2game.dta": game_dta("Oldie", 320, 200)}))
    h = ags.read_header(ok)
    assert h is not None and (h.title, h.width, h.height) == ("Oldie", 320, 200) and ags.unsupported_reason(h) is None
    old = tmp_path / "old.ags"
    old.write_bytes(clib_v6({"ac2game.dta": game_dta("Ancient", ver=12)}))
    h = ags.read_header(old)
    assert h is not None and h.data_version == 12 and "can't run" in ags.unsupported_reason(h)


def test_midi_of_the_main_library_is_synced_as_a_file(tmp_path, lib, card, monkeypatch):
    """The sound made from a MIDI clip in the main library exists only for the card: the plan copies it there."""
    from pspurp.core.systems import ags_audio
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg missing")
    monkeypatch.setattr(ags_audio.ags_midi, "available", lambda: True)
    monkeypatch.setattr(ags_audio.ags_midi, "render", lambda d, loop, *limits: b"\x10\x20\x10\x20" * 44100)
    src = tmp_path / "dl"
    src.mkdir()
    (src / "Game.ags").write_bytes(clib_v30({"game28.dta": game_dta(), "music1.mid": b"MThd" + bytes(20)}))
    rec = import_game(src, lib)
    assert set(ags_audio.card_files(lib.game_dir(rec.id))) == {"music1.mid"}
    plan = sync.plan_sync(lib, card, Layout.PER_GAME, [rec.id])
    act = next(a for a in plan.actions if a.game_id == rec.id)
    src, size, _sha = ags_audio.card_files(lib.game_dir(rec.id))["music1.mid"]
    assert act.copy["music1.mid"].src == src and act.copy["music1.mid"].size == size
