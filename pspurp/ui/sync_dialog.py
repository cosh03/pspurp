"""Sync: two-way plan review (PC → PSP / PSP → PC, game data + save data per game) → progress → done."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QCheckBox, QDialog, QHBoxLayout, QLabel, QPushButton, QStackedWidget, QVBoxLayout,
                               QWidget)

from pspurp.core import Direction, Selection, SyncItem, TwoWayPlan, TwoWayResult, human_size
from pspurp.core import plan_fits, plural, selected_bytes, suggest_unticks
from pspurp.core.twoway import selected_change

from .context import AppContext
from .jobs import Job
from .widgets import (Card, Chip, ProgressPanel, ResultBanner, SpaceBar, VScrollArea, WrapLabel, dialog_layout, muted_label,
                      pixmap_from_file, primary_button, subtitle_label, title_label, warn_label)
from .widgets import cancel_button, dialog_footer, dialog_header

SECTION_TEXT = {
    Direction.TO_PSP: ("PC → PSP", "Copy and update games on the memory stick, put save backups on it."),
    Direction.TO_PC: ("PSP → PC", "Add games from the memory stick to your library, back up its saves."),
}
GAME_COL_W = 210
TITLE_COL_W = 190
ICON_W = 54


class ClickLabel(QLabel):
    """A wrapping label that toggles the checkbox it belongs to when clicked."""

    def __init__(self, text: str, buddy: QCheckBox) -> None:
        super().__init__(text)
        self._buddy = buddy
        self.setWordWrap(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mousePressEvent(self, e) -> None:  # noqa: N802
        if self._buddy.isEnabled():
            self._buddy.toggle()
        super().mousePressEvent(e)


def link_button(text: str) -> QPushButton:
    """A flat, underlined button that reads as a link."""
    b = QPushButton(text)
    b.setFlat(True)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    b.setStyleSheet("QPushButton { color: palette(link); text-decoration: underline; border: none; "
                    "padding: 0; text-align: left; }")
    return b


def _tri(cb: QCheckBox, on: int, total: int) -> None:
    """Show a header checkbox as all / some / none without firing its signal."""
    cb.blockSignals(True)
    if total == 0:
        cb.setCheckState(Qt.CheckState.Unchecked)
        cb.setEnabled(False)
    else:
        cb.setEnabled(True)
        cb.setCheckState(Qt.CheckState.Checked if on == total else
                         Qt.CheckState.PartiallyChecked if on else Qt.CheckState.Unchecked)
    cb.blockSignals(False)


def _icon_label(path: Optional[Path], png: bytes) -> QLabel:
    ic = QLabel()
    ic.setFixedSize(ICON_W, 30)
    ic.setScaledContents(True)
    pm = QPixmap()
    if png:
        pm.loadFromData(png)
    if pm.isNull() and path is not None:
        pm = pixmap_from_file(path)
    ic.setPixmap(pm)
    ic.setStyleSheet("background: #000; border-radius: 0;")
    return ic


class SyncDialog(QDialog):
    """``only_keys``: start with just these items ticked (e.g. “Update” one game from the Manage view)."""

    def __init__(self, ctx: AppContext, plan: TwoWayPlan, parent: QWidget | None = None,
                 only_keys: Optional[set] = None, selection: Optional[Selection] = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.plan = plan
        # ``selection``: start from the PSP page's ticks (its Changes list) instead of the plan's own proposal
        self.sel = Selection.proposed(plan) if selection is None else \
            Selection(dict(selection.games), dict(selection.saves), dict(selection.remove))
        if only_keys is not None:
            self.sel.games = {k: v and k in only_keys for k, v in self.sel.games.items()}
            self.sel.saves = {k: (v if k in only_keys else None) for k, v in self.sel.saves.items()}
        self.wants_manage = False          # the user asked for “Manage games on the memory stick” instead
        # for a save clash the user may flip the direction; this is the direction currently chosen
        self.save_dir: dict[str, Direction] = {it.key: it.save_action for it in plan.items
                                               if it.save_action is not None and not it.saves_with_game
                                               and not (it.pc_only and it.save_action == Direction.TO_PSP)}
        self.kept_open = False             # the "Kept on PC only" section starts collapsed
        self.remove_checks: dict[str, QCheckBox] = {}
        self.job: Job | None = None
        self.result: TwoWayResult | None = None
        self.game_checks: dict[str, QCheckBox] = {}
        self.save_checks: dict[str, QCheckBox] = {}
        self.section_checks: dict[Direction, QCheckBox] = {}
        self.section_save_checks: dict[Direction, QCheckBox] = {}
        self.section_chips: dict[Direction, Chip] = {}
        self.section_cards: dict[Direction, Card] = {}
        self.setWindowTitle("Sync with the memory stick")
        self.setMinimumSize(760, 560)
        lay = dialog_layout(self)
        self.stack = QStackedWidget()
        lay.addWidget(self.stack, 1)

        # page 0: plan
        page = QWidget()
        pl = QVBoxLayout(page)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.setSpacing(10)
        head = QHBoxLayout()
        head.addLayout(dialog_header("Here's what will happen", "Tick what to copy in each direction. Saves on the PSP "
                                     "are backed up into the library before anything replaces them. Nothing is removed "
                                     "unless you tick it."), 1)
        self.all_saves = QCheckBox("Include save data")
        self.all_saves.setTristate(True)
        self.all_saves.setToolTip("Untick to leave every save file where it is")
        self.all_saves.clicked.connect(self._all_saves_clicked)
        head.addWidget(self.all_saves, 0, Qt.AlignmentFlag.AlignTop)
        pl.addLayout(head)
        self.inner = QWidget()
        self.il = QVBoxLayout(self.inner)
        self.il.setContentsMargins(0, 0, 6, 0)
        self.il.setSpacing(10)
        scroll = VScrollArea(self.inner, frame=True)
        pl.addWidget(scroll, 1)
        self.space = SpaceBar()
        pl.addWidget(self.space)
        self.warn_box = Card(margin=12, spacing=6)
        self.warn = warn_label("")
        self.warn_box.body.addWidget(self.warn)
        wrow = QHBoxLayout()
        wrow.setSpacing(16)
        self.untick_btn = link_button("")
        self.untick_btn.clicked.connect(self._apply_unticks)
        wrow.addWidget(self.untick_btn, 0, Qt.AlignmentFlag.AlignLeft)
        manage = link_button("Manage games on the memory stick…")
        manage.setToolTip("See every game on the memory stick and delete or move some to make room")
        manage.clicked.connect(self._open_manage)
        wrow.addWidget(manage, 0, Qt.AlignmentFlag.AlignLeft)
        wrow.addStretch(1)
        self.warn_box.body.addLayout(wrow)
        pl.addWidget(self.warn_box)
        self.start_btn = primary_button("Start sync", "sync")
        self.start_btn.clicked.connect(self._start)
        pl.addLayout(dialog_footer(self.start_btn, cancel=cancel_button(self)))
        self.stack.addWidget(page)

        # page 1: progress
        prog = QWidget()
        gl = QVBoxLayout(prog)
        gl.setContentsMargins(0, 0, 0, 0)
        gl.addWidget(title_label("Syncing…"))
        gl.addWidget(subtitle_label("Please keep the PSP connected. Every file is checked after it's copied."))
        gl.addStretch(1)
        card = Card()
        self.progress = ProgressPanel()
        self.progress.cancel_requested.connect(lambda: self.job and self.job.cancel())
        card.body.addWidget(self.progress)
        gl.addWidget(card)
        gl.addStretch(2)
        self.stack.addWidget(prog)

        # page 2: done
        done = QWidget()
        dl = QVBoxLayout(done)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(12)
        self.done_title = title_label("All done")
        dl.addWidget(self.done_title)
        card = Card()
        self.banner = ResultBanner()
        card.body.addWidget(self.banner)
        dl.addWidget(card)
        self.steps = WrapLabel()
        self.steps.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.steps.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        dl.addWidget(VScrollArea(self.steps), 1)
        self.eject = Card(margin=14)
        er = QHBoxLayout()
        from . import icons, theme  # local import keeps module import light
        ic = QLabel()
        ic.setPixmap(icons.pixmap("card", 28, theme.tokens().accent))
        er.addWidget(ic, 0, Qt.AlignmentFlag.AlignTop)
        self.eject_text = QLabel()
        self.eject_text.setWordWrap(True)
        er.addWidget(self.eject_text, 1)
        self.eject.body.addLayout(er)
        dl.addWidget(self.eject)
        ok = primary_button("Done")
        ok.clicked.connect(self.accept)
        dl.addLayout(dialog_footer(ok))
        self.stack.addWidget(done)

        self._build_sections()

    # --- plan page ----------------------------------------------------------
    def _items_for(self, d: Direction) -> list[SyncItem]:
        return [it for it in self.plan.items if not (it.pc_only and d == Direction.TO_PSP)
                and (it.game_action == d or (self.save_dir.get(it.key) == d) or (it.saves_with_game and d == Direction.TO_PC))]

    def kept_items(self) -> list[SyncItem]:
        """“Keep on PC only” games with something to offer: a one-off copy, or removal from the PSP."""
        return [it for it in self.plan.items if it.pc_only and (it.game_action == Direction.TO_PSP or it.can_remove)]

    def _build_sections(self) -> None:
        while self.il.count():
            w = self.il.takeAt(0).widget()
            if w is not None:
                w.hide()
                w.setParent(None)   # gone at once, not at the next event loop turn (no stale rows painted)
                w.deleteLater()
        self.game_checks.clear()
        self.save_checks.clear()
        self.remove_checks.clear()
        for d in (Direction.TO_PSP, Direction.TO_PC):
            items = self._items_for(d)
            if not items and not (d == Direction.TO_PSP and self.plan.runtime_label):
                continue
            self.il.addWidget(self._section(d, items))
        if self.plan.remove:
            card = Card(margin=12, spacing=6)
            hrow = QHBoxLayout()
            hrow.addWidget(Chip(str(len(self.plan.remove)), "danger"))
            h = QLabel("Remove from the memory stick")
            h.setObjectName("SectionTitle")
            hrow.addWidget(h)
            hrow.addStretch(1)
            card.body.addLayout(hrow)
            for cg in self.plan.remove:
                card.body.addWidget(QLabel(f"• {cg.title}  —  saves stay on the memory stick"))
            self.il.addWidget(card)
        kept = self.kept_items()
        if kept:
            self.il.addWidget(self._kept_section(kept))
        bw = self.battery_warning()
        if bw:
            lbl = WrapLabel("⚠ " + bw)
            lbl.setStyleSheet("color: palette(highlight);")
            self.il.addWidget(lbl)
        for w in getattr(self.plan, "warnings", []):
            lbl = muted_label("⚠ " + w)
            lbl.setWordWrap(True)
            self.il.addWidget(lbl)
        if not self.plan.items and not self.plan.remove and not self.plan.runtime_label:
            self.il.addWidget(muted_label("Your library and the memory stick already match."))
        self.il.addStretch(1)
        self.il.activate()
        self.inner.adjustSize()
        self._refresh_headers()

    def battery_warning(self) -> str:
        """The PSP's battery low and not charging, or too low for this sync's size over WiFi (its link hello;
        unknown over USB drive mode): a warning, the sync still runs and stops by itself at battery.STOP_PCT."""
        from pspurp.core.battery import hello_warning
        pending = getattr(self.ctx, "_pending", None)
        try:
            return hello_warning(pending.connection.hello, selected_bytes(self.plan, self.sel)) \
                if pending is not None else ""
        except AttributeError:
            return ""

    def _section(self, d: Direction, items: list[SyncItem]) -> Card:
        heading, blurb = SECTION_TEXT[d]
        card = Card(margin=12, spacing=6)
        self.section_cards[d] = card
        hrow = QHBoxLayout()
        hrow.setSpacing(10)
        sec = QCheckBox()
        sec.setTristate(True)
        sec.setToolTip(f"Tick or untick everything in “{heading}”")
        sec.clicked.connect(lambda _c, d=d: self._section_clicked(d))
        self.section_checks[d] = sec
        hrow.addWidget(sec)
        h = QLabel(heading)
        h.setObjectName("SectionTitle")
        hrow.addWidget(h)
        chip = Chip("0", "info" if d == Direction.TO_PC else "ok")
        self.section_chips[d] = chip
        hrow.addWidget(chip)
        hrow.addWidget(muted_label(blurb), 1)
        ss = QCheckBox("Save data")
        ss.setTristate(True)
        ss.setToolTip(f"Tick or untick all save files going {heading}")
        ss.clicked.connect(lambda _c, d=d: self._section_saves_clicked(d))
        self.section_save_checks[d] = ss
        hrow.addWidget(ss)
        card.body.addLayout(hrow)

        show_saves = any(self._save_cell_kind(it, d) for it in items)
        rows = QVBoxLayout()
        rows.setSpacing(8)
        head = QHBoxLayout()
        head.setSpacing(14)
        head.addSpacing(ICON_W)
        for text, w in (("Game", TITLE_COL_W), ("Game data", GAME_COL_W), ("Save data", 0)):
            lbl = muted_label(text)
            lbl.setStyleSheet(lbl.styleSheet() + " font-weight: bold;")
            lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            if w:
                lbl.setFixedWidth(w)
                head.addWidget(lbl)
            else:
                lbl.setVisible(show_saves)
                head.addWidget(lbl, 1)
        head.addStretch(1)   # fixed-width columns: without this the surplus would spread them apart
        rows.addLayout(head)
        if d == Direction.TO_PSP and self.plan.runtime_label:
            rows.addWidget(self._runtime_row())
        for it in items:
            rows.addWidget(self._row(it, d, show_saves))
        card.body.addLayout(rows)
        return card

    def _kept_section(self, items: list[SyncItem]) -> Card:
        """Games marked “Keep on PC only”, last and collapsed. Ticking one here is for this sync only."""
        card = Card(margin=12, spacing=6)
        saved = sum(it.space_needed for it in items if it.game_action == Direction.TO_PSP)
        hrow = QHBoxLayout()
        hrow.setSpacing(10)
        self.kept_toggle = QPushButton()
        self.kept_toggle.setFlat(True)
        self.kept_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.kept_toggle.setObjectName("SectionTitle")
        self.kept_toggle.setStyleSheet("QPushButton { border: none; padding: 0; text-align: left; font-weight: bold; }")
        self.kept_toggle.setText(("▾ " if self.kept_open else "▸ ") + "Kept on PC only")
        hrow.addWidget(self.kept_toggle)
        hrow.addWidget(Chip(str(len(items)), "neutral"))
        blurb = f"Left off the PSP, saving {human_size(saved)}." if saved else "Left off the PSP."
        hrow.addWidget(muted_label(blurb + " Ticking one here is for this sync only."), 1)
        card.body.addLayout(hrow)
        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(8)
        for it in items:
            bl.addWidget(self._kept_row(it))
        body.setVisible(self.kept_open)
        self.kept_body = body
        card.body.addWidget(body)

        def toggle() -> None:
            self.kept_open = not self.kept_open
            body.setVisible(self.kept_open)
            self.kept_toggle.setText(("▾ " if self.kept_open else "▸ ") + "Kept on PC only")
        self.kept_toggle.clicked.connect(toggle)
        return card

    def _kept_row(self, it: SyncItem) -> QWidget:
        row = QWidget()
        hl = QHBoxLayout(row)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(14)
        hl.addWidget(_icon_label(it.icon_path, it.icon_png), 0, Qt.AlignmentFlag.AlignTop)
        hl.addWidget(self._title_col(it), 0)
        col = QVBoxLayout()
        col.setSpacing(4)
        if it.game_action == Direction.TO_PSP:
            cb = QCheckBox()
            cb.setChecked(self.sel.game_on(it))
            cb.toggled.connect(lambda on, k=it.key: self._game_toggled(k, on))
            self._keep_check(it, cb)
            r = QHBoxLayout()
            r.setSpacing(6)
            r.addWidget(cb, 0, Qt.AlignmentFlag.AlignTop)
            c = QVBoxLayout()
            c.setSpacing(1)
            c.addWidget(ClickLabel(it.game_label + " (this sync only)", cb))
            c.addWidget(WrapLabel(self._detail(it), name="Muted"))
            r.addLayout(c, 1)
            col.addLayout(r)
        if it.can_remove:
            rb = QCheckBox()
            rb.setChecked(self.sel.remove_on(it))
            rb.toggled.connect(lambda on, k=it.key: self._remove_toggled(k, on))
            self.remove_checks[it.key] = rb
            r = QHBoxLayout()
            r.setSpacing(6)
            r.addWidget(rb, 0, Qt.AlignmentFlag.AlignTop)
            c = QVBoxLayout()
            c.setSpacing(1)
            c.addWidget(ClickLabel(f"Remove from PSP to free {human_size(it.remove_bytes)}", rb))
            c.addWidget(WrapLabel("Its PSP saves are backed up to this PC first" if it.psp_saves is not None
                                  else "It has no saves on the PSP", name="Muted"))
            r.addLayout(c, 1)
            col.addLayout(r)
            rb.setEnabled(not self.sel.game_on(it))
        hl.addLayout(col, 1)
        return row

    def _title_col(self, it: SyncItem) -> QWidget:
        tcol = QWidget()
        tcol.setFixedWidth(TITLE_COL_W)
        tl = QVBoxLayout(tcol)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(1)
        t = WrapLabel(it.title)
        t.setStyleSheet("font-weight: bold;")
        tl.addWidget(t)
        detail = []
        if it.hand_copied and it.card_game is not None:
            detail.append("copied to the PSP by hand")
        if it.subtitle:
            detail.append(it.subtitle)
        if detail:
            tl.addWidget(WrapLabel(" · ".join(detail), name="Muted"))
        tl.addStretch(1)
        return tcol

    def _remove_toggled(self, key: str, on: bool) -> None:
        self.sel.remove[key] = on
        self._refresh_headers()

    def _runtime_row(self) -> QWidget:
        """RetroArch install / update: always runs with the PC → PSP step, so it has no tick box."""
        row = QWidget()
        hl = QHBoxLayout(row)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(14)
        hl.addWidget(_icon_label(None, b""), 0, Qt.AlignmentFlag.AlignTop)
        tcol = QWidget()
        tcol.setFixedWidth(TITLE_COL_W)
        tl = QVBoxLayout(tcol)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(1)
        t = WrapLabel(self.plan.runtime_label)
        t.setStyleSheet("font-weight: bold;")
        tl.addWidget(t)
        tl.addWidget(WrapLabel("shared by every Game Boy / GBA / NES game", name="Muted"))
        tl.addStretch(1)
        hl.addWidget(tcol, 0)
        gcell = QWidget()
        gcell.setFixedWidth(GAME_COL_W)
        gl = QVBoxLayout(gcell)
        gl.setContentsMargins(0, 0, 0, 0)
        gl.setSpacing(1)
        gl.addWidget(WrapLabel("Always included"))
        gl.addWidget(WrapLabel(f"Writes {human_size(self.plan.runtime_bytes)}", name="Muted"))
        hl.addWidget(gcell, 0, Qt.AlignmentFlag.AlignTop)
        hl.addStretch(1)
        return row

    def _row(self, it: SyncItem, d: Direction, show_saves: bool) -> QWidget:
        """One game: icon | title + where it is | game data cell | save data cell. Every column wraps and the
        row takes the height its text needs (no fixed heights, no alignment that would freeze the hint)."""
        row = QWidget()
        hl = QHBoxLayout(row)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(14)
        hl.addWidget(_icon_label(it.icon_path, it.icon_png), 0, Qt.AlignmentFlag.AlignTop)
        hl.addWidget(self._title_col(it), 0)
        gcell = self._game_cell(it, d)
        gcell.setFixedWidth(GAME_COL_W)
        hl.addWidget(gcell, 0, Qt.AlignmentFlag.AlignTop)
        if show_saves:
            hl.addWidget(self._save_cell(it, d), 1, Qt.AlignmentFlag.AlignTop)
        else:
            hl.addStretch(1)
        return row

    def _game_cell(self, it: SyncItem, d: Direction) -> QWidget:
        if it.game_action != d:
            return WrapLabel("Up to date" if it.game_action is None and d == Direction.TO_PSP and it.game_id else "",
                             name="Muted")
        w = QWidget()
        hl = QHBoxLayout(w)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(6)
        cb = QCheckBox()
        cb.setChecked(self.sel.game_on(it))
        cb.toggled.connect(lambda on, k=it.key: self._game_toggled(k, on))
        self._keep_check(it, cb)
        hl.addWidget(cb, 0, Qt.AlignmentFlag.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(1)
        col.addWidget(ClickLabel(it.game_label, cb))
        detail = WrapLabel(self._detail(it), name="Muted")
        detail.setToolTip(self._game_tip(it))
        col.addWidget(detail)
        hl.addLayout(col, 1)
        return w

    def _keep_check(self, it: SyncItem, cb: QCheckBox) -> None:
        if it.refused:          # the PSP's player won't take this build: listed with the reason, never copied
            cb.setEnabled(False)
        else:
            self.game_checks[it.key] = cb

    @staticmethod
    def _detail(it: SyncItem) -> str:
        return f"Not copied: {it.refused}" if it.refused else it.game_detail()

    @staticmethod
    def _game_tip(it: SyncItem) -> str:
        if it.game_action != Direction.TO_PSP:
            return ""
        if it.whole_game:
            return "The whole game is written to the memory stick."
        parts = [f"Only files that differ are written: {it.game_files} of {it.game_files_total}."]
        if it.game_net_bytes < 0:
            parts.append(f"The memory stick ends up with {human_size(-it.game_net_bytes)} more free space.")
        elif it.game_net_bytes:
            parts.append(f"The memory stick ends up with {human_size(it.game_net_bytes)} less free space.")
        if it.game_headroom:
            parts.append(f"While copying, one file ({human_size(it.game_headroom)}) sits next to its old version.")
        return " ".join(parts)

    def _save_cell_kind(self, it: SyncItem, d: Direction) -> str:
        if it.saves_with_game:
            return "text" if (d == Direction.TO_PC and it.psp_saves) else ""
        if self.save_dir.get(it.key) == d:
            return "check"
        return ""

    def _save_cell(self, it: SyncItem, d: Direction) -> QWidget:
        kind = self._save_cell_kind(it, d)
        if kind == "":
            return QLabel("")
        if kind == "text":
            lbl = muted_label(it.save_note())
            lbl.setWordWrap(True)
            return lbl
        w = QWidget()
        hl = QHBoxLayout(w)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(6)
        cb = QCheckBox()
        cb.setChecked(self.sel.save_dir(it) == d)
        cb.toggled.connect(lambda on, k=it.key: self._save_toggled(k, on))
        self.save_checks[it.key] = cb
        hl.addWidget(cb, 0, Qt.AlignmentFlag.AlignTop)
        col = QVBoxLayout()
        col.setSpacing(2)
        note = ClickLabel(it.save_note(d), cb)
        col.addWidget(note)
        if it.can_flip() and not it.pc_only:
            other = Direction.TO_PC if d == Direction.TO_PSP else Direction.TO_PSP
            flip = QPushButton("Use the PSP saves instead" if other == Direction.TO_PC else "Use the PC saves instead")
            flip.setFlat(True)
            flip.setCursor(Qt.CursorShape.PointingHandCursor)
            flip.setStyleSheet("QPushButton { color: palette(link); text-decoration: underline; border: none; "
                               "padding: 0; text-align: left; }")
            flip.clicked.connect(lambda _c, k=it.key, o=other: self._flip(k, o))
            col.addWidget(flip, 0, Qt.AlignmentFlag.AlignLeft)
        hl.addLayout(col, 1)
        self._apply_save_enabled(it, cb)
        cb.setProperty("note", note)
        return w

    def save_note_text(self, key: str) -> str:
        note = self.save_checks[key].property("note")
        return note.text() if note is not None else ""

    def _apply_save_enabled(self, it: SyncItem, cb: QCheckBox) -> None:
        # a save can only go onto the PSP once the game is there
        needs_game = (self.save_dir.get(it.key) == Direction.TO_PSP and it.game_action == Direction.TO_PSP
                      and (it.card_game is None or it.card_game.removed))
        if needs_game and not self.sel.game_on(it):
            cb.blockSignals(True)
            cb.setChecked(False)
            cb.blockSignals(False)
            self.sel.saves[it.key] = None
            cb.setEnabled(False)
            cb.setToolTip("Tick the game first: saves can only go onto the PSP once the game is there")
        else:
            cb.setEnabled(True)
            cb.setToolTip("")

    # --- toggles ------------------------------------------------------------
    def _game_toggled(self, key: str, on: bool) -> None:
        self.sel.games[key] = on
        it = self.plan.get(key)
        rb = self.remove_checks.get(key)
        if rb is not None:     # copying it this time and removing it can't both happen
            rb.setEnabled(not on)
        cb = self.save_checks.get(key)
        if cb is not None:
            self._apply_save_enabled(it, cb)
        self._refresh_headers()

    def _save_toggled(self, key: str, on: bool) -> None:
        self.sel.saves[key] = self.save_dir.get(key) if on else None
        self._refresh_headers()

    def _flip(self, key: str, to: Direction) -> None:
        self.save_dir[key] = to
        if self.sel.saves.get(key) is not None:
            self.sel.saves[key] = to
        self._build_sections()

    def _section_clicked(self, d: Direction) -> None:
        cb = self.section_checks[d]
        on = cb.checkState() != Qt.CheckState.Unchecked
        for it in self._items_for(d):
            if it.game_action == d and it.key in self.game_checks:
                self.game_checks[it.key].setChecked(on)
            if self.save_dir.get(it.key) == d and it.key in self._bulk_saves(on):
                self.save_checks[it.key].setChecked(on)
        self._refresh_headers()

    def _bulk_saves(self, on: bool) -> dict[str, QCheckBox]:
        """The save ticks a "tick all" box sets: not another PSP's saves over this one's own (each its own tick)."""
        return {k: cb for k, cb in self.save_checks.items() if cb.isEnabled() and not (
            on and self.plan.get(k).save_ask and self.save_dir.get(k) == Direction.TO_PSP)}

    def _section_saves_clicked(self, d: Direction) -> None:
        on = self.section_save_checks[d].checkState() != Qt.CheckState.Unchecked
        for it in self._items_for(d):
            if self.save_dir.get(it.key) == d and it.key in self._bulk_saves(on):
                self.save_checks[it.key].setChecked(on)
        self._refresh_headers()

    def _all_saves_clicked(self) -> None:
        on = self.all_saves.checkState() != Qt.CheckState.Unchecked
        for cb in self._bulk_saves(on).values():
            cb.setChecked(on)
        self._refresh_headers()

    def _refresh_headers(self) -> None:
        for d in (Direction.TO_PSP, Direction.TO_PC):
            if d not in self.section_checks or self.section_checks[d] is None:
                continue
            try:
                items = self._items_for(d)
                g_total = [it for it in items if it.game_action == d and not it.refused]
                bulk = self._bulk_saves(True)
                s_total = [it for it in items if self.save_dir.get(it.key) == d and
                           (it.key in bulk or it.key in self.save_checks and self.save_checks[it.key].isChecked())]
                g_on = sum(1 for it in g_total if self.sel.game_on(it))
                s_on = sum(1 for it in s_total if self.sel.save_dir(it) == d)
                _tri(self.section_checks[d], g_on + s_on, len(g_total) + len(s_total))
                _tri(self.section_save_checks[d], s_on, len(s_total))
                self.section_chips[d].setText(str(g_on + s_on))
            except RuntimeError:   # widgets of a section being rebuilt
                pass
        enabled = [cb for k, cb in self.save_checks.items() if k in self._bulk_saves(True) or cb.isChecked()]
        _tri(self.all_saves, sum(1 for cb in enabled if cb.isChecked()), len(enabled))
        need = selected_bytes(self.plan, self.sel)
        added, freed = selected_change(self.plan, self.sel)
        self.space.set_space(self.plan.free_bytes, self.plan.total_bytes or self.plan.free_bytes, need,
                             added=added, freed=freed)
        ok = plan_fits(self.plan, self.sel)
        self.warn_box.setVisible(not ok)
        if not ok:
            self._explain_space(need)
        anything = bool(self.plan.remove) or bool(self.plan.runtime_label) \
            or any(self.sel.game_on(it) for it in self.plan.items) \
            or any(v is not None for v in self.sel.saves.values()) \
            or any(self.sel.remove_on(it) for it in self.plan.items)
        self.start_btn.setEnabled(ok and anything)

    def _explain_space(self, need: int) -> None:
        """Say what would make it fit: which games to untick, or that the card needs clearing first."""
        short = human_size(max(0, need - self.plan.free_bytes))
        self.suggested = suggest_unticks(self.plan, self.sel)
        ticked = [it for it in self.plan.items if self.sel.game_on(it) and it.game_action == Direction.TO_PSP]
        if self.suggested and len(self.suggested) < len(ticked):
            names = [f"“{it.title}”" for it in self.suggested]
            who = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
            self.warn.setText(f"There isn't enough free space on the memory stick: {short} short. "
                              f"Unticking {who} would make the rest fit.")
            self.untick_btn.setText(f"Untick {'it' if len(names) == 1 else 'them'}")
            self.untick_btn.setVisible(True)
        elif self.suggested:
            self.warn.setText(f"There isn't enough free space on the memory stick: {short} short. Even one of these "
                              "games on its own doesn't fit — make room first by removing something from the memory "
                              "stick.")
            self.untick_btn.setVisible(False)
        else:
            self.warn.setText(f"There isn't enough free space on the memory stick: {short} short. Unticking games "
                              "isn't enough — make room first by removing something from the memory stick.")
            self.untick_btn.setVisible(False)

    def _apply_unticks(self) -> None:
        for it in getattr(self, "suggested", []):
            cb = self.game_checks.get(it.key)
            if cb is not None:
                cb.setChecked(False)
        self._refresh_headers()

    def _open_manage(self) -> None:
        self.wants_manage = True
        self.reject()

    # --- run ----------------------------------------------------------------
    def _start(self) -> None:
        self.stack.setCurrentIndex(1)
        self.progress.reset()
        self.ctx.sync_active = True
        from pspurp.core import sync_core
        self.job = Job(sync_core.run_plan, self.plan, self.sel, lib=self.ctx.library, work="a sync with the PSP")
        self.job.progress.connect(self.progress.update_progress)
        self.job.finished_ok.connect(self._done)
        self.job.failed.connect(self._failed)
        self.job.start()

    def _done(self, result: TwoWayResult) -> None:
        self.job = None
        self.ctx.sync_active = False
        self.result = result
        n = len(result.done)
        if result.cancelled:
            self.done_title.setText("Sync stopped")
            self.banner.show_result("warn", "The sync was stopped",
                                    f"{plural(n, 'step')} finished before stopping. Anything half-copied shows as "
                                    "“needs update” and will be fixed by the next sync.")
        elif result.failed:
            self.done_title.setText("Finished, with problems")
            self.banner.show_result("warn", f"{n} done, {len(result.failed)} failed",
                                    "\n".join(f"• {t}: {m}" for t, m in result.failed.items()))
        else:
            self.done_title.setText("All done")
            self.banner.show_result("ok", "Your PSP and your library are in step", f"{plural(n, 'step')} {'was' if n == 1 else 'were'} made.")
        self.steps.setText("\n".join("✓ " + s for s in result.done))
        self.eject_text.setText(result.eject_hint)
        self.stack.setCurrentIndex(2)
        if result.added_ids:
            self.ctx.library_changed.emit()
        self.ctx.refresh_card()

    def _failed(self, msg: str, details: str) -> None:
        self.job = None
        self.ctx.sync_active = False
        self.done_title.setText("The sync couldn't run")
        self.banner.show_result("danger", msg, details)
        self.steps.setText("")
        self.eject_text.setText("Anything half-copied shows as “needs update”; the next sync fixes it.")
        self.stack.setCurrentIndex(2)
        self.ctx.refresh_card()

    def reject(self) -> None:
        if self.job is not None:
            self.job.cancel()
            return
        super().reject()
