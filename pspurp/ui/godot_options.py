"""Per-game options of a Godot game (game page › Godot options…): how the picture is scaled and filtered (gdrt.ini,
read by the PSP player at load: no reconvert) and the texture budget (a convert-time option: reconverts in the
background). Storage: core/godot_convert.read_options / write_options."""
from __future__ import annotations

from typing import Optional

from PySide6.QtWidgets import QComboBox, QDialog, QGridLayout, QLabel, QWidget

from ..core import godot_convert as GC
from ..core.errors import PSPURPError
from .widgets import cancel_button, dialog_footer, dialog_header, dialog_layout, edge_note, muted_label, primary_button

SCALE_NAMES = {"pixel": "Pixel art (sharp, whole steps)", "smooth": "Smooth (scaled to the screen)"}
FIT_NAMES = {"auto": "Automatic", "fit": "Fit the screen (keep the shape)", "integer": "Whole-number zoom only",
             "crop": "Fill the screen (cut the edges)"}
FILTER_NAMES = {"nearest": "Sharp (nearest)", "linear": "Soft (linear)"}


def budget_name(mb: int, built: int) -> str:
    tail = {GC.BUDGETS[0]: "least memory", GC.BUDGETS[-1]: "sharpest, may run out of memory"}.get(mb, "")
    return f"{mb} MB" + (f" ({tail})" if tail else "") + (" · this build" if mb == built else "")


class GodotOptionsDialog(QDialog):
    """``saved``: (gdrt.ini changed, a reconvert is needed) after Save, else None."""

    def __init__(self, ctx, game_id: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.ctx, self.gid = ctx, game_id
        self.rec = ctx.library.get(game_id)
        self.gdir = ctx.library.game_dir(game_id)
        self.saved: Optional[tuple[bool, bool]] = None
        info = GC.read_info(self.gdir)
        self.built = GC.built_budget(info) or GC.default_budget(self.gdir)
        cur = GC.read_options(self.gdir)
        self.setWindowTitle("Godot options")
        self.setMinimumWidth(520)
        lay = dialog_layout(self)
        lay.addLayout(dialog_header(f"Godot options — {self.rec.title}",
                                    "How this game looks on the PSP. “Game's own” keeps what the game asks for.",
                                    wrap=True))
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)
        game = self._game_words(info)
        self.scale = self._combo(GC.SCALE_MODES, SCALE_NAMES, cur["scale_mode"], game.get("scale_mode", ""))
        self.fit = self._combo(GC.SCREEN_FITS, FIT_NAMES, cur["screen_fit"], game.get("screen_fit", ""))
        self.filter = self._combo(GC.FILTERS, FILTER_NAMES, cur["filter"], game.get("filter", ""))
        self.budget = QComboBox()
        for mb in GC.BUDGETS:
            self.budget.addItem(budget_name(mb, self.built), mb)
        # the budget the next conversion uses (a build at an older default shows the new default: it moves there)
        self.budget.setCurrentIndex(max(self.budget.findData(GC.wanted_budget(self.gdir)), 0))
        rows = (("Scaling", self.scale), ("Screen fit", self.fit), ("Texture filter", self.filter),
                ("Texture budget", self.budget))
        for i, (text, w) in enumerate(rows):
            grid.addWidget(QLabel(text), i, 0)
            grid.addWidget(w, i, 1)
        grid.setColumnStretch(1, 1)
        lay.addLayout(grid)
        lay.addWidget(muted_label("Scaling, fit and filter apply the next time the game is synced. The texture budget "
                                  "is how much picture memory the conversion may use: a bigger one keeps more "
                                  "pictures sharp but leaves less room for the game."))
        self.note = edge_note("info", "")
        lay.addWidget(self.note)
        self.budget.currentIndexChanged.connect(self._update_note)
        self._update_note()
        self.save_btn = primary_button("Save")
        self.save_btn.clicked.connect(self.save)
        lay.addLayout(dialog_footer(self.save_btn, cancel=cancel_button(self)))

    @staticmethod
    def _game_words(info: dict) -> dict:
        """What the conversion picked (godot.json): shown on the "Game's own" entry."""
        out = {}
        for key, names, src in (("scale_mode", SCALE_NAMES, "scale_mode"), ("screen_fit", FIT_NAMES, "screen_fit"),
                                ("filter", FILTER_NAMES, "tex_filter")):
            v = str(info.get(src) or "")
            if v in names:
                out[key] = names[v].split(" (")[0]
        return out

    @staticmethod
    def _combo(values, names: dict, cur: str, game: str) -> QComboBox:
        cb = QComboBox()
        for v in values:
            cb.addItem((f"Game's own ({game})" if game else "Game's own") if not v else names.get(v, v), v)
        cb.setCurrentIndex(max(cb.findData(cur), 0))
        return cb

    def _update_note(self, *_a) -> None:
        mb = self.budget.currentData()
        self.note.setVisible(mb != self.built)
        self.note.label.setText(f"Saving converts the game again for a {mb} MB texture budget, in the background. "
                                f"Big games take a few minutes." if mb != self.built else "")

    def options(self) -> dict:
        return {"scale_mode": self.scale.currentData(), "screen_fit": self.fit.currentData(),
                "filter": self.filter.currentData(), "budget_mb": self.budget.currentData()}

    def save(self) -> None:
        """Write the options; refresh the game's file list (gdrt.ini goes with the next sync) and queue the
        reconvert a budget change needs. Also used by tests."""
        opts = self.options()
        if opts["budget_mb"] == GC.default_budget(self.gdir) and not GC.read_options(self.gdir)["budget_mb"]:
            opts["budget_mb"] = 0          # the default, never picked: stays unpinned (follows later default changes)
        try:
            ini, rebuild = GC.write_options(self.gdir, opts)
        except (OSError, ValueError) as e:
            from .widgets import show_error
            show_error(self, "The options couldn't be saved.", str(e))
            return
        lib = self.ctx.library
        if ini:
            try:
                lib.refresh(self.gid)
            except (OSError, PSPURPError):
                pass
            self.ctx.library_changed.emit()
        rq = getattr(self.ctx, "rebuilds", None)
        if rebuild and rq is not None:
            rq.enqueue([self.gid])
        self.saved = (ini, rebuild)
        self.accept()
