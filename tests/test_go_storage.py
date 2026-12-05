"""PSP Go: PSPURP on its internal storage (ef0:) or the Memory Stick (ms0:); moving between the two drives."""
import json
from pathlib import Path

import pytest

from pspurp.core import pending, pspurp
from pspurp.core.errors import CardError


def _drive(root: Path) -> Path:
    (root / "PSP" / "GAME").mkdir(parents=True)
    return root


def _go_install(card: Path, rel: str = "CAT_Ports/PSPURP", dev: str = "ef0") -> Path:
    d = card / "PSP" / "GAME" / rel
    (d / "games" / "abc").mkdir(parents=True)
    (d / "EBOOT.PBP").write_bytes(b"\0PBP")
    (d / "games" / "abc" / "save.dat").write_bytes(b"x" * 1000)
    (d / "device.json").write_text(json.dumps({"version": 1, "model": {"code": 4}, "cfw": {"family": "pro"},
                                               "storage": dev}))
    st = card / "PSP" / "PSPURP"
    st.mkdir(parents=True)
    (st / "home.txt").write_text(f"{dev}:/PSP/GAME/{rel}\n")
    (st / "journal.bin").write_bytes(b"j")
    link = card / "PSP" / "GAME" / "PSPURPLINK"
    link.mkdir()
    (link / "EBOOT.PBP").write_bytes(b"L")
    return d


def test_move_to_the_memory_stick_and_back(tmp_path):
    ef0, ms0 = _drive(tmp_path / "ef0"), _drive(tmp_path / "ms0")
    _go_install(ef0)
    assert pspurp.move_install_storage(ef0, ms0, "ms0") == "CAT_Ports/PSPURP"
    new = ms0 / "PSP/GAME/CAT_Ports/PSPURP"
    assert (new / "games/abc/save.dat").read_bytes() == b"x" * 1000 and (new / "EBOOT.PBP").is_file()
    assert json.loads((new / "device.json").read_text())["storage"] == "ms0"
    assert (ms0 / "PSP/PSPURP/home.txt").read_text() == "ms0:/PSP/GAME/CAT_Ports/PSPURP\n"
    assert (ms0 / "PSP/PSPURP/journal.bin").is_file() and (ms0 / "PSP/GAME/PSPURPLINK/EBOOT.PBP").is_file()
    assert json.loads((ms0 / "PSP/PSPURP.JSON").read_text())["install_dir"] == "CAT_Ports/PSPURP"
    assert pspurp.install_rel(ms0) == "CAT_Ports/PSPURP"
    # the old drive: no install, no link icon, empty category gone; home.txt points over (HOME menu plugin there)
    assert not (ef0 / "PSP/GAME/CAT_Ports").exists() and not (ef0 / "PSP/GAME/PSPURPLINK").exists()
    assert pspurp.find_install(ef0) is None
    assert (ef0 / "PSP/PSPURP/home.txt").read_text() == "ms0:/PSP/GAME/CAT_Ports/PSPURP\n"
    assert not list(ms0.rglob("*.moving"))
    # and back
    pspurp.move_install_storage(ms0, ef0, "ef0")
    assert (ef0 / "PSP/GAME/CAT_Ports/PSPURP/games/abc/save.dat").is_file() and pspurp.find_install(ms0) is None
    assert (ef0 / "PSP/PSPURP/home.txt").read_text() == "ef0:/PSP/GAME/CAT_Ports/PSPURP\n"


def test_move_refuses_without_touching_the_old_drive(tmp_path, monkeypatch):
    ef0, ms0 = _drive(tmp_path / "ef0"), _drive(tmp_path / "ms0")
    d = _go_install(ef0, "PSPURP")
    with pytest.raises(CardError):
        pspurp.move_install_storage(ms0, ef0, "ef0")              # nothing to move
    (ms0 / "PSP/GAME/PSPURP").mkdir()
    (ms0 / "PSP/GAME/PSPURP/EBOOT.PBP").write_bytes(b"\0PBP")
    with pytest.raises(CardError, match="already"):
        pspurp.move_install_storage(ef0, ms0, "ms0")
    import shutil
    (ms0 / "PSP/GAME/PSPURP/EBOOT.PBP").unlink()
    (ms0 / "PSP/GAME/PSPURP").rmdir()
    monkeypatch.setattr(shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10, 10, 100))
    with pytest.raises(CardError, match="free space"):
        pspurp.move_install_storage(ef0, ms0, "ms0")
    monkeypatch.undo()
    real = shutil.copytree

    def broken(src, dst, *a, **kw):
        if Path(src).name == "PSPURPLINK":
            raise OSError(28, "No space left on device")
        return real(src, dst, *a, **kw)
    monkeypatch.setattr(shutil, "copytree", broken)
    with pytest.raises(CardError, match="Nothing was removed"):
        pspurp.move_install_storage(ef0, ms0, "ms0")
    assert (d / "games/abc/save.dat").is_file() and (ef0 / "PSP/GAME/PSPURPLINK").is_dir()
    assert pspurp.find_install(ms0) is None and not list(ms0.rglob("*.moving"))


def test_go_storage_detection(tmp_path):
    ef0 = _drive(tmp_path / "ef0")
    _go_install(ef0)
    assert pending._go_storage(ef0) == (True, "ef0")
    assert pending._go_storage(ef0, ef0) == (True, "ef0")         # the launcher's report wins over the LUN
    other = _drive(tmp_path / "e1000")
    _go_install(other, dev="ms0")
    f = other / "PSP/GAME/CAT_Ports/PSPURP/device.json"
    f.write_text(json.dumps({"version": 1, "model": {"code": 1}, "cfw": {"family": "pro"}}))
    assert pending._go_storage(other) == (False, "")


def test_core_moves_over_the_go_usb_connection(lib, tmp_path, monkeypatch):
    from pspurp.core.pending import PendingChanges
    from pspurp.core.settings import Settings
    ef0, ms0 = _drive(tmp_path / "ef0"), _drive(tmp_path / "ms0")
    _go_install(ef0)
    s = Settings()
    s.home_menu = None
    m = PendingChanges(lib, s)
    try:
        m.usb_connected(ef0, "GO")
        assert m.wait_idle(60)
        assert m.install_storage() == (True, "ef0")
        assert m.request_storage_move("ef0") == ""                # already there
        monkeypatch.setattr(pending, "_other_go_drive", lambda root: None)
        assert "Only one of the PSP Go's drives" in m.request_storage_move("ms0")
        monkeypatch.setattr(pending, "_other_go_drive", lambda root: ms0)
        seen = []
        m.on_change = lambda what: seen.append(what)
        assert m.request_storage_move("ms0") == ""
        assert m.wait_idle(60)
        assert "moved" in seen and m.moved_to == ms0
        assert "Memory Stick" in m.install_note
        assert (ms0 / "PSP/GAME/CAT_Ports/PSPURP/games/abc/save.dat").is_file()
        assert pspurp.find_install(ef0) is None
    finally:
        m.close()


def test_core_refuses_over_the_link_and_on_other_models(lib, tmp_path):
    from pspurp.core.pending import PendingChanges
    from pspurp.core.settings import Settings
    m = PendingChanges(lib, Settings())
    try:
        assert m.install_storage() == (False, "")
        assert "PSP Go" in m.request_storage_move("ms0")
        m._storage_cache = (None, (True, "ef0"))
        m.install_storage = lambda: (True, "ef0")
        assert m.request_storage_move("ms0") == "Connect the PSP first."
        m._fs = type("F", (), {"kind": "link"})()
        assert "USB connection" in m.request_storage_move("ms0")
    finally:
        m._fs = None
        m.close()


def test_hub_storage_picker(qapp, qtbot, monkeypatch):
    from pspurp.ui.psp_hub import PspHubPage
    from pspurp.ui.psp_model import USB, FakePspModel, PspStatus
    m = FakePspModel(PspStatus(connection=USB, ever_connected=True), auto_timer=False)
    p = PspHubPage(m)
    qtbot.addWidget(p)
    m.set_install(where="PSPURP", categories=[])
    assert not p.install_row.isHidden() and p.storage_combo.isHidden()       # not a PSP Go
    m.set_install(go=True, storage="ef0")
    sc = p.storage_combo
    assert not sc.isHidden() and sc.currentData() == "ef0"
    assert [sc.itemData(i) for i in range(sc.count())] == ["ef0", "ms0"]
    monkeypatch.setattr(p, "_confirm", lambda *a: False)
    p._storage_picked(1)
    assert ("move_storage", "ms0") not in m.calls and sc.currentData() == "ef0"
    monkeypatch.setattr(p, "_confirm", lambda *a: True)
    p._storage_picked(1)
    assert m.calls[-1] == ("move_storage", "ms0") and sc.currentData() == "ms0"
    n = len(m.calls)
    p._storage_picked(1)                                                        # same storage: nothing
    assert len(m.calls) == n
