import os
import io
import math
import shutil
import struct
import sys
import time
import wave
import zlib
from pathlib import Path

import pytest
from PIL import Image

if hasattr(time, "tzset"):      # fixtures write UTC dates as the PSP's; tests of zones set their own (test_card_times)
    os.environ["TZ"] = "UTC"
    time.tzset()

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pspurp.core import lcf, pbp  # noqa: E402

# optional real-data workspace for the slow tests (skipped when absent): $PSPURP_WORKSPACE, else ~/psp-easyrpg
PSP_EASYRPG = Path(os.environ.get("PSPURP_WORKSPACE") or Path.home() / "psp-easyrpg")
HAS_FFMPEG = shutil.which("ffmpeg") is not None
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")


def lcf_str(s: str, enc: str = "cp1252") -> bytes:
    b = s.encode(enc)
    return lcf.write_ber(len(b)) + b


def chunk(cid: int, payload: bytes) -> bytes:
    return lcf.write_ber(cid) + lcf.write_ber(len(payload)) + payload


def make_ldb(title_name: str = "TitleScr", is_2003: bool = False, refs: tuple = ()) -> bytes:
    system = chunk(0x11, title_name.encode()) + chunk(0x13, b"System1")
    if is_2003:
        system += chunk(0x14, b"System2a")
    for r in refs:
        system += chunk(0x1F, chunk(0x01, r.encode()) + b"\x00")
    system += b"\x00"
    body = chunk(0x0B, b"\x00") + chunk(0x16, system)
    if is_2003:
        body += chunk(0x1E, b"\x01\x00")
    return lcf_str("LcfDataBase") + body


def write_wav(path: Path, rate: int = 44100, seconds: float = 0.2, channels: int = 1) -> None:
    n = int(rate * seconds)
    frames = b"".join(struct.pack("<h", int(8000 * math.sin(i / 10))) * channels for i in range(n))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)


def make_game(dest: Path, title: str = "Tiny Quest", is_2003: bool = False, refs: tuple = ("Hero1", "Battle1"),
              full_package: bool = False, title_ext: str = ".png") -> Path:
    """A tiny but structurally real RPG Maker 2000/2003 game."""
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "RPG_RT.ldb").write_bytes(make_ldb("TitleScr", is_2003))
    (dest / "RPG_RT.lmt").write_bytes(lcf_str("LcfMapTree") + b"\x00")
    # map with event command strings referencing resources (length-prefixed like real LMU data)
    lmu = lcf_str("LcfMapUnit") + chunk(0x01, b"\x01") + b"".join(b"\x0b\x00" + lcf_str(r) for r in refs)
    (dest / "Map0001.lmu").write_bytes(lmu)
    ini = f"[RPG_RT]\r\nGameTitle={title}\r\n"
    if full_package:
        ini += "FullPackageFlag=1\r\n"
    (dest / "RPG_RT.ini").write_bytes(ini.encode("cp1252"))
    (dest / "RPG_RT.exe").write_bytes(b"MZ" + b"\x00" * 100)
    for d in ("Title", "CharSet", "Music", "Sound", "System"):
        (dest / d).mkdir(exist_ok=True)
    img = Image.new("RGB", (320, 240), (200, 30, 30))
    img.paste((20, 20, 200), (100, 60, 220, 180))
    if title_ext == ".xyz":
        from pspurp.core.images import encode_xyz
        (dest / "Title" / "TitleScr.xyz").write_bytes(encode_xyz(img.convert("P")))
    else:
        img.save(dest / "Title" / f"TitleScr{title_ext}")
    Image.new("RGB", (96, 128), (0, 255, 0)).save(dest / "CharSet" / "Own.png")
    Image.new("RGB", (160, 80)).save(dest / "System" / "System1.png")
    write_wav(dest / "Sound" / "Beep.wav", 22050)
    (dest / "Music" / "Theme.mid").write_bytes(b"MThd\x00\x00\x00\x06\x00\x00\x00\x01\x00\x60")
    return dest


def make_rtp(dest: Path) -> Path:
    for d in ("CharSet", "ChipSet", "Music", "Sound", "System", "Title"):
        (dest / d).mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (288, 256), (1, 2, 3)).save(dest / "CharSet" / "Hero1.png")
    Image.new("RGB", (288, 256), (1, 2, 3)).save(dest / "CharSet" / "Unused.png")
    write_wav(dest / "Music" / "Battle1.wav", 44100)
    write_wav(dest / "Sound" / "Cursor1.wav", 22050)
    return dest


def make_fake_engine(path: Path) -> Path:
    p = pbp.Pbp()
    p.sections["PARAM.SFO"] = pbp.make_sfo("EasyRPG Player", "UCJS10041", "").build()
    p.sections["DATA.PSP"] = b"~PSP" + b"\x01" * 2000
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(p.build())
    return path


@pytest.fixture(autouse=True)
def _never_touch_real_home(tmp_path_factory, monkeypatch):
    """Every test gets its own app home: no test may read or write the owner's real settings or library
    (a UI test once saved its fake card and library into the real settings.json)."""
    monkeypatch.setenv("PSPURP_NO_LINK_WATCH", "1")   # never talk to a real PSP on this machine's bus
    if not os.environ.get("PSPURP_HOME", "").startswith(str(tmp_path_factory.getbasetemp())):
        monkeypatch.setenv("PSPURP_HOME", str(tmp_path_factory.mktemp("isolated-home")))


@pytest.fixture(autouse=True)
def _no_other_window(monkeypatch):
    """A PSPURP window open on the test computer (another run's, the owner's) makes no command line sync refuse;
    asked about a /proc of the test's own, the check stays real."""
    from pspurp.core import cli
    real = cli.other_app_running
    monkeypatch.setattr(cli, "other_app_running", lambda proc=None, me=None: real(proc, me) if proc else None)


@pytest.fixture
def app_home(tmp_path, monkeypatch):
    home = tmp_path / "apphome"
    monkeypatch.setenv("PSPURP_HOME", str(home))
    make_fake_engine(home / "engine" / "EBOOT.PBP")
    return home


@pytest.fixture(autouse=True)
def _no_fix_index(monkeypatch):
    """Without a key PSPURP asks for no fix packs: no test reaches the real index (test_game_fixes brings its own)."""
    from pspurp.core import game_fixes
    monkeypatch.setattr(game_fixes, "KEYS", {})
    monkeypatch.delenv(game_fixes.URL_ENV, raising=False)


@pytest.fixture
def lib(app_home, tmp_path):
    from pspurp.core.library import Library
    return Library(tmp_path / "Library")


@pytest.fixture
def game_dir(tmp_path):
    return make_game(tmp_path / "src" / "Tiny Quest")


@pytest.fixture
def card(tmp_path):
    root = tmp_path / "card"
    (root / "PSP" / "GAME").mkdir(parents=True)
    (root / "PSP" / "SAVEDATA").mkdir()
    return root


def rar4_stored(files: dict) -> bytes:
    """Minimal RAR 4 archive with stored (uncompressed) files."""
    def block(htype, flags, body):
        size = 7 + len(body)
        hdr = struct.pack("<BHH", htype, flags, size) + body
        return struct.pack("<H", zlib.crc32(hdr) & 0xFFFF) + hdr
    out = b"Rar!\x1a\x07\x00" + block(0x73, 0, b"\x00" * 6)
    for name, data in files.items():
        nb = name.replace("/", "\\").encode()
        body = struct.pack("<IIBIIBBHI", len(data), len(data), 2, zlib.crc32(data), 0x5A000000 >> 0 & 0xFFFFFFFF,
                           20, 0x30, len(nb), 0x20) + nb
        out += block(0x74, 0x8000, body) + data
    out += block(0x7B, 0x4000, b"")
    return out


@pytest.fixture(autouse=True)
def _install_place_reset():
    """PSPURP's place on the card (core/pspurp.py: the card in use's install): no test leaks a category folder."""
    yield
    from pspurp.core import pspurp
    pspurp.use_install(pspurp.PSPURP_DIR)


@pytest.fixture(autouse=True)
def _experimental_engines_reset():
    """Ren'Py / the experimental Discover lists: every AppContext switches them; no test leaks its choice."""
    yield
    from pspurp.core import itch
    from pspurp.core.systems import renpy
    renpy.set_enabled(None)
    itch.set_experimental(False)


@pytest.fixture(autouse=True)
def _community_offline(monkeypatch):
    """No test talks to the real community server: unmocked calls behave like being offline."""
    from pspurp.core import community

    def offline(*_a, **_k):
        raise OSError("tests are offline")
    monkeypatch.setattr(community, "urllib_transport", offline)


@pytest.fixture(autouse=True)
def _collect_on_ui_thread():
    """Collect garbage on the UI thread after each test. Left to the cyclic GC, a test's AppContext (and the
    QTimers of its children, e.g. the shared-lists ListSync) can be freed on a worker thread, where Qt cannot
    stop the timers; the UI thread then fires a timer of a deleted object (segfault in a later test).

    First stop the Jobs (QThreads) the test left running: deleting one mid-run (the collect below, or a closed
    parent widget) makes Qt abort the whole run ("QThread: Destroyed while thread is still running"), and a
    leftover job skews later tests that look at running jobs (Job.shutdown_all, Job.library_work).

    Then delete the widgets pytest-qt closed (``deleteLater``): outside a running event loop Qt never gets to
    them, so pages of earlier tests piled up, still connected to app-wide signals and re-polished by every
    theme switch."""
    yield
    _stop_leftover_jobs()
    _flush_deferred_deletes()
    import gc
    gc.collect()


_stuck_jobs: list = []   # jobs that ignored their cancel: kept referenced so nothing deletes them mid-run


def _stop_leftover_jobs(timeout_ms: int = 10000) -> None:
    import warnings
    jobs = sys.modules.get("pspurp.ui.jobs")
    if jobs is None:           # no test so far started a Job
        return
    left = jobs.Job.shutdown_all(timeout_ms)   # cancel + wait; detaches the ones still running from their parents
    if left:
        _stuck_jobs.extend(left)
        warnings.warn(f"{len(left)} Job(s) still running {timeout_ms} ms after the test cancelled them: "
                      + "; ".join(describe_job(j) for j in left), stacklevel=1)


def _flush_deferred_deletes() -> None:
    if "PySide6.QtCore" not in sys.modules:
        return
    from PySide6.QtCore import QCoreApplication, QEvent
    if QCoreApplication.instance() is not None:
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)


@pytest.fixture(autouse=True)
def _desktop_sized_screen(monkeypatch):
    """The offscreen platform's screen is 800x800, smaller than the windows' opening sizes: widgets.fit_to_screen
    would shrink every main window / dialog to its minimum. Tests see a 1920x1080 desktop unless they patch
    ``QScreen.availableGeometry`` themselves (a small laptop screen)."""
    try:
        from PySide6.QtCore import QRect
        from PySide6.QtGui import QScreen
    except ImportError:
        return
    monkeypatch.setattr(QScreen, "availableGeometry", lambda self: QRect(0, 0, 1920, 1080))


@pytest.fixture(autouse=True)
def _no_game_index(monkeypatch):
    """PSPURP's game index never syncs in tests unless a test turns it on (``monkeypatch.delenv``)."""
    monkeypatch.setenv("PSPURP_INDEX", "off")


TMP_ROOT = ROOT / ".pytest-tmp"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:   # someone else's process
        return True
    except OSError:
        return False
    return True


def prune_tmp_runs(root: Path, keep: Path | None = None) -> None:
    """Free the temp folders of finished runs (``run-<pid>`` whose process is gone) and the old fixed-folder
    layout's leftovers; a running run's folder is never touched."""
    if not root.is_dir():
        return
    for p in root.iterdir():
        if keep is not None and p == keep:
            continue
        name = p.name
        if name.startswith("run-") and name[4:].isdigit() and _pid_alive(int(name[4:])):
            continue
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=True)
        else:
            try:
                p.unlink()
            except OSError:
                pass


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    """Each run gets its own temp folder, .pytest-tmp/run-<pid>: with one fixed --basetemp, two runs in one
    checkout (parallel per-file runs) wiped each other's tmp_path at start-up. An explicit --basetemp wins;
    xdist workers get theirs from the controller."""
    _scale_qt_waits()
    if config.option.basetemp or hasattr(config, "workerinput"):
        return
    run = TMP_ROOT / f"run-{os.getpid()}"
    TMP_ROOT.mkdir(exist_ok=True)
    prune_tmp_runs(TMP_ROOT, keep=run)
    config.option.basetemp = str(run)


# Every qtbot wait gets WAIT_SCALE times its timeout. On a loaded machine (the full suite next to other runs) the
# UI thread can need seconds to reach a queued signal: a window's first show runs thousands of Python callbacks,
# each waiting for the GIL (test_psp_page_offers_to_open_unmounted_stick: the mount job's answer came 3-7 s after
# its work was done, past the 5 s it waited). A wait returns as soon as its condition holds, so only a failing
# test takes longer.
WAIT_SCALE = float(os.environ.get("PSPURP_TEST_WAIT_SCALE") or 4)


def _scale_qt_waits() -> None:
    import functools
    import inspect
    try:
        from pytestqt.qtbot import QtBot
    except ImportError:
        return
    if getattr(QtBot, "_pspurp_scaled", False):
        return
    for name in ("waitUntil", "waitSignal", "waitSignals", "waitCallback", "waitExposed", "waitActive"):
        fn = getattr(QtBot, name, None)
        if fn is None or "timeout" not in inspect.signature(fn).parameters:
            continue

        def scaled(fn, default):
            @functools.wraps(fn)
            def wait(self, *args, timeout=default, **kwargs):
                if timeout and timeout > 0:      # 0 / -1: no timeout, kept as is
                    timeout = int(timeout * WAIT_SCALE)
                return fn(self, *args, timeout=timeout, **kwargs)
            return wait
        setattr(QtBot, name, scaled(fn, inspect.signature(fn).parameters["timeout"].default))
    QtBot._pspurp_scaled = True


_exit_status = 0


def pytest_sessionfinish(session, exitstatus):
    global _exit_status
    _exit_status = int(exitstatus)


def pytest_unconfigure(config):
    """Stop the worker jobs a test left running, as the app does on quit. A QThread still running when the
    interpreter frees it at exit aborts the process ("QThread: Destroyed while thread is still running", a core
    dump after a green run). One that ignores its cancel token: leave at once with pytest's status, as the app."""
    jobs = sys.modules.get("pspurp.ui.jobs")
    if jobs is None:
        return
    left = jobs.Job.shutdown_all(5000)
    if left:
        # say which ones: a leaking test is invisible otherwise (and later unconfigure hooks, e.g. coverage, skip)
        print(f"\nconftest: {len(left)} worker job(s) ignored cancel at session end, leaving with os._exit("
              f"{_exit_status}):", file=sys.stderr)
        for j in left:
            print(f"  {describe_job(j)}", file=sys.stderr)
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(_exit_status)


def describe_job(job) -> str:
    """``module.function`` a stuck job runs, plus what it does to the library."""
    fn = getattr(job, "_fn", None)
    name = getattr(fn, "__qualname__", None) or repr(fn)
    out = f"{type(job).__name__}: {getattr(fn, '__module__', '?')}.{name}"
    return out + (f" ({job.work})" if getattr(job, "work", "") else "")
