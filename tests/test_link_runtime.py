"""pspurp-link on the stick: installed with the launcher, kept up to date, link.ini kept, the folder never swapped."""
from pathlib import Path

from pspurp.core import cardfs, link_runtime, self_files, sync_core, twoway
from pspurp.core.settings import Layout
from pspurp.core.twoway import Selection

from test_twoway import world  # noqa: F401 - fixture

LA, PG = Layout.PSPURP, Layout.PER_GAME
LINK = Path("PSP/GAME/PSPURPLINK")


def test_installed_with_the_launcher_and_kept_up_to_date(lib, card, world, monkeypatch, tmp_path):
    plan = twoway.plan_two_way(lib, card, LA)
    assert "pspurp-link" in plan.runtime_label
    res = twoway.run_two_way(plan, Selection.proposed(plan), lib=lib)
    assert not res.failed and any("pspurp-link" in d for d in res.done)
    d = card / LINK
    src = link_runtime.bundled()
    for name in ("EBOOT.PBP", "pspurp_link.prx", "pspurp_wnet.prx", "link.ini"):
        assert (d / name).read_bytes() == src[name].read_bytes()
    assert link_runtime.read_manifest(card)["files"].keys() == {"EBOOT.PBP", "pspurp_link.prx", "pspurp_wnet.prx"}
    assert not link_runtime.plan(card).needed
    assert "pspurp-link" not in twoway.plan_two_way(lib, card, LA).runtime_label
    # the owner's flags stay; a new bundled PRX replaces only the PRX
    (d / "link.ini").write_text("usb=1\nuser_tty=1\n")
    new = tmp_path / "pspurp_link.prx"
    new.write_bytes(b"new link build")
    monkeypatch.setattr(link_runtime, "bundled", lambda: {**src, "pspurp_link.prx": new})
    lp = link_runtime.plan(card)
    assert set(lp.files) == {"pspurp_link.prx"} and lp.label.startswith("Update")
    link_runtime.install(lp)
    assert (d / "pspurp_link.prx").read_bytes() == b"new link build"
    assert (d / "link.ini").read_text() == "usb=1\nuser_tty=1\n"


def test_per_game_stick_without_the_launcher_gets_no_link(lib, card, world):
    plan = twoway.plan_two_way(lib, card, PG)
    assert "pspurp-link" not in plan.runtime_label
    twoway.run_two_way(plan, Selection.proposed(plan), lib=lib)
    assert not (card / LINK).exists()


def test_link_folder_is_never_swapped_and_goes_last(lib, card, world, monkeypatch, tmp_path):
    """Over the link: an update of the loaded link's files happens in place, after every other file (a sync cut
    off half-way keeps the old link) and before the launcher's own files."""
    plan = twoway.plan_two_way(lib, card, LA)
    twoway.run_two_way(plan, Selection.proposed(plan), lib=lib)
    (card / LINK / "link.ini").unlink()                 # every file of the folder gets rewritten
    new = tmp_path / "pspurp_link.prx"
    new.write_bytes(b"newer link")
    src = link_runtime.bundled()
    monkeypatch.setattr(link_runtime, "bundled", lambda: {**src, "pspurp_link.prx": new})
    fs = cardfs.MountedCardFS(card)
    calls = []
    real_install, real_push = fs.install_folder, fs.push_batch
    fs.install_folder = lambda dest, items, **kw: (calls.append(("install", dest)), real_install(dest, items, **kw))[1]
    fs.push_batch = lambda items, *a, **kw: (calls.append(("push", [i.rel for i in items])), real_push(items, *a, **kw))[1]
    sh = sync_core.shadow_for(lib, "l")
    sh.verify(fs)
    p = sync_core.plan(lib, sh, LA, free=1 << 30, total=2 << 30)
    out = sync_core.run(lib, sh, fs, p, Selection.proposed(p))
    assert not out.failed, out.replay.failed
    assert not any(c[0] == "install" and "PSPURPLINK" in c[1] for c in calls)        # no swap of the folder
    assert (card / LINK / "pspurp_link.prx").read_bytes() == b"newer link" and (card / LINK / "link.ini").is_file()
    data = next(c[1] for c in calls if c[0] == "push" and any(r.endswith("pspurp_link.prx") for r in c[1]))
    ranks = [self_files.rank(r) for r in data]
    assert ranks == sorted(ranks) and ranks.count(self_files.RANK_LINK) >= 2 and ranks[0] == 0  # the link's files last


def test_new_users_first_usb_drive_sync_sets_up_the_user_mode_link(lib, card, world):
    """A brand-new user (empty stick, default settings, no dev.txt) syncs once in USB drive mode: the stick then has
    everything the launcher needs to load pspurp-link in user mode when the cable is in."""
    from pspurp.core.settings import Settings
    from test_sync_core import shadow_sync
    s = Settings()
    assert s.layout == LA
    _sh, out = shadow_sync(lib, card, s.layout, None, home_menu=s.home_menu)
    assert not out.failed, out.replay.failed
    d = card / LINK
    src = link_runtime.bundled()
    for name in ("EBOOT.PBP", "pspurp_link.prx", "link.ini"):      # where the launcher loads it (DEVLINK_OURS_DIR)
        assert (d / name).read_bytes() == src[name].read_bytes()
    ini = dict(line.split("=", 1) for line in (d / "link.ini").read_text().splitlines() if "=" in line
               and not line.startswith("#"))
    assert ini["usb"] == "1" and ini["powercb"] == "1" and ini["xfer"] == "1"
    assert (card / "PSP/GAME/PSPURP/EBOOT.PBP").is_file()          # the launcher that loads it
    # nothing turns the link off: no launcher state (link_auto defaults to on), no developer mode
    assert not (card / "PSP/GAME/PSPURP/state.txt").exists() and not (card / "PSP/GAME/PSPURP/dev.txt").exists()
    assert not link_runtime.plan(card).needed


def test_link_update_over_the_link_never_frees_the_old_link_first(lib, card, world, monkeypatch, tmp_path):
    """The Slim's 02:33 WiFi sync (2026-12-12): the old pspurp_link.prx was deleted at the start of the stream (as a
    "replaced file in a folder under a provisional manifest") and the battery died before the new one came, so the
    PSP had no link. Now the old file stays until the new one is complete: no delete of it, the new one written
    after every game file, through .part, read back by the PSP before the rename."""
    from pspurp.core import psplink_transfer as pt
    from pspurp.core.psplink_fake import FakePsp
    plan = twoway.plan_two_way(lib, card, LA)
    assert not twoway.run_two_way(plan, Selection.proposed(plan), lib=lib).failed
    new = tmp_path / "pspurp_link.prx"
    new.write_bytes(b"newer link build " * 64)
    src = link_runtime.bundled()
    monkeypatch.setattr(link_runtime, "bundled", lambda: {**src, "pspurp_link.prx": new})
    fake = FakePsp(card)
    assert fake.version >= pt.IFOK_VERSION                  # the one-stream path (shadow._replay_stream)
    flags_of: dict = {}
    real_put = FakePsp._put

    def put(self, flags, seq, pl):
        flags_of[pl[24:].decode()] = flags
        return real_put(self, flags, seq, pl)
    monkeypatch.setattr(FakePsp, "_put", put)
    with pt.PspTransfer.connect(fake.connector) as t:
        fs = cardfs.link_cardfs(t)
        sh = sync_core.shadow_for(lib, "slim")
        sh.verify(fs)
        p = sync_core.plan(lib, sh, LA, free=1 << 30, total=2 << 30)
        out = sync_core.run(lib, sh, fs, p, Selection.proposed(p))
    assert not out.failed, (out.failed, out.replay.failed)
    prx = "ms0:/PSP/GAME/PSPURPLINK/pspurp_link.prx"
    assert (card / LINK / "pspurp_link.prx").read_bytes() == new.read_bytes()
    assert not any(ty == pt.T_DELETE and "PSPURPLINK" in d for ty, d in fake.log)       # never freed first
    puts = [d for ty, d in fake.log if ty == pt.T_PUT]
    assert prx in puts
    f = flags_of[prx]
    assert f & pt.PF_READBACK and not f & pt.PF_DIRECT                  # .part, read back, then the rename
    later = puts[puts.index(prx) + 1:]
    assert all(self_files.is_self(d) or d.lower().endswith("/pspurp.json") or d.lower().endswith("index.json")
               or d.lower().endswith("last_sync.json") for d in later), later    # only our files / manifests after it
