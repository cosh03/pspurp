from pathlib import Path

from PIL import Image

from rpg_pocket.core import extensions as X


def _game(tmp_path: Path) -> Path:
    g = tmp_path / "g"
    (g / "Picture").mkdir(parents=True)
    Image.new("P", (8, 8)).save(g / "Picture" / "pal.png")
    return g


def test_paletted_game_needs_nothing(tmp_path):
    g = _game(tmp_path)
    assert X.deep_color_images(g) == []
    assert X.ensure_extensions(g) is False
    assert not (g / "EasyRPG.ini").exists()


def test_rgba_picture_switches_extensions_on(tmp_path):
    g = _game(tmp_path)
    Image.new("RGBA", (16, 16)).save(g / "Picture" / "flashlight-overlay.png")
    assert X.image_bpp(g / "Picture" / "flashlight-overlay.png") == 32
    assert X.ensure_extensions(g) is True
    assert X.extensions_enabled(g)
    assert "[Patch]" in (g / "EasyRPG.ini").read_text()


def test_existing_ini_is_kept(tmp_path):
    g = _game(tmp_path)
    Image.new("RGB", (16, 16)).save(g / "Picture" / "photo.bmp")
    (g / "easyrpg.ini").write_text("[Game]\nEngine=2k3\n\n[Patch]\nManiac=0\nEasyRPG=0\n")
    X.ensure_extensions(g)
    text = (g / "easyrpg.ini").read_text()
    assert "Engine=2k3" in text and "Maniac=0" in text and "EasyRPG=1" in text and "EasyRPG=0" not in text
    assert X.extensions_enabled(g)
