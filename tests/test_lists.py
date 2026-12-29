"""Game lists model: CRUD, likes, persistence, migration safety (pspurp/core/lists.py)."""
import json
from types import SimpleNamespace

import pytest

from pspurp.core.lists import (LIKED_ID, VERSION, GameList, GameLists, GameRef, ListError, norm_url)


def ref(n: int, **kw) -> GameRef:
    return GameRef(itch_game_id=n, itch_url=f"https://dev{n}.itch.io/game-{n}", title=f"Game {n}", **kw)


@pytest.fixture
def lists(tmp_path):
    return GameLists(tmp_path / "lists.json")


def test_liked_list_is_built_in_first_and_kept(lists, tmp_path):
    assert [gl.id for gl in lists.lists] == [LIKED_ID]
    assert lists.liked.is_liked and lists.liked.name == "Liked"
    with pytest.raises(ListError):
        lists.delete(LIKED_ID)
    with pytest.raises(ListError):
        lists.rename(LIKED_ID, "Faves")
    a = lists.create("Horror")
    lists.reorder_lists([a.id, LIKED_ID])
    assert lists.lists[0].id == LIKED_ID
    lists.move_list(a.id, 0)
    assert lists.lists[0].id == LIKED_ID


def test_create_rename_describe_delete(lists):
    a = lists.create("  Short   games ")
    assert a.name == "Short games" and len(a.id) == 32 and a.created and a.updated
    lists.rename(a.id, "Short ones")
    lists.set_description(a.id, "Under an hour.\n")
    b = lists.create("Second")
    assert [gl.name for gl in lists.lists] == ["Liked", "Short ones", "Second"]
    assert lists.get(a.id).description == "Under an hour."
    with pytest.raises(ListError):
        lists.create("   ")
    with pytest.raises(ListError):
        lists.rename(a.id, "")
    lists.move_list(b.id, 1)
    assert [gl.id for gl in lists.lists] == [LIKED_ID, b.id, a.id]
    lists.delete(a.id)
    assert a.id not in lists
    with pytest.raises(ListError):
        lists.get(a.id)


def test_add_remove_reorder_games(lists):
    gl = lists.create("Mine")
    assert lists.add_game(gl.id, ref(1))
    assert lists.add_game(gl.id, ref(2))
    assert lists.add_game(gl.id, ref(3), index=0)
    # the same game again (other spelling of the URL): not added twice, blanks filled in
    assert not lists.add_game(gl.id, GameRef(itch_url="HTTPS://Dev1.itch.io/game-1/?x=1", cover_url="c.png"))
    g = lists.get(gl.id)
    assert [x.itch_game_id for x in g.games] == [3, 1, 2]
    assert g.games[1].cover_url == "c.png" and g.games[1].added
    lists.move_game(gl.id, g.games[0].key, 2)
    assert [x.itch_game_id for x in lists.get(gl.id).games] == [1, 2, 3]
    lists.reorder_games(gl.id, [ref(2).key, ref(3).key])
    assert [x.itch_game_id for x in lists.get(gl.id).games] == [2, 3, 1]
    assert lists.remove_game(gl.id, ref(3))
    assert lists.remove_game(gl.id, ref(1).key)
    assert not lists.remove_game(gl.id, ref(9))
    assert [x.itch_game_id for x in lists.get(gl.id).games] == [2]
    assert [x.id for x in lists.lists_with(ref(2))] == [gl.id]


def test_like_toggle(lists):
    assert not lists.is_liked(ref(1))
    assert lists.toggle_like(ref(1)) is True
    assert lists.toggle_like(ref(2)) is True
    assert [g.itch_game_id for g in lists.liked.games] == [2, 1]   # newest like first
    assert lists.is_liked(GameRef(itch_url="dev1.itch.io/game-1"))
    assert lists.toggle_like(ref(1)) is False
    assert not lists.is_liked(ref(1))
    assert GameLists(lists.file).is_liked(ref(2))


def test_library_only_games_and_linking(lists):
    rec = SimpleNamespace(id="abc", title="Hand Added", itch_url="", itch_game_id=0)
    r = GameRef.from_record(rec)
    assert r.key == "lib:abc" and not r.publishable
    lists.toggle_like(r)
    # the game is later linked to its itch.io page: the list entry picks that up
    rec.itch_url, rec.itch_game_id = "https://dev.itch.io/hand", 77
    assert lists.link_records([rec])
    g = lists.liked.games[0]
    assert g.itch_url == "https://dev.itch.io/hand" and g.itch_game_id == 77 and g.library_id == "abc"
    # a Discover game liked first, downloaded later: linked to its record
    lists.toggle_like(ref(5))
    new = SimpleNamespace(id="r5", title="Game 5", itch_url="https://dev5.itch.io/game-5", itch_game_id=5)
    lists.link_records([rec, new])
    assert lists.liked.games[0].library_id == "r5"
    # removed from the library: kept in the list by its itch page, no longer linked
    lists.link_records([rec])
    assert lists.liked.games[0].library_id == "" and lists.is_liked(ref(5))


def test_persistence_round_trip_and_atomic_write(lists, tmp_path):
    gl = lists.create("Kept", "notes")
    lists.add_game(gl.id, ref(1, cover_url="https://img/1.png"))
    lists.toggle_like(ref(2))
    data = json.loads((tmp_path / "lists.json").read_text())
    assert data["version"] == VERSION
    assert [d["id"] for d in data["lists"]] == [LIKED_ID, gl.id]
    assert set(data["lists"][1]) >= {"id", "name", "description", "created", "updated", "games"}
    assert set(data["lists"][1]["games"][0]) >= {"itch_game_id", "itch_url", "title", "added"}
    assert not list(tmp_path.glob("*.tmp"))
    again = GameLists(tmp_path / "lists.json")
    assert [(g.name, g.description) for g in again.lists] == [("Liked", ""), ("Kept", "notes")]
    assert again.get(gl.id).games[0].cover_url == "https://img/1.png"
    assert again.get(gl.id).created == gl.created


def test_damaged_file_is_put_aside(tmp_path):
    f = tmp_path / "lists.json"
    f.write_text("{not json")
    gl = GameLists(f)
    assert [x.id for x in gl.lists] == [LIKED_ID]
    assert "put aside" in gl.notice
    assert len(list(tmp_path.glob("lists.json.damaged-*"))) == 1
    gl.toggle_like(ref(1))
    assert GameLists(f).is_liked(ref(1))


def test_newer_version_is_backed_up_and_unknown_fields_kept(tmp_path):
    f = tmp_path / "lists.json"
    f.write_text(json.dumps({"version": VERSION + 1, "owner": "someone", "lists": [
        {"id": "x1", "name": "Future", "published": {"remote_id": "R9"}, "games": [
            {"itch_url": "https://a.itch.io/b", "title": "B", "rating": 5}, {"bad": True}, "junk"]},
        {"id": LIKED_ID, "name": "Hearts", "builtin": LIKED_ID, "games": []},
        {"name": "no id"}]}))
    gl = GameLists(f)
    assert [x.id for x in gl.lists] == [LIKED_ID, "x1"] and gl.liked.name == "Liked"
    assert gl.notice
    gl.rename("x1", "Future games")
    bak = tmp_path / f"lists.json.v{VERSION + 1}.bak"
    assert bak.is_file() and json.loads(bak.read_text())["owner"] == "someone"
    data = json.loads(f.read_text())
    assert data["version"] == VERSION + 1 and data["owner"] == "someone"
    fut = next(d for d in data["lists"] if d["id"] == "x1")
    assert fut["published"] == {"remote_id": "R9"} and fut["games"][0]["rating"] == 5
    assert fut["name"] == "Future games" and len(fut["games"]) == 1


def test_version_0_bare_array_and_missing_liked(tmp_path):
    f = tmp_path / "lists.json"
    f.write_text(json.dumps([{"id": "old", "name": "Old list", "games": [{"itch_url": "https://a.itch.io/b"},
                                                                          {"itch_url": "https://a.itch.io/b/"}]}]))
    gl = GameLists(f)
    assert [x.id for x in gl.lists] == [LIKED_ID, "old"]
    assert len(gl.get("old").games) == 1   # duplicates dropped
    gl.toggle_like(ref(1))
    assert json.loads(f.read_text())["version"] == VERSION


def test_norm_url():
    assert norm_url("http://Dev.Itch.io/Game/?a=1#x") == "https://dev.itch.io/Game"
    assert norm_url("") == "" and norm_url("  ") == ""


def test_game_list_from_dict_rejects_garbage():
    with pytest.raises(ValueError):
        GameList.from_dict({"name": "x"})
    with pytest.raises(ValueError):
        GameRef.from_dict("x")


def test_list_refs_follow_the_library_record_and_count_as_shareable(tmp_path):
    from pspurp.core import community
    lists = GameLists(tmp_path / "lists.json")
    gl = lists.create("Mine")
    rec = SimpleNamespace(id="ss", title="Spectral Slash", itch_url="", itch_game_id=0)
    lists.add_game(gl.id, GameRef.from_record(rec))
    assert community.publishable_games(gl) == []
    # linked later (auto match / "Link to itch.io page…"), and the same game was also added from Discover
    rec.itch_url, rec.itch_game_id = "https://abhimonk.itch.io/spectral-slash", 2153659
    lists.add_game(gl.id, GameRef(itch_game_id=2153659, itch_url=rec.itch_url, title="spectral slash"))
    assert lists.link_records([rec])
    assert [g.key for g in gl.games] == ["url:https://abhimonk.itch.io/spectral-slash"]
    assert gl.games[0].library_id == "ss"
    assert [g["itch_url"] for g in community.publishable_games(gl)] == [rec.itch_url]
    # relinked to another page: the library wins; saved, so a fresh load shares it too
    rec.itch_url, rec.itch_game_id = "https://abhimonk.itch.io/spectral-slash-2", 9
    assert lists.link_records([rec])
    again = GameLists(tmp_path / "lists.json").get(gl.id)
    assert again.games[0].itch_url == rec.itch_url and again.games[0].itch_game_id == 9


def test_lists_with_follows_every_change_like_a_plain_search(lists, tmp_path):
    a, b = lists.create("Horror"), lists.create("Short")
    lists.add_game(a.id, ref(1))
    lists.add_game(b.id, ref(1))
    lists.set_liked(ref(1), True)
    names = lambda r: [gl.name for gl in lists.own_with(r)]   # noqa: E731
    assert names(ref(1)) == ["Horror", "Short"] and names(ref(2)) == []
    assert names(GameRef(itch_game_id=1)) == ["Horror", "Short"]          # by its id alone
    # two different pages are two games, whatever else they share (same_game)
    assert names(GameRef(itch_url="https://other.itch.io/x", itch_game_id=1)) == []
    lists.rename(a.id, "Scary")
    assert names(ref(1)) == ["Scary", "Short"]
    lists.move_list(b.id, 1)
    assert names(ref(1)) == ["Short", "Scary"]
    lists.remove_game(b.id, ref(1))
    assert names(ref(1)) == ["Scary"]
    lists.link_records([SimpleNamespace(id="g1", title="Game 1", itch_url=ref(1).itch_url, itch_game_id=1)])
    assert names(GameRef(library_id="g1")) == ["Scary"]                   # found by its library record now
    lists.delete(a.id)
    assert names(ref(1)) == [] and lists.is_liked(ref(1))
    lists.set_liked(ref(1), False)
    assert not lists.is_liked(ref(1))
    late = lists.create("Late")
    GameLists(lists.file).add_game(late.id, ref(3))
    lists.load()                                                          # the file was changed elsewhere
    assert names(ref(3)) == ["Late"]


def test_a_change_the_disk_refuses_still_shows(lists, monkeypatch):
    a = lists.create("Horror")
    assert lists.own_with(ref(1)) == []
    monkeypatch.setattr("pspurp.core.lists.atomic_write_json", lambda *_a: (_ for _ in ()).throw(OSError("full")))
    with pytest.raises(OSError):
        lists.add_game(a.id, ref(1))
    assert lists.own_with(ref(1)) == [a]
