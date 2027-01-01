"""M9 acceptance: the life of an issue, with the real `tgit`, a real server and its pages.

A reader reports a bug. The fix runs into a conflict, which is no issue and closes none. The
merge closes the bug, it comes back, and a second pull request closes it again.
"""

from test_story import BASE, WITH_A, WITH_AB, WITH_B, Person, shop_py
from test_web_pages import see, words

pytest_plugins = ["forge_fixtures"]

SHOP = "/api/repos/ada/shop"


def test_the_life_of_an_issue(site, tmp_path):
    people = ada, bob, cyd = [Person(tmp_path, name, site) for name in ("ada", "bob", "cyd")]
    for person in people:
        person.sign_up()
        person.login()
    tokens = {person.name: person.token() for person in people}

    def ask(who, method, path, json=None, status=200):
        return who.api(method, SHOP + path, json, tokens[who.name], status).json

    def open_pull(who, source, title, body=""):
        return ask(who, "POST", "/pulls", {"source": source, "title": title, "body": body}, 201)

    def merge(who, number, head, status=200):
        return ask(who, "POST", f"/pulls/{number}/merge", {"head": head}, status)

    def state(number):
        return ask(cyd, "GET", f"/issues/{number}")["state"]

    def text(path):
        return words(see(site, "/ada/shop" + path, tokens["cyd"]))

    ada.api("POST", "/api/repos", {"name": "shop"}, tokens["ada"], 201)
    ask(ada, "PUT", "/collaborators/bob", {"role": "write"}, 204)
    ask(ada, "PUT", "/collaborators/cyd", {"role": "read"}, 204)
    ada.clone()
    ada.commit(BASE, "Start")
    ada.tgit("push", "-u", "origin", "main")
    bob.clone()

    # cyd can only read, and that is enough to report a bug.
    bug = ask(cyd, "POST", "/issues", {"title": "Wrong price", "body": "Look at line 9."}, 201)
    assert (bug["number"], bug["state"]) == (1, "open")
    ask(bob, "POST", "/issues/1/comments", {"body": "I'll take it"}, 201)

    # Meanwhile ada changes the same lines, in a pull request without an issue.
    ada.tgit("switch", "-c", "story-a")
    head = ada.commit(WITH_A, "Story A")
    ada.tgit("push", "-u", "origin", "story-a")
    assert open_pull(ada, "story-a", "Story A, see #1")["number"] == 2  # one row of numbers
    merge(ada, 2, head)
    assert state(1) == "open", "only named, not fixed"

    # bob's fix conflicts. That blocks the merge, but makes no issue and closes none.
    bob.tgit("switch", "-c", "fix-price")
    head = bob.commit(WITH_B, "Read the price right")
    bob.tgit("push", "-u", "origin", "fix-price")
    shown = open_pull(bob, "fix-price", "Read the price right", "Fixes #1")
    assert (shown["number"], shown["merge"]) == (3, "conflicts")
    assert shown["fixes"] == [{"number": 1, "title": "Wrong price", "state": "open"}]
    assert merge(bob, 3, head, 409)["reason"] == "conflicts"
    assert [one["number"] for one in ask(cyd, "GET", "/issues?state=all")["issues"]] == [1]
    assert state(1) == "open"

    # He fixes it by hand. The page says what the merge will close, and the merge closes it.
    bob.tgit("fetch")
    bob.tgit("merge", "origin/main", code=1)
    head = bob.commit(WITH_AB, "Merge main into fix-price")
    bob.tgit("push")
    assert "Merging this closes #1 Wrong price" in text("/pulls/3")
    merge(bob, 3, head)
    assert state(1) == "closed" and "bob closed it with #3" in text("/issues/1")
    assert "There are no open issues here." in text("/issues")

    # The bug is back. cyd wrote the issue, so cyd may open it again.
    ask(cyd, "POST", "/issues/1/reopen", None, 204)
    bob.tgit("switch", "main")
    bob.tgit("pull")
    bob.tgit("switch", "-c", "fix-again")
    head = bob.commit(shop_py({9: b"now really right"}), "Once more")
    bob.tgit("push", "-u", "origin", "fix-again")
    assert open_pull(bob, "fix-again", "Once more, fixes #1")["number"] == 4
    merge(ada, 4, head)
    notes = ask(cyd, "GET", "/issues/1")["notes"]
    assert [(note["user"], note["kind"], note["pull"]) for note in notes] == [
        ("bob", "comment", None), ("bob", "close", 3), ("cyd", "reopen", None),
        ("ada", "close", 4)]
    assert [pull["number"] for pull in ask(cyd, "GET", "/issues/1")["pulls"]] == [4, 3]
