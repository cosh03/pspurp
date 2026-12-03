"""Shared compatibility verdicts: payloads, the chip each cached verdict gives (how sure it is), the server calls,
the import reporting them (opt-out) and the Discover card chip."""
import json

import pytest

from pspurp.core import compat_cache as CC
from pspurp.core import itch, renpy_convert as RC
from pspurp.core.community import CommunityClient

A = "renpy-r1-aaaa"


def V(verdict, upload=1, build=0, analyzer=A, at=1000, reasons=(), reports=1):
    return CC.Verdict("dev/game", 77, "renpy", upload, build, analyzer, verdict, list(reasons), reports, at)


def test_itch_path_and_payload():
    assert CC.itch_path("https://Dev.itch.io/My-Game/") == "dev/my-game"
    assert CC.itch_path("https://itch.io/games/free") == "" and CC.itch_path("") == ""
    p = CC.report_payload("https://dev.itch.io/game", None, "renpy", 5, 0, A, "no", ["live2d", "Bad Code", "live2d"])
    assert p == {"path": "dev/game", "game_id": 0, "engine": "renpy", "upload_id": 5, "build_id": 0,
                 "analyzer": A, "verdict": "NO", "reasons": ["live2d"]}
    assert CC.report_payload("https://example.com/x", 1, "renpy", 1, 0, A, "NO", []) is None
    assert CC.report_payload("https://dev.itch.io/game", 1, "renpy", 1, 0, A, "UNKNOWN", []) is None


def test_status_is_strict_about_no():
    assert CC.status([], A) == (CC.UNKNOWN, None)
    # a NO from this analyzer, game not updated since: certain
    assert CC.status([V("NO", at=2000)], A, "Mon, 01 Jan 1970 00:10:00 GMT")[0] == CC.NO
    # the game was updated on itch after the check: the NO may be stale → no "won't run"
    assert CC.status([V("NO", at=2000)], A, "Tue, 01 Dec 2026 10:00:00 GMT") == (CC.UNKNOWN, None)
    # a NO from another analyzer version is never shown as "won't run"
    assert CC.status([V("NO", analyzer="renpy-r0-old")], A)[0] == CC.UNKNOWN
    # MOSTLY / FULL hints from any version; risky reasons say "May not work"
    assert CC.status([V("MOSTLY", analyzer="old", reasons=["shaders"])], A)[0] == CC.MOSTLY
    assert CC.status([V("MOSTLY", reasons=["screen_gameplay"])], A)[0] == CC.RISKY_MOSTLY
    assert CC.status([V("FULL", at=5), V("NO", at=3, analyzer="x")], A)[0] == CC.FULL
    # with the game's uploads known: exact upload (+ build) match
    assert CC.status([V("NO", upload=1, build=9)], A, uploads=[(1, 9)])[0] == CC.NO
    assert CC.status([V("NO", upload=1, build=9)], A, uploads=[(1, 10)])[0] == CC.UNKNOWN
    assert CC.status([V("NO", upload=1)], A, uploads=[(1, 10)])[0] == CC.NO       # plain file upload: no builds
    assert CC.status([V("NO", upload=2)], A, uploads=[(1, 0)])[0] == CC.UNKNOWN
    assert CC.chip(CC.NO) == ("Won't run on PSP", "danger") and CC.chip("??")[0] == "Not checked yet"
    assert "Live2D" in CC.explain(V("NO", reasons=["live2d"]))


def fake_server():
    calls = []
    rows = [{"path": "dev/game", "game_id": 77, "engine": "renpy", "upload_id": 1, "build_id": 0, "analyzer": A,
             "verdict": "NO", "reasons": ["live2d"], "reports": 2, "checked_at": 1000}]

    def transport(method, url, headers, data):
        calls.append((method, url, json.loads(data) if data else None, "Authorization" in headers))
        if method == "GET":
            return 200, json.dumps({"verdicts": rows}).encode()
        return 201, b'{"ok": true, "verdict": "NO"}'
    return CommunityClient(token="tok", transport=transport), calls


def test_lookup_and_report_calls():
    client, calls = fake_server()
    found = CC.lookup(["dev/game", "dev/other", ""], [77, 0], client=client)
    assert [v.verdict for v in found["dev/game"]] == ["NO"] and found["dev/other"] == []
    method, url, _, auth = calls[0]
    assert method == "GET" and url.endswith("/verdicts?paths=dev/game,dev/other&ids=77") and not auth
    CC.report({"path": "dev/game"}, client=client)
    assert calls[1][:3] == ("POST", client.base_url + "/verdicts", {"path": "dev/game"}) and not calls[1][3]


def test_import_reports_the_check_unless_switched_off(monkeypatch):
    sent = []
    monkeypatch.setattr(CC, "report", lambda payload, client=None: sent.append(payload))
    game = itch.ItchGame("https://dev.itch.io/game", "Game", game_id=77)
    up = itch.Upload(5, "game-pc.zip", 10, build_id=3)
    chk = RC.CheckResult(verdict="NO", codes=["live2d"], analyzer=A)
    monkeypatch.setattr(CC, "sharing_on", lambda: True)
    itch._share_check(game, up, chk)
    for t in __import__("threading").enumerate():
        if t.name == "compat-report":
            t.join(5)
    assert sent == [{"path": "dev/game", "game_id": 77, "engine": "renpy", "upload_id": 5, "build_id": 3,
                     "analyzer": A, "verdict": "NO", "reasons": ["live2d"]}]
    monkeypatch.setattr(CC, "sharing_on", lambda: False)
    assert CC.report_in_background({"path": "x/y"}) is None
    itch._share_check(game, up, RC.CheckResult())     # no analyzer: nothing to share
    assert len(sent) == 1


def test_discover_card_chip(qtbot, monkeypatch):
    from pspurp.core.settings import Settings
    from pspurp.ui.context import AppContext
    from pspurp.ui.discover_page import CompatLoader, CoverLoader, GamesModel
    ctx = AppContext(Settings())
    model = GamesModel(ctx, CoverLoader(ctx.itch_http))
    g = itch.ItchGame("https://dev.itch.io/game", "Game", engines=["renpy"])
    other = itch.ItchGame("https://dev.itch.io/pico", "Pico", engines=["pico8"])
    asked = []
    monkeypatch.setattr(CC, "lookup", lambda paths, ids=(), client=None: asked.append(list(paths)) or {
        "dev/game": [V("NO", analyzer=RC.analyzer_version(), reasons=["live2d"])]})
    assert model.compat_status(g) == ("", None) and model.compat_status(other) == ("", None)
    qtbot.waitUntil(lambda: model.compat.cache.get("dev/game") is not None, timeout=3000)
    assert asked == [["dev/game"]]
    assert model.compat_status(g)[0] == CC.NO
    assert isinstance(model.compat, CompatLoader)
    ctx.settings.renpy_games = False
    assert model.compat_status(g) == ("", None)
