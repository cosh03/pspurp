"""A fake PSP transfer engine for tests: speaks pspurp-link's xfer protocol (the PSP side) over a socket pair
and keeps the "memory stick" in a local folder (``ms0:/X`` -> ``<root>/X``). Mirrors link/xfer.c: .part +
CRC + rename, resume by offset, busy folder, mtime, manifest/stat/get/delete/rename/mkdir/clean.

    fake = FakePsp(tmp_path)
    t = PspTransfer.connect(fake.connector)

``fake.drop_after = n`` closes the link after n more data bytes of PUTs (an unplug mid-transfer)."""
from __future__ import annotations

import struct

import os
import socket
import threading
import time
import zlib
from pathlib import Path
from typing import Optional

from pspurp.core import psplink_transfer as pt


class FakePsp:
    def __init__(self, root: Path, busy_path: str = "", in_launcher: bool = True) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.busy_path = busy_path
        self.in_launcher = in_launcher
        self.drop_after: Optional[int] = None
        self.clock = [1_700_000_000, 0, 0]   # utc, tz minutes, dst
        self.clock_sync = True                # launcher setting (state.txt clock_sync)
        self.free_bytes = 8 << 30             # what HELLO / STATFS report
        self.cluster = 32768
        self.slow = 0.0               # seconds of sleep per 64 KB of PUT data (a slow memory stick)
        self.log: list = []          # (type, path) of every command seen
        self.sessions = 0
        self.version = 3                      # the link's xfer version (3: BATCH; 2: an older link that stops on it)
        self.batches: list = []               # (files, bytes, label) of every BATCH
        self._threads: list = []

    # ms0:/a/b -> root/a/b
    def local(self, p: str) -> Path:
        return self.root / p.split(":/", 1)[1]

    def connector(self) -> socket.socket:
        a, b = socket.socketpair()
        th = threading.Thread(target=self._serve, args=(b,), daemon=True)
        th.start()
        self._threads.append(th)
        return a

    # ---- engine ----
    def _busy(self, p: str) -> bool:
        if self.busy_path:
            return pt.under(p, self.busy_path)
        return False if self.in_launcher else pt.under(p, "ms0:/PSP/GAME/PSPURP/games")

    @staticmethod
    def _protected(p: str) -> bool:
        rel = p.split(":/", 1)[1].strip("/")
        n = len([c for c in rel.split("/") if c])
        keep = {"psp/game/pspurp", "psp/game/pspurplink", "psp/game/psplink", "psp/game/pspurp/games", "psp/pspurp"}
        return n < 2 or (rel.lower().startswith("psp/") and n < 3) or rel.lower() in keep

    @staticmethod
    def _ok(p: str) -> bool:
        try:
            pt.check_dest(p)
            return 6 <= len(p) <= 230
        except pt.TransferError:
            return False

    def _serve(self, s: socket.socket) -> None:
        self.sessions += 1
        self.s = s
        self.rbuf = bytearray()
        self.out = bytearray()
        try:
            while True:
                h = self._read(pt.HDR.size)
                if h is None:
                    break
                magic, typ, flags, seq, plen = pt.HDR.unpack(h)
                if magic != pt.MAGIC or plen > pt.MAX_PAYLOAD:
                    self._result(seq, pt.XE_PROTO)
                    break
                pl = self._read(plen) if plen else b""
                if pl is None:
                    break
                self.log.append((typ, pl[24:].decode() if typ == pt.T_PUT else pl.decode(errors="replace")))
                if self._cmd(typ, flags, seq, pl) == "stop":
                    break
                self._flush()
        except (OSError, _Dropped):
            pass
        finally:
            try:
                self._flush()
            except OSError:
                pass
            s.close()

    def _read(self, n: int):
        while len(self.rbuf) < n:
            d = self.s.recv(65536)
            if not d:
                return None
            self.rbuf += d
        out = bytes(self.rbuf[:n])
        del self.rbuf[:n]
        return out

    def _msg(self, typ: int, seq: int, payload: bytes, raw: bytes = b"") -> None:
        self.out += pt.HDR.pack(pt.MAGIC, typ, 0, seq, len(payload)) + payload + raw

    def _flush(self) -> None:
        if self.out:
            self.s.sendall(bytes(self.out))
            self.out.clear()

    def _result(self, seq: int, st: int, crc: int = 0, n: int = 0, path: str = "") -> None:
        self._msg(pt.R_RESULT, seq, pt._RESULT.pack(pt.s32(st & 0xFFFFFFFF) if st else 0, crc, n, 0) + path.encode())

    def _entry(self, seq: int, st: int, isdir: bool, size: int, mtime: int, crc: int, name: str) -> None:
        self._msg(pt.R_ENTRY, seq, pt._ENTRY.pack(pt.s32(st & 0xFFFFFFFF) if st else 0, 1 if isdir else 0, size,
                                                  mtime, crc) + name.encode())

    def _cmd(self, typ, flags, seq, pl):
        if typ == pt.T_HELLO:
            b = self.busy_path or ("" if self.in_launcher else "ms0:/PSP/GAME/PSPURP/games")
            self._msg(pt.R_HELLO, seq, pt._HELLO2.pack(self.version, 256 * 1024, 3, 1 if self.in_launcher else 0, self.free_bytes,
                                                       16 << 30, self.cluster) + b.encode())
        elif typ == pt.T_STATFS:
            self._msg(pt.R_STATFS, seq, pt._STATFS.pack(0, self.free_bytes, 16 << 30, self.cluster))
        elif typ == pt.T_PING:
            self._result(seq, 0)
        elif typ == pt.T_CLOCK:
            st = 0
            if len(pl) >= 16:
                u, tz, dst = pt._CLOCK_SET.unpack_from(pl)
                if not self.in_launcher:
                    st = pt.XE_BUSY
                elif not flags & 1 and not self.clock_sync:
                    st = pt.XE_OFF
                elif (u and not 946684800 <= u <= 4102444800) or (tz != pt.CLOCK_KEEP and (not -720 <= tz <= 840 or tz % 15)) or dst > 1:
                    st = pt.XE_RANGE
                else:
                    if u:
                        self.clock[0] = u
                    if tz != pt.CLOCK_KEEP:
                        self.clock[1] = tz
                    if dst >= 0:
                        self.clock[2] = dst
            self._msg(pt.R_CLOCK, seq, pt._CLOCK.pack(pt.s32(st) if st else 0, *self.clock))
        elif typ == pt.T_PUT:
            return self._put(flags, seq, pl)
        elif typ == pt.T_DELETE:
            p = pl.decode()
            st, n = 0, 0
            if not self._ok(p):
                st = pt.XE_PATH
            elif self._busy(p):
                st = pt.XE_BUSY
            else:
                lp = self.local(p)
                if flags & pt.DF_RECURSIVE:
                    if self._protected(p):
                        st = pt.XE_ROOT
                    elif lp.is_dir():
                        for f in sorted(lp.rglob("*"), reverse=True):
                            if f.is_dir():
                                f.rmdir()
                            else:
                                f.unlink()
                                n += 1
                        lp.rmdir()
                    elif lp.exists():
                        lp.unlink()
                    else:
                        st = 0x80010002
                else:
                    part = lp.with_name(lp.name + ".part")
                    had = part.exists()
                    part.unlink(missing_ok=True)
                    if lp.is_file():
                        lp.unlink()
                    elif lp.is_dir() and not any(lp.iterdir()):
                        lp.rmdir()
                    elif lp.is_dir():
                        st = 0x8001005A
                    elif not had:
                        st = 0x80010002
            self._result(seq, st, 0, n, p)
        elif typ == pt.T_MKDIR:
            p = pl.decode()
            st = pt.XE_PATH if not self._ok(p) else pt.XE_BUSY if self._busy(p) else 0
            if not st:
                self.local(p).mkdir(parents=True, exist_ok=True)
            self._result(seq, st, 0, 0, p)
        elif typ == pt.T_RENAME:
            a, b = pl.decode().split("\0", 1)
            st = pt.XE_PATH if not (self._ok(a) and self._ok(b)) else pt.XE_BUSY if self._busy(a) or self._busy(b) else 0
            if not st:
                la, lb = self.local(a), self.local(b)
                # like the real PSP: a rename across folders renames IN PLACE (old folder, new name), status ok
                lb = la.with_name(lb.name)
                if flags & pt.RF_OVERWRITE and lb.is_file():
                    lb.unlink()
                if not la.exists():
                    st = 0x80010002
                elif lb.exists():
                    st = 0x80010011
                else:
                    la.rename(lb)
            self._result(seq, st, 0, 0, a)
        elif typ == pt.T_MANIFEST:
            p = pl.decode()
            lp = self.local(p)
            n = 0
            if lp.is_dir():
                it = lp.rglob("*") if flags & pt.MF_RECURSIVE else lp.iterdir()
                for f in sorted(it):
                    st_ = f.stat()
                    crc = zlib.crc32(f.read_bytes()) if (flags & pt.MF_HASH) and f.is_file() else 0
                    self._entry(seq, 0, f.is_dir(), 0 if f.is_dir() else st_.st_size, int(st_.st_mtime) & ~1, crc,
                                f.relative_to(lp).as_posix())
                    n += 1
                st = 0
            else:
                st = 0x80010002
            self._msg(pt.R_DONE, seq, pt._DONE.pack(pt.s32(st), n))
        elif typ == pt.T_STAT:
            n = 0
            for p in pl.decode().split("\0"):
                if not p:
                    continue
                lp = self.local(p) if self._ok(p) else None
                if lp is None or not lp.exists():
                    self._entry(seq, 0x80010002 if lp else pt.XE_PATH, False, 0, 0, 0, p)
                else:
                    st_ = lp.stat()
                    crc = zlib.crc32(lp.read_bytes()) if (flags & pt.MF_HASH) and lp.is_file() else 0
                    self._entry(seq, 0, lp.is_dir(), 0 if lp.is_dir() else st_.st_size, int(st_.st_mtime) & ~1, crc, p)
                n += 1
            self._msg(pt.R_DONE, seq, pt._DONE.pack(0, n))
        elif typ == pt.T_GET:
            off, ln = pt._GET.unpack_from(pl)
            p = pl[pt._GET.size:].decode()
            lp = self.local(p) if self._ok(p) else None
            if lp is None or not lp.is_file():
                st = pt.XE_PATH if lp is None else 0x80010002
                self._msg(pt.R_DATA, seq, pt._DATA.pack(pt.s32(st), 0, 0))
                self._result(seq, st, 0, 0, p)
            else:
                data = lp.read_bytes()
                part = data[off: off + ln] if ln else data[off:]
                self._msg(pt.R_DATA, seq, pt._DATA.pack(0, len(data), len(part)), part)
                self._result(seq, 0, zlib.crc32(part), len(part), p)
        elif typ == pt.T_SYNC:
            self._result(seq, 0)
        elif typ == pt.T_CLEAN:
            p = pl.decode()
            n = 0
            for f in self.local(p).rglob("*.part"):
                if not self._busy("ms0:/" + f.relative_to(self.root).as_posix()):
                    f.unlink()
                    n += 1
            self._result(seq, 0, 0, n, p)
        elif typ == pt.T_BATCH and self.version >= 3:
            files, nbytes = struct.unpack_from("<IQ", pl)
            self.batches.append((files, nbytes, pl[12:].decode(errors="replace")))
            self._result(seq, 0)
        elif typ == pt.T_BYE:
            self._result(seq, 0)
            return "stop"
        else:
            self._result(seq, pt.XE_PROTO)
            return "stop"
        return None

    @staticmethod
    def _abort(f, tmp, flags) -> None:
        _abort_impl(f, tmp, flags)

    def _put(self, flags, seq, pl):
        size, off, want, mtime = pt._PUT.unpack_from(pl)
        p = pl[pt._PUT.size:].decode()
        left = size - off if off <= size else 0
        err = 0
        if off > size:
            err = pt.XE_PROTO
        elif not self._ok(p):
            err = pt.XE_PATH
        elif self._busy(p):
            err = pt.XE_BUSY
        lp = self.local(p) if not err or err == pt.XE_BUSY else None
        tmp = None
        crc = 0
        f = None
        if not err:
            tmp = lp if flags & pt.PF_NOPART else lp.with_name(lp.name + ".part")
            if off:
                if not tmp.exists() or tmp.stat().st_size != off:
                    err = pt.XE_RESUME
                else:
                    crc = zlib.crc32(tmp.read_bytes())
                    f = open(tmp, "ab")
            else:
                tmp.parent.mkdir(parents=True, exist_ok=True)
                f = open(tmp, "wb")
        done = off if f else 0
        while left:
            k = min(left, 65536)
            if self.drop_after is not None:
                k = min(k, self.drop_after)
                if k == 0:
                    self._abort(f, tmp, flags)
                    raise _Dropped()
            if self.slow:
                time.sleep(self.slow)
            d = self._read(k)
            if d is None:   # EOF mid-file
                self._abort(f, tmp, flags)
                return "stop"
            if self.drop_after is not None:
                self.drop_after -= len(d)
            left -= len(d)
            if f and not err:
                f.write(d)
                crc = zlib.crc32(d, crc)
                done += len(d)
        if f:
            f.close()
        if not err and done != size:
            err = pt.XE_SIZE
        if not err and flags & pt.PF_CRC and crc != want:
            err = pt.XE_CRC
        if err and err not in (pt.XE_PATH, pt.XE_BUSY, pt.XE_RESUME) and tmp is not None:
            tmp.unlink(missing_ok=True)
        if not err and not flags & pt.PF_NOPART:
            if lp.exists():
                assert not flags & pt.PF_NEW, "PF_NEW sent for an existing file"
                lp.unlink()
            tmp.rename(lp)
        if not err and flags & pt.PF_MTIME and mtime:
            os.utime(lp, (mtime, mtime))
        self._result(seq, err, crc, done, p)
        return None


def _abort_impl(f, tmp, flags) -> None:
    """Session ended mid-file: close; delete unless the PC asked to keep it (PF_KEEP)."""
    if f:
        f.close()
    if tmp is not None and not flags & pt.PF_KEEP:
        tmp.unlink(missing_ok=True)


class _Dropped(Exception):
    pass

