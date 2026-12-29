"""Controls editor (controls stage 2): a pixel PSP to click, per-button action picker, presets panel.

* :class:`ControlsEditorDialog` edits a game's controls (preset + changes, Auto, Detect) or one preset.
* :class:`PresetsPanel` (Settings → Controls presets) lists built-in, user and per-game presets.
Everything is stored through :mod:`pspurp.core.controls` and reaches the card at the next sync.
"""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QDialog, QHBoxLayout, QHeaderView, QInputDialog, QLabel,
                               QLineEdit, QListWidget, QListWidgetItem, QSizePolicy, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from ..core import controls as C
from ..core.errors import PSPURPError
from ..core.report import plural
from . import theme
from .widgets import (button, cancel_button, confirm, dialog_footer, dialog_header, dialog_layout, fit_to_screen,
                      muted_label, primary_button, section_label, show_error)
from .widgets import ask_text, run_modal

ENGINE_NAMES = {"love": "LÖVE", "pico8": "PICO-8", "tic80": "TIC-80", "ags": "AGS", "easyrpg": "EasyRPG (RPG Maker)",
                "bitsy": "Bitsy", "retro": "RetroArch (GBA / GB / NES)", "godot": "Godot", "gamemaker": "GameMaker"}
INPUT_NAMES = {"UP": "Up", "DOWN": "Down", "LEFT": "Left", "RIGHT": "Right", "CROSS": "Cross", "CIRCLE": "Circle",
               "SQUARE": "Square", "TRIANGLE": "Triangle", "L": "L", "R": "R", "START": "Start", "SELECT": "Select"}
STICK_NAMES = {"": "Player default", "dpad": "Stick = d-pad", "mouse": "Stick moves the mouse / cursor",
               "analog": "Stick = analog stick", "off": "Stick off"}
MOUSE_NAMES = {"": "Player default", "auto": "Virtual mouse: automatic", "on": "Virtual mouse: on at start",
               "off": "Virtual mouse: off at start"}

# ---- the PSP drawing ---------------------------------------------------------------------------------------------
W, H = 900, 330
_BTN = 20
_RECTS = {
    "L": QRectF(262, 56, 84, 14), "R": QRectF(554, 56, 84, 14),
    "UP": QRectF(286, 104, _BTN, _BTN), "DOWN": QRectF(286, 148, _BTN, _BTN),
    "LEFT": QRectF(264, 126, _BTN, _BTN), "RIGHT": QRectF(308, 126, _BTN, _BTN),
    "TRIANGLE": QRectF(584, 104, _BTN, _BTN), "CROSS": QRectF(584, 148, _BTN, _BTN),
    "SQUARE": QRectF(562, 126, _BTN, _BTN), "CIRCLE": QRectF(606, 126, _BTN, _BTN),
    "SELECT": QRectF(526, 236, 28, 10), "START": QRectF(562, 236, 28, 10),
}
_STICK = QRectF(280, 196, 30, 30)
_HOME = QRectF(352, 236, 34, 10)
_LEFT_SLOTS = ("L", "UP", "LEFT", "RIGHT", "DOWN", "STICK")
_RIGHT_SLOTS = ("R", "TRIANGLE", "SQUARE", "CIRCLE", "CROSS", "SELECT", "START")
_SLOT_Y0, _SLOT_DY, _COL_W = 16, 44, 236


class PspDrawing(QWidget):
    """A pixel PSP: click a button to bind it. Each button's binding is written beside it."""
    clicked = Signal(str)          # input name, or "STICK"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.texts: dict[str, str] = {}
        self.dimmed: set[str] = set()
        self.selected = ""
        self.stick_text = ""
        self.setMinimumSize(620, 228)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def sizeHint(self):  # noqa: N802
        from PySide6.QtCore import QSize
        return QSize(W, H)

    def heightForWidth(self, w: int) -> int:  # noqa: N802
        return int(w * H / W)

    def set_state(self, texts: dict[str, str], dimmed: set[str], stick_text: str) -> None:
        self.texts, self.dimmed, self.stick_text = dict(texts), set(dimmed), stick_text
        self.update()

    def select(self, inp: str) -> None:
        self.selected = inp
        self.update()

    # geometry
    def _scale(self) -> tuple[float, float, float]:
        s = min(self.width() / W, self.height() / H)
        return s, (self.width() - W * s) / 2, (self.height() - H * s) / 2

    def _slot_rect(self, name: str) -> QRectF:
        if name in _LEFT_SLOTS:
            return QRectF(4, _SLOT_Y0 + _LEFT_SLOTS.index(name) * _SLOT_DY * 7 / 6, _COL_W, 38)
        return QRectF(W - _COL_W - 4, _SLOT_Y0 + _RIGHT_SLOTS.index(name) * _SLOT_DY, _COL_W, 38)

    def hit(self, pos) -> str:
        s, ox, oy = self._scale()
        p = QPointF((pos.x() - ox) / s, (pos.y() - oy) / s)
        for name, r in _RECTS.items():
            if r.adjusted(-6, -6, 6, 6).contains(p) or self._slot_rect(name).contains(p):
                return name
        if _STICK.adjusted(-6, -6, 6, 6).contains(p) or self._slot_rect("STICK").contains(p):
            return "STICK"
        return ""

    def mousePressEvent(self, e) -> None:  # noqa: N802
        name = self.hit(e.position())
        if name:
            if name != "STICK":
                self.select(name)
            self.clicked.emit(name)

    def paintEvent(self, _e) -> None:  # noqa: N802
        t = theme.tokens()
        p = QPainter(self)
        s, ox, oy = self._scale()
        p.translate(ox, oy)
        p.scale(s, s)
        # body: a hard-edged pixel slab with a shadow
        body = QRectF(250, 70, 400, 196)
        p.fillRect(body.translated(3, 3), QColor(t.shadow))
        p.fillRect(body, QColor(t.surface_alt))
        p.setPen(QPen(QColor(t.edge), 2))
        p.drawRect(body)
        for r in (_RECTS["L"], _RECTS["R"]):
            self._button(p, "L" if r is _RECTS["L"] else "R", r, t)
        screen = QRectF(350, 92, 200, 124)
        p.fillRect(screen, QColor("#0b0b14"))
        p.setPen(QPen(QColor(t.border), 2))
        p.drawRect(screen)
        p.setPen(QColor(t.text_muted))
        p.setFont(theme.pixel_font())
        p.drawText(screen, Qt.AlignmentFlag.AlignCenter, "PSPURP")
        # d-pad cross plate + face buttons
        p.fillRect(QRectF(282, 122, 28, 28), QColor(t.surface))
        for name in ("UP", "DOWN", "LEFT", "RIGHT", "TRIANGLE", "CROSS", "SQUARE", "CIRCLE", "SELECT", "START"):
            self._button(p, name, _RECTS[name], t)
        # stick
        p.setPen(QPen(QColor(t.edge), 2))
        p.setBrush(QColor(t.surface))
        p.drawRect(_STICK)
        p.setBrush(QColor(t.text_muted))
        p.drawRect(_STICK.adjusted(9, 9, -9, -9))
        p.setBrush(Qt.BrushStyle.NoBrush)
        # HOME: locked
        p.setPen(QPen(QColor(t.text_muted), 1, Qt.PenStyle.DashLine))
        p.drawRect(_HOME)
        p.setFont(theme.pixel_font())
        p.drawText(QRectF(_HOME.x() - 10, _HOME.bottom() + 1, 60, 18), Qt.AlignmentFlag.AlignCenter, "HOME")
        # labels and leader lines
        for name in _LEFT_SLOTS + _RIGHT_SLOTS:
            self._label(p, name, t)
        p.end()

    def _button(self, p: QPainter, name: str, r: QRectF, t) -> None:
        sel, dim = name == self.selected, name in self.dimmed
        fill = QColor(t.accent if sel else t.surface)
        line = QColor(t.text_muted if dim and not sel else t.edge if sel else t.text)
        p.fillRect(r.translated(2, 2), QColor(t.shadow))
        p.fillRect(r, fill)
        p.setPen(QPen(line, 2))
        p.drawRect(r)
        glyph = {"TRIANGLE": "△", "CROSS": "✕", "SQUARE": "□", "CIRCLE": "○", "L": "L", "R": "R",
                 "UP": "▲", "DOWN": "▼", "LEFT": "◀", "RIGHT": "▶"}.get(name, "")
        if glyph:
            p.setPen(QColor(t.accent_text if sel else t.text_muted if dim else t.text))
            f = theme.pixel_font(16, theme.TT.FONTS["pixel_ui"]["family"])
            p.setFont(f)
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, glyph)

    def _label(self, p: QPainter, name: str, t) -> None:
        box = self._slot_rect(name)
        target = _STICK if name == "STICK" else _RECTS[name]
        left = name in _LEFT_SLOTS
        sel, dim = name == self.selected, name in self.dimmed
        anchor = QPointF(box.right() if left else box.left(), box.top() + 10)
        end = QPointF(target.left() if left else target.right(), target.center().y())
        p.setPen(QPen(QColor(t.accent if sel else t.border), 1))
        mid = QPointF(end.x() + (-10 if left else 10), anchor.y())
        p.drawLine(anchor, mid)
        p.drawLine(mid, end)
        if sel:
            p.fillRect(box, QColor(t.sel))
        p.setPen(QColor(t.accent if not dim else t.text_muted))
        p.setFont(theme.pixel_font(bold=True))
        title = "STICK" if name == "STICK" else name
        align = Qt.AlignmentFlag.AlignLeft if not left else Qt.AlignmentFlag.AlignRight
        p.drawText(box.adjusted(4, 0, -4, -20), align | Qt.AlignmentFlag.AlignVCenter, title)
        f = theme.pixel_font(8, theme.PIXEL_FAMILY)
        p.setFont(f)
        p.setPen(QColor(t.text_muted if dim else t.text))
        text = self.stick_text if name == "STICK" else self.texts.get(name, "—")
        text = QFontMetrics(f).elidedText(text, Qt.TextElideMode.ElideRight, int(box.width() - 8))
        p.drawText(box.adjusted(4, 18, -4, 0), align | Qt.AlignmentFlag.AlignVCenter, text)


# ---- action picker ----------------------------------------------------------------------------------------------------
class ActionPicker(QDialog):
    """Tick up to six actions for one button (none ticked = the button does nothing)."""
    MAX = 6

    def __init__(self, engine: str, inp: str, value: str, labels: dict, seen: list[str],
                 parent: QWidget | None = None, used: list[str] | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"{INPUT_NAMES.get(inp, inp)} button")
        self.resize(420, 520)
        lay = dialog_layout(self)
        lay.addLayout(dialog_header(f"What {INPUT_NAMES.get(inp, inp)} does",
                                    f"Tick up to {self.MAX}. They all happen together when you press it."))
        self.filter = QLineEdit()
        self.filter.setPlaceholderText("Search (space, jump, pad…)")
        self.filter.textChanged.connect(self._filter)
        lay.addWidget(self.filter)
        self.list = QListWidget()
        lay.addWidget(self.list, 1)
        current = C.value_actions(value)
        used = [a for a in (used or []) if a not in seen]
        order: list[str] = []
        for a in current + seen + used + C.actions_for(engine):
            if a not in order:
                order.append(a)
        for a in order:
            text = C.action_label(a)
            verb = labels.get(a.lstrip("~"))
            if verb:
                text += f" — {verb}"
            if a in seen and a not in current:
                text += "  (the game asked for it while playing)"
            elif a.lstrip("~") in used:
                text += "  (used by the game)"
            it = QListWidgetItem(text)
            it.setData(Qt.ItemDataRole.UserRole, a)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked if a in current else Qt.CheckState.Unchecked)
            self.list.addItem(it)
        self.list.itemChanged.connect(self._changed)
        self.order = list(current)
        self.full = muted_label("That's all this button can hold on the PSP: untick one first.")
        self.full.setVisible(False)
        lay.addWidget(self.full)
        clear = button("Nothing", kind="Flat")
        clear.clicked.connect(self._clear)
        ok = primary_button("Use")
        ok.clicked.connect(self.accept)
        lay.addLayout(dialog_footer(ok, cancel=cancel_button(self), left=[clear]))

    def _filter(self, text: str) -> None:
        q = text.strip().lower()
        for i in range(self.list.count()):
            it = self.list.item(i)
            it.setHidden(bool(q) and q not in it.text().lower() and q not in it.data(Qt.ItemDataRole.UserRole))

    def _changed(self, it: QListWidgetItem) -> None:
        a = it.data(Qt.ItemDataRole.UserRole)
        if it.checkState() == Qt.CheckState.Checked:
            if a not in self.order:
                if len(self.order) >= self.MAX:
                    self.list.blockSignals(True)
                    it.setCheckState(Qt.CheckState.Unchecked)
                    self.list.blockSignals(False)
                    return
                if not C.value_fits(" ".join(self.order + [a])):    # the PSP reads at most 95 bytes per button
                    self.list.blockSignals(True)
                    it.setCheckState(Qt.CheckState.Unchecked)
                    self.list.blockSignals(False)
                    self.full.setVisible(True)
                    return
                self.order.append(a)
        elif a in self.order:
            self.order.remove(a)

    def _clear(self) -> None:
        self.list.blockSignals(True)
        for i in range(self.list.count()):
            self.list.item(i).setCheckState(Qt.CheckState.Unchecked)
        self.list.blockSignals(False)
        self.order = []

    def value(self) -> str:
        return " ".join(self.order) if self.order else "none"


# ---- the game's controls, action by action --------------------------------------------------------------------
class GameControlsPanel(QWidget):
    """What the game expects (itch labels, detection, seen in play) and the PSP button sending each one now."""
    bind_requested = Signal(object)
    row_selected = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(section_label("Game controls"))
        self.summary = QLabel("")
        self.summary.setWordWrap(True)
        lay.addWidget(self.summary)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["The game expects", "PSP button now", "From"])
        self.tree.setRootIsDecorated(False)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.setColumnWidth(0, 170)
        self.tree.setColumnWidth(1, 120)
        self.tree.itemActivated.connect(lambda it, _c: self.bind_requested.emit(it.data(0, Qt.ItemDataRole.UserRole)))
        self.tree.itemClicked.connect(lambda it, _c: self.row_selected.emit(it.data(0, Qt.ItemDataRole.UserRole)))
        lay.addWidget(self.tree, 1)
        foot = QHBoxLayout()
        self.hint = muted_label("Double-click a control to choose the PSP button that sends it.")
        foot.addWidget(self.hint, 1)
        self.bind_btn = button("Set button…")
        self.bind_btn.clicked.connect(self._bind_current)
        foot.addWidget(self.bind_btn)
        lay.addLayout(foot)
        self.rows: list = []

    def _bind_current(self) -> None:
        it = self.tree.currentItem() or self.tree.topLevelItem(0)
        if it is not None:
            self.bind_requested.emit(it.data(0, Qt.ItemDataRole.UserRole))

    def set_rows(self, rows: list, stick: str = "") -> None:
        self.rows = rows
        t = theme.tokens()
        sel = self.tree.currentIndex().row()
        self.tree.clear()
        for r in rows:
            what = r.name + (f" — {r.verb.capitalize()}" if r.verb else "")
            if r.status == "ok":
                now = C.buttons_text(r.buttons, stick)
            elif r.status == "partial":
                now = f"{C.buttons_text(r.buttons, stick)} ({r.need - r.have} of {r.need} not mapped)"
            else:
                now = "⚠ not mapped"
            src = " · ".join(C.SRC_TEXT[s] for s in r.sources)
            it = QTreeWidgetItem([what, now, src])
            it.setData(0, Qt.ItemDataRole.UserRole, r)
            it.setToolTip(0, ", ".join(C.action_label(a) for a in r.actions))
            it.setToolTip(2, {"itch": "Named on the game's itch.io page", "detected": "Found in the game's code",
                              "seen": "The game asked for it while you played on the PSP"}.get(r.sources[0], "")
                          if r.sources else "")
            it.setForeground(2, QColor(t.text_muted))
            f = it.font(2)
            f.setPointSizeF(max(7.0, f.pointSizeF() * 0.85))
            it.setFont(2, f)
            if r.status != "ok":
                it.setForeground(1, QColor(t.warn))
            self.tree.addTopLevelItem(it)
        if 0 <= sel < self.tree.topLevelItemCount():
            self.tree.setCurrentItem(self.tree.topLevelItem(sel))
        bad = [r for r in rows if r.status != "ok"]
        if not rows:
            self.summary.setText("Nothing known yet. Press Detect, or play the game on the PSP and sync: "
                                 "the keys it asks for show up here.")
            self.summary.setStyleSheet(f"color: {t.text_muted};")
        elif bad:
            n = len(bad)
            self.summary.setText(f"⚠ {plural(n, 'control')} the game uses "
                                 f"{'have' if n != 1 else 'has'} no PSP button.")
            self.summary.setStyleSheet(f"color: {t.warn};")
        else:
            self.summary.setText(f"All {len(rows)} controls the game uses have a PSP button.")
            self.summary.setStyleSheet(f"color: {t.text_muted};")
        self.hint.setVisible(bool(rows))
        self.bind_btn.setVisible(bool(rows))


class BindGameControlDialog(QDialog):
    """Pick the PSP button that sends one of the game's controls."""

    def __init__(self, engine: str, row, m: C.Mapping, labels: dict, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.target: Optional[str] = None
        self.setWindowTitle("Choose a PSP button")
        self.resize(420, 480)
        lay = dialog_layout(self)
        now = C.buttons_text(row.buttons, m.stick)
        lay.addLayout(dialog_header(row.name + (f" — {row.verb.capitalize()}" if row.verb else ""),
                                    f"Sent now by: {now}" if now else "No PSP button sends it now.", wrap=True))
        self.list = QListWidget()
        lay.addWidget(self.list, 1)
        if row.directional:
            self._add("D-pad (Up / Down / Left / Right)", "DPAD")
        for inp in C.INPUTS:
            v = m.inputs.get(inp, "")
            self._add(f"{INPUT_NAMES[inp]} — now: {C.value_label(v, labels)}", inp)
        self._add("No button (stop sending it)", "")
        cur = next((i for i in range(self.list.count())
                    if self.list.item(i).data(Qt.ItemDataRole.UserRole) in row.buttons), 0)
        self.list.setCurrentRow(cur)
        self.list.itemActivated.connect(lambda _it: self._ok())
        self.keep = QCheckBox("Keep what the button already does (send both)")
        lay.addWidget(self.keep)
        ok = primary_button("Use")
        ok.clicked.connect(self._ok)
        lay.addLayout(dialog_footer(ok, cancel=cancel_button(self)))

    def _add(self, text: str, target: str) -> None:
        it = QListWidgetItem(text)
        it.setData(Qt.ItemDataRole.UserRole, target)
        self.list.addItem(it)

    def _ok(self) -> None:
        it = self.list.currentItem()
        if it is None:
            return
        self.target = it.data(Qt.ItemDataRole.UserRole)
        self.accept()


# ---- the editor -----------------------------------------------------------------------------------------------------
class ControlsEditorDialog(QDialog):
    """Edit a game's controls (``game_id``) or one preset (``preset_id``)."""

    def __init__(self, ctx, game_id: str = "", preset_id: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx, self.lib = ctx, ctx.library
        self.gid, self.rec = game_id, (ctx.library.get(game_id) if game_id else None)
        if self.rec is not None:   # a game imported before detection existed: scan it now (and give it Auto)
            from ..core import controls_detect
            if controls_detect.ensure_detected(ctx.library, self.rec):
                self.rec = ctx.library.get(game_id)
        self.mouse_layer = False
        self.dirty = False
        if self.rec is not None:
            self.engine = C.engine_for_system(self.rec.system)
            if not self.engine:
                raise PSPURPError("This game's player has no controls settings.")
            self.preset = None
            a = C.assignment(self.rec)
            m = C.resolve(self.lib, self.rec)
            self.choice = (C.AUTO_ID if a.get("auto") else a.get("preset", "")) if m is not None else ""
            self.m = m if m is not None else self._preset_copy(C.engine_default(self.lib, self.engine))
            title = f"Controls — {self.rec.title}"
        else:
            p = C.find_preset(preset_id, self.lib)
            if p is None:
                raise PSPURPError("That controls preset doesn't exist.")
            self.preset, self.engine, self.m = p, p.engine, p
            self.choice = p.id
            title = f"Controls preset — {p.name}"
        self.read_only = self.rec is None and not self.m.id.startswith(C.USER_PREFIX)
        self.labels = C.labels_for(self.rec) if self.rec is not None else {}
        self.setWindowTitle(title)
        fit_to_screen(self, 1000 if self.rec is None else 1280, 760)
        lay = dialog_layout(self, spacing=10)
        lay.addLayout(dialog_header(title.split(" — ", 1)[-1],
                                    f"{ENGINE_NAMES.get(self.engine, self.engine)} · what each PSP button does"
                                    + (" in this game" if self.rec is not None else " with this preset"), wrap=True))

        row = QHBoxLayout()
        if self.rec is not None:
            row.addWidget(QLabel("Preset:"))
            self.preset_combo = QComboBox()
            self.preset_combo.setMinimumWidth(280)
            row.addWidget(self.preset_combo)
            self._fill_presets()
            self.preset_combo.currentIndexChanged.connect(self._preset_chosen)
        else:
            self.preset_combo = None
            row.addWidget(QLabel("Name:"))
            self.name_edit = QLineEdit(self.m.name)
            self.name_edit.setReadOnly(self.read_only)
            self.name_edit.textEdited.connect(self._touch)
            row.addWidget(self.name_edit, 1)
        self.stick_combo = QComboBox()
        for k, v in STICK_NAMES.items():
            if k:
                self.stick_combo.addItem(v, k)
        self.stick_combo.currentIndexChanged.connect(self._stick_changed)
        row.addWidget(self.stick_combo)
        self.mouse_combo = QComboBox()
        for k, v in MOUSE_NAMES.items():
            if k:
                self.mouse_combo.addItem(v, k)
        self.mouse_combo.currentIndexChanged.connect(self._mouse_changed)
        self.mouse_combo.setVisible(C.has_mouse_layer(self.engine))
        row.addWidget(self.mouse_combo)
        self.layer_check = QCheckBox("Edit the virtual-mouse layer")
        self.layer_check.setToolTip("Actions added while the virtual mouse is on (Select+R): clicks and the wheel.")
        self.layer_check.setVisible(C.has_mouse_layer(self.engine))
        self.layer_check.toggled.connect(self._layer_toggled)
        row.addWidget(self.layer_check)
        row.addStretch(1)
        lay.addLayout(row)

        self.drawing = PspDrawing()
        self.drawing.clicked.connect(self._clicked)
        mid = QHBoxLayout()
        mid.setSpacing(12)
        left = QVBoxLayout()
        left.addWidget(self.drawing, 3)
        mid.addLayout(left, 3)
        self.game_panel = None
        if self.rec is not None:   # the action-centric view: what the game expects, and what sends it now
            self.game_panel = GameControlsPanel(self)
            self.game_panel.bind_requested.connect(self._bind_game_control)
            self.game_panel.row_selected.connect(self._game_row_selected)
            mid.addWidget(self.game_panel, 2)
        lay.addLayout(mid, 3)
        self.note = muted_label("")
        self.note.setWordWrap(True)
        lay.addWidget(self.note)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Button", "Does", "Actions"])
        self.tree.setRootIsDecorated(False)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.itemActivated.connect(lambda it, _c: self._clicked(it.data(0, Qt.ItemDataRole.UserRole) or ""))
        self.tree.itemClicked.connect(lambda it, _c: self.drawing.select(it.data(0, Qt.ItemDataRole.UserRole) or ""))
        self.tree.setColumnWidth(0, 150)
        self.tree.setColumnWidth(1, 200)
        lay.addWidget(self.tree, 2)
        self.public_box = None
        if self.rec is not None:   # controls stage 5: presets other players shared for this itch.io game
            from .public_presets import PublicPresetsBox
            self.public_box = PublicPresetsBox(ctx)
            self.public_box.on_use = self.use_public
            self.public_box.set_game(game_id)
            lay.addWidget(self.public_box)

        side: list[QWidget] = []
        if self.rec is not None:
            self.detect_btn = button("Detect")
            self.detect_btn.setToolTip("Scan the game's code (and its itch.io page) for the keys and buttons it uses.")
            self.detect_btn.clicked.connect(self._detect)
            side.append(self.detect_btn)
            save_as = button("Save as preset…")
            save_as.clicked.connect(self._save_as_preset)
            side.append(save_as)
            self.share_btn = button("Share this preset publicly…", "users")
            if C.can_share_public(self.rec):
                self.share_btn.setToolTip("Let other PSPURP players with this game use these controls (Community)")
            else:
                self.share_btn.setEnabled(False)
                self.share_btn.setToolTip(C.LOCAL_GAME_TIP)
            self.share_btn.clicked.connect(self._share_public)
            side.append(self.share_btn)
        elif self.read_only:
            dup = button("Duplicate to edit")
            dup.clicked.connect(self._duplicate)
            side.append(dup)
        self.save_btn = primary_button("Save")
        self.save_btn.clicked.connect(self._save)
        self.save_btn.setEnabled(not self.read_only)
        lay.addLayout(dialog_footer(self.save_btn, cancel=cancel_button(self), left=side))
        self._refresh()

    # --- data ------------------------------------------------------------------------------------------------
    def _preset_copy(self, pid: str) -> C.Mapping:
        p = (C.find_preset(pid, self.lib, self.engine)
             or C.find_preset(C.engine_default(self.lib, self.engine), self.lib, self.engine))
        m = C._copy(p)
        m.preset, m.id = p.id, ""
        return m

    def _fill_presets(self) -> None:
        cb = self.preset_combo
        cb.blockSignals(True)
        cb.clear()
        d = C.find_preset(C.engine_default(self.lib, self.engine), self.lib, self.engine)
        cb.addItem(f"Player default ({d.name}), no controls file", "")
        if C.auto_mapping(self.lib, self.rec) is not None:
            cb.addItem("Auto (detected from the game)", C.AUTO_ID)
        for p in C.all_presets(self.lib, self.engine):
            cb.addItem(("Built-in: " if not p.id.startswith(C.USER_PREFIX) else "Yours: ") + p.name, p.id)
        i = cb.findData(self.choice)
        cb.setCurrentIndex(max(i, 0))
        cb.blockSignals(False)

    def _preset_chosen(self, _i: int) -> None:
        pid = self.preset_combo.currentData()
        self.choice = pid
        if pid == C.AUTO_ID:
            self.m = C.auto_mapping(self.lib, self.rec)
        else:
            self.m = self._preset_copy(pid or C.engine_default(self.lib, self.engine))
        self._touch()
        self._refresh()

    def _touch(self, *_a) -> None:
        self.dirty = True

    def _key(self, inp: str) -> str:
        return f"mouse.{inp}" if self.mouse_layer else inp

    def shown(self) -> C.Mapping:
        """The mapping as the PSP plays it (Godot, GameMaker: empty buttons keep the game's own map)."""
        return C.shown_mapping(self.lib, self.rec, self.m) if self.rec is not None else self.m

    def _refresh(self) -> None:
        m = self.shown()
        own = {k for k in C.INPUTS if not self.m.inputs.get(k) and m.inputs.get(k)}   # Godot: the game's own map
        dim = C.unused_inputs(m, self.rec) if self.rec is not None else set()
        texts = {}
        for inp in C.INPUTS:
            v = m.inputs.get(self._key(inp), "")
            if self.mouse_layer and not v:
                texts[inp] = "(nothing extra)"
            else:
                texts[inp] = C.value_label(v, self.labels)
        self.drawing.set_state(texts, set() if self.mouse_layer else dim, STICK_NAMES.get(m.stick, m.stick))
        for cb, val in ((self.stick_combo, m.stick), (self.mouse_combo, m.mouse)):
            cb.blockSignals(True)
            cb.setCurrentIndex(max(cb.findData(val or ("analog" if cb is self.stick_combo else "auto")), 0))
            cb.blockSignals(False)
            cb.setEnabled(not self.read_only)
        self.tree.clear()
        for inp in C.INPUTS:
            v = m.inputs.get(self._key(inp), "")
            it = QTreeWidgetItem([INPUT_NAMES[inp] + (" (mouse on)" if self.mouse_layer else ""),
                                  C.action_verb(v, self.labels) or ("not used by the game" if inp in dim and
                                                                    not self.mouse_layer else ""),
                                  (", ".join(C.action_label(a) for a in C.value_actions(v)) or "Nothing")
                                  + ("  (the game's own)" if inp in own and not self.mouse_layer else "")])
            it.setData(0, Qt.ItemDataRole.UserRole, inp)
            if inp in dim and not self.mouse_layer:
                for c in range(3):
                    it.setForeground(c, QColor(theme.tokens().text_muted))
            self.tree.addTopLevelItem(it)
        for combo, does in C.reserved_shortcuts(self.engine):
            it = QTreeWidgetItem([combo, does, "Locked (PSPURP system shortcut)"])
            it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsSelectable & ~Qt.ItemFlag.ItemIsEnabled)
            self.tree.addTopLevelItem(it)
        if self.game_panel is not None:
            self.game_panel.set_rows(C.game_controls(self.lib, self.rec, m), m.stick)
        notes = []
        if self.rec is not None:
            info = C.auto_info(self.rec)
            notes += info.get("notes") or []
            seen = C.seen_unmapped(m, self.rec)
            if seen and self.game_panel is None:
                notes.append("Asked for while playing, but no button sends it: "
                             + ", ".join(C.action_label(a, True) for a in seen)
                             + ". Click a button to give it one (they're at the top of its list).")
            if dim and not self.mouse_layer:
                notes.append("Dimmed buttons do something the game never reads.")
        elif self.read_only:
            notes.append("Built-in presets can't be changed. “Duplicate to edit” makes your own copy.")
        self.note.setText("  ·  ".join(notes))
        self.note.setVisible(bool(notes))

    # --- actions ------------------------------------------------------------------------------------------------
    def _clicked(self, inp: str) -> None:
        if not inp or inp not in C.INPUTS:
            if inp == "STICK" and not self.read_only:
                self.stick_combo.showPopup()
            return
        self.drawing.select(inp)
        if self.read_only:
            return
        seen = C.seen_unmapped(self.m, self.rec) if self.rec is not None else []
        used = C.used_actions(self.rec) if self.rec is not None else []
        dlg = ActionPicker(self.engine, inp, self.shown().inputs.get(self._key(inp), ""), self.labels, seen, self,
                           used=used)
        if run_modal(dlg) == QDialog.DialogCode.Accepted:
            self.bind(inp, dlg.value())

    def bind(self, inp: str, value: str) -> None:
        """Set one button's actions (also used by tests)."""
        key = self._key(inp)
        if self.mouse_layer and value == "none":
            self.m.inputs.pop(key, None)
        else:
            self.m.set(key, value)
        self._mark_custom()
        self._refresh()

    def _mark_custom(self) -> None:
        self._touch()
        if self.preset_combo is not None and self.choice == "":
            # a change to the player default makes it a per-game mapping on the default preset
            self.choice = C.engine_default(self.lib, self.engine)
            self.preset_combo.blockSignals(True)
            self.preset_combo.setCurrentIndex(max(self.preset_combo.findData(self.choice), 0))
            self.preset_combo.blockSignals(False)

    def _game_row_selected(self, row) -> None:
        main = [b for b in row.buttons if not b.startswith("mouse.")]
        self.drawing.select(main[0] if main else "")

    def _bind_game_control(self, row) -> None:
        if self.read_only:
            return
        dlg = BindGameControlDialog(self.engine, row, self.m, self.labels, self)
        if run_modal(dlg) == QDialog.DialogCode.Accepted and dlg.target is not None:
            self.bind_game_control(row, dlg.target, dlg.keep.isChecked())

    def bind_game_control(self, row, target: str, keep: bool = False) -> None:
        """Make a PSP button (or "DPAD", "" = none) send one of the game's controls (also used by tests)."""
        C.bind_game_control(self.m, row, target, keep, base=self.shown())
        self._mark_custom()
        self._refresh()

    def _stick_changed(self, _i: int) -> None:
        self.m.stick = self.stick_combo.currentData()
        self._mark_custom()
        self._refresh()

    def _mouse_changed(self, _i: int) -> None:
        self.m.mouse = self.mouse_combo.currentData()
        self._mark_custom()
        self._refresh()

    def _layer_toggled(self, on: bool) -> None:
        self.mouse_layer = on
        self._refresh()

    def _detect(self) -> None:
        from ..core import controls_detect
        try:
            text = controls_detect.page_text(self.rec.itch_url, self.ctx.itch_http) if self.rec.itch_url else None
            controls_detect.detect_game(self.lib, self.rec, text)
        except (OSError, ValueError) as e:
            show_error(self, "The game couldn't be scanned.", str(e))
            return
        self.rec = self.lib.get(self.gid)
        self.labels = C.labels_for(self.rec)
        if C.auto_mapping(self.lib, self.rec) is not None:
            self.choice = C.AUTO_ID
            self.m = C.auto_mapping(self.lib, self.rec)
            self._touch()
        self._fill_presets()
        self._refresh()

    def _save_as_preset(self) -> None:
        name = ask_text(self, "Save as preset", "Name for the new preset:", text=f"{self.rec.title} controls",
                        ok="Save")
        if not name:
            return
        m = C._copy(self.m)
        m.id, m.name, m.engine = "", name, self.engine
        p = C.add_user_preset(self.lib, m)
        self.choice = p.id
        self._fill_presets()
        self._touch()

    def use_public(self, p) -> bool:
        """"Use this" on a community preset: it becomes this game's controls right away (saved)."""
        C.use_public(self.lib, self.gid, self.engine, p.controls)
        self.rec = self.lib.get(self.gid)
        self.m = C.resolve(self.lib, self.rec)
        self.choice = C.assignment(self.rec).get("preset", "")
        self._fill_presets()
        self.dirty = False
        self.ctx.library_changed.emit()
        self._refresh()
        return True

    def _share_public(self) -> None:
        from .public_presets import SharePresetDialog
        dlg = SharePresetDialog(self.ctx, self.gid, self.m, self)
        if run_modal(dlg) == QDialog.DialogCode.Accepted and self.public_box is not None:
            self.public_box.set_game(self.gid, fresh=True)

    def _duplicate(self) -> None:
        p = C.duplicate_preset(self.lib, self.m.id, engine=self.engine)
        self.ctx.library_changed.emit()
        self.accept()
        run_modal(ControlsEditorDialog(self.ctx, preset_id=p.id, parent=self.parentWidget()))

    def save(self) -> None:
        if self.rec is not None:
            if self.choice == "":
                C.set_assignment(self.lib, self.gid, "")
            elif self.choice == C.AUTO_ID:
                C.set_mapping(self.lib, self.gid, self.m, self.m.preset)
                rec = self.lib.get(self.gid)
                rec.controls["auto"] = True
                self.lib.save()
            else:
                C.set_mapping(self.lib, self.gid, self.m, self.choice)
        else:
            self.m.name = self.name_edit.text().strip() or self.m.name
            C.update_user_preset(self.lib, self.m)
        self.dirty = False
        self.ctx.library_changed.emit()

    def reject(self) -> None:
        """Cancel, Esc and the window's close button: unsaved changes are only dropped after asking."""
        if self.dirty and not self.read_only and not confirm(
                self, "Discard your changes?", "The changes to these controls haven't been saved.",
                "Discard changes", destructive=True):
            return
        super().reject()

    def _save(self) -> None:
        try:
            self.save()
        except (OSError, PSPURPError) as e:
            show_error(self, "The controls couldn't be saved.", str(e))
            return
        self.accept()


# ---- presets panel (Settings) -------------------------------------------------------------------------------------
class PresetsPanel(QWidget):
    """Built-in presets (read-only), your presets (edit, rename, delete, assign), per-game controls."""

    def __init__(self, ctx, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        top = QHBoxLayout()
        top.addWidget(QLabel("Player:"))
        self.engine = QComboBox()
        self.engine.addItem("All players", "")
        for k, v in ENGINE_NAMES.items():
            self.engine.addItem(v, k)
        self.engine.currentIndexChanged.connect(self.reload)
        top.addWidget(self.engine)
        top.addStretch(1)
        lay.addLayout(top)
        # EasyRPG's global buttons (they were a card of their own in Settings): RPG Maker games without their own
        # controls play with this preset; the sync writes it into EasyRPG's config.ini
        self.default_box = QWidget()
        dl = QVBoxLayout(self.default_box)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(4)
        drow = QHBoxLayout()
        drow.addWidget(QLabel("RPG Maker default:"))
        self.easyrpg_default = QComboBox()
        self.easyrpg_default.setObjectName("EasyrpgDefault")
        self.easyrpg_default.activated.connect(self._default_chosen)
        drow.addWidget(self.easyrpg_default)
        drow.addStretch(1)
        dl.addLayout(drow)
        dl.addWidget(muted_label("The buttons of every RPG Maker (EasyRPG) game without its own controls. Written "
                                 "to the memory stick at the next sync; buttons changed in EasyRPG's own settings "
                                 "on the PSP come back as a preset of yours."))
        lay.addWidget(self.default_box)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Preset", "Player", "Used by"])
        hdr = self.tree.header()
        hdr.setStretchLastSection(False)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.setColumnWidth(1, 150)
        self.tree.setColumnWidth(2, 170)
        self.tree.setMinimumHeight(260)
        self.tree.itemActivated.connect(lambda *_: self._open())
        self.tree.itemSelectionChanged.connect(self._sel_changed)
        lay.addWidget(self.tree)
        row = QHBoxLayout()
        self.open_btn = button("Open", "edit")
        self.open_btn.clicked.connect(self._open)
        self.new_btn = button("New…", "plus")
        self.new_btn.clicked.connect(self._new)
        self.dup_btn = button("Duplicate")
        self.dup_btn.clicked.connect(self._dup)
        self.rename_btn = button("Rename…")
        self.rename_btn.clicked.connect(self._rename)
        self.delete_btn = button("Delete", "trash", kind="Danger")
        self.delete_btn.clicked.connect(self._delete)
        self.assign_btn = button("Use for games…")
        self.assign_btn.clicked.connect(self._assign)
        # two rows: six buttons in one row made Settings scroll sideways at the minimum window size
        row2 = QHBoxLayout()
        for r, btns in ((row, (self.open_btn, self.new_btn, self.assign_btn)),
                        (row2, (self.dup_btn, self.rename_btn, self.delete_btn))):
            for b in btns:
                r.addWidget(b)
            r.addStretch(1)
            lay.addLayout(r)
        ctx.library_changed.connect(self.reload)
        if hasattr(ctx, "card_changed"):
            ctx.card_changed.connect(self._card_changed)   # bound slot: no lambda keeps the panel alive
        self._take_in_card()
        self.reload()

    def _take_in_card(self) -> bool:
        """RPG Maker buttons saved on the connected stick (the old Settings card, EasyRPG's own menu) become the
        EasyRPG default, so they keep working once the app writes the default there."""
        card = getattr(self.ctx, "card", None)
        if card is None or self.ctx.library is None:
            return False
        try:
            return bool(C.take_in_easyrpg_buttons(self.ctx.library, card.root,
                                                  f"RPG Maker buttons ({card.label})" if card.label else
                                                  C.TAKEN_IN_NAME))
        except (OSError, PSPURPError):
            return False

    def _card_changed(self, *_a) -> None:
        if self._take_in_card():
            self.ctx.library_changed.emit()     # the new preset shows here and in the games' controls

    def _fill_default(self) -> None:
        cb, lib = self.easyrpg_default, self.ctx.library
        cur = C.engine_default(lib, "easyrpg")
        cb.blockSignals(True)
        cb.clear()
        for p in C.all_presets(lib, "easyrpg"):
            cb.addItem(("Built-in: " if not p.id.startswith(C.USER_PREFIX) else "Yours: ") + p.name, p.id)
        cb.setCurrentIndex(max(cb.findData(cur), 0))
        cb.blockSignals(False)

    def _default_chosen(self, _i: int) -> None:
        pid = self.easyrpg_default.currentData()
        if not pid or pid == C.engine_default(self.ctx.library, "easyrpg"):
            return
        try:
            C.set_engine_default(self.ctx.library, "easyrpg", pid)
        except (OSError, PSPURPError) as e:
            show_error(self, "The RPG Maker default couldn't be changed.", str(e))
        self.reload()

    def reload(self) -> None:
        lib = self.ctx.library
        eng = self.engine.currentData() or ""
        self.default_box.setVisible(eng in ("", "easyrpg"))
        self._fill_default()
        default_id = C.engine_default(lib, "easyrpg")
        keep = self._current()    # library_changed fires for any game edit: keep the row the user picked
        self.tree.clear()
        use: dict[str, int] = {}
        for rec in lib.games():
            pid = C.assignment(rec).get("preset")
            if pid:
                use[pid] = use.get(pid, 0) + 1
        groups = (("Built-in (read-only)", [p for p in C.builtin_presets() if not eng or p.engine == eng]),
                  ("Your presets", [p for p in C.user_presets(lib) if not eng or p.engine == eng]))
        for title, items in groups:
            g = QTreeWidgetItem([title, "", ""])
            g.setFlags(g.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            self.tree.addTopLevelItem(g)
            for p in items:
                n = use.get(p.id, 0)
                used = [plural(n, "game")] if n else []
                if p.id == default_id:
                    used.insert(0, "RPG Maker default")
                it = QTreeWidgetItem([p.name, ENGINE_NAMES.get(p.engine, p.engine), " · ".join(used)])
                it.setData(0, Qt.ItemDataRole.UserRole, ("preset", p.id))
                g.addChild(it)
            g.setExpanded(True)
        g = QTreeWidgetItem(["Per-game controls", "", ""])
        g.setFlags(g.flags() & ~Qt.ItemFlag.ItemIsSelectable)
        self.tree.addTopLevelItem(g)
        for rec in C.games_with_controls(lib, eng):
            a = C.assignment(rec)
            base = C.find_preset(a["preset"], lib)
            what = "Auto" if a.get("auto") else (base.name if base else a["preset"])
            ov = a.get("overrides") or {}
            # under "Used by" a game row says what it *uses* ("uses Auto"), so it isn't read as a count of games
            it = QTreeWidgetItem([rec.title, ENGINE_NAMES.get(C.engine_for_system(rec.system), ""),
                                  "uses " + what + (f" + {plural(len(ov), 'change')}" if ov and not a.get("auto") else "")])
            it.setData(0, Qt.ItemDataRole.UserRole, ("game", rec.id))
            g.addChild(it)
        g.setExpanded(True)
        if keep[0]:
            for i in range(self.tree.topLevelItemCount()):
                grp = self.tree.topLevelItem(i)
                hit = next((grp.child(j) for j in range(grp.childCount())
                            if tuple(grp.child(j).data(0, Qt.ItemDataRole.UserRole) or ()) == keep), None)
                if hit is not None:
                    self.tree.setCurrentItem(hit)
                    break
        self._sel_changed()

    def _current(self) -> tuple[str, str]:
        it = self.tree.currentItem()
        d = it.data(0, Qt.ItemDataRole.UserRole) if it is not None else None
        return tuple(d) if d else ("", "")

    def _sel_changed(self) -> None:
        kind, ident = self._current()
        user = kind == "preset" and ident.startswith(C.USER_PREFIX)
        self.open_btn.setEnabled(bool(kind))
        self.dup_btn.setEnabled(kind == "preset")
        self.rename_btn.setEnabled(user)
        self.delete_btn.setEnabled(user)
        self.assign_btn.setEnabled(kind == "preset")

    def _open(self) -> None:
        kind, ident = self._current()
        try:
            if kind == "preset":
                run_modal(ControlsEditorDialog(self.ctx, preset_id=ident, parent=self))
            elif kind == "game":
                run_modal(ControlsEditorDialog(self.ctx, game_id=ident, parent=self))
        except PSPURPError as e:
            show_error(self, str(e))
        self.reload()

    def _new(self) -> None:
        names = list(ENGINE_NAMES.values())
        cur = self.engine.currentData()
        name, ok = QInputDialog.getItem(self, "New preset", "Which player is it for?", names,
                                        names.index(ENGINE_NAMES[cur]) if cur else 0, False)
        if not ok:
            return
        eng = next(k for k, v in ENGINE_NAMES.items() if v == name)
        title = ask_text(self, "New preset", "Name:", text=f"My {name} controls", ok="Create")
        if not title:
            return
        p = C.duplicate_preset(self.ctx.library, C.DEFAULT_PRESET[eng], title, eng)
        self.ctx.library_changed.emit()
        run_modal(ControlsEditorDialog(self.ctx, preset_id=p.id, parent=self))
        self.reload()

    def _dup(self) -> None:
        _k, ident = self._current()
        p = C.duplicate_preset(self.ctx.library, ident)
        self.ctx.library_changed.emit()
        run_modal(ControlsEditorDialog(self.ctx, preset_id=p.id, parent=self))
        self.reload()

    def _rename(self) -> None:
        _k, ident = self._current()
        p = C.find_preset(ident, self.ctx.library)
        name = ask_text(self, "Rename preset", "Name:", text=p.name if p else "", ok="Rename")
        if name:
            C.rename_user_preset(self.ctx.library, ident, name)
            self.ctx.library_changed.emit()

    def _delete(self) -> None:
        _k, ident = self._current()
        p = C.find_preset(ident, self.ctx.library)
        if p is None or not confirm(self, f"Delete “{p.name}”?", "Games that use it keep their buttons as their own "
                                    "per-game controls.", "Delete", destructive=True):
            return
        C.delete_user_preset(self.ctx.library, ident)
        self.ctx.library_changed.emit()

    def _assign(self) -> None:
        _k, ident = self._current()
        p = C.find_preset(ident, self.ctx.library)
        if p is None:
            return
        dlg = AssignGamesDialog(self.ctx, p, self)
        if run_modal(dlg) == QDialog.DialogCode.Accepted:
            dlg.apply()
            self.ctx.library_changed.emit()


class AssignGamesDialog(QDialog):
    """Tick the games that use a preset (unticking a game gives it back its player's default)."""

    def __init__(self, ctx, preset: C.Mapping, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx, self.preset = ctx, preset
        self.setWindowTitle(f"Use “{preset.name}” for…")
        self.resize(420, 480)
        lay = dialog_layout(self)
        lay.addLayout(dialog_header(f"Use “{preset.name}” for…",
                                    f"{ENGINE_NAMES.get(preset.engine, preset.engine)} games. Per-game changes of a "
                                    "ticked game are replaced by the preset.", wrap=True))
        self.list = QListWidget()
        self.before: set[str] = set()
        for rec in C.games_for_engine(ctx.library, preset.engine):
            it = QListWidgetItem(rec.title)
            it.setData(Qt.ItemDataRole.UserRole, rec.id)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            on = C.assignment(rec).get("preset") == preset.id
            if on:
                self.before.add(rec.id)
            it.setCheckState(Qt.CheckState.Checked if on else Qt.CheckState.Unchecked)
            self.list.addItem(it)
        if not self.list.count():
            lay.addWidget(muted_label("No games for this player in the library yet."))
        lay.addWidget(self.list, 1)
        ok = primary_button("Apply")
        ok.clicked.connect(self.accept)
        lay.addLayout(dialog_footer(ok, cancel=cancel_button(self)))

    def apply(self) -> None:
        lib = self.ctx.library
        for i in range(self.list.count()):
            it = self.list.item(i)
            gid = it.data(Qt.ItemDataRole.UserRole)
            on = it.checkState() == Qt.CheckState.Checked
            if on:
                C.set_assignment(lib, gid, self.preset.id)
            elif gid in self.before:
                C.set_assignment(lib, gid, "")
