"""PSPURP inside an XMB category folder (PSP/GAME/CAT_<name>/PSPURP): detection, ms0:/ paths, the move."""
import json
from pathlib import Path

import pytest

from conftest import make_fake_engine
from pspurp.core import Layout, cardfs, import_game, pspurp, sync
from pspurp.core.errors import CardError
from pspurp.core.sync_core import item_key

TU = Layout.PSPURP


@pytest.fixture
def launcher(tmp_path, monkeypatch):
    eb = make_fake_engine(tmp_path / "fake-launcher" / "EBOOT.PBP")
    monkeypatch.setattr(pspurp, "launcher_eboot", lambda: eb)
    return eb


def _install(card: Path, rel: str) -> Path:
    d = card / "PSP" / "GAME" / rel
    (d / "games").mkdir(parents=True)
    (d / "EBOOT.PBP").write_bytes(b"\0PBP")
    return d


def test_category_names():
    assert pspurp.category_name("Ports") == "CAT_Ports"
    assert pspurp.category_name("cat_Homebrew") == "CAT_Homebrew"
    assert pspurp.category_name("  My/Games:* ") == "CAT_MyGames"
    assert pspurp.category_name("CAT_") == "" and pspurp.category_name("  ") == ""
    assert len(pspurp.category_name("x" * 80)) == 32
    assert pspurp.is_category("CAT_Ports") and pspurp.is_category("cat_x")
    assert not pspurp.is_category("CAT_") and not pspurp.is_category("Ports")


def test_split_install():
    assert pspurp.split_install("PSP/GAME/PSPURP/games/a") == ["games", "a"]
    assert pspurp.split_install("ms0:/PSP/GAME/CAT_Ports/PSPURP/games/a/x") == ["games", "a", "x"]
    assert pspurp.split_install("PSP/GAME/cat_ports/pspurp") == []
    assert pspurp.split_install("PSP/GAME/Ports/PSPURP/games/a") is None       # not a category folder
    assert pspurp.split_install("PSP/GAME/PSPURPLINK/x") is None
    assert pspurp.split_install("PSP/GAME/CAT_Ports/Other/x") is None
    assert pspurp.install_prefix("PSP/GAME/CAT_Ports/PSPURP/games/a") == "PSP/GAME/CAT_Ports/PSPURP"


def test_detection_order(card):
    assert pspurp.find_install(card) is None
    assert pspurp.install_rel(card) == "PSPURP"
    (card / "PSP" / "GAME" / "CAT_Ports" / "PSPURP").mkdir(parents=True)    # an empty folder isn't an install
    (card / "PSP" / "GAME" / "CAT_Empty").mkdir()
    assert pspurp.find_install(card) is None
    assert pspurp.list_categories(card) == ["CAT_Empty", "CAT_Ports"]
    # the owner's choice for this stick counts while nothing is installed
    (card / "PSP" / "PSPURP.JSON").write_text(json.dumps({"install_dir": "CAT_Empty/PSPURP"}))
    assert pspurp.install_rel(card) == "CAT_Empty/PSPURP"
    # a manually moved install is found (and wins over the choice)
    (card / "PSP" / "GAME" / "CAT_Ports" / "PSPURP" / "pspurp.json").write_text("{}")
    assert pspurp.install_rel(card) == "CAT_Ports/PSPURP"
    assert pspurp.card_dir(card) == card / "PSP" / "GAME" / "CAT_Ports" / "PSPURP"
    assert pspurp.ms0_base() == "ms0:/PSP/GAME/CAT_Ports/PSPURP"
    assert pspurp.games_dir(card) == card / "PSP" / "GAME" / "CAT_Ports" / "PSPURP" / "games"
    # a top-level PSPURP folder always counts (as before)
    (card / "PSP" / "GAME" / "PSPURP").mkdir()
    assert pspurp.install_rel(card) == "PSPURP"
    # junk in the choice is ignored
    (card / "PSP" / "GAME" / "PSPURP").rmdir()
    (card / "PSP" / "GAME" / "CAT_Ports" / "PSPURP" / "pspurp.json").unlink()
    (card / "PSP" / "PSPURP.JSON").write_text(json.dumps({"install_dir": "../../x/PSPURP"}))
    assert pspurp.install_rel(card) == "PSPURP"


def test_launch_paths_name_the_category(card):
    _install(card, "CAT_Ports/PSPURP")
    pspurp.card_dir(card)
    e = pspurp.launch_entry("rpgmaker", "abc")
    assert e["eboot"] == "ms0:/PSP/GAME/CAT_Ports/PSPURP/players/easyrpg/EBOOT.PBP"
    assert e["args"] == ["ms0:/PSP/GAME/CAT_Ports/PSPURP/games/abc"]
    assert pspurp.saves_hint("ags", "abc") == "ms0:/PSP/GAME/CAT_Ports/PSPURP/games/abc/saves"
    assert pspurp.launch_entry("gba", "g", "x.gba")["args"] == ["ms0:/PSP/GAME/CAT_Ports/PSPURP/games/g/x.gba"]
    with pspurp.installed_at("PSPURP"):
        assert pspurp.ms0_game("abc") == "ms0:/PSP/GAME/PSPURP/games/abc"
    assert pspurp.ms0_game("abc") == "ms0:/PSP/GAME/CAT_Ports/PSPURP/games/abc"


def test_move_to_a_category_and_back(card):
    base = _install(card, "PSPURP")
    (base / "games" / "abc").mkdir()
    (base / "games" / "abc" / "Save01.lsd").write_bytes(b"save")
    (base / "library").mkdir()
    idx = {"version": 1, "games": [{"id": "abc", "launch": {
        "eboot": "ms0:/PSP/GAME/PSPURP/players/easyrpg/EBOOT.PBP", "argv0": "ms0:/PSP/GAME/PSPURP/players/easyrpg/EBOOT.PBP",
        "args": ["ms0:/PSP/GAME/PSPURP/games/abc"]}, "saves_hint": "ms0:/PSP/GAME/PSPURP/games/abc/Save01.lsd",
        "title": "ms0:/PSP/GAME/PSPURPX stays"}]}
    (base / "library" / "index.json").write_text(json.dumps(idx))
    (card / "PSP" / "PSPURP.JSON").write_text(json.dumps({"psp": {"model": "slim"}}))

    assert pspurp.move_install(card, "CAT_Ports") == "CAT_Ports/PSPURP"
    new = card / "PSP" / "GAME" / "CAT_Ports" / "PSPURP"
    assert not base.exists() and (new / "games" / "abc" / "Save01.lsd").read_bytes() == b"save"
    e = json.loads((new / "library" / "index.json").read_text())["games"][0]
    assert e["launch"]["eboot"] == "ms0:/PSP/GAME/CAT_Ports/PSPURP/players/easyrpg/EBOOT.PBP"
    assert e["launch"]["args"] == ["ms0:/PSP/GAME/CAT_Ports/PSPURP/games/abc"]
    assert e["saves_hint"] == "ms0:/PSP/GAME/CAT_Ports/PSPURP/games/abc/Save01.lsd"
    assert e["title"] == "ms0:/PSP/GAME/PSPURPX stays"
    assert (card / "PSP" / "PSPURP" / "home.txt").read_text() == "ms0:/PSP/GAME/CAT_Ports/PSPURP\n"
    prefs = json.loads((card / "PSP" / "PSPURP.JSON").read_text())
    assert prefs == {"psp": {"model": "slim"}, "install_dir": "CAT_Ports/PSPURP"}      # other prefs kept
    assert pspurp.install_rel(card) == "CAT_Ports/PSPURP" and pspurp.ms0_base().endswith("CAT_Ports/PSPURP")

    # back to the top level: the empty category folder goes too
    assert pspurp.move_install(card, "") == "PSPURP"
    assert (base / "games" / "abc" / "Save01.lsd").is_file() and not (card / "PSP" / "GAME" / "CAT_Ports").exists()
    assert (card / "PSP" / "PSPURP" / "home.txt").read_text() == "ms0:/PSP/GAME/PSPURP\n"
    e = json.loads((base / "library" / "index.json").read_text())["games"][0]
    assert e["launch"]["args"] == ["ms0:/PSP/GAME/PSPURP/games/abc"]


def test_move_keeps_other_category_contents_and_refuses_clashes(card):
    _install(card, "PSPURP")
    other = card / "PSP" / "GAME" / "CAT_Ports" / "Doom"
    other.mkdir(parents=True)
    pspurp.move_install(card, "CAT_Ports")
    pspurp.move_install(card, "")
    assert other.is_dir()                       # a category folder with other games stays
    (card / "PSP" / "GAME" / "CAT_Old" / "PSPURP").mkdir(parents=True)
    with pytest.raises(CardError, match="already"):
        pspurp.move_install(card, "CAT_Old")
    assert (card / "PSP" / "GAME" / "PSPURP" / "EBOOT.PBP").is_file()
    with pytest.raises(CardError):
        pspurp.move_install(card, "Ports")


def test_move_without_an_install_only_remembers(card):
    assert pspurp.move_install(card, "CAT_New") == "CAT_New/PSPURP"
    assert pspurp.install_rel(card) == "CAT_New/PSPURP"
    assert pspurp.card_dir(card) == card / "PSP" / "GAME" / "CAT_New" / "PSPURP"


def test_home_txt_keeps_the_device(card):
    _install(card, "PSPURP")
    (card / "PSP" / "PSPURP").mkdir()
    (card / "PSP" / "PSPURP" / "home.txt").write_text("ef0:/PSP/GAME/PSPURP\n")
    pspurp.move_install(card, "CAT_Go")
    assert (card / "PSP" / "PSPURP" / "home.txt").read_text() == "ef0:/PSP/GAME/CAT_Go/PSPURP\n"


def test_labels_and_pending_keys_in_a_category(tmp_path):
    cardfs.TITLE_OF = None
    g = "ms0:/PSP/GAME/CAT_Ports/PSPURP/games"
    assert cardfs.batch_label([f"{g}/a/x", f"{g}/b/y"]) == "2 games"
    assert cardfs.batch_label(["ms0:/PSP/GAME/CAT_Ports/PSPURP/players/love/EBOOT.PBP"]) == "PSPURP players"

    class Sh:
        def path(self, rel):
            return tmp_path / rel
    folder = tmp_path / "PSP/GAME/CAT_Ports/PSPURP/games/a"
    folder.mkdir(parents=True)
    (folder / sync.MANIFEST).write_text(json.dumps({"game_id": "gid"}))
    assert item_key(Sh(), "PSP/GAME/CAT_Ports/PSPURP/games/a/Save01.lsd") == "save:gid"
    assert item_key(Sh(), "PSP/GAME/CAT_Ports/PSPURP/players/x/EBOOT.PBP") == "players"


def test_sync_into_a_category_install(lib, card, game_dir, launcher):
    """A card whose PSPURP sits in CAT_Ports: the sync writes there and the game list names that place."""
    rec = import_game(game_dir, lib)
    (card / "PSP" / "PSPURP.JSON").write_text(json.dumps({"install_dir": "CAT_Ports/PSPURP"}))
    res = sync.run_sync(sync.plan_sync(lib, card, TU, [rec.id], []))
    assert not res.failed, res.failed
    base = card / "PSP" / "GAME" / "CAT_Ports" / "PSPURP"
    assert (base / "EBOOT.PBP").is_file() and not (card / "PSP" / "GAME" / "PSPURP").exists()
    gid = pspurp.card_id(rec.id)
    assert (base / "games" / gid / "RPG_RT.ldb").is_file()
    e = json.loads((base / "library" / "index.json").read_text())["games"][0]
    assert e["launch"]["args"] == [f"ms0:/PSP/GAME/CAT_Ports/PSPURP/games/{gid}"]
    assert e["launch"]["eboot"] == "ms0:/PSP/GAME/CAT_Ports/PSPURP/players/easyrpg/EBOOT.PBP"
    assert [cg.game_id for cg in sync.scan_card(card)] == [rec.id]
    # moved back to the top level: the next sync keeps using it (no second copy) and the game list follows
    pspurp.move_install(card, "")
    res = sync.run_sync(sync.plan_sync(lib, card, TU, [rec.id], []))
    assert not res.failed, res.failed
    assert not (card / "PSP" / "GAME" / "CAT_Ports").exists()
    top = card / "PSP" / "GAME" / "PSPURP"
    assert [cg.path.parent.parent for cg in sync.scan_card(card)] == [top]
    e = json.loads((top / "library" / "index.json").read_text())["games"][0]
    assert e["launch"]["args"] == [f"ms0:/PSP/GAME/PSPURP/games/{gid}"]


def test_hub_moves_over_usb_after_a_link_request(lib, card, game_dir, launcher):
    """Over the link the move waits for USB drive mode (the PSP can't move a folder into another one), then runs
    on the mounted stick; the card is read again and nothing needs copying."""
    from pspurp.core.pending import ConnState, PendingChanges
    from pspurp.core.settings import Settings
    from test_pending import FakeLink, hello
    rec = import_game(game_dir, lib)
    assert not sync.run_sync(sync.plan_sync(lib, card, TU, [rec.id], [])).failed
    s = Settings()
    s.layout = TU
    s.home_menu = None
    m = PendingChanges(lib, s)
    try:
        m.link_connected(cardfs.LinkCardFS(FakeLink(card)), hello())
        assert m.wait_idle()
        assert m.install_location() == ("PSPURP", [])
        assert m.request_install_move("CAT_Ports") == "usb"
        assert (card / "PSP/GAME/PSPURP/EBOOT.PBP").is_file()          # nothing moved over the link
        m.link_disconnected()
        m.usb_connected(card, "STICK")
        assert m.wait_idle(60)
        assert m.connection.state == ConnState.USB_STORAGE
        base = card / "PSP/GAME/CAT_Ports/PSPURP"
        assert (base / "EBOOT.PBP").is_file() and not (card / "PSP/GAME/PSPURP").exists()
        assert "CAT_Ports" in m.install_note
        assert m.install_location() == ("CAT_Ports/PSPURP", ["CAT_Ports"])
        assert not [i for i in m.items() if i.key == f"game:{rec.id}"]   # the game is where it should be
        # straight on USB drive mode: moves at once
        assert m.request_install_move("") == ""
        assert m.wait_idle(60)
        assert (card / "PSP/GAME/PSPURP/EBOOT.PBP").is_file() and m.install_location()[0] == "PSPURP"
    finally:
        m.close()


def test_hub_page_install_picker(qapp, qtbot, monkeypatch):
    from pspurp.ui.psp_hub import PspHubPage
    from pspurp.ui.psp_model import USB, FakePspModel, PspStatus
    m = FakePspModel(PspStatus(connection=USB, ever_connected=True), auto_timer=False)
    p = PspHubPage(m)
    qtbot.addWidget(p)
    assert p.install_row.isHidden()
    m.set_install(where="PSPURP", categories=["CAT_Ports", "CAT_Emus"])
    assert not p.install_row.isHidden()
    cb = p.install_combo
    assert [cb.itemText(i) for i in range(cb.count())] == ["(top level)", "CAT_Emus", "CAT_Ports", "New category…"]
    assert cb.currentIndex() == 0
    monkeypatch.setattr(p, "_confirm", lambda *a: True)
    p._install_picked(2)
    assert m.calls[-1] == ("move_install", "CAT_Ports") and cb.currentText() == "CAT_Ports"
    from PySide6.QtWidgets import QDialog
    from pspurp.ui import widgets

    def answer(dlg):
        dlg.edit.setText("Homebrew")
        return QDialog.DialogCode.Accepted
    monkeypatch.setattr(widgets.TextPrompt, "exec", answer)
    p._install_picked(cb.count() - 1)
    assert m.calls[-1] == ("move_install", "CAT_Homebrew")
    n = len(m.calls)
    monkeypatch.setattr(p, "_confirm", lambda *a: False)
    p._install_picked(0)
    assert len(m.calls) == n and cb.currentText() == "CAT_Homebrew"
