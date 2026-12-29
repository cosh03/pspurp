"""Fix packs for single games (docs/GAME-FIXES.md): the signed index (wrong key, tampering, an older one, offline), what a pack
may hold, its steps on a project, a Godot game converted with one, the off switch, and the lines on the game's page."""
import base64
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

eddsa = pytest.importorskip("Cryptodome.Signature.eddsa")
from Cryptodome.PublicKey import ECC  # noqa: E402

from pspurp.core import backup_items, fix_pack, game_fixes as GF, godot_convert as GC, godot_fix, import_game, storage  # noqa: E402
from pspurp.core.errors import Cancelled, PSPURPError, UnsupportedGameError  # noqa: E402
from pspurp.core.jobs import CancelToken  # noqa: E402
from test_godot import FIXTURE, outside_pck  # noqa: E402

KEY, OTHER = ECC.generate(curve="ed25519"), ECC.generate(curve="ed25519")
ORIGINAL = b"GDPC the original game"
REAL = dict(GF.KEYS)                                        # conftest takes them out while a test runs
REAL_INDEX = Path(__file__).parent / "fixtures" / "fixes-index.signed"      # the first index of cosh03/pspurp-fixes


def sha(b) -> str:
    return hashlib.sha256(b.encode() if isinstance(b, str) else b).hexdigest()


def head(**k) -> dict:
    d = {"id": "tiny", "version": 1, "format": 1, "engine": "godot", "game": "Tiny", "game_version": "1.0", "does": "Makes it run.",
         "files": [{"name": "Tiny.pck", "size": len(ORIGINAL), "sha256": sha(ORIGINAL)}], "names": ["Tiny.pck"]}
    return {**d, **k}


def zipped(files: dict, link: str = "") -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        for n, d in files.items():
            i = zipfile.ZipInfo(n)
            i.compress_type = zipfile.ZIP_DEFLATED
            i.external_attr = ((stat.S_IFLNK | 0o777) if n == link else 0o100644) << 16
            z.writestr(i, d)
    return b.getvalue()


def packed(manifest: dict, **files) -> bytes:
    return zipped({"pack.json": json.dumps(manifest), **files})


def signed(index: dict, key=KEY, name="t") -> bytes:
    body = json.dumps(index).encode()
    sig = base64.b64encode(eddsa.new(key, "rfc8032").sign(GF.SIGNED + body))
    return b"pspurp-fixes 1 " + name.encode() + b" " + sig + b"\n" + body


class Repo:
    """A pack repo in a folder, served by file URL."""

    def __init__(self, d: Path) -> None:
        self.d, self.serial = d, 0
        (d / "dist").mkdir(parents=True)

    def put(self, *packs: tuple, serial: int = 0, key=KEY, name="t") -> None:
        """packs: (manifest, {file: bytes})"""
        self.serial = serial or self.serial + 1
        entries = []
        for m, files in packs:
            z = packed(m, **files)
            url = f"dist/{m['id']}-{m['version']}.zip"
            (self.d / url).write_bytes(z)
            keep = {k: v for k, v in m.items() if k in fix_pack.HEAD + fix_pack.HEAD_MAY}
            entries.append({**keep, "url": url, "size": len(z), "sha256": sha(z)})
        (self.d / GF.INDEX).write_bytes(signed({"format": 1, "serial": self.serial, "packs": entries}, key, name))
        GF._tried.clear()


@pytest.fixture
def repo(tmp_path, monkeypatch, app_home):
    r = Repo(tmp_path / "fixes repo")
    monkeypatch.setenv(GF.URL_ENV, r.d.as_uri())
    monkeypatch.setattr(GF, "TEST_KEYS", {"t": KEY.public_key().export_key(format="raw").hex()})
    monkeypatch.setattr(GF, "_tried", {})
    return r


# ------------------------------------------------------------------------------------------------ the index
def test_only_an_index_signed_with_a_known_key_counts(repo):
    repo.put((head(), {}))
    assert [p["id"] for p in GF.index().packs] == ["tiny"]
    repo.put((head(), {}), key=OTHER)
    assert GF.index().serial == 1                           # the kept one stays
    repo.put((head(), {}), name="unknown")
    assert GF.index().serial == 1
    blob = signed({"format": 1, "serial": 9, "packs": []})
    for bad in (blob.replace(b'"serial": 9', b'"serial": 8'), blob[:-1], blob + b" ", b"", b"x\n{}", blob.split(b"\n")[1]):
        with pytest.raises(PSPURPError):
            GF.take_index(bad)
    assert GF.index(refresh=False).serial == 1


def test_the_key_the_app_ships(app_home, monkeypatch):
    """The real key takes the real index and nothing else: no changed one, none signed with a test key under either name."""
    assert list(REAL) == ["fixes-1"] and len(bytes.fromhex(REAL["fixes-1"])) == 32
    assert not set(REAL.values()) & set(GF.TEST_KEYS.values()) and not set(REAL) & set(GF.TEST_KEYS)
    monkeypatch.setattr(GF, "KEYS", REAL)
    test_public = KEY.public_key().export_key(format="raw").hex()
    monkeypatch.setattr(GF, "TEST_KEYS", {"test-1": test_public})
    assert GF.keys() == REAL                                # test keys only with a test address
    blob = REAL_INDEX.read_bytes().replace(b"\r\n", b"\n")    # a Windows checkout
    for bad in (blob.replace(b'"serial": 1', b'"serial": 2'), blob[:-1], blob + b"\n", blob.replace(b"fixes-1 ", b"test-1 ", 1)):
        assert bad != blob
        with pytest.raises(PSPURPError):
            GF.take_index(bad)
    index = json.loads(blob.split(b"\n", 1)[1])
    for name in ("test-1", "fixes-1"):
        with pytest.raises(PSPURPError):
            GF.take_index(signed(index, KEY, name))
    assert GF.kept_index() is None
    assert {p["id"] for p in GF.take_index(blob).packs} == {"hotline-miami", "scarlet-prism"} and GF.kept_index().serial == 1
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv(GF.URL_ENV, "file:///nowhere")
    assert GF.keys() == REAL and GF.base_url() == GF.BASE_URL     # the packaged app: neither test key nor test address


def test_never_back_to_an_older_index(repo):
    repo.put((head(), {}), serial=5)
    old = (repo.d / GF.INDEX).read_bytes()
    assert GF.index().serial == 5
    repo.put(serial=6)
    assert GF.index().serial == 6
    with pytest.raises(PSPURPError, match="older"):
        GF.take_index(old)
    (GF.folder() / GF.INDEX).write_bytes(old)               # put into the app's folder by hand
    assert GF.index(refresh=False) is None
    (GF.folder() / GF.INDEX).unlink()
    with pytest.raises(PSPURPError, match="older"):         # what was seen doesn't go with the kept index
        GF.take_index(old)
    GF.take_index(signed({"format": 1, "serial": 6, "packs": []}))
    with pytest.raises(PSPURPError, match="without a new number"):
        GF.take_index(signed({"format": 1, "serial": 6, "made": "later", "packs": []}))


def test_the_kept_index_is_checked_again(repo):
    repo.put((head(), {}))
    assert GF.index() is not None
    p = GF.folder() / GF.INDEX
    p.write_bytes(p.read_bytes().replace(b"Makes it run.", b"Makes it fly."))
    assert GF.index(refresh=False) is None


def test_without_a_key_nothing_is_asked_for(repo, monkeypatch):
    repo.put((head(), {}))
    asked = []
    monkeypatch.setattr(GF, "_fetch", lambda *a: asked.append(a) or b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)     # a packaged app: no test keys, no test address
    assert GF.keys() == {} and GF.base_url() == GF.BASE_URL and GF.index() is None and not asked
    monkeypatch.delattr(sys, "frozen")
    monkeypatch.delenv(GF.URL_ENV)
    assert GF.index() is None and not asked


def test_one_request_for_the_whole_index_and_none_for_a_while_after_a_failure(repo, monkeypatch):
    asked = []

    def fetch(url, most, timeout):
        asked.append(url)
        raise OSError("offline")
    for _ in range(3):
        assert GF.index(fetch=fetch) is None
    assert asked == [GF.base_url() + "index.signed"]
    monkeypatch.setattr(GF, "FRESH_S", -1)
    GF.index(fetch=fetch)
    assert len(asked) == 2


def test_a_server_that_does_not_answer_holds_nobody_up(repo, monkeypatch):
    repo.put((head(), {}))
    GF.index()
    GF._tried.clear()
    monkeypatch.setattr(GF, "INDEX_TIMEOUT", 0.2)
    gate = threading.Event()
    t0 = time.monotonic()
    assert GF.index(fetch=lambda *a: gate.wait(20) and b"").serial == 1     # the kept one
    assert time.monotonic() - t0 < 5
    GF._tried.clear()
    c = CancelToken()
    c.cancel()
    with pytest.raises(Cancelled):
        GF.index(cancel=c, fetch=lambda *a: gate.wait(20) and b"")
    gate.set()


def test_an_index_over_http(repo, monkeypatch):
    import functools
    import http.server
    repo.put((head(), {}))
    seen = []

    class H(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            seen.append(self.path)
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(H, directory=str(repo.d))) as srv:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        monkeypatch.setenv(GF.URL_ENV, f"http://127.0.0.1:{srv.server_port}")
        entry = GF.index().packs[0]
        assert GF.load(entry).head["id"] == "tiny"
        (repo.d / GF.INDEX).unlink()
        GF._tried.clear()
        assert GF.index().serial == 1                       # 404: the kept one
        srv.shutdown()
    assert seen[:3] == ["/index.signed", "/dist/tiny-1.zip", "/index.signed"] and set(seen[3:]) <= {"/index.signed"}


def test_an_entry_this_version_cannot_read_does_not_take_the_others_along(repo):
    e = {**head(), "url": "dist/a.zip", "size": 5, "sha256": "0" * 64}
    idx = GF.parse_index(json.dumps({"format": 1, "serial": 1, "packs": [
        {**e, "id": "new", "format": 2}, {**e, "id": "up", "url": "../a.zip"}, {**e, "id": "abs", "url": "http://x/a.zip"},
        {**e, "id": "big", "size": 1 << 30}, {**e, "id": "html", "does": "<b>hi</b>"}, 7, None, {**e, "id": "good"}]}).encode())
    assert [p["id"] for p in idx.packs] == ["good"]
    for bad in ({"format": 2, "serial": 1, "packs": []}, {"format": 1, "serial": 0, "packs": []}, {"format": 1, "serial": True, "packs": []}, []):
        with pytest.raises(PSPURPError):
            GF.parse_index(json.dumps(bad).encode())


def test_a_changed_pack_is_not_opened(repo):
    repo.put((head(), {}))
    entry = GF.index().packs[0]
    p = repo.d / entry["url"]
    good = p.read_bytes()
    for bad in (good[:-1], good + b"x", bytes([good[0] ^ 1]) + good[1:]):
        p.write_bytes(bad)
        with pytest.raises(PSPURPError):
            GF.load(entry)
    p.write_bytes(good)
    GF.load(entry)
    p.unlink()
    GF.load(entry)                                          # kept
    kept = GF.folder() / "packs" / f"{entry['sha256']}.zip"
    kept.write_bytes(bytes(len(good)))                      # damaged on this PC, and nothing to get it from
    with pytest.raises(PSPURPError, match="downloaded"):
        GF.load(entry)
    other = packed(head(version=2))                         # the right checksum, but another pack than the list says
    (repo.d / "dist" / "o.zip").write_bytes(other)
    with pytest.raises(PSPURPError, match="isn't the one"):
        GF.load({**entry, "url": "dist/o.zip", "size": len(other), "sha256": sha(other)})


# ------------------------------------------------------------------------------------------------ what a pack may hold
@pytest.mark.parametrize("name", ["../a.gd", "a/../../b.gd", "/etc/a.gd", "C:/a.gd", "C:a.gd", "a\\..\\b.gd", ".godot/x.gd", "a/.b.gd", "a//b.gd",
                                  "./a.gd", "con.gd", "a/NUL", "a.gd ", "a.", "a\0b.gd", "a\nb.gd", "", "x" * 300, "a:b.gd", "a?.gd"])
def test_paths_that_lead_out_are_refused(tmp_path, name):
    with pytest.raises(fix_pack.PackError):
        fix_pack.safe_rel(name)
    for m in ({"project": [{"do": "remove", "path": name}]}, {"project": [{"do": "edit", "path": name, "line": sha("x"), "text": "y"}]},
              {"project": [{"do": "add", "from": name}]}, {"lua": [{"script": name, "from": "a.lua"}]}):
        with pytest.raises(fix_pack.PackError):
            fix_pack.from_files({"pack.json": json.dumps(head(**m)).encode(), "a.lua": b""})
    if name and "\0" not in name:
        with pytest.raises(fix_pack.PackError):
            fix_pack.read(zipped({"pack.json": json.dumps(head(project=[{"do": "add", "from": "p"}])), "p/" + name: b""})
                          if not name.startswith(("/", "C")) else zipped({"pack.json": json.dumps(head()), name: b""}))


def test_what_else_a_pack_may_not_hold(monkeypatch):
    add = {"project": [{"do": "add", "from": "p"}]}
    ok = {"p/a.gd": b"pass"}
    fix_pack.read(packed(head(**add), **ok))
    m = json.dumps(head(**add))
    bad = [zipped({"pack.json": m, **ok}, link="p/a.gd"), zipped({"pack.json": m, **ok, "p/A.gd": b""}), b"no zip", b"",
           zipped({"pack.json": m, **ok})[:-30], zipped(ok), zipped({"pack.json": "{", **ok}), zipped({"pack.json": "[]"}),
           zipped({"pack.json": m[:-1] + ', "id": "x"}', **ok}),                                       # a key twice
           packed(head(**add), **ok, unused=b""), packed(head(**add), **{"p/a.gd": b"", "p/b.gd": b"", "q.gd": b""})]
    bad += [packed(head(**add), **{f"p/{n}": b""}) for n in ("a.cs", "a.csproj", "a.dll", "a.so", "a.gdextension", "a.exe", "a", "a.sh", "a.lua")]
    bad += [packed(head(**add), **{"p/a.ogg": b"#EXTM3U\nfile:///etc/passwd"}), packed(head(**add), **{"p/a.png": b"<svg>"})]
    fix_pack.read(packed(head(**add), **{"p/a.ogg": b"OggS..."}))
    bad += [packed(head(**x), **ok) for x in (
        {}, {**add, "run": "x"}, {"project": [{"do": "run", "path": "a"}]}, {"project": [{**add["project"][0], "x": 1}]}, {"project": {}},
        {**add, "settings": {"budget_mb": 99}}, {**add, "settings": {"budget_mb": True}}, {**add, "settings": {"filter": "x"}},
        {**add, "format": 2}, {**add, "id": "A b"}, {**add, "does": ""}, {**add, "does": "a\nb"}, {**add, "files": []}, {**add, "needed": 1},
        {**add, "project": [{"do": "retype", "classes": {"A": {"base": 'x"', "script": "res://a.gd"}}}]},
        {**add, "project": [{"do": "retype", "classes": {"A": {"base": "Node", "script": "user://a.gd"}}}]},
        {**add, "project": [{"do": "drop_calls", "names": [".*"]}]},
        {**add, "does": "no full stop"}, {**add, "project": [*add["project"], {"do": "edit", "path": "a.gd", "line": sha("x")}]},
        {**add, "project": [*add["project"], {"do": "edit", "path": "a.csproj", "line": sha("x"), "text": "y"}]},
        {**add, "project": [*add["project"], {"do": "edit", "path": "a.gd", "line": sha("x"), "find": "", "with": ""}]})]
    bad += [packed(head(lua=[{"script": "a.gd", "from": "a.lua"}]), **{"a.lua": b"\x1bLua"}),
            packed(head(game_files={"x/controls.txt": "c.txt"}), **{"c.txt": b""}), packed(head(game_files={"EBOOT.PBP": "e.PBP"}), **{"e.PBP": b""})]
    for i, z in enumerate(bad):
        with pytest.raises(fix_pack.PackError):
            fix_pack.read(z)
            print("accepted:", i)
    monkeypatch.setattr(fix_pack, "MAX_UNPACKED", 3 + len(m))
    with pytest.raises(fix_pack.PackError, match="too large"):
        fix_pack.read(packed(head(**add), **ok))


# ------------------------------------------------------------------------------------------------ the steps
def project(tmp_path) -> Path:
    d = tmp_path / "proj"
    (d / "bin").mkdir(parents=True)
    (d / ".godot").mkdir()
    (d / ".godot" / "extension_list.cfg").write_text("res://bin/x.gdextension")
    (d / "bin" / "x.gdextension").write_text("x")
    (d / "a.gd").write_text("var on = false\nfunc f():\n\tif on:\n\t\tself.gone()\n\tother.gone.call_deferred()  \n\tlast = 1", newline="")
    (d / "win.gd").write_bytes(b"one\r\ntwo\r\nthree")
    (d / "s.tscn").write_text('[gd_scene]\n\n[ext_resource type="Skin" path="res://k.tres" id="1"]\n\n[node name="M" type="Mgr" parent="."]\nx = 1\n')
    (d / "k.tres").write_text('[gd_resource type="Skin" format=3]\n\n[resource]\nx = 1\n')
    (d / "project.godot").write_text('config_version=5\n\n[input]\n\nfire={\n"deadzone": 0.5,\n"events": [Object(InputEventKey,"k":Vector2(1, 2),"s":null)\n'
                                     ', Object(InputEventJoypadButton,"b":3)\n]\n}\n')
    return d


def steps(*s, **files) -> fix_pack.Pack:
    return fix_pack.read(packed(head(project=list(s)), **files))


def test_every_step(tmp_path):
    d = project(tmp_path)
    steps({"do": "remove", "path": "bin"}, {"do": "edit", "path": "a.gd", "line": sha("var on = false"), "find": "false", "with": "true"},
          {"do": "edit", "path": "a.gd", "line": sha("\tlast = 1"), "text": "\tlast = 2\n\tend = 3"},
          {"do": "edit", "path": "win.gd", "line": sha("one\ntwo"), "lines": 2, "text": "1"}, {"do": "edit", "path": "win.gd", "line": sha("three"), "text": None},
          {"do": "drop_calls", "names": ["gone"]}, {"do": "gamepad_only"},
          {"do": "retype", "classes": {"Mgr": {"base": "Node", "script": "res://psp/m.gd"}, "Skin": {"base": "Resource", "script": "res://psp/k.gd"}}},
          {"do": "add", "from": "p"}, **{"p/psp/m.gd": b"m", "p/psp/k.gd": b"k"}).apply_project(d)
    assert not (d / "bin").exists() and not (d / ".godot" / "extension_list.cfg").exists()
    assert (d / "a.gd").read_text() == "var on = true\nfunc f():\n\tif on:\n\t\tpass\n\tpass\n\tlast = 2\n\tend = 3"
    assert (d / "win.gd").read_bytes() == b"1\r"
    t = (d / "s.tscn").read_text()
    assert '[ext_resource type="Script" path="res://psp/m.gd" id="psp_mgr"]' in t and '[ext_resource type="Resource" path="res://k.tres"' in t
    assert '[node name="M" type="Node" parent="."]\nscript = ExtResource("psp_mgr")\nx = 1' in t
    assert (d / "k.tres").read_text() == ('[gd_resource type="Resource" script_class="Skin" format=3]\n\n[ext_resource type="Script" path="res://psp/k.gd" '
                                          'id="psp_skin"]\n\n[resource]\nscript = ExtResource("psp_skin")\nx = 1\n')
    assert '"events": [Object(InputEventJoypadButton,"b":3)\n]' in (d / "project.godot").read_text()
    assert (d / "psp" / "m.gd").read_bytes() == b"m" and not list(d.rglob("*.pspurp-new"))


def test_gamepad_only_reads_each_action_by_itself():
    key = 'Object(InputEventKey,"resource_name":"a]\\"(","pressed":false,"k":[1, 2],"script":null)'
    pad = 'Object(InputEventJoypadButton,"button_index":3,"script":null)'
    text = ('config_version=5\n[input]\n\nnone={\n"deadzone": 0.5,\n"events": []\n}\nonly_key={\n"deadzone": 0.5,\n"events": [%s\n]\n}\n'
            'both={\n"deadzone": 0.5,\n"events": [%s\n, %s\n, %s\n]\n}\nonly_pad={\n"events": [%s\n]\n}\n[rendering]\na=1\n' % (key, key, pad, key, pad))
    new, n = fix_pack.gamepad_only_text(text)
    assert n == 3 and new == text.replace("[%s\n]" % key, "[\n]").replace("%s\n, %s\n, %s\n" % (key, pad, key), pad + "\n")
    godot3 = 'fire={\n"deadzone": 0.5,\n"events": [ %s\n, %s\n ]\n}\nx={\n"events": [  ]\n}\n' % (key, pad)
    new, n = fix_pack.gamepad_only_text(godot3)
    assert n == 1 and "InputEventKey" not in new and pad in new and new.endswith('\n}\nx={\n"events": [  ]\n}\n')
    assert fix_pack.gamepad_only_text(new) == (new, 0)
    with pytest.raises(fix_pack.PackError):
        fix_pack.gamepad_only_text('a={\n"events": [Object(')


@pytest.mark.parametrize("step", [
    {"do": "remove", "path": "nothere"}, {"do": "edit", "path": "nothere.gd", "line": sha("x"), "text": ""},
    {"do": "edit", "path": "a.gd", "line": sha("var on = true"), "text": ""}, {"do": "edit", "path": "twice.gd", "line": sha("x"), "text": ""},
    {"do": "edit", "path": "a.gd", "line": sha("var on = false"), "find": "a", "with": "b"}, {"do": "add", "from": "p"},
    {"do": "add", "from": "q", "replace": ["new.gd"]}, {"do": "drop_calls", "names": ["other"]}, {"do": "drop_calls", "names": ["nothere"]},
    {"do": "retype", "classes": {"Nothere": {"base": "Node", "script": "res://a.gd"}}}])
def test_a_step_that_does_not_fit_is_an_error(tmp_path, step):
    d = project(tmp_path)
    (d / "twice.gd").write_text("x\nx\n")
    files = {"p/a.gd": b"new"} if step.get("from") == "p" else {"q/new.gd": b""} if step.get("from") == "q" else {}
    with pytest.raises(fix_pack.PackError):
        steps(step, **files).apply_project(d)
    assert (d / "a.gd").read_text().startswith("var on = false")


@pytest.mark.skipif(sys.platform == "win32", reason="links need rights there")
def test_links_in_the_project_are_not_followed(tmp_path):
    d, out = project(tmp_path), tmp_path / "out"
    out.mkdir()
    (out / "o.gd").write_text("\tgone()\n")
    (d / "link").symlink_to(out)
    (d / "o.gd").symlink_to(out / "o.gd")
    for s, f in (({"do": "add", "from": "p"}, {"p/link/x.gd": b""}), ({"do": "remove", "path": "link/o.gd"}, {}), ({"do": "remove", "path": "link"}, {}),
                 ({"do": "edit", "path": "o.gd", "line": sha("\tgone()"), "text": ""}, {})):
        with pytest.raises(fix_pack.PackError, match="link"):
            steps(s, **f).apply_project(d)
    steps({"do": "drop_calls", "names": ["gone"]}).apply_project(d)
    assert (out / "o.gd").read_text() == "\tgone()\n" and list(out.iterdir()) == [out / "o.gd"]


def test_the_original_behind_a_hard_link_stays(tmp_path):
    d = project(tmp_path)
    os.link(d / "a.gd", tmp_path / "original.gd")
    steps({"do": "edit", "path": "a.gd", "line": sha("var on = false"), "text": "x"}).apply_project(d)
    assert (tmp_path / "original.gd").read_text().startswith("var on = false")


# ------------------------------------------------------------------------------------------------ which game
def test_only_the_same_files_match(tmp_path, repo):
    repo.put((head(), {}), (head(id="two", files=[{"name": "a", "size": 1, "sha256": sha("a")}, {"name": "b", "size": 1, "sha256": sha("b")}], names=[]), {}),
             (head(id="gm", engine="gamemaker"), {}))
    idx, d = GF.index(), tmp_path / "game"
    d.mkdir()
    (d / "renamed.bin").write_bytes(ORIGINAL)
    assert GF.find(d, "godot", idx).pack["id"] == "tiny" and GF.find(d, "gamemaker", idx).pack["id"] == "gm"
    assert GF.find(d, "bitsy", idx) == GF.Found() == GF.find(d, "godot", None)
    (d / "renamed.bin").rename(d / "tiny.PCK")
    (d / "tiny.PCK").write_bytes(ORIGINAL[:-1] + b"X")      # another version: same name, same size
    f = GF.find(d, "godot", idx)
    assert f.pack is None and f.near["id"] == "tiny"
    (d / "tiny.PCK").unlink()
    (d / "x").write_bytes(b"a")
    assert GF.find(d, "godot", idx) == GF.Found()           # one of two files
    (d / "y").write_bytes(b"b")
    assert GF.find(d, "godot", idx).pack["id"] == "two"


# ------------------------------------------------------------------------------------------------ a Godot game
def hello_pack(**k) -> tuple:
    """A pack for the fixture hello4, made for its project.godot."""
    p = (FIXTURE / "project.godot").read_bytes()
    m = head(id="hello", files=[{"name": "project.godot", "size": len(p), "sha256": sha(p)}], names=[], needed=True, project=[
        {"do": "edit", "path": "player.gd", "line": sha("const SPEED := 120.0"), "find": "120.0", "with": "77.0"}, {"do": "add", "from": "p"}],
        lua=[{"script": "player.gd", "from": "hot.lua"}], settings={"budget_mb": 12, "scale_mode": "pixel"})
    return {**m, **k}, {"p/psp/extra.gd": b"extends Node\n", "hot.lua": b"-- HOT LUA\n"}


def scripts(gdir: Path) -> dict:
    sys.path.insert(0, str(GC.vendor_dir() / "common"))
    try:
        import lpak
    finally:
        sys.path.pop(0)
    return {n: d for n, d in lpak.read(gdir / GC.PAK).items() if n.startswith("gd/") and n.endswith(".lua")}


@pytest.fixture
def source_lua(monkeypatch):
    pytest.importorskip("PIL")
    monkeypatch.setenv("GDLUA", "none")
    find = GC.paths.find_tool
    monkeypatch.setattr(GC.paths, "find_tool", lambda name: None if name == "gdlua" else find(name))


def test_a_game_is_converted_with_its_fix(tmp_path, lib, repo, source_lua):
    before = {p.relative_to(FIXTURE): p.read_bytes() for p in FIXTURE.rglob("*") if p.is_file()}
    repo.put(hello_pack())
    rec = import_game(FIXTURE, lib)
    entry, gdir = lib.entry_dir(rec.id), lib.game_dir(rec.id)
    lua = scripts(gdir)
    assert b"77" in lua["gd/player.gd.lua"] and b"120" not in lua["gd/player.gd.lua"] and "gd/psp/extra.gd.lua" in lua
    assert lua["gd/player.gd.lua"].rstrip().endswith(b"-- HOT LUA\nreturn G.finalize(C)")
    done = GF.applied(entry)
    assert (done["id"], done["version"], done["needed"]) == ("hello", 1, True) and GF.state(entry).lines == (("info", "Fix applied: Makes it run."),)
    info = GC.read_info(gdir)
    assert GC.built_budget(info) == 12 and info["options"]["scale_mode"] == "pixel" and info["source"]["kind"] == "project"
    assert GC.build_state(gdir) == "" and GC.read_options(gdir)["budget_mb"] == 0       # not due again at every sync
    kept = {p.relative_to(entry / "source"): p.read_bytes() for p in (entry / "source").rglob("*") if p.is_file()}
    assert kept == before and not list(entry.glob("convert-*"))
    # switched off: nothing changes until the next conversion, which is made without it, settings too
    GF.set_off(entry, True)
    pak = (gdir / GC.PAK).read_bytes()
    st = GF.state(entry, GF.look(entry / "source", "godot"))
    assert st.off and st.switch and st.pending and "doesn't run on the PSP without it" in st.lines[1][1]
    st = GF.state(entry, can=False)
    assert st.switch and not st.pending and "aren't on this PC" in st.lines[1][1]
    assert GC.build_state(gdir) == "" and (gdir / GC.PAK).read_bytes() == pak
    GC.reconvert(gdir)
    assert b"120" in scripts(gdir)["gd/player.gd.lua"] and not GF.applied(entry) and GF.is_off(entry)
    assert GC.built_budget(GC.read_info(gdir)) == GC.DEFAULT_BUDGET and GC.read_info(gdir)["options"]["scale_mode"] == "auto"
    # files brought back or updated: the switch stays
    storage.restore_from_path(lib, rec.id, FIXTURE, accept_different=True)
    assert GF.is_off(entry) and not GF.applied(entry) and b"120" in scripts(gdir)["gd/player.gd.lua"]
    GF.set_off(entry, False)
    storage.restore_from_path(lib, rec.id, FIXTURE, accept_different=True)
    assert GF.applied(entry)["id"] == "hello" and b"77" in scripts(gdir)["gd/player.gd.lua"]


def test_a_fix_that_fails_leaves_the_game_as_without_one(tmp_path, lib, repo, source_lua):
    m, files = hello_pack()
    for i, (bad, why) in enumerate((
            ({"project": [{"do": "remove", "path": "nothere"}, m["project"][1]]}, "the game has no nothere"),      # a step
            ({"lua": [{"script": "nothere.gd", "from": "hot.lua"}]}, "converted with it"))):                        # inside the converter
        repo.put(({**m, **bad}, files))
        rec = import_game(FIXTURE, lib)
        entry = lib.entry_dir(rec.id)
        assert b"120" in scripts(lib.game_dir(rec.id))["gd/player.gd.lua"] and not GF.applied(entry)
        assert why in GF.failed(entry)["why"] and "/" not in GF.failed(entry)["why"]
        (kind, text), = GF.state(entry).lines
        assert kind == "warn" and text.endswith("The game was converted without it.") and why in text and ".." not in text
    (repo.d / "dist" / "hello-1.zip").write_bytes(b"something else")
    for p in (GF.folder() / "packs").iterdir():
        p.unlink()
    rec = import_game(FIXTURE, lib)
    assert "should be" in GF.failed(lib.entry_dir(rec.id))["why"] and (lib.game_dir(rec.id) / GC.PAK).is_file()


def test_a_library_game_is_left_alone_until_it_is_converted(tmp_path, lib, repo, source_lua):
    rec = import_game(FIXTURE, lib)                         # no index at all
    entry, gdir = lib.entry_dir(rec.id), lib.game_dir(rec.id)
    assert not (entry / GF.DONE_FILE).exists()
    repo.put(hello_pack())
    before = {p: p.read_bytes() for p in entry.rglob("*") if p.is_file()}
    src = rec.sys.fix_source(gdir)
    st = GF.state(entry, GF.look(src, "godot"))
    assert st.lines == (("info", "Fix available: Makes it run. This copy doesn't have it yet: it's used the next time the game is converted."),) and st.pending
    assert rec.sys.card_copies_due(gdir) is None and {p: p.read_bytes() for p in entry.rglob("*") if p.is_file()} == before
    GC.reconvert(gdir)
    assert GF.applied(entry)["version"] == 1
    repo.put(hello_pack(version=2))
    st = GF.state(entry, GF.look(src, "godot"))
    assert "newer fix" in st.lines[1][1] and st.pending and rec.sys.card_copies_due(gdir) is None


def test_a_build_with_its_fix_is_not_replaced_by_one_without(tmp_path, lib, repo, source_lua):
    """A sync that converts again (a newer converter) while the fix can't be used: the game that runs stays, the switch decides."""
    m, files = hello_pack()
    repo.put((m, files))
    rec = import_game(FIXTURE, lib)
    entry, gdir = lib.entry_dir(rec.id), lib.game_dir(rec.id)

    def left_alone(match, later):
        before = {p: p.read_bytes() for p in entry.rglob("*") if p.is_file()}
        with pytest.raises(PSPURPError, match=match) as e:
            GC.reconvert(gdir)
        assert isinstance(e.value, GC.InstallError) == later and "switch the fix off" in str(e.value)
        assert {p: p.read_bytes() for p in entry.rglob("*") if p.is_file()} == before
    # a newer one in the list that can't be downloaded
    repo.put(({**m, "version": 2}, files))
    (repo.d / "dist" / "hello-2.zip").unlink()
    left_alone("couldn't be downloaded", True)
    # one that fits no more
    repo.put(({**m, "version": 3, "project": [{"do": "remove", "path": "nothere"}, m["project"][1]]}, files))
    left_alone("the game has no nothere", False)
    repo.put(({**m, "version": 4, "lua": [{"script": "nothere.gd", "from": "hot.lua"}]}, files))
    left_alone("couldn't be converted with it", False)
    # taken out of the list; no list at all
    repo.put()
    left_alone("isn't in the list any more", False)
    (repo.d / GF.INDEX).unlink()
    (GF.folder() / GF.INDEX).unlink()
    GF._tried.clear()
    left_alone("can't be read now", True)
    # one the game runs without may go with the list
    repo.put(({**m, "version": 5, "needed": False}, files))
    GC.reconvert(gdir)
    repo.put()
    GC.reconvert(gdir)
    assert not GF.applied(entry) and b"120" in scripts(gdir)["gd/player.gd.lua"]


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in for GDRE is a script")
def test_an_export_is_recovered_fixed_and_converted(tmp_path, lib, repo, monkeypatch, source_lua):
    """Also one that only a fix makes possible: its pack names a native library, which PSPURP refuses."""
    pck = outside_pck(tmp_path / "dl" / "Hello.pck", b"res://")
    raw = pck.read_bytes()
    gdre = tmp_path / "gdre"
    gdre.write_text(f"#!{sys.executable} -I\nimport shutil, sys\nout = next(a[9:] for a in sys.argv if a.startswith('--output='))\n"
                    f"shutil.copytree({str(FIXTURE)!r}, out, dirs_exist_ok=True)\nopen(out + '/x.gdextension', 'w').write('[libraries]\\na = \"res://x.so\"')\n")
    gdre.chmod(0o755)
    monkeypatch.setenv(GC.GDRE_ENV, str(gdre))
    m, files = hello_pack(files=[{"name": "Hello.pck", "size": len(raw), "sha256": sha(raw)}])
    m["project"].insert(0, {"do": "remove", "path": "x.gdextension"})
    repo.put((m, files))
    rec = import_game(tmp_path / "dl", lib)
    entry, gdir = lib.entry_dir(rec.id), lib.game_dir(rec.id)
    assert GF.applied(entry)["id"] == "hello" and b"77" in scripts(gdir)["gd/player.gd.lua"]
    assert GC.read_info(gdir)["engine"] == "3.4.2" == GC.read_info(gdir)["source"]["engine"]    # the pack's, not a guess from the project
    assert GC.read_info(gdir)["source"]["kind"] == "pck" and (entry / "source" / "Hello.pck").read_bytes() == raw
    GC.reconvert(gdir)
    assert GF.applied(entry)["id"] == "hello"
    # the fix can't be used, and the game doesn't convert without it: the refusal names both, nothing stays behind
    m["project"][0]["path"] = "y.gdextension"
    repo.put((m, files))
    with pytest.raises(UnsupportedGameError, match="native code.*knows a fix.*the game has no y.gdextension"):
        import_game(tmp_path / "dl", lib)
    assert [g.id for g in lib.games()] == [rec.id]
    # another version of it, which PSPURP refuses: there is no page to say it on, so the refusal does
    m["project"][0]["path"], m["names"] = "x.gdextension", ["Hello.pck"]
    repo.put((m, files))
    pck.write_bytes(raw + b"\0")
    with pytest.raises(UnsupportedGameError, match="native code.*A fix exists for version 1.0 of this game"):
        import_game(tmp_path / "dl", lib)


def test_offline_a_game_is_added_as_before(lib, monkeypatch, app_home, source_lua, tmp_path):
    monkeypatch.setenv(GF.URL_ENV, "http://127.0.0.1:9")
    monkeypatch.setattr(GF, "_tried", {})
    rec = import_game(FIXTURE, lib)
    assert (lib.game_dir(rec.id) / GC.PAK).is_file() and GF.state(lib.entry_dir(rec.id)) == GF.State()


def test_cancel_goes_through(tmp_path, repo):
    repo.put(hello_pack())
    c = CancelToken()
    c.cancel()
    GF.index()
    with pytest.raises(Cancelled):
        godot_fix.convert(FIXTURE, "project", tmp_path / "L" / "games" / "g" / "game", tmp_path / "w", cancel=c)


# ------------------------------------------------------------------------------------------------ files only, records, page
def test_files_for_engines_that_take_games_as_they_are(tmp_path, repo):
    root, entry = tmp_path / "game", tmp_path / "entry"
    gdir = entry / "game"
    root.mkdir()
    gdir.mkdir(parents=True)
    (root / "data.bin").write_bytes(ORIGINAL)
    m = head(engine="gamemaker", game_files={"controls.txt": "c.txt", "texts.txt": "t.txt"})
    files = {"c.txt": b"cross jump", "t.txt": b"a|b"}
    repo.put((m, files))
    c = GF.put_files(entry, root, "gamemaker", gdir, ("controls.txt", "texts.txt"))
    assert c.pack is not None and (gdir / "controls.txt").read_bytes() == b"cross jump" and (gdir / "texts.txt").read_bytes() == b"a|b"
    assert GF.applied(entry)["id"] == "tiny"
    (gdir / "controls.txt").write_bytes(b"mine")
    c = GF.put_files(entry, root, "gamemaker", gdir, ("controls.txt",))         # a name the engine doesn't take: none of them
    assert c.pack is None and (gdir / "controls.txt").read_bytes() == b"mine" and "doesn't take" in GF.failed(entry)["why"]
    GF.set_off(entry, True)
    GF.put_files(entry, root, "gamemaker", gdir, ("controls.txt", "texts.txt"))
    assert (gdir / "controls.txt").read_bytes() == b"mine" and not GF.applied(entry) and not GF.failed(entry)


def test_the_choice_is_in_every_backup_and_the_note_goes_with_the_files():
    assert backup_items.settings_item(GF.CHOICE_FILE) and backup_items.settings_item(GF.DONE_FILE)
    assert GF.DONE_FILE in backup_items.INDEX_FILES and GF.CHOICE_FILE not in backup_items.INDEX_FILES


def test_a_damaged_note_is_no_note(tmp_path):
    for text in ("", "[]", "{", '{"applied": 3}', '{"applied": {"id": 1, "version": 1}}', '{"applied": {"id": "a", "version": 1, "does": []}}'):
        (tmp_path / GF.DONE_FILE).write_text(text)
        (tmp_path / GF.CHOICE_FILE).write_text(text)
        assert GF.state(tmp_path) == GF.State()
    for fix, want in ((3, {}), ({"settings": []}, {}), ({"settings": {"budget_mb": 999, "scale_mode": "pixel", "x": 1}}, {"scale_mode": "pixel"})):
        (tmp_path / "godot.json").write_text(json.dumps({"fix": fix}))
        assert GC.fix_settings(tmp_path) == want and GC.default_budget(tmp_path) == GC.DEFAULT_BUDGET


def test_the_game_page_shows_the_fix_and_its_switch(tmp_path, lib, repo, qtbot, monkeypatch, source_lua):
    from pspurp.core import Settings
    from pspurp.ui.context import AppContext
    from pspurp.ui.game_detail import GameDetailDialog
    from PySide6.QtWidgets import QLabel
    s = Settings()
    s.library_dir, s.check_updates, s.game_updates = str(lib.root), True, False
    ctx = AppContext(s, lib)
    rec = import_game(FIXTURE, lib)
    entry = lib.entry_dir(rec.id)
    repo.put(hello_pack())
    dlg = GameDetailDialog(ctx, rec.id)
    qtbot.addWidget(dlg)

    def texts():
        return [w.text() for w in dlg.compat_card.findChildren(QLabel)]
    qtbot.waitUntil(lambda: any(t.startswith("Fix available: Makes it run.") for t in texts()), timeout=10000)
    assert dlg.fix_check.isChecked() and dlg.fix_btn.text() == "Convert again now"
    asked = []
    monkeypatch.setattr(GameDetailDialog, "_rebuild", lambda self: asked.append(self.gid))
    dlg.fix_check.click()
    qtbot.waitUntil(lambda: GF.is_off(entry) and any("switched off" in t for t in texts()), timeout=5000)
    assert not dlg.fix_check.isChecked() and dlg.fix_btn is None
    dlg.fix_check.click()
    qtbot.waitUntil(lambda: not GF.is_off(entry) and dlg.fix_btn is not None, timeout=5000)
    assert not asked                                        # the switch never starts a conversion
    GC.reconvert(lib.game_dir(rec.id))
    dlg._fill_compat()
    qtbot.waitUntil(lambda: "Fix applied: Makes it run." in texts(), timeout=5000)
    assert dlg.fix_check.isChecked() and dlg.fix_btn is None
    # the files change (an update): what was found for the old ones goes, a late answer about them too
    repo.put()
    old, before = dlg._fix_job, dlg._fix_found
    assert before.pack
    GF.set_off(entry, False)
    (entry / GF.DONE_FILE).unlink()
    ctx.set_busy(rec.id, True)
    ctx.set_busy(rec.id, False)
    assert dlg._fix_job is not old
    dlg._fix_looked(old, before)
    assert dlg._fix_found == GF.Found()
    qtbot.waitUntil(lambda: dlg._fix_job.isFinished() and not any("Fix" in t for t in texts()), timeout=5000)
    # closing the page stops a look that is still running
    dlg._fix_job = None
    stopped = []

    def slow_look(*a, cancel, **k):
        stopped.append(cancel._ev.wait(20))
        raise Cancelled()
    monkeypatch.setattr(GF, "look", slow_look)
    dlg._fill_compat()
    dlg.done(0)
    qtbot.waitUntil(lambda: dlg._fix_job.isFinished(), timeout=5000)
    assert stopped == [True]


def test_a_gamemaker_game_gets_its_buttons_and_texts_when_it_is_added(repo, lib, tmp_path):
    from pspurp.core import import_game
    from test_gamemaker import package
    d = package(tmp_path / "ready")
    (d / "data.bin").write_bytes(ORIGINAL)
    repo.put((head(engine="gamemaker", game_files={"controls.txt": "c.txt"}), {"c.txt": b"cross jump"}))
    rec = import_game(d, lib)
    assert (lib.game_dir(rec.id) / "controls.txt").read_bytes() == b"cross jump"
    assert GF.applied(lib.entry_dir(rec.id))["id"] == "tiny" and rec.sys.fix_source(lib.game_dir(rec.id)) is None


def test_a_fix_for_a_gamemaker_program_names_the_program(repo, lib, tmp_path):
    """The game is taken out of its .exe into a new folder: the fix is found by the .exe all the same."""
    from pspurp.core import import_game
    from test_gamemaker import pc_game
    game = tmp_path / "game"
    game.mkdir()
    program = b"MZ" + bytes(200_000) + (pc_game(tmp_path / "pc") / "data.win").read_bytes() + bytes(5000)
    (game / "Lone.exe").write_bytes(program)
    repo.put((head(engine="gamemaker", files=[{"name": "Lone.exe", "size": len(program), "sha256": hashlib.sha256(program).hexdigest()}],
                   game_files={"controls.txt": "c.txt"}), {"c.txt": b"cross jump"}))
    for source in (game, game / "Lone.exe"):
        rec = import_game(source, lib)
        assert (lib.game_dir(rec.id) / "controls.txt").read_bytes() == b"cross jump"
        assert not list(lib.game_dir(rec.id).rglob("*.exe"))


@pytest.mark.skipif(sys.platform == "win32", reason="7-Zip's own start program is not on every PC")
def test_a_fix_names_a_program_that_7zip_opens_first(repo, lib, tmp_path):
    """An .exe with a 7z in it is unpacked before anything looks for a GameMaker game: the .exe still counts."""
    from pspurp.core import import_game, paths
    from test_gamemaker import pc_game
    sz = paths.find_7z()
    if not sz:
        pytest.skip("no 7-Zip")
    packed = tmp_path / "p.7z"
    subprocess.run([sz, "a", str(packed), "data.win"], cwd=pc_game(tmp_path / "pc"), check=True, capture_output=True)
    program = b"MZ" + bytes(100_000) + packed.read_bytes()
    exe = tmp_path / "Lone.exe"
    exe.write_bytes(program)
    with zipfile.ZipFile(tmp_path / "zipped.zip", "w") as z:
        z.write(exe, "Lone.exe")
    repo.put((head(engine="gamemaker", files=[{"name": "Lone.exe", "size": len(program), "sha256": hashlib.sha256(program).hexdigest()}],
                   game_files={"controls.txt": "c.txt"}), {"c.txt": b"cross jump"}))
    for source in (exe, tmp_path / "zipped.zip"):
        rec = import_game(source, lib)
        assert (lib.game_dir(rec.id) / "controls.txt").read_bytes() == b"cross jump", source
