"""M9: a pull request closes its issues at the merge (m9-issues.md, section 4)."""

import threading

import pytest

from forge import pulls
from pull_helpers import plain, refused, team  # noqa: F401
from run_helpers import rows
from test_pulls_crash import Stop, lost_finish, restart, stop_at
from test_pulls_race import together

pytest_plugins = ["forge_fixtures"]


def write(team, title="A bug", who="rita"):
    return team.ok(who, "POST", "/issues", {"title": title, "body": ""})["number"]


def issue(team, number=1):
    return team.ok("rita", "GET", f"/issues/{number}")


def request(team, body="", title="Story A", source="story-a", line=2):
    """(its number, its head) of a new pull request by bob that merges cleanly."""
    head = team.branch(source, {"f": plain(**{f"l{line}": b"work"}), "g": b"g\n"})
    return team.open(source, title=title, body=body)["number"], head


def closings(team, number=1):
    """(who, the pull request) for each time it was closed."""
    return [(n["user"], n["pull"]) for n in issue(team, number)["notes"] if n["kind"] == "close"]


def test_the_merge_closes_what_it_fixes(team):
    for title in ("one", "two", "three"):
        write(team, title)
    number, head = request(team, body="Closes #2, see #3", title="Story A, fixes #1")
    shown = team.show(number)
    assert shown["fixes"] == [{"number": 1, "title": "one", "state": "open"},
                              {"number": 2, "title": "two", "state": "open"}]
    assert issue(team)["pulls"] == [
        {"number": 4, "title": "Story A, fixes #1", "state": "open"}]
    assert issue(team, 3)["pulls"] == [] and issue(team)["state"] == "open"
    assert team.merge(head, number, "dan").status == 200
    assert [issue(team, n)["state"] for n in (1, 2, 3)] == ["closed", "closed", "open"]
    assert closings(team, 1) == closings(team, 2) == [("dan", 4)]
    assert [one["state"] for one in team.show(number)["fixes"]] == ["closed", "closed"]
    assert issue(team)["pulls"][0]["state"] == "merged"


def test_closing_without_a_merge_changes_no_issue(team):
    write(team)
    number, _ = request(team, "fixes #1")
    team.ok("bob", "POST", f"/pulls/{number}/close")
    assert issue(team)["state"] == "open" and issue(team)["pulls"][0]["state"] == "closed"


def test_one_that_is_closed_already_stays_as_it_is(team):
    write(team)
    number, head = request(team, "fixes #1")
    team.ok("rita", "POST", "/issues/1/close")
    assert team.merge(head, number).status == 200
    assert closings(team) == [("rita", None)]


def test_after_the_merge_it_can_be_opened_again_and_stays_open(team):
    write(team)
    number, head = request(team, "fixes #1")
    assert team.merge(head, number).status == 200
    team.ok("rita", "POST", "/issues/1/reopen")
    restart(team)
    second, head = request(team, source="b", line=15)
    assert team.merge(head, second).status == 200
    assert issue(team)["state"] == "open" and closings(team) == [("bob", number)]


def test_only_issues_of_this_repo_that_exist_are_linked(team):
    from forge import db, issues_db

    with team.pool.connection() as conn:
        ada = db.find_user(conn, "ada")[0]
        other = db.add_repo(conn, ada.id, "other")
        for _ in range(3):
            issues_db.add_issue(conn, other.id, ada.id, "elsewhere", "")
    write(team)
    # 2 is the pull request itself, 3 comes later, 9 never.
    number, head = request(team, "fixes #1 fixes #2 fixes #3 fixes #9")
    assert (number, write(team)) == (2, 3)
    assert [one["number"] for one in team.show(number)["fixes"]] == [1]
    assert team.merge(head, number).status == 200
    assert issue(team, 3)["state"] == "open"
    assert [r["state"] for r in rows(team.pool, "SELECT state FROM issues WHERE repo_id = %s",
                                     other.id)] == ["open"] * 3


def test_a_refused_pull_request_links_nothing(team):
    write(team)
    request(team, "fixes #1")
    refused(team.ask("bob", "POST", "/pulls", {
        "source": "story-a", "title": "again", "body": "fixes #1"}), 409, "exists")
    assert len(issue(team)["pulls"]) == 1


def test_two_that_fix_the_same_issue_close_it_once(team):
    write(team)
    one = request(team, "fixes #1")
    two = request(team, "fixes #1", source="b", line=15)
    assert [p["number"] for p in issue(team)["pulls"]] == [two[0], one[0]]  # the newest first
    replies = together(*[lambda pair=pair: team.merge(pair[1], pair[0]) for pair in (one, two)])
    assert [reply.status for reply in replies] == [200, 200]
    assert issue(team)["state"] == "closed" and len(closings(team)) == 1


def test_the_merge_waits_for_who_is_just_closing_it(team):
    """It then sees that the issue is closed, and doesn't close it a second time."""
    from forge import issues_db

    write(team)
    number, head = request(team, "fixes #1")
    replies = []
    merge = threading.Thread(target=lambda: replies.append(team.merge(head, number)), daemon=True)
    with team.pool.connection() as conn:
        held = issues_db.find_issue(conn, team.shop.id, 1, lock=True)
        issues_db.change(conn, held.id, team.at("rita")[2].id, "close")
        merge.start()
        merge.join(3)
        assert merge.is_alive() and team.shop.branches()["main"] != team.main
    merge.join(15)
    assert [reply.status for reply in replies] == [200]
    assert issue(team)["state"] == "closed" and closings(team) == [("rita", None)]


# --- a crash -------------------------------------------------------------------------


@pytest.mark.parametrize("step, merged", [
    ("plan_merge after", False), ("move before", False), ("move after", True),
    ("finish_merge before", True), ("finish_merge after", True),
    ("close_fixed before", True), ("close_fixed after", True),
])
def test_after_a_stop_the_issue_is_closed_exactly_if_main_has_the_merge(team, step, merged):
    write(team)
    number, head = request(team, "fixes #1")
    with pytest.MonkeyPatch.context() as patch:
        stop_at(patch, team, step)
        with pytest.raises(Stop):
            pulls.merge_pull(*team.at("dan"), number=number, head=head)
    assert (team.shop.branches()["main"] != team.main) == merged
    states = rows(team.pool, "SELECT pulls.state AS pull, issues.state AS issue"
                  " FROM pulls, issues")
    assert states == [{"pull": "open", "issue": "open"}]  # never only one of the two
    restart(team)
    assert issue(team)["state"] == ("closed" if merged else "open")
    if not merged:
        assert team.merge(head, number, "dan").status == 200
    restart(team)
    assert closings(team) == [("dan", number)]


def test_whoever_finishes_a_lost_merge_the_merger_closed_the_issue(team):
    write(team)
    number, head = request(team, "fixes #1")
    lost_finish(team, head, number)  # by dan
    assert issue(team)["state"] == "open"
    team.on_main({"f": b"on top\n"})  # by ada, who finishes it first
    assert closings(team) == [("dan", number)]
