"""PSPURP menu plugin: plugin-list lines (PRO game.txt / ARK PLUGINS.TXT), CFW family choice, setting off,
runtime missing, sync wiring."""
import json
from pathlib import Path

import pytest

from pspurp.core import menu_plugin as mp
from pspurp.core import psp_device


def _report(family="pro", code=1, extra=None):
    d = {"version": 1, "model": {"code": code}, "cfw": {"family": family}, **(extra or {})}
    return psp_device.parse_device_json(json.dumps(d))


@pytest.fixture
def card(tmp_path):
    (tmp_path / "PSP" / "GAME").mkdir(parents=True)
    return tmp_path


@pytest.fixture
def prx(tmp_path):
    p = tmp_path / "src" / "pspurp_menu.prx"
    p.parent.mkdir()
    p.write_bytes(b"\x7fELF fake prx")
    return p


def test_merge_adds_keeps_others_and_crlf():
    old = "ms0:/seplugins/cwcheat/cwcheat.prx 1\r\nms0:/seplugins/other.prx 0"
    new = mp.merge_list(old, mp.game_txt_line("ms0"))
    assert new == ("ms0:/seplugins/cwcheat/cwcheat.prx 1\r\nms0:/seplugins/other.prx 0\r\n"
                   "ms0:/SEPLUGINS/pspurp_menu.prx 1\r\n")
    assert mp.merge_list(new, mp.game_txt_line("ms0")) == new          # idempotent


def test_merge_updates_in_place_and_removes():
    old = "a.prx 1\nMS0:/SEPLUGINS/PSPURP_MENU.PRX 0\nb.prx 1\nms0:/x/pspurp_menu.prx 1\n"
    new = mp.merge_list(old, mp.game_txt_line("ef0"))
    assert new == "a.prx 1\nef0:/SEPLUGINS/pspurp_menu.prx 1\nb.prx 1\n"
    assert mp.merge_list(new, None) == "a.prx 1\nb.prx 1\n"
    ark = "vsh, ms0:/seplugins/x.prx, on\r\ngame, ms0:/SEPLUGINS/pspurp_menu.prx, off\r\npops, y.prx, 1\r\n"
    assert mp.merge_list(ark, mp.plugins_txt_line("ms0")) == (
        "vsh, ms0:/seplugins/x.prx, on\r\ngame, ms0:/SEPLUGINS/pspurp_menu.prx, on\r\npops, y.prx, 1\r\n")
    assert mp.merge_list(ark, None) == "vsh, ms0:/seplugins/x.prx, on\r\npops, y.prx, 1\r\n"
    assert not mp.is_our_line("# ms0:/SEPLUGINS/pspurp_menu.prx 1")
    assert not mp.is_our_line("ms0:/SEPLUGINS/not_pspurp_menu.prx.bak 1")


@pytest.mark.parametrize("family,existing,expect", [
    ("pro", [], ["game.txt"]), ("me", [], ["game.txt"]), ("ark", [], ["PLUGINS.TXT"]),
    ("unknown", [], ["game.txt"]), ("other", ["PLUGINS.TXT"], ["PLUGINS.TXT"]),
    ("unknown", ["GAME.TXT", "plugins.txt"], ["GAME.TXT", "plugins.txt"]), ("none", [], []),
])
def test_family_selection(card, family, existing, expect):
    (card / "seplugins").mkdir()
    for n in existing:
        (card / "seplugins" / n).write_text("")
    assert [p.name for p in mp.list_files(card, family)] == expect


def test_install_pro_case_insensitive_files(card, prx):
    sep = card / "seplugins"
    sep.mkdir()
    (sep / "GAME.TXT").write_bytes(b"ms0:/seplugins/cwcheat.prx 1\r\n")
    plan = mp.apply(card, True, report=_report("pro"), prx=prx)
    assert plan.needed and plan.label == mp.LABEL_ON
    assert sorted(p.name for p in sep.iterdir()) == ["GAME.TXT", "pspurp_menu.prx", "vsh.txt"]
    assert (sep / "vsh.txt").read_bytes() == b"ms0:/SEPLUGINS/pspurp_menu.prx 1\n"
    assert (sep / "GAME.TXT").read_bytes() == b"ms0:/seplugins/cwcheat.prx 1\r\nms0:/SEPLUGINS/pspurp_menu.prx 1\r\n"
    assert (sep / "pspurp_menu.prx").read_bytes() == prx.read_bytes()
    assert not mp.plan(card, True, report=_report("pro"), prx=prx).needed


def test_install_ark_and_toggle_off(card, prx):
    mp.apply(card, True, report=_report("ark"), prx=prx)
    sep = card / "SEPLUGINS"
    assert (sep / "PLUGINS.TXT").read_text() == ("game, ms0:/SEPLUGINS/pspurp_menu.prx, on\n"
                                                 "vsh, ms0:/SEPLUGINS/pspurp_menu.prx, on\n")
    assert not (sep / "game.txt").exists() and not (sep / "vsh.txt").exists()
    assert not mp.plan(card, True, report=_report("ark"), prx=prx).needed
    (sep / "PLUGINS.TXT").write_text("vsh, ms0:/x.prx, on\n" + (sep / "PLUGINS.TXT").read_text() + "pops, y.prx, on")
    off = mp.apply(card, False, report=_report("ark"), prx=prx)
    assert off.label == mp.LABEL_OFF
    assert (sep / "PLUGINS.TXT").read_text() == "vsh, ms0:/x.prx, on\npops, y.prx, on\n"
    assert not (sep / "pspurp_menu.prx").exists()
    assert not mp.plan(card, False, report=_report("ark"), prx=prx).needed


def test_runtime_missing_skips_install(card):
    plan = mp.apply(card, True, report=_report("pro"), prx=None)
    assert not plan.needed and not (card / "SEPLUGINS").exists()
    assert not mp.apply(card, True, report=_report("none"), prx=None).needed


def test_no_cfw_installs_nothing(card, prx):
    assert not mp.apply(card, True, report=_report("none"), prx=prx).needed
    assert not (card / "SEPLUGINS").exists()


def test_device_prefix_rule(card):
    usb0 = psp_device.Connection(psp_device.USB, lun=0)
    usb1 = psp_device.Connection(psp_device.USB, lun=1)
    reader = psp_device.Connection(psp_device.READER)
    assert mp.device_prefix(card, _report(code=1), usb0) == "ms0"           # not a Go
    assert mp.device_prefix(card, _report(code=4), usb0) == "ef0"           # Go, internal storage
    assert mp.device_prefix(card, _report(code=4), usb1) == "ms0"           # Go, M2 card
    assert mp.device_prefix(card, _report(code=4), reader) == "ms0"
    assert mp.device_prefix(card, _report(code=4, extra={"storage": "ef0"}), reader) == "ef0"
    assert mp.device_prefix(card, _report(code=4, extra={"storage": "ms0"}), usb0) == "ms0"


def test_bundled_runtime_absent_is_fine():
    # until the real PRX is dropped in, the bundled runtime may be missing: no error, nothing to install
    if mp.bundled_prx() is None:
        assert mp.plan(Path("/nonexistent-card"), True, report=_report("pro")).needed is False


def test_two_way_sync_applies_setting(tmp_path, card, prx, monkeypatch):
    from pspurp.core import twoway
    from pspurp.core.library import Library
    from pspurp.core.settings import Layout
    monkeypatch.setattr(mp, "bundled_prx", lambda: prx)
    monkeypatch.setattr(psp_device, "read_device_report", lambda root: _report("pro"))
    lib = Library(tmp_path / "lib")
    plan = twoway.plan_two_way(lib, card, Layout.PER_GAME, home_menu=True)
    assert mp.LABEL_ON in plan.runtime_label
    res = twoway.run_two_way(plan, twoway.Selection.proposed(plan), lib=lib)
    assert not res.failed, res.failed
    assert (card / "SEPLUGINS" / "game.txt").read_text() == "ms0:/SEPLUGINS/pspurp_menu.prx 1\n"
    assert twoway.plan_two_way(lib, card, Layout.PER_GAME, home_menu=True).is_empty
    assert not twoway.plan_two_way(lib, card, Layout.PER_GAME).runtime_label     # None: card left alone
    plan = twoway.plan_two_way(lib, card, Layout.PER_GAME, home_menu=False)
    twoway.run_two_way(plan, twoway.Selection.proposed(plan), lib=lib)
    assert (card / "SEPLUGINS" / "game.txt").read_text() == ""


def test_ark_vsh_line_handled_apart_from_game_line(card, prx):
    sep = card / "SEPLUGINS"
    sep.mkdir()
    (sep / "PLUGINS.TXT").write_text("vsh, ms0:/x.prx, on\ngame, ms0:/SEPLUGINS/pspurp_menu.prx, off\npops, y.prx, on\n")
    mp.apply(card, True, report=_report("ark"), prx=prx)
    assert (sep / "PLUGINS.TXT").read_text() == (
        "vsh, ms0:/x.prx, on\ngame, ms0:/SEPLUGINS/pspurp_menu.prx, on\npops, y.prx, on\n"
        "vsh, ms0:/SEPLUGINS/pspurp_menu.prx, on\n")


def test_pro_vsh_txt_keeps_owner_lines_and_toggle_off(card, prx):
    sep = card / "seplugins"
    sep.mkdir()
    (sep / "VSH.TXT").write_bytes(b"ms0:/seplugins/cxmb.prx 1\r\n")
    mp.apply(card, True, report=_report("pro"), prx=prx)
    assert (sep / "VSH.TXT").read_bytes() == b"ms0:/seplugins/cxmb.prx 1\r\nms0:/SEPLUGINS/pspurp_menu.prx 1\r\n"
    mp.apply(card, False, report=_report("pro"), prx=prx)
    assert (sep / "VSH.TXT").read_bytes() == b"ms0:/seplugins/cxmb.prx 1\r\n"
    assert (sep / "game.txt").read_text() == ""
