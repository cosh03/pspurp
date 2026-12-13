"""Shared lists that update themselves: core timing / pending / delete logic with a fake clock, plus an offscreen
Game lists page smoke test with a fake community server."""
import os

import pytest

from pspurp.core import list_sharing as ls
from pspurp.core.community import CommunityError
from pspurp.core.lists import GameLists, GameRef


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


class FakeClient:
    """Stands in for CommunityClient.publish / unpublish; ``down`` = offline."""
    def __init__(self) -> None:
        self.sent, self.removed, self.down, self.status = [], [], False, 0

    def publish(self, gl) -> str:
        if self.down:
            raise CommunityError("offline", "offline")
        if self.status:
            raise CommunityError("nope", "bad", self.status)
        self.sent.append([g.title for g in gl.games])
        return "srv1"

    def unpublish(self, sid) -> None:
        if self.down:
            raise CommunityError("offline", "offline")
        self.removed.append(sid)


def drive(sh: ls.ListSharing, lists: GameLists, client: FakeClient) -> None:
    """One check, like the UI driver does it (synchronously)."""
    for lid in list(sh.shares):
        if lid in lists:
            sh.note(lists.get(lid))
    for lid in sh.due():
        s = sh.shares[lid]
        sh.begin(lid)
        try:
            if s.unpublish:
                client.unpublish(s.server_id)
                sh.unpublished(lid)
            else:
                gl = lists.get(lid)
                sid = client.publish(gl)
                sh.published(lid, sid, ls.fingerprint(gl))
        except CommunityError as e:
            sh.failed(lid, e)


@pytest.fixture
def env(tmp_path):
    clock = Clock()
    lists = GameLists(tmp_path / "lists.json")
    gl = lists.create("Faves")
    lists.add_game(gl.id, GameRef(itch_url="https://a.itch.io/one", title="One"))
    sh = ls.ListSharing(tmp_path / "shares.json", clock=clock)
    sh.mark_shared(gl.id, "srv1", gl)
    return clock, lists, gl, sh, FakeClient()


def test_debounce_and_one_update_per_minute(env):
    clock, lists, gl, sh, client = env
    clock.t += 120
    drive(sh, lists, client)
    assert client.sent == [] and sh.status(gl.id) == ls.UP_TO_DATE
    lists.add_game(gl.id, GameRef(itch_url="https://a.itch.io/two", title="Two"))
    drive(sh, lists, client)
    assert sh.status(gl.id) == ls.UPDATING and client.sent == []
    clock.t += 20
    lists.reorder_games(gl.id, [g.key for g in reversed(gl.games)])   # still editing: the wait starts again
    drive(sh, lists, client)
    clock.t += 25
    drive(sh, lists, client)
    assert client.sent == []
    clock.t += 6
    drive(sh, lists, client)
    assert client.sent == [["Two", "One"]] and sh.status(gl.id) == ls.UP_TO_DATE
    # another edit right away: quiet 30 s is not enough, a minute must pass since the last update
    lists.rename(gl.id, "Faves!")
    drive(sh, lists, client)
    clock.t += 31
    drive(sh, lists, client)
    assert len(client.sent) == 1
    clock.t += 30
    drive(sh, lists, client)
    assert len(client.sent) == 2
    # a change of a non-itch game is private: nothing to send
    lists.add_game(gl.id, GameRef(library_id="local1", title="Local"))
    clock.t += 100
    drive(sh, lists, client)
    assert len(client.sent) == 2 and sh.status(gl.id) == ls.UP_TO_DATE


def test_offline_pending_survives_restart_and_retries(env, tmp_path):
    clock, lists, gl, sh, client = env
    client.down = True
    lists.set_description(gl.id, "new notes")
    drive(sh, lists, client)
    clock.t += 61
    drive(sh, lists, client)
    assert sh.status(gl.id) == ls.OFFLINE and sh.shares[gl.id].pending
    clock.t += 10                                  # backing off: no try before 30 s
    drive(sh, lists, client)
    assert sh.shares[gl.id].fails == 1
    clock.t += 25
    drive(sh, lists, client)
    assert sh.shares[gl.id].fails == 2              # next pause is longer
    assert sh.shares[gl.id].retry_at - clock.t == pytest.approx(60)
    # the app is closed and opened again, back online
    sh2 = ls.ListSharing(tmp_path / "shares.json", clock=clock)
    assert sh2.status(gl.id) == ls.OFFLINE and sh2.shares[gl.id].pending
    client.down = False
    clock.t += 61
    drive(sh2, lists, client)
    assert client.sent == [["One"]] and sh2.status(gl.id) == ls.UP_TO_DATE


def test_refused_update_waits_for_retry_and_auto_off(env):
    clock, lists, gl, sh, client = env
    client.status = 400
    lists.rename(gl.id, "Bad name")
    clock.t += 61
    drive(sh, lists, client)
    clock.t += 31
    drive(sh, lists, client)
    assert sh.status(gl.id) == ls.FAILED
    clock.t += 3600
    drive(sh, lists, client)
    assert sh.shares[gl.id].fails == 1              # not retried by itself
    client.status = 0
    sh.retry(gl.id)
    drive(sh, lists, client)
    assert sh.status(gl.id) == ls.UP_TO_DATE and len(client.sent) == 1
    sh.set_auto(gl.id, False)
    lists.rename(gl.id, "Manual")
    clock.t += 3600
    drive(sh, lists, client)
    assert sh.status(gl.id) == ls.MANUAL and len(client.sent) == 1
    sh.retry(gl.id)                                 # "Update now"
    drive(sh, lists, client)
    assert len(client.sent) == 2 and sh.status(gl.id) == ls.UP_TO_DATE


def test_delete_prompt_logic(env):
    clock, lists, gl, sh, client = env
    other = lists.create("Other")
    assert sh.local_deleted(other.id, True) is None          # never shared: nothing to ask or remove
    assert sh.local_deleted(gl.id, False) is None            # kept on Community: just unlinked
    assert not sh.is_shared(gl.id) and gl.id not in sh.shares
    sh.mark_shared(gl.id, "srv1", gl)
    client.down = True
    assert sh.local_deleted(gl.id, True) == "srv1"
    lists.delete(gl.id)
    drive(sh, lists, client)
    assert sh.shares[gl.id].unpublish and client.removed == []   # offline: remembered
    client.down = False
    clock.t += 31
    drive(sh, lists, client)
    assert client.removed == ["srv1"] and gl.id not in sh.shares


# ------------------------------------------------------------------ offscreen UI smoke
def test_lists_page_share_state_and_delete(tmp_path, qapp, qtbot, monkeypatch):
    pytest.importorskip("pytestqt")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    from pspurp.core import Library, Settings
    from pspurp.ui import theme
    from pspurp.ui import lists_page as lp
    from pspurp.ui.context import AppContext
    from pspurp.ui.list_sync import ListSync
    theme.apply(qapp, dark=False)
    s = Settings()
    s.library_dir = str(tmp_path / "lib")
    s.check_updates = False
    s.save()
    ctx = AppContext(s, Library(tmp_path / "lib"))
    client = FakeClient()
    client.token = "x"
    ctx.community = client
    clock = Clock()
    ctx.list_sync = ListSync(ctx, ls.ListSharing(tmp_path / "shares.json", clock=clock), start=False)
    gl = ctx.lists.create("Shared one")
    ctx.lists.add_game(gl.id, GameRef(itch_url="https://a.itch.io/one", title="One"))
    ctx.list_sync.shared_by_hand(gl.id, "srv1", gl)
    page = lp.GameListsPage(ctx)
    qtbot.addWidget(page)
    page.show()
    page.select_list(gl.id)
    assert page.share_box.isVisible() and page.share_state.text() == ls.STATUS_TEXT[ls.UP_TO_DATE]
    assert page.share_auto.isChecked() and not page.share_retry.isVisible()
    client.down = True
    ctx.add_to_list(gl.id, [GameRef(itch_url="https://a.itch.io/two", title="Two")])
    assert page.share_state.text() == "Updating…"
    clock.t += 61
    ctx.list_sync.tick()
    qtbot.waitUntil(lambda: page.share_state.text() == "Will update when online", timeout=5000)
    assert page.share_retry.isVisible()
    client.down = False
    page.share_retry.click()
    qtbot.waitUntil(lambda: page.share_state.text() == ls.STATUS_TEXT[ls.UP_TO_DATE], timeout=5000)
    assert client.sent == [["One", "Two"]]
    page.share_auto.setChecked(False)
    assert not ctx.list_sync.sharing.get(gl.id).auto
    # another list isn't shared: no state row
    plain = ctx.lists.create("Plain")
    page.select_list(plain.id)
    assert not page.share_box.isVisible()
    # deleting the shared list asks about Community (default: remove)
    asked = []
    monkeypatch.setattr(lp, "confirm", lambda *a, **k: True)
    monkeypatch.setattr(lp, "ask_remove_from_community", lambda _p, name: asked.append(name) or True)
    page.delete_list(gl.id)
    assert asked == ["Shared one"]
    qtbot.waitUntil(lambda: client.removed == ["srv1"], timeout=5000)
    qtbot.waitUntil(lambda: gl.id not in ctx.list_sync.sharing.shares, timeout=5000)
    page.delete_list(plain.id)
    assert asked == ["Shared one"]


def test_ask_remove_from_community_names_both_answers(qtbot, monkeypatch):
    """Deleting a shared list: one app confirm whose second answer is a choice of its own, not "Cancel"."""
    pytest.importorskip("pytestqt")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from pspurp.ui import lists_page as lp, widgets
    seen = []

    def answer(pick):
        def fake(box):
            seen.append(sorted(b.text() for b in box.buttons()))
            next(b for b in box.buttons() if b.text() == pick).click()
        return fake
    monkeypatch.setattr(widgets, "run_modal", answer("Keep it shared"))
    assert lp.ask_remove_from_community(None, "Cozy") is False
    monkeypatch.setattr(widgets, "run_modal", answer("Remove from Community"))
    assert lp.ask_remove_from_community(None, "Cozy") is True
    assert seen == [["Keep it shared", "Remove from Community"]] * 2
