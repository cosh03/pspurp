"""Headless command line: pspurp sync / pspurp card (core/cli.py) on a mounted card and over the fake link."""
import json
import shutil
import time
from pathlib import Path

import pytest

from pspurp.core import cli
from pspurp.core.library import Library
from pspurp.core.settings import Settings

from test_twoway import world  # noqa: F401 - fixture
from test_sync_core import tree


@pytest.fixture
def settings(lib, app_home):
    s = Settings()
    s.library_dir = str(lib.root)
    s.home_menu = False
    s.save()
    return s


def run(capsys, *argv, opener=cli.open_card):
    code = cli.main(list(argv), opener=opener)
    out = capsys.readouterr()
    return code, out.out, out.err


def jrun(capsys, *argv, opener=cli.open_card):
    code, out, err = run(capsys, *argv, "--json", opener=opener)
    return code, json.loads(out) if out.strip() else None, err


def items(d):
    return {i["title"]: i for i in d["items"]}


def test_dry_run_shows_the_plan_and_writes_nothing(lib, card, world, settings, capsys):
    before = tree(card)
    code, out, _ = run(capsys, "sync", "--dry-run", "--card", str(card))
    assert code == 0
    assert "Beta Game" in out and "saves → PC" in out and "Needs" in out
    code, d, _ = jrun(capsys, "sync", "-n", "--card", str(card))
    it = items(d)
    assert it["Beta Game"]["game"] == "to_psp" and it["Alpha Game"]["saves"] == "to_pc"
    assert d["fits"] and d["card"]["kind"] == "usb-storage"
    assert tree(card) == before


def test_only_syncs_just_that_game(lib, card, world, settings, capsys):
    b = world["b"]
    code, out, err = run(capsys, "sync", "--card", str(card), "--only", b.id)
    assert code == 0, (out, err)
    assert (card / "PSP/GAME/BetaGame").is_dir() or any("Beta" in p.name for p in (card / "PSP/GAME").iterdir())
    # unticked games push no saves; Alpha's PSP saves still go to the PC (backup), Gamma untouched
    code, d, _ = jrun(capsys, "sync", "-n", "--card", str(card))
    assert items(d)["Beta Game"]["game"] is None


@pytest.fixture
def due(monkeypatch, lib):
    """Every library game is due for a slow card copy (a Godot game a newer converter converts again) until
    prepare_card_copies ran for it; returns the ids it ran for, in order."""
    from pspurp.core.systems.base import GameSystem
    ran = []
    monkeypatch.setattr(GameSystem, "card_copies_due",
                        lambda self, gdir: None if Path(gdir).name in ran else "convert again")
    monkeypatch.setattr(GameSystem, "prepare_card_copies",
                        lambda self, gdir, progress=None, cancel=None: ran.append(Path(gdir).name))
    return ran


def test_dry_run_lists_slow_card_copies_without_making_them(lib, card, world, settings, capsys, due):
    """12-22: 'sync -n --only X' reconverted every out-of-date Godot game first (6 min): a dry run only reports."""
    a, b, g = world["a"], world["b"], world["g"]
    code, d, _ = jrun(capsys, "sync", "-n", "--card", str(card))
    assert code == 0 and due == []
    assert {c["game_id"] for c in d["convert_first"]} == {a.id, b.id, g.id}
    assert {c["reason"] for c in d["convert_first"]} == {"convert again"}
    code, d, _ = jrun(capsys, "sync", "-n", "--card", str(card), "--only", b.id)
    assert due == [] and [c["game_id"] for c in d["convert_first"]] == [b.id]
    assert items(d)["Beta Game"]["game"] == "to_psp"
    code, out, _ = run(capsys, "sync", "-n", "--card", str(card), "--only", "beta")
    assert due == [] and "first convert again (not done in a dry run" in out and "Beta Game" in out
    # Alpha is in sync with its old card copy: not a plan item yet, still a valid --only that only gets listed
    code, d, err = jrun(capsys, "sync", "-n", "--card", str(card), "--only", a.id)
    assert code == 0, err
    assert due == [] and [c["game_id"] for c in d["convert_first"]] == [a.id]
    assert items(d)["Beta Game"]["game"] is None                         # --only still narrows the selection


def test_only_makes_just_the_chosen_games_card_copies(lib, card, world, settings, capsys, due):
    a, b = world["a"], world["b"]
    code, out, err = run(capsys, "sync", "--card", str(card), "--only", b.id)
    assert code == 0, (out, err)
    assert set(due) == {lib.game_dir(b.id).name} and "convert again first" in err
    due.clear()
    code, out, err = run(capsys, "sync", "--card", str(card), "--only", "Alpha")     # a title prefix
    assert code == 0, (out, err)
    assert set(due) == {lib.game_dir(a.id).name}


def test_a_full_sync_makes_every_due_card_copy_first(lib, card, world, settings, capsys, due):
    code, out, err = run(capsys, "sync", "--card", str(card))
    assert code == 0, (out, err)
    assert {lib.game_dir(world[k].id).name for k in "abg"} <= set(due)


def test_untick_and_title_prefix(lib, card, world, settings, capsys):
    code, d, _ = jrun(capsys, "sync", "-n", "--card", str(card), "--untick", "beta")
    assert items(d)["Beta Game"]["game"] is None
    assert "Beta Game" in [i["title"] for i in d["items"] if i["key"] in d["unticked_proposals"]]


def test_unknown_or_ambiguous_ids_are_errors(lib, card, world, settings, capsys):
    code, out, err = run(capsys, "sync", "-n", "--card", str(card), "--only", "nope")
    assert code == 1 and "matches nothing" in err
    code, out, err = run(capsys, "sync", "-n", "--card", str(card), "--only", "")
    assert code == 0


def test_remove_is_for_this_sync_only(lib, card, world, settings, capsys):
    a = world["a"]
    ad = world["ad"]
    assert ad.is_dir()
    code, d, _ = jrun(capsys, "sync", "-n", "--card", str(card), "--remove", a.id)
    assert items(d)["Alpha Game"]["remove"] and ad.is_dir()
    code, out, err = run(capsys, "sync", "--card", str(card), "--remove", a.id, "--only", a.id)
    assert code == 0, (out, err)
    assert not (ad / "EBOOT.PBP").exists() and not (ad / "RPG_RT.ldb").exists(), out + err   # saves stay
    assert Library(lib.root).get(a.id).psp_sync         # offered again next time
    assert any(lib.saves_dir(a.id).iterdir())           # saves were backed up first


def test_keep_pc_only_marks_the_library(lib, card, world, settings, capsys):
    a = world["a"]
    code, out, err = run(capsys, "sync", "--card", str(card), "--keep-pc-only", "Alpha", "--only", "Alpha")
    assert code == 0, (out, err)
    assert not (world["ad"] / "EBOOT.PBP").exists() and not Library(lib.root).get(a.id).psp_sync
    code, d, _ = jrun(capsys, "sync", "-n", "--card", str(card))
    assert items(d)["Alpha Game"]["game"] is None       # not offered back


def _hello(host0: Path, free_mb: int, cid="cardX", extra: str = ""):
    host0.mkdir(parents=True, exist_ok=True)
    (host0 / "pspurp-hello").write_text(f"pspurp-hello=1\ncard_id={cid}\ncard_free_mb={free_mb}\n"
                                        f"card_total_mb=4000\nrunning=launcher\n{extra}")


def _link_opener(fake, host0):
    from pspurp.core import psplink_transfer as pt
    return lambda card, link: cli.open_link(host0, connect=lambda: pt.PspTransfer.connect(fake.connector))


def test_over_the_link(lib, card, world, settings, capsys, tmp_path):
    from pspurp.core.psplink_fake import FakePsp
    fake = FakePsp(card)
    host0 = tmp_path / "host0"
    _hello(host0, 1024)
    op = _link_opener(fake, host0)
    code, d, _ = jrun(capsys, "card", opener=op)
    titles = {g["title"] for g in d["games"]}
    assert {"Alpha Game", "Gamma Game"} <= titles and d["card"]["kind"] == "link"
    code, out, err = run(capsys, "sync", "--only", world["b"].id, opener=op)
    assert code == 0, (out, err)
    assert any("Beta" in p.name for p in (card / "PSP/GAME").rglob("*") if p.is_dir())


def _beta_on(card) -> bool:
    return any("Beta" in p.name for p in (card / "PSP/GAME").rglob("*") if p.is_dir())


def test_after_a_sync_over_the_link_the_launcher_reads_its_list_again(lib, card, world, settings, capsys, tmp_path, monkeypatch):
    """--link-card: the PSP of that card gets "pending apply" once; not on a dry run, with nothing written, or in a game."""
    from pspurp.core import link_watch, psp_link, psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    fake = FakePsp(card)
    roots = {"slimcard": tmp_path / "run-slim", "streetcard": tmp_path / "run-street"}
    cid = (card / "PSP/PSPURP/card-id.txt").read_text().strip() if (card / "PSP/PSPURP/card-id.txt").is_file() else "slimcard"
    roots[cid] = roots.pop("slimcard")
    for c, r in roots.items():
        _hello(r, 1024, cid=c)
    monkeypatch.setattr(psp_link, "find_relay", lambda c, proc=None: psp_link.Relay(roots[c], 10100) if c in roots else None)
    monkeypatch.setattr(pt, "tcp_connector", lambda host="127.0.0.1", port=0, **k: fake.connector)
    f, other = roots[cid] / link_watch.INPUT, roots["streetcard"] / link_watch.INPUT
    beta = ["sync", "--only", world["b"].id, "--link-card", cid]
    assert run(capsys, *beta, "-n")[0] == 0 and not f.exists()
    code, d, err = jrun(capsys, *beta)
    assert code == 0 and d["launcher_reloaded"] is True, err
    assert f.read_text().split()[1:] == ["pending", "apply"] and not other.exists()
    f.unlink()
    code, d, _ = jrun(capsys, *beta)                                     # nothing to write any more
    assert code == 0 and "launcher_reloaded" not in d and not f.exists()
    _hello(roots[cid], 1024, cid=cid, extra="running=game\ngame=other\n")
    code, d, err = jrun(capsys, "sync", "--remove", world["b"].id, "--only", world["b"].id, "--link-card", cid)
    left = [p for p in (card / "PSP/GAME").rglob("*") if "Beta" in str(p) and p.name == "EBOOT.PBP"]
    assert code == 0 and not left and "launcher_reloaded" not in d and not f.exists(), (left, err)


@pytest.mark.parametrize("extra,sent", [((), False), (("--no-reload",), None)])
def test_a_launcher_that_cannot_be_told_is_a_hint_not_a_failed_sync(lib, card, world, settings, capsys, tmp_path, monkeypatch, extra, sent):
    from pspurp.core import link_watch
    from pspurp.core.psplink_fake import FakePsp
    host0 = tmp_path / "host0"
    _hello(host0, 1024)

    def broken(*a):
        raise PermissionError("host0 is read-only")
    monkeypatch.setattr(link_watch, "_write_command", broken)
    code, out, err = run(capsys, "sync", "--only", world["b"].id, *extra, opener=_link_opener(FakePsp(card), host0))
    assert code == 0 and "Sync finished." in out and _beta_on(card)
    assert (cli.RELOAD_HINT in out) is (sent is False)


def test_low_battery_warns_but_syncs(lib, card, world, settings, capsys, tmp_path):
    """<= 20 % and not charging: the plan says so (text and --json), the sync still runs; charging: no warning."""
    from pspurp.core.psplink_fake import FakePsp
    host0 = tmp_path / "host0"
    _hello(host0, 1024, extra="battery=15\ncharging=0\nac=0\n")
    op = _link_opener(FakePsp(card), host0)
    code, d, _ = jrun(capsys, "sync", "-n", "--only", world["b"].id, opener=op)
    assert code == 0 and d["battery"]["percent"] == 15 and "15%" in d["battery"]["warning"]
    code, out, err = run(capsys, "sync", "--only", world["b"].id, opener=op)
    assert code == 0, (out, err)
    assert "Warning: The PSP's battery is at 15%" in out and "Sync finished." in out and _beta_on(card)
    _hello(host0, 1024, extra="battery=15\ncharging=1\nac=1\n")
    code, d, _ = jrun(capsys, "sync", "-n", opener=op)
    assert d["battery"]["charging"] and d["battery"]["warning"] == ""
    code, out, _ = run(capsys, "sync", "-n", opener=op)
    assert "Warning" not in out


def test_battery_at_stop_level_stops_the_sync(lib, card, world, settings, capsys, tmp_path, monkeypatch):
    """<= 5 % on battery power: the sync stops (between files, nothing written when it starts there) with the
    reason, exit 3; it stops too when the level drops there mid-sync; --ignore-battery runs it anyway."""
    from pspurp.core import sync_core
    from pspurp.core.psplink_fake import FakePsp
    host0 = tmp_path / "host0"
    _hello(host0, 1024, extra="battery=4\ncharging=0\n")
    op = _link_opener(FakePsp(card), host0)
    code, out, err = run(capsys, "sync", "--only", world["b"].id, opener=op)
    assert code == cli.EXIT_FAILED, (out, err)
    assert "Sync stopped. The PSP's battery is down to 4%" in out and not _beta_on(card)
    code, d, _ = jrun(capsys, "sync", "--only", world["b"].id, opener=op)
    assert code == cli.EXIT_FAILED and d["cancelled"] and "4%" in d["stopped"]
    # starts at 30 %, drops to 5 % while it runs: the watch cancels the run's token
    _hello(host0, 1024, extra="battery=30\ncharging=0\n")
    monkeypatch.setattr(cli, "BATTERY_POLL_S", 0.01)
    real_run = sync_core.run

    def run_draining(*a, **k):
        _hello(host0, 1024, extra="battery=5\ncharging=0\n")
        end = time.monotonic() + 5
        while not k["cancel"].cancelled and time.monotonic() < end:
            time.sleep(0.01)
        assert k["cancel"].cancelled
        return real_run(*a, **k)
    monkeypatch.setattr(sync_core, "run", run_draining)
    code, out, err = run(capsys, "sync", "--only", world["b"].id, opener=op)
    assert code == cli.EXIT_FAILED and "down to 5%" in out and not _beta_on(card), (out, err)
    monkeypatch.setattr(sync_core, "run", real_run)
    _hello(host0, 1024, extra="battery=4\ncharging=0\n")
    code, out, err = run(capsys, "sync", "--only", world["b"].id, "--ignore-battery", opener=op)
    assert code == 0 and _beta_on(card), (out, err)


def test_does_not_fit_suggests_removals(lib, card, world, settings, capsys, tmp_path):
    from pspurp.core.psplink_fake import FakePsp
    host0 = tmp_path / "host0"
    _hello(host0, 0)
    op = _link_opener(FakePsp(card), host0)
    (card / "VIDEO").mkdir()
    (card / "VIDEO" / "clip.mp4").write_bytes(b"v" * 5000)          # #81: not PSPURP's, outside PSP/
    (card / "MEMSTICK.IND").write_bytes(b"")
    before = tree(card)
    code, d, _ = jrun(capsys, "sync", "--only", world["b"].id, opener=op)
    assert code == cli.EXIT_NOFIT and not d["fits"]
    assert d["suggest_remove"] and d["suggest_remove"][0]["bytes"] > 0
    assert [(o["path"], o["bytes"]) for o in d["other_content"]] == [("VIDEO", 5000)]
    assert tree(card) == before
    code, out, _ = run(capsys, "sync", "--only", world["b"].id, opener=op)
    assert code == cli.EXIT_NOFIT and "--remove" in out
    assert "Make room on the stick" in out and "[VIDEO]" in out


def test_refuses_while_the_window_is_open(lib, card, world, settings, capsys, monkeypatch):
    monkeypatch.setattr(cli, "other_app_running", lambda: 4242)
    code, out, err = run(capsys, "sync", "--card", str(card))
    assert code == 1 and "4242" in err
    code, out, err = run(capsys, "sync", "-n", "--card", str(card))   # a dry run is fine
    assert code == 0


def test_other_app_running_reads_proc(tmp_path):
    proc = tmp_path / "proc"
    for pid, argv in {"10": ["python", "-m", "pspurp"], "11": ["python", "-m", "pspurp", "sync"],
                      "12": ["/opt/PSPURP/pspurp"], "13": ["bash"]}.items():
        (proc / pid).mkdir(parents=True)
        (proc / pid / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    assert cli.other_app_running(proc, me=99) in (10, 12)
    shutil.rmtree(proc / "10"), shutil.rmtree(proc / "12")
    assert cli.other_app_running(proc, me=99) is None


def test_card_lists_games_with_sizes(lib, card, world, settings, capsys):
    code, out, _ = run(capsys, "card", "--card", str(card))
    assert code == 0 and "Alpha Game" in out and "only on the PSP" in out
    code, d, _ = jrun(capsys, "card", "--card", str(card))
    g = {x["title"]: x for x in d["games"]}
    assert g["Alpha Game"]["bytes"] > 0 and g["Alpha Game"]["in_library"]


def test_link_card_picks_that_psps_relay_and_port(lib, card, world, settings, capsys, tmp_path, monkeypatch):
    """--link-card: host0 + transfer port (base + 8) of the relay whose hello names the card (a WiFi PSP)."""
    from pspurp.core import psp_link, psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    fake = FakePsp(card)
    host0 = tmp_path / "run-slim"
    _hello(host0, 1024)
    seen = {}

    def connector(host=None, port=None, timeout=3.0):
        seen["port"] = port
        return fake.connector
    monkeypatch.setattr(psp_link, "find_relay", lambda cid, proc=None: psp_link.Relay(host0, 10100, True)
                        if cid == "slimcard" else None)
    monkeypatch.setattr(pt, "tcp_connector", connector)
    code, d, _ = jrun(capsys, "card", "--link-card", "slimcard")
    assert code == 0 and d["card"]["kind"] == "link" and seen["port"] == 10108
    code, out, err = run(capsys, "card", "--link-card", "other")
    assert code != 0 and "other" in err
    code, out, err = run(capsys, "card", "--link-card", "slimcard", "--card", str(card))
    assert code != 0 and "exclude" in err


def test_wifi_link_sync_verifies_by_readback(lib, card, world, settings, capsys, tmp_path, monkeypatch):
    """Over WiFi (--link-card -> a WiFi relay) every file is read back by the PSP before it gets its name: a card that
    stores something else fails the sync (exit 3), it is never reported done."""
    from pspurp.core import psp_link, psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    fake = FakePsp(card)
    host0 = tmp_path / "run-slim"
    _hello(host0, 1024)
    puts = []
    real_put = fake._put

    def spy(flags, seq, pl):
        puts.append(flags)
        return real_put(flags, seq, pl)
    monkeypatch.setattr(fake, "_put", spy)
    monkeypatch.setattr(psp_link, "find_relay", lambda cid, proc=None: psp_link.Relay(host0, 10100, True))
    monkeypatch.setattr(pt, "tcp_connector", lambda host=None, port=None, timeout=3.0: fake.connector)
    fake.card_rot = 10 ** 6   # every write lands wrong
    code, out, err = run(capsys, "sync", "--only", world["b"].id, "--link-card", "slimcard")
    assert code == 3, (out, err)
    assert puts and all(f & pt.PF_READBACK for f in puts)
    fake.card_rot = 0
    puts.clear()
    code, out, err = run(capsys, "sync", "--only", world["b"].id, "--link-card", "slimcard")
    assert code == 0, (out, err)
    assert puts and all(f & pt.PF_READBACK for f in puts)
    assert any("Beta" in p.name for p in (card / "PSP/GAME").rglob("*") if p.is_dir())


def test_usb_link_sync_has_no_readback(lib, card, world, settings, capsys, tmp_path, monkeypatch):
    from pspurp.core import psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    fake = FakePsp(card)
    host0 = tmp_path / "host0"
    _hello(host0, 1024)
    puts = []
    real_put = fake._put
    monkeypatch.setattr(fake, "_put", lambda flags, seq, pl: (puts.append(flags), real_put(flags, seq, pl))[1])
    code, out, err = run(capsys, "sync", "--only", world["b"].id, opener=_link_opener(fake, host0))
    assert code == 0, (out, err)
    assert puts and not any(f & pt.PF_READBACK for f in puts)


def test_help_and_version_answer_without_the_window(capsys):
    """`pspurp --help` / `--version` used to start the GUI (only sync/card/names were routed to the CLI)."""
    import subprocess
    import sys
    from pspurp.core.version import APP_VERSION
    assert "--help" in cli.HELP_FLAGS and "--version" in cli.HELP_FLAGS
    for flag, want in (("--help", "Run pspurp with no command to open the app"), ("--version", f"PSPURP {APP_VERSION}")):
        with pytest.raises(SystemExit) as e:
            cli.main([flag])
        assert e.value.code == 0 and want in capsys.readouterr().out
    root = Path(__file__).resolve().parent.parent
    p = subprocess.run([sys.executable, "-m", "pspurp", "--help"], cwd=root, capture_output=True, text=True,
                       timeout=60, env={**__import__("os").environ, "QT_QPA_PLATFORM": "offscreen"})
    assert p.returncode == 0 and "{sync,card,names}" in p.stdout


def test_usage_errors_exit_1_not_the_doesnt_fit_code(capsys):
    """argparse exits 2 on a typo, the code "doesn't fit" uses: a script couldn't tell them apart."""
    for argv in (["sync", "--onyl", "x"], ["frobnicate"], [], ["card", "--card"]):
        with pytest.raises(SystemExit) as e:
            cli.main(argv)
        assert e.value.code == cli.EXIT_ERR != cli.EXIT_NOFIT, argv
        assert "error:" in capsys.readouterr().err
    for argv in (["--help"], ["sync", "--help"]):
        with pytest.raises(SystemExit) as e:
            cli.main(argv)
        out = capsys.readouterr().out
        assert e.value.code == 0 and "exit codes:" in out and "2  doesn't fit" in out and "card:<path>" in out, argv


def test_card_line_leaves_an_unknown_free_space_out():
    assert cli.card_line(1, cli.Conn(None, "link", "PSPURP", "x")) == "1 game · PSPURP"     # not "free 0 bytes of 0 bytes"
    assert cli.card_line(3, cli.Conn(None, "usb-storage", "MS", "x", free=1024, total=2048)) == \
        "3 games · free 1.0 KB of 2.0 KB · MS"


def test_ctrl_c_stops_after_the_current_file_then_aborts(capsys):
    import signal
    from pspurp.core.jobs import CancelToken
    tok = CancelToken()
    before = signal.getsignal(signal.SIGINT)
    with cli.StopOnCtrlC(tok) as s:
        assert signal.getsignal(signal.SIGINT) == s.handler
        s.handler()
        assert tok.cancelled and "Stopping after the current file" in capsys.readouterr().err
        with pytest.raises(KeyboardInterrupt):
            s.handler()
    assert signal.getsignal(signal.SIGINT) == before


def test_ctrl_c_abort_is_a_message_not_a_traceback(lib, card, world, settings, capsys, monkeypatch):
    def boom(args, opener=None):
        raise KeyboardInterrupt
    monkeypatch.setattr(cli, "cmd_card", boom)
    code, out, err = run(capsys, "card", "--card", str(card))
    assert code == cli.EXIT_FAILED and "aborted" in err and "Traceback" not in err


# ---- a card that can't be read (tests/test_card_read_errors.py has the same for the app) -----------------------------
def _eio(monkeypatch, name):
    """Reading this file on the stick ends in an I/O error. Returns the switch to turn it off."""
    import errno
    bad, real = {name}, Path.read_bytes

    def read(self):
        if self.name in bad:
            raise OSError(errno.EIO, "I/O error", str(self))
        return real(self)
    monkeypatch.setattr(Path, "read_bytes", read)
    return bad.clear


def test_a_dry_run_on_a_card_whose_id_cannot_be_read(lib, card, world, settings, capsys, monkeypatch):
    """It would be compared with nothing (a throwaway card copy) and show every game as new."""
    (card / "PSP/PSPURP").mkdir(parents=True, exist_ok=True)
    (card / "PSP/PSPURP/card-id.txt").write_text("0123456789abcdef\n")
    heal = _eio(monkeypatch, "card-id.txt")
    code, out, err = run(capsys, "sync", "--card", str(card), "-n")
    assert code == cli.EXIT_ERR and "Copy whole game" not in out and err.strip()
    assert not [d.name for d in (lib.root / "psp-shadow").glob("dry-*")]
    heal()
    assert jrun(capsys, "sync", "--card", str(card), "-n")[1]["card"]["card_id"] == "0123456789abcdef"
    (card / "PSP/PSPURP/card-id.txt").unlink()                 # really none: the throwaway one
    assert jrun(capsys, "sync", "--card", str(card), "-n")[1]["card"]["card_id"].startswith("dry-")


def test_no_verify_reads_a_card_copy_of_an_older_build_once(lib, card, world, settings, capsys, monkeypatch):
    from pspurp.core import shadow
    assert run(capsys, "sync", "--card", str(card))[0] == 0
    checks, real = [], shadow.ShadowCard.check
    monkeypatch.setattr(shadow.ShadowCard, "check", lambda self, *a, **k: checks.append(1) or real(self, *a, **k))
    assert run(capsys, "sync", "--card", str(card), "-n", "--no-verify")[0] == 0 and checks == []
    for f in (lib.root / "psp-shadow").glob("*/shadow.json"):  # as 0de5a90 left it
        d = json.loads(f.read_text())
        assert d.pop(shadow.CHECKED_FIX)
        f.write_text(json.dumps(d))
    assert run(capsys, "sync", "--card", str(card), "-n", "--no-verify")[0] == 0 and checks == [1]
    assert run(capsys, "sync", "--card", str(card), "-n", "--no-verify")[0] == 0 and checks == [1]


def test_no_verify_tries_an_unread_file_again(lib, card, world, settings, capsys):
    from pspurp.core import sync_core
    assert run(capsys, "sync", "--card", str(card))[0] == 0
    cid = (card / "PSP/PSPURP/card-id.txt").read_text().strip()
    sh = sync_core.shadow_for(lib, cid)
    rel = next(r for r in sh.entries if r.endswith("AlphaGame/Save01.lsd"))
    sh._set_unread(add={rel: "I/O error"})
    sh.save()
    assert run(capsys, "sync", "--card", str(card), "-n", "--no-verify")[0] == 0
    assert not sync_core.shadow_for(lib, cid).unread


def test_saves_of_another_psp_are_told_not_copied(lib, card, world, settings, capsys):
    assert run(capsys, "sync", "--card", str(card))[0] == 0
    other = lib.saves_dir(world["a"].id) / "20990101-120000-card-anotherpsp"
    other.mkdir(parents=True)
    (other / "Save01.lsd").write_bytes(b"elsewhere")
    code, out, _ = run(capsys, "sync", "--card", str(card))
    assert code == 0 and "Newer saves on this PC, not copied over this PSP's own: “Alpha Game”" in out
    assert (world["ad"] / "Save01.lsd").read_bytes() == b"alpha-new"
    assert next(i for i in jrun(capsys, "sync", "--card", str(card), "-n")[1]["items"] if i["key"] == world["a"].id)["saves_ask"]
