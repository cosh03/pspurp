"""core/saves.py over pspurp-link (B-P1 a): backup / conflicts / restore through the pending core's card_session
(a fake link: a folder as the PSP's ms0:), the same results as on a mounted stick."""
import os
import time

import pytest

from pspurp.core import pending, saves, sync
from pspurp.core.errors import PSPURPError
from pspurp.core.importer import import_game
from pspurp.core.settings import Layout

from test_pending import connect, model  # noqa: F401 - fixture
from test_twoway import game_src, hand_copy, set_mtime

PG = Layout.PER_GAME


@pytest.fixture
def alpha(lib, card, tmp_path):
    a = import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), lib)
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    ad = card / "PSP" / "GAME" / "AlphaGame"
    (ad / "Save01.lsd").write_bytes(b"one-psp")
    set_mtime(ad / "Save01.lsd", time.time() - 7200)
    return a, ad


def test_backup_over_the_link_reads_the_psp_again_first(lib, card, model, alpha):
    a, ad = alpha
    link, _fs = connect(model, card)
    # saved on the PSP after the shadow last looked (no journal line): the backup still gets it
    (ad / "Save01.lsd").write_bytes(b"one-newer")
    set_mtime(ad / "Save01.lsd", time.time() - 60)
    (ad / "Save02.lsd").write_bytes(b"two")
    with model.card_session() as lc:
        assert model.busy                           # the worker keeps away while the session runs
        assert isinstance(lc, saves.LinkCard)
        b = saves.backup_saves(lib, a.id, lc)
    assert not model.busy
    assert b.files == ["Save01.lsd", "Save02.lsd"]
    assert (b.path / "Save01.lsd").read_bytes() == b"one-newer" and (b.path / "Save02.lsd").read_bytes() == b"two"
    assert abs((b.path / "Save01.lsd").stat().st_mtime - (ad / "Save01.lsd").stat().st_mtime) <= 2   # the save's date
    # the status line's count: the shadow as last read (now up to date), no PSP request
    root = model.live_card()[2]
    n = link.calls.copy()
    assert [p.name for p in saves.saves_on_card(lib, a.id, root)] == ["Save01.lsd", "Save02.lsd"]
    assert link.calls == n


def test_restore_over_the_link_asks_then_replaces_like_usb(lib, card, model, alpha):
    a, ad = alpha
    connect(model, card)
    with model.card_session() as lc:
        b = saves.backup_saves(lib, a.id, lc)
    (ad / "Save01.lsd").write_bytes(b"changed on the psp")
    with model.card_session() as lc:
        assert saves.restore_conflicts(lib, a.id, b.id, lc) == ["Save01.lsd"]
        with pytest.raises(saves.SavesConflict) as e:
            saves.restore_backup(lib, a.id, b.id, lc)
        assert e.value.files == ["Save01.lsd"] and isinstance(e.value, PSPURPError)
    assert (ad / "Save01.lsd").read_bytes() == b"changed on the psp"            # nothing written without overwrite
    with model.card_session() as lc:
        assert saves.restore_backup(lib, a.id, b.id, lc, overwrite=True) == ["Save01.lsd"]
    assert (ad / "Save01.lsd").read_bytes() == b"one-psp"
    sh = model._shadow
    assert sh.path("PSP/GAME/AlphaGame/Save01.lsd").read_bytes() == b"one-psp"  # the shadow knows what it wrote
    assert sh.entries["PSP/GAME/AlphaGame/Save01.lsd"][0] == len(b"one-psp")
    assert not list(card.rglob("*.pspurp-part"))


@pytest.mark.parametrize("over_link", [True, False], ids=["link", "usb-drive"])
def test_restore_replaces_only_the_agreed_saves(lib, card, model, alpha, over_link):
    """overwrite=<the names the user agreed to>: a save outside them, found at copy time (the PSP saved while the
    dialog was open), asks again (SavesConflict with every conflict) and nothing is written."""
    a, ad = alpha
    (ad / "Save02.lsd").write_bytes(b"two-psp")
    connect(model, card)
    with model.card_session() as lc:
        b = saves.backup_saves(lib, a.id, lc)
    assert b.files == ["Save01.lsd", "Save02.lsd"]
    (ad / "Save02.lsd").unlink()
    (ad / "Save01.lsd").write_bytes(b"one-changed")

    def run(fn, *args, **kw):
        if not over_link:
            return fn(lib, a.id, b.id, card, *args, **kw)
        with model.card_session() as lc:
            return fn(lib, a.id, b.id, lc, *args, **kw)

    agreed = run(saves.restore_conflicts)
    assert agreed == ["Save01.lsd"]
    (ad / "Save02.lsd").write_bytes(b"two-new")                      # the PSP saved meanwhile
    with pytest.raises(saves.SavesConflict) as e:
        run(saves.restore_backup, overwrite=agreed)
    assert e.value.files == ["Save01.lsd", "Save02.lsd"]
    assert (ad / "Save01.lsd").read_bytes() == b"one-changed"         # nothing written, not even the agreed one
    assert (ad / "Save02.lsd").read_bytes() == b"two-new"
    assert run(saves.restore_backup, overwrite=["save01.LSD", "SAVE02.lsd"]) == ["Save01.lsd", "Save02.lsd"]
    assert (ad / "Save01.lsd").read_bytes() == b"one-psp" and (ad / "Save02.lsd").read_bytes() == b"two-psp"
    (ad / "Save01.lsd").write_bytes(b"again")
    with pytest.raises(saves.SavesConflict):
        run(saves.restore_backup, overwrite=[])                      # nothing agreed = overwrite=False
    if over_link:
        assert model._shadow.path("PSP/GAME/AlphaGame/Save01.lsd").read_bytes() == b"again"
        assert not model.busy


def test_restore_over_the_link_puts_back_a_deleted_save_and_new_folders(lib, card, model, tmp_path):
    """A save deleted on the PSP comes back without asking; a save in a sub-folder (LÖVE save/…) gets its folder."""
    a = import_game(game_src(tmp_path / "s" / "Alpha", "Alpha Game"), lib)
    sync.run_sync(sync.plan_sync(lib, card, PG, [a.id]))
    ad = card / "PSP" / "GAME" / "AlphaGame"
    (ad / "Save03.lsd").write_bytes(b"three")
    connect(model, card)
    with model.card_session() as lc:
        b = saves.backup_saves(lib, a.id, lc)
    (ad / "Save03.lsd").unlink()
    with model.card_session() as lc:
        assert saves.restore_conflicts(lib, a.id, b.id, lc) == []
        saves.restore_backup(lib, a.id, b.id, lc)
    assert (ad / "Save03.lsd").read_bytes() == b"three"


def test_backup_all_over_the_link(lib, card, model, alpha, tmp_path):
    a, _ad = alpha
    src_g = game_src(tmp_path / "s" / "Gamma", "Gamma Game")
    g = import_game(src_g, lib)
    hand_copy(card, "GammaHand", "", src=src_g, eboot_title="Gamma Game", saves_={"Save02.lsd": b"g-psp"})
    import_game(game_src(tmp_path / "s" / "Beta", "Beta Game"), lib)                # not on the PSP
    connect(model, card)
    with model.card_session() as lc:
        out = saves.backup_all(lib, lc)
    assert set(out) == {a.id, g.id} and out.failed == {}
    assert (out[g.id].path / "Save02.lsd").read_bytes() == b"g-psp"


def test_backup_all_over_the_link_goes_game_by_game(lib, card, model, alpha, tmp_path, monkeypatch):
    """One game whose saves can't be fetched from the PSP is reported; the others are still backed up (like
    USB drive mode)."""
    from pspurp.core.cardfs import BatchResult
    a, _ad = alpha
    src_g = game_src(tmp_path / "s" / "Gamma", "Gamma Game")
    g = import_game(src_g, lib)
    hand_copy(card, "GammaHand", "", src=src_g, eboot_title="Gamma Game", saves_={"Save02.lsd": b"g-psp"})
    connect(model, card)
    sh = model._shadow
    real = sh.realize

    def realize(fs, rels):
        rels = list(rels)
        if any("GammaHand" in r for r in rels):
            return BatchResult(failed={rels[0]: "read error"})
        return real(fs, rels)

    monkeypatch.setattr(sh, "realize", realize)
    with model.card_session() as lc:
        out = saves.backup_all(lib, lc)
        with pytest.raises(PSPURPError, match="Couldn't read 1 save file"):   # one game alone still raises
            saves.backup_saves(lib, g.id, lc)
    assert set(out) == {a.id} and (out[a.id].path / "Save01.lsd").read_bytes() == b"one-psp"
    assert set(out.failed) == {g.id} and "read error" in out.failed[g.id]
    assert saves.list_backups(lib, g.id) == [] and not model.busy


def test_backup_all_on_a_mounted_stick_goes_game_by_game(lib, card, alpha, tmp_path, monkeypatch):
    a, _ad = alpha
    src_g = game_src(tmp_path / "s" / "Gamma", "Gamma Game")
    g = import_game(src_g, lib)
    hand_copy(card, "GammaHand", "", src=src_g, eboot_title="Gamma Game", saves_={"Save02.lsd": b"g-psp"})
    real = saves._copy_out

    def copy_out(lib_, gid, cg, root):
        if gid == g.id:
            raise OSError(5, "Input/output error")
        return real(lib_, gid, cg, root)

    monkeypatch.setattr(saves, "_copy_out", copy_out)
    out = saves.backup_all(lib, card)
    assert set(out) == {a.id} and set(out.failed) == {g.id} and "Input/output error" in out.failed[g.id]


def test_card_session_says_it_waits_for_the_psp(lib, card, model, alpha):
    """A session started during the worker's round: "Waiting for the PSP…" (progress and the caller's callback),
    then its own message; a cancel ends the wait and releases busy."""
    from pspurp.core.errors import Cancelled
    from pspurp.core.jobs import CancelToken
    connect(model, card)
    said = []
    with model._lock:
        model._working = True                                              # stand-in for a long round
    t0 = time.monotonic()
    import threading
    threading.Timer(0.4, lambda: setattr(model, "_working", False)).start()
    with model.card_session("Backing up…", waiting=said.append):
        assert model.progress.message == "Backing up…"
    assert said == [pending.WAIT_FOR_PSP] and time.monotonic() - t0 >= 0.35
    said.clear()
    assert model.wait_idle()                                             # the round the session's end asked for
    with model.card_session("x", waiting=said.append):
        pass
    assert said == []                                                     # no round: no waiting message
    tok = CancelToken()
    assert model.wait_idle()
    with model._lock:
        model._working = True
    threading.Timer(0.2, tok.cancel).start()
    with pytest.raises(Cancelled):
        with model.card_session("x", waiting=said.append, cancel=tok):
            pass
    assert said == [pending.WAIT_FOR_PSP] and not model.busy
    with model._lock:
        model._working = False


def test_restore_refused_while_the_game_runs(lib, card, model, alpha):
    a, ad = alpha
    connect(model, card, running={"kind": "game", "dir": "ms0:/PSP/GAME/AlphaGame",
                                  "eboot": "ms0:/PSP/GAME/AlphaGame/EBOOT.PBP"})
    with model.card_session() as lc:
        assert lc.protected
        b = saves.backup_saves(lib, a.id, lc)                                    # reading is fine
        with pytest.raises(PSPURPError, match="running on the PSP"):
            saves.restore_backup(lib, a.id, b.id, lc, overwrite=True)
    assert (ad / "Save01.lsd").read_bytes() == b"one-psp"


def test_card_session_needs_a_connection_and_no_sync(lib, card, model, alpha):
    with pytest.raises(PSPURPError, match="isn't connected"):
        with model.card_session():
            pass
    connect(model, card)
    model._session = True                                                      # stand-in for a running job
    with pytest.raises(PSPURPError, match="Wait until"):
        with model.card_session():
            pass
    model._session = False
    with model.card_session():
        pass
    assert model.wait_idle()


def test_throttle_ignores_a_deleted_receiver():
    """Finding 5: a session ending after the UI's relay was deleted ("Signal source has been deleted", a
    RuntimeError) raised in the job thread on the leading-edge call; the trailing call already ignored it."""
    calls = []

    def fire():
        calls.append(1)
        raise RuntimeError("Signal source has been deleted")

    th = pending._Throttle(fire, 0.05)
    th()                                   # leading edge: no exception
    th()                                   # within the interval: a trailing call later
    time.sleep(0.15)
    th(force=True)
    assert len(calls) == 3
