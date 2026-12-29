"""psplink_transfer against the fake PSP engine (no USB)."""
from __future__ import annotations

import os
import socket
import threading
import time
import zlib
from pathlib import Path

import pytest

from pspurp.core import psplink_transfer as pt
from pspurp.core.errors import Cancelled
from pspurp.core.psplink_fake import FakePsp

G = "ms0:/PSP/GAME/PSPURP/games"


def mk(tmp: Path, n: int = 20, size: int = 3000) -> list:
    src = tmp / "src"
    src.mkdir(parents=True, exist_ok=True)
    items = []
    for i in range(n):
        f = src / f"f{i:03}.bin"
        f.write_bytes(os.urandom(size + i))
        items.append(pt.PushItem(f, f"{G}/g1/sub{i % 3}/{f.name}"))
    return items


def test_hello_and_ping(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    with pt.PspTransfer.connect(fake.connector) as t:
        assert t.hello.version == 5 and t.hello.in_launcher and t.hello.busy_path == ""
        assert t.ping() < 1


def test_push_batch_writes_verified_files(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path)
    seen = []
    with pt.PspTransfer.connect(fake.connector) as t:
        r = t.push_batch(items, progress=lambda *a: seen.append(a))
    assert r.ok and all(f.status == "ok" for f in r.files)
    for it in items:
        lp = fake.local(it.dest)
        assert lp.read_bytes() == it.src.read_bytes()
        assert abs(lp.stat().st_mtime - it.src.stat().st_mtime) <= 1
    assert not list((tmp_path / "card").rglob("*.part"))
    assert seen and seen[-1][2] == len(items)


def test_second_push_skips_unchanged_and_hash_compare(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, 5)
    with pt.PspTransfer.connect(fake.connector) as t:
        t.push_batch(items)
        r = t.push_batch(items)
        assert [f.status for f in r.files] == ["skipped"] * 5
        # same size, different mtime, same content -> hash says skip; changed content -> sent
        os.utime(items[0].src, (1, 1))
        items[1].src.write_bytes(os.urandom(items[1].src.stat().st_size))
        os.utime(items[1].src, (5, 5))
        r = t.push_batch(items)
        assert [f.status for f in r.files] == ["skipped", "ok", "skipped", "skipped", "skipped"]
        r = t.push_batch(items, compare="none")
        assert all(f.status == "ok" for f in r.files)


def test_bytes_items_and_zero_size(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    with pt.PspTransfer.connect(fake.connector) as t:
        r = t.push_batch([pt.PushItem(b"", f"{G}/z/empty"), pt.PushItem(b"hello", f"{G}/z/h.txt")])
    assert r.ok
    assert fake.local(f"{G}/z/empty").read_bytes() == b""
    assert fake.local(f"{G}/z/h.txt").read_bytes() == b"hello"


def test_unplug_deletes_the_half_file_by_default(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    big = tmp_path / "big.bin"
    big.write_bytes(os.urandom(300_000))
    items = mk(tmp_path, 3) + [pt.PushItem(big, f"{G}/g1/big.bin")]
    fake.drop_after = 9000 + 3 + 100_000
    with pytest.raises(pt.LinkLost):
        with pt.PspTransfer.connect(fake.connector) as t:
            t.push_batch(items)
    card = tmp_path / "card"
    assert not list(card.rglob("*.part")) and not fake.local(f"{G}/g1/big.bin").exists()
    for it in items[:3]:
        assert fake.local(it.dest).read_bytes() == it.src.read_bytes()
    fake.drop_after = None
    with pt.PspTransfer.connect(fake.connector) as t:
        r = t.push_batch(items)
    assert r.ok and fake.local(f"{G}/g1/big.bin").read_bytes() == big.read_bytes()


def test_resume_keeps_part_and_continues(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    big = tmp_path / "big.bin"
    big.write_bytes(os.urandom(300_000))
    items = mk(tmp_path, 3) + [pt.PushItem(big, f"{G}/g1/big.bin")]
    fake.drop_after = 9000 + 3 + 100_000
    with pytest.raises(pt.LinkLost):
        with pt.PspTransfer.connect(fake.connector) as t:
            t.push_batch(items, resume=True)
    part = fake.local(f"{G}/g1/big.bin.part")
    assert part.exists() and 0 < part.stat().st_size < 300_000
    fake.drop_after = None
    with pt.PspTransfer.connect(fake.connector) as t:
        r = t.push_batch(items, resume=True)
    assert r.ok
    assert {f.dest: f for f in r.files}[f"{G}/g1/big.bin"].resumed_from == 100_000
    assert fake.local(f"{G}/g1/big.bin").read_bytes() == big.read_bytes()
    assert not list((tmp_path / "card").rglob("*.part"))


def test_stale_parts_in_touched_folders_are_cleaned(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, 6)
    for sub in ("sub0", "sub1"):
        d = fake.local(f"{G}/g1/{sub}")
        d.mkdir(parents=True)
        (d / "old-leftover.dat.part").write_bytes(b"x" * 5000)
    other = fake.local(f"{G}/untouched/keep.part")
    other.parent.mkdir(parents=True)
    other.write_bytes(b"y")
    with pt.PspTransfer.connect(fake.connector) as t:
        assert t.push_batch(items).ok
    assert not list(fake.local(f"{G}/g1").rglob("*.part"))
    assert other.exists()   # only the folders this batch touches


def test_space_check_refuses_before_sending(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, 4, 100_000)
    fake.free_bytes = (1 << 20) + 400_000   # 4 x 100 KB = 4 x 128 KB clusters + 1 MiB margin does not fit
    with pt.PspTransfer.connect(fake.connector) as t:
        assert t.hello.card_free == fake.free_bytes and t.hello.cluster == 32768
        assert t.statfs()[0] == fake.free_bytes
        with pytest.raises(pt.TransferError) as e:
            t.push_batch(items)
        assert e.value.code == pt.XE_SPACE and "MB are free" in str(e.value)
        assert not any(typ == pt.T_PUT for typ, _ in fake.log)
        fake.free_bytes = 64 << 20
        assert t.push_batch(items).ok


def test_space_check_counts_what_the_replaced_files_give_back(tmp_path: Path) -> None:
    """An update of all players: 4 x 1 MB over 4 x 1 MB grows nothing and needs room for one file at a time."""
    fake = FakePsp(tmp_path / "card")
    mb = 1 << 20
    items = mk(tmp_path, 4, mb - 100)
    with pt.PspTransfer.connect(fake.connector) as t:
        assert t.push_batch(items).ok
        for it in items:
            it.src.write_bytes(os.urandom(mb))
        fake.free_bytes = 2 * mb + 65536            # one new file + the margin
        assert t.push_batch(items, compare="none").ok
        assert all(fake.local(it.dest).read_bytes() == it.src.read_bytes() for it in items)
        for it in items:
            it.src.write_bytes(os.urandom(mb))
        fake.free_bytes = 2 * mb - 65536
        with pytest.raises(pt.TransferError) as e:
            t.push_batch(items, compare="none")
        assert e.value.code == pt.XE_SPACE


def test_reconnect_wait_continues_after_drop(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, 10, 20_000)
    fake.drop_after = 50_000
    t = pt.PspTransfer.connect(fake.connector)

    def heal() -> None:
        time.sleep(0.05)
        fake.drop_after = None
    threading.Thread(target=heal).start()
    r = t.push_batch(items, reconnect_wait=10)
    t.close()
    assert r.ok
    assert fake.sessions >= 2
    for it in items:
        assert fake.local(it.dest).read_bytes() == it.src.read_bytes()


def test_corrupt_part_is_redone(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    src = tmp_path / "a.bin"
    src.write_bytes(os.urandom(50_000))
    dest = f"{G}/c/a.bin"
    part = fake.local(dest + ".part")
    part.parent.mkdir(parents=True)
    part.write_bytes(b"X" * 20_000)        # wrong prefix: CRC of the whole file fails, then a fresh send
    with pt.PspTransfer.connect(fake.connector) as t:
        r = t.push_batch([pt.PushItem(src, dest)])
    assert r.ok, r.errors
    assert fake.local(dest).read_bytes() == src.read_bytes()


def test_busy_folder_refused(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card", busy_path=f"{G}/running")
    with pt.PspTransfer.connect(fake.connector) as t:
        r = t.push_batch([pt.PushItem(b"x", f"{G}/running/a"), pt.PushItem(b"y", f"{G}/other/b")])
        assert [f.status for f in r.files] == ["error", "ok"]
        assert r.files[0].code == pt.XE_BUSY and "game running" in r.files[0].message
        with pytest.raises(pt.TransferError):
            t.delete_batch([f"{G}/running"], recursive=True)
    # in a game without a known folder every game folder is protected (PSP side too)
    fake2 = FakePsp(tmp_path / "card2", in_launcher=False)
    with pt.PspTransfer.connect(fake2.connector) as t:
        assert t.hello.busy_path == G and not t.hello.in_launcher
        r = t.push_batch([pt.PushItem(b"x", f"{G}/any/a"), pt.PushItem(b"y", "ms0:/PSP/SAVEDATA/X/a")])
        assert [f.status for f in r.files] == ["error", "ok"]


def test_bad_paths_rejected_locally(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    with pt.PspTransfer.connect(fake.connector) as t:
        for bad in ("/etc/passwd", "ms0:/a/../b", "host0:/x"):
            with pytest.raises(pt.TransferError):
                t.push_batch([pt.PushItem(b"x", bad)])


def test_manifest_stat_delete_rename_mkdir_clean(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, 6)
    with pt.PspTransfer.connect(fake.connector) as t:
        t.push_batch(items)
        m = t.manifest(f"{G}/g1")
        files = {k: v for k, v in m.items() if not v.is_dir}
        assert len(files) == 6 and m["sub0"].is_dir and files["sub0/f000.bin"].crc is None
        mh = t.manifest(f"{G}/g1", hashes=True)
        assert mh["sub0/f000.bin"].crc == zlib.crc32(items[0].src.read_bytes())
        assert t.manifest(f"{G}/missing") == {}
        st = t.stat([items[0].dest, f"{G}/nope"])
        assert st[items[0].dest].size == items[0].src.stat().st_size and st[f"{G}/nope"] is None
        fake.local(f"{G}/g1/sub1/left.part").write_bytes(b"zz")
        assert t.clean_parts(f"{G}/g1") == 1
        r = t.rename_batch([(f"{G}/g1", f"{G}/g2")])
        assert r[0].status == "ok" and fake.local(f"{G}/g2/sub0/f000.bin").exists()
        with pytest.raises(pt.TransferError) as e:   # the PSP would rename in place and say ok
            t.rename_batch([(f"{G}/g2/sub0/f003.bin", f"{G}/g2/sub1/f003.bin")])
        assert e.value.code == pt.XE_XDIR and fake.local(f"{G}/g2/sub0/f003.bin").exists()
        assert t.mkdirs([f"{G}/new/deep/er"])[0].status == "ok" and fake.local(f"{G}/new/deep/er").is_dir()
        r = t.delete_batch([f"{G}/g2/sub0/f000.bin", f"{G}/g2/none"])
        assert [x.status for x in r] == ["ok", "error"] and "not found" in r[1].message
        r = t.delete_batch([f"{G}/g2"], recursive=True)
        assert r[0].status == "ok" and not fake.local(f"{G}/g2").exists()
        for top in ("ms0:/PSP", "ms0:/PSP/GAME", "ms0:/PSP/GAME/PSPURP", G, "ms0:/x"):
            assert t.delete_batch([top], recursive=True)[0].code == pt.XE_ROOT, top


def test_many_stat_paths_are_split(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    with pt.PspTransfer.connect(fake.connector) as t:
        paths = [f"{G}/very/long/folder/name/to/fill/the/payload/file{i:05}.dat" for i in range(400)]
        st = t.stat(paths)
    assert len(st) == 400 and all(v is None for v in st.values())
    assert sum(1 for typ, _ in fake.log if typ == pt.T_STAT) > 1


def test_pull(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, 3)
    with pt.PspTransfer.connect(fake.connector) as t:
        t.push_batch(items)
        r = t.pull([(items[0].dest, tmp_path / "out/a.bin"), (f"{G}/none", tmp_path / "out/b.bin"),
                    (items[2].dest, tmp_path / "out/c.bin")])
    assert [f.status for f in r.files] == ["ok", "error", "ok"]
    assert (tmp_path / "out/a.bin").read_bytes() == items[0].src.read_bytes()
    assert (tmp_path / "out/c.bin").read_bytes() == items[2].src.read_bytes()
    assert not (tmp_path / "out/b.bin").exists()


def test_cancel_keeps_finished_files(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, 40, 200_000)
    fake.slow = 0.005
    ev = threading.Event()

    def prog(done, total, fd, ft, cur):
        if fd >= 5:
            ev.set()
    t = pt.PspTransfer.connect(fake.connector)
    with pytest.raises(Cancelled):
        t.push_batch(items, progress=prog, cancel=ev)
    time.sleep(0.2)
    card = tmp_path / "card"
    done = [it for it in items if fake.local(it.dest).exists()]
    assert 5 <= len(done) < 40
    for it in done:
        assert fake.local(it.dest).read_bytes() == it.src.read_bytes()


def test_unavailable_messages(tmp_path: Path) -> None:
    ok, why = pt.available(pt.tcp_connector(port=1))
    assert not ok and "relay" in why

    import socket

    def silent():
        a, b = socket.socketpair()
        threading.Timer(5, b.close).start()
        return a
    t0 = time.monotonic()
    with pytest.raises(pt.LinkUnavailable):
        pt.PspTransfer.connect(silent, hello_timeout=0.3)
    assert time.monotonic() - t0 < 2


def test_complete_part_is_only_renamed(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    src = tmp_path / "a.bin"
    src.write_bytes(os.urandom(10_000))
    dest = f"{G}/c/a.bin"
    part = fake.local(dest + ".part")
    part.parent.mkdir(parents=True)
    part.write_bytes(src.read_bytes())
    with pt.PspTransfer.connect(fake.connector) as t:
        r = t.push_batch([pt.PushItem(src, dest)], resume=True)
    assert r.ok and r.files[0].resumed_from == 10_000 and r.bytes_sent == 0
    assert fake.local(dest).read_bytes() == src.read_bytes() and not part.exists()


def test_clock_get_set(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    with pt.PspTransfer.connect(fake.connector) as t:
        c = t.get_clock()
        assert c.utc == 1_700_000_000 and c.tz_offset_min == 0 and not c.dst
        c = t.set_clock(utc=1_800_000_000, tz_offset_min=120, dst=True)
        assert (c.utc, c.tz_offset_min, c.dst) == (1_800_000_000, 120, True)
        c = t.set_clock(tz_offset_min=-300)
        assert (c.utc, c.tz_offset_min, c.dst) == (1_800_000_000, -300, True)
        with pytest.raises(pt.TransferError):
            t.set_clock(tz_offset_min=7)
        with pytest.raises(pt.TransferError):
            t.set_clock(utc=5)
        fake.clock_sync = False
        with pytest.raises(pt.TransferError) as e:
            t.set_clock(tz_offset_min=60)
        assert e.value.code == pt.XE_OFF
        assert t.set_clock(tz_offset_min=60, manual=True).tz_offset_min == 60
    fake2 = FakePsp(tmp_path / "card2", in_launcher=False)
    with pt.PspTransfer.connect(fake2.connector) as t:
        for manual in (False, True):
            with pytest.raises(pt.TransferError) as e:
                t.set_clock(tz_offset_min=60, manual=manual)
            assert e.value.code == pt.XE_BUSY


def test_fake_renames_in_place_across_folders_like_the_psp(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    with pt.PspTransfer.connect(fake.connector) as t:
        t.push_batch([pt.PushItem(b"x", f"{G}/a/f.bin")])
        seq = t._next()   # straight to the engine, past the library's guard
        t._w.send(pt.T_RENAME, seq, f"{G}/a/f.bin\0{G}/b/g.bin".encode())
        assert t._wait_result(seq)[0] == 0
    assert fake.local(f"{G}/a/g.bin").exists() and not fake.local(f"{G}/b").exists()


def test_relay_never_starts_off_linux(monkeypatch, tmp_path: Path) -> None:
    from pspurp.core import link_relay
    monkeypatch.setattr(link_relay, "LINUX", False)
    monkeypatch.setattr(link_relay.subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("started")))
    assert link_relay.ensure_relay() is None and link_relay.relay_binary() is None
    assert not link_relay.usb_setup_needed() and link_relay.install_usb_rule()[0] is False


def test_relay_shares_a_running_one(monkeypatch, tmp_path: Path) -> None:
    from pspurp.core import link_relay
    monkeypatch.setattr(link_relay, "LINUX", True)
    monkeypatch.setattr(link_relay, "port_open", lambda port, host="127.0.0.1": True)
    monkeypatch.setattr(link_relay.subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("started")))
    assert link_relay.ensure_relay() is None


def test_relay_starts_ours_and_stops_it(monkeypatch, tmp_path: Path) -> None:
    from pspurp.core import link_relay
    fake_exe = tmp_path / "usbhostfs_pc"
    fake_exe.write_text("#!/bin/sh\nexec sleep 30\n")
    fake_exe.chmod(0o755)
    monkeypatch.setattr(link_relay, "LINUX", True)
    monkeypatch.setattr(link_relay, "port_open", lambda port, host="127.0.0.1": False)
    monkeypatch.setattr(link_relay, "relay_binary", lambda: str(fake_exe))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    root = link_relay.ensure_relay()
    assert root == tmp_path / "cache" / "pspurp" / "host0" and link_relay.ours_running()
    assert link_relay.ensure_relay() == root   # idempotent
    link_relay.stop_relay()
    assert not link_relay.ours_running()


def _fake_link(tmp_path: Path, mode: int = 0o664, age: float = 60.0):
    sysd, dev = tmp_path / "sys", tmp_path / "dev"
    d = sysd / "3-1"
    d.mkdir(parents=True)
    for k, v in {"idVendor": "054c", "idProduct": "01c9", "busnum": "3", "devnum": "7"}.items():
        (d / k).write_text(v + "\n")
    node = dev / "003" / "007"
    node.parent.mkdir(parents=True)
    node.write_text("")
    node.chmod(mode)
    now = node.stat().st_ctime + age
    return sysd, dev, node, now


def _needed(link_relay, sysd, dev, now, relay_up=False, rule_dirs=()):
    return link_relay.usb_setup_needed(sysd, dev, relay_up=relay_up, rule_dirs=rule_dirs, now=now)


root_only = pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root can open anything")


@root_only
def test_usb_no_access_prompts(monkeypatch, tmp_path: Path) -> None:
    from pspurp.core import link_relay
    monkeypatch.setattr(link_relay, "LINUX", True)
    sysd, dev, node, now = _fake_link(tmp_path, 0o444)
    assert link_relay.link_device_nodes(sysd, dev) == [node]
    assert link_relay.usb_access(sysd, dev, now) == link_relay.ACCESS_DENIED
    assert _needed(link_relay, sysd, dev, now) is True
    monkeypatch.setattr(link_relay, "port_open", lambda port, host="127.0.0.1": True)
    monkeypatch.setattr(link_relay, "ours_running", lambda: True)   # only our own relay listens: proves nothing
    assert link_relay.usb_setup_needed(sysd, dev, rule_dirs=(), now=now) is True


@root_only
def test_usb_fresh_node_is_settling_not_denied(monkeypatch, tmp_path: Path) -> None:
    from pspurp.core import link_relay
    monkeypatch.setattr(link_relay, "LINUX", True)
    sysd, dev, node, now = _fake_link(tmp_path, 0o444, age=1.0)   # udev hasn't applied MODE / ACL yet
    assert link_relay.usb_access(sysd, dev, now) == link_relay.ACCESS_SETTLING
    assert _needed(link_relay, sysd, dev, now) is False
    node.unlink()   # sysfs entry ahead of the /dev node
    assert link_relay.usb_access(sysd, dev, now) == link_relay.ACCESS_SETTLING


def test_usb_busy_device_is_not_no_permission(monkeypatch, tmp_path: Path) -> None:
    """A relay holding the device (an open would give EBUSY): we never open it, only look at its permissions."""
    from pspurp.core import link_relay
    monkeypatch.setattr(link_relay, "LINUX", True)
    sysd, dev, node, now = _fake_link(tmp_path, 0o666)
    real_open = os.open
    monkeypatch.setattr(os, "open", lambda p, *a, **k: (_ for _ in ()).throw(OSError(16, "busy"))
                        if str(p) == str(node) else real_open(p, *a, **k))
    assert link_relay.usb_access(sysd, dev, now) == link_relay.ACCESS_OK
    assert _needed(link_relay, sysd, dev, now) is False


@root_only
def test_usb_relay_answering_never_prompts(monkeypatch, tmp_path: Path) -> None:
    from pspurp.core import link_relay
    monkeypatch.setattr(link_relay, "LINUX", True)
    sysd, dev, node, now = _fake_link(tmp_path, 0o444)
    assert _needed(link_relay, sysd, dev, now, relay_up=True) is False
    monkeypatch.setattr(link_relay, "port_open", lambda port, host="127.0.0.1": True)   # devhost.sh's relay
    monkeypatch.setattr(link_relay, "ours_running", lambda: False)
    assert link_relay.usb_setup_needed(sysd, dev, rule_dirs=(), now=now) is False


def test_usb_acl_or_mode_ok(monkeypatch, tmp_path: Path) -> None:
    from pspurp.core import link_relay
    monkeypatch.setattr(link_relay, "LINUX", True)
    sysd, dev, node, now = _fake_link(tmp_path, 0o664)   # owner rw (here: us, like a uaccess ACL entry)
    assert link_relay.usb_access(sysd, dev, now) == link_relay.ACCESS_OK
    monkeypatch.setattr(link_relay.os, "access", lambda p, m: False)   # access(2) says no, but o+rw is set
    node.chmod(0o666)
    assert link_relay.usb_access(sysd, dev, now) == link_relay.ACCESS_OK
    monkeypatch.undo()
    monkeypatch.setattr(link_relay, "LINUX", True)
    monkeypatch.setattr(link_relay.os, "access", lambda p, m: True)    # an ACL grants rw on a 0664 root node
    node.chmod(0o444)
    assert link_relay.usb_access(sysd, dev, now) == link_relay.ACCESS_OK
    assert _needed(link_relay, sysd, dev, now) is False


@root_only
def test_usb_existing_rule_means_no_prompt(monkeypatch, tmp_path: Path) -> None:
    from pspurp.core import link_relay
    monkeypatch.setattr(link_relay, "LINUX", True)
    sysd, dev, node, now = _fake_link(tmp_path, 0o444)
    rules = tmp_path / "rules.d"
    rules.mkdir()
    (rules / "50-psplink.rules").write_text("# PSPLink 054c 01c9\n")
    assert not link_relay.rule_installed((rules,))   # a comment isn't a rule
    (rules / "50-psplink.rules").write_text('SUBSYSTEM=="usb", ATTR{idVendor}=="054c", ATTR{idProduct}=="01c9", '
                                           'SYMLINK+="psp", MODE="0666", TAG+="uaccess"\n')
    assert link_relay.rule_installed((rules,))
    assert _needed(link_relay, sysd, dev, now, rule_dirs=(rules,)) is False


def test_usb_prompt_waits_and_never_while_connected(monkeypatch) -> None:
    """The controller: never asks while a relay is connected or the link is up; asks once after 3 denied ticks."""
    import types
    import PySide6.QtWidgets as qw
    from pspurp.core import link_relay
    from pspurp.core import psp_link as pl
    from pspurp.ui.psp_link_ui import PspLinkController
    shown = []

    class Box:
        Question = Yes = No = 0

        def __init__(self, *a):
            shown.append(a)

        def button(self, _b):
            return types.SimpleNamespace(setText=lambda _t: None)

        def exec(self):
            return 1   # "Not now"

    monkeypatch.setattr(qw, "QMessageBox", Box)
    monkeypatch.setattr(link_relay, "usb_setup_needed", lambda *a, **k: True)
    c = types.SimpleNamespace(_asked_usb=False, _usb_denied_ticks=0, USB_DENIED_TICKS=3, page=None,
                              m=types.SimpleNamespace(state=pl.NOT_CONNECTED))
    for _ in range(5):
        PspLinkController._usb_setup(c, connected=True)
    c.m.state = pl.CONNECTED
    for _ in range(5):
        PspLinkController._usb_setup(c)
    assert not shown and not c._asked_usb
    c.m.state = pl.NOT_CONNECTED
    PspLinkController._usb_setup(c)
    PspLinkController._usb_setup(c)
    PspLinkController._usb_setup(c, connected=True)   # a relay connects: the count starts over
    PspLinkController._usb_setup(c)
    PspLinkController._usb_setup(c)
    assert not shown
    PspLinkController._usb_setup(c)
    assert len(shown) == 1 and c._asked_usb
    PspLinkController._usb_setup(c)
    assert len(shown) == 1


def test_batch_totals_go_first_to_a_v3_link(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    fake.version = 3                                         # v4 sends the totals in SBEGIN instead
    items = mk(tmp_path, n=5, size=1000)
    with pt.PspTransfer.connect(fake.connector) as t:
        r = t.push_batch(items, label="ARR World")
        assert all(f.status == "ok" for f in r.files)
        again = t.push_batch(items, label="ARR World")      # nothing to send: no BATCH either
        assert all(f.status != "error" for f in again.files)
    sizes = sum(os.path.getsize(i.src) for i in items)
    assert fake.batches == [(5, sizes, "ARR World")]
    types = [ty for ty, _ in fake.log]
    assert types.index(pt.T_BATCH) < types.index(pt.T_PUT)


def test_no_batch_for_an_older_link(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    fake.version = 2                                         # it would end the session on an unknown message
    items = mk(tmp_path, n=3, size=500)
    with pt.PspTransfer.connect(fake.connector) as t:
        r = t.push_batch(items, label="x")
        assert all(f.status == "ok" for f in r.files)
    assert fake.batches == [] and pt.T_BATCH not in [ty for ty, _ in fake.log]


def test_batch_label_names_the_game(monkeypatch) -> None:
    from pspurp.core import cardfs
    monkeypatch.setattr(cardfs, "TITLE_OF", lambda gid: {"e67": "ARR World"}.get(gid, ""))
    g = "ms0:/PSP/GAME/PSPURP/games"
    assert cardfs.batch_label([f"{g}/e67/game/data.pak", f"{g}/e67/cover.png"]) == "ARR World"
    assert cardfs.batch_label([f"{g}/zz/a"]) == "Game files"
    assert cardfs.batch_label([f"{g}/e67/a", f"{g}/zz/b"]) == "2 games"
    assert cardfs.batch_label(["ms0:/PSP/GAME/PSPURP/players/love/EBOOT.PBP"]) == "PSPURP players"
    assert cardfs.batch_label(["ms0:/PSP/PSPURP/x.txt", f"{g}/e67/a"]) == "PSPURP files"
    monkeypatch.setattr(cardfs, "TITLE_OF", lambda gid: {"jp": "ゆめにっき", "fr": "Café", "x": "💀💀"}[gid])
    assert cardfs.batch_label([f"{g}/jp/a"]) == "yumenitki"      # the PSP's font has no kana
    assert cardfs.batch_label([f"{g}/fr/a"]) == "Café"
    assert cardfs.batch_label([f"{g}/x/a"]) == ":skull::skull:"


def test_label_bytes_are_capped_on_a_character_boundary() -> None:
    assert pt._label_bytes("") == b"" and pt._label_bytes(None) == b""
    assert pt._label_bytes("ARR World") == b"ARR World"
    lab = pt._label_bytes("é" * 40)                          # 2 bytes each: 63 would cut the 32nd in half
    assert len(lab) == 62 and lab.decode("utf-8") == "é" * 31
    assert len(pt._label_bytes("x" * 100)) == pt.LABEL_MAX


def test_lost_space_over_the_link_lists_the_whole_card(tmp_path: Path) -> None:
    from pspurp.core import card_health, cardfs
    fake = FakePsp(tmp_path / "card")
    for rel, n in (("PSP/GAME/X/EBOOT.PBP", 70_000), ("ISO/a.iso", 40_000), ("top.txt", 1)):
        f = fake.local(f"ms0:/{rel}")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x" * n)
    cl = fake.cluster
    alloc = (3 + 2 + 1) * cl + 4 * cl                      # files + PSP, GAME, X, ISO folders
    with pt.PspTransfer.connect(fake.connector) as t:
        fs = cardfs.LinkCardFS(cardfs.PspTransferLink(t))
        top = fs.manifest("", recursive=False)
        assert set(top) == {"ISO", "PSP", "top.txt"}
        fake.free_bytes = (16 << 30) - alloc
        assert card_health.measure_lost_link(fs) == 0
        fake.free_bytes = (16 << 30) - alloc - (50 << 20)
        assert card_health.measure_lost_link(fs) == 50 << 20


def test_a_reader_past_its_deadline_still_takes_what_arrived():
    """A busy PC side (e.g. the UI thread holding the GIL) can wake the reader after its deadline: data the PSP
    already sent must count, not end the session as "the PSP stopped answering"."""
    import socket as _s
    from pspurp.core import psplink_transfer as _pt
    a, b = _s.socketpair()
    try:
        w = _pt._Wire(a, 5.0)
        b.sendall(b"hello")
        import time as _t
        _t.sleep(0.05)
        assert w.read_exact(5, timeout=0.0) == b"hello"         # deadline already over, data waiting: fine
        with pytest.raises(_pt.LinkTimeout):
            w.read_exact(1, timeout=0.05)                         # nothing sent: still a timeout
        w.wsock.close()
    finally:
        a.close()
        b.close()


# ---- engine v4: streamed (journaled) batches ------------------------------------------------------------------

def _card(fake: FakePsp, dest: str) -> Path:
    return fake.local(dest)


def _no_leftovers(fake: FakePsp) -> None:
    assert not list(fake.root.rglob("*.part"))
    assert not fake.journal.exists()


def test_stream_writes_new_files_straight_to_their_names(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, n=12, size=2000)
    with pt.PspTransfer.connect(fake.connector) as t:
        r = t.push_batch(items, label="ARR World")
    assert r.ok and all(f.status == "ok" for f in r.files)
    for it in items:
        lp = _card(fake, it.dest)
        assert lp.read_bytes() == it.src.read_bytes()
        assert abs(int(lp.stat().st_mtime) - int(it.src.stat().st_mtime)) <= 2
    types = [ty for ty, _ in fake.log]
    assert types.index(pt.T_SBEGIN) < types.index(pt.T_PUT) < types.index(pt.T_SCOMMIT)
    assert pt.T_BATCH not in types                           # SBEGIN carries the totals
    assert fake.batches == [(12, sum(os.path.getsize(i.src) for i in items), "ARR World")]
    assert fake.ops["rename"] == 0 and fake.ops["open"] == 12 and fake.ops["chstat"] == 12
    _no_leftovers(fake)


def test_stream_replaced_files_still_go_through_part(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, n=6, size=1500)
    with pt.PspTransfer.connect(fake.connector) as t:
        assert t.push_batch(items).ok
        for it in items:
            it.src.write_bytes(os.urandom(1700))
            os.utime(it.src, (time.time() + 100, time.time() + 100))
        fake.ops.clear()
        r = t.push_batch(items)
    assert r.ok and all(f.status == "ok" for f in r.files)
    assert all(_card(fake, it.dest).read_bytes() == it.src.read_bytes() for it in items)
    assert fake.ops["rename"] == 6 and fake.ops["remove"] == 6
    _no_leftovers(fake)


def test_stream_cuts_memory_stick_work_for_new_files(tmp_path: Path) -> None:
    from pspurp.core.psplink_fake import estimate_ms
    cost = {}
    for v in (3, 4):
        fake = FakePsp(tmp_path / f"card{v}")
        fake.version = v
        with pt.PspTransfer.connect(fake.connector) as t:
            assert t.push_batch(mk(tmp_path / f"s{v}", n=30, size=800)).ok
        cost[v] = estimate_ms(fake.ops) / 30
    assert cost[3] == pytest.approx(105.0) and cost[4] == pytest.approx(65.0)


def test_stream_unplug_mid_batch_leaves_no_half_file_and_resumes(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, n=8, size=4000)
    fake.drop_after = 4000 * 3 + 1500                        # cable out in file 4
    with pt.PspTransfer.connect(fake.connector) as t:
        with pytest.raises(pt.LinkLost):
            t.push_batch(items)
    kept = [it for it in items if _card(fake, it.dest).exists()]
    assert 1 <= len(kept) <= 3                                 # finished files stay, no cut-off one
    assert all(_card(fake, it.dest).read_bytes() == it.src.read_bytes() for it in kept)
    assert not list(fake.root.rglob("*.part"))
    fake.drop_after = None
    with pt.PspTransfer.connect(fake.connector) as t:
        assert not t.hello.journal_pending                    # the engine cleaned up itself: nothing to check
        r = t.push_batch(items)
    assert r.ok and sum(f.status == "skipped" for f in r.files) == len(kept)
    assert all(_card(fake, it.dest).read_bytes() == it.src.read_bytes() for it in items)
    _no_leftovers(fake)


def test_stream_crash_mid_batch_is_recovered_from_the_journal(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, n=8, size=4000)
    fake.crash_after = 4000 * 3 + 1500                       # power gone in file 4: the half file stays
    with pt.PspTransfer.connect(fake.connector) as t:
        with pytest.raises(pt.LinkLost):
            t.push_batch(items)
    half = [it for it in items if _card(fake, it.dest).exists()
            and _card(fake, it.dest).read_bytes() != it.src.read_bytes()]
    assert len(half) == 1 and fake.journal.exists()
    fake.crash_after = None
    with pt.PspTransfer.connect(fake.connector) as t:
        assert t.hello.journal_pending
        r = t.push_batch(items)
        assert not t.hello.journal_pending
    assert fake.recovered == 1
    assert r.ok and sum(f.status == "skipped" for f in r.files) >= 2   # resumed after the last complete file
    assert all(_card(fake, it.dest).read_bytes() == it.src.read_bytes() for it in items)
    _no_leftovers(fake)


def test_recover_alone_removes_half_files(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, n=4, size=3000)
    fake.crash_after = 3000 + 100
    with pt.PspTransfer.connect(fake.connector) as t:
        with pytest.raises(pt.LinkLost):
            t.push_batch(items)
    fake.crash_after = None
    with pt.PspTransfer.connect(fake.connector) as t:
        assert t.hello.journal_pending and t.recover() == 1
    on_card = [it for it in items if _card(fake, it.dest).exists()]
    assert all(_card(fake, it.dest).read_bytes() == it.src.read_bytes() for it in on_card) and len(on_card) == 1
    _no_leftovers(fake)


def test_stream_verify_list_catches_a_file_that_is_not_there(tmp_path: Path) -> None:
    class Liar(FakePsp):                                     # says ok once, but the file is gone (like the FAT
        lied = False                                         # rename that renamed in place)

        def _put(self, flags, seq, pl):
            out = super()._put(flags, seq, pl)
            if not Liar.lied:
                Liar.lied = True
                self.local(pl[pt._PUT.size:].decode()).unlink()
            return out
    fake = Liar(tmp_path / "card")
    items = mk(tmp_path, n=5, size=1000)
    with pt.PspTransfer.connect(fake.connector) as t:
        r = t.push_batch(items)
    assert r.ok and all(_card(fake, it.dest).read_bytes() == it.src.read_bytes() for it in items)
    assert [ty for ty, _ in fake.log].count(pt.T_PUT) == 6     # the missing one was sent again
    _no_leftovers(fake)


def test_stream_direct_never_overwrites_a_file_that_appeared(tmp_path: Path, monkeypatch) -> None:
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, n=4, size=1000)
    orig = pt.PspTransfer._plan

    def plan_then_appear(self, prep, *a, **kw):
        out = orig(self, prep, *a, **kw)
        lp = fake.local(items[0].dest)                       # the launcher wrote it after the PC looked
        lp.parent.mkdir(parents=True, exist_ok=True)
        lp.write_bytes(b"old")
        return out
    monkeypatch.setattr(pt.PspTransfer, "_plan", plan_then_appear)
    with pt.PspTransfer.connect(fake.connector) as t:
        r = t.push_batch(items, compare="none")
    assert r.ok and _card(fake, items[0].dest).read_bytes() == items[0].src.read_bytes()
    assert fake.ops["rename"] == 1                             # that one went .part -> rename
    _no_leftovers(fake)


def test_stream_falls_back_on_older_links(tmp_path: Path) -> None:
    for v in (2, 3):
        fake = FakePsp(tmp_path / f"card{v}")
        fake.version = v
        items = mk(tmp_path / f"s{v}", n=5, size=700)
        with pt.PspTransfer.connect(fake.connector) as t:
            assert not t.hello.journal_pending
            r = t.push_batch(items)
            assert t.recover() == 0
        assert r.ok and fake.ops["rename"] == 5
        types = [ty for ty, _ in fake.log]
        assert pt.T_SBEGIN not in types and pt.T_RECOVER not in types and pt.T_SCOMMIT not in types


def test_stream_off_and_staging_pushes_keep_the_old_path(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, n=4, size=700)
    with pt.PspTransfer.connect(fake.connector) as t:
        assert t.push_batch(items, stream=False).ok
        stage = [pt.PushItem(it.src, it.dest.replace("/g1/", "/g1.stage/")) for it in items]
        assert t.push_batch(stage, direct=True, set_mtime=False, compare="none").ok
    assert pt.T_SBEGIN not in [ty for ty, _ in fake.log]


def test_stream_in_a_game_keeps_a_journal_with_busy_entries(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, n=4, size=3000)
    fake.crash_after = 3000 + 100
    with pt.PspTransfer.connect(fake.connector) as t:
        with pytest.raises(pt.LinkLost):
            t.push_batch(items)
    fake.crash_after = None
    fake.in_launcher = False                                 # a game runs now: games/ is off limits
    other = tmp_path / "save.bin"
    other.write_bytes(b"s" * 100)
    with pt.PspTransfer.connect(fake.connector) as t:
        assert t.hello.journal_pending
        r = t.push_batch([pt.PushItem(other, "ms0:/PSP/SAVEDATA/X/save.bin")])
    assert r.ok and fake.journal.exists() and fake.recovered == 0   # kept for later, the push used .part
    assert fake.ops["rename"] == 1
    fake.in_launcher = True
    with pt.PspTransfer.connect(fake.connector) as t:
        assert t.recover() == 1
    _no_leftovers(fake)


def test_a_slow_card_with_batched_answers_is_not_a_lost_link(tmp_path: Path) -> None:
    """HW 2026-12-05: the PSP answered every ~100 files; with MBs already in the pipe the PC heard nothing for longer
    than its 20 s limit and dropped a healthy link mid-batch. The limit now grows with the unanswered data."""
    fake = FakePsp(tmp_path / "card")
    fake.reply_every, fake.slow_file = 40, 0.03              # ~1.2 s between answers
    items = mk(tmp_path, n=80, size=500)
    with pt.PspTransfer.connect(fake.connector, timeout=0.6) as t:   # silence limit 0.6 s + the pipe's share
        for stream in (False, True):
            r = t.push_batch(items, compare="none", stream=stream)
            assert r.ok and all(f.status == "ok" for f in r.files)


def _roomy(fake: FakePsp) -> socket.socket:
    """The fake's socket with room for 128 KB, so the PC has sent it all and only waits."""
    s = fake.connector()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
    return s


def test_a_big_file_over_slow_wifi_is_not_a_lost_link(tmp_path: Path) -> None:
    """HW Slim 2026-12-28: over Wi-Fi the last MBs of a big file were still in the buffers when the limit (reckoned at
    256 KB/s) ran out: the link was dropped and the file sent from the start, again and again."""
    fake = FakePsp(tmp_path / "card")
    # 128 KB answered after 3.25 s; silence allowed: 0.6 + 0.5 (file) + 128 KB / rate = 3.8 s at 48 KB/s, 1.6 s at 256
    fake.slow_file = 3.25
    connects = []

    def connector():
        connects.append(1)
        return _roomy(fake)
    with pt.PspTransfer.connect(connector, timeout=0.6) as t:
        r = t.push_batch(mk(tmp_path, n=1, size=128 * 1024), compare="none")
    assert r.ok and len(connects) == 1


def test_a_link_that_dies_near_the_end_of_a_big_file_is_noticed_soon(tmp_path: Path, monkeypatch) -> None:
    """Only what the buffers can still hold is waited for, not the whole unanswered file: 150 MB took 54 min."""
    monkeypatch.setattr(pt.PspTransfer, "PIPE_MAX", 64 * 1024, raising=False)
    fake = FakePsp(tmp_path / "card")
    it = mk(tmp_path, n=1, size=1 << 20)[0]                  # the whole file reckoned: 22 s
    save = pt.PushItem(b"new save", "ms0:/PSP/SAVEDATA/X/save.bin")
    fake.hang_after = (1 << 20) - 32 * 1024                  # the PC has sent everything by then and only waits
    connects = []

    def connector():
        connects.append(time.monotonic())
        return fake.connector()
    with pt.PspTransfer.connect(connector, timeout=0.6) as t:
        with pytest.raises(pt.LinkLost):                     # no answer: never counted as written
            t.push_batch([it, save], compare="none")
        assert time.monotonic() - connects[0] < 10
        assert not fake.local(save.dest).exists()
    fake.hang_after = (1 << 20) - 32 * 1024
    with pt.PspTransfer.connect(connector, timeout=0.6) as t:
        r = t.push_batch([it, save], compare="none", reconnect_wait=10)
    assert r.ok and len(connects) == 3                       # one reconnect, then the file and what follows it
    assert fake.local(it.dest).read_bytes() == it.src.read_bytes()
    assert fake.local(save.dest).read_bytes() == b"new save"


def test_the_buffers_hold_no_more_than_the_wait_reckons_with() -> None:
    """PIPE_MAX against real sockets with the app's and the relay's (usbhostfs_pc tun_thread) sizes, drained slowly;
    a sender on a full pipe must move again within SEND_STALL at PIPE_RATE."""
    with socket.create_server(("127.0.0.1", 0)) as srv:
        s = pt.tcp_connector("127.0.0.1", srv.getsockname()[1])()
        c, _ = srv.accept()
    with s, c:
        for opt in (socket.SO_RCVBUF, socket.SO_SNDBUF):
            c.setsockopt(socket.SOL_SOCKET, opt, 4 << 20)
        sent = [0]

        def tx() -> None:
            try:
                while True:
                    s.sendall(bytes(65536))
                    sent[0] += 65536
            except OSError:
                pass
        threading.Thread(target=tx, daemon=True).start()
        time.sleep(0.5)
        got = moved_at = held = gap = 0
        last = sent[0]
        while got < 40 << 20:
            got += len(c.recv(65536))
            time.sleep(0.002)
            held = max(held, sent[0] - got)
            if sent[0] != last:
                gap, last, moved_at = max(gap, got - moved_at), sent[0], got
        s.shutdown(socket.SHUT_RDWR)
    assert held + (1 << 20) <= pt.PspTransfer.PIPE_MAX, held
    assert gap / pt.PspTransfer.PIPE_RATE < pt._Wire.SEND_STALL, gap


def test_thousands_of_simple_requests_never_deadlock(tmp_path: Path) -> None:
    """pull / delete_batch / mkdirs / folder listings of thousands of items: replies are read while sending
    (a window), else both sides block on full socket buffers (CRITIC F1: 1000 deletes hung against the fake)."""
    fake = FakePsp(tmp_path / "card")
    d = fake.root / "PSP/GAME/many"
    d.mkdir(parents=True)
    for i in range(3000):
        (d / f"f{i:04}.bin").write_bytes(b"x")
    paths = [f"ms0:/PSP/GAME/many/f{i:04}.bin" for i in range(3000)]
    out: list = []
    with pt.PspTransfer.connect(fake.connector) as t:
        th = threading.Thread(target=lambda: out.append(t.pull([(p, tmp_path / "pulled" / p[-9:]) for p in paths])),
                              daemon=True)
        th.start()
        th.join(30)
        assert not th.is_alive(), "pull of 3000 files hung"
        assert [r.status for r in out.pop().files] == ["ok"] * 3000 and len(list((tmp_path / "pulled").iterdir())) == 3000
        th = threading.Thread(target=lambda: out.append(t.delete_batch(paths)), daemon=True)
        th.start()
        th.join(30)
        assert not th.is_alive(), "delete_batch of 3000 files hung"
        assert [r.status for r in out[0]] == ["ok"] * 3000 and not any(d.iterdir())
        dirs = [f"ms0:/PSP/GAME/many/d{i:04}" for i in range(3000)]
        th = threading.Thread(target=lambda: out.append(t.mkdirs(dirs)), daemon=True)
        th.start()
        th.join(30)
        assert not th.is_alive(), "mkdirs of 3000 folders hung"
        th = threading.Thread(target=lambda: out.append(t._manifests(dirs)), daemon=True)
        th.start()
        th.join(30)
        assert not th.is_alive(), "3000 folder listings hung"
        assert out[2] == {x: {} for x in dirs}


def test_a_small_push_waits_for_few_round_trips(tmp_path: Path) -> None:
    """One journaled 1-file push: the PC waits for the lookup, the space check, the stream (SBEGIN is answered in it)
    and the verify; SCOMMIT is not waited for. 4 round trips (was 6), what WiFi's ~100+ ms round trips multiply."""
    from pspurp.core.psplink_fake import CostedFakePsp
    fake = CostedFakePsp(tmp_path / "card", rtt=0.2, costs=False)
    with pt.PspTransfer.connect(fake.connector) as t:
        t0 = time.monotonic()
        r = t.push_batch([pt.PushItem(b"x" * 4096, f"{G}/one/a.bin")])
        dt = time.monotonic() - t0
        assert r.ok and r.files[0].status == "ok"
        assert 0.75 < dt < 1.0, dt
        assert t.stat([f"{G}/one/a.bin"])[f"{G}/one/a.bin"].size == 4096
        assert [typ for typ, _ in fake.log[1:]] == [pt.T_STAT, pt.T_STATFS, pt.T_SBEGIN, pt.T_PUT, pt.T_STAT,
                                                     pt.T_SCOMMIT, pt.T_STAT]
    assert not fake.journal.exists()          # the unanswered SCOMMIT still removed the journal


def test_a_refused_journal_mid_stream_writes_the_part_way(tmp_path: Path) -> None:
    """SBEGIN isn't waited for: when the PSP can't keep the journal, it writes every file the .part way and the PC's
    verify still passes (nothing is deleted as a 'wrong direct file')."""
    fake = FakePsp(tmp_path / "card")
    real = fake._cmd

    def no_journal(typ, flags, seq, pl):
        if typ == pt.T_SBEGIN:
            files, nbytes, ll = pt._SBEGIN.unpack_from(pl)
            fake._read(ll)
            fake._result(seq, 0x80010005)      # I/O error writing the journal
            return None
        return real(typ, flags, seq, pl)
    fake._cmd = no_journal
    items = mk(tmp_path, 6)
    with pt.PspTransfer.connect(fake.connector) as t:
        r = t.push_batch(items)
    assert r.ok and all(f.status == "ok" for f in r.files)
    for it in items:
        assert (fake.local(it.dest)).read_bytes() == it.src.read_bytes()


# ---- installs (staging folder + one rename): resume after a cut-off, leftovers tidied --------------------------

def _install_items(tmp: Path, n: int = 30, size: int = 5000) -> list:
    from pspurp.core import cardfs
    src = tmp / "isrc"
    src.mkdir(parents=True, exist_ok=True)
    out = []
    for i in range(n):
        f = src / f"f{i:02}.bin"
        f.write_bytes(os.urandom(size))
        out.append(cardfs.PushItem(f"PSP/GAME/PSPURP/games/new/d{i % 3}/{f.name}", f))
    return out


def test_a_cut_off_install_resumes_in_its_staging_folder(tmp_path: Path) -> None:
    """The link goes half-way through a new game: the files done stay in its staging folder (named after exactly these
    files), the next install sends only the rest, then the folder goes into place; no staging folder is left."""
    from pspurp.core import cardfs
    fake = FakePsp(tmp_path / "card")
    items = _install_items(tmp_path)
    fake.drop_after = 14 * 5000 + 100
    with pt.PspTransfer.connect(fake.connector) as t:
        fs = cardfs.LinkCardFS(cardfs.PspTransferLink(t, reconnect_wait=0))
        with pytest.raises(pt.LinkLost):
            fs.install_folder("PSP/GAME/PSPURP/games/new", items)
    games = fake.root / "PSP/GAME/PSPURP/games"
    stage = [d for d in games.iterdir() if ".pspurp-stage-" in d.name]
    assert len(stage) == 1 and not (games / "new").exists()
    kept = len([f for f in stage[0].rglob("*") if f.is_file()])
    assert kept == 14                                  # the cut-off 15th file was deleted by the PSP
    fake.drop_after = None
    puts0 = sum(1 for typ, _ in fake.log if typ == pt.T_PUT)
    with pt.PspTransfer.connect(fake.connector) as t:
        fs = cardfs.LinkCardFS(cardfs.PspTransferLink(t))
        r = fs.install_folder("PSP/GAME/PSPURP/games/new", items)
    assert r.ok and len(r.done) == 30
    assert sum(1 for typ, _ in fake.log if typ == pt.T_PUT) - puts0 == 30 - kept     # only the missing ones
    for it in items:
        assert (fake.root / it.rel).read_bytes() == Path(it.src).read_bytes()
    assert [d.name for d in games.iterdir()] == ["new"]
    # other content (one file changed) never reuses that folder
    assert cardfs.staging_name("PSP/x", items=items) != cardfs.staging_name(
        "PSP/x", items=items[:-1] + [cardfs.PushItem(items[-1].rel, b"other")])


def test_install_leftovers_are_tidied(tmp_path: Path) -> None:
    """Next to a folder being installed: a staging folder of other content goes, a game folder moved aside whose
    install never finished comes back (its game folder is missing), one whose game folder is there goes."""
    from pspurp.core import cardfs, sync
    fake = FakePsp(tmp_path / "card")
    games = fake.root / "PSP/GAME/PSPURP/games"
    for d in ("x.pspurp-stage-1a2b3c", "b.pspurp-old-777777", "c", "c.pspurp-old-888888"):
        (games / d).mkdir(parents=True)
        (games / d / "pspurp.json").write_text("{}")
    (games / "b.pspurp-old-777777" / "RPG_RT.ldb").write_bytes(b"old")
    assert [d.name for d, inp in sync._list_game_dirs(fake.root) if inp] == ["c"]   # never a game meanwhile
    with pt.PspTransfer.connect(fake.connector) as t:
        fs = cardfs.LinkCardFS(cardfs.PspTransferLink(t))
        r = fs.install_folder("PSP/GAME/PSPURP/games/new", _install_items(tmp_path, 4))
    assert r.ok
    assert sorted(d.name for d in games.iterdir()) == ["b", "c", "new"]
    assert (games / "b" / "RPG_RT.ldb").read_bytes() == b"old"


def test_cancel_returns_at_once_on_a_stalled_card(tmp_path: Path) -> None:
    """Cancel while the sender sits in a send on a full pipe (slow card): the session ends now, not when the PSP has
    taken the next MB."""
    fake = FakePsp(tmp_path / "card")
    fake.slow = 1.0                       # 1 s per 64 KB: the pipe fills and stays full
    big = tmp_path / "big.bin"
    big.write_bytes(os.urandom(24 << 20))
    ev = threading.Event()
    t = pt.PspTransfer.connect(fake.connector)
    threading.Timer(0.5, ev.set).start()
    t0 = time.monotonic()
    with pytest.raises(Cancelled):
        t.push_batch([pt.PushItem(big, f"{G}/big/b.bin")], cancel=ev)
    assert time.monotonic() - t0 < 2.0
    fake.slow = 0.0
    assert t.statfs()[0] > 0                 # the cut-off session is reopened by the next op (REVIEW-S4b Street HW)


def test_stop_does_not_leave_a_dead_session(tmp_path: Path) -> None:
    """A Stop mid-copy cuts the session off (reset, so the PSP stops at once); every later op used to fail with
    "[Errno 9] Bad file descriptor" until a replug. The next op reopens it; finishing the copy works."""
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, 40, 200_000)
    fake.slow = 0.005
    ev = threading.Event()

    def prog(done, total, fd, ft, cur):
        if fd >= 5:
            ev.set()
    t = pt.PspTransfer.connect(fake.connector)
    try:
        with pytest.raises(Cancelled):
            t.push_batch(items, progress=prog, cancel=ev)
        assert t.closed
        fake.slow = 0.0
        assert t.stat([items[0].dest])[items[0].dest] is not None      # a read: new session
        assert not t.closed
        assert t.manifest(G)                                             # and again on the same one
        r = t.push_batch(items)                                          # the second sync finishes the copy
        assert r.ok, r.errors
        for it in items:
            assert fake.local(it.dest).read_bytes() == it.src.read_bytes()
        # a pull stopped mid-file too
        pulls = [(it.dest, tmp_path / "back" / f"{k}.bin") for k, it in enumerate(items[:6])]
        ev2 = threading.Event()
        with pytest.raises(Cancelled):
            t.pull(pulls, progress=lambda *a: ev2.set(), cancel=ev2)
        assert t.pull(pulls[:2]).ok
    finally:
        t.close()


def test_closed_session_is_not_reopened(tmp_path: Path) -> None:
    """close() ends the session for good, also after a Stop cut it off: no op opens a new one behind it."""
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, 20, 200_000)
    fake.slow = 0.005
    ev = threading.Event()
    t = pt.PspTransfer.connect(fake.connector)
    with pytest.raises(Cancelled):
        t.push_batch(items, progress=lambda done, total, fd, ft, cur: fd >= 2 and ev.set(), cancel=ev)
    t.close()
    with pytest.raises(pt.LinkLost):
        t.statfs()
    assert t.closed


def test_reopen_after_stop_fails_as_link_lost_when_the_psp_is_gone(tmp_path: Path, monkeypatch) -> None:
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, 20, 200_000)
    fake.slow = 0.005
    ev = threading.Event()
    t = pt.PspTransfer.connect(fake.connector)
    with pytest.raises(Cancelled):
        t.push_batch(items, progress=lambda done, total, fd, ft, cur: fd >= 2 and ev.set(), cancel=ev)

    def gone():
        raise pt.LinkUnavailable("PSP unplugged")
    t._connector = gone
    monkeypatch.setattr(pt.PspTransfer, "REOPEN_WAIT", 0.5)
    t0 = time.monotonic()
    with pytest.raises(pt.LinkLost, match="didn't come back"):
        t.statfs()
    assert time.monotonic() - t0 < 3


# ---- v5: a whole update in one stream (PF_IFOK) --------------------------------------------------------------

def _update_card(fake: FakePsp) -> tuple:
    g = fake.root / "PSP/GAME/PSPURP/games/g"
    g.mkdir(parents=True)
    (g / "pspurp.json").write_bytes(b"OLD-MANIFEST")
    (g / "a.bin").write_bytes(b"old a")
    (g / "x.bin").write_bytes(b"to delete")
    for f in g.iterdir():
        os.utime(f, (1.6e9, 1.6e9))
    return g, f"{G}/g/pspurp.json", f"{G}/g/a.bin", f"{G}/g/x.bin"


def _update_items(m: str, a: str, x: str) -> list:
    return [pt.PushItem(b"PROVISIONAL", m), pt.PushItem(b"", x, remove=True), pt.PushItem(b"", a, remove=True),
            pt.PushItem(b"new a, longer", a), pt.PushItem(b"FINAL-MANIFEST", m, ifok=True)]


def test_v5_update_in_one_stream(tmp_path: Path) -> None:
    """Provisional manifest, deletes, a replaced file (deleted first: written straight to its name) and the final
    manifest in ONE journaled batch; the final manifest is the one on the card (the provisional one, written to the
    same path earlier in the stream, is neither verified nor retried)."""
    fake = FakePsp(tmp_path / "card")
    g, m, a, x = _update_card(fake)
    with pt.PspTransfer.connect(fake.connector) as t:
        r = t.push_batch(_update_items(m, a, x))
    assert r.ok and [f.status for f in r.files] == ["ok"] * 5
    assert (g / "pspurp.json").read_bytes() == b"FINAL-MANIFEST" and (g / "a.bin").read_bytes() == b"new a, longer"
    assert not (g / "x.bin").exists()
    assert sum(1 for typ, _ in fake.log if typ == pt.T_SBEGIN) == 1
    assert fake.ops["rename"] == 2               # the two manifests (.part); a.bin went straight to its name
    _no_leftovers(fake)


def test_v5_a_failed_file_keeps_the_provisional_manifest(tmp_path: Path) -> None:
    fake = FakePsp(tmp_path / "card")
    g, m, a, x = _update_card(fake)
    fake.fail_paths = {a: 0x80010005}
    with pt.PspTransfer.connect(fake.connector) as t:
        r = t.push_batch(_update_items(m, a, x))
    st = [(f.status, f.code) for f in r.files]
    assert st[3] == ("error", 0x80010005) and st[4] == ("error", pt.XE_SKIP)
    assert (g / "pspurp.json").read_bytes() == b"PROVISIONAL"           # the game shows as Outdated, never complete
    # refused on the PC (the running game's folder): the PSP never sees it, the final is skipped here
    fake2 = FakePsp(tmp_path / "card2", busy_path=f"{G}/g/sub")
    g2, m2, a2, x2 = _update_card(fake2)
    with pt.PspTransfer.connect(fake2.connector) as t:
        items = _update_items(m2, a2, x2)
        items.insert(3, pt.PushItem(b"s", f"{G}/g/sub/s.bin"))
        r = t.push_batch(items)
    assert [f.code for f in r.files][3:] == [pt.XE_BUSY, 0, pt.XE_SKIP]
    assert (g2 / "pspurp.json").read_bytes() == b"PROVISIONAL"


def test_v5_stream_only_offered_to_v5_links(tmp_path: Path) -> None:
    from pspurp.core import cardfs
    for v, want in ((4, False), (5, True)):
        fake = FakePsp(tmp_path / f"c{v}")
        fake.version = v
        with pt.PspTransfer.connect(fake.connector) as t:
            assert cardfs.link_cardfs(t).can_stream() is want


def test_v5_replay_of_an_update_is_one_stream(tmp_path: Path) -> None:
    """The app's replay of a changed file in an existing game: one batch (was: provisional manifest, a delete round,
    the files, the final manifest = 3 batches); a file that fails leaves the provisional manifest."""
    import json
    from pspurp.core import cardfs, shadow as shm
    for fail in (False, True):
        fake = FakePsp(tmp_path / f"card{fail}")
        g = fake.root / "PSP/GAME/PSPURP/games/g1"
        g.mkdir(parents=True)
        for i in range(6):
            (g / f"f{i}.dat").write_bytes(b"x" * 100)
        (g / "pspurp.json").write_text(json.dumps({"game_id": "g1", "system": "rpgmaker", "build_hash": "b0",
                                                   "files": {f"f{i}.dat": [100, "h"] for i in range(6)}}))
        for f in g.iterdir():
            os.utime(f, (1.6e9, 1.6e9))
        with pt.PspTransfer.connect(fake.connector) as t:
            fs = cardfs.link_cardfs(t)
            sh = shm.ShadowCard(tmp_path / f"shadow{fail}")
            sh.verify(fs)
            before = sh.walk()
            rec = shm._Recorder(sh)
            src = tmp_path / f"new{fail}.dat"
            src.write_bytes(b"y" * 120)

            class SF:
                pass
            sf = SF()
            sf.src, sf.size, sf.sha = src, 120, "s"
            rec.copy(sf, sh.path("PSP/GAME/PSPURP/games/g1/f2.dat"), None, None)
            mp = sh.path("PSP/GAME/PSPURP/games/g1/pspurp.json")
            m = json.loads(mp.read_text())
            m["build_hash"] = "b1"
            m["files"]["f2.dat"] = [120, "s"]
            mp.write_text(json.dumps(m))
            ops = sh.diff(before, sh.walk(), rec)
            if fail:
                fake.fail_paths = {f"{G}/g1/f2.dat": 0x80010005}
            n0 = len(fake.log)
            res = sh.replay(fs, ops)
        assert sum(1 for typ, _ in fake.log[n0:] if typ in (pt.T_SBEGIN, pt.T_BATCH)) == 1
        card_m = json.loads((g / "pspurp.json").read_text())
        if fail:
            assert card_m["build_hash"] == "" and "PSP/GAME/PSPURP/games/g1/f2.dat" in res.failed
            assert "PSP/GAME/PSPURP/games/g1/pspurp.json" in res.failed
        else:
            assert card_m["build_hash"] == "b1" and not res.failed and (g / "f2.dat").read_bytes() == b"y" * 120


def test_replay_sends_changed_content_even_with_same_size_and_mtime(tmp_path: Path) -> None:
    """CRITIC review of 3047a91: a library file changed with the same size and the same (archive-fixed) date must
    still reach the card; the size+mtime skip is only for files the shadow doesn't know (a resumed sync)."""
    import json
    from pspurp.core import cardfs, shadow as shm
    for v in (4, 5):
        fake = FakePsp(tmp_path / f"card{v}")
        fake.version = v
        g = fake.root / "PSP/GAME/PSPURP/games/g1"
        g.mkdir(parents=True)
        for i in range(6):
            (g / f"f{i}.dat").write_bytes(b"x" * 100)
        (g / "pspurp.json").write_text(json.dumps({"game_id": "g1", "system": "rpgmaker", "build_hash": "b0",
                                                   "files": {f"f{i}.dat": [100, "h"] for i in range(6)}}))
        for f in g.iterdir():
            os.utime(f, (1.6e9, 1.6e9))
        with pt.PspTransfer.connect(fake.connector) as t:
            fs = cardfs.link_cardfs(t)
            sh = shm.ShadowCard(tmp_path / f"shadow{v}")
            sh.verify(fs)
            before = sh.walk()
            rec = shm._Recorder(sh)
            src = tmp_path / f"same{v}.dat"
            src.write_bytes(b"z" * 100)                      # other content, same size
            os.utime(src, (1.6e9, 1.6e9))

            class SF:
                pass
            sf = SF()
            sf.src, sf.size, sf.sha = src, 100, "z"
            rec.copy(sf, sh.path("PSP/GAME/PSPURP/games/g1/f2.dat"), None, None)
            ops = sh.diff(before, sh.walk(), rec)
            assert [o.rel for o in ops.pushes] == ["PSP/GAME/PSPURP/games/g1/f2.dat"]
            ops.pushes[0].mtime = 1.6e9                      # the same (archive-fixed) date as the card's file
            res = sh.replay(fs, ops)
        assert not res.failed, res.failed
        assert (g / "f2.dat").read_bytes() == b"z" * 100, v


def test_a_push_that_doesnt_move_in_a_game_says_quit_the_game_at_once(tmp_path: Path, monkeypatch) -> None:
    """F2 (HW, Winter's Night running): a small push to PSP/PSPURP got no answer for 60 s. While a game runs, a few
    seconds of silence end the push with 'quit the game' (GameBusy, not a reconnect), and the session is closed."""
    from pspurp.core import cardfs
    monkeypatch.setattr(pt.PspTransfer, "GAME_SILENCE", 1.0)
    fake = FakePsp(tmp_path / "card", in_launcher=False)
    fake.stall_puts = 30.0
    t = pt.PspTransfer.connect(fake.connector)
    assert not t.hello.in_launcher
    fs = cardfs.LinkCardFS(cardfs.PspTransferLink(t))
    t0 = time.monotonic()
    with pytest.raises(pt.GameBusy, match="Quit the game"):
        fs.push_batch([cardfs.PushItem("PSP/PSPURP/pending/a.txt", b"hello")])
    assert time.monotonic() - t0 < 4.0 and t.closed


def test_slow_wifi_in_a_game_is_not_a_game_that_holds_the_card(tmp_path: Path, monkeypatch) -> None:
    """The last MBs of a file are still on their way over slow Wi-Fi: no 'Quit the game' while it is writing."""
    monkeypatch.setattr(pt.PspTransfer, "GAME_SILENCE", 0.6)
    fake = FakePsp(tmp_path / "card", in_launcher=False)
    fake.slow_file = 2.75                                    # allowed: 0.6 s + 128 KB / rate = 3.3 s at 48 KB/s, 1.1 at 256
    with pt.PspTransfer.connect(lambda: _roomy(fake)) as t:
        assert t.push_batch([pt.PushItem(b"s" * (128 << 10), "ms0:/PSP/SAVEDATA/X/save.bin")]).ok


@pytest.mark.parametrize("in_launcher", [False, True])
def test_a_big_file_that_never_moves_in_a_game_says_quit_the_game(tmp_path: Path, monkeypatch, in_launcher) -> None:
    """Bigger than the buffers: the sender itself is stuck. In a game that is the game holding the card; in the
    launcher the link is gone."""
    monkeypatch.setattr(pt._Wire, "SEND_STALL", 1.0)
    fake = FakePsp(tmp_path / "card", in_launcher=in_launcher)
    fake.hang_after = 0
    f = tmp_path / "big.bin"
    f.write_bytes(bytes(8 << 20))
    t = pt.PspTransfer.connect(fake.connector)
    t0 = time.monotonic()
    with pytest.raises(pt.LinkLost if in_launcher else pt.GameBusy):
        t.push_batch([pt.PushItem(f, "ms0:/PSP/SAVEDATA/X/big.bin")])
    assert time.monotonic() - t0 < 6 and t.closed is not in_launcher
    t.close(sync=False)


def test_in_the_launcher_a_slow_card_is_not_a_game(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(pt.PspTransfer, "GAME_SILENCE", 0.5)
    fake = FakePsp(tmp_path / "card")
    fake.stall_puts = 1.5
    with pt.PspTransfer.connect(fake.connector) as t:
        assert t.push_batch([pt.PushItem(b"x", "ms0:/PSP/PSPURP/a.txt")]).ok


def test_trash_folder_is_one_rename_and_reclaim_frees_it_in_steps(tmp_path: Path) -> None:
    from pspurp.core import cardfs
    fake = FakePsp(tmp_path / "card")
    g = tmp_path / "card/PSP/GAME/Gone"
    (g / "sub").mkdir(parents=True)
    for i in range(7):
        (g / ("sub" if i % 2 else "") / f"f{i}.dat").write_bytes(b"x" * (10 + i))
    with pt.PspTransfer.connect(fake.connector) as t:
        fs = cardfs.link_cardfs(t)
        n0 = len(fake.log)
        rel = cardfs.trash_folder(fs, "PSP/GAME/Gone")
        assert sum(1 for typ, _ in fake.log[n0:] if typ == pt.T_RENAME) == 1
        assert rel.startswith("PSP/GAME/Gone" + cardfs.TRASH_TAG) and not g.exists()
        assert (tmp_path / "card" / rel / "sub/f1.dat").is_file()
        steps = 0
        while not cardfs.reclaim_step(fs, rel, max_files=3):
            steps += 1
            assert steps < 10
        assert steps == 2 and not (tmp_path / "card" / rel).exists()           # 7 files: 3 + 3 + 1, then the folders
        assert cardfs.reclaim_step(fs, rel)                                      # gone: done at once


def test_own_files_go_the_part_way_and_are_read_back(tmp_path: Path, monkeypatch) -> None:
    """PSPURP's own files (the link here; self_files) and items asked to verify: never straight to their final name,
    the PSP reads them back before the rename; other new files still go direct."""
    fake = FakePsp(tmp_path / "card")
    items = mk(tmp_path, n=3, size=900)
    f = tmp_path / "src" / "pspurp_link.prx"
    f.write_bytes(os.urandom(1500))
    items.append(pt.PushItem(f, "ms0:/PSP/GAME/PSPURPLINK/pspurp_link.prx"))
    items[0].verify = True
    flags_of: dict = {}
    real_put = FakePsp._put

    def put(self, flags, seq, pl):
        flags_of[pl[24:].decode()] = flags
        return real_put(self, flags, seq, pl)
    monkeypatch.setattr(FakePsp, "_put", put)
    with pt.PspTransfer.connect(fake.connector) as t:
        assert t.push_batch(items).ok
    for it in items:
        assert _card(fake, it.dest).read_bytes() == it.src.read_bytes()
    checked = {items[0].dest, items[3].dest}
    for d, fl in flags_of.items():
        assert bool(fl & pt.PF_READBACK) == (d in checked) and bool(fl & pt.PF_DIRECT) == (d not in checked), d
    _no_leftovers(fake)
