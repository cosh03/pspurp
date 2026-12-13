"""Hardening found in the 2026-12 desktop review: untrusted names/paths never escape their folder."""
from pathlib import Path

from pspurp.core import sync


def test_delete_managed_ignores_paths_outside_the_game_folder(tmp_path: Path) -> None:
    game = tmp_path / "GAME" / "x"
    game.mkdir(parents=True)
    (game / "a.bin").write_bytes(b"1")
    outside = tmp_path / "GAME" / "keep.txt"
    outside.write_text("keep")
    sync._delete_managed(game, ["../keep.txt", str(outside), "a.bin"])
    assert outside.exists()
    assert not (game / "a.bin").exists()


def test_rel_inside() -> None:
    assert sync._rel_inside("DATA/a.bin")
    assert not sync._rel_inside("../a")
    assert not sync._rel_inside("a/../../b")
    assert not sync._rel_inside("/etc/x")
    assert not sync._rel_inside("C:/x")
    assert not sync._rel_inside("")


def test_python_errors_go_to_crash_log(tmp_path, monkeypatch):
    import sys
    import threading
    from pspurp.ui import app
    seen = []
    monkeypatch.setattr(sys, "excepthook", lambda *a: seen.append("sys"))
    monkeypatch.setattr(threading, "excepthook", lambda a: seen.append("thread"))
    with open(tmp_path / "crash.log", "a", encoding="utf-8") as f:
        app._log_python_errors(f)
        try:
            raise ValueError("slot boom")
        except ValueError:
            sys.excepthook(*sys.exc_info())
        t = threading.Thread(target=lambda: 1 / 0, name="worker-x")
        t.start()
        t.join()
    log = (tmp_path / "crash.log").read_text(encoding="utf-8")
    assert "ValueError: slot boom" in log and "thread worker-x" in log and "ZeroDivisionError" in log
    assert seen == ["sys", "thread"]   # the previous hooks still run


def test_data_folder_error_at_start_is_a_message_box(monkeypatch):
    """A permission / disk error on the data folder: "PSPURP can't start" with a sentence, not a console traceback."""
    from pspurp.ui import app
    shown = []
    monkeypatch.setattr(app, "_enable_crash_log", lambda: None)
    monkeypatch.setattr(app, "create_app", lambda argv=None: None)
    monkeypatch.setattr(app, "_quit_on_signals", lambda _a: None)

    def denied():
        raise PermissionError(13, "Permission denied", "/home/x/.local/share/pspurp")
    monkeypatch.setattr(app, "AppContext", denied)
    monkeypatch.setattr(app, "show_error", lambda _p, msg, title="": shown.append((title, msg)))
    assert app.main([]) == 1
    assert shown[0][0] == "PSPURP can't start" and "Permission denied" in shown[0][1] and "Errno" not in shown[0][1]


def test_stale_downloaded_engine_does_not_shadow_newer_bundled_one(tmp_path, monkeypatch):
    import json
    from pspurp.core import paths, updates
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path))
    bundled = paths.bundled_engine_eboot()
    bundled_build = paths.engine_build_of(bundled.parent)
    assert bundled_build > 0
    d = paths.app_data_dir() / "engine"
    d.mkdir(parents=True)
    (d / "EBOOT.PBP").write_bytes(b"old")
    (d / "engine.json").write_text(json.dumps({"build": bundled_build - 1, "tag": "old"}))
    assert paths.engine_eboot() == bundled
    assert updates.installed_engine_info()["build"] == bundled_build
    (d / "engine.json").write_text(json.dumps({"build": bundled_build + 1, "tag": "new"}))
    assert paths.engine_eboot() == d / "EBOOT.PBP"
    assert updates.installed_engine_info()["build"] == bundled_build + 1


def test_settings_save_from_many_threads(tmp_path):
    import json
    import threading
    from pspurp.core.settings import Settings
    s, f, errors = Settings(), tmp_path / "settings.json", []

    def worker(i):
        try:
            for j in range(30):
                s.extra[f"k{i}"] = j
                s.save(f)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors and json.loads(f.read_text())["extra"]
