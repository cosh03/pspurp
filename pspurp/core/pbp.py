"""PSP EBOOT.PBP and PARAM.SFO read/write in pure Python (replaces pspsdk mksfoex/pack-pbp/unpack-pbp)."""
from __future__ import annotations

import hashlib
import os
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Union

PBP_MAGIC = b"\x00PBP"
SFO_MAGIC = b"\x00PSF"
PBP_SECTIONS = ("PARAM.SFO", "ICON0.PNG", "ICON1.PMF", "PIC0.PNG", "PIC1.PNG", "SND0.AT3", "DATA.PSP", "DATA.PSAR")

FMT_UTF8_S = 0x0004
FMT_UTF8 = 0x0204
FMT_INT32 = 0x0404

# max lengths used by mksfoex / official SFOs
_MAX_LEN = {"TITLE": 128, "DISC_ID": 16, "CATEGORY": 4, "DISC_VERSION": 8, "PSP_SYSTEM_VER": 8, "APP_VER": 8}

SfoValue = Union[str, int]


@dataclass
class Sfo:
    values: dict[str, SfoValue] = field(default_factory=dict)

    @classmethod
    def parse(cls, data: bytes) -> "Sfo":
        if data[:4] != SFO_MAGIC:
            raise ValueError("not a PARAM.SFO")
        _, kstart, dstart, n = struct.unpack("<IIII", data[4:20])
        vals: dict[str, SfoValue] = {}
        for i in range(n):
            ko, fmt, ln, _mx, do = struct.unpack("<HHIII", data[20 + 16 * i:36 + 16 * i])
            kend = data.index(b"\x00", kstart + ko)
            key = data[kstart + ko:kend].decode("utf-8")
            raw = data[dstart + do:dstart + do + ln]
            if fmt == FMT_INT32:
                vals[key] = struct.unpack("<I", raw[:4])[0]
            else:
                vals[key] = raw.split(b"\x00", 1)[0].decode("utf-8", "replace")
        return cls(vals)

    def build(self) -> bytes:
        keys = sorted(self.values)
        ktab = b""
        koffs = []
        for k in keys:
            koffs.append(len(ktab))
            ktab += k.encode("utf-8") + b"\x00"
        ktab += b"\x00" * (-len(ktab) % 4)
        entries = b""
        dtab = b""
        for k, ko in zip(keys, koffs):
            v = self.values[k]
            if isinstance(v, int):
                raw, fmt, ln, mx = struct.pack("<I", v), FMT_INT32, 4, 4
            else:
                b = str(v).encode("utf-8")
                mx_allowed = _MAX_LEN.get(k, 512)
                b = b[:mx_allowed - 1]
                while True:  # don't cut a UTF-8 sequence in half
                    try:
                        b.decode("utf-8")
                        break
                    except UnicodeDecodeError:
                        b = b[:-1]
                ln = len(b) + 1
                mx = (ln + 3) & ~3
                raw, fmt = b + b"\x00" * (mx - len(b)), FMT_UTF8
            entries += struct.pack("<HHIII", ko, fmt, ln, mx, len(dtab))
            dtab += raw
        kstart = 20 + len(entries)
        dstart = kstart + len(ktab)
        return SFO_MAGIC + struct.pack("<IIII", 0x101, kstart, dstart, len(keys)) + entries + ktab + dtab


def make_sfo(title: str, disc_id: str, app_ver: str = "01.00", memsize: bool = True) -> Sfo:
    """PARAM.SFO for a homebrew game, same fields as `mksfoex -d MEMSIZE=1 -s APP_VER=..`."""
    v: dict[str, SfoValue] = {
        "APP_VER": app_ver,
        "BOOTABLE": 1,
        "CATEGORY": "MG",
        "DISC_ID": disc_id,
        "DISC_VERSION": "1.00",
        "PARENTAL_LEVEL": 1,
        "PSP_SYSTEM_VER": "1.00",
        "REGION": 0x8000,
        "TITLE": title,
    }
    if memsize:
        v["MEMSIZE"] = 1
    return Sfo(v)


@dataclass
class Pbp:
    sections: dict[str, bytes] = field(default_factory=lambda: {n: b"" for n in PBP_SECTIONS})

    @classmethod
    def parse(cls, data: bytes) -> "Pbp":
        if data[:4] != PBP_MAGIC:
            raise ValueError("not an EBOOT.PBP")
        offs = list(struct.unpack("<8I", data[8:40])) + [len(data)]
        return cls({n: data[offs[i]:offs[i + 1]] for i, n in enumerate(PBP_SECTIONS)})

    @classmethod
    def read(cls, path: Path) -> "Pbp":
        return cls.parse(Path(path).read_bytes())

    @classmethod
    def read_head(cls, path: Path, upto: str = "PIC1.PNG") -> "Pbp":
        """Only the sections up to and including ``upto`` (PARAM.SFO, icons, PIC1): the header says where they end,
        so the engine (DATA.PSP / DATA.PSAR, megabytes) is never read. Later sections come back empty."""
        last = PBP_SECTIONS.index(upto)
        with open(path, "rb") as f:
            head = f.read(40)
            if head[:4] != PBP_MAGIC or len(head) < 40:
                raise ValueError("not an EBOOT.PBP")
            offs = list(struct.unpack("<8I", head[8:40]))
            end = offs[last + 1]
            if any(b < a for a, b in zip(offs, offs[1:last + 2])) or offs[0] < 40:
                raise ValueError("broken EBOOT.PBP header")
            data = head + f.read(end - 40)
        return cls({n: data[offs[i]:offs[i + 1]] for i, n in enumerate(PBP_SECTIONS[:last + 1])})

    @property
    def sfo(self) -> Sfo:
        return Sfo.parse(self.sections["PARAM.SFO"])

    def build(self) -> bytes:
        out = bytearray(PBP_MAGIC + struct.pack("<I", 0x10000) + b"\x00" * 32)
        offs = []
        for n in PBP_SECTIONS:
            offs.append(len(out))
            out += self.sections.get(n, b"")
        out[8:40] = struct.pack("<8I", *offs)
        return bytes(out)


def intact(eboot: Path) -> bool:
    """The file is a PBP with a program in it and holds all its sections (not a cut or wrong download)."""
    try:
        with open(eboot, "rb") as f:
            head = f.read(40)
            size = os.fstat(f.fileno()).st_size
    except OSError:
        return False
    if len(head) < 40 or head[:4] != PBP_MAGIC:
        return False
    offs = struct.unpack("<8I", head[8:40])
    return offs[0] >= 40 and all(a <= b for a, b in zip(offs, offs[1:])) and offs[6] < offs[7] <= size


_ENGINE_VER_CACHE: dict[tuple, str] = {}


def engine_version(eboot: Path) -> str:
    """Stable id of an engine build: hash of its DATA.PSP (branding doesn't change it). Once per planning pass
    per path (the resolve + stat below cost ~1 ms; a plan asks for every game)."""
    from . import plancache
    return plancache.memo(("engine_version", str(eboot)), lambda: _engine_version(eboot))


def _engine_version(eboot: Path) -> str:
    st = Path(eboot).stat()
    key = (str(Path(eboot).resolve()), st.st_size, st.st_mtime_ns)
    if key in _ENGINE_VER_CACHE:
        return _ENGINE_VER_CACHE[key]
    p = Pbp.read(eboot)
    v = hashlib.sha256(p.sections["DATA.PSP"] + p.sections["DATA.PSAR"]).hexdigest()[:12]
    _ENGINE_VER_CACHE[key] = v
    return v



DISC_PREFIX = "PSPU"


def disc_id_for(game_id: str) -> str:
    """Unique 9-character DISC_ID per game, e.g. PSPU12345."""
    n = int(hashlib.sha256(game_id.encode()).hexdigest(), 16) % 100000
    return f"{DISC_PREFIX}{n:05d}"


def brand_eboot(engine: Path, title: str, disc_id: str, icon0_png: Optional[bytes], pic1_png: Optional[bytes],
                app_ver: str = "01.00", keep_flags: bool = False, memsize: Optional[bool] = None) -> bytes:
    """New EBOOT: engine's DATA.PSP/DATA.PSAR, our PARAM.SFO, ICON0 and PIC1. No ICON1/PIC0/SND0.

    Default (RPG Maker engine): a fresh SFO like ``mksfoex -d MEMSIZE=1``. With ``keep_flags`` the engine's own
    SFO is kept (its MEMSIZE and other flags) and only TITLE / DISC_ID / APP_VER change; ``memsize`` then forces
    the flag on (True) or strips it (False, e.g. the LÖVE engine must not ask for PSP-2000 memory)."""
    src = Pbp.read(engine)
    out = Pbp()
    if keep_flags:
        try:
            sfo = src.sfo
        except (ValueError, IndexError, struct.error):
            sfo = make_sfo(title, disc_id, app_ver, memsize=False)
        sfo.values["TITLE"] = title
        sfo.values["DISC_ID"] = disc_id
        sfo.values["APP_VER"] = app_ver
        if memsize is True:
            sfo.values["MEMSIZE"] = 1
        elif memsize is False:
            sfo.values.pop("MEMSIZE", None)
    else:
        sfo = make_sfo(title, disc_id, app_ver, memsize=memsize is not False)
    out.sections["PARAM.SFO"] = sfo.build()
    out.sections["ICON0.PNG"] = icon0_png or b""
    out.sections["PIC1.PNG"] = pic1_png or b""
    out.sections["DATA.PSP"] = src.sections["DATA.PSP"]
    out.sections["DATA.PSAR"] = src.sections["DATA.PSAR"]
    return out.build()
