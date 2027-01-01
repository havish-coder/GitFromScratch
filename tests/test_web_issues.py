"""M9: the pages of issues, and `#12` as a link (m9-issues.md, sections 4 and 6)."""

import re

import pytest

from pull_helpers import Team, plain
from test_web_account import assert_redirect, assert_to_login, fields, forms, post
from test_web_pages import check_page, links, tree, words
from test_web_pulls import page, send

pytest_plugins = ["forge_fixtures"]

SHOP = "/ada/shop"
LIST = SHOP + "/issues"
NEW = LIST + "/new"
ONE = LIST + "/1"
RLO = "\u202e"
EVIL = f'"><zq onload=x></zq><script>zq()</script>\x1b[2J{RLO}evil'


@pytest.fixture
def team(site, make_shop):
    return Team(make_shop(site))


def write(team, title="A bug", body="", who="rita"):
    return team.ok(who, "POST", "/issues", {"title": title, "body": body})["number"]


def say(team, body, number=1, who="bob"):
    return team.ok(who, "POST", f"/issues/{number}/comments", {"body": body})


def request(team, body="", source="story-a", title="Story A"):
    """(its number, its head) of a new pull request by bob."""
    head = team.branch(source, {"f": plain(l2=b"work"), "g": b"g\n"})
    return team.open(source, title=title, body=body)["number"], head


def urls(reply, at=ONE):
    return [url for _, url in links(reply, at)]


def mentions(reply, at=ONE):
    """{"#1": address} of the links that are just a number, inside the texts."""
    return {node.text().strip(): url for pre in tree(reply).all("pre") for node in pre.all("a")
            for found, url in links(reply, at) if found.attrs == node.attrs}


# --- the list and the form ---------------------------------------------------------


def test_the_tab_stands_between_history_and_pull_requests(team):
    for who in ("rita", "ada"):
        order = urls(page(team, who, SHOP), SHOP)
        place = order.index(LIST)
        assert (order[place - 1], order[place + 1]) == (SHOP + "/history", SHOP + "/pulls")
        for path in (LIST, NEW):
            here = [url for node, url in links(page(team, who, path), path)
                    if node.attrs.get("aria-current") == "page"]
            assert here[0] == LIST


def test_the_list(team):
    assert "no open issues" in words(page(team, "rita", LIST))
    write(team, "First")
    write(team, "Second", who="bob")
    team.ok("bob", "POST", "/issues/1/close")
    reply = page(team, "rita", LIST)
    text = words(reply)
    assert "Second" in text and "bob" in text and "#2" in text and "First" not in text
    assert LIST + "/2" in urls(reply, LIST) and NEW in urls(reply, LIST)
    for state, there in [("open", ["Second"]), ("closed", ["First"]), ("all", ["Second", "First"])]:
        path = f"{LIST}?state={state}"
        assert path in urls(reply, LIST)
        assert re.findall("First|Second", words(page(team, "rita", path))) == there
    for bad in ["state=merged", "before=x", "before=0", "state=%FF"]:
        page(team, "rita", f"{LIST}?{bad}", 404)


def test_the_list_goes_on(team, monkeypatch):
    from forge import issues

    monkeypatch.setattr(issues, "PAGE", 2)
    for n in range(5):
        write(team, f"Title{n}")
    team.ok("bob", "POST", "/issues/3/close")
    at, seen = LIST + "?state=all", []
    while at:
        reply = page(team, "rita", at)
        seen += re.findall(r"Title\d", words(reply))
        at = next((u for node, u in links(reply, at) if "Older" in node.text()), None)
    assert seen == ["Title4", "Title3", "Title2", "Title1", "Title0"]


def test_a_reader_writes_one(team):
    reply = send(team, "rita", NEW, NEW, title="A bug", body="It says\r\n\tno")
    assert_redirect(reply, ONE)
    assert team.ok("rita", "GET", "/issues/1")["body"] == "It says\n\tno"
    refused = check_page(send(team, "rita", NEW, NEW, title=" x" * 101, body="keep <me>"), 422)
    [form] = forms(refused, NEW, NEW)
    assert set(fields(form)) == {"title", "body"}
    assert "keep <me>" in form.text() and "title" in words(refused)
    assert LIST + "/2" not in urls(page(team, "rita", LIST), LIST)


# --- one issue ---------------------------------------------------------------------


def test_what_an_issue_shows(team):
    write(team, body="Why:\n\tbecause")
    say(team, "I'll take it")
    team.ok("bob", "POST", "/issues/1/close")
    team.ok("rita", "POST", "/issues/1/reopen")
    reply = page(team, "rita", ONE)
    text = words(reply)
    order = [text.index(part) for part in (
        "A bug", "#1", "open", "rita opened this", "Why:", "bob commented", "I'll take it", "bob closed it",
        "rita opened it again")]
    assert order == sorted(order), text
    assert any("Why:\n\tbecause" in pre.text() for pre in tree(reply).all("pre"))


def test_each_person_gets_the_buttons_they_may_use(team):
    write(team, who="rita")
    write(team, who="bob")

    def ends(who, number):
        at = f"{LIST}/{number}"
        return {form.attrs["action"].rsplit("/", 1)[1] for form in forms(page(team, who, at))
                if at in form.attrs["action"]}

    assert ends("rita", 1) == ends("bob", 1) == ends("bob", 2) == {"comments", "close"}
    assert ends("rita", 2) == {"comments"}
    team.ok("bob", "POST", "/issues/2/close")
    assert ends("bob", 2) == {"comments", "reopen"} and ends("rita", 2) == {"comments"}


def test_the_buttons(team):
    write(team)
    assert_redirect(send(team, "rita", ONE + "/close", ONE), ONE)
    assert team.ok("rita", "GET", "/issues/1")["state"] == "closed"
    late = check_page(post(team.server, ONE + "/close", {}, team.token["bob"]), 409)
    assert "already closed" in words(late)
    assert_redirect(send(team, "bob", ONE + "/reopen", ONE), ONE)
    late = check_page(post(team.server, ONE + "/reopen", {}, team.token["bob"]), 409)
    assert "already open" in words(late)
    assert_redirect(send(team, "rita", ONE + "/comments", ONE, body="a\r\nb"), ONE)
    assert team.ok("rita", "GET", "/issues/1")["notes"][-1]["body"] == "a\nb"
    empty = check_page(send(team, "rita", ONE + "/comments", ONE, body=" \n"), 422)
    assert "write something first" in words(empty)
    long = check_page(send(team, "rita", ONE + "/comments", ONE, body="y" * 65537), 422)
    assert "y" * 65537 in long.body.decode()  # what was typed isn't lost


def test_who_is_kept_out(team):
    write(team, who="bob")
    for path in (LIST, NEW, ONE):
        assert_to_login(see_raw(team, path), path)
        page(team, "sam", path, 404)
    for path in (NEW, ONE + "/comments", ONE + "/close", ONE + "/reopen"):
        assert_to_login(post(team.server, path, {}))
        check_page(post(team.server, path, {}, team.token["sam"]), 404)
        check_page(post(team.server, path, {}, team.token["bob"], origin=None), 403)
    check_page(post(team.server, ONE + "/close", {}, team.token["rita"]), 403)
    assert team.ok("rita", "GET", "/issues/1")["state"] == "open"


def see_raw(team, path):
    return team.server.request("GET", path)


@pytest.mark.parametrize("number", ["2", "0", "x", "01", "9" * 30])
def test_an_unknown_number_is_404(team, number):
    write(team)
    page(team, "rita", f"{LIST}/{number}", 404)
    check_page(post(team.server, f"{LIST}/{number}/close", {}, team.token["bob"]), 404)


def test_older_entries_are_said_to_be_left_out(team, monkeypatch):
    from forge import issues

    monkeypatch.setattr(issues, "NOTES", 1)
    write(team)
    say(team, "older")
    assert "not listed" not in words(page(team, "rita", ONE))
    say(team, "newer")
    text = words(page(team, "rita", ONE))
    assert "newer" in text and "older" not in text and "not listed" in text


# --- issues and pull requests see each other ------------------------------------------


def test_the_way_from_one_to_the_other(team):
    write(team, "First")
    write(team, "Second")
    number, head = request(team, "fixes #1")
    pull = f"{SHOP}/pulls/{number}"
    text = words(page(team, "rita", pull))
    assert "Merging this closes" in text and "First" in text and "Second" not in text
    assert ONE in urls(page(team, "rita", pull), pull)
    reply = page(team, "rita", ONE)
    assert pull in urls(reply) and "Story A" in words(reply)
    assert pull not in urls(page(team, "rita", LIST + "/2"), LIST + "/2")
    assert team.merge(head, number).status == 200
    text = words(page(team, "rita", pull))
    assert "Merging this closes" not in text and "First" in text
    reply = page(team, "rita", ONE)
    assert f"bob closed it with #{number}" in words(reply)
    assert "Fixes #12" in words(page(team, "bob", SHOP + "/pulls/new"))


def test_a_number_in_a_text_is_a_link_if_it_exists(team):
    write(team, body="see #1, #2 and #3; not #9, a#1, #1a, #01 or &#1;")
    number, head = request(team, "about #1")
    assert number == 2
    team.ok("bob", "POST", "/pulls/2/comments", {
        "commit": head, "body": "(#1)", "path": None, "side": None, "line": None})
    team.ok("bob", "POST", "/pulls/2/comments", {
        "commit": head, "body": "line #1", "path": "f", "side": "new", "line": 3})
    team.review("dan", "approve", head, 2, "good, #2")
    write(team, "Third")
    say(team, "like #3")
    pull = SHOP + "/pulls/2"
    reply = page(team, "rita", ONE)
    assert mentions(reply) == {"#1": ONE, "#2": pull, "#3": LIST + "/3"}
    first = next(pre for pre in tree(reply).all("pre"))
    assert [a.text() for a in first.all("a")] == ["#1", "#2", "#3", "#1"]  # the last: &#1;
    assert "".join(first.text().split()) == "see#1,#2and#3;not#9,a#1,#1a,#01or&#1;"
    assert mentions(page(team, "rita", pull), pull) == {"#1": ONE, "#2": pull}
    assert mentions(page(team, "rita", pull + "/changes"), pull) == {"#1": ONE}


def test_a_number_never_leads_to_another_repo(team):
    from forge import db, issues_db

    with team.pool.connection() as conn:
        ada = db.find_user(conn, "ada")[0]
        other = db.add_repo(conn, ada.id, "other")
        for _ in range(5):
            issues_db.add_issue(conn, other.id, ada.id, "secret", "")
    write(team, body="#5")
    assert mentions(page(team, "rita", ONE)) == {}


def test_hostile_texts_are_only_texts(team):
    write(team, title="<zq>&amp;" + '"', body=EVIL.replace("\x1b", "") + " #1<zq>#1")
    say(team, '<a href="//evil">#1</a>')
    request(team, "fixes #1", title="<zq>pull")
    for path in (LIST, ONE, SHOP + "/pulls/2"):
        text = words(page(team, "rita", path))  # check_page looks for <zq> and other hosts
        assert "<zq>&amp;" in text
    assert '<a href="//evil">' in words(page(team, "rita", ONE))
    assert RLO not in page(team, "rita", ONE).body.decode()


def test_the_pages_need_one_connection_at_a_time(make_site, small_pool, make_shop):
    team = Team(make_shop(make_site(small_pool)))
    write(team, body="#1")
    for path in (LIST, NEW, ONE):
        page(team, "rita", path)
    assert_redirect(send(team, "rita", ONE + "/close", ONE), ONE)
