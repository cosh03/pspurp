"""The device page's live model: ``DeviceModel`` (device_model.py) over the app's ``LivePspModel`` (psp_live.py)
and the pending-changes core (``ctx.pending``): who the PSP is (device.json on the stick + the link's hello), how
it's connected, what fills its memory stick (core/card_usage.py over the shadow card, plus ISO/, VIDEO/… read over the
link), its other content (#81: review and remove) and the remote actions it takes.

Remote actions the PSP side doesn't offer yet (launch / quit / screenshot / restart) stay hidden: the hello lists
what the launcher takes (``remote=launch,quit,…``) and only those are offered, and only once the core can send
them (``PendingChanges.remote``; it doesn't exist yet, so none show).
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QObject, QTimer

from pspurp.core import card_usage, plural, psp_device, wifi_link
from pspurp.core.link_log import LinkLog

from .device_model import (REMOTE, T_NONE, T_READER, T_USB_DRIVE, T_USB_LINK, T_WIFI_LINK, U_GAMES, U_OTHER, U_SAVES,
                           U_SYSTEM, DeviceInfo, DeviceModel, LinkView, LogEntry, OtherItem, UsageSlice)
from .jobs import Job
from .psp_model import LINK, USB

WIFI_TRANSPORTS = ("wifi", "wlan", "net", "wnet", "tcp")
USAGE_DELAY_MS = 400


def hello_transport(hello) -> str:
    """T_WIFI_LINK when the hello says the link runs over the network, else T_USB_LINK. The launcher writes
    ``link_via=wifi`` (pspurp-link WIFI.md); ``transport`` / ``link_transport`` are accepted too."""
    raw = getattr(hello, "raw", None) or {}
    t = str(raw.get("link_via", "") or raw.get("transport", "") or raw.get("link_transport", "")).strip().lower()
    return T_WIFI_LINK if t in WIFI_TRANSPORTS else T_USB_LINK


def hello_remote(hello) -> set[str]:
    raw = getattr(hello, "raw", None) or {}
    return {a.strip() for a in str(raw.get("remote", "")).split(",") if a.strip()}


def info_from(report: Optional[psp_device.DeviceReport], hello, cid: str, label: str, where: str,
              picked: Optional[psp_device.PspModel] = None, picked_fw: str = "") -> DeviceInfo:
    """``picked`` / ``picked_fw``: the model the user set by hand (PSP/PSPURP.JSON); the PSP's own report wins."""
    i = DeviceInfo(card_id=cid, card_label=label, install_where=where)
    if report is not None:
        i.model = report.model_name
        i.ram_mb = report.ram_mb
        i.firmware = report.firmware
        i.cfw = report.cfw_name
        i.cfw_permanent = report.permanent
        i.cfw_how = report.how
        try:
            i.reported = report.path.stat().st_mtime if report.path is not None else 0.0
        except OSError:
            i.reported = 0.0
    if hello is not None:
        i.model = i.model or hello.model
        i.launcher_version, i.menu_version, i.link_version = (hello.launcher_version, hello.menu_version,
                                                              hello.link_version)
        i.clock_skew_s = -hello.clock_skew
    if not i.model and picked is not None:
        i.model, i.ram_mb = picked.name, i.ram_mb or picked.ram_mb
    i.firmware = i.firmware or picked_fw
    return i


def prefs_with_model(old: bytes, model: Optional[psp_device.PspModel], firmware: str) -> bytes:
    """PSP/PSPURP.JSON with ``psp`` = the model picked by hand (psp_device.write_card_model's format), the other
    keys kept."""
    import json
    try:
        data = json.loads(old.decode("utf-8")) if old else {}
    except (UnicodeDecodeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data["psp"] = {"model": model.key if model else "", "firmware": firmware.strip()}
    return json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")


def other_items(u: card_usage.CardUsage) -> list[OtherItem]:
    return [OtherItem(e.path, e.label, e.kind, e.size_bytes, e.note, e.protected) for e in u.items]


def usage_slices(u: card_usage.CardUsage) -> list[UsageSlice]:
    return [UsageSlice(U_GAMES, u.games), UsageSlice(U_SYSTEM, u.system), UsageSlice(U_SAVES, u.saves),
            UsageSlice(U_OTHER, u.other)]


def _remove(fs, files: list[str], dirs: list[str]):
    res = fs.delete_batch(files)
    try:
        fs.rmdirs(dirs)
    except OSError:
        pass                  # a folder that still holds something (or a FAT quirk): the files are what counts
    return res


def _manifest(fs, prefix: str) -> dict:
    try:
        return fs.manifest(prefix)
    except (OSError, ValueError):
        return {}


class LiveDeviceModel(DeviceModel):
    def __init__(self, psp, pending, parent: QObject | None = None, link_log: Optional[LinkLog] = None) -> None:
        """``psp``: the app's LivePspModel; ``pending``: ctx.pending (PendingChangesModel; its ``core`` is
        core/pending.PendingChanges); ``link_log``: where the Activity log persists (per card id)."""
        super().__init__(psp, parent)
        self.pending = pending
        self.core = pending.core
        self.linklog = link_log if link_log is not None else LinkLog()
        self._log_cid = None                    # the card whose log self.log holds
        self._logged_summary = None
        self._usage: Optional[card_usage.CardUsage] = None
        self._extra: dict[str, dict] = {}       # card id -> what's outside the shadow's prefixes (ISO/, VIDEO/…)
        self._job: Optional[Job] = None         # that listing
        self._rm_job: Optional[Job] = None      # a removal (#81)
        self._copy_job: Optional[Job] = None    # "Copy to PC first…": no removal while it reads the files
        # main_window: True when the open memory stick is in a card reader / a folder picked by hand (no PSP
        # behind it, so no link to go back to)
        self.reader_check: Optional[Callable[[], bool]] = None
        # main_window: the drive watcher (psp_page): drives plugged in but not opened, one being opened, open one
        self.drive_hooks: Optional[tuple[Callable[[], list], Callable[[], bool], Callable[[str], None]]] = None
        self._since = 0.0
        self._prev = T_NONE
        self._usage_timer = QTimer(self)
        self._usage_timer.setSingleShot(True)
        self._usage_timer.setInterval(USAGE_DELAY_MS)
        self._usage_timer.timeout.connect(self.refresh_usage)
        pending.connectionChanged.connect(self.refresh)
        pending.syncFinished.connect(lambda *_: self._usage_timer.start())
        psp.status_changed.connect(self._refresh_link)
        if hasattr(psp, "summary_changed"):
            psp.summary_changed.connect(self._log_summary)
        self.refresh()

    # --- state ------------------------------------------------------------------------------------------------
    def _card(self):
        return self.core.live_card()           # (fs or None, card id, shadow card root or None)

    def refresh(self) -> None:
        _fs, cid, root = self._card()
        if cid != self._log_cid:                # another PSP / stick: its own history
            self._log_cid = cid
            self.log = [LogEntry(e.when, e.level, e.text, e.detail) for e in self.linklog.load(cid)] if cid else []
            self.log_changed.emit()
        c = self.pending.connection()
        report = psp_device.read_device_report(root) if root is not None else None
        picked, picked_fw = psp_device.read_card_model(root) if root is not None else (None, "")
        from pspurp.core import pspurp as layout
        self.info = info_from(report, c.hello, cid, c.label or "", layout.base_rel(), picked, picked_fw)
        self._refresh_link()
        self.device_changed.emit()
        self._usage_timer.start()

    def transport(self) -> str:
        s = self.psp.status
        if s.connection == LINK:
            return hello_transport(self.pending.connection().hello)
        if s.connection == USB:
            try:
                reader = bool(self.reader_check and self.reader_check())
            except Exception:  # noqa: BLE001 - a nicety: a failed probe reads as the PSP's own USB drive
                reader = False
            return T_READER if reader else T_USB_DRIVE
        return T_NONE

    def _refresh_link(self) -> None:
        t = self.transport()
        if t != self._prev:
            self._since = time.time() if t else 0.0
            self._log_transport(self._prev, t)
            self._prev = t
        _fs, cid, root = self._card()
        allowed = wifi_link.shown_value(cid, root) if cid else None
        pending = bool(cid) and wifi_link.wanted(cid) is not None
        hello = self.pending.connection().hello
        raw = getattr(hello, "raw", None) or {}
        addr = str(raw.get("ip", "") or raw.get("address", ""))
        old = self.link
        self.link = LinkView(t, allowed, pending, addr or ("USB" if t == T_USB_LINK else ""),
                             old.rate_bps, self._since)
        self.link_changed.emit()

    def _log_transport(self, old: str, new: str) -> None:
        from .device_model import TRANSPORT_LABEL
        if new:
            text = {T_USB_DRIVE: "Opened as USB drive", T_READER: "Card reader opened"}.get(
                new, f"Connected over the {TRANSPORT_LABEL[new]}")
            self.add_log("info", text, f"transport {new}")
        elif old:
            self.add_log("info", "Disconnected", f"transport {old} -> none")

    def add_log(self, level: str, text: str, detail: str = "") -> None:
        e = self.linklog.add(self._card()[1], level, text, detail)
        self.log.append(LogEntry(e.when, e.level, e.text, e.detail))
        del self.log[:-500]
        self.log_changed.emit()

    def _log_summary(self) -> None:
        """A sync ended: its headline, then each item / file the PSP didn't take."""
        s = getattr(self.psp, "summary", None)
        if s is None or s is self._logged_summary:
            return
        self._logged_summary = s
        level = {"ok": "ok", "warn": "warn", "danger": "error"}.get(s.kind, "info")
        self.add_log(level, s.headline or "Sync finished", s.detail)
        for title, why in list(s.failed)[:20]:
            self.add_log("warn", f"{title}: {why}", "item failed")
        for path, why in list(s.failed_files)[:20]:
            self.add_log("warn", f"Couldn't copy {path.rsplit('/', 1)[-1]}: {why}", f"push {path}: {why}")

    # --- usage -----------------------------------------------------------------------------------------------
    def refresh_usage(self) -> None:
        _fs, cid, _root = self._card()
        entries = self.core.card_entries() if hasattr(self.core, "card_entries") else {}
        self._usage = card_usage.classify(entries, self._extra.get(cid, {}))
        self.usage = usage_slices(self._usage) if entries else []
        self.other = other_items(self._usage)
        self.usage_as_of = time.time()
        self.usage_changed.emit()
        self._fetch_extra()

    def _fetch_extra(self) -> None:
        """ISO/, VIDEO/, MUSIC/… aren't in the shadow card: list them once per card over the open connection."""
        fs, cid, _root = self._card()
        if fs is None or not cid or cid in self._extra or self._job is not None or self.psp.syncing:
            return
        self._extra[cid] = {}
        self._job = Job(card_usage.outside_shadow, fs, with_progress=False)

        def done(m, cid=cid) -> None:
            self._job = None
            self._extra[cid] = dict(m or {})
            if m:
                self.refresh_usage()
        self._job.finished_ok.connect(done)
        self._job.failed.connect(lambda *_: setattr(self, "_job", None))
        self._job.start()

    # --- actions ---------------------------------------------------------------------------------------------
    def can(self, action: str) -> bool:
        t = self.transport()
        linked = t in (T_USB_LINK, T_WIFI_LINK)
        p = self.psp
        if action in REMOTE:                    # the core can't send them yet: hidden until it has remote()
            ok = linked and callable(getattr(self.core, "remote", None)) and action in hello_remote(
                self.pending.connection().hello)
            return ok and (action != "quit" or bool(p.status.running))
        if action == "set_model":               # written to the stick now (PSP/PSPURP.JSON)
            return self._card()[0] is not None and not p.syncing
        if action == "usb_drive":
            return t == T_USB_LINK and p.can("connect_usb")
        if action == "back_to_link":            # a card reader has no link to go back to: Eject only
            return t == T_USB_DRIVE and p.can("disconnect")
        if action == "eject":
            return t in (T_USB_DRIVE, T_READER) and p.can("disconnect")
        if action == "disconnect":
            return linked and p.can("disconnect", LINK)
        if action == "check":
            return t != T_NONE
        if action == "fix_clock":
            return linked and hasattr(p, "fix_clock")
        if action == "mod":
            return "mod" in getattr(p, "actions", {})
        if action == "remove_other":
            return (self._card()[0] is not None and not p.syncing and self._rm_job is None
                    and self._copy_job is None)
        return False

    def act(self, action: str, arg: str = "") -> None:
        p = self.psp
        if action == "usb_drive":
            p.connect_usb()
        elif action in ("back_to_link", "eject", "disconnect"):
            p.disconnect()
        elif action == "check":
            p.check_card()
        elif action == "fix_clock":
            p.fix_clock()
        elif action == "mod":
            p.actions["mod"]()
        elif action in REMOTE and self.can(action):
            fn = getattr(self.core, "remote", None)       # the link's remote commands (PSP side: launcher)
            if fn is not None:
                fn(action, arg)
                self.add_log("info", {"launch": f"Starting {arg} on the PSP", "quit": "Quitting the game",
                                      "screenshot": "Taking a screenshot", "restart": "Restarting PSPURP"}[action],
                             f"remote {action} {arg}".strip())

    def choose_folder(self, path: str) -> None:
        self.psp.choose_folder(path)

    def unmounted(self) -> list:
        return list(self.drive_hooks[0]()) if self.drive_hooks else []

    def drive_busy(self) -> bool:
        return bool(self.drive_hooks and self.drive_hooks[1]())

    def open_drive(self, device: str) -> None:
        if self.drive_hooks:
            self.drive_hooks[2](device)

    def set_model(self, model, firmware: str = "") -> None:
        """Write the model picked by hand to the connected stick (PSP/PSPURP.JSON, the hidden page's "Choose
        model…" format) and to the shadow's copy, so the next plan and refresh see it."""
        from pspurp.core.cardfs import CardFSNotFound, NOT_THERE, PushItem
        from pspurp.core.errors import PSPURPError
        fs, _cid, root = self._card()
        if fs is None:
            return
        rel = f"PSP/{psp_device.PREFS_FILE}"
        local = None
        if root is not None:
            psp_dir = psp_device.cardmod.find_psp_dir(Path(root))
            if psp_dir is not None:
                local = psp_dir / psp_device.PREFS_FILE
                rel = f"{psp_dir.name}/{psp_device.PREFS_FILE}"
        try:
            try:
                old = fs.read_bytes(rel)
            except (*NOT_THERE, CardFSNotFound):      # (one that can't be read isn't replaced: his other choices)
                old = b""
            new = prefs_with_model(old, model, firmware)
            if not fs.push_batch([PushItem(rel, new, force=True)]).ok:
                raise OSError("the PSP didn't take the file")
        except (OSError, PSPURPError) as e:
            self.add_log("error", "Couldn't save the PSP model on the memory stick", str(e))
            return
        if local is not None:
            try:
                local.write_bytes(new)
            except OSError:
                pass
        self.add_log("ok", f"Model set to {model.name if model else 'unknown'}",
                     f"{rel} psp.model={model.key if model else ''}")
        self.refresh()

    def set_wifi(self, on: bool) -> None:
        fs, cid, shadow, _root = self._wifi_target()
        if not cid:
            return
        from .wifi_row import _apply
        try:
            applied = _apply(fs, cid, on, shadow)
        except OSError as e:
            self.add_log("error", "Couldn't change the WiFi link setting", str(e))
            applied = False
        self.add_log("info", f"WiFi link {'allowed' if on else 'not allowed'}"
                     + ("" if applied else " (applies at the next sync)"), f"link.ini wifi={int(on)}")
        self._refresh_link()

    def _wifi_target(self):
        fs, cid, root = self._card()
        return fs, cid, root, root

    def copy_other(self, paths: list, dest: str) -> None:
        """Copy the picked items (protected ones too: a backup is harmless) into ``dest``, card paths kept."""
        fs = self._card()[0]
        if fs is None or self._usage is None:
            return
        want = set(paths)
        files = [r for it in self._usage.items if it.path in want for r in it.rels]
        if not files:
            return
        self.busy_action = "Copying to this PC…"
        self.log_changed.emit()
        job = Job(lambda: fs.pull(files, Path(dest)), with_progress=False)
        self._copy_job = job

        def done(res) -> None:
            self._copy_job = None
            self.busy_action = ""
            failed = dict(getattr(res, "failed", {}) or {})
            self.add_log("ok" if not failed else "warn",
                         f"Copied {len(files) - len(failed)} of {plural(len(files), 'file')} to {dest}",
                         "pull " + " ".join(paths) + ("; failed: " + ", ".join(failed) if failed else ""))

        def fail(msg: str, details: str = "") -> None:
            self._copy_job = None
            self.busy_action = ""
            self.add_log("error", f"Couldn't copy: {msg}", details)
        job.finished_ok.connect(done)
        job.failed.connect(fail)
        job.start()

    def remove_other(self, paths: list) -> None:
        fs = self._card()[0]
        if fs is None or self._usage is None or not self.can("remove_other"):
            return
        files, dirs = card_usage.removal_plan(self._usage.items, paths)
        if not files:
            return
        self.busy_action = "Removing from the memory stick…"
        self.log_changed.emit()
        self._rm_job = Job(_remove, fs, files, dirs, with_progress=False)

        def done(res) -> None:
            self._rm_job = None
            self.busy_action = ""
            failed = dict(getattr(res, "failed", {}) or {})
            n_ok = len(files) - len(failed)
            self.add_log("ok" if not failed else "warn",
                         f"Removed {plural(len(paths), 'item')} from the memory stick" if not failed else
                         f"Removed {n_ok} of {plural(len(files), 'file')}; {len(failed)} couldn't be removed",
                         "rm " + " ".join(paths) + ("; failed: " + ", ".join(failed) if failed else ""))
            self._extra.pop(self._card()[1], None)
            if hasattr(self.pending, "verify_now"):
                self.pending.verify_now()      # the shadow re-reads the card; the breakdown follows
            self._usage_timer.start()

        def fail(msg: str, details: str = "") -> None:
            self._rm_job = None
            self.busy_action = ""
            self.add_log("error", f"Couldn't remove: {msg}", details)
        self._rm_job.finished_ok.connect(done)
        self._rm_job.failed.connect(fail)
        self._rm_job.start()
