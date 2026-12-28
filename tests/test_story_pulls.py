"""M6 acceptance: stories A, B and C (docs/BRIEF.md 1.5) as pull requests.

Three people run the real `tgit` against a real server; main is protected, so the merges
happen on the server. Real Git checks the result.
"""

from conftest import run_git
from forge import db
from test_story import BASE, FINAL, RESOLVED, WITH_A, WITH_AB, WITH_B, WITH_C, Person, shop_py

pytest_plugins = ["forge_fixtures"]

SHOP = "/api/repos/ada/shop"


def test_three_stories_as_pull_requests(server, tmp_path):
    people = ada, bob, cyd = [Person(tmp_path, name, server) for name in ("ada", "bob", "cyd")]
    for person in people:
        person.sign_up()
        person.login()
    tokens = {person.name: person.token() for person in people}

    def ask(who, method, path, json=None, status=200):
        return who.api(method, SHOP + path, json, tokens[who.name], status).json

    def tip(who, branch):
        ask_refs = ask(who, "GET", "/refs")
        return ask_refs["branches"][branch]

    def open_pull(who, source, title):
        return ask(who, "POST", "/pulls", {"source": source, "title": title, "body": ""}, 201)

    def approve(who, number, head):
        ask(who, "POST", f"/pulls/{number}/reviews",
            {"commit": head, "verdict": "approve", "body": ""}, 201)

    def merge(who, number, head, status=200):
        return ask(who, "POST", f"/pulls/{number}/merge", {"head": head}, status)

    # ada starts the repo; from then on main moves by pull requests only
    ada.api("POST", "/api/repos", {"name": "shop"}, tokens["ada"], 201)
    for name in ("bob", "cyd"):
        ask(ada, "PUT", f"/collaborators/{name}", {"role": "write"}, 204)
    ada.clone()
    ada.commit(BASE, "Start")
    ada.tgit("push", "-u", "origin", "main")
    ask(ada, "PUT", "/protection",
        {"protection": {"approvals": 1, "checks": [], "up_to_date": False}}, 204)
    bob.clone(), cyd.clone()  # both from the old main

    # A direct push is refused, for the owner too, and says what to do instead.
    ada.commit(shop_py({9: b"sneaky"}), "Not reviewed")
    _, err = ada.tgit("push", code=1)
    assert b" ! [remote rejected] main -> main (protected branch: open a pull request)" in err
    assert b"git pull" not in err

    # Story A: a missing approval blocks it, then it merges.
    ada.tgit("checkout", ada.rev("origin/main"))
    ada.tgit("switch", "-c", "story-a")
    head_a = ada.commit(WITH_A, "Story A")
    ada.tgit("push", "-u", "origin", "story-a")
    assert open_pull(ada, "story-a", "Story A")["blocked"] == ["approvals"]
    assert merge(ada, 1, head_a, 409)["reason"] == "approvals"
    approve(bob, 1, head_a)
    merge(ada, 1, head_a)

    # Story B: the same lines from the old main. It conflicts, and bob fixes it by hand.
    bob.tgit("switch", "-c", "story-b")
    head_b = bob.commit(WITH_B, "Story B")
    bob.tgit("push", "-u", "origin", "story-b")
    shown = open_pull(bob, "story-b", "Story B")
    assert (shown["merge"], shown["conflicts"]) == ("conflicts", ["shop.py"])
    approve(cyd, 2, head_b)
    assert merge(bob, 2, head_b, 409)["reason"] == "conflicts"
    bob.tgit("fetch")
    bob.tgit("merge", "origin/main", code=1)
    assert b"<<<<<<<" in bob.read()
    fixed = bob.commit(WITH_AB, "Merge main into story-b")
    bob.tgit("push")
    shown = ask(bob, "GET", "/pulls/2")
    assert (shown["merge"], shown["blocked"], shown["head"]) == ("clean", ["approvals"], fixed)
    approve(cyd, 2, fixed)  # the first approval was for other commits
    merge(bob, 2, fixed)

    # Story C: other lines of the same file, also from the old main. It merges by itself.
    cyd.tgit("switch", "-c", "story-c")
    head_c = cyd.commit(WITH_C, "Story C")
    cyd.tgit("push", "-u", "origin", "story-c")
    shown = open_pull(cyd, "story-c", "Story C")
    assert (shown["merge"], shown["behind"]) == ("clean", 5)
    approve(ada, 3, head_c)
    last = merge(cyd, 3, head_c)["commit"]

    # What everybody gets, and what real Git says about it
    cyd.tgit("switch", "main")
    cyd.tgit("pull")
    assert cyd.read() == FINAL == shop_py({**RESOLVED, 25: b"line 25 from story C"})
    assert cyd.rev("HEAD") == tip(ada, "main") == last
    assert cyd.git("fsck", "--strict") == b""
    log = cyd.git("log", "--first-parent", "--format=%s|%an", "main").decode().splitlines()
    assert log == ["Merge pull request #3 from story-c|cyd", "Merge pull request #2 from story-b|bob",
                   "Merge pull request #1 from story-a|ada", "Start|ada"]
    with server.pool.connection() as conn:
        repo = db.find_repo(conn, "ada", "shop")
    assert run_git("fsck", "--strict", cwd=server.storage.folder(repo.id)) == b""
    assert [p["state"] for p in ask(ada, "GET", "/pulls?state=all")["pulls"]] == ["merged"] * 3
