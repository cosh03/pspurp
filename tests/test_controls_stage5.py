"""Controls stage 5: public per-game presets (core helpers, community client with a fake server, offscreen UI)."""
import json
import os

import pytest

from conftest import make_game
from pspurp.core import controls as C, import_game
from pspurp.core.community import CommunityClient, CommunityError

URL = "https://dev.itch.io/tiny-quest"


class FakePresets:
    """Just the /presets part of pspurp-community."""

    def __init__(self):
        self.calls = []
        self.offline = False
        self.joined = True
        self.presets = [
            {"id": "a" * 16, "name": "Keyboard-ish", "description": "Cross = Shift", "engine": "easyrpg",
             "controls": {"stick": "dpad", "mouse": "", "inputs": {"CROSS": "rpg:shift", "CIRCLE": "rpg:cancel",
                                                                   "SQUARE": "rpg:decision <evil>"}},
             "use_count": 3, "author": {"username": "ann", "display_name": "Ann"}, "itch_game_id": 99,
             "itch_url": URL},
        ]
        self.mine = []

    def __call__(self, method, url, headers, data):
        if self.offline:
            raise OSError("no network")
        path = url.split("pspurp.test", 1)[1]
        body = json.loads(data) if data else None
        self.calls.append((method, path, body))
        me = {"user": {"id": 7, "username": "cosh03"}, "joined": self.joined, "admin": False}

        def ok(d, status=200):
            return status, json.dumps(d).encode()
        if path == "/auth/itch":
            return ok({"token": "v1.s", **me})
        if path == "/me":
            return ok(me)
        if path.startswith("/presets?") and method == "GET":
            return ok({"items": sorted(self.presets, key=lambda p: -p["use_count"])})
        if path == "/presets" and method == "POST":
            p = {"id": "b" * 16, "use_count": 0, "author": {"username": "cosh03"}, **body}
            self.presets.append(p)
            self.mine.append(p)
            return ok({"id": p["id"]}, 201)
        if path == "/my/presets":
            return ok({"items": self.mine})
        if path.endswith("/used"):
            p = next(p for p in self.presets if p["id"] == path.split("/")[2])
            p["use_count"] += 1
            return ok({"counted": True, "use_count": p["use_count"]})
        if path.startswith("/presets/") and method == "PATCH":
            p = next(p for p in self.mine if p["id"] == path.split("/")[2])
            p.update(body)
            return ok({"id": p["id"]})
        if path.startswith("/presets/") and method == "DELETE":
            self.mine = [p for p in self.mine if p["id"] != path.split("/")[2]]
            self.presets = [p for p in self.presets if p["id"] != path.split("/")[2]]
            return ok({"ok": True})
        return 404, b'{"error":"not_found","message":"Nothing here."}'


@pytest.fixture
def rm(tmp_path, lib):
    rec = import_game(make_game(tmp_path / "src" / "Tiny", title="Tiny Quest", full_package=True), lib)
    return rec


@pytest.fixture
def itch_rm(lib, rm):
    rec = lib.get(rm.id)
    rec.itch_url, rec.itch_game_id = "https://Dev.itch.io/Tiny-Quest/", 99
    lib.save()
    return rec


@pytest.fixture
def server():
    return FakePresets()


def client(server, token="v1.s"):
    return CommunityClient(token, transport=server, base_url="https://pspurp.test")


# ---- core -------------------------------------------------------------------------------------------------------
def test_itch_key_and_local_games(lib, rm, itch_rm):
    assert C.norm_itch_url("https://Dev.itch.io/Tiny-Quest/?a=1#x") == URL
    assert C.norm_itch_url("https://example.com/x") == "" and C.norm_itch_url("") == ""
    assert C.itch_key(itch_rm) == (99, URL) and C.can_share_public(itch_rm)
    rec = lib.get(rm.id)
    rec.itch_url, rec.itch_game_id = "", 0
    assert not C.can_share_public(rec)          # local game: never shared or shown


def test_payload_round_trip_and_use(lib, itch_rm):
    m = C.resolve(lib, itch_rm) or C.find_preset("easyrpg-default", lib, "easyrpg")
    m = C._copy(m)
    m.set("CROSS", "rpg:shift ~rpg:cancel bad;action")
    pub = C.to_public(m)
    assert pub["inputs"]["CROSS"] == "rpg:shift ~rpg:cancel" and set(pub) == {"stick", "mouse", "inputs"}
    assert len(json.dumps(pub)) < C.PUBLIC_MAX_BYTES
    back = C.from_public("easyrpg", {"inputs": {"cross": "rpg:decision", "HOME": "rpg:shift", "L": 5}, "stick": "x"})
    assert back.inputs == {"CROSS": "rpg:decision"} and back.stick == ""
    C.use_public(lib, itch_rm.id, "easyrpg", {"stick": "dpad", "inputs": {"CROSS": "rpg:shift"}})
    r = C.resolve(lib, lib.get(itch_rm.id))
    assert r.inputs["CROSS"] == "rpg:shift" and r.inputs["CIRCLE"] == "none" and r.stick == "dpad"
    assert r.preset == "easyrpg-default" and not C.assignment(lib.get(itch_rm.id)).get("auto")
    with pytest.raises(C.PSPURPError):
        C.use_public(lib, itch_rm.id, "love", {"inputs": {"CROSS": "key:a"}})


def test_client_presets_cache_publish_used(server):
    c = client(server)
    items = c.game_presets(99, URL, "easyrpg")
    assert items[0].name == "Keyboard-ish" and items[0].used_text == "Used by 3 players"
    assert c.game_presets(99, URL, "easyrpg")[0].id == items[0].id
    assert len([x for x in server.calls if x[1].startswith("/presets?")]) == 1      # cached
    assert "game_id=99" in server.calls[0][1] and "engine=easyrpg" in server.calls[0][1]
    c.clock = lambda: 1e12                                                            # five minutes later
    c.game_presets(99, URL, "easyrpg")
    assert len([x for x in server.calls if x[1].startswith("/presets?")]) == 2
    assert c.preset_used("a" * 16) == 4
    pid = c.publish_preset(99, URL, "easyrpg", "Mine", "", {"inputs": {"CROSS": "rpg:shift"}})
    assert pid == "b" * 16 and [p.name for p in c.my_presets()] == ["Mine"]
    c.update_preset(pid, name="Mine v2")
    assert c.my_presets()[0].name == "Mine v2"
    c.unshare_preset(pid)
    assert c.my_presets() == []
    with pytest.raises(CommunityError):
        c.publish_preset(0, "", "easyrpg", "x", "", {})
    assert c.game_presets(0, "") == []
    server.offline = True
    with pytest.raises(CommunityError) as e:
        c.game_presets(1, URL, fresh=True)
    assert e.value.code == "offline"


# ---- UI (offscreen) ---------------------------------------------------------------------------------------------
@pytest.fixture
def ctx(lib, qapp, server, tmp_path):
    pytest.importorskip("pytestqt")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from pspurp.core import Settings
    from pspurp.ui import theme
    from pspurp.ui.context import AppContext
    theme.apply(qapp, dark=False)
    s = Settings()
    s.library_dir = str(lib.root)
    s.check_updates = False
    c = AppContext(s, lib)
    c.itch_token = "itch-token"
    c.community = client(server)
    return c


def test_editor_shows_uses_and_shares_presets(ctx, itch_rm, server, qtbot, monkeypatch):
    from PySide6.QtWidgets import QDialog
    from pspurp.ui import public_presets as PP
    from pspurp.ui.controls_editor import ControlsEditorDialog
    dlg = ControlsEditorDialog(ctx, game_id=itch_rm.id)
    qtbot.addWidget(dlg)
    dlg.show()
    box = dlg.public_box
    qtbot.waitUntil(lambda: bool(box.items) and box.isVisible(), timeout=5000)
    assert "Used by 3 players" in box.rows.itemAt(0).widget().findChildren(PP.QLabel)[0].text()
    assert dlg.share_btn.isEnabled()
    # preview draws the shared controls; "Use this" copies them into the game and pings once
    pv = PP.PresetPreviewDialog(box.items[0], {}, dlg)
    qtbot.addWidget(pv)
    assert pv.drawing.texts["CROSS"] == "Shift" and pv.drawing.texts["SQUARE"] == "Confirm"
    box.use(box.items[0])
    m = C.resolve(ctx.library, ctx.library.get(itch_rm.id))
    assert m.inputs["CROSS"] == "rpg:shift" and dlg.m.inputs["CROSS"] == "rpg:shift"
    qtbot.waitUntil(lambda: any(p.endswith("/used") for _m, p, _b in server.calls), timeout=5000)
    # share: the dialog shows what goes out and publishes it
    sd = PP.SharePresetDialog(ctx, itch_rm.id, dlg.m, dlg)
    qtbot.addWidget(sd)
    text = sd.preview.toPlainText()
    assert URL in text and "CROSS: rpg:shift" in text
    sd.name.setText("My layout")
    sd.share()
    qtbot.waitUntil(lambda: sd.result() == QDialog.DialogCode.Accepted, timeout=5000)
    sent = [b for m_, p, b in server.calls if p == "/presets" and m_ == "POST"][0]
    assert sent["itch_game_id"] == 99 and sent["itch_url"] == URL and sent["controls"]["inputs"]["CROSS"] == "rpg:shift"
    # Settings → My shared presets: list, update from the game, unshare
    my = PP.MySharedPresets(ctx)
    qtbot.addWidget(my)
    my.show()
    qtbot.waitUntil(lambda: my.tree.topLevelItemCount() == 1, timeout=5000)
    assert my.tree.topLevelItem(0).text(1) == "Tiny Quest"
    my.tree.setCurrentItem(my.tree.topLevelItem(0))
    assert my.update_btn.isEnabled()
    # signing out / in on the same Settings page updates the box
    ctx.itch_token = None
    ctx.itch_changed.emit()
    assert my.tree.topLevelItemCount() == 0 and not my.unshare_btn.isEnabled()
    # the sign-in line has its own button doing it here (membership.py), not "(Discover)"
    assert my.member.text.text() == "Sign in to itch.io and join the community to share presets."
    assert my.member.action.text() == "Sign in to itch.io" and not my.member.isHidden()
    ctx.itch_token = "itch-token"
    ctx.itch_changed.emit()
    qtbot.waitUntil(lambda: my.tree.topLevelItemCount() == 1, timeout=5000)
    my.tree.setCurrentItem(my.tree.topLevelItem(0))
    monkeypatch.setattr(PP, "confirm", lambda *a, **k: True)
    my._unshare()
    qtbot.waitUntil(lambda: my.tree.topLevelItemCount() == 0, timeout=5000)


def test_local_game_and_offline_hide_the_section(ctx, lib, rm, server, qtbot):
    from pspurp.ui.controls_editor import ControlsEditorDialog
    from pspurp.ui.public_presets import PublicPresetsBox
    dlg = ControlsEditorDialog(ctx, game_id=rm.id)          # no itch link
    qtbot.addWidget(dlg)
    assert not dlg.share_btn.isEnabled() and "itch.io" in dlg.share_btn.toolTip()
    assert not dlg.public_box.isVisible()
    assert not any(p.startswith("/presets") for _m, p, _b in server.calls)
    rec = lib.get(rm.id)
    rec.itch_url = URL
    lib.save()
    server.offline = True
    box = PublicPresetsBox(ctx, rm.id)
    qtbot.addWidget(box)
    box.show()
    qtbot.waitUntil(lambda: not box.isVisible(), timeout=5000)
    qtbot.wait(100)
    assert not box.isVisible()
