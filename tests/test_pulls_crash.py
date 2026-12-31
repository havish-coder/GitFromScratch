"""M6: a merge that is cut off at any step, and `settle` (m6.md section 6).

The rule: files decide. After a stop at any point and a new start, the row says "merged" if
and only if main has the merge.
"""

import contextlib

import psycopg
import pytest

from forge import db, issues_db, pulls, pulls_db
from pull_helpers import plain, refused, team  # noqa: F401

pytest_plugins = ["forge_fixtures"]


class Stop(BaseException):
    """The process dies here: nothing may catch it."""


@pytest.fixture
def head(team):
    oid = team.branch("story-a", {"f": plain(l2=b"work"), "g": b"g\n"})
    team.open()
    return oid


def row(team, number=1):
    with team.pool.connection() as conn:
        return pulls_db.find_pull(conn, team.shop.id, number)


def restart(team):
    team.server.storage.clean_up()
    pulls.settle_all(team.pool, team.server.storage)


def stop_at(monkeypatch, team, step):
    """Die just before or just after one step of the merge."""
    from tgit import refs

    def dying(real, after):
        def call(*args, **kwargs):
            if after:
                real(*args, **kwargs)
            raise Stop
        return call

    place, _, when = step.partition(" ")
    if place == "commit":
        monkeypatch.setattr(pulls, "merge_commit", dying(pulls.merge_commit, when == "after"))
    elif place in ("plan_merge", "finish_merge", "close_fixed"):
        module = issues_db if place == "close_fixed" else pulls_db
        # "after" is before its transaction ends
        monkeypatch.setattr(module, place, dying(getattr(module, place), when == "after"))
    else:
        real = refs._line  # what is written into the branch file
        if when == "before":
            monkeypatch.setattr(refs, "_line", dying(real, False))
        else:
            hold = team.server.storage.hold

            @contextlib.contextmanager
            def held(*args):
                with hold(*args) as found:
                    yield {name: (tip, dying(move, True)) for name, (tip, move) in found.items()}

            monkeypatch.setattr(team.server.storage, "hold", held)


@pytest.mark.parametrize("step, merged", [
    ("commit before", False), ("commit after", False), ("plan_merge before", False),
    ("plan_merge after", False), ("move before", False), ("move after", True),
    ("finish_merge before", True), ("finish_merge after", True),
])
def test_a_stop_and_a_new_start(team, head, pushes, step, merged):
    before = len(pushes())
    with pytest.MonkeyPatch.context() as patch:
        stop_at(patch, team, step)
        with pytest.raises(Stop):
            pulls.merge_pull(*team.at("dan"), number=1, head=head)
    main = team.shop.branches()["main"]
    assert (main != team.main) == merged
    assert team.show()["state"] == ("merged" if merged else "open")  # already, without repair
    restart(team)
    found = row(team)
    if merged:
        assert (found.state, found.made, found.ended_by.name) == ("merged", main, "dan")
        assert pushes()[before:] == [("dan", "main", team.main, main, False)]
    else:
        assert (found.state, found.made, found.ended_by) == ("open", None, None)
        assert len(pushes()) == before
        assert team.merge(head).status == 200
    restart(team)
    assert len(pushes()) == before + 1  # a second start adds nothing


def lost_finish(team, head, number=1):
    """A merge whose last transaction failed: main has it, the row only has the plan."""
    with pytest.MonkeyPatch.context() as patch:
        def fail(*args):
            raise psycopg.OperationalError("gone")
        patch.setattr(pulls_db, "finish_merge", fail)
        reply = team.merge(head, number, who="dan")
    assert reply.status == 200, "main has moved, and that counts"
    found = row(team, number)
    assert (found.state, found.made) == ("open", reply.json["commit"])
    team.main = reply.json["commit"]
    return reply.json["commit"]


def test_a_lost_finish_is_shown_as_merged_everywhere(team, head):
    made = lost_finish(team, head)
    shown = team.show()
    assert (shown["state"], shown["head"], shown["blocked"]) == ("merged", head, ["not open"])
    assert shown["ended"]["by"] == "dan" and shown["ended"]["commit"] == made
    assert row(team).state == "open", "a GET changes nothing"
    assert team.ok("rita", "GET", "/pulls") == {"pulls": [], "more": False}
    listed = team.ok("rita", "GET", "/pulls?state=merged")["pulls"]
    assert [(p["number"], p["state"]) for p in listed] == [(1, "merged")]
    assert team.ok("rita", "GET", "/pulls?state=all")["pulls"] == listed
    refused(team.review("amy", "approve", head), 409, "not open")
    refused(team.merge(head), 409, "not open")


@pytest.mark.parametrize("action", ["push", "forced push", "close", "protect", "merge"])
def test_whoever_holds_main_finishes_it_first(team, head, pushes, action):
    other = team.branch("b", {"f": plain(l15=b"b"), "g": b"g\n"})
    team.open("b")
    made = lost_finish(team, head)
    if action == "push":
        team.on_main({"f": b"on top\n"})
    elif action == "forced push":  # main no longer has the merge, but it did happen
        new = team.shop.commit({"f": b"elsewhere\n"})
        team.pushed(team.shop.push(new, made, force=True))
    elif action == "close":
        refused(team.ask("bob", "POST", "/pulls/1/close"), 409, "not open")
    elif action == "protect":
        assert team.protect(0).status == 204
    else:
        assert team.merge(other, 2).status == 200
    assert (row(team).state, row(team).made) == ("merged", made)
    assert ("dan", "main", team.base, made, False) in pushes()


def test_a_merge_finishes_the_one_before_it_first(team, head, pushes):
    """Else the log would tell the two moves of main in the wrong order."""
    other = team.branch("b", {"f": plain(l15=b"b"), "g": b"g\n"})
    team.open("b")
    first = lost_finish(team, other, 2)
    second = team.merge(head).json["commit"]
    assert [new for _, branch, _, new, _ in pushes() if branch == "main"][-2:] == [first, second]


def test_the_repair_is_kept_even_if_the_push_then_loses_its_row(team, head, monkeypatch):
    """A forced push hides the merge, so the repair has to be saved before main moves."""
    made = lost_finish(team, head)
    new = team.shop.commit({"f": b"elsewhere\n"})

    real = db.add_push

    def broken(conn, *args):
        result = real(conn, *args)
        if args[2] == "main" and args[4] == new:
            monkeypatch.setattr(conn, "commit", lost, raising=False)
        return result

    def lost(*args):
        raise psycopg.OperationalError("gone")

    monkeypatch.setattr(db, "add_push", broken)
    team.shop.push(new, made, force=True)
    monkeypatch.undo()
    assert team.shop.branches()["main"] == new
    restart(team)
    assert (row(team).state, row(team).made) == ("merged", made)


def test_a_failed_move_clears_the_plan_at_once(team, head, monkeypatch):
    from tgit import refs
    from tgit.repo import Busy

    with pytest.MonkeyPatch.context() as patch:
        def busy(*args):
            raise Busy("x")
        patch.setattr(refs, "_drop_leftover_merge", busy)
        assert team.merge(head).status == 503
    assert row(team).made is None and team.shop.branches()["main"] == team.main
    assert team.merge(head).status == 200


def test_settle_never_commits_and_leaves_other_repos_alone(team, head):
    made = lost_finish(team, head)
    folder = team.server.storage.folder(team.shop.id)
    with team.pool.connection() as conn:
        pulls.settle(conn, folder, team.shop.id + 1, made)
        assert pulls_db.find_pull(conn, team.shop.id, 1).state == "open"
        pulls.settle(conn, folder, team.shop.id, made)
        conn.rollback()
    assert row(team).state == "open"


def test_one_damaged_repo_does_not_stop_the_others(team, head, caplog):
    made = lost_finish(team, head)
    storage = team.server.storage
    storage.create(999_999)
    (storage.folder(999_999) / "HEAD").write_bytes(b"garbage")
    storage.create(1_000_000)  # empty: no main
    assert set(storage.ids()) == {team.shop.id, 999_999, 1_000_000}
    pulls.settle_all(team.pool, storage)
    assert (row(team).state, row(team).made) == ("merged", made)


def test_the_server_settles_before_it_serves(tmp_path, monkeypatch, db_settings):
    from forge import __main__ as start

    order = []
    monkeypatch.setattr(db, "settings_from_env", lambda: db_settings)
    monkeypatch.setattr(start.Storage, "clean_up", lambda self: order.append("clean up"))
    monkeypatch.setattr(pulls, "settle_all", lambda pool, storage: order.append("settle"))
    monkeypatch.setattr(start.uvicorn, "run", lambda *a, **k: order.append("serve"))
    start.serve(tmp_path / "data", 8000)
    assert order == ["clean up", "settle", "serve"]


@pytest.mark.parametrize("missing", ["HEAD", "refs/heads"])
def test_a_half_made_repo_does_not_stop_the_others(team, head, caplog, monkeypatch, missing):
    """The computer may die in the middle of `Storage.create`: the server must still start."""
    made = lost_finish(team, head)
    storage = team.server.storage
    storage.create(999_999)
    part = storage.folder(999_999) / missing
    part.unlink() if part.is_file() else part.rmdir()
    monkeypatch.setattr(storage, "ids", lambda: [999_999, team.shop.id])  # the broken one first
    pulls.settle_all(team.pool, storage)
    assert (row(team).state, row(team).made) == ("merged", made)
    assert "999999" in caplog.text
