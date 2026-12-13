"""Public per-game controls presets (controls stage 5, Community backend ``/presets``).

* :class:`PublicPresetsBox` — "Community controls" for one library game: the presets other players shared for it,
  most used first, with a preview on the PSP drawing and "Use this" (copies it into the game's per-game controls
  and tells the server once). Shown in the controls editor and in Discover after a game was added. It hides itself
  when the game isn't an itch.io game, when there's no network, or (``hide_empty``) when nobody shared one yet.
* :class:`SharePresetDialog` — "Share this preset publicly…" from the controls editor; shows exactly what goes out.
* :class:`MySharedPresets` — Settings → Controls presets: your shared presets (update from the game, unshare).
Nothing is ever applied automatically: the game's Auto / default preset stays until "Use this" is clicked.
"""
from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QDialog, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit, QTreeWidget, QTreeWidgetItem,
                               QVBoxLayout, QWidget)

from ..core import controls as C
from ..core.community import PublicPreset
from .community_page import _api, _bg, _ensure_me
from .widgets import button, confirm, muted_label, primary_button, section_label, show_error
from .widgets import dialog_layout, run_modal


def _engine_names() -> dict:
    from .controls_editor import ENGINE_NAMES
    return ENGINE_NAMES


def preview_texts(m: C.Mapping, labels: Optional[dict] = None) -> dict[str, str]:
    return {inp: C.value_label(m.inputs.get(inp, ""), labels) for inp in C.INPUTS}


def ping_used(ctx, preset_id: str, owner: QWidget) -> None:
    """Count the use on the server (once per account). Silent: signed out or offline just doesn't count."""
    if not ctx.itch_token:
        return

    def work():
        _ensure_me(ctx)
        return _api(ctx).preset_used(preset_id)
    _bg(owner, work, lambda _n: None, lambda _m: None)


class PresetPreviewDialog(QDialog):
    """A shared preset on the PSP drawing, with "Use this"."""

    def __init__(self, p: PublicPreset, labels: Optional[dict] = None, parent: QWidget | None = None,
                 can_use: bool = True) -> None:
        super().__init__(parent)
        from .controls_editor import STICK_NAMES, PspDrawing
        self.setWindowTitle(f"Community preset — {p.name}")
        self.resize(940, 470)
        lay = dialog_layout(self)
        lay.addWidget(section_label(p.name))
        lay.addWidget(muted_label(f"by {p.author_name or 'a PSPURP player'} · {p.used_text}"
                                  + (f" · {p.description}" if p.description else "")))
        m = C.from_public(p.engine, p.controls, p.name)
        self.drawing = PspDrawing()
        self.drawing.setCursor(Qt.CursorShape.ArrowCursor)
        self.drawing.set_state(preview_texts(m, labels), set(), STICK_NAMES.get(m.stick, m.stick or "Player default"))
        lay.addWidget(self.drawing, 1)
        mouse = [f"{k[6:].title()}: {C.value_label(v)}" for k, v in m.ordered_inputs() if k.startswith("mouse.")]
        if mouse:
            lay.addWidget(muted_label("With the virtual mouse on: " + " · ".join(mouse)))
        foot = QHBoxLayout()
        foot.addStretch(1)
        close = button("Close")
        close.clicked.connect(self.reject)
        foot.addWidget(close)
        self.use_btn = primary_button("Use this")
        self.use_btn.setVisible(can_use)
        self.use_btn.clicked.connect(self.accept)
        foot.addWidget(self.use_btn)
        lay.addLayout(foot)


class PublicPresetsBox(QWidget):
    """Shared presets for one game. ``used`` fires with the preset after it was copied into the game."""
    used = Signal(object)

    def __init__(self, ctx, game_id: str = "", hide_empty: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx, self.gid, self.hide_empty = ctx, "", hide_empty
        self.items: list[PublicPreset] = []
        self.on_use: Optional[Callable[[PublicPreset], bool]] = None   # editor: apply it itself; False = cancelled
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        head = QHBoxLayout()
        self.title = QLabel("<b>Community controls</b>")
        head.addWidget(self.title)
        head.addStretch(1)
        lay.addLayout(head)
        self.note = muted_label("")
        lay.addWidget(self.note)
        self.rows = QVBoxLayout()
        self.rows.setSpacing(4)
        lay.addLayout(self.rows)
        self.hide()
        if game_id:
            self.set_game(game_id)

    def set_game(self, game_id: str, fresh: bool = False) -> None:
        """Load the shared presets of a library game (hidden for local games / no controls engine)."""
        if game_id == self.gid and not fresh:
            return
        self.gid = game_id
        self._clear()
        self.hide()
        try:
            rec = self.ctx.library.get(game_id) if game_id else None
        except C.PSPURPError:
            rec = None
        if rec is None or not C.can_share_public(rec):
            return
        gid, url = C.itch_key(rec)
        engine = C.engine_for_system(rec.system)
        want = game_id

        def done(items: list[PublicPreset]) -> None:
            if want != self.gid:
                return
            self.items = items
            self._fill()

        _bg(self, lambda: _api(self.ctx).game_presets(gid, url, engine, fresh=fresh), done, lambda _m: self.hide())

    def _clear(self) -> None:
        while self.rows.count():
            w = self.rows.takeAt(0).widget()
            if w is not None:
                w.deleteLater()

    def _fill(self) -> None:
        self._clear()
        if not self.items:
            self.note.setText("No one has shared controls for this game yet. Share yours from the game's "
                              "Controls editor.")
            self.setVisible(not self.hide_empty)
            return
        self.note.setText("Presets other players shared for this game, most used first. Nothing changes until you "
                          "pick one.")
        for p in self.items[:5]:
            self.rows.addWidget(self._row(p))
        self.show()

    def _row(self, p: PublicPreset) -> QWidget:
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        text = QLabel(f"<b>{_esc(p.name)}</b> · by {_esc(p.author_name or 'a player')}"
                      f"{' (you)' if p.mine else ''} · {p.used_text}" + (" · hidden" if p.hidden else ""))
        text.setToolTip(p.description or p.name)
        text.setWordWrap(True)
        h.addWidget(text, 1)
        prev = button("Preview")
        prev.clicked.connect(lambda: self.preview(p))
        h.addWidget(prev)
        use = button("Use this")
        use.clicked.connect(lambda: self.use(p))
        h.addWidget(use)
        return w

    def preview(self, p: PublicPreset) -> None:
        rec = self.ctx.library.get(self.gid)
        dlg = PresetPreviewDialog(p, C.labels_for(rec), self)
        if run_modal(dlg) == QDialog.DialogCode.Accepted:
            self.use(p)

    def use(self, p: PublicPreset) -> None:
        """Copy it into the game's per-game controls, then count the use."""
        try:
            if self.on_use is not None:
                if not self.on_use(p):
                    return
            else:
                C.use_public(self.ctx.library, self.gid, p.engine, p.controls)
                self.ctx.library_changed.emit()
        except (OSError, C.PSPURPError) as e:
            show_error(self, "The preset couldn't be used.", str(e))
            return
        ping_used(self.ctx, p.id, self)
        self.note.setText(f"Using “{p.name}” for this game now (change it any time in Controls).")
        self.used.emit(p)


def _esc(s: str) -> str:
    import html
    return html.escape(s)


def shared_lines(rec, m: C.Mapping) -> list[str]:
    """What "Share this preset publicly" sends, in plain words (shown before sharing)."""
    gid, url = C.itch_key(rec)
    pub = C.to_public(m)
    lines = [f"Game: {rec.title} ({url or f'itch.io game {gid}'})",
             f"Player: {_engine_names().get(C.engine_for_system(rec.system), '')}"]
    if pub["stick"]:
        lines.append(f"Stick: {pub['stick']}")
    if pub["mouse"]:
        lines.append(f"Virtual mouse: {pub['mouse']}")
    lines += [f"{k}: {v}" for k, v in pub["inputs"].items()]
    return lines


class SharePresetDialog(QDialog):
    """Name + description + the exact preview of what is shared; publishes on a worker thread."""

    def __init__(self, ctx, game_id: str, m: C.Mapping, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx, self.gid = ctx, game_id
        self.rec = ctx.library.get(game_id)
        self.m = m
        self.preset_id = ""
        self.setWindowTitle("Share this preset publicly")
        self.resize(560, 560)
        lay = dialog_layout(self)
        lay.addWidget(section_label(f"Share your controls for {self.rec.title}"))
        lay.addWidget(muted_label("Other PSPURP players who have this game will see it under “Community controls” "
                                  "with your itch.io username. You can update or unshare it in Settings › Controls "
                                  "presets."))
        lay.addWidget(QLabel("Name:"))
        self.name = QLineEdit(m.name if m.name and m.name != "Auto (detected)" else f"{self.rec.title} controls")
        self.name.setMaxLength(60)
        lay.addWidget(self.name)
        lay.addWidget(QLabel("Description (optional):"))
        self.desc = QPlainTextEdit()
        self.desc.setPlaceholderText("e.g. Cross jumps, Square dashes; stick moves the mouse in menus")
        self.desc.setMaximumHeight(80)
        lay.addWidget(self.desc)
        lay.addWidget(QLabel("What will be shared:"))
        self.preview = QPlainTextEdit("\n".join(shared_lines(self.rec, m)))
        self.preview.setReadOnly(True)
        lay.addWidget(self.preview, 1)
        self.status = muted_label("")
        lay.addWidget(self.status)
        from .membership import MembershipPrompt
        self.member = MembershipPrompt(ctx, "share presets", known_only=True)   # the missing step, done here
        lay.addWidget(self.member)
        foot = QHBoxLayout()
        foot.addStretch(1)
        cancel = button("Cancel")
        cancel.clicked.connect(self.reject)
        foot.addWidget(cancel)
        self.share_btn = primary_button("Share publicly")
        self.share_btn.clicked.connect(self.share)
        foot.addWidget(self.share_btn)
        lay.addLayout(foot)
        ctx.itch_changed.connect(self._member_changed)
        ctx.community_changed.connect(self._member_changed)
        self._member_changed()

    def _member_changed(self) -> None:
        """Share is on once signed in to itch.io; joining is asked for when the server says we aren't a member."""
        from .membership import JOIN
        step = self.member.step()
        self.share_btn.setEnabled(step in ("", JOIN) and bool(self.ctx.itch_token)
                                  and not getattr(self.ctx, "community_joining", False))

    def share(self) -> None:
        name = self.name.text().strip()
        if not name:
            self.status.setText("Give the preset a name.")
            return
        desc = self.desc.toPlainText().strip()[:500]
        gid, url = C.itch_key(self.rec)
        engine = C.engine_for_system(self.rec.system)
        payload = C.to_public(self.m)
        self.share_btn.setEnabled(False)
        self.status.setText("Sharing…")

        def work():
            me = _ensure_me(self.ctx)
            if not me.joined:
                from ..core.community import CommunityError
                raise CommunityError("Join the community to share presets, then share again.")
            return _api(self.ctx).publish_preset(gid, url, engine, name, desc, payload)

        def done(pid: str) -> None:
            self.preset_id = pid
            self.accept()

        def fail(msg: str) -> None:
            self.share_btn.setEnabled(True)
            self.member.refresh()       # the server said we aren't a member: the Join button shows
            self.status.setText("" if self.member.step() else msg)
        _bg(self, work, done, fail)


class MySharedPresets(QWidget):
    """Settings → Controls presets → "My shared presets": update from the game's current controls, or unshare."""

    def __init__(self, ctx, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.items: list[PublicPreset] = []
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        self.note = muted_label("")
        lay.addWidget(self.note)
        from .membership import MembershipPrompt
        self.member = MembershipPrompt(ctx, "share presets", known_only=True)
        lay.addWidget(self.member)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Shared preset", "Game", "Used by"])
        self.tree.setRootIsDecorated(False)
        self.tree.setColumnWidth(0, 240)
        self.tree.setColumnWidth(1, 220)
        self.tree.setMinimumHeight(120)
        self.tree.itemSelectionChanged.connect(self._sel)
        lay.addWidget(self.tree)
        row = QHBoxLayout()
        self.refresh_btn = button("Refresh", "sync")
        self.refresh_btn.clicked.connect(self.reload)
        self.update_btn = button("Update from the game")
        self.update_btn.setToolTip("Replace the shared controls with the game's current controls on this PC")
        self.update_btn.clicked.connect(self._update)
        self.unshare_btn = button("Unshare", "trash", kind="Danger")
        self.unshare_btn.clicked.connect(self._unshare)
        for b in (self.refresh_btn, self.update_btn, self.unshare_btn):
            row.addWidget(b)
        row.addStretch(1)
        lay.addLayout(row)
        self._loaded = False
        self._gen = 0              # a reload's answer counts only if no newer reload started meanwhile
        self._sel()
        self._set_note()
        ctx.itch_changed.connect(self._itch_changed)   # the itch.io sign-in bar is on the same Settings page

    def _itch_changed(self) -> None:
        if self._loaded:
            self.reload()

    def showEvent(self, e) -> None:  # noqa: N802
        super().showEvent(e)
        if not self._loaded:
            self.reload()

    def _set_note(self, text: str = "") -> None:
        self.note.setText(text or "Controls you shared with other players (from a game's Controls editor › "
                          "“Share this preset publicly…”).")

    def reload(self) -> None:
        self._loaded = True
        self._gen += 1
        gen = self._gen
        if not self.ctx.itch_token:
            self.items = []
            self.tree.clear()
            self._sel()
            self._set_note()
            self.member.refresh()     # "Sign in to itch.io and join the community to share presets." + its button
            return

        def work():
            _ensure_me(self.ctx)
            return _api(self.ctx).my_presets()

        def done(items: list[PublicPreset]) -> None:
            if gen != self._gen:   # signed out / in again meanwhile
                return
            self.member.refresh()   # the server told who we are: a non-member sees the Join line
            self.items = items
            self.tree.clear()
            for p in items:
                rec = self._local_game(p)
                it = QTreeWidgetItem([p.name + (" (hidden by the admin)" if p.hidden else ""),
                                      rec.title if rec else (p.itch_url or f"itch.io game {p.itch_game_id}"),
                                      p.used_text])
                it.setData(0, Qt.ItemDataRole.UserRole, p.id)
                self.tree.addTopLevelItem(it)
            self._set_note("" if items else "You haven't shared any controls yet.")
            self._sel()
        _bg(self, work, done, lambda m: gen == self._gen and self._set_note(m))

    def _local_game(self, p: PublicPreset):
        for rec in self.ctx.library.games():
            gid, url = C.itch_key(rec)
            if (p.itch_game_id and gid == p.itch_game_id) or (p.itch_url and url == p.itch_url):
                return rec
        return None

    def _current(self) -> Optional[PublicPreset]:
        it = self.tree.currentItem()
        pid = it.data(0, Qt.ItemDataRole.UserRole) if it is not None else None
        return next((p for p in self.items if p.id == pid), None)

    def _sel(self) -> None:
        p = self._current()
        self.update_btn.setEnabled(bool(p and self._local_game(p)))
        self.unshare_btn.setEnabled(p is not None)

    def _update(self) -> None:
        p = self._current()
        rec = self._local_game(p) if p else None
        if rec is None:
            return
        m = C.resolve(self.ctx.library, rec) or C.auto_mapping(self.ctx.library, rec)
        if m is None:
            show_error(self, "This game has no controls of its own on this PC to share.")
            return
        if not confirm(self, "Update the shared preset?", f"“{p.name}” will get the controls {rec.title} has on "
                       "this PC now.", "Update"):
            return
        _bg(self, lambda: _api(self.ctx).update_preset(p.id, controls=C.to_public(m)), lambda _r: self.reload(),
            lambda msg: self._set_note(msg))

    def _unshare(self) -> None:
        p = self._current()
        if p is None or not confirm(self, "Unshare this preset?", f"“{p.name}” won't be shown to other players any "
                                    "more. Your controls on this PC stay as they are.", "Unshare", destructive=True):
            return
        _bg(self, lambda: _api(self.ctx).unshare_preset(p.id), lambda _r: self.reload(), lambda msg: self._set_note(msg))
