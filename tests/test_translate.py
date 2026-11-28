"""Translator core: extraction (real + synthetic LCF), .po output as the engine parses it, placeholders,
width checks, the pipeline with a fake model (retry, review, resume, cancel), provider request shapes."""
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from conftest import PSP_EASYRPG, chunk, lcf_str, make_game
from rpg_pocket.core import lcf
from rpg_pocket.core.errors import Cancelled
from rpg_pocket.core.jobs import CancelToken
from rpg_pocket.core.translate import checks, extract as ex, po, prompts
from rpg_pocket.core.translate import (AnthropicProvider, ClaudeCodeProvider, OpenAICompatProvider, Options,
                                       ProgressText, UnsupportedLanguageError, estimate, list_translations,
                                       target_language, translate_game)
from rpg_pocket.core.translate.providers import LLMRequest, LLMResponse, SystemBlock, Usage, parse_json_answer

SPACE_FUNERAL = PSP_EASYRPG / "release" / "PSP" / "GAME" / "SpaceFuneral"


# ------------------------------------------------------------------------------------- synthetic LCF
def ber(n):
    return lcf.write_ber(n)


def cmd(code, indent=0, s="", params=(), enc="cp1252"):
    b = s.encode(enc)
    return ber(code) + ber(indent) + ber(len(b)) + b + ber(len(params)) + b"".join(ber(p) for p in params)


def commands(*cmds):
    return b"".join(cmds) + b"\x00\x00\x00\x00"


def struct_array(items):
    """items: [(id, bytes of chunks)] -> Array<Struct>."""
    return ber(len(items)) + b"".join(ber(i) + body + b"\x00" for i, body in items)


def s_chunk(cid, text, enc="cp1252"):
    return chunk(cid, text.encode(enc))


def event_list(enc="cp1252"):
    return commands(
        cmd(10130, 0, "Hero", (2, 0, 0), enc),                 # face Hero#2
        cmd(10110, 0, "Hello \\C[2]there\\C[0]!", (), enc),
        cmd(20110, 0, "Second line.", (), enc),
        cmd(10140, 0, "", (0,), enc),
        cmd(20140, 1, "Yes", (0,), enc),
        cmd(10110, 1, "Inside the branch", (), enc),            # deeper indent: not an option
        cmd(20140, 1, "No", (1,), enc),
        cmd(20140, 1, "", (4,), enc),                          # cancel branch: never translated
        cmd(20141, 1, "", (), enc),
        cmd(10610, 0, "Bob", (1,), enc),
        cmd(12010, 0, "Bob", (5, 1, 1), enc),
        cmd(10620, 0, "Knight", (1,), enc),
        cmd(10130, 0, "", (0, 0, 0), enc),                     # face cleared
        cmd(10110, 0, "Bye.", (), enc),
    )


def make_text_game(dest: Path, enc="cp1252", jp=False) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    name = "勇者" if jp else "Alex"
    actors = struct_array([(1, s_chunk(0x01, name, enc) + s_chunk(0x02, "Hero", enc) + s_chunk(0x03, "Hero1", enc))])
    items = struct_array([(1, s_chunk(0x01, "Potion", enc) + s_chunk(0x02, "Heals 50 HP.", enc))])
    terms = s_chunk(0x72, "はじめから" if jp else "New Game", enc) + s_chunk(0x73, "Load", enc) + b"\x00"
    system = chunk(0x11, ("タイトル" if jp else "Title").encode(enc)) + chunk(0x13, b"System") + b"\x00"
    common = struct_array([(1, s_chunk(0x01, "CE", enc) + chunk(0x16, event_list(enc)))])
    troop_page = struct_array([(1, chunk(0x0C, commands(cmd(10110, 0, "Battle talk", (), enc))))])
    troops = struct_array([(1, s_chunk(0x01, "Slimes", enc) + chunk(0x0B, troop_page))])
    body = (chunk(0x0B, actors) + chunk(0x0D, items) + chunk(0x0F, troops) + chunk(0x15, terms)
            + chunk(0x16, system) + chunk(0x19, common))
    (dest / "RPG_RT.ldb").write_bytes(lcf_str("LcfDataBase") + body)
    infos = struct_array([(0, s_chunk(0x01, "Project") + chunk(0x04, ber(0))),
                          (1, s_chunk(0x01, "Town", enc) + chunk(0x04, ber(1))),
                          (2, s_chunk(0x01, "Area", enc) + chunk(0x04, ber(2)))])
    (dest / "RPG_RT.lmt").write_bytes(lcf_str("LcfMapTree") + infos + ber(2) + ber(0) + ber(1) + ber(0))
    page = struct_array([(1, chunk(0x34, event_list(enc)))])
    events = struct_array([(1, s_chunk(0x01, "Guard", enc) + chunk(0x02, ber(3)) + chunk(0x05, page))])
    (dest / "Map0001.lmu").write_bytes(lcf_str("LcfMapUnit") + chunk(0x51, events))
    (dest / "RPG_RT.ini").write_bytes(b"[RPG_RT]\r\nGameTitle=Text Quest\r\n")
    if jp:
        (dest / "Title").mkdir()
        (dest / "Title" / "タイトル.png").write_bytes(b"png")
    return dest


def test_synthetic_extraction_matches_engine_rules(tmp_path):
    s = ex.extract(make_text_game(tmp_path / "g"))
    by = {}
    for u in s.units.values():
        by.setdefault((u.file, u.context, u.source), u)
    msg = by[("Map0001.po", "", "Hello \\C[2]there\\C[0]!\nSecond line.")]
    assert msg.face == "Hero#2" and msg.width == ex.MSG_WIDTH_FACE
    assert msg.max_lines == 2          # the following choice (2 options) shares the box
    ch = by[("Map0001.po", "", "Yes\nNo")]
    assert ch.kind == "choice" and ch.choices == 2
    assert ("Map0001.po", "", "Inside the branch") in by
    assert ("Map0001.po", "actors.name", "Bob") in by
    assert ("Map0001.po", "actors.title", "Knight") in by
    bye = by[("Map0001.po", "", "Bye.")]
    assert bye.face == "" and bye.width == ex.MSG_WIDTH
    assert ("RPG_RT.ldb.common.po", "", "Yes\nNo") in by
    assert ("RPG_RT.ldb.battle.po", "", "Battle talk") in by
    assert ("RPG_RT.ldb.po", "actors.name", "Alex") in by
    assert ("RPG_RT.ldb.po", "actors.title", "Hero") in by
    assert not any(k[2] == "Hero1" for k in by)          # character graphic name: not text
    assert ("RPG_RT.ldb.po", "items.description", "Heals 50 HP.") in by
    assert ("RPG_RT.ldb.po", "terms.new_game", "New Game") in by
    assert ("RPG_RT.lmt.po", "", "Town") in by
    assert not any(k[2] in ("Area", "Project") for k in by)  # lcftrans: real maps only
    # story order: database, map names, maps, then common + battle events
    order = [sc.sid for sc in s.scenes]
    assert order.index("db.terms") < order.index("lmt") < order.index("map1.e1.p1") < order.index("ce1")


def test_japanese_encoding_detected_and_pinned(tmp_path):
    g = make_text_game(tmp_path / "jp", enc="cp932", jp=True)
    guess = ex.detect_encoding(g)
    assert guess.codepage == 932 and guess.confident
    s = ex.extract(g)
    assert any(u.source == "はじめから" and u.context == "terms.new_game" for u in s.units.values())
    assert ex.pin_encoding(g, 932)
    assert ex.ini_encoding(g) == 932
    assert b"GameTitle=Text Quest" in (g / "RPG_RT.ini").read_bytes()
    assert not ex.pin_encoding(g, 1252)                 # never overrides an existing setting
    # western game with only ASCII
    assert ex.detect_encoding(make_text_game(tmp_path / "w")).source == "ascii"


@pytest.mark.skipif(not SPACE_FUNERAL.exists(), reason="Space Funeral not available")
def test_space_funeral_extraction():
    s = ex.extract(SPACE_FUNERAL)
    kinds = {}
    for u in s.units.values():
        kinds[u.kind] = kinds.get(u.kind, 0) + 1
    assert kinds["message"] > 500 and kinds["choice"] > 20 and kinds["db"] > 300 and kinds["mapname"] > 50
    assert any(u.context == "terms.new_game" and u.source == "Blood" for u in s.units.values())
    assert any(u.source == "Yes\nNo" and u.kind == "choice" for u in s.units.values())
    assert {"RPG_RT.ldb.po", "RPG_RT.ldb.battle.po", "RPG_RT.lmt.po", "Map0001.po"} <= set(s.files)
    assert s.skipped == 0


# ------------------------------------------------------------------------------------- .po files
def test_po_round_trip_as_engine_reads_it():
    entries = [
        po.PoEntry("terms.new_game", "Blood", "Nueva sangre", ["terms new_game"]),
        po.PoEntry("", 'He said "hi"\\nope\nline 2', 'Dijo "hola"\nlínea 2 ñ'),
        po.PoEntry("", "Yes\nNo", "Sí\nNo"),
        po.PoEntry("", "untranslated", ""),
        po.PoEntry("actors.name", "Bob", "Roberto"),
    ]
    text = po.render_po(entries, "Game", "es")
    d = po.parse_po(text)
    assert d["terms.new_game"]["Blood"] == "Nueva sangre"
    assert d[""]['He said "hi"\\nope\nline 2'] == 'Dijo "hola"\nlínea 2 ñ'
    assert d[""]["Yes\nNo"] == "Sí\nNo"
    assert "untranslated" not in d[""]
    assert d["actors.name"]["Bob"] == "Roberto"
    with pytest.raises(ValueError):
        po.parse_po('msgid ""\nmsgstr ""\n\nmsgid "a"\n\nmsgstr "b"\n')  # engine errors on this too


def test_write_language_and_list(tmp_path):
    g = tmp_path / "g"
    g.mkdir()
    (g / "language").mkdir()   # engine matches the folder case-insensitively: reuse it
    po.write_language(g, "Espanol", {"RPG_RT.ldb.po": po.render_po([po.PoEntry("terms.new_game", "Blood", "Sangre")])},
                      po.render_meta("Español", "es", "Auto"))
    assert not (g / "Language").exists() or (g / "language").samefile(g / "Language")
    out = list_translations(g)
    assert len(out) == 1 and out[0].name == "Español" and out[0].code == "es" and out[0].made_by_rpg_pocket
    meta = (g / "language" / "Espanol" / "meta.ini").read_text("utf-8")
    assert "[Language]" in meta and "Name=Español" in meta and "Code=es" in meta
    # re-writing replaces the folder (no leftovers)
    po.write_language(g, "Espanol", {"Map0001.po": po.render_po([])}, po.render_meta("Español", "es"))
    assert sorted(p.name for p in (g / "language" / "Espanol").iterdir()) == ["Map0001.po", "meta.ini"]


# ------------------------------------------------------------------------------------- checks
def test_placeholders_protect_and_restore():
    p = checks.protect("\\C[2]Gold\\C[0]: \\V[\\V[3]] \\$\\! a\\\\b \\N[1]")
    assert p.codes == ["\\C[2]", "\\C[0]", "\\V[\\V[3]]", "\\$", "\\!", "\\\\", "\\N[1]"]
    assert "\\" not in p.text
    text, probs = checks.restore("{{1}}Oro{{2}}: {{3}} {{4}}{{5}} a{{6}}b {{7}}", p.codes)
    assert not probs and text == "\\C[2]Oro\\C[0]: \\V[\\V[3]] \\$\\! a\\\\b \\N[1]"
    _, probs = checks.restore("{{1}}Oro: {{3}}{{3}} {{9}}", p.codes)
    assert any("{{2}}" in x and "missing" in x for x in probs)
    assert any("used 2 times" in x for x in probs)
    assert any("{{9}}" in x for x in probs)


def test_width_and_unit_checks():
    assert checks.line_width("abc") == 3
    assert checks.line_width("あいう") == 6
    assert checks.line_width("\\C[2]ab\\C[0]") == 2
    assert checks.line_width("\\N[1]!", name_width=6) == 7
    es = target_language("es")
    u = ex.Unit("m1", "Map0001.po", "", "Hello", "message", "x", "", 4, 10)
    assert checks.check_unit(u, "Hola", es) == []
    probs = checks.check_unit(u, "a\nb\nc\nd\ne", es)
    assert any("5 lines" in p and checks.NEW_PAGE in p for p in probs)
    assert checks.check_unit(u, "a\nb\nc\nd\n" + checks.NEW_PAGE + "\ne", es) == []
    assert any("columns" in p for p in checks.check_unit(u, "x" * 11, es))
    assert any("can't be shown" in p for p in checks.check_unit(u, "猫😀", es))
    ch = ex.Unit("c1", "Map0001.po", "", "Yes\nNo", "choice", "x", "", 2, 20, 2)
    assert any("exactly 2" in p for p in checks.check_unit(ch, "Sí", es))
    long = ex.Unit("m2", "Map0001.po", "", "This is a long sentence here", "message", "x", "", 4, 50)
    assert any("untranslated" in p for p in checks.check_unit(long, "This is a long sentence here", es))
    assert checks.normalize("it\u2019s\u2026") == "it\u2019s\u2026"     # PSP font has these: keep
    assert checks.needs_translation("\\C[1]123!") is False


def test_languages():
    with pytest.raises(UnsupportedLanguageError):
        target_language("zh-CN")
    with pytest.raises(UnsupportedLanguageError):
        target_language("ko")
    assert target_language("ru").native == "Русский"   # ttyp0 + rmg2000 carry Cyrillic
    assert target_language("ja").code == "ja"
    for lang in checks.LANGUAGES.values():
        assert not checks.unsupported_chars(lang.native), lang
        assert lang.folder.isascii() and lang.folder.lower() != "default"


# ------------------------------------------------------------------------------------- fake model
class FakeProvider:
    """Deterministic 'model': translates to '[ES] <text>' and answers bible/review/retry calls."""
    name = "fake"
    model = "fake"

    def __init__(self, break_ids=(), review_fix=None, cancel_after=None, token=None):
        self.calls = []
        self.break_ids = set(break_ids)
        self.review_fix = review_fix or {}
        self.cancel_after = cancel_after
        self.token = token

    def complete(self, req, cancel=None):
        self.calls.append(req)
        if self.cancel_after is not None and len(self.calls) > self.cancel_after:
            self.token.cancel()
            cancel.check()
        u = Usage(100, 50, 1000 if len(self.calls) > 1 else 0, 0 if len(self.calls) > 1 else 1000, 1)
        if req.purpose == "bible":
            data = {"setting": "A tiny test world.", "glossary": [{"source": "Alex", "target": "Alejandro",
                                                                 "kind": "character", "note": ""}],
                    "voices": [{"face": "Hero#2", "character": "Alex", "voice": "cheerful"}], "summaries": []}
            return LLMResponse(json.dumps(data), u, data)
        items = []
        for line in req.user.splitlines():
            if not line.startswith("[") or "] (" not in line:
                continue
            uid = line[1:line.index("]")]
            src = json.loads(line[line.index(") ") + 2:])
            if req.purpose == "review":
                if uid in self.review_fix:
                    items.append({"id": uid, "text": self.review_fix[uid]})
                continue
            text = src.replace("Alex", "Alejandro")
            if req.purpose == "translate" and uid in self.break_ids:
                text = "1\n2\n3\n4\n5"
            elif req.purpose != "bible" and "\n" not in src and src not in ("Yes\nNo",):
                text = "[ES] " + text
            elif "\n" in src and not src.startswith("Yes"):
                text = "\n".join("[ES] " + x for x in text.split("\n"))
            else:
                text = "Sí\nNo" if src == "Yes\nNo" else text
            items.append({"id": uid, "text": text})
        data = {"translations": items}
        return LLMResponse(json.dumps(data), u, data)


def _uid_of(script, source):
    return next(u.uid for u in script.ordered_units() if u.source == source)


def test_pipeline_retry_review_and_output(tmp_path, app_home):
    g = make_text_game(tmp_path / "g")
    s = ex.extract(g)
    bye = _uid_of(s, "Bye.")
    town = _uid_of(s, "Town")
    fake = FakeProvider(break_ids={bye}, review_fix={town: "Pueblo"})
    res = translate_game(g, "es", fake, options=Options(batch_units=6))
    purposes = [c.purpose for c in fake.calls]
    assert purposes[0] == "bible" and "retry" in purposes and "review" in purposes
    # cached prefix: rules + script + bible, the big blocks marked for caching, same for every call
    tr = [c for c in fake.calls if c.purpose == "translate"]
    assert [b.cache for b in tr[0].system] == [False, True, True]
    assert all(c.system == tr[0].system for c in tr)
    assert "Alejandro" in tr[0].system[2].text
    d = po.parse_po((res.folder / "Map0001.po").read_text("utf-8"))
    assert d[""]["Bye."] == "[ES] Bye."                       # broken first answer was retried
    assert d[""]["Hello \\C[2]there\\C[0]!\nSecond line."] == "[ES] Hello \\C[2]there\\C[0]!\n[ES] Second line."
    assert d[""]["Yes\nNo"] == "Sí\nNo"
    assert d["actors.name"]["Bob"] == "[ES] Bob"
    lmt = po.parse_po((res.folder / "RPG_RT.lmt.po").read_text("utf-8"))
    assert lmt[""]["Town"] == "Pueblo"                         # reviewer correction applied
    ldb = po.parse_po((res.folder / "RPG_RT.ldb.po").read_text("utf-8"))
    assert ldb["terms.new_game"]["New Game"] == "[ES] New Game"
    assert ldb["actors.name"]["Alex"] == "[ES] Alejandro"
    common = po.parse_po((res.folder / "RPG_RT.ldb.common.po").read_text("utf-8"))
    assert common[""]["Yes\nNo"] == "Sí\nNo"                   # identical lines translated once, everywhere
    asked = [line for c in fake.calls if c.purpose == "translate" for line in c.user.splitlines()
             if "] (" in line and line.endswith('"Yes\\nNo"')]
    assert len(asked) == 1
    assert res.folder.name == "Espanol" and res.folder.parent.name == "Language"
    assert res.usage.calls == len(fake.calls) and res.cost_usd > 0
    assert res.translated == res.total - res.kept_original and not res.problems
    # a second run pays for nothing
    fake2 = FakeProvider()
    translate_game(g, "es", fake2)
    assert fake2.calls == []


def test_pipeline_cancel_and_resume(tmp_path, app_home):
    g = make_text_game(tmp_path / "g")
    token = CancelToken()
    fake = FakeProvider(cancel_after=3, token=token)
    with pytest.raises(Cancelled):
        translate_game(g, "es", fake, cancel=token, options=Options(batch_units=3, review=False))
    first = [c.purpose for c in fake.calls]
    assert first[0] == "bible"
    fake2 = FakeProvider()
    res = translate_game(g, "es", fake2, options=Options(batch_units=3, review=False))
    assert "bible" not in [c.purpose for c in fake2.calls]       # bible and finished batches came from the cache
    done_before = sum(1 for c in fake.calls[1:3] for line in c.user.splitlines() if line.startswith("[") and "] (" in line)
    asked_now = sum(1 for c in fake2.calls for line in c.user.splitlines() if line.startswith("[") and "] (" in line
                    and c.purpose == "translate")
    est = estimate(g, "es", None, Options(batch_units=3, review=False))
    assert asked_now == est.to_translate - done_before and est.already_done == est.to_translate
    assert res.translated > 0


def test_pipeline_library_hook(lib, tmp_path):
    from rpg_pocket.core.importer import import_game
    from rpg_pocket.core.settings import Layout
    from rpg_pocket.core.sync import staged_files
    src = make_text_game(tmp_path / "src" / "Text Quest")
    rec = import_game(src, lib)
    res = translate_game(rec, "es", FakeProvider(), lib=lib, options=Options(review=False))
    files = staged_files(lib, rec.id, Layout.PER_GAME)
    assert "Language/Espanol/meta.ini" in files and "Language/Espanol/Map0001.po" in files
    assert (lib.entry_dir(rec.id) / "translations" / "es.json").exists()   # cache stays out of the game folder
    assert not any("translations" in r for r in files)
    assert [t.folder for t in list_translations(rec, lib=lib)] == ["Espanol"]
    assert res.encoding == 1252


def test_estimate(tmp_path, app_home):
    g = make_text_game(tmp_path / "g")
    e = estimate(g, "es", AnthropicProvider("k"))
    assert e.whole_script_in_prompt and e.to_translate > 5 and e.cost_usd > 0 and e.calls >= 3
    assert estimate(g, "es", OpenAICompatProvider("http://x", "m")).cost_usd is None
    with pytest.raises(UnsupportedLanguageError):
        estimate(g, "zh", None)


# ------------------------------------------------------------------------------------- providers
REQ = LLMRequest([SystemBlock("rules"), SystemBlock("script", cache=True), SystemBlock("bible", cache=True)],
                 "translate this", {"type": "object"}, 4000, "translate")


def test_anthropic_request_shape_and_usage():
    sent = []

    def http(url, headers, body, timeout):
        sent.append((url, headers, json.loads(body)))
        if len(sent) == 1:
            return 400, b'{"error":{"message":"fallbacks: not available"}}'
        return 200, json.dumps({"content": [{"type": "thinking", "thinking": ""},
                                            {"type": "text", "text": '{"translations": []}'}],
                                "stop_reason": "end_turn",
                                "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 900,
                                          "cache_creation_input_tokens": 100}}).encode()

    p = AnthropicProvider("sk-secret", http=http)
    assert "sk-secret" not in repr(p)
    r = p.complete(REQ)
    url, h, body = sent[0]
    assert url.endswith("/v1/messages") and h["x-api-key"] == "sk-secret" and h["anthropic-version"]
    assert body["model"] == "claude-opus-5-5" and body["fallbacks"] == "default"
    assert h["anthropic-beta"] == "server-side-fallback-2026-07-01"
    assert body["system"][0] == {"type": "text", "text": "rules"}
    assert body["system"][1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert body["system"][2]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert body["messages"] == [{"role": "user", "content": "translate this"}]
    assert body["output_config"]["format"] == {"type": "json_schema", "schema": {"type": "object"}}
    _, h2, body2 = sent[1]                      # retried without server-side fallbacks
    assert "fallbacks" not in body2 and "anthropic-beta" not in h2
    assert r.data == {"translations": []}
    assert (r.usage.input_tokens, r.usage.output_tokens, r.usage.cache_read_tokens, r.usage.cache_write_tokens) == \
        (10, 5, 900, 100)


def test_anthropic_errors_hide_key():
    p = AnthropicProvider("sk-secret", http=lambda *a: (401, b'{"error":{"message":"bad key sk-secret"}}'))
    with pytest.raises(Exception) as e:
        p.complete(REQ)
    assert "sk-secret" not in str(e.value) and "API key" in str(e.value)
    refusal = AnthropicProvider("k", http=lambda *a: (200, b'{"content":[],"stop_reason":"refusal","usage":{}}'))
    with pytest.raises(Exception) as e:
        refusal.complete(REQ)
    assert getattr(e.value, "refusal", False)


def test_claude_code_argv_and_output(monkeypatch):
    seen = {}

    def runner(argv, stdin, env, cwd, cancel):
        seen.update(argv=argv, stdin=stdin, env=env, system=Path(argv[argv.index("--system-prompt-file") + 1]).read_text())
        return 0, json.dumps({"type": "result", "is_error": False, "result": '```json\n{"translations": []}\n```',
                              "total_cost_usd": 0.05, "usage": {"input_tokens": 2, "output_tokens": 9,
                                                                "cache_read_input_tokens": 7,
                                                                "cache_creation_input_tokens": 5837}}), ""

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-pass")
    p = ClaudeCodeProvider(executable="/usr/bin/claude", runner=runner)
    r = p.complete(REQ)
    a = seen["argv"]
    assert a[:2] == ["/usr/bin/claude", "-p"] and a[a.index("--model") + 1] == "opus"
    assert a[a.index("--output-format") + 1] == "json" and a[a.index("--tools") + 1] == ""
    assert "--no-session-persistence" in a
    assert seen["system"] == "rules\n\nscript\n\nbible"
    assert seen["stdin"].startswith("translate this") and "JSON object" in seen["stdin"]
    assert "ANTHROPIC_API_KEY" not in seen["env"]
    assert r.data == {"translations": []} and r.usage.cache_write_tokens == 5837 and r.usage.cost_usd() == 0.05
    bad = ClaudeCodeProvider(executable="x", runner=lambda *a: (1, json.dumps(
        {"type": "result", "is_error": True, "result": "Not logged in · Please run /login"}), ""))
    with pytest.raises(Exception) as e:
        bad.complete(REQ)
    assert "signed in" in str(e.value)


def test_openai_compatible_shape():
    sent = []

    def http(url, headers, body, timeout):
        sent.append((url, headers, json.loads(body)))
        return 200, json.dumps({"choices": [{"message": {"content": '{"translations": []}'}}],
                                "usage": {"prompt_tokens": 100, "completion_tokens": 20,
                                          "prompt_tokens_details": {"cached_tokens": 60}}}).encode()

    p = OpenAICompatProvider("http://localhost:8080/v1/", "my-model", api_key="k1", http=http)
    r = p.complete(REQ)
    url, h, body = sent[0]
    assert url == "http://localhost:8080/v1/chat/completions" and h["authorization"] == "Bearer k1"
    assert body["model"] == "my-model" and body["messages"][0] == {"role": "system", "content": "rules\n\nscript\n\nbible"}
    assert body["messages"][1]["role"] == "user" and body["response_format"] == {"type": "json_object"}
    assert (r.usage.input_tokens, r.usage.cache_read_tokens, r.usage.output_tokens) == (40, 60, 20)
    assert OpenAICompatProvider("https://api.x.com", "m").url == "https://api.x.com/v1/chat/completions"
    nokey = OpenAICompatProvider("http://h", "m", http=http)
    nokey.complete(REQ)
    assert "authorization" not in sent[-1][1]


def test_keys_file_private(app_home):
    from rpg_pocket.core.translate import providers
    providers.save_api_key("anthropic", " sk-abc ")
    assert providers.load_api_key("anthropic") == "sk-abc"
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(providers.keys_file()).st_mode) == 0o600
    providers.delete_api_key("anthropic")
    assert providers.load_api_key("anthropic") == ""


def test_parse_json_answer():
    assert parse_json_answer('Here:\n{"a": "}{"}\nthanks') == {"a": "}{"}
    with pytest.raises(Exception):
        parse_json_answer("nothing")


def test_prompts_mention_rules():
    es = target_language("es")
    r = prompts.rules(es)
    assert "{{1}}" in r and checks.NEW_PAGE in r and "Spanish" in r


# ------------------------------------------------------------------------------------- caching + cost
def test_claude_code_isolation_flags_and_old_cli_fallback():
    calls = []

    def runner(argv, stdin, env, cwd, cancel):
        calls.append(argv)
        if "--strict-mcp-config" in argv:
            return 1, "", "error: unknown option '--strict-mcp-config'"
        return 0, json.dumps({"type": "result", "is_error": False, "result": '{"translations": []}',
                              "usage": {}}), ""

    p = ClaudeCodeProvider(executable="/usr/bin/claude", runner=runner, sleep=lambda s: None)
    a = p.argv("/tmp/s.txt")
    # no MCP servers / connectors, plugins, hooks or skills in front of our prefix: they made every call re-write it
    assert a[a.index("--setting-sources") + 1] == "" and "--strict-mcp-config" in a
    assert json.loads(a[a.index("--mcp-config") + 1]) == {"mcpServers": {}} and "--disable-slash-commands" in a
    assert p.complete(REQ).data == {"translations": []}
    assert len(calls) == 2 and "--strict-mcp-config" not in calls[1] and p.isolate is False


def test_claude_code_timeout_kills(tmp_path):
    from rpg_pocket.core.translate.providers import ProviderError, subprocess_runner
    import sys as _sys
    with pytest.raises(ProviderError) as e:
        subprocess_runner([_sys.executable, "-c", "import time; time.sleep(30)"], "", dict(os.environ),
                          str(tmp_path), None, timeout=0.5)
    assert e.value.retryable


def test_anthropic_bible_and_translate_share_cached_prefix(tmp_path, app_home):
    g = make_text_game(tmp_path / "g")
    fake = FakeProvider()
    translate_game(g, "es", fake, options=Options(batch_units=6, review=False))
    bible, tr = fake.calls[0], [c for c in fake.calls if c.purpose == "translate"]
    p = AnthropicProvider("k")
    b0 = p.build_body(LLMRequest(bible.system, bible.user))["system"]
    t0 = p.build_body(LLMRequest(tr[0].system, tr[0].user))["system"]
    # the bible call's breakpoint (rules + script) is a prefix of every translation call: read, not re-written
    assert t0[:2] == b0 and b0[1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert t0[2]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert all(p.build_body(LLMRequest(c.system, c.user))["system"] == t0 for c in tr)


def test_live_projection(tmp_path, app_home):
    g = make_text_game(tmp_path / "g")
    seen, msgs = [], []
    res = translate_game(g, "es", FakeProvider(), progress=lambda f, m: msgs.append(m),
                         options=Options(batch_units=2, review=False, on_projection=seen.append))
    assert len(seen) >= 4
    assert seen[0].cost_per_line_usd is None and seen[1].projected_total_usd is None
    p = seen[2]
    assert p.cost_per_line_usd > 0 and p.lines_left > 0
    assert p.projected_total_usd == pytest.approx(p.spent_total_usd + p.lines_left * p.cost_per_line_usd)
    assert p.text.startswith("At this pace: about $") and p.text.endswith(" total")
    last = seen[-1]
    assert last.lines_left == 0 and last.projected_total_usd == pytest.approx(last.spent_total_usd)
    assert last.spent_usd == pytest.approx(res.cost_usd)
    carrying = [m for m in msgs if isinstance(m, ProgressText) and m.projection is not None]
    assert carrying and carrying[-1].projection.projected_total_usd is not None and "Translating" in carrying[-1]


def test_estimate_claude_code_writes_prefix_once(tmp_path, app_home):
    from rpg_pocket.core.translate.providers import CLAUDE_BASE_TOKENS
    g = make_text_game(tmp_path / "g")
    o = Options(batch_units=2)
    cc = estimate(g, "es", ClaudeCodeProvider(executable="x"), o)
    api = estimate(g, "es", AnthropicProvider("k"), o)
    assert cc.calls > 5 and cc.input_tokens == 0
    assert cc.cache_read_tokens >= api.cache_read_tokens + cc.calls * CLAUDE_BASE_TOKENS
    # the prefix is written once per run (old model: once per call)
    assert api.cache_write_tokens < 2 * cc.script_tokens + 2000
    assert cc.cache_write_tokens < api.cache_write_tokens + api.input_tokens + cc.calls * 1000
