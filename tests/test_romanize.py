"""Titles the PSP's fonts can draw (core/romanize.py, vendored AnyAscii)."""
from pspurp.core import romanize as ro


def test_launcher_font_coverage():
    assert all(ro.launcher_can_draw(c) for c in " ~ ÿé–—‘’“”•…‹›")
    assert not any(ro.launcher_can_draw(c) for c in "\x1f\x7f\x9fŌ€ゆ東한Я💀́")
    assert not ro.needs_display_title("Pokémon – “Café”…") and ro.needs_display_title("ゆめにっき")


def test_display_title_romanises_only_what_the_font_lacks():
    assert ro.display_title("ゆめにっき") == "yumenitki"
    assert ro.display_title("Ib東方") == "Ib DongFang"              # a space where a romanised word meets text
    assert ro.display_title("東方Project 2") == "DongFang Project 2"
    assert ro.display_title("Pokémon – Ōkami") == "Pokémon – Okami"  # Latin-1 kept, Ō inside the word
    assert ro.display_title("Привет  мир") == "Privet mir"
    assert ro.display_title("été") == "été"                # decomposed accents: NFC first
    assert ro.display_title("「夢」　日記") == "[Meng] RiJi"
    assert ro.display_title("​​", "gid") == "gid" and ro.display_title("", "") == "?"


def test_ascii_title_strips_accents_for_the_home_menu():
    assert ro.ascii_title("Pokémon") == "Pokemon"
    assert ro.ascii_title("Café – “Œuvre” …") == 'Cafe - "Oeuvre" ...'
    assert ro.ascii_title("ゆめにっき") == "yumenitki"
    assert ro.ascii_title("​", "x1") == "x1"
    assert all(0x20 <= ord(c) <= 0x7e for c in ro.ascii_title("한국어 💀 Straße ß"))


def test_launcher_safe_keeps_drawable_titles():
    assert ro.launcher_safe("Café   Bar") == "Café   Bar"           # untouched (only romanised ones collapse)
    assert ro.launcher_safe("東方", "g") == "DongFang" and ro.launcher_safe("", "g") == "g"
