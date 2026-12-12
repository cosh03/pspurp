"""PSPURP's own files on the stick (core/self_files.py): which they are and their write order."""
from pspurp.core import self_files as sf


def test_rank():
    assert sf.rank("ms0:/PSP/GAME/PSPURPLINK/pspurp_link.prx") == sf.RANK_LINK
    assert sf.rank("psp/game/pspurplink/link.ini") == sf.RANK_LINK
    assert sf.rank("PSP/GAME/PSPURP/EBOOT.PBP") == sf.RANK_LAUNCHER
    assert sf.rank("PSP/GAME/CAT_Tools/PSPURP/kernel_functions.prx") == sf.RANK_LAUNCHER
    assert sf.rank("PSP/PSPURP/pending/EBOOT.PBP") == sf.RANK_LAUNCHER     # waiting for the running launcher
    assert sf.rank("SEPLUGINS/pspurp_menu.prx") == sf.RANK_MENU
    assert sf.rank("SEPLUGINS/VSH.TXT") == sf.RANK_MENU_LIST
    assert sf.RANK_LINK < sf.RANK_LAUNCHER < sf.RANK_MENU < sf.RANK_MENU_LIST
    for other in ("PSP/GAME/PSPURP/games/x/EBOOT.PBP", "PSP/GAME/PSPURP/pspurp.json", "PSP/GAME/PSPURP/players/a.prx",
                  "PSP/GAME/HOMEBREW/EBOOT.PBP", "PSP/PSPURP/pending/pspurp.json", "SEPLUGINS/other.prx",
                  "PSP/GAME/PSPURPLINKX/a"):
        assert sf.rank(other) == 0 and not sf.is_self(other), other
