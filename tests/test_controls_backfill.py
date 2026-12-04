"""Games imported before controls detection existed get scanned (editor open / app-start backfill) and their Auto
controls, unless they already have controls of their own."""
from pspurp.core import controls as C
from pspurp.core import controls_detect as D
from pspurp.core.library import GameRecord, Library

MAIN = '''
function love.keypressed(key)
    if key == "tab" then inside = not inside end
    if key == "e" then use() end
end
function love.update(dt)
    if love.keyboard.isDown("left", "a") then x = x - 1 end
    if love.keyboard.isDown("right", "d") then x = x + 1 end
    if love.keyboard.isDown("space") then fire() end
    mx, my = love.mouse.getPosition()
end
'''


def _love_game(lib, gid, controls=None):
    rec = GameRecord(id=gid, title=gid, system="love", folder=gid.upper(), launcher_folder=gid)
    d = lib.game_dir(gid) / "game"
    d.mkdir(parents=True)
    (d / "main.lua").write_text(MAIN)
    lib.add_record(rec)
    if controls is not None:
        r = lib.get(gid)
        r.controls = controls
        lib.save()
    return lib.get(gid)


def test_old_game_gets_detected_and_auto(tmp_path):
    lib = Library(tmp_path / "lib")
    rec = _love_game(lib, "old")
    assert not C.auto_info(rec)
    assert D.ensure_detected(lib, rec)
    rec = lib.get("old")
    used = C.auto_info(rec).get("used") or []
    assert "key:tab" in used and "key:e" in used
    assert C.assignment(rec).get("auto")                  # Auto controls: sync writes controls.cfg
    assert not D.ensure_detected(lib, rec)                # scanned once only


def test_backfill_keeps_the_owners_own_controls(tmp_path):
    lib = Library(tmp_path / "lib")
    _love_game(lib, "a")
    own = {"preset": "love-gamepad", "overrides": {"CROSS": "key:z"}, "updated": "2026-01-01T00:00:00"}
    _love_game(lib, "b", controls=dict(own))
    assert D.backfill(lib) == 2
    assert C.assignment(lib.get("a")).get("auto")
    b = lib.get("b")
    assert not C.assignment(b).get("auto") and C.assignment(b)["overrides"] == {"CROSS": "key:z"}
    assert "key:tab" in (C.auto_info(b).get("used") or [])   # still detected: the PSP pickers list it
    assert D.backfill(lib) == 0


def test_wrapper_copy_beside_the_game_is_not_scanned(tmp_path):
    """Older library copies: games/<id>/game/{love_psp.lua, extras.lua, ...} + games/<id>/game/game/ (the game)."""
    lib = Library(tmp_path / "lib")
    rec = GameRecord(id="w", title="w", system="love", folder="W", launcher_folder="w")
    outer = lib.game_dir("w") / "game"
    (outer / "game").mkdir(parents=True)
    (outer / "extras.lua").write_text('function love.keypressed(k) end\nif mode == "r" then x() end\n'
                                      'if m ~= "/" then y() end\n')
    (outer / "love_psp.lua").write_text("-- wrapper\n")
    (outer / "game" / "main.lua").write_text(MAIN)
    lib.add_record(rec)
    assert D.ensure_detected(lib, lib.get("w"))
    used = C.auto_info(lib.get("w")).get("used") or []
    assert "key:tab" in used and "key:r" not in used and "key:/" not in used


def test_old_detection_is_redone_once(tmp_path):
    lib = Library(tmp_path / "lib")
    rec = _love_game(lib, "v1")
    rec.controls_auto = {"version": 1, "used": ["key:r"], "inputs": {"CROSS": "key:r"}, "seen": ["key:q"]}
    lib.save()
    assert D.ensure_detected(lib, lib.get("v1"))
    info = C.auto_info(lib.get("v1"))
    assert info["version"] == D.DETECT_VERSION and "key:r" not in info.get("used", [])
    assert info.get("seen") == ["key:q"]                 # what the PSP saw in play is kept
    assert not D.ensure_detected(lib, lib.get("v1"))
