"""packaging/check_bundle.py: a library that only the build computer has must stop the build of the AppImage."""
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("check_bundle",
                                               Path(__file__).parents[1] / "packaging" / "check_bundle.py")
CB = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(CB)

LINKS = {}      # file name -> (needed, search folders): stands in for objdump


@pytest.fixture
def pkg(tmp_path):
    LINKS.clear()

    def add(rel, needed=(), rpath=()):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"\x7fELF" + b"\0" * 12)
        LINKS[p.name] = (list(needed), list(rpath))
        return p
    add.root = tmp_path
    add("pspurp", ["libc.so.6"])
    return add


def missing(pkg):
    return CB.missing(pkg.root, read=lambda p: LINKS[p.name])


def test_the_library_of_issue_3_is_found(pkg):
    pkg("_internal/libdbus-1.so.3", ["libsystemd.so.0", "libc.so.6"])
    assert missing(pkg) == {"libsystemd.so.0": ["_internal/libdbus-1.so.3"]}
    pkg("_internal/libsystemd.so.0", ["libc.so.6"])
    assert missing(pkg) == {}


def test_plugins_count_and_their_search_folder_is_used(pkg):
    pkg("_internal/PySide6/Qt/plugins/platforms/libqxcb.so", ["libQt6XcbQpa.so.6"], ["$ORIGIN/../../lib"])
    assert list(missing(pkg)) == ["libQt6XcbQpa.so.6"]
    pkg("_internal/PySide6/Qt/lib/libQt6XcbQpa.so.6")
    assert missing(pkg) == {}


def test_a_copy_where_the_loader_does_not_look_does_not_count(pkg):
    pkg("_internal/_ssl.so", ["libssl.so.3"], ["/opt/python/lib"])
    pkg("_internal/other.libs/libssl.so.3")
    assert missing(pkg) == {"libssl.so.3": ["_internal/_ssl.so"]}


def test_a_link_to_a_library_counts_a_dead_one_does_not(pkg):
    real = pkg("_internal/PySide6/Qt/lib/libQt6Core.so.6")
    pkg("_internal/QtCore.abi3.so", ["libQt6Core.so.6"])
    (pkg.root / "_internal/libQt6Core.so.6").symlink_to("PySide6/Qt/lib/libQt6Core.so.6")
    assert missing(pkg) == {}
    real.unlink()
    assert list(missing(pkg)) == ["libQt6Core.so.6"]


def test_other_files_are_left_alone_and_an_empty_folder_is_no_pass(pkg, tmp_path):
    (pkg.root / "_internal").mkdir()
    (pkg.root / "_internal" / "notes.so").write_text("GROUP ( libc.so.6 )")
    assert missing(pkg) == {}
    (tmp_path / "empty").mkdir()
    assert CB.main([str(tmp_path / "empty")]) == 1


@pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("gcc") or not shutil.which("objdump"),
                    reason="needs gcc and objdump")
def test_real_files(tmp_path, capsys):
    def cc(out, *args):
        subprocess.run(["gcc", "-shared", "-nostdlib", "-Wl,--no-as-needed", "-x", "c", "/dev/null", "-x", "none",
                        "-o", str(out), *args], check=True)
    top = tmp_path / "pkg" / "_internal"
    (top / "sub").mkdir(parents=True)
    cc(tmp_path / "libgone.so.1", "-Wl,-soname,libgone.so.1")
    cc(top / "libhere.so.1", "-Wl,-soname,libhere.so.1")
    cc(top / "sub" / "mod.so", str(top / "libhere.so.1"), str(tmp_path / "libgone.so.1"),
       "-Wl,-rpath,$ORIGIN/..")
    assert CB.dynamic(top / "sub" / "mod.so") == (["libhere.so.1", "libgone.so.1"], ["$ORIGIN/.."])
    assert CB.main([str(tmp_path / "pkg")]) == 1
    assert "libgone.so.1, needed by _internal/sub/mod.so" in capsys.readouterr().err
    (tmp_path / "libgone.so.1").rename(top / "libgone.so.1")
    assert CB.main([str(tmp_path / "pkg")]) == 0


def test_a_helper_program_starts_without_our_folder(pkg):
    """child_env.give_back: programs PSPURP starts don't get the package's library folder, gmxtool does"""
    pkg("_internal/libstdc++.so.6")
    pkg("_internal/pspurp/bin/gmxtool", ["libstdc++.so.6"])
    assert missing(pkg) == {}
    pkg("_internal/pspurp/bin/other", ["libstdc++.so.6"])
    assert missing(pkg) == {"libstdc++.so.6": ["_internal/pspurp/bin/other"]}
