"""Modding wizard core: which custom firmware (CFW) path fits this PSP, pinned official downloads, copying the
installers to the memory stick, and the wizard's step machine. No Qt here; the dialog is ui/modding_dialog.py.

Research and sources: docs/MODDING.md. Rules this module keeps:
- downloads only from the projects' own GitHub releases, pinned to a tag and checked against a SHA-256;
- nothing is ever run on the PC: files are only copied to the memory stick;
- nothing writes to the PSP's system area from here: the installers run on the PSP and ask there first;
- Sony's firmware is never bundled or downloaded: the wizard links to Sony's page."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, Optional

from . import card as cardmod
from . import paths
from .errors import PSPURPError
from .jobs import CancelToken, ProgressFn, Reporter, check
from .psp_device import (Connection, DeviceReport, PspModel, firmware_ok_for_cfw, model_by_key, parse_firmware)
from .report import human_size
from .version import APP_NAME, APP_VERSION, USER_AGENT


class ModdingError(PSPURPError):
    pass


# ---- pinned official downloads -------------------------------------------------------------------------

@dataclass(frozen=True)
class Download:
    key: str
    tool: str
    version: str
    url: str
    sha256: str
    size: int
    page: str            # the project's own page (instructions)
    release_page: str


# ARK-5 through FasterARK, release "TimeMachine-R1" (2026-11-20, ARK 5.2.3). Not the rolling "latest" tag:
# its files are rebuilt by CI and their checksums change.
FASTERARK = Download(
    "fasterark", "ARK-5 (FasterARK)", "5.2.3",
    "https://github.com/PSP-Arkfive/FasterARK/releases/download/TimeMachine-R1/FasterARK_psp_lite.zip",
    "3e51fae4e019613b0797b0e30bb55fd62596a299ae580a796a55801c65190854", 22656061,
    "https://github.com/PSP-Arkfive/FasterARK",
    "https://github.com/PSP-Arkfive/FasterARK/releases/tag/TimeMachine-R1")

# Infinity 2 by DaveeFTW: persistence for PRO and ME on 6.60/6.61 (upstream's only release, v2.0.3).
INFINITY = Download(
    "infinity", "Infinity", "2.0.3",
    "https://github.com/DaveeFTW/Infinity/releases/download/v2.0.3/infinity-2.0.3.zip",
    "c58e0dae966177337acdfe01a1f8ea85a4eb8c8f5f32c6cd6519bd2497dcf232", 1498634,
    "https://github.com/DaveeFTW/Infinity",
    "https://github.com/DaveeFTW/Infinity/releases/tag/v2.0.3")

DOWNLOADS = {d.key: d for d in (FASTERARK, INFINITY)}

# Sony took the official page down (it now redirects); the archived copy is Sony's own page.
SONY_UPDATE_PAGE = "https://web.archive.org/web/20201108125122/https://www.playstation.com/en-us/support/system-updates/psp/"
# Sony's own server still serves the official 6.61 update (checked 2026-11-29: 32,580,549 bytes,
# SHA-256 dc23a6da…f552). Linked, never downloaded or included by PSPURP.
SONY_661_EBOOT = ("http://du01.psp.update.playstation.org/update/psp/image/us/"
                  "2014_1212_6be8878f475ac5b1a499b95ab2f7d301/EBOOT.PBP")
SONY_661_SHA256 = "dc23a6dabdaed40bbfaad811d1f170346b911ba9750478fe5928d9f10c94f552"
ARK_CIPL_PAGE = "https://github.com/PSP-Archive/ARK-4/wiki/cIPL"
ARK_RECOVERY_PAGE = "https://github.com/PSP-Arkfive/ARK-5/wiki/Recovery"
MIN_BATTERY = 75


def downloads_dir() -> Path:
    d = paths.app_cache_dir() / "cfw-downloads"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


Fetch = Callable[[str, Path, Optional[ProgressFn], Optional[CancelToken]], None]


def _fetch(url: str, dest: Path, progress: Optional[ProgressFn], cancel: Optional[CancelToken]) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    part = dest.with_suffix(dest.suffix + ".part")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 - pinned https URL
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            with open(part, "wb") as f:
                while True:
                    check(cancel)
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done / total if total else -1,
                                 f"Downloading… {human_size(done)} of {human_size(total or done)}")
        os.replace(part, dest)
    except (urllib.error.URLError, OSError, ValueError) as e:
        part.unlink(missing_ok=True)
        raise ModdingError("The download didn't work. Check your internet connection and try again.") from e


def download(asset: Download, progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None,
             fetch: Optional[Fetch] = None, folder: Optional[Path] = None) -> Path:
    """The release file in the app's cache, checked against the pinned SHA-256 (downloaded when needed)."""
    dest = (folder or downloads_dir()) / Path(asset.url).name
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and _sha256(dest) == asset.sha256:
        return dest
    (fetch or _fetch)(asset.url, dest, progress, cancel)
    if not dest.is_file() or _sha256(dest) != asset.sha256:
        dest.unlink(missing_ok=True)
        raise ModdingError(f"The {asset.tool} download isn't the file it should be (its checksum doesn't match), "
                           "so it wasn't used. Nothing was copied.")
    return dest


# ---- which path fits this PSP --------------------------------------------------------------------------

class PlanKind(str, Enum):
    INSTALL_ARK = "install_ark"          # unmodded 6.60/6.61: ARK-5 via FasterARK, then optionally cIPL
    PERSIST_INFINITY = "persist_infinity"  # PRO / ME that has to be re-run after every reboot (owner's case)
    PERSIST_CIPL = "persist_cipl"        # ARK-5 running Live: CustomIPL makes it permanent
    UPDATE_FIRMWARE = "update_firmware"  # below 6.60: Sony's update first
    ALREADY_DONE = "already_done"        # modded and permanent
    ARK4_LIVE = "ark4_live"              # ARK-4 Live: follow ARK's own move to ARK-5 first
    UNSUPPORTED = "unsupported"          # newer than 6.61 can't exist; odd firmware text, emulator…


@dataclass
class Plan:
    kind: PlanKind
    summary: str
    downloads: tuple = ()
    notes: list = field(default_factory=list)


def make_plan(model: Optional[PspModel], firmware: Optional[tuple[int, int]],
              report: Optional[DeviceReport]) -> Plan:
    go = model is not None and model.key == "go"
    if report is not None and report.emulator:
        return Plan(PlanKind.UNSUPPORTED, "This report came from an emulator, not a real PSP.")
    if report is not None and report.modded:
        if report.permanent is True:
            return Plan(PlanKind.ALREADY_DONE, f"{report.cfw_name} is installed and starts by itself after a reboot.")
        if report.cfw_family in ("pro", "me"):
            notes = ["Infinity supports PRO and ME. After installing it, start Infinity once more and pick your CFW "
                     "in it (its own instructions explain this)."]
            if go:
                notes.append("On the PSP Go the Infinity installer for the Go is used (pspgo/EBOOT.PBP).")
            return Plan(PlanKind.PERSIST_INFINITY,
                        f"{report.cfw_name} works but has to be started again after every reboot. Infinity "
                        f"{INFINITY.version} makes it start by itself.", (INFINITY,), notes)
        if report.cfw_family == "ark":
            if report.cfw_name.startswith("ARK-4"):
                return Plan(PlanKind.ARK4_LIVE,
                            "ARK-4 is running from its loader. ARK-4 has ended; its last release moves you to ARK-5, "
                            "which can then be made permanent with CustomIPL. Follow ARK's own update steps first.")
            return Plan(PlanKind.PERSIST_CIPL,
                        "ARK-5 is running from its loader. CustomIPL (part of the FasterARK download) makes it "
                        "start by itself.", (FASTERARK,),
                        ["CustomIPL rewrites the PSP's boot code (IPL). ARK's recovery: hold L while turning the "
                         "PSP on (needs the DC-ARK tool of the full FasterARK package)."])
        return Plan(PlanKind.UNSUPPORTED, f"{report.cfw_name}: this custom firmware isn't one the wizard knows.")
    if firmware is None:
        return Plan(PlanKind.UNSUPPORTED, "Enter the firmware version first.")
    if firmware < (6, 60):
        return Plan(PlanKind.UPDATE_FIRMWARE,
                    f"This PSP has system software {firmware[0]}.{firmware[1]:02d}. The custom firmware installers "
                    "need 6.60 or 6.61: update it with Sony's official 6.61 update first.")
    if not firmware_ok_for_cfw(firmware):
        return Plan(PlanKind.UNSUPPORTED, f"{firmware[0]}.{firmware[1]:02d} isn't a PSP firmware version the "
                                          "installers know (the last one is 6.61).")
    notes = []
    if go:
        notes.append("PSP Go: put a Memory Stick Micro (M2) card in the Go and use it for this. FasterARK looks "
                     "for its files on the memory stick (ms0).")
    return Plan(PlanKind.INSTALL_ARK, f"ARK-5 {FASTERARK.version} (FasterARK) runs on unmodified 6.60/6.61.",
                (FASTERARK,), notes)


# ---- copying installers to the memory stick --------------------------------------------------------------

STAGED_FILE = "staged.json"


@dataclass
class StageResult:
    copied: list = field(default_factory=list)   # card-relative paths
    backups: list = field(default_factory=list)
    staged_item: Optional[dict] = None


class StageConflict(ModdingError):
    """A file the installer needs is already on the stick with other content (asks before replacing)."""


def _zip_members(zf: zipfile.ZipFile, prefix: str) -> list[zipfile.ZipInfo]:
    return [i for i in zf.infolist() if i.filename.replace("\\", "/").startswith(prefix) and not i.is_dir()]


def _safe_rel(name: str) -> Path:
    rel = Path(name.replace("\\", "/"))
    if rel.is_absolute() or ".." in rel.parts:
        raise ModdingError(f"The download contains an unsafe path ({name}); nothing was copied.")
    return rel


def _ci_path(root: Path, rel: Path) -> Path:
    """Reuse existing folders whatever their case (FAT is case-insensitive, Linux mounts may not be)."""
    cur = root
    for i, part in enumerate(rel.parts):
        last = i == len(rel.parts) - 1
        found = None
        if cur.is_dir():
            for c in cur.iterdir():
                if c.name.lower() == part.lower() and (last or c.is_dir()):
                    found = c
                    break
        cur = found or cur / part
    return cur


def _copy_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    with zf.open(info) as src, open(tmp, "wb") as out:
        shutil.copyfileobj(src, out)
    os.replace(tmp, dest)


def pspurp_dir(card_root: Path) -> Optional[Path]:
    g = cardmod.game_root(Path(card_root))
    d = cardmod._ci(g, "PSPURP") if g.is_dir() else None
    if d is None and g.is_dir():
        d = cardmod._ci(g, "TUPRP")     # not renamed by a sync yet: the launcher there reads it
    return d


def write_staged(card_root: Path, item: dict) -> bool:
    """Adds/replaces the entry for item["action"] in PSP/GAME/PSPURP/staged.json (PSPURP launcher only)."""
    d = pspurp_dir(card_root)
    if d is None:
        return False
    p = d / STAGED_FILE
    try:
        data = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    except (OSError, ValueError):
        data = {}
    items = [i for i in (data.get("items") or []) if isinstance(i, dict) and i.get("action") != item["action"]]
    items.append(item)
    data = {"version": 1, "items": items}
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    return True


def stage(plan: Plan, card_root: Path, archive: Path, model: Optional[PspModel], replace: bool = False,
          progress: Optional[ProgressFn] = None, cancel: Optional[CancelToken] = None) -> StageResult:
    """Copies the installer for ``plan`` from the downloaded ``archive`` to the stick. Raises
    :class:`StageConflict` (before writing anything) when a different file is in the way and ``replace`` is off."""
    root = Path(card_root)
    if cardmod.find_psp_dir(root) is None:
        raise ModdingError("This memory stick has no PSP folder. Format it in the PSP first "
                           "(Settings › System Settings › Format Memory Stick).")
    rep = Reporter(progress)
    res = StageResult()
    go = model is not None and model.key == "go"
    with zipfile.ZipFile(archive) as zf:
        jobs: list[tuple[zipfile.ZipInfo, Path]] = []
        if plan.kind == PlanKind.PERSIST_INFINITY:
            want = "pspgo/EBOOT.PBP" if go else "standard/EBOOT.PBP"
            src = next((i for i in zf.infolist() if i.filename.replace("\\", "/").endswith(want)), None)
            if src is None:
                raise ModdingError("The Infinity download doesn't contain the expected installer.")
            jobs.append((src, _ci_path(root, Path("PSP/GAME/UPDATE/EBOOT.PBP"))))
            res.staged_item = {"action": "persist", "tool": "Infinity", "version": INFINITY.version,
                               "eboot": "ms0:/PSP/GAME/UPDATE/EBOOT.PBP", "xmb_title": "Infinity",
                               "min_battery": MIN_BATTERY}
        elif plan.kind in (PlanKind.INSTALL_ARK, PlanKind.PERSIST_CIPL):
            prefixes = ["PSP/GAME/CustomIPL/"] if plan.kind == PlanKind.PERSIST_CIPL else \
                ["PSP/GAME/FasterARK/", "PSP/GAME/CustomIPL/", "PSP/SAVEDATA/ARK_01234/"]
            for pre in prefixes:
                members = _zip_members(zf, pre)
                if not members:
                    raise ModdingError(f"The FasterARK download doesn't contain {pre.rstrip('/')}.")
                for m in members:
                    jobs.append((m, _ci_path(root, _safe_rel(m.filename))))
            res.staged_item = {"action": "persist", "tool": "CustomIPL (ARK-5 cIPL)", "version": FASTERARK.version,
                               "eboot": "ms0:/PSP/GAME/CustomIPL/EBOOT.PBP", "xmb_title": "Custom IPL",
                               "min_battery": MIN_BATTERY}
        else:
            raise ModdingError("There is nothing to copy for this step.")
        # conflicts first, before anything is written
        conflicts = []
        for info, dest in jobs:
            if dest.is_file():
                with zf.open(info) as f:
                    same = hashlib.sha256(f.read()).hexdigest() == _sha256(dest)
                if not same:
                    conflicts.append(dest)
        if conflicts and not replace:
            names = "\n".join(str(c.relative_to(root)) for c in conflicts[:6])
            raise StageConflict("These files are already on the memory stick with different content:\n" + names +
                                "\n\nReplace them? The old ones are kept next to them with “.bak” added.")
        total = sum(i.file_size for i, _ in jobs) or 1
        done = 0
        for info, dest in jobs:
            check(cancel)
            if dest in conflicts:
                bak = dest.with_name(dest.name + ".bak")
                shutil.copy2(dest, bak)
                res.backups.append(str(bak.relative_to(root)))
            elif dest.is_file():
                done += info.file_size
                continue    # already there, same content
            _copy_member(zf, info, dest)
            res.copied.append(str(dest.relative_to(root)))
            done += info.file_size
            rep(done / total, f"Copying to the memory stick… {human_size(done)} of {human_size(total)}")
    if res.staged_item is not None:
        write_staged(root, res.staged_item)
    return res


# ---- the wizard's steps -------------------------------------------------------------------------------------

class Step(str, Enum):
    RISK = "risk"
    MODEL = "model"
    FIRMWARE = "firmware"
    PREPARE = "prepare"      # download + copy to the stick
    ON_PSP = "on_psp"        # run the installer on the PSP
    PERSIST = "persist"      # optional: make it permanent
    VERIFY = "verify"


@dataclass
class Verification:
    modded: bool
    permanent: Optional[bool]
    report_time: str

    @property
    def text(self) -> str:
        m = "Modded ✓" if self.modded else "Not modded yet"
        p = "Permanent ✓" if self.permanent else ("Not permanent yet" if self.permanent is False else "Permanent: unknown")
        return f"{m}  ·  {p}"


class Wizard:
    """Plain state machine behind the dialog (tested without Qt)."""

    def __init__(self, report: Optional[DeviceReport] = None, model: Optional[PspModel] = None,
                 firmware: str = "", connection: Optional[Connection] = None) -> None:
        self.report = report
        self.model = (report.model if report is not None and report.model is not None else model)
        self.firmware_text = (report.firmware if report is not None and report.firmware else firmware)
        self.connection = connection or Connection()
        self.risk_accepted = False
        self.prepared = False
        self.persist_prepared = False
        self.ran_on_psp = False
        self.want_persist = True
        self.verification: Optional[Verification] = None
        self.index = 0

    # --- derived
    @property
    def firmware(self) -> Optional[tuple[int, int]]:
        return parse_firmware(self.firmware_text)

    @property
    def plan(self) -> Plan:
        return make_plan(self.model, self.firmware, self.report)

    @property
    def persistence_only(self) -> bool:
        return self.plan.kind in (PlanKind.PERSIST_INFINITY, PlanKind.PERSIST_CIPL)

    def steps(self) -> list[Step]:
        kind = self.plan.kind
        if kind == PlanKind.ALREADY_DONE:
            return [Step.VERIFY]
        if self.persistence_only:
            return [Step.RISK, Step.PREPARE, Step.PERSIST, Step.VERIFY]
        if kind == PlanKind.INSTALL_ARK:
            s = [Step.RISK, Step.MODEL, Step.FIRMWARE, Step.PREPARE, Step.ON_PSP]
            if self.want_persist:
                s.append(Step.PERSIST)
            return s + [Step.VERIFY]
        # update firmware / unsupported / ARK-4: the questions, then the page that explains what to do
        return [Step.RISK, Step.MODEL, Step.FIRMWARE]

    @property
    def step(self) -> Step:
        s = self.steps()
        self.index = max(0, min(self.index, len(s) - 1))
        return s[self.index]

    @property
    def at_end(self) -> bool:
        return self.index >= len(self.steps()) - 1

    def blocker(self) -> str:
        """Why Next is disabled ("" = it isn't)."""
        st = self.step
        if st == Step.RISK and not self.risk_accepted:
            return "Tick the box to confirm you read the risks."
        if st == Step.MODEL and self.model is None:
            return "Choose your PSP model."
        if st == Step.FIRMWARE:
            kind = self.plan.kind
            if self.firmware is None:
                return "Enter the firmware version (for example 6.61)."
            if kind == PlanKind.UPDATE_FIRMWARE:
                return "Update the PSP to 6.61 with Sony's update first, then check the version again."
            if kind in (PlanKind.UNSUPPORTED, PlanKind.ARK4_LIVE):
                return self.plan.summary
        if st == Step.PREPARE and not self.prepared:
            return "Copy the installer to the memory stick first."
        return ""

    def can_next(self) -> bool:
        return not self.blocker() and not self.at_end

    def next(self) -> Step:
        if self.can_next():
            self.index += 1
        return self.step

    def back(self) -> Step:
        if self.index > 0:
            self.index -= 1
        return self.step

    # --- inputs
    def accept_risk(self, yes: bool = True) -> None:
        self.risk_accepted = yes

    def set_model(self, model: Optional[PspModel]) -> None:
        self.model = model

    def set_firmware(self, text: str) -> None:
        self.firmware_text = text

    def set_want_persist(self, yes: bool) -> None:
        cur = self.step
        self.want_persist = yes
        self.index = self.steps().index(cur) if cur in self.steps() else min(self.index, len(self.steps()) - 1)

    def mark_prepared(self) -> None:
        self.prepared = True

    def verify(self, report: Optional[DeviceReport]) -> Optional[Verification]:
        """Reads a fresh device report (after the PSP ran the launcher again)."""
        if report is None:
            self.verification = None
            return None
        self.report = report if not report.emulator else self.report
        self.verification = Verification(report.modded, report.permanent, report.when_text())
        return self.verification


def wizard_for(report: Optional[DeviceReport], model_key: str = "", firmware: str = "",
               connection: Optional[Connection] = None) -> Wizard:
    return Wizard(report, model_by_key(model_key), firmware, connection)
