"""WiFi link: per-PSP key (PC 600/700, card wifi.key), link.ini wifi= switch, written by the sync and live."""
import os
import stat
from pathlib import Path

from pspurp.core import cardfs, link_runtime, sync_core, twoway, wifi_link
from pspurp.core.paths import app_data_dir
from pspurp.core.settings import Layout
from pspurp.core.twoway import Selection

from test_twoway import world  # noqa: F401 - fixture

LINK = Path("PSP/GAME/PSPURPLINK")
CID = "6b0be8a237854ffc"


def _mode(p):
    return stat.S_IMODE(os.stat(p).st_mode)


def test_key_made_once_private_and_card_bytes():
    k = wifi_link.key_for(CID)
    assert len(k) == 64 and all(c in "0123456789abcdef" for c in k)
    p = app_data_dir() / "wifi-keys" / f"{CID}.key"
    assert p.read_text() == k and _mode(p) == 0o600 and _mode(p.parent) == 0o700
    assert wifi_link.key_for(CID) == k and wifi_link.key_for("other") != k
    assert wifi_link.card_key_bytes(CID) == (k + "\n").encode()
    assert _mode(wifi_link.staged_key(CID)) == 0o600


def test_card_id_rules():
    assert wifi_link.card_id_from_text("abc_DEF-09 extra\n") == "abc_DEF-09"
    for bad in ("", "a" * 17, "../x", "a.b", "a/b"):
        assert wifi_link.card_id_from_text(bad) == ""
    try:
        wifi_link.key_path("../x")
        assert False
    except ValueError:
        pass


def test_set_wifi_rewrites_only_that_line():
    ini = "# c\r\nusb=1\r\nwifi=0\r\nwifi_host=1.2.3.4\r\nwifi_port=10150\r\n"
    out = wifi_link.set_wifi(ini, True)
    assert out == ini.replace("wifi=0\r\n", "wifi=1\r\n")
    assert wifi_link.get_wifi(out) is True and wifi_link.get_wifi(ini) is False
    assert wifi_link.set_wifi("wifi = 1   # on\n", False) == "wifi = 0   # on\n"
    assert wifi_link.set_wifi("usb=1", True) == "usb=1\nwifi=1\n"
    assert wifi_link.set_wifi("", False) == "wifi=0\n" and wifi_link.get_wifi("usb=1\n") is None


def _card(tmp_path, ini="usb=1\nwifi=0\nwifi_port=10150\n"):
    root = tmp_path / "card"
    (root / "PSP/PSPURP").mkdir(parents=True)
    (root / wifi_link.CARD_ID_REL).write_text(CID + "\n")
    if ini is not None:
        (root / LINK).mkdir(parents=True)
        (root / LINK / "link.ini").write_text(ini)
    return root


def test_plan_writes_key_and_waiting_switch(tmp_path):
    root = _card(tmp_path)
    lp = link_runtime.plan(root)
    assert "wifi.key" in lp.files and "link.ini" not in lp.files
    wifi_link.set_wanted(CID, True)
    lp = link_runtime.plan(root)
    assert {"wifi.key", "link.ini"} <= set(lp.files)
    link_runtime.install(lp)
    assert (root / LINK / "wifi.key").read_bytes() == wifi_link.card_key_bytes(CID)
    assert (root / LINK / "link.ini").read_text() == "usb=1\nwifi=1\nwifi_port=10150\n"
    lp = link_runtime.plan(root)                         # the card shows it now: nothing more, the wish is done
    assert "wifi.key" not in lp.files and "link.ini" not in lp.files and wifi_link.wanted(CID) is None
    (root / LINK / "wifi.key").write_text("x" * 64 + "\n")   # a wrong key is replaced
    assert "wifi.key" in link_runtime.plan(root).files


def test_plan_seeds_bundled_ini_with_the_switch(tmp_path):
    root = _card(tmp_path, ini=None)
    wifi_link.set_wanted(CID, True)
    lp = link_runtime.plan(root)
    data = lp.files["link.ini"].read_text()
    bundled = link_runtime.bundled()["link.ini"].read_text()
    assert data == wifi_link.set_wifi(bundled, True) and data != bundled


def test_no_card_id_no_key(tmp_path):
    root = _card(tmp_path)
    (root / wifi_link.CARD_ID_REL).write_text("bad/id\n")
    assert "wifi.key" not in link_runtime.plan(root).files


def test_apply_live_mounted_and_shadow(tmp_path):
    root = _card(tmp_path)
    sh = tmp_path / "shadow"
    (sh / LINK).mkdir(parents=True)
    (sh / LINK / "link.ini").write_text("usb=1\nwifi=0\nwifi_port=10150\n")
    assert wifi_link.apply_live(cardfs.MountedCardFS(root), CID, True, sh)
    assert wifi_link.card_value(root) is True and wifi_link.card_value(sh) is True
    assert (root / LINK / "wifi.key").read_bytes() == wifi_link.card_key_bytes(CID)
    assert _mode(sh / LINK / "wifi.key") == 0o600 and wifi_link.wanted(CID) is None


class _DeadFS:
    def read_bytes(self, rel):
        raise OSError("gone")

    def push_batch(self, items):
        raise OSError("gone")


def test_apply_live_failure_waits_for_the_sync():
    assert not wifi_link.apply_live(_DeadFS(), CID, True)
    assert wifi_link.wanted(CID) is True and wifi_link.shown_value(CID, None) is True


def test_sync_over_the_shadow_writes_key(lib, card, world, tmp_path):  # noqa: F811
    (card / "PSP/PSPURP").mkdir(parents=True, exist_ok=True)
    (card / wifi_link.CARD_ID_REL).write_text(CID + "\n")
    wifi_link.set_wanted(CID, True)
    fs = cardfs.MountedCardFS(card)
    sh = sync_core.shadow_for(lib, "t")
    sh.verify(fs)
    p = sync_core.plan(lib, sh, Layout.PSPURP, free=fs.free_bytes(), total=fs.free_bytes())
    out = sync_core.run(lib, sh, fs, p, Selection.proposed(p), layout=Layout.PSPURP)
    assert not out.failed
    assert (card / LINK / "wifi.key").read_bytes() == wifi_link.card_key_bytes(CID)
    assert wifi_link.card_value(card) is True
