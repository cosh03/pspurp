"""PSP model detection, device.json, connection detection, the modding wizard and the Discover title matcher."""
import hashlib
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from rpg_pocket.core import modding, psp_device
from rpg_pocket.core.library_match import TITLE, URL, GAME_ID, link_to_itch, match_game, normalise_title
from rpg_pocket.core.modding import PlanKind, Step, Wizard, make_plan
from rpg_pocket.core.psp_device import (READER, UNKNOWN, USB, classify_linux, classify_windows, model_by_key,
                                        parse_device_json, parse_udev_properties, parse_windows_report)

# what the TUPRP launcher wrote in the emulator (tests/test_device.c in the launcher has the C side)
LAUNCHER_JSON = """{
  "version": 1,
  "writer": "TUPRP Launcher 1.1",
  "time": "2026-11-29T14:05:00",
  "unix_time": 1795949946,
  "model": {"code": 10, "generation": "11g", "name": "PSP Street (E1000)", "ram_mb": 64},
  "firmware": {"version": "6.61", "devkit": "0x06060110"},
  "cfw": {"name": "PRO", "family": "pro", "hen_version": 4099, "hen_minor": 0, "ark_loader": "", "infinity": null, "permanent": false, "how": "Fast Recovery (run again after a reboot)"},
  "memory": {"user_free_kb": 1800, "user_max_block_kb": 1500, "heap_kb": 0},
  "battery": {"present": true, "percent": 82, "charging": false, "ac_power": true},
  "memory_stick": {"free_mb": 1459, "total_mb": 7400},
  "emulator": false
}
"""

EMULATOR_JSON = """{"version": 1, "model": {"code": -1, "generation": "", "name": "Unknown", "ram_mb": 0},
 "firmware": {"version": "6.60"}, "cfw": {"name": "Emulator", "family": "none", "permanent": null},
 "battery": {"present": true, "percent": 100}, "emulator": true}"""


# ---- device.json -----------------------------------------------------------------------------------------
def test_device_json_owner_psp():
    r = parse_device_json(LAUNCHER_JSON)
    assert r.model.key == "street" and r.model_name == "PSP Street (E1000)" and r.ram_mb == 64
    assert r.firmware == "6.61" and r.firmware_tuple == (6, 61)
    assert r.cfw_family == "pro" and r.modded and r.permanent is False
    assert r.battery_percent == 82 and r.ac_power is True


def test_device_json_lenient():
    assert parse_device_json("not json") is None
    assert parse_device_json("[1, 2]") is None
    assert parse_device_json('{"no": "version"}') is None
    r = parse_device_json('{"version": 1, "model": {"code": 0}, "cfw": {"permanent": "yes"}, '
                          '"battery": {"percent": 300}}')
    assert r.model.key == "1000" and r.ram_mb == 32 and r.model_name == "PSP-1000"
    assert r.permanent is None and r.battery_percent is None and not r.modded
    e = parse_device_json(EMULATOR_JSON)
    assert e.emulator and e.model is None and e.model_name == "" and e.cfw_family == "none"


def test_read_device_report_from_card(tmp_path):
    t = tmp_path / "PSP" / "GAME" / "TUPRP"
    t.mkdir(parents=True)
    assert psp_device.read_device_report(tmp_path) is None
    (t / "device.json").write_text(LAUNCHER_JSON)
    r = psp_device.read_device_report(tmp_path)
    assert r is not None and r.path == t / "device.json"
    info = psp_device.psp_info(tmp_path)
    assert info.model.key == "street" and not info.picked and info.ram_mb == 64


def test_model_remembered_per_card(tmp_path):
    (tmp_path / "PSP").mkdir()
    (tmp_path / "PSP" / "RPGPOCKET.JSON").write_text(json.dumps({"layout": "tuprp"}))
    assert psp_device.read_card_model(tmp_path) == (None, "")
    psp_device.write_card_model(tmp_path, model_by_key("3000"), " 6.61 ")
    m, fw = psp_device.read_card_model(tmp_path)
    assert m.key == "3000" and fw == "6.61"
    data = json.loads((tmp_path / "PSP" / "RPGPOCKET.JSON").read_text())
    assert data["layout"] == "tuprp"            # the layout choice stays
    info = psp_device.psp_info(tmp_path)
    assert info.picked and info.model.key == "3000" and info.report is None


def test_model_lookup():
    assert psp_device.model_by_code(8).key == "3000"
    assert psp_device.model_by_code(4).key == "go"
    assert psp_device.model_by_code(None) is None and psp_device.model_by_code(5) is None
    assert psp_device.parse_firmware("6.61 PRO-C") == (6, 61)
    assert psp_device.parse_firmware("") is None


# ---- connection detection ---------------------------------------------------------------------------------
UDEV_PSP = """E: DEVNAME=/dev/sdb1
E: ID_VENDOR=Sony
E: ID_VENDOR_ID=054c
E: ID_MODEL=PSP_RJ
E: ID_MODEL_ID=01c8
E: ID_BUS=usb
E: ID_PATH=pci-0000:00:14.0-usb-0:2:1.0-scsi-0:0:0:0
E: ID_FS_TYPE=vfat
"""
UDEV_READER = """DEVNAME=/dev/sdc1
ID_VENDOR=Generic-
ID_VENDOR_ID=058f
ID_MODEL=Mass-Storage
ID_MODEL_ID=6366
ID_BUS=usb
ID_DRIVE_FLASH_MS=1
ID_PATH=pci-0000:00:14.0-usb-0:1:1.0-scsi-0:0:0:2
"""


def test_udev_psp_over_usb():
    props = parse_udev_properties(UDEV_PSP)
    assert props["ID_VENDOR_ID"] == "054c"
    c = classify_linux(props)
    assert c.kind == USB and c.product == "PSP Type A" and c.lun == 0
    assert c.title == "PSP connected (USB)" and "PSP's menu now" in c.guide_now


def test_udev_card_reader():
    c = classify_linux(parse_udev_properties(UDEV_READER))
    assert c.kind == READER and c.lun == 2 and "Generic" in c.detail
    assert c.title == "Memory stick (card reader)" and "put it back in the PSP" in c.guide_now


def test_lsblk_fallback_and_unknown():
    tree = json.loads('{"blockdevices": [{"path": "/dev/sdb1", "vendor": null, "model": null, "tran": null, '
                      '"children": [{"path": "/dev/sdb", "vendor": "Sony    ", "model": "PSP", "tran": "usb"}]}]}')
    node = psp_device._first_with_vendor(tree["blockdevices"])
    assert node == {"vendor": "Sony", "model": "PSP", "tran": "usb"}
    assert classify_linux({}, node).kind == USB          # no udev: lsblk's vendor/model
    assert classify_linux({}, {"vendor": "", "model": "", "tran": "usb"}).kind == READER
    assert classify_linux({}).kind == UNKNOWN
    # a Sony device that isn't a PSP (e.g. a Sony card reader) stays a reader
    assert classify_linux({"ID_VENDOR_ID": "054c", "ID_MODEL_ID": "02a5", "ID_VENDOR": "Sony",
                           "ID_MODEL": "Card_Reader", "ID_BUS": "usb"}).kind == READER


WIN_OUT = """USB:USB\\VID_054C&PID_01C8\\0123456789A;USB\\VID_054C&PID_0268\\5&1
DISK:E:|USBSTOR\\DISK&VEN_SONY&PROD_PSP_RJ&REV_1.00\\0123456789A&0|Sony PSP RJ USB Device
DISK:F:|USBSTOR\\DISK&VEN_GENERIC&PROD_MS_READER&REV_1.00\\X&0|Generic MS Reader USB Device
DISK:C:|SCSI\\DISK&VEN_NVME&PROD_WDC\\4&2|WDC PC SN530
"""


def test_windows_usb_vs_reader():
    usb, disks = parse_windows_report(WIN_OUT)
    assert len(usb) == 2 and set(disks) == {"E:", "F:", "C:"}
    e = classify_windows("E:\\", usb, disks)
    assert e.kind == USB and e.product == "PSP Type A"
    assert classify_windows("F:\\", usb, disks).kind == READER
    assert classify_windows("Z:\\", usb, disks).kind == UNKNOWN


# ---- memory ------------------------------------------------------------------------------------------------
def test_memory_verdicts(tmp_path):
    from PIL import Image
    Image.new("RGB", (1024, 1024)).save(tmp_path / "a.png")     # 4 MB decoded
    assert psp_device.decoded_image_bytes(tmp_path) == 1024 * 1024 * 4
    one = model_by_key("1000")
    assert psp_device.love_memory_verdict(4 << 20, one).level == "ok"
    assert psp_device.love_memory_verdict(9 << 20, one).level == "tight"
    assert psp_device.love_memory_verdict(30 << 20, one).level == "too_big"
    three = model_by_key("3000")
    assert psp_device.love_memory_verdict(20 << 20, three, eboot_memsize=True).level == "ok"
    assert "24 MB" in psp_device.love_memory_verdict(30 << 20, three).text   # no MEMSIZE: same as a 1000
    assert psp_device.love_memory_verdict(1, None) is None


# ---- plans and the wizard ----------------------------------------------------------------------------------
def test_plans():
    street = model_by_key("street")
    assert make_plan(street, (6, 61), None).kind == PlanKind.INSTALL_ARK
    assert make_plan(street, (6, 20), None).kind == PlanKind.UPDATE_FIRMWARE
    assert make_plan(street, (6, 70), None).kind == PlanKind.UNSUPPORTED
    owner = parse_device_json(LAUNCHER_JSON)
    p = make_plan(None, None, owner)
    assert p.kind == PlanKind.PERSIST_INFINITY and p.downloads == (modding.INFINITY,)
    done = parse_device_json(LAUNCHER_JSON.replace('"permanent": false', '"permanent": true'))
    assert make_plan(None, None, done).kind == PlanKind.ALREADY_DONE
    ark5 = parse_device_json(LAUNCHER_JSON.replace('"name": "PRO", "family": "pro"', '"name": "ARK-5 5.2.3", "family": "ark"'))
    assert make_plan(None, None, ark5).kind == PlanKind.PERSIST_CIPL
    ark4 = parse_device_json(LAUNCHER_JSON.replace('"name": "PRO", "family": "pro"', '"name": "ARK-4 4.20.69", "family": "ark"'))
    assert make_plan(None, None, ark4).kind == PlanKind.ARK4_LIVE
    go = make_plan(model_by_key("go"), (6, 61), None)
    assert any("M2" in n for n in go.notes)
    assert make_plan(None, None, parse_device_json(EMULATOR_JSON)).kind == PlanKind.UNSUPPORTED


def test_wizard_unmodded_full_path():
    w = Wizard(None, None, "")
    assert w.steps() == [Step.RISK, Step.MODEL, Step.FIRMWARE]     # no firmware yet: can't plan further
    assert w.step == Step.RISK and not w.can_next() and "Tick" in w.blocker()
    w.accept_risk()
    assert w.next() == Step.MODEL and not w.can_next()
    w.set_model(model_by_key("2000"))
    assert w.next() == Step.FIRMWARE
    w.set_firmware("6.39")
    assert "Sony" in w.blocker() and not w.can_next()
    w.set_firmware("6.61")
    assert w.steps() == [Step.RISK, Step.MODEL, Step.FIRMWARE, Step.PREPARE, Step.ON_PSP, Step.PERSIST, Step.VERIFY]
    assert w.next() == Step.PREPARE and not w.can_next()
    w.mark_prepared()
    assert w.next() == Step.ON_PSP
    w.set_want_persist(False)                                   # skip the optional step
    assert Step.PERSIST not in w.steps() and w.step == Step.ON_PSP
    assert w.next() == Step.VERIFY and w.at_end and not w.can_next()
    assert w.back() == Step.ON_PSP


def test_wizard_owner_only_persistence():
    w = Wizard(parse_device_json(LAUNCHER_JSON))
    assert w.persistence_only and w.model.key == "street" and w.firmware == (6, 61)
    assert w.steps() == [Step.RISK, Step.PREPARE, Step.PERSIST, Step.VERIFY]
    w.accept_risk()
    w.next()
    w.mark_prepared()
    assert w.next() == Step.PERSIST
    assert w.next() == Step.VERIFY
    v = w.verify(parse_device_json(LAUNCHER_JSON.replace('"permanent": false', '"permanent": true')))
    assert v.modded and v.permanent and v.text == "Modded ✓  ·  Permanent ✓"
    assert w.verify(None) is None
    assert Wizard(parse_device_json(LAUNCHER_JSON.replace('"permanent": false', '"permanent": true'))).steps() == [Step.VERIFY]


# ---- downloads and copying to the stick -----------------------------------------------------------------------
def _zip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, data in files.items():
            z.writestr(n, data)
    return buf.getvalue()


def _asset(data: bytes, base=modding.INFINITY):
    from dataclasses import replace
    return replace(base, sha256=hashlib.sha256(data).hexdigest(), size=len(data))


def test_download_checks_sha(tmp_path):
    data = _zip({"infinity-2.0.3/standard/EBOOT.PBP": b"STD"})
    asset = _asset(data)
    calls = []

    def fetch(url, dest, progress, cancel):
        calls.append(url)
        dest.write_bytes(data)
    p = modding.download(asset, fetch=fetch, folder=tmp_path)
    assert p.read_bytes() == data and calls == [asset.url]
    modding.download(asset, fetch=fetch, folder=tmp_path)        # cached and still matching: no new download
    assert len(calls) == 1
    bad = _asset(b"other")
    with pytest.raises(modding.ModdingError):
        modding.download(bad, fetch=lambda u, d, p, c: d.write_bytes(b"tampered"), folder=tmp_path / "x")
    assert not (tmp_path / "x" / Path(bad.url).name).exists()


def _card(tmp_path, tuprp=True):
    root = tmp_path / "card"
    (root / "PSP" / "GAME").mkdir(parents=True)
    if tuprp:
        (root / "PSP" / "GAME" / "TUPRP").mkdir()
    return root


def test_stage_infinity_for_owner(tmp_path):
    root = _card(tmp_path)
    archive = tmp_path / "inf.zip"
    archive.write_bytes(_zip({"infinity-2.0.3/standard/EBOOT.PBP": b"STD", "infinity-2.0.3/pspgo/EBOOT.PBP": b"GO"}))
    plan = make_plan(None, None, parse_device_json(LAUNCHER_JSON))
    res = modding.stage(plan, root, archive, model_by_key("street"))
    assert (root / "PSP/GAME/UPDATE/EBOOT.PBP").read_bytes() == b"STD"
    staged = json.loads((root / "PSP/GAME/TUPRP/staged.json").read_text())
    assert staged["items"][0]["action"] == "persist" and staged["items"][0]["min_battery"] == 75
    assert res.copied == ["PSP/GAME/UPDATE/EBOOT.PBP"]
    # a different UPDATE EBOOT is in the way: nothing is written until the user agrees
    (root / "PSP/GAME/UPDATE/EBOOT.PBP").write_bytes(b"SONY")
    with pytest.raises(modding.StageConflict):
        modding.stage(plan, root, archive, model_by_key("street"))
    assert (root / "PSP/GAME/UPDATE/EBOOT.PBP").read_bytes() == b"SONY"
    res = modding.stage(plan, root, archive, model_by_key("go"), replace=True)
    assert (root / "PSP/GAME/UPDATE/EBOOT.PBP").read_bytes() == b"GO"
    assert (root / "PSP/GAME/UPDATE/EBOOT.PBP.bak").read_bytes() == b"SONY" and res.backups


def test_stage_fasterark(tmp_path):
    root = _card(tmp_path, tuprp=False)
    (root / "PSP" / "SAVEDATA").mkdir()
    archive = tmp_path / "fa.zip"
    archive.write_bytes(_zip({"PSP/GAME/FasterARK/EBOOT.PBP": b"FA", "PSP/GAME/CustomIPL/EBOOT.PBP": b"CI",
                              "PSP/SAVEDATA/ARK_01234/FLASH0.ARK": b"F0"}))
    plan = make_plan(model_by_key("3000"), (6, 61), None)
    res = modding.stage(plan, root, archive, model_by_key("3000"))
    assert len(res.copied) == 3 and (root / "PSP/SAVEDATA/ARK_01234/FLASH0.ARK").read_bytes() == b"F0"
    assert not (root / "PSP/GAME/TUPRP").exists()               # no launcher on this stick: no staged.json
    again = modding.stage(plan, root, archive, model_by_key("3000"))
    assert again.copied == []                                   # same files: nothing rewritten
    evil = tmp_path / "evil.zip"
    evil.write_bytes(_zip({"PSP/GAME/FasterARK/../../../x": b"!", "PSP/GAME/CustomIPL/a": b"", "PSP/SAVEDATA/ARK_01234/b": b""}))
    with pytest.raises(modding.ModdingError):
        modding.stage(plan, root, evil, None)


# ---- Discover: "In library" for games added from the memory stick ---------------------------------------------
def _rec(title, url="", gid=0):
    return SimpleNamespace(title=title, itch_url=url, itch_game_id=gid, notes="")


def _game(title, url, gid=None):
    return SimpleNamespace(title=title, url=url, game_id=gid)


def test_title_normalising():
    assert normalise_title("Ako: A Yandere Love Story") == normalise_title("ako - a yandere love story")
    assert normalise_title("Dank Tomb (PICO-8)") == "dank tomb"
    assert normalise_title("The Mountain") == "mountain"
    assert normalise_title("Pokémon & Co.") == "pokemon and co"


def test_ako_from_memory_stick_is_in_library():
    recs = [_rec("Ako: A Yandere Love Story"), _rec("ALIVE", "https://antrax-tm.itch.io/alive")]
    rec, how = match_game(_game("Ako: A Yandere Love Story", "https://akogamedev.itch.io/ako"), recs)
    assert rec is recs[0] and how == TITLE
    rec, how = match_game(_game("ALIVE", "https://antrax-tm.itch.io/alive/"), recs)
    assert rec is recs[1] and how == URL
    # same title, the library copy came from another author's page: a different game
    assert match_game(_game("ALIVE", "https://someoneelse.itch.io/alive"), recs) == (None, "")
    # same author, page moved: still the same game
    assert match_game(_game("Alive", "https://antrax-tm.itch.io/alive-remastered"), recs)[1] == TITLE
    gid = [_rec("Renamed", "", 42)]
    assert match_game(_game("Other name", "https://x.itch.io/y", 42), gid)[1] == GAME_ID
    assert match_game(_game("", "https://x.itch.io/y"), recs) == (None, "")


def test_link_to_itch():
    rec = _rec("Ako: A Yandere Love Story")
    lib = SimpleNamespace(saved=0)
    lib.save = lambda: setattr(lib, "saved", lib.saved + 1)
    link_to_itch(lib, rec, _game("Ako", "https://akogamedev.itch.io/ako", 777))
    assert rec.itch_url == "https://akogamedev.itch.io/ako" and rec.itch_game_id == 777 and lib.saved == 1
    assert match_game(_game("Ako", "https://akogamedev.itch.io/ako"), [rec])[1] == URL
