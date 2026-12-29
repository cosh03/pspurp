"""PSP/PSPURP/last_sync.json: the report builder and the atomic writer."""
import json

from pspurp.core import sync_report as sr


def test_build_report_schema_caps_and_counts():
    t = sr.Tally(added=[f"Game {i}" for i in range(60)], updated=["Beta"], removed=["Gone"], imported=["Stranger"],
                 saves_backed_up={"a", "b"}, saves_pushed={"b"}, notes=["PSPURP launcher updated", ""])
    failed = {f"T{i}": "boom" for i in range(30)}
    r = sr.build_report(t, failed, 1000, 900, stamp="123abcd", now=1700000000.7)
    assert list(r) == ["version", "stamp", "time", "added", "updated", "removed", "imported", "saves_backed_up",
                       "saves_pushed", "problems", "free_before_mb", "free_after_mb", "notes"]
    assert r["version"] == 1 and r["stamp"] == "123abcd" and r["time"] == 1700000000
    assert len(r["added"]) == 50 and r["added"][0] == "Game 0"
    assert r["updated"] == ["Beta"] and r["removed"] == ["Gone"] and r["imported"] == ["Stranger"]
    assert r["saves_backed_up"] == 2 and r["saves_pushed"] == 1
    assert len(r["problems"]) == 20 and r["problems"][0] == "T0: boom"
    assert r["free_before_mb"] == 1000 and r["free_after_mb"] == 900
    assert r["notes"] == ["PSPURP launcher updated"]


def test_stamps_are_unique_and_free_space_unknown_is_null(tmp_path):
    assert sr.new_stamp() != sr.new_stamp()
    assert sr.free_mb(tmp_path / "missing") is None
    r = sr.build_report(sr.Tally(), {}, None, None)
    assert r["free_before_mb"] is None and r["problems"] == [] and r["added"] == []


def test_action_note():
    assert sr.action_note("Update the PSPURP launcher") == "PSPURP launcher updated"
    assert sr.action_note("Install RetroArch (for Game Boy / GBA / NES games)") == \
        "RetroArch (for Game Boy / GBA / NES games) installed"
    assert sr.action_note("Update the PSPURP game list") == ""
    assert sr.action_note("RetroArch settings for the PSP") == "RetroArch settings for the PSP"


def test_write_report_atomic_utf8(tmp_path):
    card = tmp_path / "card"
    card.mkdir()
    r = sr.build_report(sr.Tally(added=["Ökami Ü – “1”"]), {}, 5, 4)
    p = sr.write_report(card, r)
    assert p == card / "PSP" / "PSPURP" / "last_sync.json"
    assert json.loads(p.read_text("utf-8")) == r
    assert "Ökami Ü – “1”" in p.read_text("utf-8")          # the launcher's font has these: written as they are
    assert [x.name for x in p.parent.iterdir()] == ["last_sync.json"]       # no temp file left behind
    r2 = dict(r, stamp="next")
    sr.write_report(card, r2)
    assert json.loads(p.read_text("utf-8"))["stamp"] == "next"


def test_report_titles_are_ones_the_launcher_can_draw():
    t = sr.Tally(added=["ゆめにっき", "Café"], updated=["東方 Project"], removed=["Привет"], imported=["한국"],
                 notes=["“夢” updated"])
    r = sr.build_report(t, {"ゆめにっき 2": "it broke"}, None, None)
    assert r["added"] == ["yumenitki", "Café"] and r["updated"] == ["DongFang Project"]
    assert r["removed"] == ["Privet"] and r["imported"] == ["HanGug"]
    assert r["problems"] == ["yumenitki 2: it broke"] and r["notes"] == ["“Meng” updated"]


def test_write_safely_never_raises(tmp_path):
    blocker = tmp_path / "card"
    blocker.write_text("not a folder")          # PSP/PSPURP can't be created under a file
    assert sr.write_safely(blocker, sr.Tally(), {}, None) is None
