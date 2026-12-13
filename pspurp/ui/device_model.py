"""The device page's extra view state on top of ``PspModel`` (psp_model.py): what the PSP is, how it is connected,
what fills its memory stick, other content on it, the link's activity log and which remote actions it takes.

PROTOTYPE (branch device-page, design: claude-raw state/duo/0851959d/DESIGN-device.md). ``DeviceModel`` is the
interface the page binds to; ``FakeDeviceModel`` drives the clickable demo and the offscreen renders. The live
adapter (psp_live.LivePspModel) fills the same fields from the hello, device.json, the shadow card and link_watch.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Optional

from PySide6.QtCore import QObject, QTimer, Signal

from pspurp.core import plural

from .psp_model import LINK, NOT_CONNECTED, USB, FakePspModel, HistoryEntry, OnPspRow, PspStatus, demo_changes

# how the PSP is connected right now (finer than PspStatus.connection)
T_NONE, T_USB_LINK, T_WIFI_LINK, T_USB_DRIVE, T_READER = "", "usb-link", "wifi-link", "usb-drive", "reader"
TRANSPORT_LABEL = {T_USB_LINK: "USB link", T_WIFI_LINK: "WiFi link", T_USB_DRIVE: "USB drive", T_READER: "Card reader",
                   T_NONE: "Not connected"}

# what fills the memory stick (UsageBar slices, in drawing order)
U_GAMES, U_SYSTEM, U_SAVES, U_OTHER = "games", "system", "saves", "other"
USAGE_LABEL = {U_GAMES: "PSPURP games", U_SYSTEM: "PSPURP & players", U_SAVES: "Saves", U_OTHER: "Other content"}

# remote actions (DeviceModel.can / .act)
ACTIONS = ("launch", "quit", "screenshot", "restart", "usb_drive", "back_to_link", "eject", "check", "fix_clock",
           "disconnect", "mod", "set_model")
REMOTE = ("launch", "quit", "screenshot", "restart")     # need the launcher's remote commands (hello remote=…)

LOW_SPACE = 0.10        # under this share free (or a sync that doesn't fit): the storage card offers "Make room on the stick"


@dataclass
class DeviceInfo:
    """What the PSP is (device.json from the PSP's own report, the hello, or the user's pick)."""
    model: str = ""                   # "PSP-2000 “Slim”"
    ram_mb: int = 0
    firmware: str = ""                # "6.61"
    cfw: str = ""                     # "ARK-4"
    cfw_permanent: Optional[bool] = None
    cfw_how: str = ""                 # "cIPL", "Infinity", "run ARK Loader after every boot"
    card_id: str = ""
    card_label: str = ""
    launcher_version: str = ""
    menu_version: str = ""
    link_version: str = ""
    reported: float = 0.0             # epoch: the PSP's last report
    clock_skew_s: float = 0.0         # PSP clock minus this PC's
    install_where: str = "PSP/GAME/PSPURP"


@dataclass
class LinkView:
    transport: str = T_NONE
    wifi_enabled: Optional[bool] = None   # allowed: link.ini wifi= on this PSP (None: unknown / no card id yet);
    #                                       in use = transport == T_WIFI_LINK
    wifi_pending: bool = False            # the switch applies at the next sync
    address: str = ""                     # "USB 054c:01c9", "192.168.12.40 via the PSPLINK hotspot"
    rate_bps: float = 0.0                 # last measured transfer speed
    since: float = 0.0                    # connected since (epoch)


@dataclass
class UsageSlice:
    kind: str
    bytes: int


@dataclass
class OtherItem:
    """Something on the stick PSPURP didn't put there (#81)."""
    path: str                         # card path, "ISO/Persona.iso"
    label: str
    kind: str                         # homebrew | iso | media | plugin | savedata | other
    size_bytes: int
    note: str = ""                    # "Last changed 2025-03", "Used by ARK-4: keep"
    protected: bool = False           # firmware/CFW files: shown, never removable


@dataclass
class LogEntry:
    when: float
    level: str                        # info | ok | warn | error
    text: str
    detail: str = ""                  # technical line (Details / Copy log)


class DeviceModel(QObject):
    """Device fields + signals; subclasses (live / fake) keep them current."""
    device_changed = Signal()
    link_changed = Signal()
    usage_changed = Signal()
    log_changed = Signal()
    drives_changed = Signal()         # a drive was plugged in but not opened (card reader), or it went / opened

    def __init__(self, psp: FakePspModel, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.psp = psp                # the PspModel the Changes / On the PSP sections bind to
        self.info = DeviceInfo()
        self.link = LinkView()
        self.usage: list[UsageSlice] = []
        self.usage_as_of: float = 0.0
        self.other: list[OtherItem] = []
        self.log: list[LogEntry] = []
        self.busy_action = ""         # a remote action running ("Taking a screenshot…")

    def can(self, action: str) -> bool:
        return False

    def set_busy(self, text: str) -> None:
        """What runs right now (the hero's info chip, e.g. a memory stick repair); "" when it ended."""
        self.busy_action = text
        self.log_changed.emit()

    def act(self, action: str, arg: str = "") -> None: ...

    def choose_folder(self, path: str) -> None:
        """The memory stick picked by hand (card reader / a mount PSPURP didn't spot)."""
        self.psp.choose_folder(path)

    def unmounted(self) -> list:
        """Drives plugged in but not opened (core.card.UnmountedDrive: a stick in a card reader the desktop didn't
        mount), for "Found …, not opened [Open]"."""
        return []

    def drive_busy(self) -> bool:
        """One of them is being opened right now."""
        return False

    def open_drive(self, device: str) -> None: ...

    def set_model(self, model, firmware: str = "") -> None:
        """The model picked by hand (core.psp_device.PspModel), remembered on the memory stick (PSP/PSPURP.JSON)."""

    def set_wifi(self, on: bool) -> None: ...
    def remove_other(self, paths: list) -> None: ...
    def copy_other(self, paths: list, dest: str) -> None: ...


# ------------------------------------------------------------------------------------------------ fake / demo
GB, MB = 1024 ** 3, 1024 ** 2


def demo_on_psp() -> list[OnPspRow]:
    return [OnPspRow("PSP/GAME/PSPURP/games/yume", "Yume Nikki", "RPG Maker 2003", 41 * MB, saves=3),
            OnPspRow("PSP/GAME/PSPURP/games/mountain", "The Mountain", "LÖVE", 9 * MB, state="update"),
            OnPspRow("PSP/GAME/PSPURP/games/ib", "Ib", "RPG Maker 2000", 96 * MB, saves=5, in_library=True),
            OnPspRow("PSP/GAME/PSPURP/games/pines", "In the Pines", "Ren'Py", 212 * MB, saves=1),
            OnPspRow("PSP/GAME/PSPURP/games/witch", "The Witch's House", "RPG Maker 2000", 34 * MB, saves=2,
                     state="only-psp", note="Not in your library")]


def demo_other() -> list[OtherItem]:
    return [OtherItem("ISO/Persona.iso", "Persona.iso", "iso", 1210 * MB, "Added 2025-03"),
            OtherItem("ISO/Crisis Core.cso", "Crisis Core.cso", "iso", 862 * MB, "Added 2024-11"),
            OtherItem("PSP/GAME/CWCHEAT", "CWCheat", "homebrew", 3 * MB),
            OtherItem("PSP/GAME/TempAR", "TempAR", "homebrew", 2 * MB),
            OtherItem("PSP/MUSIC", "Music", "media", 312 * MB, "48 files"),
            OtherItem("PSP/SAVEDATA (other games)", "Saves of other games", "savedata", 41 * MB, "17 games"),
            OtherItem("SEPLUGINS", "Plugins", "plugin", 1 * MB, "Used by ARK-4: keep", protected=True),
            OtherItem("PSP/GAME/ARK_Loader", "ARK Loader", "homebrew", 2 * MB, "Starts the custom firmware: keep",
                      protected=True)]


def demo_cover(title: str) -> bytes:
    """A stand-in ICON0 (144x80 PNG) for the demo: a colour from the title, a darker band, the initials."""
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QRect, Qt
    from PySide6.QtGui import QColor, QFont, QImage, QPainter
    h = sum(ord(ch) * (i + 1) for i, ch in enumerate(title)) % 360
    img = QImage(144, 80, QImage.Format.Format_RGB32)
    img.fill(QColor.fromHsv(h, 120, 150))
    p = QPainter(img)
    p.fillRect(0, 52, 144, 28, QColor.fromHsv((h + 40) % 360, 160, 70))
    p.fillRect(8, 8, 24, 24, QColor.fromHsv((h + 180) % 360, 90, 230))
    f = QFont()
    f.setPixelSize(20)
    f.setBold(True)
    p.setFont(f)
    p.setPen(QColor("#ffffff"))
    initials = "".join(w[0] for w in title.split()[:2] if w[0].isalnum()).upper() or "?"
    p.drawText(QRect(0, 52, 144, 28), Qt.AlignmentFlag.AlignCenter, initials)
    p.end()
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba.data())


DEMO_STATES = ("never", "offline", "usb-link", "wifi-link", "usb-drive", "syncing", "low-space", "error")


class FakeDeviceModel(DeviceModel):
    """In-memory device for the demo and renders: ``set_state(name)`` jumps to one of DEMO_STATES; the remote
    actions log what they would do and finish after a short delay."""

    def __init__(self, state: str = "usb-link", parent: QObject | None = None) -> None:
        psp = FakePspModel(PspStatus(), [], auto_timer=True)
        super().__init__(psp, parent)
        self.state = ""
        self.remote: set = set()      # the launcher's remote commands: none until the PSP side has them (like live)
        self.drives: list = []        # core.card.UnmountedDrive: plugged in, not opened
        self.set_state(state)

    def _linked_status(self, transport: str, **kw) -> PspStatus:
        d = dict(connection=USB if transport in (T_USB_DRIVE, T_READER) else LINK, ever_connected=True,
                 battery=None if transport == T_READER else 72, charging=transport == T_USB_LINK,
                 free_bytes=821 * MB, total_bytes=3826 * MB, card_label="PSPURP",
                 card_folder="/run/media/lish/PSP" if transport in (T_USB_DRIVE, T_READER) else "")
        d.update(kw)
        return PspStatus(**d)

    def set_state(self, name: str) -> None:
        now = time.time()
        p = self.psp
        if p.syncing:
            p.cancel()
        self.state = name
        self.info = DeviceInfo("PSP-2000 “Slim”", 64, "6.61", "ARK-4", True, "cIPL", "6b0be8a237854ffc", "PSPURP",
                               "b9f55aa", "3c1d0e2", "fbc5532", now - 600, 2.0)
        transport = {"never": T_NONE, "offline": T_NONE, "wifi-link": T_WIFI_LINK, "usb-drive": T_USB_DRIVE}.get(
            name, T_USB_LINK)
        self.link = LinkView(transport, wifi_enabled=transport == T_WIFI_LINK or name == "usb-link",
                             address={T_USB_LINK: "USB · 054c:01c9", T_WIFI_LINK: "192.168.12.40 · PSPLINK hotspot",
                                      T_USB_DRIVE: "USB drive · /run/media/lish/PSP"}.get(transport, ""),
                             rate_bps={T_USB_LINK: 1.6e6, T_WIFI_LINK: 0.55e6, T_USB_DRIVE: 6e6}.get(transport, 0),
                             since=now - 1260)
        self.other = demo_other()
        self.usage = [UsageSlice(U_GAMES, 392 * MB), UsageSlice(U_SYSTEM, 38 * MB), UsageSlice(U_SAVES, 6 * MB),
                      UsageSlice(U_OTHER, sum(o.size_bytes for o in self.other))]
        self.usage_as_of = now - 300
        changes = demo_changes()
        p.history = [HistoryEntry(now - 3 * 3600, 4), HistoryEntry(now - 26 * 3600, 12, failed=1),
                     HistoryEntry(now - 3 * 86400, 2, stopped=True)]
        p.error = ""
        for c in changes:                  # covers for games (saves/removed/players keep their group icon)
            if c.group in ("new", "updates", "removed"):
                c.cover = demo_cover(c.title)
        p.on_psp = demo_on_psp()
        for r in p.on_psp:
            r.cover = demo_cover(r.title)
        p.on_psp_as_of = now - 300
        if name == "never":
            self.info = DeviceInfo()
            self.usage, self.other = [], []
            p.status, p.history, p.on_psp, changes = PspStatus(), [], [], []
        elif name == "offline":
            p.status = PspStatus(ever_connected=True, last_seen=now - 7200, free_bytes=821 * MB,
                                 total_bytes=3826 * MB, card_label="PSPURP")
            changes = changes[:3]
        elif name == "low-space":
            p.status = self._linked_status(transport, free_bytes=57 * MB)
            self.usage = [UsageSlice(U_GAMES, 1290 * MB), UsageSlice(U_SYSTEM, 38 * MB),
                          UsageSlice(U_SAVES, 9 * MB), UsageSlice(U_OTHER, 2433 * MB)]
        else:
            p.status = self._linked_status(transport, running="Yume Nikki" if name == "wifi-link" else "")
        if name == "error":
            p.status = self._linked_status(transport, battery=12)
        p.changes = changes
        self.log = self._demo_log(now, name)
        p.status_changed.emit()
        p.changes_changed.emit()
        p.history_changed.emit()
        p.on_psp_changed.emit()
        p.error_changed.emit()
        if name == "syncing":
            p.sync()
        if name == "error":
            p.set_error("The PSP stopped answering during the sync (no reply for 20 s). 2 of 5 items were copied; "
                        "the rest wait for the next sync.")
        for s in (self.device_changed, self.link_changed, self.usage_changed, self.log_changed):
            s.emit()

    def _demo_log(self, now: float, name: str) -> list[LogEntry]:
        if name == "never":
            return []
        log = [LogEntry(now - 26 * 3600, "ok", "Synced 12 items, 1 failed", "sync 12 ok=11 failed=1 41.2 MB 38.4 s"),
               LogEntry(now - 26 * 3600 + 30, "warn", "Couldn't copy “Syrup” cover.png: name too long",
                        "push PSP/GAME/PSPURP/library/syrup.../cover.png: EINVAL"),
               LogEntry(now - 3 * 3600, "ok", "Synced 4 items", "sync 4 ok=4 3.1 MB 6.2 s"),
               LogEntry(now - 1260, "info", "Connected over the USB link", "hello link=fbc5532 launcher=b9f55aa "
                        "card=6b0be8a237854ffc free=821M battery=72 ac=1"),
               LogEntry(now - 1200, "info", "Saves from the PSP: In the Pines", "journal 1842 save pines/save1.json"),
               LogEntry(now - 300, "info", "Card checked: no changes", "verify 16862 files 1.2 s (journal)")]
        if name == "wifi-link":
            log.append(LogEntry(now - 120, "info", "Switched to the WiFi link", "wnet up 192.168.12.40 rssi -54"))
        if name == "error":
            log.append(LogEntry(now - 20, "error", "The PSP stopped answering during the sync",
                                "push PSP/GAME/PSPURP/games/syrup/data.pak: timeout 20 s (watchdog)"))
        return log

    # --- actions
    def can(self, action: str) -> bool:
        t = self.link.transport
        linked = t in (T_USB_LINK, T_WIFI_LINK)
        if action in REMOTE:
            return linked and action in self.remote and (action != "quit" or bool(self.psp.status.running))
        return {"usb_drive": t == T_USB_LINK, "back_to_link": t == T_USB_DRIVE,
                "eject": t in (T_USB_DRIVE, T_READER), "check": t != T_NONE, "fix_clock": linked,
                "disconnect": linked, "mod": True, "set_model": t != T_NONE,
                "remove_other": t != T_NONE and not self.psp.syncing and not self.busy_action}.get(action, False)

    def act(self, action: str, arg: str = "") -> None:
        text = {"launch": f"Starting {arg} on the PSP", "quit": "Back to the PSPURP launcher",
                "screenshot": "Screenshot saved to Pictures/PSPURP", "restart": "PSPURP restarted on the PSP",
                "usb_drive": "Opened the memory stick as a USB drive", "back_to_link": "Back on the USB link",
                "eject": "Memory stick ejected", "check": "Card checked: no problems",
                "fix_clock": "PSP clock set to this PC's time", "disconnect": "Disconnected the link",
                "mod": "Opened the modding guide"}.get(action, action)
        self.busy_action = text.split(" saved")[0].rstrip(".") + "…" if action == "screenshot" else ""
        self.log_changed.emit()

        def done() -> None:
            self.busy_action = ""
            self.log.append(LogEntry(time.time(), "ok", text, f"remote {action} {arg}".strip()))
            if action == "launch":
                self.psp.set_status(running=arg)
            elif action == "quit":
                self.psp.set_status(running="")
            elif action == "usb_drive":
                self.set_state("usb-drive")
            elif action in ("back_to_link", "eject"):
                self.set_state("usb-link")
            elif action == "disconnect":
                self.set_state("offline")
            self.log_changed.emit()
            self.link_changed.emit()
        QTimer.singleShot(700, done)

    def choose_folder(self, path: str) -> None:
        self.set_state("usb-drive")
        self.link = LinkView(T_READER, self.link.wifi_enabled, address=f"Card reader · {path}", since=time.time())
        self.psp.status.card_folder = path
        self.psp.status.battery = None
        self.log.append(LogEntry(time.time(), "info", "Memory stick opened from a card reader", f"folder {path}"))
        self.psp.status_changed.emit()
        self.link_changed.emit()
        self.log_changed.emit()

    def unmounted(self) -> list:
        return list(self.drives)

    def open_drive(self, device: str) -> None:
        self.drives = [d for d in self.drives if d.device != device]
        self.drives_changed.emit()
        self.choose_folder(f"/run/media/lish/{device.rsplit('/', 1)[-1]}")

    def set_model(self, model, firmware: str = "") -> None:
        self.info.model = model.name if model is not None else ""
        self.info.ram_mb = model.ram_mb if model is not None else 0
        if firmware.strip():
            self.info.firmware = firmware.strip()
        self.log.append(LogEntry(time.time(), "info", f"Model set to {self.info.model or 'unknown'}",
                                 f"PSP/PSPURP.JSON psp.model={model.key if model is not None else ''}"))
        self.device_changed.emit()
        self.log_changed.emit()

    def set_wifi(self, on: bool) -> None:
        self.link.wifi_enabled = on
        self.link.wifi_pending = self.link.transport == T_NONE
        self.log.append(LogEntry(time.time(), "info", f"WiFi link turned {'on' if on else 'off'}"
                                 + (" (applies at the next sync)" if self.link.wifi_pending else ""),
                                 f"link.ini wifi={int(on)}"))
        self.link_changed.emit()
        self.log_changed.emit()

    def copy_other(self, paths: list, dest: str) -> None:
        self.log.append(LogEntry(time.time(), "ok", f"Copied {plural(len(paths), 'item')} to {dest}",
                                 "pull " + " ".join(paths)))
        self.log_changed.emit()

    def remove_other(self, paths: list) -> None:
        gone = [o for o in self.other if o.path in paths and not o.protected]
        self.other = [o for o in self.other if o not in gone]
        freed = sum(o.size_bytes for o in gone)
        for u in self.usage:
            if u.kind == U_OTHER:
                u.bytes = max(0, u.bytes - freed)
        self.psp.set_status(free_bytes=self.psp.status.free_bytes + freed)
        self.log.append(LogEntry(time.time(), "ok", f"Removed {len(gone)} item(s) from the memory stick",
                                 "rm " + " ".join(o.path for o in gone)))
        self.usage_changed.emit()
        self.log_changed.emit()
