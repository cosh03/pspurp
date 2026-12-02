import json
from pathlib import Path

import pytest

from pspurp.core import card as C
from pspurp.core.errors import CardError

LSBLK = json.dumps({"blockdevices": [
    {"path": "/dev/nvme0n1", "type": "disk", "fstype": None, "label": None, "size": 256, "rm": False,
     "hotplug": False, "mountpoints": [None], "children": [
         {"path": "/dev/nvme0n1p1", "type": "part", "fstype": "vfat", "label": None, "size": 1, "rm": False,
          "hotplug": False, "mountpoints": [None]}]},
    {"path": "/dev/sda", "type": "disk", "fstype": None, "label": None, "size": 4000, "rm": True,
     "hotplug": True, "mountpoints": [None], "children": [
         {"path": "/dev/sda1", "type": "part", "fstype": "vfat", "label": "PSP", "size": 3900, "rm": True,
          "hotplug": True, "mountpoints": [None]}]},
    {"path": "/dev/sdb", "type": "disk", "fstype": None, "label": None, "size": 8, "rm": True,
     "hotplug": True, "mountpoints": [None], "children": [
         {"path": "/dev/sdb1", "type": "part", "fstype": "exfat", "label": "", "size": 7, "rm": True,
          "hotplug": True, "mountpoints": ["/run/media/u/x"]}]},
    {"path": "/dev/sdc1", "type": "part", "fstype": "ext4", "label": "data", "size": 9, "rm": True,
     "hotplug": True, "mountpoints": [None]},
]})


def test_finds_only_unmounted_removable_fat():
    found = C.find_unmounted_drives(LSBLK)
    assert [d.device for d in found] == ["/dev/sda1"]
    assert found[0].title == "PSP" and found[0].size_bytes == 3900


def test_unlabelled_drive_gets_friendly_title():
    assert C.UnmountedDrive("/dev/x", "", 1, "vfat").title == "Memory stick or USB drive"


class _R:
    def __init__(self, rc, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def test_mount_parses_mount_point(monkeypatch):
    monkeypatch.setattr(C, "can_mount", lambda: True)
    monkeypatch.setattr(C, "_run_quiet", lambda cmd, t=20: _R(0, "Mounted /dev/sda1 at /run/media/u/disk\n"))
    assert C.mount_drive("/dev/sda1") == Path("/run/media/u/disk")


def test_mount_not_authorized_is_plain(monkeypatch):
    monkeypatch.setattr(C, "can_mount", lambda: True)
    monkeypatch.setattr(C, "_run_quiet", lambda cmd, t=20: _R(1, "", "GDBus.Error:org.freedesktop.UDisks2.Error.NotAuthorized"))
    with pytest.raises(CardError, match="didn't allow"):
        C.mount_drive("/dev/sda1")


def test_eject_busy_is_plain(monkeypatch, tmp_path):
    monkeypatch.setattr(C, "_device_of", lambda root: "/dev/sda1")
    calls = []

    def run(cmd, t=20):
        calls.append(cmd[1])
        return _R(1, "", "Error unmounting /dev/sda1: target is busy")
    monkeypatch.setattr(C, "_run_quiet", run)
    monkeypatch.setattr("time.sleep", lambda s: None)
    with pytest.raises(CardError, match="still in use"):
        C.eject_card(C.Card(tmp_path, "x", 1, 1))
    assert calls == ["unmount"] * 9   # busy: retried for a few seconds, then the plain message
