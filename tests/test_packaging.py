"""What a release build needs is there: every helper program is fetched or built, with its terms (packaging/)."""
import importlib.util
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PACKAGING = ROOT / "packaging"
if not PACKAGING.is_dir():
    pytest.skip("no packaging folder", allow_module_level=True)
sys.path.insert(0, str(PACKAGING))


@pytest.mark.skipif(os.name == "nt" or not (shutil.which("cc") or shutil.which("gcc")), reason="no C compiler")
def test_gdlua_is_built_from_its_source(tmp_path):
    subprocess.run([sys.executable, str(PACKAGING / "build-gdlua.py"), "--out", str(tmp_path)], check=True, capture_output=True)
    lua = tmp_path / "t.lua"
    lua.write_text('io.write(loadstring("return 1+1.5")(), " ", bit.band(7, 3), " ", type(gdnoise), " ", #string.dump(loadstring("return 1")))')
    out = subprocess.run([str(tmp_path / "gdlua"), str(lua)], capture_output=True, text=True).stdout.split()
    assert out[:3] == ["2.5", "3", "table"] and int(out[3]) > 50
    terms = (tmp_path / "gdlua-License.txt").read_text()
    assert "Lua.org, PUC-Rio" in terms and "Jordan Peck" in terms and "Godot Engine contributors" in terms


def test_gmxtool_comes_with_licences_and_source(tmp_path):
    import setup_gmxtool
    z = tmp_path / "gmxtool-win-x64.zip"
    with zipfile.ZipFile(z, "w") as f:
        for n in ("gmxtool.exe", "LICENSE-GPL-3.0.txt", "SOURCE.txt", "source/Program.cs"):
            f.writestr(n, n)
    out = tmp_path / "bin"
    out.mkdir()
    setup_gmxtool.main(str(z), out)
    assert {p.name for p in out.iterdir()} == {"gmxtool.exe", "gmxtool-LICENSE-GPL-3.0.txt", "gmxtool-SOURCE.txt",
                                               "gmxtool-source.zip"}
    assert zipfile.ZipFile(out / "gmxtool-source.zip").namelist() == ["source/Program.cs"]


def test_both_systems_get_every_program():
    fetch = (PACKAGING / "fetch-tools.py").read_text()
    flow = (ROOT / ".github" / "workflows" / "release.yml").read_text()
    appimage = (PACKAGING / "build-appimage.sh").read_text()
    for system in ("linux", "windows"):
        assert f'fetch("gmxtool-{system}")' in fetch
    for script in ("build-gdlua.py", "build-midi.py"):
        assert script in flow and script in appimage      # Windows builds by the workflow, the AppImage by its script


def test_a_folder_of_licences_is_no_part_of_a_player(tmp_path):
    """refresh_runtimes lists what a memory stick gets: not the licences beside a player (the folder may lie in one called so)."""
    spec = importlib.util.spec_from_file_location("refresh_runtimes", ROOT / "packaging" / "refresh_runtimes.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    d = tmp_path / "licenses" / "player"
    (d / "licenses").mkdir(parents=True)
    for n in ("EBOOT.PBP", "LICENSE.md", "SOURCE.txt", "licenses/AGPL-3.0.txt"):
        (d / n).write_bytes(b"x")
    assert list(mod.runtime_files(d)) == ["EBOOT.PBP"]


@pytest.mark.parametrize("orig,left", [(None, None), ("", None), ("/opt/mine", "/opt/mine")])
def test_programs_of_the_system_get_the_users_library_path(monkeypatch, orig, left):
    from pspurp.core import child_env
    env = {"LD_LIBRARY_PATH": "/tmp/app/_internal:/opt/mine"}
    if orig is not None:
        env["LD_LIBRARY_PATH_ORIG"] = orig
    before = dict(env)
    child_env.give_back(env)
    assert env == before                                        # not packaged: the user's own setting stays
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    child_env.give_back(env)
    assert env == before
    monkeypatch.setattr(sys, "platform", "linux")
    child_env.give_back(env)
    assert env.get("LD_LIBRARY_PATH") == left and "LD_LIBRARY_PATH_ORIG" not in env
    assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"


def test_our_program_that_needs_our_libraries_gets_them(monkeypatch):
    from pspurp.core import child_env
    assert child_env.with_our_libraries("/x/gmxtool") == ["/x/gmxtool"]                # not packaged
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", "/tmp/app/_internal", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    assert child_env.with_our_libraries("gmxtool.exe") == ["gmxtool.exe"]
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    assert child_env.with_our_libraries("/x/gmxtool") == ["/usr/bin/env", "LD_LIBRARY_PATH=/tmp/app/_internal", "/x/gmxtool"]
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/mine")
    assert child_env.with_our_libraries("/x/gmxtool")[1] == "LD_LIBRARY_PATH=/tmp/app/_internal:/opt/mine"


@pytest.mark.skipif(shutil.which("git") is None, reason="no git")
def test_a_new_converter_pin_keeps_the_licences(tmp_path, monkeypatch):
    """The converter's repo has no licence files in its older commits: the app's stay, and a commit's own win."""
    import sync_godot_converter as S
    repo, dest = tmp_path / "repo", tmp_path / "dest"

    def git(*a):
        return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True)

    repo.mkdir()
    git("init", "-q")
    for f in S.FILES:
        (repo / f).parent.mkdir(parents=True, exist_ok=True)
        (repo / f).write_text("x")
    for f, text in (("gdconvert/a.py", "a"), ("common/abi.py", "ABI = 3\n"), ("third_party/cslua/LICENSE", "apache")):
        (repo / f).parent.mkdir(parents=True, exist_ok=True)
        (repo / f).write_text(text)
    git("add", "-A"), git("commit", "-qm", "one")
    monkeypatch.setattr(S, "DEST", dest)
    for f in ("LICENSE", "licenses/Lua-MIT.txt", "third_party/cslua/README.md", "gdconvert/gone.py"):
        (dest / f).parent.mkdir(parents=True, exist_ok=True)
        (dest / f).write_text("ours")
    S.sync(repo, "HEAD")
    assert (dest / "LICENSE").read_text() == (dest / "licenses/Lua-MIT.txt").read_text() == "ours"
    assert (dest / "third_party/cslua/README.md").read_text() == "ours" and not (dest / "gdconvert/gone.py").exists()
    (repo / "LICENSE").write_text("theirs")
    git("add", "-A"), git("commit", "-qm", "two")
    S.sync(repo, "HEAD")
    assert (dest / "LICENSE").read_text() == "theirs" and (dest / "licenses/Lua-MIT.txt").read_text() == "ours"
