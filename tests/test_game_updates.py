"""Game updates from itch.io (core/game_updates.py): which file is newer, the cheap pre-filter, the light check
through the uploads API (bought games with their download key), and the update that keeps the player's things."""
import time
from types import SimpleNamespace

import pytest

from pspurp.core import Library, game_updates as gu, itch, saves
from pspurp.core.library import now_iso

from test_itch import FakeHttp, FakeStream, _game_zip

API = itch.API_BASE
URL = "https://dev.itch.io/pocket-quest"


def up(i, name, created="2026-01-01T00:00:00Z", updated="", size=100, build=0, **kw):
    return itch.Upload(i, name, size=size, created_at=created, updated_at=updated, build_id=build,
                       platforms=["windows"], **kw)


ORIGIN = {"upload_id": 2, "filename": "PocketQuest-v1.0-win.zip", "version": "2026-01-01T00:00:00Z",
          "upload_size": 100}


# ---- which file ----------------------------------------------------------------------------------
def test_pick_update_same_upload_new_date_or_build():
    assert gu.pick_update([up(2, "PocketQuest-v1.0-win.zip")], ORIGIN) is None
    u, how = gu.pick_update([up(2, "PocketQuest-v1.0-win.zip", updated="2026-03-01T00:00:00Z", size=120)], ORIGIN)
    assert u.id == 2 and how == "same"
    o = dict(ORIGIN, build_id=7)
    assert gu.pick_update([up(2, "PocketQuest-v1.0-win.zip", build=7)], o) is None
    assert gu.pick_update([up(2, "PocketQuest-v1.0-win.zip", build=9)], o)[1] == "same"


def test_pick_update_new_file_of_the_same_family_and_not_others():
    ups = [up(2, "PocketQuest-v1.0-win.zip"),
           up(3, "PocketQuest-v1.1-win.zip", created="2026-02-01T00:00:00Z"),
           up(4, "PocketQuest-v1.2-mac.zip", created="2026-03-01T00:00:00Z"),          # another platform family
           up(5, "Soundtrack.zip", created="2026-04-01T00:00:00Z", type="soundtrack")]
    u, how = gu.pick_update(ups, ORIGIN)
    assert u.id == 3 and how == "new_file"
    # old file gone: the family member wins, else the file PSPURP would pick for the system
    u, how = gu.pick_update(ups[1:], ORIGIN)
    assert u.id == 3 and how == "new_file"
    u, how = gu.pick_update([up(9, "Something.zip")], ORIGIN)
    assert u.id == 9 and how == "replaced"
    assert gu.pick_update([], ORIGIN) is None


def test_describe_names_files_dates_and_sizes():
    info = gu.update_info(up(3, "PocketQuest-v1.1-win.zip", created="2026-02-01T12:00:00Z", size=5 * 1048576),
                          "new_file", ORIGIN)
    text = gu.describe(info)
    assert "PocketQuest-v1.1-win.zip" in text and "Feb 2026" in text and "5.0 MB" in text
    assert "You have “PocketQuest-v1.0-win.zip”" in text and "Jan 2026" in text


# ---- pre-filter ----------------------------------------------------------------------------------
def _rec(lib, gid, **origin):
    from pspurp.core.library import GameRecord
    r = GameRecord(id=gid, title=gid, folder=gid.upper(), launcher_folder=gid, itch_url=f"https://dev.itch.io/{gid}",
                   origin=dict(ORIGIN, **origin))
    lib.game_dir(gid).mkdir(parents=True)
    lib.add_record(r)
    return r


def test_candidates_use_index_dates_then_weekly(tmp_path):
    lib = Library(tmp_path / "lib")
    a, b, c = _rec(lib, "aaa"), _rec(lib, "bbb"), _rec(lib, "ccc")
    hand = _rec(lib, "hand")
    hand.origin = {}                         # not an itch download: never a candidate
    have = gu.parse_time(ORIGIN["version"])
    now = have + 10 * 86400
    index = SimpleNamespace(rows={"dev/aaa": SimpleNamespace(updated=int(have + 86400)),     # page updated since
                                  "dev/bbb": SimpleNamespace(updated=int(have - 86400))})    # nothing new
    a.itch_update = b.itch_update = {"checked": ""}
    assert {r.id for r in gu.candidates(lib, index, now)} == {"aaa", "ccc"}     # ccc: not indexed, never checked
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600))
    for r in (a, b, c):
        r.itch_update = {"checked": stamp}
    assert gu.candidates(lib, index, now) == []                                 # checked after the page update
    assert {r.id for r in gu.candidates(lib, index, now + 8 * 86400)} == {"ccc"}  # weekly for unindexed games
    assert {r.id for r in gu.candidates(lib, index, now, force=True)} == {"aaa", "bbb", "ccc"}
    a.itch_update = {"checked": stamp, "available": {"upload_id": 3}}
    assert gu.candidates(lib, index, now + 8 * 86400)[0].id == "ccc"


# ---- check + update (fake itch) ------------------------------------------------------------------
def _world(tmp_path, uploads, data, paid=False):
    http = FakeHttp({
        ("GET", URL + "/data.json"): (200, {"id": 100}),
        ("GET", API + "/uploads/2/download"): (200, {"url": "https://cdn.example/v1.zip"}),
        ("GET", API + "/uploads/3/download"): (200, {"url": "https://cdn.example/v2.zip"}),
    })
    keyed = {"uploads": uploads}

    def list_uploads(url, params, data_):
        if paid and not (params or {}).get("download_key_id"):
            return 200, {"uploads": []}
        return 200, keyed
    http.routes[("GET", API + "/games/100/uploads")] = list_uploads
    http.routes[("GET", API + "/profile/owned-keys")] = (200, {"owned_keys": [
        {"id": 555, "game": {"id": 100, "url": URL, "title": "Pocket Quest", "min_price": 300}}]})
    http.routes[("POST", API + "/games/100/download-sessions")] = (200, {"uuid": "u"})
    http.streams["https://cdn.example/v1.zip"] = lambda: FakeStream(data[0])
    http.streams["https://cdn.example/v2.zip"] = lambda: FakeStream(data[1])
    return http, keyed


def test_check_and_update_keeps_the_players_things(tmp_path, home):
    v1, v2 = _game_zip(tmp_path / "a"), _game_zip(tmp_path / "b", title="Pocket Quest II")
    ups = [{"id": 2, "filename": "PocketQuest-v1.0-win.zip", "size": len(v1), "p_windows": True,
            "created_at": "2026-01-01T00:00:00Z"}]
    http, keyed = _world(tmp_path, ups, (v1, v2))
    c = itch.ItchClient("T", http)
    lib = Library(tmp_path / "lib")
    g = itch.ItchGame(URL, "Pocket Quest", price_text="$0.00")
    plan = itch.prepare_download(c, g)
    rec = itch.download_and_import(c, g, plan.uploads[0], lib)
    gid = rec.id
    # the player's things
    lib.set_title(gid, "My Pocket Quest")
    lib.set_notes(gid, "found the secret door")
    rec.controls = {"preset": "custom", "overrides": {"cross": "jump"}}
    rec.psp_sync = False
    icon_before = lib.icon0_path(gid).read_bytes()
    bk = lib.saves_dir(gid) / "20260101-120000"
    bk.mkdir(parents=True)
    (bk / "Save01.lsd").write_bytes(b"progress")
    lang = lib.game_dir(gid) / "Language" / "Espanol"
    lang.mkdir(parents=True)
    (lang / "meta.ini").write_text("[Language]\nName=Español\n")
    lib.save()
    # nothing new yet
    res = gu.check_games(c, lib, [lib.get(gid)])
    assert res.checked == 1 and not res.found and lib.get(gid).itch_update["checked"]
    # the developer uploads v1.1
    keyed["uploads"] = ups + [{"id": 3, "filename": "PocketQuest-v1.1-win.zip", "size": len(v2), "p_windows": True,
                               "created_at": "2026-02-01T00:00:00Z"}]
    res = gu.check_games(c, lib, [lib.get(gid)])
    info = res.found[gid]
    assert info["upload_id"] == 3 and info["was_filename"] == "PocketQuest-v1.0-win.zip"
    assert gu.available(lib.get(gid)) and [r.id for r in gu.pending_updates(lib)] == [gid]
    old_hash = lib.get(gid).content_hash
    note = gu.apply_update(c, lib, gid)
    assert "updated" in note
    r = lib.get(gid)
    assert r.title == "My Pocket Quest" and r.notes.startswith("found the secret door")
    assert r.controls["overrides"] == {"cross": "jump"} and r.psp_sync is False
    assert lib.icon0_path(gid).read_bytes() == icon_before
    assert saves.list_backups(lib, gid)[0].files == ["Save01.lsd"]
    assert (lib.game_dir(gid) / "Language" / "Espanol" / "meta.ini").is_file()     # translation carried over
    assert r.origin["upload_id"] == 3 and r.origin["filename"] == "PocketQuest-v1.1-win.zip"
    assert r.content_hash != old_hash and gu.available(r) is None and r.itch_update["done"]["to"].endswith("v1.1-win.zip")
    assert len(lib.games()) == 1 and not list(lib.tmp_dir.iterdir())
    # checked again: up to date
    assert not gu.check_games(c, lib, [r]).found


def test_bought_game_is_checked_and_updated_with_the_download_key(tmp_path, home):
    v1, v2 = _game_zip(tmp_path / "a"), _game_zip(tmp_path / "b", title="Pocket Quest II")
    ups = [{"id": 2, "filename": "PocketQuest-v1.0-win.zip", "size": len(v1), "p_windows": True,
            "created_at": "2026-01-01T00:00:00Z"}]
    http, keyed = _world(tmp_path, ups, (v1, v2), paid=True)
    c = itch.ItchClient("T", http)
    lib = Library(tmp_path / "lib")
    g = itch.ItchGame(URL, "Pocket Quest", price_text="$3.00", game_id=100, download_key_id=555, owned=True)
    rec = itch.download_and_import(c, g, itch.parse_upload(ups[0]), lib)
    assert rec.origin["download_key_id"] == 555
    rec.origin.pop("download_key_id")            # a game downloaded before keys were remembered
    keyed["uploads"] = ups + [{"id": 3, "filename": "PocketQuest-v1.1-win.zip", "size": len(v2), "p_windows": True,
                               "created_at": "2026-02-01T00:00:00Z"}]
    res = gu.check_games(c, lib, [rec])
    assert rec.id in res.found and lib.get(rec.id).origin["download_key_id"] == 555
    gu.apply_update(c, lib, rec.id)
    assert lib.get(rec.id).origin["upload_id"] == 3
    keyed_calls = [p for m, u, p, _ in http.calls if u.endswith("/uploads/3/download")]
    assert keyed_calls and all((p or {}).get("download_key_id") == 555 for p in keyed_calls)


def test_signed_out_stops_the_check(tmp_path):
    lib = Library(tmp_path / "lib")
    r = _rec(lib, "aaa")
    r.itch_game_id = 100
    http = FakeHttp({("GET", API + "/games/100/uploads"): (401, b"no")})
    res = gu.check_games(itch.ItchClient("T", http), lib, [r])
    assert res.signed_out and not res.found and not r.itch_update.get("checked")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("PSPURP_HOME", str(tmp_path / "home"))
    return tmp_path / "home"
