"""M6: many people at once (m6.md section 6). Each test lets threads start together."""

import threading

import pytest

from conftest import run_git
from forge import pulls_db
from pull_helpers import plain, team  # noqa: F401

pytest_plugins = ["forge_fixtures"]


def together(*jobs):
    """Run the jobs at the same moment; their results in order."""
    start, results = threading.Barrier(len(jobs)), [None] * len(jobs)

    def run(n, job):
        start.wait()
        try:
            results[n] = job()
        except Exception as error:
            results[n] = error

    threads = [threading.Thread(target=run, args=pair, daemon=True) for pair in enumerate(jobs)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not any(thread.is_alive() for thread in threads), "they wait for each other"
    assert not any(isinstance(result, Exception) for result in results), results
    return results


def first_parents(team):
    tip = team.shop.branches()["main"]
    return run_git("rev-list", "--first-parent", tip, cwd=team.shop.folder).decode().split()


def test_the_same_merge_many_times_is_one_merge(team, pushes):
    head = team.branch("story-a", {"f": plain(l2=b"a"), "g": b"g\n"})
    team.open()
    before = len(pushes())
    replies = together(*[lambda: team.merge(head)] * 6)
    good = [r for r in replies if r.status == 200]
    assert len(good) == 1
    assert {(r.status, r.json["reason"]) for r in replies if r not in good} == {(409, "not open")}
    assert first_parents(team) == [good[0].json["commit"], team.base]
    assert len(pushes()) == before + 1


def test_different_merges_lose_nothing(team, pushes):
    heads = [team.branch(f"s{n}", {"f": plain(**{f"l{4 * n}": b"new"}), "g": b"g\n"})
             for n in range(4)]
    for n in range(4):
        team.open(f"s{n}")
    before = len(pushes())
    replies = together(*[lambda n=n: team.merge(heads[n], n + 1) for n in range(4)])
    assert [r.status for r in replies] == [200] * 4
    assert set(first_parents(team)[:-1]) == {r.json["commit"] for r in replies}
    tip = team.shop.branches()["main"]
    assert run_git("show", f"{tip}:f", cwd=team.shop.folder) == plain(
        l0=b"new", l4=b"new", l8=b"new", l12=b"new")
    log = pushes()[before:]
    assert all(one[3] == two[2] for one, two in zip(log, log[1:])), "the log has a gap"


@pytest.mark.parametrize("attempt", range(3))
def test_a_merge_against_a_push_to_main(team, attempt):
    head = team.branch("story-a", {"f": plain(l2=b"a"), "g": b"g\n"})
    team.open()
    new = team.shop.commit({"f": plain(l15=b"m"), "g": b"g\n"}, team.main)
    merge, push = together(lambda: team.merge(head), lambda: team.shop.push(new, team.main))
    assert merge.status == 200
    wanted = {"l2": b"a"}
    if push.status == 200:
        wanted["l15"] = b"m"
    else:
        assert push.json["reason"] == "fetch first"
    tip = team.shop.branches()["main"]
    assert run_git("show", f"{tip}:f", cwd=team.shop.folder) == plain(**wanted)


@pytest.mark.parametrize("attempt", range(3))
def test_a_merge_against_a_close(team, attempt):
    head = team.branch("story-a", {"f": plain(l2=b"a"), "g": b"g\n"})
    team.open()
    merge, close = together(
        lambda: team.merge(head), lambda: team.ask("dan", "POST", "/pulls/1/close"))
    assert sorted([merge.status, close.status]) in ([200, 409], [204, 409])
    merged = merge.status == 200
    assert (team.shop.branches()["main"] != team.main) == merged
    with team.pool.connection() as conn:
        found = pulls_db.find_pull(conn, team.shop.id, 1)
    assert found.state == ("merged" if merged else "closed")


@pytest.mark.parametrize("attempt", range(3))
def test_once_protected_no_direct_push_slips_in(team, attempt):
    new = team.shop.commit({"f": b"direct\n"}, team.main)
    seen = []

    def protect():
        assert team.protect(1).status == 204
        seen.append(team.shop.branches()["main"])

    _, push = together(protect, lambda: team.shop.push(new, team.main))
    assert team.shop.branches()["main"] == seen[0], "main moved after the protection was on"
    assert (push.status == 200) == (seen[0] == new)


def test_a_merge_does_not_use_an_approval_that_was_just_withdrawn(team):
    """The rules are asked again under the lock, after the slow work."""
    from forge import pulls

    head = team.branch("story-a", {"f": plain(l2=b"a"), "g": b"g\n"})
    team.open()
    team.protect(1)
    team.review("dan", "approve", head)
    real = pulls.merge_commit

    def slow(*args):
        made = real(*args)
        assert team.review("dan", "withdraw", head).status == 201
        return made

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pulls, "merge_commit", slow)
        reply = team.merge(head)
    assert (reply.status, reply.json["reason"]) == (409, "approvals")
    assert team.shop.branches()["main"] == team.main


@pytest.mark.parametrize("moves, status, calls", [(2, 200, 3), (99, 503, 5)])
def test_main_moves_during_the_merge(team, moves, status, calls):
    from forge import pulls

    head = team.branch("story-a", {"f": plain(l2=b"a"), "g": b"g\n"})
    team.open()
    real, seen = pulls.merge_commit, []

    def slow(*args):
        seen.append(args)
        made = real(*args)
        if len(seen) <= moves:
            team.on_main({"f": plain(l15=b"%d" % len(seen)), "g": b"g\n"})
        return made

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pulls, "merge_commit", slow)
        reply = team.merge(head)
    assert (reply.status, len(seen)) == (status, calls)
    tip = team.shop.branches()["main"]
    if status == 200:
        assert run_git("show", f"{tip}:f", cwd=team.shop.folder) == plain(l2=b"a", l15=b"2")
    else:
        assert tip == team.main


def test_the_source_moves_during_the_merge(team):
    from forge import pulls

    head = team.branch("story-a", {"f": plain(l2=b"a"), "g": b"g\n"})
    team.open()
    real = pulls.merge_commit

    def slow(*args):
        made = real(*args)
        team.branch("story-a", {"f": b"x\n"}, head, old=head)
        return made

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pulls, "merge_commit", slow)
        reply = team.merge(head)
    assert (reply.status, reply.json["reason"]) == (409, "head moved")
    assert team.shop.branches()["main"] == team.main
