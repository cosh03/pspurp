"""core/card_usage: what fills the memory stick (PSPURP games / PSPURP / saves / other) and the #81 list."""
from pspurp.core.card_usage import (GAMES, OTHER, SAVES, SYSTEM, K_HOMEBREW, K_ISO, K_MEDIA, K_PLUGIN, K_SAVEDATA,
                                    classify, other_key, pspurp_part, removal_plan)
from pspurp.core.cardfs import FileInfo

MB = 1024 * 1024


def e(size, mtime=1.7e9):
    return [size, mtime, "", True]


SHADOW = {
    "PSP/GAME/PSPURP/EBOOT.PBP": e(2 * MB),
    "PSP/GAME/PSPURP/players/easyrpg/EBOOT.PBP": e(6 * MB),
    "PSP/GAME/PSPURP/games/yume/data.pak": e(40 * MB),
    "PSP/GAME/PSPURP/games/yume/saves/Save01.lsd": e(10_000),
    "PSP/GAME/CAT_Ports/PSPURP/games/ib/Map0001.lmu": e(1 * MB),     # an install inside a category folder
    "PSP/PSPURP/home.txt": e(40),
    "PSP/GAME/RetroArch/EBOOT.PBP": e(3 * MB),
    "PSP/GAME/CWCHEAT/EBOOT.PBP": e(3 * MB),
    "PSP/GAME/CWCHEAT/db/cheat.db": e(1 * MB),
    "PSP/GAME/ARK_Loader/EBOOT.PBP": e(2 * MB),
    "PSP/GAME/CAT_Tools/TempAR/EBOOT.PBP": e(2 * MB),
    "PSP/SAVEDATA/ULUS10391/DATA.BIN": e(1 * MB),
    "PSP/SAVEDATA/NPJH50021/DATA.BIN": e(1 * MB),
    "PSP/SAVEDATA/ARK_01234/SETTINGS.TXT": e(100),
    "PSP/MUSIC/a.mp3": e(5 * MB),
    "PSP/MUSIC/b/c.mp3": e(4 * MB),
    "PSP/SYSTEM/BROWSER/x": e(10),
    "SEPLUGINS/PLUGINS.TXT": e(50),
}


def test_pspurp_parts():
    assert pspurp_part("PSP/GAME/PSPURP/games/yume/data.pak") == GAMES
    assert pspurp_part("PSP/GAME/pspurp/games/yume/saves/a") == SAVES        # any case
    assert pspurp_part("PSP/GAME/CAT_Ports/PSPURP/games/ib/x") == GAMES
    assert pspurp_part("PSP/GAME/PSPURP/players/x/EBOOT.PBP") == SYSTEM
    assert pspurp_part("PSP/PSPURP/home.txt") == SYSTEM
    assert pspurp_part("PSP/GAME/RetroArch/cores/x.PBP") == SYSTEM
    assert pspurp_part("PSP/GAME/RetroArchX/EBOOT.PBP") == ""
    assert pspurp_part("PSP/GAME/CWCHEAT/EBOOT.PBP") == ""


def test_classify_sums_and_items():
    u = classify(SHADOW, {"ISO/Persona.iso": FileInfo(1200 * MB, 1.6e9),     # a CardFS manifest of ISO/
                          "PSP/MUSIC/a.mp3": e(999 * MB)})     # duplicate path: the first listing wins
    assert u.games == 41 * MB and u.saves == 10_000
    assert u.system == 2 * MB + 6 * MB + 40 + 3 * MB
    by = {i.path: i for i in u.items}
    assert u.other == sum(i.size_bytes for i in u.items)
    assert u.items[0].path == "ISO/Persona.iso" and u.items[0].kind == K_ISO
    assert by["PSP/MUSIC"].kind == K_MEDIA and by["PSP/MUSIC"].size_bytes == 9 * MB
    assert by["PSP/GAME/CWCHEAT"].kind == K_HOMEBREW and by["PSP/GAME/CWCHEAT"].files == 2
    assert by["PSP/GAME/CAT_Tools/TempAR"].label == "TempAR (in Tools)"
    sd = by["PSP/SAVEDATA"]
    assert sd.kind == K_SAVEDATA and sd.note.startswith("2 games") and not sd.protected
    # firmware / CFW: listed, protected
    for p in ("SEPLUGINS", "PSP/GAME/ARK_Loader", "PSP/SAVEDATA/ARK_01234", "PSP/SYSTEM"):
        assert by[p].protected, p
    assert by["SEPLUGINS"].kind == K_PLUGIN
    assert u.removable_bytes() == u.other - sum(by[p].size_bytes for p in
                                                ("SEPLUGINS", "PSP/GAME/ARK_Loader", "PSP/SAVEDATA/ARK_01234",
                                                 "PSP/SYSTEM"))



def test_cfw_folder_names_are_general():
    for name in ("ARK_Loader", "ARK-4", "ark", "FasterARK", "CustomIPL", "ARK4_cIPL", "PROUPDATE"):
        assert other_key(f"PSP/GAME/{name}/EBOOT.PBP")[3], name
    for name in ("PARKOUR", "Arkanoid", "CWCHEAT"):
        assert not other_key(f"PSP/GAME/{name}/EBOOT.PBP")[3], name


def test_removal_plan_skips_protected_and_lists_folders_deepest_first():
    u = classify(SHADOW)
    files, dirs = removal_plan(u.items, ["PSP/GAME/CWCHEAT", "PSP/SAVEDATA", "SEPLUGINS", "PSP/MUSIC", "nope"])
    assert "PSP/GAME/CWCHEAT/db/cheat.db" in files and "PSP/SAVEDATA/ULUS10391/DATA.BIN" in files
    assert not any(f.startswith("SEPLUGINS") or "ARK_01234" in f for f in files)
    assert dirs.index("PSP/GAME/CWCHEAT/db") < dirs.index("PSP/GAME/CWCHEAT")
    assert "PSP/SAVEDATA" not in dirs and "PSP/SAVEDATA/ULUS10391" in dirs
    assert "PSP/MUSIC/b" in dirs and "PSP/MUSIC" not in dirs and "PSP/GAME" not in dirs   # XMB folders stay
