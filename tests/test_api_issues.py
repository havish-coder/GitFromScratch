"""M9: the API of issues (m9-issues.md, sections 3 and 5), over a real server and database."""

import re
from urllib.parse import quote

import pytest

from forge import db
from pull_helpers import plain, refused, team  # noqa: F401
from run_helpers import rows, together

pytest_plugins = ["forge_fixtures"]

TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def write(team, who="rita", title="A bug", body=""):
    return team.ok(who, "POST", "/issues", {"title": title, "body": body})


def show(team, number=1):
    return team.ok("rita", "GET", f"/issues/{number}")


def say(team, body, who="rita", number=1):
    return team.ask(who, "POST", f"/issues/{number}/comments", {"body": body})


def test_opening_gives_the_whole_issue(team):
    made = write(team, body="line\n\ttab\r\n")
    assert show(team) == made
    assert TIME.fullmatch(made.pop("opened"))
    assert made == {"number": 1, "title": "A bug", "body": "line\n\ttab\r\n", "author": "rita",
                    "state": "open", "notes": [], "more": False, "pulls": []}


def test_what_is_said_and_done_stays_in_order(team):
    write(team)
    said = say(team, "I'll take it", "bob")
    assert said.status == 201
    assert team.ask("bob", "POST", "/issues/1/close").status == 204
    assert show(team)["state"] == "closed"
    assert say(team, "thanks").status == 201  # also on a closed one
    assert team.ask("rita", "POST", "/issues/1/reopen").status == 204
    shown = show(team)
    assert shown["state"] == "open" and shown["notes"][0] == said.json
    assert [(n["user"], n["kind"], n["body"], n["pull"]) for n in shown["notes"]] == [
        ("bob", "comment", "I'll take it", None), ("bob", "close", "", None),
        ("rita", "comment", "thanks", None), ("rita", "reopen", "", None)]
    assert all(TIME.fullmatch(n["created"]) for n in shown["notes"])
    ids = [n["id"] for n in shown["notes"]]
    assert ids == sorted(set(ids))


def test_a_state_that_is_there_already_is_refused(team):
    write(team)
    refused(team.ask("rita", "POST", "/issues/1/reopen"), 409, "open")
    team.ok("rita", "POST", "/issues/1/close")
    refused(team.ask("rita", "POST", "/issues/1/close"), 409, "closed")
    assert len(show(team)["notes"]) == 1


def test_limits(team):
    def ask(title="t", body=""):
        return team.ask("rita", "POST", "/issues", {"title": title, "body": body})

    for title in ["", "x" * 201, "a\nb", "a\x00", "a\x7f", "a\u2028b", "\ud800", 5]:
        refused(ask(title=title), 422)
    for body in ["\x00", "\x1b", "x" * (64 * 1024 + 1), None]:
        refused(ask(body=body), 422)
    assert ask("\u00e9" * 200, "x" * 65536).json["number"] == 1
    for body in ["", " \n\t", "\x00", "x" * (64 * 1024 + 1)]:
        refused(say(team, body), 422)
    assert show(team)["notes"] == []


@pytest.mark.parametrize("path", ["2", "0", "x", "-1", "9" * 30, "\u0661", "01x"])
def test_an_unknown_number_is_404(team, path):
    write(team)
    refused(team.ask("rita", "GET", "/issues/" + quote(path)), 404)
    refused(team.ask("rita", "POST", "/issues/" + quote(path) + "/close"), 404)
    refused(say(team, "x", number=quote(path)), 404)


def test_a_pull_request_is_no_issue_and_the_other_way_round(team):
    team.branch("story-a", {"f": plain(l2=b"work"), "g": b"g\n"})
    write(team)
    assert team.open()["number"] == 2
    refused(team.ask("bob", "GET", "/issues/2"), 404)
    refused(team.ask("bob", "GET", "/pulls/1"), 404)


def test_an_issue_of_another_repo_is_not_found(team):
    write(team)
    path = "/api/repos/ada/other"
    assert team.server.request(
        "POST", "/api/repos", json={"name": "other"}, token=team.token["ada"]).status == 201
    refused(team.server.request("GET", path + "/issues/1", token=team.token["ada"]), 404)
    refused(team.server.request("POST", path + "/issues/1/close", token=team.token["ada"]), 404)
    assert show(team)["state"] == "open"


def test_the_list(team, monkeypatch):
    from forge import issues

    monkeypatch.setattr(issues, "PAGE", 3)
    for n in range(1, 6):
        write(team, title=f"t{n}")
    team.ok("rita", "POST", "/issues/4/close")

    def listed(query=""):
        found = team.ok("rita", "GET", "/issues" + query)
        return [one["number"] for one in found["issues"]], found["more"]

    assert listed() == ([5, 3, 2], True)
    assert listed("?before=2") == ([1], False)
    assert listed("?state=closed") == ([4], False)
    assert listed("?state=all&before=5") == ([4, 3, 2], True)
    [one] = team.ok("rita", "GET", "/issues?state=closed")["issues"]
    assert TIME.fullmatch(one.pop("opened"))
    assert one == {"number": 4, "title": "t4", "author": "rita", "state": "closed"}
    for query in ["state=merged", "before=x", "before=0", "before=-1"]:
        refused(team.ask("rita", "GET", "/issues?" + query), 422)


def test_only_the_newest_notes_are_shown(team, monkeypatch):
    from forge import issues

    monkeypatch.setattr(issues, "NOTES", 2)
    write(team)
    for text in ("a", "b"):
        say(team, text)
    assert show(team)["more"] is False
    say(team, "c")
    shown = show(team)
    assert [note["body"] for note in shown["notes"]] == ["b", "c"] and shown["more"] is True


# --- who may do what ----------------------------------------------------------------


def test_the_roles(team):
    write(team, "bob")
    text = {"title": "t", "body": ""}
    calls = [("GET", "/issues", None), ("GET", "/issues/1", None), ("POST", "/issues", text),
             ("POST", "/issues/1/comments", {"body": "x"}), ("POST", "/issues/1/close", None),
             ("POST", "/issues/1/reopen", None)]
    for method, path, body in calls:
        refused(team.server.request(method, team.shop.path + path, json=body), 401)
        refused(team.ask("sam", method, path, body), 404)
        changes = path.endswith(("close", "reopen"))
        if changes:
            refused(team.ask("rita", method, path, body), 403)  # it isn't hers
        assert team.ask("dan" if changes else "rita", method, path, body).status < 300, path


def test_readers_close_and_open_their_own(team):
    write(team, "rita")
    for end in ("close", "reopen"):
        assert team.ask("rita", "POST", f"/issues/1/{end}").status == 204


def test_who_was_thrown_out_can_not_close_their_own(team):
    write(team, "rita")
    with team.pool.connection() as conn:
        db.set_role(conn, team.shop.id, db.find_user(conn, "rita")[0].id, None)
    refused(team.ask("rita", "POST", "/issues/1/close"), 404)


def test_the_functions_check_the_role_themselves(team):
    from fastapi import HTTPException

    from forge import issues

    write(team, "bob")
    calls = [
        ("sam", 404, lambda at: issues.open_issue(*at, title="t", body="")),
        ("sam", 404, lambda at: issues.list_issues(*at)),
        ("sam", 404, lambda at: issues.show_issue(*at, number=1)),
        ("sam", 404, lambda at: issues.add_comment(*at, number=1, body="x")),
        ("rita", 403, lambda at: issues.close_issue(*at, number=1)),
        ("rita", 403, lambda at: issues.reopen_issue(*at, number=1)),
    ]
    for who, status, call in calls:
        with pytest.raises(HTTPException) as told:
            call(team.at(who))
        assert told.value.status_code == status


def test_closing_many_times_at_once_closes_it_once(team):
    write(team)
    replies = together(*[lambda: team.ask("bob", "POST", "/issues/1/close")] * 6)
    assert sorted(reply.status for reply in replies) == [204] + [409] * 5
    assert len(rows(team.pool, "SELECT * FROM issue_notes")) == 1
