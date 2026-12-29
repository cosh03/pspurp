"""Fast, safe batch file transfer to/from the PSP over pspurp-link's USB tunnel (no GUI).

How it works: pspurp-link (the PSP's kernel module) runs a transfer engine. usbhostfs_pc (our fork in
~/psp-easyrpg/pspurp-link/host) relays a TCP port (127.0.0.1:10008) to it. We speak a small framed protocol
(see pspurp-link/XFER.md): the PC streams many files in one go, the PSP writes each one to ``<path>.part``,
checks its CRC32, renames it over ``<path>`` and reports per file. An unplug, sleep or cancel leaves only
partial files: the PSP deletes the cut-off file (or, with ``resume=True``, keeps ``.part`` for an
offset resume; the PSP re-checks the whole file's CRC). A crash or power loss DURING a write can still leave
lost clusters (the PSP's FAT driver never frees them): only a check of the card (fsck in USB storage mode)
gets that space back.

Typical use::

    with PspTransfer.connect() as t:                       # LinkUnavailable if the PSP/relay is not there
        res = t.push_batch([PushItem(Path("a.bin"), "ms0:/PSP/GAME/PSPURP/games/x/a.bin")], progress=cb)
        man = t.manifest("ms0:/PSP/GAME/PSPURP/games/x")   # {relpath: Entry}
        t.delete_batch(["ms0:/PSP/GAME/PSPURP/games/old"], recursive=True)
        t.pull([("ms0:/PSP/GAME/PSPURP/games/x/save1.lsd", Path("save1.lsd"))])

One connection = one session on the PSP; a second ``connect`` replaces the first (the PSP ends the old one).
Paths on the PSP are absolute ``ms0:/...`` (or ``ef0:/...``); names are sent as UTF-8.
"""
from __future__ import annotations

import os
import socket
import struct
import threading
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional, Sequence, Union

from pspurp.core import names
from pspurp.core.errors import Cancelled, PSPURPError

TUNNEL_HOST = "127.0.0.1"
TUNNEL_PORT = 10008          # usbhostfs_pc base port (10000) + 8
# The PSP starts a session on the relay's wake; if it missed the wake it probes for a waiting client every 5 s.
# HELLO must wait longer than that: with 4 s every attempt gave up (and reconnected) just before the probe.
HELLO_WAIT = 6.5
MAGIC = 0x31465850           # "PXF1"
VERSION = 5
HDR = struct.Struct("<IHHII")  # magic, type, flags, seq, payload length
MAX_PAYLOAD = 4096

T_HELLO, T_PUT, T_DELETE, T_MKDIR, T_RENAME, T_MANIFEST, T_STAT, T_GET, T_SYNC, T_CLEAN, T_BYE, T_PING, T_CLOCK, T_STATFS, \
    T_BATCH, T_SBEGIN, T_SCOMMIT, T_RECOVER = range(1, 19)
R_HELLO, R_RESULT, R_ENTRY, R_DONE, R_DATA, R_CLOCK, R_STATFS = 0x81, 0x82, 0x83, 0x84, 0x85, 0x86, 0x87

PF_CRC, PF_MTIME, PF_NOPART, PF_READBACK, PF_SYNC, PF_NEW, PF_KEEP, PF_DIRECT = 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80
JF_DIRECT, JF_KEEP = 0x01, 0x02     # batch journal entry flags (engine v4)
HF_LAUNCHER, HF_JOURNAL = 0x01, 0x02  # HELLO flags: in the launcher; a batch journal waits for recovery (v4)
STREAM_VERSION = 4                  # engine version with streamed batches (SBEGIN / PF_DIRECT / SCOMMIT / RECOVER)
IFOK_VERSION = 5                    # engine version with PF_IFOK
PF_IFOK = 0x100                     # v5: write only when no PUT of the batch failed before it (else XE_SKIP)
DF_RECURSIVE = 0x01
MF_RECURSIVE, MF_HASH = 0x01, 0x02
RF_OVERWRITE = 0x01

_RESULT = struct.Struct("<iIQI")    # status, crc, bytes, ms (+ path)
_ENTRY = struct.Struct("<iIQII")    # status, mode(1=dir), size, mtime(unix), crc (+ name)
_HELLO = struct.Struct("<IIII")     # version, chunk, nbufs, flags(1 = launcher) (+ busy path)
_HELLO2 = struct.Struct("<IIIIQQI") # v2: + card free bytes, total bytes, cluster size (+ busy path)
_STATFS = struct.Struct("<iQQI")    # status, free bytes, total bytes, cluster size
_DONE = struct.Struct("<iI")        # status, count
_DATA = struct.Struct("<iQQ")       # status, total size, n raw bytes that follow
_PUT = struct.Struct("<QQII")       # size, offset, crc, mtime (+ path)
_GET = struct.Struct("<QQ")         # offset, length (0 = to the end) (+ path)
_SBEGIN = struct.Struct("<IQI")     # files, bytes, journal length (+ label); then the journal as raw bytes
_JENTRY = struct.Struct("<QIIHH")   # size, crc, mtime, flags (JF_*), path length (+ path): one verify-list entry
_CLOCK_SET = struct.Struct("<Qii")  # unix (0 = keep), tz minutes (CLOCK_KEEP), dst (-1 = keep)
_CLOCK = struct.Struct("<iQii")     # status, unix utc, tz minutes, dst
CLOCK_KEEP = -100000
LABEL_MAX = 63              # bytes of a BATCH / SBEGIN label the PSP keeps


def _label_bytes(label: str) -> bytes:
    """A progress-window label as UTF-8, at most LABEL_MAX bytes, never cut inside a character."""
    return (label or "").encode("utf-8", "replace")[:LABEL_MAX].decode("utf-8", "ignore").encode("utf-8")

# status codes: our own, then PSP kernel errors 0x8001xxxx (= newlib errno)
SCE_EEXIST = 0x80010011     # sceIo "already exists"
XE_PATH, XE_BUSY, XE_CRC, XE_SIZE, XE_RESUME, XE_PROTO, XE_ABORT, XE_ROOT, XE_RANGE, XE_OFF, XE_SPACE, XE_XDIR, \
    XE_SKIP = (0x8F580001 + i for i in range(13))
_MESSAGES = {
    XE_PATH: "path not allowed on the PSP (must be ms0:/..., no '..')",
    XE_BUSY: "that folder belongs to the game running on the PSP right now",
    XE_CRC: "the data arrived damaged (checksum mismatch); the file was not kept",
    XE_SIZE: "the file came out shorter than expected",
    XE_RESUME: "the partial file on the PSP changed; it will be sent again",
    XE_PROTO: "transfer protocol error",
    XE_ABORT: "the transfer stopped part-way (the partial file is kept for resuming)",
    XE_ROOT: "refusing to delete a top-level folder",
    XE_RANGE: "value out of range",
    XE_SPACE: "not enough free space on the memory stick",
    XE_XDIR: "the PSP can only rename within one folder (a move needs copy + delete)",
    XE_OFF: "clock sync is turned off on the PSP (launcher setting); use the manual fix",
    XE_SKIP: "not written: a file before it in the same batch failed",
    0x80010002: "not found", 0x80010011: "already exists", 0x80010014: "not a folder", 0x80010015: "is a folder",
    0x8001001C: "the memory stick is full", 0x8001000D: "permission denied", 0x8001005A: "folder not empty",
    0x80010010: "the memory stick is busy (a game or the HOME menu is using it): quit the game to sync",
    0x80020190: "the PSP is low on memory (a game is running): quit the game to sync",
    0x8001005B: "name too long", 0x80010005: "memory stick I/O error",
}


MISSING = (0x80010002, 0x80010014, XE_PATH)     # "that path isn't on the card" (or its parent is a file, or the
#                                                 PSP can't name it); every other status says nothing about the card


def is_missing(code: int) -> bool:
    """The PSP says the path isn't there. An I/O error, a busy card, low memory…: no, it may well be there."""
    return (int(code) & 0xFFFFFFFF) in MISSING


def status_text(code: int) -> str:
    if code == 0:
        return "ok"
    u = code & 0xFFFFFFFF   # codes are unsigned: PSP errors 0x8001xxxx, ours 0x8F58xxxx
    return f"{_MESSAGES.get(u, 'PSP error')} ({u:08X})"


def s32(v: int) -> int:
    return v - (1 << 32) if v >= 1 << 31 else v


class LinkError(PSPURPError):
    """Base for transfer errors (plain-language message)."""


class LinkUnavailable(LinkError):
    """No relay, no PSP, or a PSP link without the transfer engine."""


class LinkLost(LinkError):
    """The connection dropped mid-operation (unplug, sleep, PSP reset, another client took over)."""


class LinkTimeout(LinkLost):
    """Nothing arrived within the wait (the link may still be fine)."""


class SendStalled(LinkLost):
    """The pipe stayed full for SEND_STALL: the PSP takes nothing any more."""


class TransferError(LinkError):
    def __init__(self, msg: str, code: int = 0, path: str = "") -> None:
        super().__init__(msg)
        self.code, self.path = code, path


class GameBusy(TransferError):
    """A game runs on the PSP and its memory stick writes don't move (card lock / memory held by the game)."""


GAME_BUSY_TEXT = ("The PSP isn't writing to its memory stick while the game runs. Quit the game (back to the PSPURP "
                  "home screen), then sync again.")


@dataclass
class Hello:
    version: int
    chunk: int
    nbufs: int
    in_launcher: bool
    busy_path: str          # writes under it are refused ("" = none)
    card_free: Optional[int] = None    # bytes free on ms0: at connect (engine v2+)
    card_total: Optional[int] = None
    cluster: Optional[int] = None      # allocation unit: every file takes whole clusters
    journal_pending: bool = False      # v4: a batch journal from before the link (re)loaded waits for RECOVER


@dataclass
class Entry:
    path: str               # relative (manifest) or absolute (stat)
    is_dir: bool
    size: int
    mtime: int              # unix seconds (FAT: 2 s steps; same convention both ways)
    crc: Optional[int]      # CRC32 when hashes were asked for
    status: int = 0


@dataclass
class Clock:
    utc: int                 # unix seconds
    tz_offset_min: int       # XMB time zone offset in minutes (e.g. 120 for UTC+2)
    dst: bool                # XMB summer time on


@dataclass
class PushItem:
    src: Union[Path, bytes]  # local file, or the bytes themselves
    dest: str                # ms0:/...
    mtime: Optional[int] = None  # default: the local file's mtime (bytes: now)
    ifok: bool = False       # link v5+: written only when no file before it in this batch failed (else XE_SKIP)
    remove: bool = False     # not a file: dest is deleted at this point of the stream (src ignored; missing = ok)
    force: bool = False      # always sent: the caller knows the card holds other content (same size + mtime or not)
    verify: bool = False     # the PSP reads the written file back and checks its CRC before the rename, and it always
    #                          goes the .part way (also when new). PSPURP's own files get it anyway (_verified)


def _verified(it: "PushItem") -> bool:
    """Read back + never straight to its final name: asked for, or one of PSPURP's own files (the link, the
    launcher, the menu plugin: self_files), whose loss mid-write would cut the PSP off from the PC."""
    if it.remove:
        return False
    if it.verify:
        return True
    from .self_files import is_self
    return is_self(it.dest)


@dataclass
class FileResult:
    dest: str
    status: str              # "ok" | "skipped" | "error"
    code: int = 0            # 0 or an unsigned PSP status (0x8001xxxx kernel errno, 0x8F58xxxx XE_*)
    message: str = ""
    bytes: int = 0
    crc: int = 0
    resumed_from: int = 0


@dataclass
class BatchResult:
    files: list = field(default_factory=list)   # FileResult, in item order
    bytes_sent: int = 0
    seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return all(f.status != "error" for f in self.files)

    @property
    def errors(self) -> list:
        return [f for f in self.files if f.status == "error"]


Progress = Callable[[int, int, int, int, str], None]   # bytes_done, bytes_total, files_done, files_total, current


def under(path: str, folder: str) -> bool:
    a, b = path.lower().rstrip("/"), folder.lower().rstrip("/")
    return bool(b) and (a == b or a.startswith(b + "/"))


def check_dest(p: str) -> None:
    low = p.lower()
    if not (low.startswith("ms0:/") or low.startswith("ef0:/")) or "/../" in p + "/" or "//" in p[4:] or "\\" in p:
        raise TransferError(f"Not a PSP path: {p}", XE_PATH, p)


# ---- wire ----------------------------------------------------------------------------------------------------

class _Wire:
    def __init__(self, sock: socket.socket, timeout: float) -> None:
        self.sock = sock
        self.timeout = timeout
        self.buf = bytearray()
        self.lock = threading.Lock()   # writers
        sock.settimeout(timeout)
        # the sender thread gets its own socket object: a timeout is per object, and the reader's short poll
        # timeouts must not cut a send that waits on a slow memory stick (flow control)
        self.wsock = sock.dup()
        self.wsock.settimeout(self.SEND_STALL)

    def send(self, typ: int, seq: int, payload: bytes = b"", flags: int = 0, raw: bytes = b"") -> None:
        if len(payload) > MAX_PAYLOAD:
            raise TransferError("message too long (path list too big)", XE_PROTO)
        with self.lock:
            try:
                self.wsock.sendall(HDR.pack(MAGIC, typ, flags, seq, len(payload)) + payload + raw)
            except socket.timeout as e:
                raise SendStalled(f"The PSP link dropped while sending ({e}).") from e
            except OSError as e:
                raise LinkLost(f"The PSP link dropped while sending ({e}).") from e

    # no progress at all for this long while sending = the PSP is gone. A full pipe takes new data only after up to
    # 3.25 MB have drained (Linux wakes a sender at 1/3 free): 69 s on a 48 KB/s link
    SEND_STALL = 90.0

    def send_raw(self, data) -> None:
        """In 64 KB pieces: a slow memory stick legitimately holds the stream back (flow control), so the
        timeout is per piece (no progress), not for the whole buffer."""
        mv = memoryview(data)
        with self.lock:
            try:
                for i in range(0, len(mv), 65536):
                    self.wsock.sendall(mv[i:i + 65536])
            except socket.timeout as e:
                raise SendStalled(f"The PSP link dropped while sending ({e}).") from e
            except OSError as e:
                raise LinkLost(f"The PSP link dropped while sending ({e}).") from e

    def _fill(self, n: int, timeout: Optional[float]) -> None:
        end = None if timeout is None else time.monotonic() + timeout
        while len(self.buf) < n:
            if end is not None:
                left = end - time.monotonic()
                # past the deadline: still take what already arrived (a busy / starved PC side must not read as
                # a silent PSP), only an empty socket is a timeout
                self.sock.settimeout(left if left > 0 else 0.0)
            else:
                self.sock.settimeout(None)
            try:
                d = self.sock.recv(max(65536, n - len(self.buf)))
            except (socket.timeout, BlockingIOError) as e:
                if end is not None and end - time.monotonic() > 0:
                    continue                      # (spurious early wake-up)
                if end is not None and left > 0:
                    try:                          # the wait ran out while this thread wasn't scheduled: look once more
                        self.sock.settimeout(0.0)
                        d = self.sock.recv(max(65536, n - len(self.buf)))
                    except (socket.timeout, BlockingIOError):
                        raise LinkTimeout("The PSP stopped answering.") from e
                    except OSError as e2:
                        raise LinkLost(f"The PSP link dropped ({e2}).") from e2
                else:
                    raise LinkTimeout("The PSP stopped answering.") from e
            except OSError as e:
                raise LinkLost(f"The PSP link dropped ({e}).") from e
            if not d:
                raise LinkLost("The PSP link closed (cable out, PSP asleep or reset, or another tool took over).")
            self.buf += d

    def read_exact(self, n: int, timeout: Optional[float] = -1) -> bytes:
        self._fill(n, self.timeout if timeout == -1 else timeout)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def recv(self, timeout: Optional[float] = -1):
        """One whole message; on a timeout nothing is consumed."""
        t = self.timeout if timeout == -1 else timeout
        self._fill(HDR.size, t)
        magic, typ, flags, seq, plen = HDR.unpack_from(self.buf)
        if magic != MAGIC:
            raise LinkLost("Garbled data from the PSP link.")
        self._fill(HDR.size + plen, t)
        pl = bytes(self.buf[HDR.size:HDR.size + plen])
        del self.buf[:HDR.size + plen]
        return typ, flags, seq, pl


# Paths go over the link as the bytes PSP programs use (names.link_bytes: UTF-8, or Shift-JIS for kanji, #94);
# names the PSP lists come back through names.from_psp_bytes.
_wire = names.link_bytes


def _result(payload: bytes):
    st, crc, n, ms = _RESULT.unpack_from(payload)
    return st & 0xFFFFFFFF, crc, n, ms, names.from_psp_bytes(payload[_RESULT.size:])


def _entry(payload: bytes) -> Entry:
    st, mode, size, mtime, crc = _ENTRY.unpack_from(payload)
    return Entry(names.from_psp_bytes(payload[_ENTRY.size:]), bool(mode & 1), size, mtime, crc, st & 0xFFFFFFFF)


def file_crc(path: Path, chunk: int = 1 << 20) -> int:
    c = 0
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                return c
            c = zlib.crc32(b, c)


# ---- the client ----------------------------------------------------------------------------------------------

Connector = Callable[[], socket.socket]


def tcp_connector(host: str = TUNNEL_HOST, port: int = TUNNEL_PORT, timeout: float = 3.0) -> Connector:
    def connect() -> socket.socket:
        try:
            s = socket.create_connection((host, port), timeout=timeout)
        except OSError as e:
            raise LinkUnavailable(
                "The PSP link relay is not running (usbhostfs_pc with the transfer tunnel, port "
                f"{port}). Plug the PSP in with developer mode on.") from e
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        for opt in (socket.SO_SNDBUF, socket.SO_RCVBUF):
            try:
                s.setsockopt(socket.SOL_SOCKET, opt, 4 << 20)
            except OSError:
                pass
        return s
    return connect


def _session(fn):
    """Public op: a session a Stop cut off (``_abort_socks``) is reopened first, in the caller's thread (which holds
    the caller's session lock), so a cancel stays instant and the next read / sync just works. A session ended by
    :meth:`PspTransfer.close` stays closed."""
    def op(self, *a, **kw):
        if self._aborted:
            self._reopen()
        return fn(self, *a, **kw)
    op.__name__, op.__qualname__, op.__doc__ = fn.__name__, fn.__qualname__, fn.__doc__
    op.__wrapped__ = fn
    return op


class PspTransfer:
    """One session with the PSP's transfer engine. Not thread-safe: use from one thread (callbacks run in it)."""
    REOPEN_WAIT = 15.0       # s: the next op after a Stop waits that long for a new session (HELLO_WAIT and retries)

    def __init__(self, sock: socket.socket, hello: Hello, wire: _Wire, connector: Connector) -> None:
        self.hello = hello
        self._w = wire
        self._sock = sock
        self._seq = 1
        self._connector = connector
        self.closed = False
        self._aborted = False      # cut off by a cancel / GameBusy (not close()): reopened by the next op
        self._missing: set = set()
        self._parts_seen: set = set()

        self._sbegin: Optional[list] = None    # [seq, status or None] of the batch's SBEGIN (answered mid-stream)

    # -- connect / close --
    @classmethod
    def connect(cls, connector: Optional[Connector] = None, hello_timeout: float = HELLO_WAIT,
                timeout: float = 20.0) -> "PspTransfer":
        """Open a session. LinkUnavailable when the relay or the PSP's engine does not answer."""
        connector = connector or tcp_connector()
        sock = connector()
        w = _Wire(sock, timeout)
        try:
            w.send(T_HELLO, 0, struct.pack("<I", VERSION))
            typ, _, _, pl = w.recv(hello_timeout)
        except LinkLost as e:
            w.wsock.close()
            sock.close()
            raise LinkUnavailable(
                "The PSP did not answer on the transfer link (PSP not connected, asleep, or running a link "
                "without the transfer engine).") from e
        if typ != R_HELLO:
            w.wsock.close()
            sock.close()
            raise LinkUnavailable("Unexpected answer from the PSP link.")
        v, chunk, nb, fl = _HELLO.unpack_from(pl)
        if v >= 2 and len(pl) >= _HELLO2.size:
            _v, _c, _n, _f, fr, tot, cl = _HELLO2.unpack_from(pl)
            h = Hello(v, chunk, nb, bool(fl & HF_LAUNCHER), pl[_HELLO2.size:].decode("utf-8", "replace"), fr, tot, cl,
                      v >= STREAM_VERSION and bool(fl & HF_JOURNAL))
        else:
            h = Hello(v, chunk, nb, bool(fl & HF_LAUNCHER), pl[_HELLO.size:].decode("utf-8", "replace"))
        return cls(sock, h, w, connector)

    def close(self, sync: bool = True) -> None:
        """End the session (BYE also syncs the memory stick)."""
        self._aborted = False      # closed for good: no op reopens it
        if self.closed:
            return
        self.closed = True
        try:
            if sync:
                seq = self._next()
                self._w.send(T_BYE, seq)
                self._wait_result(seq, timeout=15)
        except LinkError:
            pass
        finally:
            try:
                self._close_socks()
            except OSError:
                pass

    def __enter__(self) -> "PspTransfer":
        return self

    def __exit__(self, *exc) -> None:
        self.close(sync=exc[0] is None)

    def reconnect(self, wait: float = 30.0) -> None:
        """New session after LinkLost (e.g. the PSP woke up: its link comes back ~1.2 s after resume)."""
        try:
            self._close_socks()
        except OSError:
            pass
        end = time.monotonic() + wait
        last: Exception = LinkUnavailable("PSP link not back")
        while time.monotonic() < end:
            try:
                n = PspTransfer.connect(self._connector)
                self.__dict__.update(n.__dict__)
                return
            except LinkUnavailable as e:
                last = e
                time.sleep(1.0)
        raise last

    def _reopen(self) -> None:
        """New session after a Stop cut the last one off. LinkLost when the PSP doesn't answer (it's gone)."""
        try:
            self.reconnect(self.REOPEN_WAIT)
        except LinkUnavailable as e:
            raise LinkLost(f"The PSP link didn't come back after the stop ({e}).") from e

    # -- helpers --
    def _abort_socks(self) -> None:
        """Cancel: the session ends NOW. A reset (linger 0) instead of an orderly end, so the relay drops what is
        still in the pipe (MBs: on a slow card many seconds of writing after the click, the next request queued
        behind it) and the PSP ends at the file it is in (cut off: deleted, or its .part kept with PF_KEEP).
        shutdown() wakes the sender blocked in a send on a full pipe."""
        if self.closed:
            return
        self.closed = True
        self._aborted = True
        try:
            self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        except (OSError, ValueError):
            pass                       # not TCP (tests: a socket pair)
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._close_socks()

    def _close_socks(self) -> None:
        for so in (self._w.wsock, self._sock):
            try:
                so.close()
            except OSError:
                pass

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    def _wait_result(self, seq: int, timeout: Optional[float] = -1):
        while True:
            typ, _, s, pl = self._w.recv(timeout)
            if typ == R_RESULT and s == seq:
                return _result(pl)

    def _check_busy(self, path: str) -> None:
        if self.hello.busy_path and under(path, self.hello.busy_path):
            raise TransferError(f"{path}: {status_text(XE_BUSY)}", XE_BUSY, path)

    def _batched_paths(self, paths: Sequence[str]) -> Iterable[list]:
        cur, size = [], 0
        for p in paths:
            b = len(_wire(p)) + 1
            if cur and size + b > MAX_PAYLOAD:
                yield cur
                cur, size = [], 0
            cur.append(p)
            size += b
        if cur:
            yield cur

    # -- simple commands --
    @_session
    def ping(self) -> float:
        t = time.monotonic()
        seq = self._next()
        self._w.send(T_PING, seq)
        self._wait_result(seq)
        return time.monotonic() - t

    @_session
    def statfs(self) -> tuple:
        """(free bytes, total bytes, cluster size) of ms0: right now. Engine v2+."""
        seq = self._next()
        self._w.send(T_STATFS, seq)
        while True:
            typ, _, sq, p = self._w.recv(-1)
            if sq == seq and typ == R_STATFS:
                st, fr, tot, cl = _STATFS.unpack_from(p)
                st &= 0xFFFFFFFF
                if st:
                    raise TransferError(f"free space: {status_text(st)}", st)
                return fr, tot, cl
            if sq == seq and typ == R_RESULT:
                raise TransferError("free space: link too old", _result(p)[0])

    @_session
    def get_clock(self) -> "Clock":
        """The PSP's clock: UTC unix seconds + the XMB's time zone offset (minutes) and summer time flag."""
        return self._clock(b"", 0)

    @_session
    def set_clock(self, utc: Optional[int] = None, tz_offset_min: Optional[int] = None,
                  dst: Optional[bool] = None, manual: bool = False) -> "Clock":
        """Set any of: the RTC (UTC unix seconds, 2000-2100), the time zone offset (-720..840, multiple of
        15) and summer time. None = keep. Only while the launcher runs (XE_BUSY in a game). With the
        launcher's "Sync clock with PC" off (state.txt clock_sync=0) only manual=True (the user pressed Fix)
        goes through, else XE_OFF. Returns the new clock. The XMB shows a new zone/summer time after it
        restarts (it reads the registry at start)."""
        if tz_offset_min is not None and (not -720 <= tz_offset_min <= 840 or tz_offset_min % 15):
            raise TransferError("time zone offset out of range", XE_RANGE)
        if utc is not None and not 946684800 <= utc <= 4102444800:
            raise TransferError("date out of range (2000-2100)", XE_RANGE)
        pl = _CLOCK_SET.pack(int(utc or 0), CLOCK_KEEP if tz_offset_min is None else int(tz_offset_min),
                             -1 if dst is None else int(bool(dst)))
        c = self._clock(pl, 1 if manual else 0)
        return c

    def _clock(self, pl: bytes, flags: int) -> "Clock":
        seq = self._next()
        self._w.send(T_CLOCK, seq, pl, flags)
        while True:
            typ, _, s, p = self._w.recv(-1)
            if s == seq and typ == R_CLOCK:
                st, u, tz, dst = _CLOCK.unpack_from(p)
                st &= 0xFFFFFFFF
                if st:
                    raise TransferError(f"clock: {status_text(st)}", st)
                return Clock(u, tz, bool(dst))
            if s == seq and typ == R_RESULT:   # an engine without T_CLOCK answers with a protocol error
                st = _result(p)[0]
                raise TransferError(f"clock: {status_text(st)} (link too old?)", st)

    @_session
    def recover(self) -> int:
        """Engine v4: settle a batch journal an interrupted batch left (crash / power loss mid-batch): the PSP removes
        the listed files that were cut off half-written, then the journal. Returns how many it removed. A journal
        with files in the running game's folder stays for later. Older links: nothing (0)."""
        if (self.hello.version or 0) < STREAM_VERSION:
            return 0
        seq = self._next()
        self._w.send(T_RECOVER, seq)
        st, _, n, _, _ = self._wait_result(seq, timeout=600)
        if st == 0:
            self.hello.journal_pending = False
        return n

    @_session
    def sync(self) -> None:
        seq = self._next()
        self._w.send(T_SYNC, seq)
        st, *_ = self._wait_result(seq, timeout=30)
        if st:
            raise TransferError(f"sync: {status_text(st)}", st)

    @_session
    def stat(self, paths: Sequence[str], hashes: bool = False) -> dict:
        """{path: Entry or None (missing)} for absolute PSP paths. A path the PSP can't look at (an I/O error…) is not
        "missing": TransferError, as in ``manifest``."""
        out: dict = {}
        bad = None
        for group in self._batched_paths(list(paths)):
            seq = self._next()
            self._w.send(T_STAT, seq, b"\0".join(_wire(p) for p in group), MF_HASH if hashes else 0)
            while True:
                typ, _, s, pl = self._w.recv(None if hashes else -1)
                if s != seq:
                    continue
                if typ == R_ENTRY:
                    e = _entry(pl)
                    st = e.status & 0xFFFFFFFF
                    out[e.path] = e if st == 0 else None
                    if st and not is_missing(st):
                        bad = bad or (e.path, st)
                elif typ == R_DONE:
                    st = _DONE.unpack_from(pl)[0] & 0xFFFFFFFF
                    if st:
                        bad = bad or (group[0], st)
                    break
            if bad is not None:          # (after the group's last answer: the session stays in step)
                raise TransferError(f"stat {bad[0]}: {status_text(bad[1])}", bad[1], bad[0])
        return out

    def _lookup(self, paths: Sequence[str]) -> dict:
        """Like stat(), but a folder holding several of the paths is listed once (one directory read is
        ~40x cheaper on the PSP than a getstat per file)."""
        by_dir: dict = {}
        for p in paths:
            d, _, name = p.rpartition("/")
            by_dir.setdefault(d, []).append((p, name))
        out: dict = {}
        single = []
        self._parts_seen = set()
        listed = self._manifests([d for d, lst in by_dir.items() if len(lst) >= 4])
        for d, lst in by_dir.items():
            if len(lst) < 4:
                single += [p for p, _ in lst]
                continue
            m = listed[d]
            self._parts_seen |= {f"{d}/{k}" for k, e in m.items() if not e.is_dir and k.lower().endswith(".part")}
            low = {k.lower(): e for k, e in m.items()}   # FAT: case-insensitive
            for p, name in lst:
                e = low.get(name.lower())
                if e is not None:
                    e.path = p
                out[p] = e
        if single:
            st = self.stat(single)
            out.update(st)
            self._parts_seen |= {p for p, e in st.items() if e is not None and p.lower().endswith(".part")}
        return out

    def _manifests(self, folders: Sequence[str]) -> dict:
        """{folder: {name: Entry}} of several folders (not recursive, no hashes), all asked for in one go: one round
        trip instead of one per folder (the PSP answers them in order). A missing folder -> {}."""
        seqs: dict = {}
        todo = list(folders)

        def ask() -> None:          # at most WINDOW listings in flight (see _simple_batch)
            while todo and len(seqs) < self.WINDOW:
                d = todo.pop(0)
                f = d.rstrip("/")
                if f.endswith(":"):
                    f += "/"
                seq = self._next()
                self._w.send(T_MANIFEST, seq, _wire(f), 0)
                seqs[seq] = d
        out: dict = {d: {} for d in folders}
        ask()
        while seqs:
            typ, _, s, pl = self._w.recv(120)
            if s not in seqs:
                continue
            if typ == R_ENTRY:
                e = _entry(pl)
                e.crc = None
                out[seqs[s]][e.path] = e
            elif typ == R_DONE:
                st, _n = _DONE.unpack_from(pl)
                st &= 0xFFFFFFFF
                if st and st != 0x80010002:
                    raise TransferError(f"manifest {seqs[s]}: {status_text(st)}", st, seqs[s])
                del seqs[s]
                ask()
        return out

    @_session
    def manifest(self, folder: str, recursive: bool = True, hashes: bool = False) -> dict:
        """{relative path: Entry} under folder (dirs included, is_dir=True). Missing folder -> {}.
        hashes=True makes the PSP read every file (slow for big folders)."""
        folder = folder.rstrip("/")
        if folder.endswith(":"):
            folder += "/"                     # the device root: the PSP side only takes "ms0:/…" paths
        seq = self._next()
        self._w.send(T_MANIFEST, seq, _wire(folder),
                     (MF_RECURSIVE if recursive else 0) | (MF_HASH if hashes else 0))
        out: dict = {}
        while True:
            typ, _, s, pl = self._w.recv(None if hashes else 120)
            if s != seq:
                continue
            if typ == R_ENTRY:
                e = _entry(pl)
                if not hashes:
                    e.crc = None
                out[e.path] = e
            elif typ == R_DONE:
                st, _n = _DONE.unpack_from(pl)
                st &= 0xFFFFFFFF
                if st and st != 0x80010002:
                    raise TransferError(f"manifest {folder}: {status_text(st)}", st, folder)
                return out

    # requests in flight at most: the replies are read while sending, else thousands of requests fill both sides'
    # socket buffers (the PC blocked sending, the PSP blocked answering: a hang). Still one stream, no round trips.
    WINDOW = 64

    def _simple_batch(self, typ: int, payloads: Sequence[tuple], timeout: float = 60) -> list:
        res: list = []
        flight: list = []

        def take() -> None:
            seq, label = flight.pop(0)
            st, _, n, _, _ = self._wait_result(seq, timeout)
            res.append(FileResult(label, "ok" if st == 0 else "error", st, status_text(st), n))
        for flags, pl, label in payloads:
            if len(flight) >= self.WINDOW:
                take()
            seq = self._next()
            self._w.send(typ, seq, pl, flags)
            flight.append((seq, label))
        while flight:
            take()
        return res

    @_session
    def delete_batch(self, paths: Sequence[str], recursive: bool = False) -> list:
        """Delete files (and their .part) or, with recursive=True, whole folders. Missing = error 'not found'."""
        for p in paths:
            check_dest(p)
            self._check_busy(p)
        return self._simple_batch(T_DELETE, [(DF_RECURSIVE if recursive else 0, _wire(p), p) for p in paths], 300)

    @_session
    def mkdirs(self, paths: Sequence[str]) -> list:
        for p in paths:
            check_dest(p)
            self._check_busy(p)
        return self._simple_batch(T_MKDIR, [(0, _wire(p), p) for p in paths])

    @_session
    def rename_batch(self, pairs: Sequence[tuple], overwrite: bool = False) -> list:
        """[(old, new)]: files or folders, both in the SAME folder (the PSP's FAT rename across folders renames in
        place under the new name and still says ok): a cross-folder pair raises TransferError XE_XDIR before
        anything is sent. overwrite removes an existing new FILE."""
        for a, b in pairs:
            for p in (a, b):
                check_dest(p)
                self._check_busy(p)
            if a.rstrip("/").rpartition("/")[0].lower() != b.rstrip("/").rpartition("/")[0].lower():
                raise TransferError(f"{a} -> {b}: {status_text(XE_XDIR)}", XE_XDIR, a)
        return self._simple_batch(T_RENAME, [(RF_OVERWRITE if overwrite else 0, _wire(a) + b"\0" + _wire(b), a)
                                             for a, b in pairs])

    @_session
    def clean_parts(self, folder: str) -> int:
        """Remove leftover *.part files under folder (never in the busy folder). Returns how many."""
        check_dest(folder)
        seq = self._next()
        self._w.send(T_CLEAN, seq, _wire(folder.rstrip("/")))
        st, _, n, _, _ = self._wait_result(seq, 300)
        if st and st != 0x80010002:
            raise TransferError(f"clean {folder}: {status_text(st)}", st, folder)
        return n

    # -- push --
    @_session
    def push_batch(self, items: Sequence[PushItem], progress: Optional[Progress] = None,
                   cancel: Optional[threading.Event] = None, compare: str = "mtime+hash", resume: bool = False,
                   set_mtime: bool = True, readback: bool = False, direct: bool = False,
                   reconnect_wait: float = 0.0, label: str = "", stream: Optional[bool] = None) -> BatchResult:
        """Send many files in one stream.

        compare: "none" (always send), "size" (skip when the size matches: only for a folder of exactly these files
        that a cut-off push left, e.g. an install's staging folder), "mtime" (skip when size + mtime match), "hash" (skip when size + CRC
        match; the PSP reads the file), "mtime+hash" (mtime first, CRC for same-size files whose mtime differs).
        resume=False (default): a file cut off mid-way (cancel, link lost, sleep) is deleted by the PSP, and
        stale *.part files in the folders this batch touches are deleted first, so no half file keeps card
        space. resume=True: the PSP keeps the partial <dest>.part and the next push continues it by offset.
        direct: no .part (for a staging folder you rename yourself).
        Before sending, the card's free space is checked (cluster-rounded sizes + 1 MiB): TransferError
        XE_SPACE if the batch does not fit, nothing is sent.
        reconnect_wait > 0: on LinkLost wait that long for the PSP to come back and continue (e.g. after sleep).
        Cancel: set the event; Cancelled is raised (finished files stay).
        label: what the PSP's progress window calls the batch (e.g. the game's title); links from version 3 on get
        the batch's file count and size first (BATCH), so the PSP shows file N of M and the total.
        stream (default: when the link is version 4+ and not direct): a journaled batch. The PSP first stores the
        batch's verify list (SBEGIN: path, size, mtime, CRC per file) as a journal, then takes the files back to back;
        a file that is NEW on the card goes straight to its final name (no .part + rename: about 40 % less memory
        stick work per new file), replaced files still go .part -> rename. At the end the PC checks the verify list
        against the folders' listings and the journal goes (SCOMMIT). A crash or power loss mid-batch: the next
        batch (or recover()) removes what the journal shows as cut off; files already complete stay, so the next
        push resumes after the last complete file."""
        t0 = time.monotonic()
        res = BatchResult()
        prep = []
        for it in items:
            check_dest(it.dest)
            if isinstance(it.src, (bytes, bytearray, memoryview)):
                data = bytes(it.src)
                prep.append([it, len(data), it.mtime or int(time.time()), zlib.crc32(data), data])
            else:
                stt = os.stat(it.src)
                prep.append([it, stt.st_size, it.mtime or int(stt.st_mtime), None, None])
        results = {i: None for i in range(len(prep))}
        bad = False
        for i, (it, *_rest) in enumerate(prep):
            if self.hello.busy_path and under(it.dest, self.hello.busy_path):
                results[i] = FileResult(it.dest, "error", XE_BUSY, status_text(XE_BUSY))
                bad = bad or not it.remove
            elif it.ifok and bad:      # (the PSP never sees this batch's refusals made here)
                results[i] = FileResult(it.dest, "error", XE_SKIP, status_text(XE_SKIP))
        total = sum(p[1] for i, p in enumerate(prep) if results[i] is None)
        done_bytes = [0]
        attempts = 0
        streamed = (stream is None or stream) and not direct

        def journaled() -> bool:
            return streamed and (self.hello.version or 0) >= STREAM_VERSION
        while True:
            todo = [i for i in results if results[i] is None]
            if not todo:
                break
            try:
                if journaled() and self.hello.journal_pending:
                    self.recover()          # before the plan: a cut-off file must not look like an old version
                self._sbegin = None
                plan = self._plan(prep, todo, results, compare, resume, direct)
                self._check_space(prep, plan)
                nbytes = sum(prep[i][1] - off for i, off in plan.items())
                to_direct: set = set()
                if journaled() and plan:
                    to_direct = self._begin(prep, plan, label, nbytes, set_mtime, resume)
                else:
                    self._announce(len(plan), nbytes, label)
                self._stream(prep, plan, results, progress, cancel, done_bytes, total, set_mtime, readback, direct,
                             res, resume, to_direct)
                if journaled() and plan:
                    if self._sbegin is not None and self._sbegin[1]:
                        to_direct = set()     # no journal on the PSP: it wrote every file the .part way
                    self._verify(prep, plan, results, to_direct)
                    self._commit()
                # CRC failures: one more try from scratch. "Already exists": the file was sent as new (PF_NEW, the
                # PSP skips the remove before the rename) but is there after all (FAT matched another case of the
                # name, or it appeared meanwhile): the next try looks again and replaces it
                again = (XE_CRC, XE_RESUME, XE_SIZE, SCE_EEXIST)
                retry = [i for i in plan if results[i] and results[i].code in again]
                if retry and all(r.code in again + (XE_SKIP,) for r in results.values()
                                 if r is not None and r.status == "error"):
                    # every failure is retried: the files skipped after them (PF_IFOK) go again too, behind them
                    retry = sorted(retry + [i for i in plan if results[i] and results[i].code == XE_SKIP])
                if retry and attempts < 2:
                    attempts += 1
                    for i in retry:
                        results[i] = None
                    resume = False
                    continue
                break
            except LinkLost:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                if reconnect_wait <= 0:
                    raise
                self.reconnect(reconnect_wait)
        res.files = [results[i] for i in range(len(prep))]
        res.seconds = time.monotonic() - t0
        return res

    SPACE_MARGIN = 1 << 20
    STALL_PER_FILE = 0.5      # s of silence allowed per unanswered file in the pipe (FAT work ~0.1-0.3 s per file)
    PIPE_RATE = 48 * 1024     # bytes/s: the slowest link: over Wi-Fi 100-190 KB/s arrive while ~11 MB sit in the buffers
    # the most that can still be under way: this socket + the relay's (4 MB asked for each, Linux doubles it; 15.8 MB
    # measured) + the relay's and the PSP's own buffers (~1 MB). More unanswered bytes than this were taken long ago
    PIPE_MAX = 18 << 20
    GAME_SILENCE = 8.0        # s without any answer while a game runs (plus data in the pipe): GameBusy

    def _announce(self, files: int, nbytes: int, label: str) -> None:
        """BATCH (link version 3+): the totals for the PSP's progress window. Older links would end the session on
        an unknown message, so they get nothing."""
        if not files or (self.hello.version or 0) < 3:
            return
        seq = self._next()
        lab = _label_bytes(label)
        self._w.send(T_BATCH, seq, struct.pack("<IQ", files, max(0, nbytes)) + lab)
        self._wait_result(seq)

    def _begin(self, prep, plan, label: str, nbytes: int, set_mtime: bool, keep: bool) -> set:
        """SBEGIN (v4): the batch's verify list goes to the PSP's journal before any file. Returns the plan indexes
        that may go straight to their final name (new files with an mtime: the mtime, set last, marks them
        complete for a recovery); empty when the PSP could not keep a journal (it then uses .part for all)."""
        direct = {i for i, off in plan.items() if set_mtime and not keep and off == 0 and prep[i][2] > 0
                  and not prep[i][0].remove and prep[i][0].dest in self._missing and not _verified(prep[i][0])}
        jl = bytearray()
        for i in plan:
            it, size, mtime, crc, _ = prep[i]
            if it.remove:
                continue
            p = _wire(it.dest)
            fl = (JF_DIRECT if i in direct else 0) | (JF_KEEP if keep else 0)
            jl += _JENTRY.pack(size, (crc or 0) & 0xFFFFFFFF, mtime & 0xFFFFFFFF, fl, len(p)) + p
        seq = self._next()
        lab = _label_bytes(label)
        nfiles = sum(1 for i in plan if not prep[i][0].remove)
        self._w.send(T_SBEGIN, seq, _SBEGIN.pack(nfiles, max(0, nbytes), len(jl)) + lab)
        self._w.send_raw(jl)
        # the files follow at once (no round trip): the PSP takes PF_DIRECT only while its journal is on the card,
        # else it writes those the .part way; the answer arrives first in the stream (_stream records it)
        self._sbegin = [seq, None]
        return direct

    def _verify(self, prep, plan, results, direct: set) -> None:
        """The verify list against the card: every file the PSP reported written must be listed in its folder with
        its size (one listing per folder, all asked at once). A miss turns into an error (retried); a missing or
        wrong file that went straight to its final name is removed."""
        by_dir: dict = {}
        last = {prep[i][0].dest.lower(): i for i in plan}   # a path written twice (provisional, then final manifest):
        for i in plan:                                       # only its last version is on the card
            r = results.get(i)
            if r is not None and r.status == "ok" and not prep[i][0].remove and last[prep[i][0].dest.lower()] == i:
                d, _, name = prep[i][0].dest.rpartition("/")
                by_dir.setdefault(d, []).append((i, name))
        if not by_dir:
            return
        # a folder with few written files: a getstat each (a big game folder's listing costs ~0.6 ms per entry)
        few = [prep[i][0].dest for lst in by_dir.values() if len(lst) < 4 for i, _n in lst]
        listing = self._manifests([d for d, lst in by_dir.items() if len(lst) >= 4])
        if few:
            for p, e in self.stat(few).items():
                d, _, name = p.rpartition("/")
                if e is not None:
                    listing.setdefault(d, {})[name] = e
        drop = []
        for d, lst in by_dir.items():
            low = {k.lower(): e for k, e in listing.get(d, {}).items()}
            for i, name in lst:
                e = low.get(name.lower())
                if e is None or e.is_dir or e.size != prep[i][1]:
                    dest = prep[i][0].dest
                    results[i] = FileResult(dest, "error", XE_SIZE, "the file isn't on the PSP as it was sent "
                                            f"(checked after the batch: {status_text(XE_SIZE)})")
                    if i in direct and e is not None and not e.is_dir:
                        drop.append(dest)
        if drop:
            self._simple_batch(T_DELETE, [(0, _wire(p), p) for p in drop], 60)

    def _commit(self) -> None:
        """SCOMMIT (v4): the batch is checked, its journal goes. A failure only leaves a journal the next batch
        removes."""
        seq = self._next()
        self._w.send(T_SCOMMIT, seq)      # not waited for: its answer is skipped by the next request's reader

    def _check_space(self, prep, plan) -> None:
        if not plan or (self.hello.version or 0) < 2:
            return
        free, _tot, cl = self.statfs()
        cl = cl or 32768
        # file by file, as the PSP does it: the new one is written beside the old one, which then goes. Adding up only
        # the new ones refused an update of all players (25 MB) on a stick with 20 MB free, though it hardly grows
        need = used = 0
        for i, off in plan.items():
            used += -(-(prep[i][1] - off) // cl) * cl
            need = max(need, used)
            used -= -(-self._replaced.get(i, 0) // cl) * cl
        need += self.SPACE_MARGIN
        if need > free:
            mb = 1024 * 1024
            raise TransferError(f"Not enough free space on the memory stick: this needs {need / mb:.1f} MB, "
                                f"{free / mb:.1f} MB are free.", XE_SPACE)

    def _plan(self, prep, todo, results, compare, resume, direct) -> dict:
        """{index: offset} to send; fills results with skips."""
        dests = [prep[i][0].dest for i in todo if not prep[i][0].remove]
        st = self._lookup(dests + ([] if direct else [d + ".part" for d in dests]))
        gone = {prep[i][0].dest.lower() for i in todo if prep[i][0].remove}   # deleted earlier in this stream
        self._missing = {d for d in dests if st.get(d) is None or d.lower() in gone}
        self._replaced = {}          # {index: size of the file it replaces} (_check_space)
        first: set = set()
        for i in todo:
            it = prep[i][0]
            old = st.get(it.dest)
            if it.remove or it.dest in self._missing or it.dest.lower() in first or old is None or old.is_dir:
                continue
            first.add(it.dest.lower())      # (a second item for the same path replaces the first one, not this file)
            self._replaced[i] = old.size
        need_hash = []
        plan = {}
        seen: set = set()
        for i in todo:
            it, size, mtime, crc, _ = prep[i]
            if it.remove:
                plan[i] = 0
                continue
            dup = it.dest.lower() in seen
            seen.add(it.dest.lower())
            if it.dest.lower() in gone or dup or it.force:
                # the file there now is gone by the time this one arrives / an earlier item of this stream writes the
                # same path (a provisional manifest) / the caller knows it replaces other content: no compare
                plan[i] = 0
                continue
            e = st.get(it.dest)
            if e is not None and not e.is_dir and e.size == size and compare != "none":
                if compare == "size":
                    results[i] = FileResult(it.dest, "skipped", bytes=0)
                    continue
                if compare in ("mtime", "mtime+hash") and abs(e.mtime - mtime) <= 2:
                    results[i] = FileResult(it.dest, "skipped", bytes=0)
                    continue
                if compare in ("hash", "mtime+hash"):
                    need_hash.append(i)
                    continue
            plan[i] = 0
        if need_hash:
            hs = self.stat([prep[i][0].dest for i in need_hash], hashes=True)
            for i in need_hash:
                it = prep[i][0]
                if prep[i][3] is None:
                    prep[i][3] = file_crc(it.src)
                e = hs.get(it.dest)
                if e is not None and e.crc == prep[i][3]:
                    results[i] = FileResult(it.dest, "skipped", crc=e.crc)
                else:
                    plan[i] = 0
        if not resume:
            # no half files: stale .part files in the touched folders go before anything is sent
            stale = sorted(self._parts_seen)
            if stale:
                self.delete_batch(stale)
        if resume and not direct:
            for i in plan:
                p = st.get(prep[i][0].dest + ".part")
                if p is not None and 0 < p.size <= prep[i][1]:   # == size: only the final rename was missing
                    plan[i] = p.size
        return dict(sorted(plan.items()))

    def _stream(self, prep, plan, results, progress, cancel, done_bytes, total, set_mtime, readback, direct, res,
                keep=False, to_direct: frozenset = frozenset()):
        seqmap: dict = {}
        err: list = []
        flags = PF_CRC | (PF_MTIME if set_mtime else 0) | (PF_READBACK if readback else 0) | (PF_NOPART if direct else 0) \
            | (PF_KEEP if keep else 0)
        files_total = len(prep)
        files_done = [sum(1 for r in results.values() if r is not None)]
        current = [""]

        def sender() -> None:
            try:
                for i, off in plan.items():
                    if cancel is not None and cancel.is_set():
                        break
                    it, size, mtime, crc, data = prep[i]
                    if it.remove:              # a delete at this point of the stream (answered like a PUT)
                        seq = self._next()
                        seqmap[seq] = (i, 0)
                        self._w.send(T_DELETE, seq, _wire(it.dest), 0)
                        continue
                    if crc is None:
                        crc = prep[i][3] = file_crc(it.src)
                    seq = self._next()
                    seqmap[seq] = (i, off)
                    current[0] = it.dest
                    self._w.send(T_PUT, seq, _PUT.pack(size, off, crc, mtime) + _wire(it.dest),
                                 flags | (PF_NEW if it.dest in self._missing else 0) | (PF_DIRECT if i in to_direct else 0)
                                 | (PF_READBACK if _verified(it) else 0)
                                 | (PF_IFOK if it.ifok and (self.hello.version or 0) >= IFOK_VERSION else 0))
                    if data is not None:
                        self._w.send_raw(memoryview(data)[off:])
                        res.bytes_sent += size - off
                        done_bytes[0] += size - off
                        continue
                    with open(it.src, "rb") as f:
                        f.seek(off)
                        left = size - off
                        while left > 0:
                            if cancel is not None and cancel.is_set():
                                raise _Cancel()
                            b = f.read(min(left, 1 << 20))
                            if not b:   # file shrank under us: pad so the stream stays in sync; CRC fails it
                                b = bytes(min(left, 1 << 20))
                            self._w.send_raw(b)
                            left -= len(b)
                            res.bytes_sent += len(b)
                            done_bytes[0] += len(b)
            except _Cancel:
                pass
            except BaseException as e:   # noqa: BLE001 - handed to the caller
                err.append(e)
            finally:
                if cancel is not None and cancel.is_set():
                    self._abort_socks()
                sent_all.set()

        sent_all = threading.Event()
        th = threading.Thread(target=sender, name="psp-push", daemon=True)
        sent0 = done_bytes[0]          # before the start: what the sender puts out at once counts as in the pipe too
        th.start()
        pending = set(plan)
        last_cb = waited = 0.0
        seen_bytes = done_bytes[0]
        acked = [0, 0]                 # files, bytes the PSP has answered for
        try:
            while pending:
                if cancel is not None and cancel.is_set():
                    self._abort_socks()       # not after the sender: it may sit in a send on a full pipe
                    break
                try:
                    typ, _, seq, pl = self._w.recv(0.5)
                    waited = 0.0
                except LinkTimeout:
                    if err:
                        if not self.hello.in_launcher and isinstance(err[0], SendStalled):
                            self._abort_socks()       # the game holds the card and the pipe is full: see below
                            raise GameBusy(GAME_BUSY_TEXT, XE_BUSY) from err[0]
                        raise err[0]
                    waited += 0.5
                    if done_bytes[0] != seen_bytes:   # still streaming: the PSP is busy writing, not gone
                        seen_bytes, waited = done_bytes[0], 0.0
                    # silence is only "gone" once the PSP has had time for what is already in the pipe (socket
                    # buffers + relay hold MBs: on a slow card that is many seconds of FAT work per batch of answers)
                    in_files = max(0, len(seqmap) - acked[0])
                    # (the PSP answers once per file: of a big one most is written already, only PIPE_MAX can be left)
                    in_bytes = min(max(0, done_bytes[0] - sent0 - acked[1]), self.PIPE_MAX)
                    if not self.hello.in_launcher and waited > self.GAME_SILENCE + in_bytes / self.PIPE_RATE:
                        # in a game the link may not get the card (the game / its HOME menu hold it, or too little
                        # memory): say so now instead of a minute of silence and a reconnect
                        self._abort_socks()
                        raise GameBusy(GAME_BUSY_TEXT, XE_BUSY)
                    if waited > self._w.timeout + self.STALL_PER_FILE * in_files + in_bytes / self.PIPE_RATE:
                        raise
                    if progress and time.monotonic() - last_cb > 0.2:
                        progress(done_bytes[0], total, files_done[0], files_total, current[0])
                        last_cb = time.monotonic()
                    continue
                if typ == R_RESULT and self._sbegin is not None and seq == self._sbegin[0]:
                    self._sbegin[1] = _result(pl)[0]
                    continue
                if typ != R_RESULT or seq not in seqmap:
                    continue
                i, off = seqmap[seq]
                st, crc, n, _ms, _p = _result(pl)
                if prep[i][0].remove and st == 0x80010002:
                    st = 0                     # already gone
                acked[0] += 1
                acked[1] += prep[i][1] - off
                it = prep[i][0]
                results[i] = FileResult(it.dest, "ok" if st == 0 else "error", st, status_text(st), n, crc, off)
                pending.discard(i)
                files_done[0] += 1
                if progress and (time.monotonic() - last_cb > 0.1 or not pending):
                    progress(done_bytes[0], total, files_done[0], files_total, it.dest)
                    last_cb = time.monotonic()
        except LinkLost:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            raise
        finally:
            th.join(timeout=30)
        if cancel is not None and cancel.is_set():
            self._abort_socks()
            raise Cancelled("The transfer was cancelled; finished files are kept.")
        if err:
            raise err[0]

    # -- pull --
    @_session
    def pull(self, pairs: Sequence[tuple], progress: Optional[Progress] = None,
             cancel: Optional[threading.Event] = None) -> BatchResult:
        """[(psp_path, local Path)]: each file lands in <local>.part, is CRC-checked, then renamed over <local>."""
        t0 = time.monotonic()
        res = BatchResult()
        seqs: list = []

        def ask() -> None:          # at most WINDOW files asked ahead (see _simple_batch): no hang on big pulls
            while len(seqs) < len(pairs) and len(seqs) - k < self.WINDOW:
                seq = self._next()
                self._w.send(T_GET, seq, _GET.pack(0, 0) + _wire(pairs[len(seqs)][0]))
                seqs.append(seq)
        done = k = 0
        pairs = list(pairs)
        for k, (src, dst) in enumerate(pairs):
            ask()
            seq = seqs[k]
            dst = Path(dst)
            while True:
                typ, _, s, pl = self._w.recv(-1)
                if s == seq and typ == R_DATA:
                    break
            st, total, n = _DATA.unpack_from(pl)
            st &= 0xFFFFFFFF
            if st:
                self._wait_result(seq)
                res.files.append(FileResult(src, "error", st, status_text(st)))
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".part")
            crc, left = 0, n
            with open(tmp, "wb") as f:
                while left:
                    b = self._w.read_exact(min(left, 1 << 20))
                    f.write(b)
                    crc = zlib.crc32(b, crc)
                    left -= len(b)
                    done += len(b)
                    if progress:
                        progress(done, 0, k, len(pairs), src)
                    if cancel is not None and cancel.is_set():
                        self.closed = self._aborted = True
                        self._close_socks()
                        raise Cancelled()
            st, pcrc, _sent, _ms, _ = self._wait_result(seq)
            if st or pcrc != crc:
                tmp.unlink(missing_ok=True)
                code = st or XE_CRC
                res.files.append(FileResult(src, "error", code, status_text(code)))
                continue
            os.replace(tmp, dst)
            res.files.append(FileResult(src, "ok", 0, "ok", n, crc))
            res.bytes_sent += n
        res.seconds = time.monotonic() - t0
        return res


class _Cancel(Exception):
    pass


def available(connector: Optional[Connector] = None) -> tuple:
    """(True, Hello) or (False, plain-language reason). Opens and closes a session."""
    try:
        t = PspTransfer.connect(connector)
    except LinkUnavailable as e:
        return False, str(e)
    h = t.hello
    t.close(sync=False)
    return True, h
