from pspurp.core import names


def test_psp_storable_matches_hardware():
    # Street PSP over the link, 2026-12-10: these were created / refused by the PSP's FAT driver
    for ok in ("ascii.txt", "för.txt", "café é.txt", "ひらがな.txt"):
        assert names.psp_storable("PSP/GAME/x/" + ok)
    for bad in ("f排 x.txt", "Minuit ﾐ.txt", "日本語.txt", "Music/OFF - Minuit Ó fond la caisse.wav"):
        assert not names.psp_storable(bad)


def test_sync_leaves_out_unstorable_names():
    from pspurp.core import sync
    files = {"game/main.lua": 1, "game/libs/README (Konfliktkopia f排 Simon).md": 2, "Music/för.wav": 3}
    kept, dropped = sync.drop_unstorable(files)
    assert kept == {"game/main.lua": 1, "Music/för.wav": 3}
    assert dropped == ["game/libs/README (Konfliktkopia f排 Simon).md"]
    assert sync.drop_unstorable({"a": 1})[0] == {"a": 1}
