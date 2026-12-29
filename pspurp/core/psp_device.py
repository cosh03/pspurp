"""Which PSP is this? Model catalogue, the device report the PSPURP launcher writes (device.json), the model
remembered per memory stick, how the stick is connected (PSP over USB or a card reader), and what the model
means for memory ("will it fit").

The launcher writes ``PSP/GAME/PSPURP/device.json`` on every start (format: pspurp-launcher DESIGN.md
section 5). Over USB the PC only ever sees the memory stick, so that file is the only way to learn the
firmware and custom firmware; without it the user picks the model by hand (remembered in the stick's
``PSP/PSPURP.JSON``)."""
from __future__ import annotations
from .dates import mon

import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from . import card as cardmod
from .atomic import atomic_write_json

# ---- models ---------------------------------------------------------------------------------------------

FIRMWARE_HINT = "On the PSP: Settings › System Settings › System Information shows the System Software version."
LATEST_FIRMWARE = (6, 61)


@dataclass(frozen=True)
class PspModel:
    key: str                 # "1000" / "2000" / "3000" / "street" / "go"
    name: str
    short: str
    codes: tuple             # kuKernelGetModel generation codes (0 = 01g …)
    ram_mb: int
    find_label: str          # where the model number is
    tell_apart: str          # how it looks


MODELS: tuple[PspModel, ...] = (
    PspModel("1000", "PSP-1000", "1000 “Fat”", (0,), 32,
             "Take the battery out: the label inside says PSP-1000, 1001, 1002, 1003 or 1004.",
             "The thickest PSP, with an infrared window on the top edge and the memory stick slot on the left."),
    PspModel("2000", "PSP-2000", "2000 “Slim”", (1,), 64,
             "Take the battery out: the label inside says PSP-2000 to PSP-2008.",
             "Thinner and lighter than the 1000, no infrared window, video-out port on the bottom edge."),
    PspModel("3000", "PSP-3000", "3000 “Brite”", (2, 3, 6, 8), 64,
             "Take the battery out: the label inside says PSP-3000 to PSP-3008.",
             "Looks like the 2000 but has a small microphone hole left of the PSP logo and a brighter screen."),
    PspModel("street", "PSP Street (E1000)", "Street E1000", (10,), 64,
             "There is usually no model number you can easily read. Tell it by its look instead.",
             "Matte plastic, no Wi-Fi switch, one speaker (mono), no brightness button and no microphone. "
             "Sold in Europe from 2011."),
    PspModel("go", "PSP Go (N1000)", "Go N1000", (4,), 64,
             "The battery can't be taken out; the label is reported to be on the part the screen slides over.",
             "The screen slides up to show the buttons. No UMD drive; games live in its 16 GB internal storage "
             "or on a Memory Stick Micro (M2)."),
)
BY_KEY = {m.key: m for m in MODELS}


def model_by_key(key: str) -> Optional[PspModel]:
    return BY_KEY.get(key or "")


def model_by_code(code: Optional[int]) -> Optional[PspModel]:
    if code is None or code < 0:
        return None
    for m in MODELS:
        if code in m.codes:
            return m
    return None


def parse_firmware(text: str) -> Optional[tuple[int, int]]:
    """"6.61" / "6.61 PRO-C" / "6.60" → (6, 61)."""
    m = re.search(r"(\d)\.(\d\d)", text or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def firmware_ok_for_cfw(fw: Optional[tuple[int, int]]) -> bool:
    """Today's installers (ARK-5 FasterARK, CustomIPL, Infinity) need 6.60 or 6.61."""
    return fw is not None and fw in ((6, 60), (6, 61))


# ---- device.json ----------------------------------------------------------------------------------------

@dataclass
class DeviceReport:
    model_code: Optional[int] = None
    model_name: str = ""
    ram_mb: int = 0
    firmware: str = ""
    cfw_name: str = ""
    cfw_family: str = "unknown"    # ark / pro / me / other / none / unknown
    permanent: Optional[bool] = None
    how: str = ""
    infinity: str = ""
    ark_loader: str = ""
    battery_percent: Optional[int] = None
    ac_power: Optional[bool] = None
    user_free_kb: int = 0
    time: str = ""
    unix_time: int = 0
    emulator: bool = False
    writer: str = ""
    path: Optional[Path] = None
    raw: dict = field(default_factory=dict)

    @property
    def model(self) -> Optional[PspModel]:
        return model_by_code(self.model_code)

    @property
    def modded(self) -> bool:
        return self.cfw_family in ("ark", "pro", "me", "other")

    @property
    def firmware_tuple(self) -> Optional[tuple[int, int]]:
        return parse_firmware(self.firmware)

    def when_text(self, now: Optional[float] = None) -> str:
        if not self.unix_time:
            return self.time.replace("T", " ") if self.time else ""
        age = (now or time.time()) - self.unix_time
        if -300 < age < 120:
            return "just now"
        if 0 <= age < 3600:
            return f"{int(age // 60)} min ago"
        if 0 <= age < 86400:
            return f"{int(age // 3600)} h ago"
        lt = time.localtime(self.unix_time)
        return f"{lt.tm_mday:02d} {mon(lt)} {lt.tm_year}"


def parse_device_json(text: str) -> Optional[DeviceReport]:
    """Lenient parser: anything missing stays unknown. None for text that isn't a report at all."""
    try:
        d = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(d, dict) or not isinstance(d.get("version"), int):
        return None

    def sub(key: str) -> dict:
        v = d.get(key)
        return v if isinstance(v, dict) else {}

    def tri(v) -> Optional[bool]:
        return v if isinstance(v, bool) else None

    def num(v, default=None):
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else default

    model, fw, cfw, mem, bat = sub("model"), sub("firmware"), sub("cfw"), sub("memory"), sub("battery")
    code = num(model.get("code"))
    code = int(code) if code is not None and code >= 0 else None
    rep = DeviceReport(
        model_code=code,
        model_name=str(model.get("name") or ""),
        ram_mb=int(num(model.get("ram_mb"), 0) or 0),
        firmware=str(fw.get("version") or ""),
        cfw_name=str(cfw.get("name") or ""),
        cfw_family=str(cfw.get("family") or "unknown"),
        permanent=tri(cfw.get("permanent")),
        how=str(cfw.get("how") or ""),
        infinity=str(cfw.get("infinity") or ""),
        ark_loader=str(cfw.get("ark_loader") or ""),
        battery_percent=(int(num(bat.get("percent"))) if num(bat.get("percent")) is not None
                         and 0 <= num(bat.get("percent")) <= 100 else None),
        ac_power=tri(bat.get("ac_power")),
        user_free_kb=int(num(mem.get("user_free_kb"), 0) or 0),
        time=str(d.get("time") or ""),
        unix_time=int(num(d.get("unix_time"), 0) or 0),
        emulator=bool(d.get("emulator") is True),
        writer=str(d.get("writer") or ""),
        raw=d,
    )
    m = rep.model
    if m is not None:
        rep.model_name = rep.model_name if rep.model_name and rep.model_name != "Unknown" else m.name
        rep.ram_mb = rep.ram_mb or m.ram_mb
    if rep.model_name == "Unknown":
        rep.model_name = ""
    return rep


def device_json_path(card_root: Path) -> Optional[Path]:
    """device.json in PSPURP's folder (PSP/GAME/PSPURP or a category's, case-insensitive), or PSP/PSPURP/device.json."""
    from . import pspurp
    root = Path(card_root)
    for base in (pspurp.card_dir(root), (cardmod.find_psp_dir(root) or root / "PSP") / "PSPURP"):
        d = cardmod._ci(base.parent, base.name) if base.parent.is_dir() else None
        if d is None:
            continue
        for c in ("device.json", "DEVICE.JSON"):
            if (d / c).is_file():
                return d / c
    return None


def read_device_report(card_root: Path) -> Optional[DeviceReport]:
    p = device_json_path(card_root)
    if p is None:
        return None
    try:
        rep = parse_device_json(p.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    if rep is not None:
        rep.path = p
    return rep


# ---- the model picked by hand, per memory stick (PSP/PSPURP.JSON) -------------------------------------

PREFS_FILE = "PSPURP.JSON"


def _prefs(card_root: Path, to_write: bool = False) -> tuple[Optional[Path], dict]:
    """(PSP/PSPURP.JSON, what is in it). ``to_write``: it is saved again, so one that is there but can't be read raises
    (CardError) instead of losing the owner's other choices."""
    from . import there
    from .errors import CardError
    psp = cardmod.find_psp_dir(Path(card_root))
    if psp is None:
        return None, {}
    p = psp / PREFS_FILE
    try:
        data = json.loads((there.read_bytes(p) or b"{}").decode("utf-8"))
    except OSError as e:
        if to_write:
            raise CardError(f"{PREFS_FILE} on the memory stick couldn't be read ({e.strerror or e}), so it wasn't "
                            "changed. Try again.") from e
        data = {}
    except ValueError:
        data = {}
    return p, data if isinstance(data, dict) else {}


def read_card_model(card_root: Path) -> tuple[Optional[PspModel], str]:
    """(model picked for this stick, firmware typed for it)."""
    _, data = _prefs(card_root)
    psp = data.get("psp") if isinstance(data.get("psp"), dict) else {}
    return model_by_key(str(psp.get("model") or "")), str(psp.get("firmware") or "")


def write_card_model(card_root: Path, model: Optional[PspModel], firmware: str = "") -> None:
    from .errors import CardError
    p, data = _prefs(card_root, to_write=True)
    if p is None:
        raise CardError("This memory stick has no PSP folder.")
    data["psp"] = {"model": model.key if model else "", "firmware": firmware.strip()}
    try:
        atomic_write_json(p, data)
    except OSError as e:
        raise CardError("The memory stick is write-protected or full, so the PSP model couldn't be saved.") from e


@dataclass
class PspInfo:
    """What we know about the PSP this stick belongs to: from its report, else from the user's pick."""
    model: Optional[PspModel]
    firmware: str
    report: Optional[DeviceReport]
    picked: bool          # model chosen by hand (no report, or the report couldn't tell)

    @property
    def ram_mb(self) -> int:
        if self.report is not None and self.report.ram_mb:
            return self.report.ram_mb
        return self.model.ram_mb if self.model else 0


def psp_info(card_root: Path) -> PspInfo:
    rep = read_device_report(card_root)
    picked, fw = read_card_model(card_root)
    if rep is not None and rep.model is not None:
        return PspInfo(rep.model, rep.firmware or fw, rep, False)
    return PspInfo(picked, (rep.firmware if rep and rep.firmware else fw), rep, True)


# ---- memory: what the model means for "will it run" -------------------------------------------------------

# User memory a homebrew EBOOT gets: 24 MB everywhere; 52 MB on 64 MB models only when its PARAM.SFO asks for
# it (MEMSIZE=1). Image budgets leave room for the player itself (Lua, wrapper, sound): rough, on purpose
# conservative, measured against games that ran on the owner's PSP-1000.
USER_RAM_MB = 24
USER_RAM_LARGE_MB = 52
LOVE_PLAYER_OVERHEAD_MB = 14


def user_ram_mb(model_ram_mb: int, eboot_memsize: bool) -> int:
    return USER_RAM_LARGE_MB if model_ram_mb >= 64 and eboot_memsize else USER_RAM_MB


def love_image_budget_mb(model_ram_mb: int, eboot_memsize: bool) -> float:
    return float(user_ram_mb(model_ram_mb, eboot_memsize) - LOVE_PLAYER_OVERHEAD_MB)


IMAGE_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".tga", ".gif"}


def decoded_image_bytes(game_dir: Path, limit: int = 4000) -> int:
    """Sum of width x height x 4 over the game's pictures (headers only, no decoding)."""
    try:
        from PIL import Image
    except ImportError:   # pragma: no cover
        return 0
    total, n = 0, 0
    for p in Path(game_dir).rglob("*"):
        if p.suffix.lower() not in IMAGE_EXT or not p.is_file():
            continue
        n += 1
        if n > limit:
            break
        try:
            with Image.open(p) as im:
                w, h = im.size
            total += w * h * 4
        except Exception:  # noqa: BLE001 - not a picture after all
            continue
    return total


@dataclass
class MemoryVerdict:
    level: str       # "ok" / "tight" / "too_big"
    need_mb: float
    budget_mb: float
    text: str


GODOT_MIN_RAM_MB = 64     # the Godot player's heap (~40 MB) needs a 64 MB model (PSP-2000 and later)


def godot_memory_verdict(model: Optional[PspModel]) -> Optional[MemoryVerdict]:
    """Godot games run on 64 MB models only: "too_big" on a PSP-1000, None when the model is unknown."""
    if model is None or not model.ram_mb:
        return None
    if model.ram_mb >= GODOT_MIN_RAM_MB:
        return MemoryVerdict("ok", 40.0, float(model.ram_mb), "")
    return MemoryVerdict("too_big", 40.0, float(model.ram_mb),
                         f"Godot games need a PSP-2000 or later (64 MB of memory); this {model.name} has "
                         f"{model.ram_mb} MB, so it won't start there.")


# Room for a GameMaker game, calculated: the memory a program gets (50 MB on a Slim, 24 MB on a PSP-1000) less 4.5 MB for the
# player itself and what it leaves to the system, less 1.1 MB more since PSPURP's HOME menu has to fit beside it. Seen on a Slim so far: a game with 35 MB in
# use and a free block of 6 MB. Nothing was tried on a real PSP-1000.
GAMEMAKER_ROOM_MB = {32: 18.0, 64: 44.0}


def gamemaker_memory_verdict(need: Optional[tuple[float, float]], model: Optional[PspModel]) -> Optional[MemoryVerdict]:
    """Will a GameMaker game (gamemaker_convert.memory_need_mb) fit this PSP? None when either is unknown."""
    room = GAMEMAKER_ROOM_MB.get(model.ram_mb) if model is not None else None
    if need is None or room is None:
        return None
    least, most = need
    has = f"the {model.name} has about {room:.0f} MB for it"
    if least > room:
        return MemoryVerdict("too_big", least, room, f"It needs at least {least:.0f} MB of memory; {has}: it will probably not start.")
    text = f"It can need up to {most:.0f} MB of memory; {has}"
    return MemoryVerdict("tight", most, room, text + ": it may run out of memory.") if most > room else \
        MemoryVerdict("ok", most, room, text + ".")


def love_memory_verdict(image_bytes: int, model: Optional[PspModel], eboot_memsize: bool = False) -> Optional[MemoryVerdict]:
    """Will a LÖVE game's pictures fit in this PSP's memory? None when the model is unknown."""
    if model is None:
        return None
    budget = love_image_budget_mb(model.ram_mb, eboot_memsize)
    need = image_bytes / (1024 * 1024)
    extra = ""
    if model.ram_mb >= 64 and not eboot_memsize:
        extra = " (the LÖVE player uses the standard 24 MB, even on 64 MB models)"
    if need <= budget * 0.7:
        return MemoryVerdict("ok", need, budget, f"Its pictures need about {need:.0f} MB; the {model.name} has room "
                                                 f"for about {budget:.0f} MB{extra}.")
    if need <= budget:
        return MemoryVerdict("tight", need, budget, f"Its pictures need about {need:.0f} MB of the {budget:.0f} MB the "
                                                    f"{model.name} has for them{extra}: it may run out of memory.")
    return MemoryVerdict("too_big", need, budget, f"Its pictures need about {need:.0f} MB but the {model.name} has room "
                                                  f"for about {budget:.0f} MB{extra}: it will probably run out of memory.")


# ---- how the stick is connected ----------------------------------------------------------------------------

SONY_VID = "054c"
# linux-usb.org usb.ids: 01c8 "PSP Type A", 01c9 "PSP Type B", 02d2 "PSP Slim". Which model uses which is
# not documented by Sony; the PSP Go's id is unconfirmed, so any Sony device whose model says PSP counts too.
PSP_PIDS = {"01c8": "PSP Type A", "01c9": "PSP Type B", "02d2": "PSP Slim"}

USB, READER, UNKNOWN = "usb", "reader", "unknown"


@dataclass
class Connection:
    kind: str = UNKNOWN          # usb (the PSP itself in USB mode) / reader (memory stick in a card reader) / unknown
    product: str = ""            # "PSP Type A"
    detail: str = ""             # e.g. "Sony PSP (054c:01c8)"
    lun: Optional[int] = None    # SCSI LUN: a PSP Go shows two drives (internal storage and the M2 card)

    @property
    def title(self) -> str:
        return {USB: "PSP connected (USB)", READER: "Memory stick (card reader)"}.get(self.kind, "Memory stick")

    @property
    def guide_now(self) -> str:
        """How the user gets from 'files copied' to 'run it on the PSP'."""
        if self.kind == USB:
            return ("Leave USB mode on the PSP (press Circle or pull the cable), then use the PSP's menu now: "
                    "Game › Memory Stick.")
        return ("Eject the memory stick, put it back in the PSP and turn the PSP on, then open "
                "Game › Memory Stick.")


def parse_udev_properties(text: str) -> dict:
    out = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("E: "):
            line = line[3:]
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _is_psp(vendor_id: str, model_id: str, vendor: str, model: str) -> bool:
    vid, pid = (vendor_id or "").lower(), (model_id or "").lower()
    if vid == SONY_VID and pid in PSP_PIDS:
        return True
    v, m = (vendor or "").lower(), (model or "").replace("_", " ").lower()
    return ("sony" in v or vid == SONY_VID) and re.search(r"\bpsp\b", m) is not None


def classify_linux(props: dict, lsblk: Optional[dict] = None) -> Connection:
    """From udev properties (``udevadm info --query=property``) of the stick's block device; ``lsblk`` (one
    node of ``lsblk -J -o PATH,VENDOR,MODEL,TRAN``) is the fallback when udev says nothing."""
    lsblk = lsblk or {}
    vid = props.get("ID_USB_VENDOR_ID") or props.get("ID_VENDOR_ID") or ""
    pid = props.get("ID_USB_MODEL_ID") or props.get("ID_MODEL_ID") or ""
    vendor = props.get("ID_USB_VENDOR") or props.get("ID_VENDOR") or lsblk.get("vendor") or ""
    model = props.get("ID_USB_MODEL") or props.get("ID_MODEL") or lsblk.get("model") or ""
    bus = props.get("ID_BUS") or lsblk.get("tran") or ""
    lun = None
    m = re.search(r"scsi-\d+:\d+:\d+:(\d+)$", props.get("ID_PATH", ""))
    if m:
        lun = int(m.group(1))
    if _is_psp(vid, pid, vendor, model):
        product = PSP_PIDS.get(pid.lower(), "PSP")
        return Connection(USB, product, f"Sony {product} ({SONY_VID}:{pid.lower() or '?'})", lun)
    if bus or vendor or props.get("ID_DRIVE_FLASH_MS") or props.get("ID_DRIVE_FLASH_SD"):
        what = " ".join(x for x in (vendor.strip(), model.replace("_", " ").strip()) if x)
        return Connection(READER, "", what or "card reader", lun)
    return Connection()


def parse_windows_report(text: str) -> tuple[list[str], dict[str, tuple[str, str]]]:
    """Output of :data:`WIN_PS` → (USB device ids of Sony devices, {"E:": (disk PNP id, disk model)})."""
    usb: list[str] = []
    disks: dict[str, tuple[str, str]] = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("USB:"):
            usb += [x for x in line[4:].split(";") if x.strip()]
        elif line.startswith("DISK:"):
            parts = line[5:].split("|")
            if len(parts) >= 3 and parts[0]:
                disks[parts[0].upper().rstrip("\\")] = (parts[1], parts[2])
    return usb, disks


def classify_windows(drive: str, usb_ids: list[str], disks: dict[str, tuple[str, str]]) -> Connection:
    key = drive.upper().rstrip("\\/")[:2]
    pnp, model = disks.get(key, ("", ""))
    up = pnp.upper()
    pid = ""
    for u in usb_ids:
        m = re.search(r"VID_054C&PID_([0-9A-F]{4})", u.upper())
        if m and m.group(1).lower() in PSP_PIDS:
            pid = m.group(1).lower()
    ven = re.search(r"VEN_([^&]*)", up)
    prod = re.search(r"PROD_([^&]*)", up)
    if (ven and "SONY" in ven.group(1) and prod and re.search(r"(^|_)PSP", prod.group(1))) or \
            (pid and "SONY" in up):
        product = PSP_PIDS.get(pid, "PSP")
        return Connection(USB, product, f"Sony {product}" + (f" (054c:{pid})" if pid else ""))
    if up.startswith("USBSTOR") or up.startswith("SCSI") or "SD" in up or model:
        return Connection(READER, "", model or "card reader")
    return Connection()


WIN_PS = (
    "$ErrorActionPreference='SilentlyContinue';"
    "$u=Get-CimInstance Win32_PnPEntity -Filter \"DeviceID LIKE 'USB\\\\VID_054C%'\" | ForEach-Object { $_.DeviceID };"
    "'USB:' + ($u -join ';');"
    "Get-CimInstance Win32_DiskDrive | ForEach-Object { $d=$_; "
    "Get-CimAssociatedInstance -InputObject $d -ResultClassName Win32_DiskPartition | ForEach-Object { "
    "Get-CimAssociatedInstance -InputObject $_ -ResultClassName Win32_LogicalDisk | ForEach-Object { "
    "'DISK:' + $_.DeviceID + '|' + $d.PNPDeviceID + '|' + $d.Model } } }"
)

_CACHE: dict[str, tuple[float, Connection]] = {}
_CACHE_S = 20.0


def _run(cmd: list[str], timeout: float = 10) -> str:
    kw = {}
    if sys.platform == "win32":
        kw["creationflags"] = 0x08000000   # CREATE_NO_WINDOW
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
    return r.stdout if r.returncode == 0 else ""


def detect_connection(card_root: Path) -> Connection:
    """PSP over USB, a card reader, or unknown (a folder, a network drive, missing tools). Cached for a while:
    it runs system tools, and the poll calls it every few seconds."""
    key = str(card_root)
    hit = _CACHE.get(key)
    if hit and time.monotonic() - hit[0] < _CACHE_S:
        return hit[1]
    conn = Connection()
    try:
        if sys.platform == "win32":
            usb, disks = parse_windows_report(_run(["powershell", "-NoProfile", "-NonInteractive", "-Command", WIN_PS], 15))
            conn = classify_windows(str(card_root), usb, disks)
        elif sys.platform.startswith("linux"):
            dev = cardmod._device_of(Path(card_root))
            if dev:
                props = parse_udev_properties(_run(["udevadm", "info", "--query=property", "--name", dev]))
                node = {}
                try:
                    tree = json.loads(_run(["lsblk", "-J", "-s", "-o", "PATH,VENDOR,MODEL,TRAN", dev]) or "{}")
                    node = _first_with_vendor(tree.get("blockdevices") or [])
                except ValueError:
                    pass
                conn = classify_linux(props, node)
    except Exception:  # noqa: BLE001 - detection is a nicety: never break the page over it
        conn = Connection()
    _CACHE[key] = (time.monotonic(), conn)
    return conn


def _first_with_vendor(nodes: Iterable[dict]) -> dict:
    """``lsblk -s`` lists the partition with its parent disk as a child: the disk has vendor/model/tran."""
    for n in nodes:
        if (n.get("vendor") or n.get("model") or n.get("tran")):
            return {k: (n.get(k) or "").strip() for k in ("vendor", "model", "tran")}
        found = _first_with_vendor(n.get("children") or [])
        if found:
            return found
    return {}


def eboot_memsize(eboot: Path) -> bool:
    """True when the EBOOT's PARAM.SFO asks for the extra memory of 64 MB models (MEMSIZE=1)."""
    try:
        from .pbp import Pbp
        return int(Pbp.read(eboot).sfo.values.get("MEMSIZE") or 0) == 1
    except Exception:  # noqa: BLE001
        return False


_IMG_CACHE: dict[tuple, int] = {}


def library_memory_warnings(library, model: Optional[PspModel]) -> list[tuple[str, MemoryVerdict]]:
    """(title, verdict) for library games that may not fit this model's memory (LÖVE: picture memory; Godot: 64 MB
    models only; GameMaker: the size of its game file and pictures)."""
    if model is None:
        return []
    out = []
    memsize = None
    for rec in library.games():
        if getattr(rec, "system", "") == "godot":
            v = godot_memory_verdict(model)
            if v is not None and v.level != "ok":
                out.append((rec.title, v))
            continue
        if getattr(rec, "system", "") == "gamemaker":
            from .gamemaker_convert import memory_need_mb
            v = gamemaker_memory_verdict(memory_need_mb(library.game_dir(rec.id)), model)
            if v is not None and v.level != "ok":
                out.append((rec.title, v))
            continue
        if getattr(rec, "system", "") != "love":
            continue
        if memsize is None:
            try:
                memsize = eboot_memsize(rec.sys.engine_eboot())
            except Exception:  # noqa: BLE001
                memsize = False
        gdir = library.game_dir(rec.id)
        key = (str(gdir), getattr(rec, "content_hash", ""), getattr(rec, "size_bytes", 0))
        if key not in _IMG_CACHE:
            _IMG_CACHE[key] = decoded_image_bytes(gdir)
        v = love_memory_verdict(_IMG_CACHE[key], model, bool(memsize))
        if v is not None and v.level != "ok":
            out.append((rec.title, v))
    return out
