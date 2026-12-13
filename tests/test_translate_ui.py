"""Translator UI (pytest-qt, offscreen): dialog flow with a fake model incl. stop + resume, settings card."""
import os
import stat
import sys
import threading

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pytestqt")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PSPURP_THEME", "light")

from pspurp.core import Library, Settings, import_game, translate  # noqa: E402
from pspurp.core.translate.providers import ProviderConfig  # noqa: E402
from pspurp.ui import theme  # noqa: E402
from pspurp.ui.context import AppContext  # noqa: E402
from pspurp.ui.game_detail import GameDetailDialog  # noqa: E402
from pspurp.ui.library_page import LibraryModel  # noqa: E402
from pspurp.ui.settings_page import TranslationSettings  # noqa: E402
from pspurp.ui.translate_dialog import TranslateDialog, language_choices  # noqa: E402

from test_translate import FakeProvider, make_text_game  # noqa: E402

SECRET = "sk-ant-api03-very-secret-key-1234abcd"


@pytest.fixture
def ctx(tmp_path, qapp, monkeypatch, app_home):
    theme.apply(qapp, dark=False)
    s = Settings()
    s.library_dir = str(tmp_path / "lib")
    s.check_updates = False
    ProviderConfig(kind="anthropic").store(s)
    s.save()
    translate.save_api_key("anthropic", SECRET)
    c = AppContext(s, Library(tmp_path / "lib"))
    return c


class GatedFake(FakeProvider):
    """Holds the first translate call until ``gate`` is set, so the UI can be caught mid-run and stopped."""

    def __init__(self):
        super().__init__()
        self.gate = threading.Event()

    def complete(self, req, cancel=None):
        if req.purpose == "translate" and not any(c.purpose == "translate" for c in self.calls):
            while not self.gate.wait(0.02):
                if cancel is not None and cancel.cancelled:
                    cancel.check()
        return super().complete(req, cancel)


def test_language_choices_order_and_unsupported():
    codes = [c for c, _, enabled, _ in language_choices() if enabled]
    assert codes[:4] == ["en", "es", "fr", "de"] and "ja" in codes[:10]
    off = {c: reason for c, _, enabled, reason in language_choices() if not enabled}
    assert "zh" in off and "ko" in off and "no font" in off["zh"]


def test_translate_dialog_stop_resume_done_and_remove(ctx, qtbot, tmp_path, monkeypatch):
    rec = import_game(make_text_game(tmp_path / "src" / "Text Quest"), ctx.library)
    opts = translate.Options(batch_units=3, review=False)
    fake = GatedFake()
    dlg = TranslateDialog(ctx, rec.id, None, provider_factory=lambda cfg: fake, options=opts)
    qtbot.addWidget(dlg)
    dlg.show()
    dlg.lang.setCurrentIndex(dlg.lang.findData("es"))
    qtbot.waitUntil(lambda: dlg._est_ok, timeout=20000)
    assert "$" in dlg.estimate.text() and dlg.start_btn.isEnabled()
    assert dlg.current_estimate.already_done == 0

    # run → stop mid-way
    dlg.start()
    assert rec.id in ctx.busy
    qtbot.waitUntil(lambda: dlg.stages.rows[2][0].text() == "●", timeout=20000)
    assert "Spent so far" in dlg.cost_label.text()
    dlg._stop()
    fake.gate.set()
    qtbot.waitUntil(lambda: dlg.stack.currentIndex() == 2, timeout=20000)
    assert "stopped" in dlg.banner.headline.text().lower()
    assert dlg.again_btn.isVisible() and not dlg.sync_btn.isVisible()
    assert rec.id not in ctx.busy
    assert translate.list_translations(rec, lib=ctx.library) == []

    # resume: estimate says what is already paid for, the second run skips the bible and finishes
    dlg._back_to_setup()
    qtbot.waitUntil(lambda: dlg._est_ok, timeout=20000)
    assert dlg.current_estimate.already_done > 0 and "already done" in dlg.estimate.text()
    fake2 = FakeProvider()
    dlg.provider_factory = lambda cfg: fake2
    with qtbot.waitSignal(dlg.sync_requested, timeout=30000):
        dlg.start()
        qtbot.waitUntil(lambda: dlg.stack.currentIndex() == 2 and dlg.sync_btn.isVisible(), timeout=30000)
        dlg.sync_btn.click()
    assert "bible" not in [c.purpose for c in fake2.calls]
    assert dlg.banner.headline.text() == "Español added."
    installed = translate.list_translations(rec, lib=ctx.library)
    assert [t.code for t in installed] == ["es"]

    # library chip + game detail languages line, then remove with confirm
    model = LibraryModel(ctx)
    assert model.languages_for(ctx.library.get(rec.id)) == "ES"
    d = GameDetailDialog(ctx, rec.id, None)
    qtbot.addWidget(d)
    d.show()
    assert d.translations and d.lang_card.body.itemAt(0).widget().text() == "Original · Español"
    monkeypatch.setattr("pspurp.ui.game_detail.confirm", lambda *a, **k: True)
    from PySide6.QtWidgets import QPushButton
    (rm,) = [b for b in d.lang_card.findChildren(QPushButton) if b.text() == "Remove"]
    rm.click()                                  # the row's button knows its translation
    assert translate.list_translations(rec, lib=ctx.library) == []
    assert d.lang_card.body.itemAt(0).widget().text() == "Original"


def test_translate_dialog_not_ready_and_unsupported(ctx, qtbot, tmp_path):
    translate.delete_api_key("anthropic")
    rec = import_game(make_text_game(tmp_path / "src" / "Text Quest"), ctx.library)
    dlg = TranslateDialog(ctx, rec.id, None, options=translate.Options(review=False))
    qtbot.addWidget(dlg)
    qtbot.waitUntil(lambda: dlg.estimate.text() != "Working it out…", timeout=20000)
    assert not dlg.provider_ready and "Set up" in dlg.provider_status.text()
    assert not dlg.start_btn.isEnabled()
    zh = dlg.lang.findData("zh")
    assert zh >= 0 and not dlg.lang.model().item(zh).isEnabled()
    assert dlg.start_btn.text() == "Translate"           # B-L8: the task's verb, as Export and Add say theirs
    with qtbot.waitSignal(dlg.settings_requested) as sig:
        dlg._open_settings()
    assert sig.args == ["translation"]                   # B-L11: Settings opens at the translation card


def test_settings_scroll_to_the_translation_card(ctx, qtbot):
    """B-L11: "Set up…" (game page → Translate) shows Settings scrolled to its Translation card, not the top."""
    from pspurp.ui.game_detail import GameDetailDialog
    from pspurp.ui.settings_page import SettingsPage
    page = SettingsPage(ctx)
    qtbot.addWidget(page)
    page.resize(900, 600)
    page.show()
    bar = page.scroll.verticalScrollBar()
    assert bar.value() == 0
    page.scroll_to("nothing-such")
    assert bar.value() == 0
    page.scroll_to("translation")
    card = page.sections["translation"]
    assert bar.value() > 0 and bar.value() == min(card.y(), bar.maximum())
    top = card.mapTo(page.scroll.viewport(), card.rect().topLeft()).y()
    assert 0 <= top < 40                                  # the card's top is at the top of the view
    rec = import_game(make_text_game(ctx.library.root.parent / "src2" / "Relay"), ctx.library)
    game = GameDetailDialog(ctx, rec.id)
    qtbot.addWidget(game)
    with qtbot.waitSignal(game.settings_requested) as sig:
        game._relay_settings("translation")
    assert sig.args == ["translation"]


def test_translation_settings_save_without_leaking_keys(ctx, qtbot, app_home, monkeypatch):
    translate.delete_api_key("anthropic")
    w = TranslationSettings(ctx)
    qtbot.addWidget(w)
    w.show()
    assert w.radios["anthropic"].isChecked() and w.panels["anthropic"].isVisible()
    assert "No key" in w.key_state.text()
    assert not w.key_save.isEnabled()                    # nothing pasted: nothing to save
    w.key_edit.setText("   ")
    assert not w.key_save.isEnabled()
    w.key_edit.setText(SECRET)
    assert w.key_save.isEnabled()
    w.key_save.click()
    assert translate.load_api_key("anthropic") == SECRET
    assert w.key_edit.text() == ""
    assert SECRET not in w.key_state.text() and SECRET[-4:] in w.key_state.text()
    kf = translate.providers.keys_file()
    if sys.platform != "win32":
        assert stat.S_IMODE(kf.stat().st_mode) == 0o600
    # the secret lives only in the keys file
    for p in app_home.rglob("*"):
        if p.is_file() and p != kf and p.suffix in (".json", ".ini", ".txt"):
            assert SECRET not in p.read_text(errors="ignore"), p

    # custom endpoint: address/model go to settings, key to the key file
    w.radios["openai-compatible"].setChecked(True)
    assert w.panels["openai-compatible"].isVisible() and not w.panels["anthropic"].isVisible()
    w.custom_url.setText("https://ai.example/v1")
    w.custom_model.setText("big-model")
    w._save_custom()
    assert not w.custom_key_save.isEnabled()
    w.custom_key.setText("custom-secret-zzz")
    w.custom_key_save.click()
    assert w.custom_key.text() == "" and not w.custom_key_save.isEnabled()
    cfg = ProviderConfig.from_settings(Settings.load())
    assert (cfg.kind, cfg.base_url, cfg.model) == ("openai-compatible", "https://ai.example/v1", "big-model")
    assert "custom-secret-zzz" not in translate.providers.paths.settings_file().read_text()
    assert translate.load_api_key("openai-compatible") == "custom-secret-zzz"
    assert w.status.text().startswith("Ready")

    # Test button runs a tiny call on a worker and reports in plain words
    monkeypatch.setattr(translate, "make_provider", lambda cfg: FakeProvider())
    w._test("openai-compatible")
    qtbot.waitUntil(lambda: w.test_result_openai_compatible.text().startswith("It works"), timeout=10000)
    assert w.test_btn_openai_compatible.isEnabled()

    # switching back keeps the model field per provider and never shows the key
    w.radios["anthropic"].setChecked(True)
    assert ProviderConfig.from_settings(Settings.load()).kind == "anthropic"
    assert SECRET not in w.key_edit.placeholderText()
