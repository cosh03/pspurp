"""PSP page: the per-PSP "WiFi link" switch (link.ini wifi=, core/wifi_link.py)."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtWidgets import QCheckBox, QHBoxLayout

from pspurp.core import wifi_link

from .context import AppContext
from .jobs import Job, guarded
from .widgets import Card as CardFrame, muted_label

HINT = ("Links over WiFi when the cable is out (launcher only). Needs the WiFi relay running on this PC "
        "(psplink-host/wifihost.sh) and a profile in the PSP's Network Settings.")


def _target(ctx: AppContext):
    """(CardFS or None, card id, shadow/card root): the open stick first, else the link's PSP (or the last one)."""
    pend = getattr(ctx, "_pending", None)
    fs, cid, root = pend.live_card() if pend is not None else (None, "", None)
    card = getattr(ctx, "card", None)
    if card is not None:
        from pspurp.core.cardfs import MountedCardFS
        ccid = wifi_link.card_id_at(Path(card.root))
        if ccid:
            return MountedCardFS(Path(card.root)), ccid, (root if ccid == cid else None), Path(card.root)
    return fs, cid, root, root


def _apply(fs, cid: str, on: bool, shadow_root: Optional[Path]) -> bool:
    if fs is None:
        wifi_link.set_wanted(cid, on)
        return False
    return wifi_link.apply_live(fs, cid, on, shadow_root)


class WifiLinkRow(CardFrame):
    def __init__(self, ctx: AppContext, parent=None) -> None:
        super().__init__(parent, margin=12)
        self.ctx = ctx
        self.cid = ""
        self.job: Job | None = None
        row = QHBoxLayout()
        self.box = QCheckBox("WiFi link")
        self.box.toggled.connect(self._toggled)
        row.addWidget(self.box)
        self.state = muted_label("")
        row.addWidget(self.state, 1)
        self.body.addLayout(row)
        self.body.addWidget(muted_label(HINT))
        ctx.card_changed.connect(self._ctx_changed)   # bound slots on ctx: no lambda keeps the row alive
        ctx.card_contents_changed.connect(self._ctx_changed)     # after a sync wrote the switch
        self._hooked = False
        self.refresh()

    def _ctx_changed(self, *_) -> None:
        self.refresh()

    def refresh(self) -> None:
        pend = getattr(self.ctx, "_pending", None)
        if pend is not None and not self._hooked:
            pend.connectionChanged.connect(self.refresh)
            pend.syncFinished.connect(lambda *_: self.refresh())
            self._hooked = True
        if self.job is not None:
            return
        _fs, cid, _shadow, root = _target(self.ctx)
        self.cid = cid
        self.setVisible(bool(cid))
        if not cid:
            return
        on = wifi_link.shown_value(cid, root)
        self.box.blockSignals(True)
        self.box.setChecked(bool(on))
        self.box.blockSignals(False)
        waiting = wifi_link.wanted(cid) is not None
        self.state.setText(f"PSP {cid}" + (": applied at the next sync" if waiting else ""))

    def _toggled(self, on: bool) -> None:
        fs, cid, shadow, _root = _target(self.ctx)
        if not cid or self.job is not None:
            return
        self.box.setEnabled(False)
        self.job = Job(_apply, fs, cid, on, shadow, with_progress=False)
        self.job.finished_ok.connect(self._done)
        self.job.failed.connect(guarded(self, lambda *_: self._done(False)))
        self.job.start()

    def _done(self, _ok) -> None:
        self.job = None
        self.box.setEnabled(True)
        self.refresh()

