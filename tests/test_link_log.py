"""core/link_log: per-card JSON-lines log, newest MAX kept, bad lines skipped, no card id = not persisted."""
from pspurp.core import link_log
from pspurp.core.link_log import LinkLog


def test_add_load_and_trim(tmp_path, monkeypatch):
    monkeypatch.setattr(link_log, "MAX", 5)
    monkeypatch.setattr(link_log, "SLACK", 2)
    log = LinkLog(tmp_path)
    for i in range(9):
        log.add("6b0be8a237854ffc", "ok", f"sync {i}", "d", when=1000 + i)
    lines = log.path("6b0be8a237854ffc").read_text().splitlines()
    assert len(lines) <= 5 + 2
    got = LinkLog(tmp_path).load("6b0be8a237854ffc")
    assert [e.text for e in got] == [f"sync {i}" for i in range(4, 9)]
    assert got[-1].when == 1008 and got[-1].level == "ok"


def test_bad_lines_unknown_level_and_no_card(tmp_path):
    log = LinkLog(tmp_path)
    log.add("abc", "weird", "x")
    with log.path("abc").open("a") as f:
        f.write("not json\n{}\n")
    got = log.load("abc")
    assert [(e.level, e.text) for e in got] == [("info", "x")]
    log.add("", "info", "no card yet")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["abc.jsonl"]
    assert log.path("../evil").name == "___evil.jsonl"
