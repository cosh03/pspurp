"""A fake PSP transfer engine for tests: speaks pspurp-link's xfer protocol (the PSP side) over a socket pair
and keeps the "memory stick" in a local folder (``ms0:/X`` -> ``<root>/X``). Mirrors link/xfer.c: .part +
CRC + rename, resume by offset, busy folder, mtime, manifest/stat/get/delete/rename/mkdir/clean.

    fake = FakePsp(tmp_path)
    t = PspTransfer.connect(fake.connector)

``fake.drop_after = n`` closes the link after n more data bytes of PUTs (an unplug mid-transfer).
``fake.crash_after = n`` is a crash / power loss after n more data bytes: the file being written stays as it is
(half-written, no cleanup) and the engine forgets that its journal was clean (like a fresh module load).
Version 4 (streamed batches): SBEGIN stores the verify list as ``PSP/PSPURP/xfer-journal.bin``, PF_DIRECT writes
new files straight to their final name, SCOMMIT drops the journal, RECOVER settles an old one.
``fake.ops`` counts memory stick operations per PUT (open, close, rename, remove, chstat) for cost estimates."""
from __future__ import annotations

import struct

import os
from collections import Counter
import socket
import threading
import time
import zlib
from pathlib import Path
from typing import Optional

from pspurp.core import names
from pspurp.core import psplink_transfer as pt

_p = names.from_psp_bytes     # a path as the PSP gets it (bytes, names.link_bytes) -> the name programs use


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
        self.version = 5                      # the link's xfer version (5: PF_IFOK; 4: streamed batches; 3: BATCH; 2: stops on it)
        self.batch_err = False                # v5: a PUT of the batch failed (PF_IFOK files are skipped)
        self.fail_paths: dict = {}            # ms0 path -> status a PUT of it fails with (e.g. 0x80010005 I/O error)
        self.stall_puts = 0.0                 # s a PUT waits before anything happens (a game holding the card)
        self.crash_after: Optional[int] = None
        self.hang_after: Optional[int] = None   # PUT bytes until the PSP goes silent once, the connection open
        self.ops: Counter = Counter()         # memory stick work: open / close / rename / remove / chstat (PUTs only)
        self.jnl_clean = True                 # False = the engine just "loaded" after a crash: check the journal
        self.jnl_active = False
        self.recovered = 0
        self.reply_every = 0                  # > 0: PUT answers leave only every n files (the PSP's batched replies)
        self.slow_file = 0.0                  # seconds of FAT work per PUT
        self.real_eexist = False              # True: PF_NEW over an existing file fails "already exists" (the PSP)
        self.card_rot = 0                     # > 0: that many PUTs land on the card with their last byte flipped
        self.batches: list = []               # (files, bytes, label) of every BATCH
        self.fat_names = False                # True: the folder holds what a computer sees on the stick (the PSP's
        #                                       FAT driver takes the UTF-8 bytes as Shift-JIS: "café" -> "cafﾃｩ")
        self._threads: list = []              # (serving thread, client socket)
        self._tl = threading.local()          # .client: the client end of the session this thread serves

    # ms0:/a/b -> root/a/b
    def local(self, p: str) -> Path:
        rel = p.split(":/", 1)[1]
        if self.fat_names:
            rel = "/".join(names.fat_name(s) or s for s in rel.split("/"))
        return self.root / rel

    def _name(self, rel: str) -> str:
        """A listed name as PSP programs get it (fat_names: the Shift-JIS bytes of the on-stick name)."""
        if not self.fat_names:
            return rel
        return "/".join(names.psp_name(s) or s.encode("cp932", "replace").decode("utf-8", "replace")
                        for s in rel.split("/"))

    def connector(self) -> socket.socket:
        # a session the client cut off (a Stop resets it: the relay drops what is still in the pipe) ends at its
        # next read, as on the PSP; it must be gone before a new one starts (they share the engine state)
        for th, client in self._threads:
            if th.is_alive() and client.fileno() == -1:
                th.join(10)
        a, b = socket.socketpair()

        def run() -> None:
            self._tl.client = a
            self._serve(b)
        th = threading.Thread(target=run, daemon=True)
        self._threads.append((th, a))
        th.start()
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

    @property
    def journal(self) -> Path:
        return self.root / "PSP" / "PSPURP" / "xfer-journal.bin"

    def _jnl_recover(self) -> tuple:
        """(status, removed): like jnl_recover in xfer.c."""
        removed, kept = 0, False
        data = self.journal.read_bytes() if self.journal.exists() else b""
        pos = 0
        while len(data) - pos >= pt._JENTRY.size:
            size, _crc, mtime, fl, pn = pt._JENTRY.unpack_from(data, pos)
            if not pn or pn > 239 or len(data) - pos < pt._JENTRY.size + pn:
                break
            p = _p(data[pos + pt._JENTRY.size: pos + pt._JENTRY.size + pn])
            pos += pt._JENTRY.size + pn
            if not self._ok(p):
                continue
            if self._busy(p):
                kept = True
                continue
            lp = self.local(p)
            if fl & pt.JF_DIRECT:
                if lp.is_file():
                    stt = lp.stat()
                    if stt.st_size != size or abs((int(stt.st_mtime) & ~1) - mtime) > 2:
                        lp.unlink()
                        removed += 1
            elif not fl & pt.JF_KEEP:
                part = lp.with_name(lp.name + ".part")
                if part.exists():
                    part.unlink()
                    removed += 1
        self.recovered += removed
        if kept:
            return pt.XE_BUSY, removed
        self.journal.unlink(missing_ok=True)
        self.jnl_clean = True
        return 0, removed

    def _jnl_settle(self) -> tuple:
        if self.jnl_active:
            return 0, 0
        if self.jnl_clean:
            self.journal.unlink(missing_ok=True)
            return 0, 0
        return self._jnl_recover()

    def _serve(self, s: socket.socket) -> None:
        self.sessions += 1
        self.jnl_active = False
        self.batch_err = False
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
                self.log.append((typ, _p(pl[24:]) if typ == pt.T_PUT else pl.decode(errors="replace")))
                if self._cmd(typ, flags, seq, pl) == "stop":
                    break
                if typ == pt.T_PUT and self.reply_every:
                    self._puts = getattr(self, "_puts", 0) + 1
                    if self._puts % self.reply_every:
                        continue
                self._flush()
        except (OSError, _Dropped):
            pass
        except _Crashed:
            self.jnl_clean = False
        finally:
            try:
                self._flush()
            except OSError:
                pass
            s.close()

    def _read(self, n: int):
        client = getattr(self._tl, "client", None)
        while len(self.rbuf) < n:
            if client is not None and client.fileno() == -1:
                return None         # cut off (reset): what was still in the pipe is dropped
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
        self._msg(pt.R_RESULT, seq, pt._RESULT.pack(pt.s32(st & 0xFFFFFFFF) if st else 0, crc, n, 0) + names.link_bytes(path))

    def _entry(self, seq: int, st: int, isdir: bool, size: int, mtime: int, crc: int, name: str) -> None:
        self._msg(pt.R_ENTRY, seq, pt._ENTRY.pack(pt.s32(st & 0xFFFFFFFF) if st else 0, 1 if isdir else 0, size,
                                                  mtime, crc) + names.link_bytes(name))

    def _cmd(self, typ, flags, seq, pl):
        if typ == pt.T_HELLO:
            b = self.busy_path or ("" if self.in_launcher else "ms0:/PSP/GAME/PSPURP/games")
            pend = self.version >= 4 and not self.jnl_clean and self.journal.exists()
            if not pend:
                self.jnl_clean = True
            fl = (1 if self.in_launcher else 0) | (pt.HF_JOURNAL if pend else 0)
            self._msg(pt.R_HELLO, seq, pt._HELLO2.pack(self.version, 256 * 1024, 3, fl, self.free_bytes,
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
            p = _p(pl)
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
            p = _p(pl)
            st = pt.XE_PATH if not self._ok(p) else pt.XE_BUSY if self._busy(p) else 0
            if not st:
                self.local(p).mkdir(parents=True, exist_ok=True)
            self._result(seq, st, 0, 0, p)
        elif typ == pt.T_RENAME:
            a, b = (_p(x) for x in pl.split(b"\0", 1))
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
            p = _p(pl)
            lp = self.local(p)
            n = 0
            if lp.is_dir():
                found = []          # (rel, DirEntry): one scandir walk (a 16k-file card in well under a second)
                stack = [(str(lp), "")]
                while stack:
                    d, rel = stack.pop()
                    for e in os.scandir(d):
                        r = f"{rel}/{e.name}" if rel else e.name
                        found.append((r, e))
                        if flags & pt.MF_RECURSIVE and e.is_dir(follow_symlinks=False):
                            stack.append((e.path, r))
                for r, e in sorted(found, key=lambda x: x[0]):
                    st_ = e.stat(follow_symlinks=False)
                    isdir = e.is_dir(follow_symlinks=False)
                    crc = zlib.crc32(Path(e.path).read_bytes()) if (flags & pt.MF_HASH) and not isdir else 0
                    self._entry(seq, 0, isdir, 0 if isdir else st_.st_size, int(st_.st_mtime) & ~1, crc, self._name(r))
                    n += 1
                st = 0
            else:
                st = 0x80010002
            self._msg(pt.R_DONE, seq, pt._DONE.pack(pt.s32(st), n))
        elif typ == pt.T_STAT:
            n = 0
            for p in (_p(x) for x in pl.split(b"\0")):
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
            p = _p(pl[pt._GET.size:])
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
            p = _p(pl)
            n = 0
            for f in self.local(p).rglob("*.part"):
                if not self._busy("ms0:/" + f.relative_to(self.root).as_posix()):
                    f.unlink()
                    n += 1
            self._result(seq, 0, 0, n, p)
        elif typ == pt.T_BATCH and self.version >= 3:
            files, nbytes = struct.unpack_from("<IQ", pl)
            self.batches.append((files, nbytes, pl[12:].decode(errors="replace")))
            self.batch_err = False
            self._result(seq, 0)
        elif typ == pt.T_SBEGIN and self.version >= 4:
            files, nbytes, ll = pt._SBEGIN.unpack_from(pl)
            self.batches.append((files, nbytes, pl[pt._SBEGIN.size:].decode(errors="replace")))
            self.batch_err = False
            st, _n = self._jnl_settle()
            self.jnl_active = False
            jl = self._read(ll) if ll else b""
            if jl is None:
                self.journal.unlink(missing_ok=True)
                return "stop"
            if not st and ll > 4 * 1024 * 1024:
                st = pt.XE_RANGE
            if not st and ll:
                self.journal.parent.mkdir(parents=True, exist_ok=True)
                self.journal.write_bytes(jl)
                self.jnl_active = True
            self._result(seq, st, 0, len(jl))
        elif typ == pt.T_SCOMMIT and self.version >= 4:
            if self.jnl_active:
                self.journal.unlink(missing_ok=True)
                self.jnl_active = False
            self._result(seq, 0)
        elif typ == pt.T_RECOVER and self.version >= 4:
            st, n = self._jnl_settle()
            self._result(seq, st, 0, n)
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
        if self.slow_file:
            time.sleep(self.slow_file)
        if self.stall_puts:
            time.sleep(self.stall_puts)
        size, off, want, mtime = pt._PUT.unpack_from(pl)
        p = _p(pl[pt._PUT.size:])
        left = size - off if off <= size else 0
        err = 0
        if off > size:
            err = pt.XE_PROTO
        elif not self._ok(p):
            err = pt.XE_PATH
        elif self._busy(p):
            err = pt.XE_BUSY
        elif flags & pt.PF_IFOK and self.version >= 5 and self.batch_err:
            err = pt.XE_SKIP
        elif p in self.fail_paths:
            err = self.fail_paths[p]
        lp = self.local(p) if not err or err == pt.XE_BUSY else None
        tmp = None
        crc = 0
        f = None
        want_direct = (flags & (pt.PF_DIRECT | pt.PF_NEW | pt.PF_MTIME)) == (pt.PF_DIRECT | pt.PF_NEW | pt.PF_MTIME) \
            and not flags & (pt.PF_KEEP | pt.PF_NOPART) and self.jnl_active and mtime and not off
        if not err and want_direct:
            if lp.exists():
                flags &= ~pt.PF_NEW     # it IS there after all: the normal replace
            else:
                flags |= pt.PF_NOPART   # journaled new file: straight to its final name
        if not err:
            tmp = lp if flags & pt.PF_NOPART else lp.with_name(lp.name + ".part")
            self.ops["open"] += 1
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
            if self.crash_after is not None:
                k = min(k, self.crash_after)
                if k == 0:          # power gone: the half file stays, nothing is cleaned up
                    if f:
                        f.close()
                    raise _Crashed()
            if self.hang_after is not None:
                k = min(k, self.hang_after)
                if k == 0:          # reads and answers nothing until the client gives up; the next session works
                    self.hang_after = None
                    while self._tl.client.fileno() != -1:
                        time.sleep(0.02)
                    self._abort(f, tmp, flags)
                    return "stop"
            if self.slow:
                time.sleep(self.slow)
            d = self._read(k)
            if d is None:   # EOF mid-file
                self._abort(f, tmp, flags)
                return "stop"
            if self.drop_after is not None:
                self.drop_after -= len(d)
            if self.crash_after is not None:
                self.crash_after -= len(d)
            if self.hang_after is not None:
                self.hang_after -= len(d)
            left -= len(d)
            if f and not err:
                f.write(d)
                crc = zlib.crc32(d, crc)
                done += len(d)
        if f:
            f.close()
            self.ops["close"] += 1
            if self.card_rot > 0 and done and not err:   # the card stored something else than it was given
                self.card_rot -= 1
                b = bytearray(tmp.read_bytes()); b[-1] ^= 0xFF; tmp.write_bytes(bytes(b))
        if not err and done != size:
            err = pt.XE_SIZE
        if not err and flags & pt.PF_CRC and crc != want:
            err = pt.XE_CRC
        if not err and flags & pt.PF_READBACK and tmp is not None:   # the PSP reads the file back before the rename
            back = tmp.read_bytes()
            if len(back) != size or (flags & pt.PF_CRC and zlib.crc32(back) != want):
                err = pt.XE_CRC
        if err and err not in (pt.XE_PATH, pt.XE_BUSY, pt.XE_RESUME) and tmp is not None:
            tmp.unlink(missing_ok=True)
        if not err and not flags & pt.PF_NOPART:
            if lp.exists() and flags & pt.PF_NEW and self.real_eexist:
                err = pt.SCE_EEXIST          # the PSP skips the remove for a new file; FAT rename doesn't replace
                tmp.unlink(missing_ok=True)
            elif lp.exists():
                assert not flags & pt.PF_NEW, "PF_NEW sent for an existing file"
                lp.unlink()
            if not err:
                if not flags & pt.PF_NEW:
                    self.ops["remove"] += 1
                tmp.rename(lp)
                self.ops["rename"] += 1
        if not err and flags & pt.PF_MTIME and mtime:
            os.utime(lp, (mtime, mtime))
            self.ops["chstat"] += 1
        if err:
            self.batch_err = True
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


class _Crashed(Exception):
    pass


# memory stick cost per operation, ms (PSP Street, card ~87 % full, HW 2026-12-03; remove ~ a getstat + entry write)
HW_OP_MS = {"open": 22.0, "close": 25.0, "rename": 40.0, "chstat": 18.0, "remove": 20.0}


def estimate_ms(ops: Counter) -> float:
    """Memory stick time of the counted operations with the measured per-operation costs (data writes not included)."""
    return sum(HW_OP_MS.get(k, 0.0) * n for k, n in ops.items())



# per-command PSP time (ms) of the cost model below; HW_OP_MS for PUT steps. getstat / dread / journal from the step
# tests (HW 2026-12-03/05: 1 x 4 KB new = 0.55 s per batch, 500 x 40 KB new = 10.7 files/s), statfs unmeasured
# delete: link v4 file delete = remove + .part probe (HW 2026-12-11 Street, delcost.py: 40 ms median, 42.7 pipelined;
# a missing file 48 ms = 3 failing lookups; rm_tree 28 ms per file)
CMD_MS = {"stat": 20.0, "dir": 20.0, "entry": 0.6, "statfs": 30.0, "sbegin": 80.0, "scommit": 20.0, "delete": 42.0,
          "rename": 40.0, "mkdir": 30.0, "sync": 30.0, "get": 47.0, "clock": 5.0}
WRITE_MB_S = 9.6         # card write rate of big files (HW 2026-12-03: 50 MB in 5.2 s of card writes)
READ_MB_S = 10.0


class CostedFakePsp(FakePsp):
    """FakePsp that takes the real PSP's time: every command sleeps its modelled memory stick work (serially, like the
    link's one writer thread) and every answer reaches the PC ``rtt`` seconds later (USB ~0.021 s, WiFi more).
    ``scale`` shrinks all sleeps for fast tests (times in ``model_ms`` stay unscaled). ``model_ms`` counts the modelled
    PSP time per command type, ``waits`` the answers the PC got."""

    def __init__(self, root: Path, rtt: float = 0.021, scale: float = 1.0, costs: bool = True, **kw) -> None:
        super().__init__(root, **kw)
        self.rtt = rtt
        self.scale = scale
        self.costs = costs          # False: only the round trips take time (counting the PC's waits)
        self.model_ms: Counter = Counter()
        self._entries = 0
        self._dq: list = []
        self._dcv = threading.Condition()

    def _sleep(self, kind: str, ms: float) -> None:
        self.model_ms[kind] += ms
        if ms > 0 and self.scale > 0 and self.costs:
            time.sleep(ms / 1000.0 * self.scale)

    def _entry(self, *a, **kw) -> None:
        self._entries += 1
        super()._entry(*a, **kw)

    def _cmd(self, typ, flags, seq, pl):
        ops0, e0 = Counter(self.ops), self._entries
        put_bytes = struct.unpack_from("<Q", pl)[0] - struct.unpack_from("<Q", pl, 8)[0] if typ == pt.T_PUT else 0
        r = super()._cmd(typ, flags, seq, pl)
        d = Counter(self.ops)
        d.subtract(ops0)
        ents = self._entries - e0
        c = CMD_MS
        if typ == pt.T_PUT:
            self._sleep("put", estimate_ms(+d) + 3.0 + put_bytes / (WRITE_MB_S * 1000.0))
        elif typ == pt.T_STAT:
            self._sleep("stat", c["stat"] * max(1, pl.count(b"\0") + 1) + (ents * 0 if not flags & pt.MF_HASH else 0))
        elif typ == pt.T_MANIFEST:
            self._sleep("manifest", c["dir"] + c["entry"] * ents)
        elif typ == pt.T_STATFS:
            self._sleep("statfs", c["statfs"])
        elif typ == pt.T_SBEGIN:
            self._sleep("sbegin", c["sbegin"])
        elif typ == pt.T_SCOMMIT:
            self._sleep("scommit", c["scommit"])
        elif typ == pt.T_DELETE:
            self._sleep("delete", c["delete"])
        elif typ == pt.T_RENAME:
            self._sleep("rename", c["rename"])
        elif typ == pt.T_MKDIR:
            self._sleep("mkdir", c["mkdir"])
        elif typ in (pt.T_SYNC, pt.T_RECOVER, pt.T_CLEAN):
            self._sleep("sync", c["sync"])
        elif typ == pt.T_GET:
            self._sleep("get", c["get"])
        elif typ == pt.T_CLOCK:
            self._sleep("clock", c["clock"])
        return r

    def _flush(self) -> None:
        """Answers leave after ``rtt`` (a delivery thread), the engine goes on at once (it doesn't wait for USB)."""
        if not self.out:
            return
        data, s = bytes(self.out), self.s
        self.out.clear()
        if self.rtt <= 0 or self.scale <= 0:
            s.sendall(data)
            return
        with self._dcv:
            self._dq.append((time.monotonic() + self.rtt * self.scale, s, data))
            if len(self._dq) == 1 and not getattr(self, "_dth", None):
                self._dth = threading.Thread(target=self._deliver, daemon=True)
                self._dth.start()
            self._dcv.notify()

    def _serve(self, s: socket.socket) -> None:
        owner = self

        class _Late:            # close() waits until the delayed answers are out
            def recv(self, n):
                return s.recv(n)

            def sendall(self, d):
                s.sendall(d)

            def close(self):
                with owner._dcv:
                    while any(x[1] is self for x in owner._dq):
                        owner._dcv.wait(0.05)
                time.sleep(owner.rtt * owner.scale)
                s.close()
        super()._serve(_Late())

    def _deliver(self) -> None:
        while True:
            with self._dcv:
                while not self._dq:
                    self._dcv.wait()
                at, s, data = self._dq[0]
            dt = at - time.monotonic()
            if dt > 0:
                time.sleep(dt)
            try:
                s.sendall(data)
            except OSError:
                pass
            with self._dcv:
                self._dq.pop(0)
                self._dcv.notify_all()
