"""The PSP over its USB cable in developer mode (PSPLink): is it there, what is it doing (host0:/pspurp-status,
battery), and "open storage" on request.

The PSPURP launcher in developer mode keeps PSPLink's USB link up (054c:01c9). The PC side of that link is
``usbhostfs_pc`` (psplink-host/devhost.sh starts one; host0: = its first folder argument). The launcher reads
``host0:/pspurp-input`` (one command line, see pspurp-launcher src/pspurp_remote.c) and writes
``host0:/pspurp-status`` ("game=<id> remote=.. owner=.. writer=.. battery=<n> charging=<0|1>").

``<seq> storage open`` makes the launcher switch the link to USB mass storage (054c:01c8): the PC mounts the
memory stick, syncs, and ejects it with the normal safe eject; the PSP then goes back to its home screen and
PSPLink's link comes back. Other tools share host0: (press.sh, launch.sh, pspcmd.sh): this module only ever
writes its one command file and attaches to a running usbhostfs_pc instead of starting a second one.

Linux only (sysfs, /proc); elsewhere everything reports "none" and the PSP button works as before."""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

SONY = "054c"
LINK_PIDS = {"01c9"}               # PSPLink's usbhostfs
STORAGE_PIDS = {"01c8", "02d2"}    # USB storage: the launcher's Connect to PC / the XMB's USB Connection

USB_NONE, USB_LINK, USB_STORAGE = "none", "link", "storage"


# ---- probes -----------------------------------------------------------------------------------------------

def usb_mode(devices: Path = Path("/sys/bus/usb/devices")) -> str:
    """What the PSP is on the bus as: "link" (PSPLink), "storage" or "none"."""
    found = USB_NONE
    try:
        entries = list(devices.iterdir())
    except OSError:
        return USB_NONE
    for d in entries:
        try:
            if (d / "idVendor").read_text().strip().lower() != SONY:
                continue
            pid = (d / "idProduct").read_text().strip().lower()
        except OSError:
            continue
        if pid in LINK_PIDS:
            return USB_LINK
        if pid in STORAGE_PIDS:
            found = USB_STORAGE
    return found


def is_psp_block(device: str, sys_block: Path = Path("/sys/class/block")) -> bool:
    """/dev/sda1 (or sda) is a PSP's memory stick on USB (a Sony USB device above it in sysfs)."""
    name = Path(device).name
    try:
        p = (sys_block / name).resolve()
    except OSError:
        return False
    for _ in range(12):
        if p == p.parent:
            break
        try:
            if (p / "idVendor").read_text().strip().lower() == SONY:
                return True
        except OSError:
            pass
        p = p.parent
    return False


# usbhostfs_pc options that take a value (getopt "vghndcmb:p:f:t:W:A:K:"; -s: older builds). -W <port> = the WiFi
# relay (pspurp-link WIFI.md), -A bind address, -K key folder.
_VALUE_OPTS = ("-b", "-p", "-f", "-t", "-s", "-W", "-A", "-K")
RELAY_NAMES = ("usbhostfs_pc", "usbhostfs_pc-wifi")   # the USB relay, the developer WiFi relay build
DEFAULT_BASE = 10000


def host0_from_cmdline(argv: list[str], cwd: str) -> Path:
    """usbhostfs_pc's host0: = its first non-option argument (options in _VALUE_OPTS take a value)."""
    skip = False
    for a in argv[1:]:
        if skip:
            skip = False
            continue
        if a in _VALUE_OPTS:
            skip = True
            continue
        if a.startswith("-"):
            continue
        p = Path(a)
        return p if p.is_absolute() else Path(cwd) / p
    return Path(cwd)


@dataclass(frozen=True)
class Relay:
    """One running link relay: host0: folder, TCP base port (shell = base, transfer tunnel = base + 8), WiFi or USB."""
    host0: Path
    base: int = DEFAULT_BASE
    wifi: bool = False

    @property
    def tunnel_port(self) -> int:
        return self.base + 8

    def card_id(self) -> str:
        """card_id= of its host0:/pspurp-hello ('' = no hello yet)."""
        try:
            for line in (self.host0 / "pspurp-hello").read_text("utf-8", "replace").splitlines():
                if line.startswith("card_id="):
                    return line[8:].strip()
        except OSError:
            pass
        return ""

    def last_seen(self) -> float:
        """Newest mtime of its host0:/pspurp-hello (written at each connect) and pspurp-status (rewritten while the
        launcher runs); 0 = neither. Both files survive the PSP leaving, so this tells a live relay from a stale one."""
        t = 0.0
        for name in ("pspurp-hello", "pspurp-status"):
            try:
                t = max(t, (self.host0 / name).stat().st_mtime)
            except OSError:
                pass
        return t


def relay_from_cmdline(argv: list[str], cwd: str) -> Relay:
    base, wifi = DEFAULT_BASE, False
    for i, a in enumerate(argv[1:-1], 1):
        if a == "-b" and argv[i + 1].isdigit():
            base = int(argv[i + 1])
        elif a == "-W":
            wifi = True
    return Relay(host0_from_cmdline(argv, cwd), base, wifi)


def find_relays(proc: Path = Path("/proc")) -> list[Relay]:
    """Every running link relay (usbhostfs_pc, any tool's; the WiFi relay build too), USB ones first, then by pid."""
    try:
        pids = sorted((p for p in proc.iterdir() if p.name.isdigit()), key=lambda p: int(p.name))
    except OSError:
        return []
    out: list[Relay] = []
    for p in pids:
        try:
            argv = (p / "cmdline").read_bytes().split(b"\0")
            if not argv or Path(argv[0].decode(errors="replace")).name not in RELAY_NAMES:
                continue
            argv = [a.decode(errors="replace") for a in argv if a]
            cwd = os.readlink(p / "cwd")
        except OSError:
            continue
        r = relay_from_cmdline(argv, cwd)
        if r.host0.is_dir():
            out.append(r)
    return sorted(out, key=lambda r: r.wifi)   # stable: pid order within USB / WiFi


def find_relay(card_id: Optional[str] = None, proc: Path = Path("/proc")) -> Optional[Relay]:
    """The relay to talk to: with card_id the one whose hello names that card (USB or WiFi), else the first USB
    relay (as before: the window and plain CLI calls never pick a WiFi PSP on their own)."""
    relays = find_relays(proc)
    if card_id:
        # A hello outlives the PSP (e.g. the card moved from the USB relay to the WiFi one, or two relays share a
        # host0:): the relay that heard from the card last wins; ties keep the USB-first order.
        hits = [r for r in relays if r.card_id() == card_id]
        return max(hits, key=lambda r: r.last_seen(), default=None)
    return next((r for r in relays if not r.wifi), None)


def find_host0(proc: Path = Path("/proc")) -> Optional[Path]:
    """host0: folder of the running USB usbhostfs_pc (any tool's), or None."""
    r = find_relay(proc=proc)
    return r.host0 if r else None


def psplink_host_dir() -> Optional[Path]:
    """The psplink-host tools folder (developer setup), if this machine has one."""
    env = os.environ.get("PSPURP_PSPLINK_HOST")
    for c in ([Path(env)] if env else []) + [Path.home() / "psp-easyrpg" / "psplink-host"]:
        if (c / "usbhostfs_pc").is_file():
            return c
    return None


def start_host() -> Optional[Path]:
    """No usbhostfs_pc running while the link is on the bus: start one the way the tools do (devhost.sh, which
    other tools then share), else the bundled relay (core/link_relay.py, stopped at exit), else a usbhostfs_pc
    from PATH serving a cache folder. Returns host0:. Never starts anything on Windows / macOS."""
    tools = psplink_host_dir()
    try:
        if tools is not None and (tools / "devhost.sh").is_file():
            r = subprocess.run([str(tools / "devhost.sh")], capture_output=True, text=True, timeout=20)
            for line in r.stdout.splitlines():
                if line.startswith("HOST0="):
                    return Path(line[6:])
            return None
        from . import link_relay
        root = link_relay.ensure_relay()   # the bundled relay (Linux AppImage); None if another one runs
        if root is not None or link_relay.port_open(link_relay.BASE_PORT):
            return root or find_host0()
        if not link_relay.LINUX:
            return None
        exe = shutil.which("usbhostfs_pc")
        if exe is None:
            return None
        return link_relay.ensure_relay(exe)   # tracked: stopped at app exit / SIGTERM like the bundled one
    except (OSError, subprocess.SubprocessError):
        return None


def parse_status(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for w in (text or "").split():
        k, eq, v = w.partition("=")
        if eq:
            out[k] = v
    return out


def read_status(root: Optional[Path]) -> Optional[dict[str, str]]:
    if root is None:
        return None
    try:
        return parse_status((root / "pspurp-status").read_text(errors="replace"))
    except OSError:
        return None


def send_storage_open(root: Path) -> str:
    """Writes the command (atomically, like the tools); returns the line so it can be taken back later."""
    seq = int(time.time() * 10) % 1_000_000_000
    line = f"{seq} storage open\n"
    tmp = root / ".pspurp-input.app"
    tmp.write_text(line)
    os.replace(tmp, root / "pspurp-input")
    return line


def clear_command(root: Optional[Path], line: str) -> None:
    """Remove our command once it was acted on (a launcher started later must not replay it), unless another
    tool's command replaced it already."""
    if root is None or not line:
        return
    f = root / "pspurp-input"
    try:
        if f.read_text() == line:
            f.unlink()
    except OSError:
        pass


# ---- state machine ----------------------------------------------------------------------------------------

NOT_CONNECTED, CONNECTED, OPENING, STORAGE, EJECTING = "not_connected", "connected", "opening", "storage", "ejecting"

OPEN_TIMEOUT = 25.0      # command sent -> storage on the bus and mounted (the launcher drops it after 20 s)
LEFT_MID_SESSION = ("The PSP left USB storage mode before PSPURP ejected the memory stick. Changes written in the "
                    "last moments may not have reached it: connect again and use Check memory stick, then sync again.")
EJECT_TIMEOUT = 45.0     # eject finished (unmounted, powered off) -> PSPLink back


@dataclass
class Snapshot:
    usb: str = USB_NONE                       # usb_mode()
    status: Optional[dict] = None             # host0:/pspurp-status (developer mode)
    card_mounted: bool = False                # the app has a memory stick open


@dataclass
class LinkMachine:
    """The PSP button's states. Pure: feed it snapshots (update) and the user's actions; it returns what to do
    ("send_open", "clear_cmd", "mount") and keeps a label."""
    clock: Callable[[], float] = time.monotonic
    state: str = NOT_CONNECTED
    message: str = ""                         # the last problem, for a tooltip / dialog
    status: dict = field(default_factory=dict)
    _t0: float = 0.0
    _mount_at: float = 0.0          # last "mount" asked (again every 3 s: the drive can show up late)
    _eject_running: bool = False
    _open_mounted: bool = False     # last poll: the PSP was on the bus as storage with the stick mounted here

    # -- user actions --
    def can_open(self) -> tuple[bool, str]:
        if self.state != CONNECTED:
            return False, ""
        game = self.status.get("game", "")
        if game and game != "launcher":
            return False, "The PSP is in a game. Go back to the PSPURP home screen on the PSP, then try again."
        return True, ""

    def request_open(self) -> list[str]:
        ok, why = self.can_open()
        if not ok:
            if why:
                self.message = why
            return []
        self.state, self._t0, self._mount_at, self.message = OPENING, self.clock(), 0.0, ""
        return ["send_open"]

    def eject_started(self) -> None:
        self.state, self._t0, self._eject_running = EJECTING, self.clock(), True

    def eject_finished(self) -> None:
        """The PC side is done (flush + unmount can take a while): the PSP's way back is timed from here."""
        self._t0, self._eject_running = self.clock(), False

    def eject_failed(self) -> None:
        self._eject_running = False
        if self.state == EJECTING:
            self.state = STORAGE

    # -- polling --
    def update(self, snap: Snapshot) -> list[str]:
        now = self.clock()
        if snap.status is not None and snap.usb == USB_LINK:
            self.status = dict(snap.status)
        acts: list[str] = []
        was_open, self._open_mounted = self._open_mounted, snap.usb == USB_STORAGE and snap.card_mounted
        if was_open and snap.usb != USB_STORAGE and self.state == STORAGE:
            # gone without our eject (the PSP left USB mode: Circle, a bus reset, the cable): what Linux had not
            # written to the stick yet is lost
            self.message = LEFT_MID_SESSION
        if self.state == OPENING:
            if snap.usb == USB_STORAGE:
                if snap.card_mounted:
                    self.state = STORAGE
                    acts.append("clear_cmd")
                elif not self._mount_at or now - self._mount_at >= 3.0:
                    self._mount_at = now
                    acts.append("mount")
                if self.state == OPENING and now - self._t0 > OPEN_TIMEOUT + 20:
                    self.state = STORAGE   # on the bus but not opened: the page offers "Open memory stick"
                    acts.append("clear_cmd")   # acted on: a launcher started later must never see it again
                return acts
            if now - self._t0 > OPEN_TIMEOUT:
                self.message = ("The PSP didn't switch to USB storage. Make sure the PSPURP home screen is showing "
                                "(not a game or a menu) and try again.")
                acts.append("clear_cmd")
                self.state = self._derive(snap)
            return acts
        if self.state == EJECTING:
            if snap.usb == USB_LINK:
                self.state = CONNECTED
            elif snap.usb != USB_LINK and not self._eject_running and now - self._t0 > EJECT_TIMEOUT:
                self.state = self._derive(snap)   # the PSP didn't come back on its link
            return acts
        self.state = self._derive(snap)
        return acts

    @staticmethod
    def _derive(snap: Snapshot) -> str:
        if snap.usb == USB_STORAGE or snap.card_mounted:
            return STORAGE
        if snap.usb == USB_LINK:
            return CONNECTED
        return NOT_CONNECTED

    # -- presentation --
    def label(self) -> str:
        if self.state == CONNECTED:
            b = self.status.get("battery", "")
            return f"Connected · {b}%" if b.isdigit() else "Connected"
        return {NOT_CONNECTED: "Not connected", OPENING: "Opening…", STORAGE: "Storage open",
                EJECTING: "Ejecting…"}[self.state]

    def icon(self) -> str:
        return "psp"   # the PSP in every state; the label says whether its storage is open


# ---- remote input (pspurp-link developer shell: press / play / input, see pspurp-link link/remote.c) ----------
# Readable scripts for agents: items separated by "," ";" or new lines:
#   cross   cross+r   home   cross:300ms (hold)   cross*20 (20 presses)   cross*20@1s (one a second)
#   wait 2s | 2s | 500ms      analog 255 128 [500ms] (0-255, 128 = centre; 0 = keep)
#   hold r | hold none | release
# compile_input() turns them into the link's compact `play` tokens:
#   p<hex>/<hold>/<n>/<period>   w<ms>   a<x>/<y>/<ms>   h<hex>   r

BUTTONS = {"select": 0x1, "start": 0x8, "up": 0x10, "right": 0x20, "down": 0x40, "left": 0x80, "l": 0x100,
           "r": 0x200, "triangle": 0x1000, "circle": 0x2000, "o": 0x2000, "cross": 0x4000, "x": 0x4000,
           "square": 0x8000, "home": 0x10000, "volup": 0x100000, "voldown": 0x200000, "screen": 0x400000,
           "note": 0x800000}
DEFAULT_HOLD_MS = 100
MIN_GAP_MS = 50          # the link keeps every release at least this long (link/remote.c)
PLAY_TOKENS_MAX = 15     # pspsh passes at most 16 argv


def _ms(text: str) -> int:
    t = text.strip().lower()
    if t.endswith("ms"):
        return int(float(t[:-2]))
    if t.endswith("s"):
        return int(float(t[:-1]) * 1000)
    return int(float(t))


def _is_duration(text: str) -> bool:
    try:
        _ms(text)
        return True
    except ValueError:
        return False


def button_mask(text: str) -> int:
    mask = 0
    for name in text.lower().split("+"):
        if name not in BUTTONS:
            raise ValueError(f"unknown button {name!r} (known: {', '.join(sorted(BUTTONS))})")
        mask |= BUTTONS[name]
    return mask


def compile_input(script: str) -> list[str]:
    """A readable input script -> the link's play tokens. ValueError on anything it doesn't understand."""
    import re
    tokens: list[str] = []
    for raw in re.split(r"[,;\n]", script):
        item = raw.strip().lower()
        if not item:
            continue
        words = item.split()
        if words[0] in ("wait", "w") and len(words) == 2:
            tokens.append(f"w{_ms(words[1])}")
        elif len(words) == 1 and _is_duration(item):
            tokens.append(f"w{_ms(item)}")
        elif words[0] in ("analog", "stick") and len(words) in (3, 4):
            x, y = (max(0, min(255, int(v))) for v in words[1:3])
            tokens.append(f"a{x}/{y}/{_ms(words[3]) if len(words) == 4 else 300}")
        elif words[0] == "hold" and len(words) == 2:
            tokens.append("h0" if words[1] == "none" else f"h{button_mask(words[1]):x}")
        elif item == "release":
            tokens.append("r")
        else:
            m = re.fullmatch(r"([a-z+]+)(?::([\d.]+m?s?))?(?:\*(\d+))?(?:@([\d.]+m?s?))?", item.replace(" ", ""))
            if not m:
                raise ValueError(f"can't read {raw.strip()!r}")
            mask = button_mask(m.group(1))
            hold = _ms(m.group(2)) if m.group(2) else DEFAULT_HOLD_MS
            count = int(m.group(3) or 1)
            period = _ms(m.group(4)) if m.group(4) else (hold + 100 if count > 1 else 0)
            tokens.append(f"p{mask:x}/{hold}/{count}/{period}")
    return tokens


def input_duration_ms(tokens: list[str]) -> int:
    """How long the PSP takes to play the tokens (as link/remote.c times them)."""
    total = 0
    for t in tokens:
        if t[0] == "p":
            _, hold, n, period = (t[1:].split("/") + ["100", "1", "0"])[:4]
            hold, n, period = max(34, int(hold)), int(n), int(period)
            total += n * (hold + max(period - hold, MIN_GAP_MS))
        elif t[0] == "w":
            total += int(t[1:])
        elif t[0] == "a":
            total += int(t[1:].split("/")[2]) if t.count("/") == 2 else 0
    return total


def send_input(script: str, wait: bool = True, pspcmd: Optional[Path] = None,
               log: Callable[[str], None] = print) -> bool:
    """Queue a script on the PSP through pspcmd.sh (developer mode, pspurp-link shell); with wait, return when
    the PSP has played it. False when the PSP refused (old link, queue full for 30 s, no link)."""
    tools = psplink_host_dir()
    pspcmd = pspcmd or (tools / "pspcmd.sh" if tools else None)
    if not pspcmd:
        log("no psplink-host tools")
        return False
    tokens = compile_input(script)
    chunks = [tokens[i:i + PLAY_TOKENS_MAX] for i in range(0, len(tokens), PLAY_TOKENS_MAX)]
    start = time.monotonic()
    for chunk in chunks:
        deadline = time.monotonic() + 30
        while True:
            out = subprocess.run([str(pspcmd), "play " + " ".join(chunk)], capture_output=True, text=True,
                                 timeout=60).stdout
            if "input: queued" in out:
                break
            if "queue full" in out and time.monotonic() < deadline:
                time.sleep(1)
                continue
            log("PSP refused: " + " ".join(l for l in out.splitlines() if not l.startswith("HOST0=")).strip())
            return False
    if wait:
        time.sleep(max(0.0, input_duration_ms(tokens) / 1000 - (time.monotonic() - start)))
        for _ in range(40):
            out = subprocess.run([str(pspcmd), "input"], capture_output=True, text=True, timeout=60).stdout
            if "input: idle" in out or "input:" not in out:
                break
            time.sleep(0.25)
    return True


if __name__ == "__main__":   # psplink-host/pspress.sh: python3 -I psp_link.py input [--nowait] <script>
    import sys
    a = sys.argv[1:]
    if a[:1] == ["compile"]:
        print(" ".join(compile_input(" ".join(a[1:]))))
        sys.exit(0)
    if a[:1] == ["duration"]:
        print(input_duration_ms(compile_input(" ".join(a[1:]))))
        sys.exit(0)
    if a[:1] == ["input"]:
        nowait = "--nowait" in a
        try:
            ok = send_input(" ".join(x for x in a[1:] if x != "--nowait"), wait=not nowait)
        except ValueError as e:
            print(e, file=sys.stderr)
            sys.exit(2)
        sys.exit(0 if ok else 1)
    print("usage: psp_link.py input [--nowait] <script> | compile <script> | duration <script>", file=sys.stderr)
    sys.exit(2)
