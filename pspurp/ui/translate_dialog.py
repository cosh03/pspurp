"""Translate a game: pick a language and a way to pay → estimate → progress with live cost → done.

Everything runs on a worker ``Job``; the model provider is wrapped so the dialog can show what the run
costs while it goes and which stage it is in. ``provider_factory`` lets tests plug a fake model in.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QStackedWidget,
                               QVBoxLayout, QWidget)

from pspurp.core import plural, translate
from pspurp.core.translate.providers import (DEFAULT_MODEL, LLMRequest, LLMResponse, ProviderConfig,
                                                 ProviderError, SystemBlock, Usage)

from .context import AppContext
from .jobs import Job, guarded
from .widgets import (Card, ProgressPanel, ResultBanner, WrapLabel, button, muted_label, primary_button, dialog_layout, scrolling_page,
                      subtitle_label, title_label)

COMMON = ["en", "es", "fr", "de", "it", "pt", "pl", "ro", "ru", "ja"]
PROVIDER_NAMES = {"anthropic": "Anthropic API key", "claude-code": "Claude Code on this computer",
                  "openai-compatible": "Custom AI service"}
SECONDS_PER_CALL = 45


# ------------------------------------------------------------------------------------------ shared helpers
def language_choices() -> list[tuple[str, str, bool, str]]:
    """(code, label, enabled, reason) in display order: common first, then the rest, then the ones the PSP can't show."""
    out = []
    rest = sorted((l for c, l in translate.LANGUAGES.items() if c not in COMMON), key=lambda l: l.english)
    for lang in [translate.LANGUAGES[c] for c in COMMON] + rest:
        label = lang.english if lang.english == lang.native else f"{lang.english} · {lang.native}"
        out.append((lang.code, label, True, ""))
    for code, name in translate.UNSUPPORTED.items():
        try:
            translate.target_language(code)
        except translate.UnsupportedLanguageError as e:
            out.append((code, f"{name} — not possible on the PSP", False, str(e)))
    return out


def claude_signed_in() -> bool:
    """Best guess without a network call: Claude Code keeps its login next to its settings."""
    home = Path.home()
    if (home / ".claude" / ".credentials.json").exists():
        return True
    try:
        return bool(json.loads((home / ".claude.json").read_text(encoding="utf-8")).get("oauthAccount"))
    except (OSError, ValueError, AttributeError):
        return False


def claude_version(path: str) -> str:
    try:
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=15, creationflags=flags).stdout
        return out.strip().split("\n")[0][:60]
    except (OSError, subprocess.SubprocessError):
        return ""


def provider_status(cfg: ProviderConfig) -> tuple[bool, str]:
    """(ready, plain status line) for the provider the settings point at."""
    if cfg.kind == "anthropic":
        return (True, "API key saved") if translate.load_api_key("anthropic") else (False, "No API key yet")
    if cfg.kind == "openai-compatible":
        if cfg.base_url and cfg.model:
            return True, f"{cfg.model} at {cfg.base_url}"
        return False, "Service address and model not set yet"
    path = translate.find_claude()
    if not path:
        return False, "Claude Code isn't installed on this computer"
    if not claude_signed_in():
        return False, "Claude Code is installed but not signed in"
    return True, "Claude Code found and signed in"


def test_request() -> LLMRequest:
    return LLMRequest([SystemBlock("You answer with a JSON object only.")], 'Reply with {"ok": true}',
                      schema={"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]},
                      max_tokens=64, purpose="test")


def test_provider(provider, progress=None, cancel=None) -> str:
    """One tiny call; returns a plain line to show. Raises ProviderError when it doesn't work."""
    r = provider.complete(test_request(), cancel)
    if not isinstance(r.data, dict):
        raise ProviderError("The service answered, but not in the way the translator needs.")
    cost = r.usage.cost_usd()
    return "It works." + (f" This test cost about {money(cost)}." if cost and provider.name != "openai-compatible" else "")


def money(usd: float) -> str:
    if usd < 0.01:
        return "less than $0.01"
    return f"${usd:.2f}"


def rough_time(calls: int) -> str:
    s = max(calls, 1) * SECONDS_PER_CALL
    if s < 90:
        return "about a minute"
    if s < 3600:
        return f"about {max(2, round(s / 60))} minutes"
    h = s / 3600
    return "about an hour" if h < 1.5 else f"about {round(h)} hours"


def estimate_lines(est: translate.Estimate, kind: str) -> list[str]:
    lines = []
    if est.to_translate == 0:
        return ["There is no text left to translate."]
    if kind == "openai-compatible":
        lines.append(f"Cost depends on your service's prices · {rough_time(est.calls)}")
    elif kind == "claude-code":
        lines.append(f"Uses your Claude plan · {rough_time(est.calls)}")
        if est.cost_usd:
            lines.append(f"Counts against your plan's usage (about {money(est.cost_usd)} worth of work).")
    else:
        lines.append(f"About {money(est.cost_usd or 0)} · {rough_time(est.calls)}")
    done_now = est.to_translate - est.already_done
    if est.already_done:
        lines.append(f"{est.already_done} of {est.to_translate} lines are already done from an earlier run and "
                     "won't be paid for again.")
    else:
        lines.append(f"{done_now} lines of text.")
    return lines


# ------------------------------------------------------------------------------------------ metered provider
class Meter(QObject):
    """Wraps a provider: adds up what the run costs and tells the dialog which kind of call is happening."""

    usage_changed = Signal(float, int)   # cost so far, calls
    purpose_changed = Signal(str)

    def __init__(self, provider) -> None:
        super().__init__()
        self.inner = provider
        self.name = provider.name
        self.model = provider.model
        self.total = Usage()

    def complete(self, req: LLMRequest, cancel=None) -> LLMResponse:
        self.purpose_changed.emit(req.purpose)
        r = self.inner.complete(req, cancel)
        self.total.add(r.usage)
        self.usage_changed.emit(self.total.cost_usd(), self.total.calls)
        return r


# ------------------------------------------------------------------------------------------ the dialog
STAGES = ["Reading the game's text", "Learning names and characters", "Translating and polishing", "Saving"]


class StageList(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        self.rows: list[tuple[QLabel, QLabel]] = []
        for text in STAGES:
            row = QHBoxLayout()
            row.setSpacing(10)
            dot = QLabel("○")
            dot.setFixedWidth(16)
            lb = QLabel(text)
            lb.setWordWrap(True)
            row.addWidget(dot, 0, Qt.AlignmentFlag.AlignTop)
            row.addWidget(lb, 1)
            lay.addLayout(row)
            self.rows.append((dot, lb))
        self.set_stage(0)

    def set_stage(self, idx: int, detail: str = "") -> None:
        from . import theme
        t = theme.tokens()
        for i, (dot, lb) in enumerate(self.rows):
            text = STAGES[i] + (f" — {detail}" if i == idx and detail else "")
            lb.setText(text)
            if i < idx:
                dot.setText("✓")
                dot.setStyleSheet(f"color: {t.ok};")
                lb.setStyleSheet(f"color: {t.text_muted};")
            elif i == idx:
                dot.setText("●")
                dot.setStyleSheet(f"color: {t.accent};")
                lb.setStyleSheet("font-weight: 600;")
            else:
                dot.setText("○")
                dot.setStyleSheet(f"color: {t.text_muted};")
                lb.setStyleSheet(f"color: {t.text_muted};")


class TranslateDialog(QDialog):
    sync_requested = Signal()
    settings_requested = Signal(str)    # a Settings section key ("translation"): the page scrolls to that card

    def __init__(self, ctx: AppContext, game_id: str, parent: QWidget | None = None,
                 provider_factory: Optional[Callable[[ProviderConfig], object]] = None,
                 options: Optional[translate.Options] = None) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.gid = game_id
        self.rec = ctx.library.get(game_id)
        self.cfg = ProviderConfig.from_settings(ctx.settings)
        self.provider_factory = provider_factory or translate.make_provider
        self.options = options
        self.job: Job | None = None
        self.est_job: Job | None = None
        self.meter: Meter | None = None
        self.result: Optional[translate.TranslationResult] = None
        self.added_language = ""
        self.setWindowTitle(f"Translate “{self.rec.title}”")
        self.setMinimumSize(600, 500)
        self.resize(640, 560)
        lay = dialog_layout(self)
        self.stack = QStackedWidget()
        lay.addWidget(self.stack, 1)
        self.stack.addWidget(self._build_setup())
        self.stack.addWidget(self._build_progress())
        self.stack.addWidget(self._build_done())
        self._refresh_provider()
        self._language_changed()

    # --- page 0: set up -------------------------------------------------------
    def _build_setup(self) -> QWidget:
        content = QWidget()
        pl = QVBoxLayout(content)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.setSpacing(12)
        pl.addWidget(WrapLabel(f"Translate “{self.rec.title}”", name="Title"))
        pl.addWidget(subtitle_label("Claude reads the whole game, learns the names and characters, then translates "
                                    "every line and checks it fits the PSP screen. The new language is added next "
                                    "to the original; the game asks which one to use when it starts."))
        installed = {t.code for t in translate.list_translations(self.rec, lib=self.ctx.library)}

        card = Card()
        card.body.addWidget(QLabel("Translate into"))
        self.lang = QComboBox()
        for code, label, enabled, reason in language_choices():
            if code in installed:
                label += " (already added — running again only fills what's missing)"
            self.lang.addItem(label, code)
            i = self.lang.count() - 1
            if not enabled:
                item = self.lang.model().item(i)
                item.setEnabled(False)
                item.setToolTip(reason)
        first_new = next((i for i in range(self.lang.count()) if self.lang.itemData(i) not in installed
                          and self.lang.model().item(i).isEnabled()), 0)
        self.lang.setCurrentIndex(first_new)
        self.lang.currentIndexChanged.connect(self._language_changed)
        card.body.addWidget(self.lang)
        self.lang_note = muted_label("")
        card.body.addWidget(self.lang_note)
        pl.addWidget(card)

        card = Card()
        card.body.addWidget(QLabel("Translate with"))
        row = QHBoxLayout()
        row.setSpacing(8)
        self.provider = QComboBox()
        for kind, name in PROVIDER_NAMES.items():
            self.provider.addItem(name, kind)
        self.provider.setCurrentIndex(max(self.provider.findData(self.cfg.kind), 0))
        self.provider.currentIndexChanged.connect(self._provider_changed)
        row.addWidget(self.provider, 1)
        setup = button("Set up…", "gear")
        setup.clicked.connect(self._open_settings)
        row.addWidget(setup)
        card.body.addLayout(row)
        self.provider_status = muted_label("")
        card.body.addWidget(self.provider_status)
        pl.addWidget(card)

        self.estimate_card = Card()
        self.estimate_title = QLabel("What it will take")
        self.estimate_card.body.addWidget(self.estimate_title)
        self.estimate = WrapLabel("Working it out…")
        self.estimate_card.body.addWidget(self.estimate)
        pl.addWidget(self.estimate_card)
        pl.addStretch(1)
        for w in (self.lang, self.provider):
            w.setMinimumHeight(w.sizeHint().height())

        row = QHBoxLayout()
        cancel = button("Cancel")
        cancel.clicked.connect(self.reject)
        row.addWidget(cancel)
        row.addStretch(1)
        self.start_btn = primary_button("Translate")
        self.start_btn.clicked.connect(self.start)
        row.addWidget(self.start_btn)
        return scrolling_page(content, row)

    def _open_settings(self) -> None:
        self.settings_requested.emit("translation")
        self.reject()

    def _language_changed(self, *_: object) -> None:
        code = self.lang.currentData()
        if not code:
            return
        lang = translate.LANGUAGES[code]
        self.lang_note.setText(f"Shown in the game's language menu as “{lang.native}”.")
        self._estimate()

    def _provider_changed(self, *_: object) -> None:
        self.cfg.kind = self.provider.currentData()
        self.cfg.store(self.ctx.settings)
        self.ctx.save_settings()
        self._refresh_provider()
        self._estimate()

    def _refresh_provider(self) -> None:
        ready, text = provider_status(self.cfg)
        self.provider_ready = ready
        self.provider_status.setText(text if ready else text + ". Press “Set up…” to add it in Settings.")
        self._update_start()

    def _update_start(self) -> None:
        self.start_btn.setEnabled(self.provider_ready and self.lang.currentData() is not None
                                  and getattr(self, "_est_ok", False))

    def _make_provider(self):
        try:
            return self.provider_factory(self.cfg)
        except ProviderError:
            return None

    def _estimate(self) -> None:
        code = self.lang.currentData()
        if not code:
            return
        self._est_ok = False
        self._update_start()
        self.estimate.setText("Working it out…")
        provider = self._make_provider()
        self.est_job = Job(translate.estimate, self.rec, code, provider, self.options, lib=self.ctx.library,
                           with_progress=False)
        self.est_job.finished_ok.connect(guarded(self, lambda est, c=code: self._estimated(est, c)))
        self.est_job.failed.connect(guarded(self, lambda m, d: self.estimate.setText(m)))
        self.est_job.start()

    def _estimated(self, est: translate.Estimate, code: str) -> None:
        if code != self.lang.currentData():
            return
        self.current_estimate = est
        self.estimate.setText("\n".join(estimate_lines(est, self.cfg.kind)))
        self._est_ok = est.to_translate > 0
        self._update_start()

    # --- page 1: progress -------------------------------------------------------
    def _build_progress(self) -> QWidget:
        content = QWidget()
        gl = QVBoxLayout(content)
        gl.setContentsMargins(0, 0, 0, 0)
        gl.setSpacing(12)
        self.progress_title = title_label("Translating…")
        gl.addWidget(self.progress_title)
        card = Card()
        self.stages = StageList()
        card.body.addWidget(self.stages)
        gl.addWidget(card)
        card = Card()
        self.progress = ProgressPanel(cancellable=False)
        card.body.addWidget(self.progress)
        self.cost_label = WrapLabel("")
        card.body.addWidget(self.cost_label)
        gl.addWidget(card)
        gl.addWidget(muted_label("You can stop at any time. Everything finished so far is kept, and the next run "
                                 "continues from there without paying for it again."))
        gl.addStretch(1)
        row = QHBoxLayout()
        self.stop_btn = button("Stop")
        self.stop_btn.clicked.connect(self._stop)
        row.addWidget(self.stop_btn)
        row.addStretch(1)
        return scrolling_page(content, row)

    def start(self) -> None:
        code = self.lang.currentData()
        if not code or self.job is not None:
            return
        provider = self._make_provider()
        if provider is None:
            self._refresh_provider()
            return
        self.added_language = translate.LANGUAGES[code].native
        self.meter = Meter(provider)
        self.meter.usage_changed.connect(self._usage)
        self.meter.purpose_changed.connect(self._purpose)
        self.stages.set_stage(0)
        self.progress.reset()
        self.progress.message.setText("Reading the game's text…")
        self._usage(0.0, 0)
        self.stop_btn.setEnabled(True)
        self.stop_btn.setText("Stop")
        self.stack.setCurrentIndex(1)
        self.ctx.set_busy(self.gid, True)
        self.job = Job(translate.translate_game, self.rec, code, self.meter, lib=self.ctx.library,
                       options=self.options)
        self.job.progress.connect(self._progress)
        ctx, gid = self.ctx, self.gid

        def gone(*_) -> None:   # the dialog went with its window: the game isn't busy any more
            ctx.set_busy(gid, False)
            ctx.library_changed.emit()
        self.job.finished_ok.connect(guarded(self, self._done, gone=gone))
        self.job.failed.connect(guarded(self, self._failed, gone=gone))
        self.job.cancelled.connect(guarded(self, self._cancelled, gone=gone))
        self.job.start()

    def _progress(self, fraction: float, message: str) -> None:
        self.progress.update_progress(fraction, message)
        if message.startswith("Translating"):
            self.stages.set_stage(2, message.replace("Translating… ", ""))
        elif message.startswith("Writing") or message.startswith("Translation installed"):
            self.stages.set_stage(3)

    def _purpose(self, purpose: str) -> None:
        if purpose == "bible":
            self.stages.set_stage(1)
            self.progress.message.setText("Learning names and characters…")

    def _usage(self, cost: float, calls: int) -> None:
        if self.cfg.kind == "openai-compatible":
            self.cost_label.setText(f"Requests made so far: {calls}")
        elif self.cfg.kind == "claude-code":
            self.cost_label.setText(f"Used so far: about {money(cost)} worth of your Claude plan")
        else:
            self.cost_label.setText(f"Spent so far: {money(cost)}")

    def _stop(self) -> None:
        if self.job is not None:
            self.stop_btn.setEnabled(False)
            self.stop_btn.setText("Stopping…")
            self.progress.message.setText("Stopping after the current part…")
            self.job.cancel()

    # --- page 2: done / stopped / failed -------------------------------------------
    def _build_done(self) -> QWidget:
        content = QWidget()
        dl = QVBoxLayout(content)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(12)
        self.done_title = title_label("Done")
        dl.addWidget(self.done_title)
        card = Card()
        self.banner = ResultBanner()
        card.body.addWidget(self.banner)
        dl.addWidget(card)
        self.done_note = WrapLabel()
        dl.addWidget(self.done_note)
        self.details_btn = button("Show details", kind="Flat")
        self.details_btn.clicked.connect(self._toggle_details)
        dl.addWidget(self.details_btn, 0, Qt.AlignmentFlag.AlignLeft)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setVisible(False)
        self.details.setMaximumHeight(160)
        dl.addWidget(self.details)
        dl.addStretch(1)
        row = QHBoxLayout()
        self.again_btn = button("Try again")
        self.again_btn.clicked.connect(self._back_to_setup)
        row.addWidget(self.again_btn)
        row.addStretch(1)
        self.sync_btn = primary_button("Sync to PSP", "sync")
        self.sync_btn.clicked.connect(self._sync)
        row.addWidget(self.sync_btn)
        self.close_btn = button("Close")
        self.close_btn.clicked.connect(self.accept)
        row.addWidget(self.close_btn)
        return scrolling_page(content, row)

    def _toggle_details(self) -> None:
        on = not self.details.isVisible()
        self.details.setVisible(on)
        self.details_btn.setText("Hide details" if on else "Show details")

    def _show_done(self, title: str, kind: str, headline: str, text: str, note: str, details: str,
                   again: str, sync: bool) -> None:
        self.job = None
        self.ctx.set_busy(self.gid, False)
        self.done_title.setText(title)
        self.banner.show_result(kind, headline, text)
        self.done_note.setText(note)
        self.done_note.setVisible(bool(note))
        self.details.setPlainText(details)
        self.details.setVisible(False)
        self.details_btn.setText("Show details")
        self.details_btn.setVisible(bool(details))
        self.again_btn.setText(again)
        self.again_btn.setVisible(bool(again))
        self.sync_btn.setVisible(sync)
        self.close_btn.setText("Done" if kind == "ok" else "Close")
        self.stack.setCurrentIndex(2)

    def _cost_line(self, cost: float) -> str:
        if self.cfg.kind == "openai-compatible":
            return ""
        if self.cfg.kind == "claude-code":
            return f"This run used about {money(cost)} worth of your Claude plan."
        return f"This run cost {money(cost)}."

    def _done(self, result: translate.TranslationResult) -> None:
        self.result = result
        self.ctx.library_changed.emit()
        name = result.language.native
        note = [f"{result.translated} lines translated." + (f" {result.kept_original} stayed in the original language "
                                                             "(numbers, names and lines that didn't need it)."
                                                             if result.kept_original else "")]
        cost = self._cost_line(result.cost_usd)
        if cost:
            note.append(cost)
        details = ""
        if result.problems:
            note.append(f"{plural(len(result.problems), 'line')} may look slightly off on the PSP; the best attempt was kept.")
            details = "\n".join(result.problems)
        self._show_done("Translation added", "ok", f"{name} added.",
                        "Pick it when the game starts on your PSP (it shows a language menu).",
                        " ".join(note), details, "", True)

    def _cancelled(self) -> None:
        cost = self.meter.total.cost_usd() if self.meter else 0.0
        calls = self.meter.total.calls if self.meter else 0
        self._show_done("Stopped", "warn", "Translation stopped.",
                        "What was finished is saved. Run Translate again to continue — those parts won't be "
                        "paid for a second time.",
                        self._cost_line(cost) if calls else "", "", "Continue", False)

    def _failed(self, msg: str, details: str) -> None:
        self._show_done("That didn't work", "danger", "The translation didn't finish.", msg,
                        "Nothing is lost: what was finished is saved, and the next run continues from there.",
                        details, "Try again", False)

    def _back_to_setup(self) -> None:
        self.stack.setCurrentIndex(0)
        self._refresh_provider()
        self._estimate()

    def _sync(self) -> None:
        self.sync_requested.emit()
        self.accept()

    def reject(self) -> None:
        if self.job is not None:
            self._stop()
            return
        super().reject()
