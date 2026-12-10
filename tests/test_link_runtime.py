"""pspurp-link on the stick: installed with the launcher, kept up to date, link.ini kept, the folder never swapped."""
from pathlib import Path

from pspurp.core import cardfs, link_runtime, sync_core, twoway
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


def test_link_folder_is_never_swapped_and_goes_first(lib, card, world, monkeypatch, tmp_path):
    """Over the link: an update of the loaded link's files happens in place, before the launcher's files."""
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
    first_other = next(i for i, r in enumerate(data) if "PSPURPLINK" not in r)
    assert all("PSPURPLINK" in r for r in data[:first_other]) and first_other >= 2      # the link's files first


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
