"""M6: the API of pull requests (m6.md sections 3 to 7), over a real server and database."""

import re

import pytest

from conftest import run_git
from forge import db
from pull_helpers import plain, refused, team  # noqa: F401

pytest_plugins = ["forge_fixtures"]

WORK = {"f": plain(l2=b"work"), "g": b"g\n"}
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


@pytest.fixture
def head(team):
    """story-a, one commit ahead, with an open pull request by bob."""
    oid = team.branch("story-a", WORK)
    team.open()
    return oid


# --- opening and showing ------------------------------------------------------------


def test_opening_gives_the_whole_pull_request(team):
    oid = team.branch("story-a", WORK)
    made = team.open(body="line\n\ttab\r\n")
    assert TIME.fullmatch(made.pop("opened"))
    assert made == {
        "number": 1, "title": "Story A", "body": "line\n\ttab\r\n", "author": "bob",
        "source": "story-a", "state": "open", "main": team.main, "head": oid,
        "merge": "clean", "conflicts": [], "ahead": 1, "behind": 0, "blocked": [],
        "approvals": {"have": 0, "need": 0}, "reviews": [], "checks": [], "ended": None,
        "fixes": [],
    }
    shown = team.show()
    assert TIME.fullmatch(shown.pop("opened")) and shown == made


def test_conflicts_and_behind_are_shown(team, head):
    team.on_main({"f": plain(l2=b"main"), "g": b"g\n"})
    shown = team.show()
    assert (shown["merge"], shown["conflicts"], shown["ahead"], shown["behind"]) == (
        "conflicts", ["f"], 1, 1)
    assert shown["blocked"] == ["conflicts"]


def test_a_deleted_source_is_gone_and_comes_back(team, head):
    team.pushed(team.shop.push(None, head, "story-a"))
    shown = team.show()
    assert (shown["merge"], shown["head"], shown["blocked"]) == ("gone", None, ["gone"])
    assert team.ok("rita", "GET", "/pulls/1/commits") == {"commits": [], "more": False}
    assert team.ask("rita", "GET", "/pulls/1/diff").body == b""
    team.pushed(team.shop.push(head, None, "story-a"))
    assert team.show()["merge"] == "clean"


def test_opening_is_refused(team, head):
    def ask(**sent):
        return team.ask("bob", "POST", "/pulls", {"title": "t", "body": "", **sent})

    refused(ask(source="story-a"), 409, "exists")
    refused(ask(source="nowhere"), 409, "no branch")
    refused(ask(source="main"), 422)
    team.branch("b", WORK)
    for title in ["", "x" * 201, "a\nb", "a\x00", "a\x7f", "a\u0085b", "a\u2028b", "\ud800"]:
        refused(ask(source="b", title=title), 422)
    for body in ["\x00", "\x1b", "x" * (64 * 1024 + 1), "\u00e9" * (32 * 1024 + 1)]:
        refused(ask(source="b", body=body), 422)
    refused(ask(source="b", title=5), 422)
    refused(ask(source="b\n"), 422)
    assert ask(source="b", title="\u00e9" * 200, body="x" * 65536).json["number"] == 2


def test_a_repo_without_a_main_has_no_branch_to_go_to(server, make_shop):
    shop = make_shop(server)
    oid = shop.commit({"f": b"1\n"})
    assert shop.push(oid, None, "b").status == 200
    reply = server.request("POST", shop.path + "/pulls", token=shop.ada,
                           json={"source": "b", "title": "t", "body": ""})
    refused(reply, 409, "no branch")
    refused(server.request("PUT", shop.path + "/protection", token=shop.ada, json={
        "protection": {"approvals": 1, "checks": [], "up_to_date": False}}), 409, "no branch")


@pytest.mark.parametrize("path", ["/pulls/2", "/pulls/0", "/pulls/x", "/pulls/-1",
                                  "/pulls/" + "9" * 30, "/pulls/\u0661", "/pulls/01x"])
def test_an_unknown_number_is_404(team, head, path):
    from urllib.parse import quote

    refused(team.ask("bob", "GET", quote(path)), 404)


def test_the_list(team, head):
    for n in range(2, 54):
        with team.pool.connection() as conn:
            from forge import pulls_db
            ada = db.find_user(conn, "ada")[0]
            pulls_db.add_pull(conn, team.shop.id, ada.id, f"s{n}", f"t{n}", "")
    first = team.ok("rita", "GET", "/pulls")
    assert [p["number"] for p in first["pulls"]] == list(range(53, 3, -1)) and first["more"]
    rest = team.ok("rita", "GET", "/pulls?state=all&before=4")
    assert [p["number"] for p in rest["pulls"]] == [3, 2, 1] and rest["more"] is False
    assert TIME.fullmatch(rest["pulls"][-1].pop("opened"))
    assert rest["pulls"][-1] == {
        "number": 1, "title": "Story A", "author": "bob", "source": "story-a", "state": "open"}
    team.ok("bob", "POST", "/pulls/1/close")
    assert [p["number"] for p in team.ok("rita", "GET", "/pulls?state=closed")["pulls"]] == [1]
    assert team.ok("rita", "GET", "/pulls?state=merged") == {"pulls": [], "more": False}
    for query in ["state=gone", "before=x", "before=0", "before=-1"]:
        refused(team.ask("rita", "GET", "/pulls?" + query), 422)


# --- who may do what ----------------------------------------------------------------


@pytest.mark.parametrize("method, path, body, allowed", [
    ("GET", "/pulls", None, "rita bob amy"),
    ("GET", "/pulls/1", None, "rita bob amy"),
    ("GET", "/pulls/1/commits", None, "rita bob amy"),
    ("GET", "/pulls/1/diff", None, "rita bob amy"),
    ("GET", "/pulls/1/comments", None, "rita bob amy"),
    ("GET", "/protection", None, "rita bob amy"),
    ("POST", "/pulls/1/comments", {"commit": "HEAD", "body": "x", "path": None, "side": None,
                                   "line": None}, "rita bob amy"),
    ("POST", "/pulls", {"source": "b", "title": "t", "body": ""}, "bob"),
    ("POST", "/pulls/1/reviews", {"commit": "HEAD", "verdict": "approve", "body": ""}, "dan amy"),
    ("POST", "/pulls/1/merge", {"head": "HEAD"}, "bob"),
    ("POST", "/pulls/1/close", None, "dan"),
    ("PUT", "/protection", {"protection": None}, "amy ada"),
    ("POST", "/commits/HEAD/checks", {"name": "tests", "state": "success"}, "amy ada"),
])
def test_the_roles(team, head, method, path, body, allowed):
    team.branch("b", WORK)
    body = body and {k: head if v == "HEAD" else v for k, v in body.items()}
    path = path.replace("HEAD", head)
    refused(team.server.request(method, team.shop.path + path, json=body), 401)
    refused(team.ask("sam", method, path, body), 404)
    if "rita" not in allowed:
        refused(team.ask("rita", method, path, body), 403)
    if "bob" not in allowed and "dan" not in allowed:
        refused(team.ask("bob", method, path, body), 403)
    for who in allowed.split():
        assert team.ask(who, method, path, body).status in (200, 201, 204), who


def test_the_functions_check_the_role_themselves(team, head):
    """The pages call them without the API in front."""
    from fastapi import HTTPException

    from forge import pulls

    calls = [
        ("rita", 403, lambda at: pulls.open_pull(*at, source="b", title="t", body="")),
        ("sam", 404, lambda at: pulls.list_pulls(*at)),
        ("sam", 404, lambda at: pulls.show_pull(*at, number=1)),
        ("sam", 404, lambda at: pulls.pull_commits(*at, number=1)),
        ("sam", 404, lambda at: pulls.pull_diff(*at, number=1)),
        ("sam", 404, lambda at: pulls.list_comments(*at, number=1)),
        ("sam", 404, lambda at: pulls.add_comment(*at, number=1, commit=head, body="x")),
        ("rita", 403, lambda at: pulls.add_review(
            *at, number=1, commit=head, verdict="approve", body="")),
        ("rita", 403, lambda at: pulls.merge_pull(*at, number=1, head=head)),
        ("rita", 403, lambda at: pulls.close_pull(*at, number=1)),
        ("bob", 403, lambda at: pulls.add_check(*at, commit=head, name="t", state="success")),
        ("sam", 404, lambda at: pulls.show_protection(*at)),
        ("bob", 403, lambda at: pulls.set_protection(*at, protection=None)),
    ]
    for who, status, call in calls:
        with pytest.raises(HTTPException) as told:
            call(team.at(who))
        assert told.value.status_code == status


def test_a_reader_closes_only_their_own(team, head):
    with team.pool.connection() as conn:  # bob, the author, only reads from now on
        db.set_role(conn, team.shop.id, db.find_user(conn, "bob")[0].id, "read")
    refused(team.ask("rita", "POST", "/pulls/1/close"), 403)
    assert team.ask("bob", "POST", "/pulls/1/close").status == 204


# --- commits and diff ---------------------------------------------------------------


def test_commits_and_diff_match_git(team, head):
    second = team.branch("story-a", {**WORK, "caf\u00e9": b"new", "g": b"\0bin"}, head,
                         old=head, message="caf\u00e9 title\n\nbody")
    team.on_main({"f": plain(l15=b"main"), "g": b"g\n"})
    told = team.ok("rita", "GET", "/pulls/1/commits")
    assert told == {"more": False, "commits": [
        {"commit": second, "parents": [head], "author": "Ada", "date": "2023-11-14T22:13:20Z",
         "subject": "caf\u00e9 title"},
        {"commit": head, "parents": [team.base], "author": "Ada",
         "date": "2023-11-14T22:13:20Z", "subject": "work"}]}
    reply = team.ask("rita", "GET", "/pulls/1/diff")
    assert reply.headers["content-type"] == "application/octet-stream"
    assert reply.body == run_git(
        "-c", "core.quotepath=true", "diff", "--no-renames", "--diff-algorithm=myers",
        "--no-indent-heuristic", team.base, second, cwd=team.shop.folder)


def test_at_most_250_commits(team, monkeypatch):
    from forge import pulls

    monkeypatch.setattr(pulls, "MAX_COMMITS", 2)
    tip = team.base
    for n in range(3):
        tip = team.shop.commit({"f": b"%d\n" % n}, tip)
    team.pushed(team.shop.push(tip, None, "story-a"))
    team.open()
    told = team.ok("rita", "GET", "/pulls/1/commits")
    assert len(told["commits"]) == 2 and told["more"] is True


def test_a_diff_that_is_too_large_is_413(team, head, monkeypatch):
    from forge import pulls

    size = len(plain()) + len(WORK["f"])
    monkeypatch.setattr(pulls, "MAX_MERGE", size)
    assert team.ask("rita", "GET", "/pulls/1/diff").status == 200
    monkeypatch.setattr(pulls, "MAX_MERGE", size - 1)
    refused(team.ask("rita", "GET", "/pulls/1/diff"), 413)


def test_a_diff_that_takes_too_long_is_413(team, monkeypatch):
    import random

    from forge import pulls

    rng = random.Random(1)
    files = [{"f": b"".join(b"%d\n" % rng.randrange(20) for _ in range(300))} for _ in range(2)]
    team.on_main(files[0])
    team.branch("story-a", files[1], team.main)
    team.open()
    assert team.ask("rita", "GET", "/pulls/1/diff").status == 200
    monkeypatch.setattr(pulls, "MAX_DIFF_LINES", 50)
    refused(team.ask("rita", "GET", "/pulls/1/diff"), 413)


def test_without_a_common_history(team):
    lone = team.shop.commit({"f": b"lone\n"})
    team.pushed(team.shop.push(lone, None, "story-a"))
    assert team.open()["merge"] == "impossible"
    refused(team.ask("rita", "GET", "/pulls/1/diff"), 409, "impossible")
    refused(team.merge(lone), 409, "impossible")


# --- comments -----------------------------------------------------------------------


def test_comments(team, head):
    def say(who="rita", commit=head, body="hello", path=None, side=None, line=None):
        return team.ask(who, "POST", "/pulls/1/comments", {
            "commit": commit, "body": body, "path": path, "side": side, "line": line})

    whole = say()
    assert whole.status == 201
    line = say("bob", path="f", side="old", line=20, body="here")
    for sent, reply in [(("rita", None, None, None, "hello"), whole),
                        (("bob", "f", "old", 20, "here"), line)]:
        got = dict(reply.json)
        assert got.pop("id") and TIME.fullmatch(got.pop("created"))
        assert got == {"user": sent[0], "commit": head, "path": sent[1], "side": sent[2],
                       "line": sent[3], "body": sent[4]}
    assert team.ok("rita", "GET", "/pulls/1/comments") == {"comments": [whole.json, line.json]}

    for bad in [{"path": "f"}, {"path": "f", "side": "new"}, {"line": 1}, {"side": "new"},
                {"path": "f", "side": "left", "line": 1}, {"path": "f", "side": "new", "line": 0},
                {"path": "f", "side": "new", "line": 21},
                {"path": "g", "side": "new", "line": 1},  # not in the diff
                {"path": "nowhere", "side": "new", "line": 1},
                {"path": "\ud800", "side": "new", "line": 1}, {"body": "\x00"}]:
        refused(say(**bad), 422)
    refused(say(commit=team.base), 409, "head moved")
    team.on_main({"f": plain(), "g": b"g\n", "m": b"only on main\n"})
    refused(say(path="m", side="old", line=1), 422)

    second = team.branch("story-a", {**WORK, "n": b"1\n"}, head, old=head)
    refused(say(), 409, "head moved")
    assert say(commit=second, path="n", side="new", line=1).status == 201
    refused(say(commit=second, path="n", side="old", line=1), 422)  # it is new
    assert team.merge(second).status == 200
    assert say(commit=second, body="after the merge").status == 201
    assert len(team.ok("rita", "GET", "/pulls/1/comments")["comments"]) == 4


# --- reviews, checks and the rules --------------------------------------------------


def test_an_approval_is_for_one_commit(team, head):
    assert team.protect(1).status == 204
    assert team.show()["blocked"] == ["approvals"]
    made = team.review("dan", "approve", head, body="fine")
    assert made.status == 201 and TIME.fullmatch(made.json["created"])
    assert made.json == {"user": "dan", "verdict": "approve", "commit": head, "body": "fine",
                         "created": made.json["created"], "counts": True}
    shown = team.show()
    assert (shown["blocked"], shown["approvals"]) == ([], {"have": 1, "need": 1})
    assert shown["reviews"] == [made.json]

    second = team.branch("story-a", {**WORK, "n": b"1\n"}, head, old=head)
    shown = team.show()
    assert (shown["blocked"], shown["approvals"]["have"]) == (["approvals"], 0)
    assert shown["reviews"] == [{**made.json, "counts": False}]
    refused(team.merge(second), 409, "approvals")
    refused(team.review("dan", "approve", head), 409, "head moved")
    assert team.review("dan", "approve", second).status == 201
    assert team.merge(second).status == 200


def test_an_objection_stays_until_it_is_taken_back(team, head):
    team.protect(0)
    team.review("dan", "request changes", head)
    second = team.branch("story-a", {**WORK, "n": b"1\n"}, head, old=head)
    refused(team.merge(second), 409, "changes requested")
    assert team.review("dan", "withdraw", second).status == 201
    assert team.show()["blocked"] == []


def test_reviews_are_refused(team, head):
    refused(team.review("bob", "approve", head), 409, "own")
    refused(team.review("dan", "fine", head), 422)
    refused(team.review("dan", "approve", "x"), 409, "head moved")
    team.ok("bob", "POST", "/pulls/1/close")
    refused(team.review("dan", "approve", head), 409, "not open")


def test_required_checks(team, head):
    team.protect(0, ["tests", "lint"])

    def report(state, name="tests", commit=head):
        return team.ask("ada", "POST", f"/commits/{commit}/checks", {"name": name, "state": state})

    made = report("pending").json
    assert TIME.fullmatch(made.pop("created"))
    assert made == {"commit": head, "name": "tests", "state": "pending", "user": "ada"}
    report("success", "extra")
    assert team.show()["checks"] == [
        {"name": "tests", "state": "pending", "required": True},
        {"name": "lint", "state": "missing", "required": True},
        {"name": "extra", "state": "success", "required": False}]
    refused(team.merge(head), 409, "checks")
    report("success"), report("success", "lint")
    assert team.show()["blocked"] == []
    report("failure")
    assert team.show()["blocked"] == ["checks"]

    leftover = team.shop.commit({"f": b"never pushed\n"})
    for commit in ["f" * 40, leftover, "main", head[:10]]:
        refused(report("success", commit=commit), 404)
    for name in ["", "x" * 101, "a\nb"]:
        refused(report("success", name), 422)
    refused(report("green"), 422)


def test_up_to_date(team, head):
    team.on_main({"f": plain(l15=b"main"), "g": b"g\n"})
    team.protect(0, up_to_date=True)
    refused(team.merge(head), 409, "behind")
    team.protect(0)
    assert team.merge(head).status == 200


# --- merging and closing ------------------------------------------------------------


def test_a_merge(team, head, pushes):
    team.on_main({"f": plain(l15=b"main"), "g": b"g\n"})
    before = team.main
    refused(team.merge(team.base), 409, "head moved")
    reply = team.merge(head, who="dan")
    assert reply.status == 200
    made = reply.json["commit"]
    assert reply.json == {"commit": made}
    assert team.shop.branches() == {"main": made, "story-a": head}
    folder = team.shop.folder
    assert run_git("show", f"{made}:f", cwd=folder) == plain(l2=b"work", l15=b"main")
    assert run_git("show", "-s", "--format=%P|%an|%s", made, cwd=folder).decode() == (
        f"{before} {head}|dan|Merge pull request #1 from story-a\n")
    assert run_git("fsck", "--strict", cwd=folder) == b""
    assert pushes()[-1] == ("dan", "main", before, made, False)
    shown = team.show()
    assert TIME.fullmatch(shown["ended"].pop("at"))
    assert shown["ended"] == {"by": "dan", "commit": made}
    assert (shown["state"], shown["merge"], shown["conflicts"], shown["blocked"]) == (
        "merged", None, [], ["not open"])
    assert (shown["main"], shown["head"]) == (before, head)
    refused(team.merge(head), 409, "not open")

    team.pushed(team.shop.push(None, head, "story-a"))  # it stays as it was
    assert (team.show()["head"], team.show()["main"]) == (head, before)
    assert [c["commit"] for c in team.ok("rita", "GET", "/pulls/1/commits")["commits"]] == [head]
    assert b"+work" in team.ask("rita", "GET", "/pulls/1/diff").body


def test_a_merge_with_conflicts_or_nothing_is_refused(team, head):
    main = team.on_main({"f": plain(l2=b"main"), "g": b"g\n"})
    refused(team.merge(head), 409, "conflicts")
    team.branch("empty", {"f": plain(), "g": b"g\n"})
    team.pushed(team.shop.push(team.base, team.shop.branches()["empty"], "empty", True))
    team.open("empty")
    refused(team.merge(team.base, 2), 409, "nothing")
    assert team.shop.branches()["main"] == main


def test_merging_two_in_a_row(team, head):
    other = team.branch("story-c", {"f": plain(l15=b"c"), "g": b"g\n"})
    team.open("story-c")
    assert team.merge(head).status == 200
    last = team.merge(other, 2).json["commit"]
    assert run_git("show", f"{last}:f", cwd=team.shop.folder) == plain(l2=b"work", l15=b"c")


def test_closing(team, head):
    refused(team.ask("bob", "POST", "/pulls/2/close"), 404)
    team.ok("dan", "POST", "/pulls/1/close")
    shown = team.show()
    assert shown["ended"].pop("at") and shown["ended"] == {"by": "dan", "commit": None}
    assert (shown["state"], shown["main"], shown["head"]) == ("closed", team.main, head)
    refused(team.ask("dan", "POST", "/pulls/1/close"), 409, "not open")
    refused(team.merge(head), 409, "not open")
    assert team.open()["number"] == 2  # the source is free again
    team.pushed(team.shop.push(None, head, "story-a"))
    team.ok("bob", "POST", "/pulls/2/close")
    shown = team.show(2)
    assert (shown["main"], shown["head"]) == (None, None)
    assert team.ok("rita", "GET", "/pulls/2/commits")["commits"] == []
    assert team.ask("rita", "GET", "/pulls/2/diff").body == b""


# --- the protection of main ---------------------------------------------------------


def test_the_protection_is_shown_and_set(team):
    assert team.ok("rita", "GET", "/protection") == {"protection": None}
    assert team.protect(2, ["tests"], True).status == 204
    assert team.ok("rita", "GET", "/protection") == {
        "protection": {"approvals": 2, "checks": ["tests"], "up_to_date": True}}
    for bad in [{"approvals": -1}, {"approvals": 11}, {"checks": ["x"] * 2}, {"checks": [""]},
                {"checks": [str(n) for n in range(21)]}, {"checks": ["a\nb"]}]:
        refused(team.protect(**bad), 422)
    for bad in [{}, {"protection": {}}, {"protection": {"approvals": True, "checks": [],
                                                       "up_to_date": False}}]:
        refused(team.ask("ada", "PUT", "/protection", bad), 422)
    assert team.ok("ada", "PUT", "/protection", {"protection": None}) is None
    assert team.ok("rita", "GET", "/protection") == {"protection": None}


@pytest.mark.parametrize("force", [False, True])
def test_nobody_pushes_to_a_protected_main(team, head, force):
    team.protect(0)
    new = team.shop.commit({"f": b"direct\n"}, team.main)
    for who in ("ada", "bob"):
        reply = team.shop.push(new, team.main, force=force, token=team.token[who])
        refused(reply, 409, "protected")
    assert not (team.shop.folder / "objects" / new[:2] / new[2:]).exists(), "refused too late"
    refused(team.shop.push(None, team.main), 409, "current branch")
    assert team.shop.branches()["main"] == team.main
    team.branch("other", {"f": b"x\n"})  # other branches are free
    assert team.merge(head).status == 200  # and this is the way in
    team.ok("ada", "PUT", "/protection", {"protection": None})
    now = team.shop.branches()["main"]
    team.pushed(team.shop.push(new, now, force=True))


def test_a_push_checks_the_protection_again_just_before_it_moves(team, monkeypatch):
    """It was switched on while the objects were still arriving."""
    from forge import protection

    real, asked = protection.check_push, []

    def late(*args):
        asked.append(args)
        if len(asked) > 1:
            return real(*args)

    monkeypatch.setattr(protection, "check_push", late)
    team.protect(0)
    new = team.shop.commit({"f": b"direct\n"}, team.main)
    refused(team.shop.push(new, team.main), 409, "protected")
    assert len(asked) == 2 and team.shop.branches()["main"] == team.main


def test_reads_use_one_connection_and_give_it_back(make_server, small_pool, make_shop):
    """With a single connection, holding one while asking for another would hang."""
    from pull_helpers import Team

    team = Team(make_shop(make_server(small_pool)))
    head = team.branch("story-a", WORK)
    team.open()
    team.protect(1)
    team.review("dan", "approve", head)
    assert team.merge(head).status == 200
    assert team.show()["state"] == "merged"


@pytest.mark.parametrize("sent", ["\0", "\ud800", "", "x" * 5000],
                         ids=["nul", "surrogate", "empty", "long"])
def test_no_hash_for_a_gone_source_is_head_moved(team, head, sent):
    """Only a hash may reach the database: other text was a 500 there."""
    team.pushed(team.shop.push(None, head, "story-a"))
    refused(team.merge(head), 409, "gone")  # a well-formed one, as before
    refused(team.merge(sent), 409, "head moved")


def repeated_lines(seed, count, values):
    """Few different lines, many times: the slowest thing to search."""
    import random

    rng = random.Random(seed)
    return b"".join(b"%d\n" % rng.randrange(values) for _ in range(count))


def test_the_work_of_a_diff_is_limited_for_all_files_together(team, monkeypatch):
    """Each file alone takes about 70,000 steps of the search."""
    from forge import pulls

    one, two = [repeated_lines(n, 300, 20) for n in (1, 2)]
    team.on_main({"f": one, "g": one})
    team.branch("story-a", {"f": two, "g": one}, team.main)
    team.branch("both", {"f": two, "g": two}, team.main)
    team.open()
    team.open("both")
    assert team.ask("rita", "GET", "/pulls/2/diff").status == 200
    monkeypatch.setattr(pulls, "MAX_WORK", 100_000, raising=False)
    assert team.ask("rita", "GET", "/pulls/1/diff").status == 200
    refused(team.ask("rita", "GET", "/pulls/2/diff"), 413)


def test_with_little_work_left_a_normal_pull_request_is_as_before(team, head, monkeypatch):
    from forge import pulls

    monkeypatch.setattr(pulls, "MAX_WORK", 100)
    pulls._remembered.cache_clear()  # opening it has compared already
    assert team.show()["merge"] == "clean"
    assert team.ask("rita", "GET", "/pulls/1/diff").status == 200


def test_the_diff_of_9000_repeated_lines_stops_at_the_real_limit(team, monkeypatch):
    """It took 14 to 38 seconds. The work is counted, not the time."""
    from forge import pulls

    assert pulls.MAX_WORK == 2_000_000
    team.on_main({"f": repeated_lines(1, 9000, 50)})
    team.branch("story-a", {"f": repeated_lines(2, 9000, 50)}, team.main)
    # Opening compares for a merge, which has its own test: only the diff is watched.
    team.open()
    given, real = [], pulls.compare_lines

    def watched(old, new, limit=None, work=None):
        given.append(work)
        return real(old, new, limit, work)

    monkeypatch.setattr(pulls, "compare_lines", watched)
    refused(team.ask("rita", "GET", "/pulls/1/diff"), 413)
    assert given and given[0] is not None and all(work is given[0] for work in given)
    assert 0 <= given[0].left <= pulls.MAX_WORK
