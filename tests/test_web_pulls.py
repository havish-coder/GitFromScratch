"""M6 pages, part 2: pull requests (m6-web.md, section 5).

Pages are checked by meaning: status, links, forms and words. The forms are sent as they stand
on the page, hidden fields included, as a browser would.
"""

import re
from urllib.parse import urlencode

import pytest

from pull_helpers import Team, plain
from test_web_account import assert_redirect, assert_to_login, choices, fields, forms, post
from test_web_pages import address, check_page, links, see, tree, words

pytest_plugins = ["forge_fixtures"]

SHOP = "/ada/shop"
ONE = SHOP + "/pulls/1"
WORK = {"f": plain(l2=b"work"), "g": b"g\n"}


@pytest.fixture
def team(site, make_shop):
    return Team(make_shop(site))


@pytest.fixture
def head(team):
    oid = team.branch("story-a", WORK, message="The work")
    team.open(body="Why:\n\tbecause")
    return oid


def page(team, who, path=ONE, status=200):
    return see(team.server, path, team.token[who], status)


def form_for(reply, path, at=ONE):
    found = forms(reply, path, at)
    return found[0] if found else None


def values(form):
    """What a browser sends if nobody touches the form."""
    sent = {}
    for node in form.walk():
        name = node.attrs.get("name")
        if not name:
            continue
        if node.tag == "input":
            if node.attrs.get("type") != "checkbox" or "checked" in node.attrs:
                sent[name] = node.attrs.get("value", "on")
        elif node.tag == "textarea":
            sent[name] = "".join(c for c in node.children if isinstance(c, str))
        elif node.tag == "select":
            options = node.all("option")
            chosen = [o for o in options if "selected" in o.attrs] or options[:1]
            sent[name] = chosen[0].attrs["value"] if chosen else ""
    return sent


def send(team, who, path, at=ONE, **typed):
    """Open `at`, fill in the form that posts to `path`, and send it."""
    form = form_for(page(team, who, at), path, at)
    assert form, f"{who} has no form for {path}"
    return post(team.server, path, values(form) | typed, team.token[who])


# --- the list and the form for a new one --------------------------------------------


def test_the_list_and_its_tab(team, head):
    reply = page(team, "rita", SHOP)
    assert SHOP + "/pulls" in [url for _, url in links(reply, SHOP)]
    reply = page(team, "rita", SHOP + "/pulls")
    text = words(reply)
    assert "Story A" in text and "bob" in text and "story-a" in text
    urls = [url for _, url in links(reply, SHOP + "/pulls")]
    assert ONE in urls and SHOP + "/pulls/new" not in urls  # a reader opens none
    assert SHOP + "/pulls/new" in [u for _, u in links(page(team, "bob", SHOP + "/pulls"), SHOP)]
    for state, there in [("merged", False), ("closed", False), ("all", True)]:
        path = f"{SHOP}/pulls?state={state}"
        assert path in urls
        assert ("Story A" in words(page(team, "rita", path))) == there
    for bad in ["state=x", "before=x", "before=0", "state=%FF"]:
        page(team, "rita", f"{SHOP}/pulls?{bad}", 404)


def test_the_list_goes_on(team, head, monkeypatch):
    from forge import pulls

    monkeypatch.setattr(pulls, "PAGE", 2)
    for n in range(4):
        team.branch(f"s{n}", WORK)
        team.open(f"s{n}", title=f"Title{n}")
    team.ok("bob", "POST", "/pulls/2/close")  # so that state=all and state=open differ
    at, seen = SHOP + "/pulls?state=all", []
    while at:
        reply = page(team, "rita", at)
        seen += re.findall(r"Title\d|Story A", words(reply))
        at = next((u for node, u in links(reply, at) if "Older" in node.text()), None)
    assert seen == ["Title3", "Title2", "Title1", "Title0", "Story A"]


def test_opening_one(team):
    at = SHOP + "/pulls/new"
    assert "push" in words(page(team, "bob", at))  # no other branch yet: how to get one
    assert not forms(page(team, "bob", at), at, at)
    team.branch("story-a", WORK)
    reply = page(team, "bob", at)
    form = form_for(reply, at, at)
    assert choices(form, "source") == {"story-a"}  # not main
    reply = post(team.server, at, {
        "source": "story-a", "title": "Story A", "body": "one\r\ntwo"}, team.token["bob"])
    assert_redirect(reply, ONE)
    assert team.show()["body"] == "one\ntwo"

    again = post(team.server, at, {
        "source": "story-a", "title": "My title", "body": "my text"}, team.token["bob"])
    check_page(again, 409)
    assert values(form_for(again, at, at)) == {
        "source": "story-a", "title": "My title", "body": "my text"}
    assert "already" in words(again)
    empty = post(team.server, at, {"source": "story-a", "title": ""}, team.token["bob"])
    check_page(empty, 422)
    assert "title" in words(empty)
    page(team, "rita", at, 403)


# --- one pull request ---------------------------------------------------------------


def test_what_a_pull_request_shows(team, head):
    reply = page(team, "rita")
    text = words(reply)
    for word in ["Story A", "#1", "bob", "story-a", "main", "The work", "because", "open"]:
        assert word in text, word
    urls = [url for _, url in links(reply, ONE)]
    assert f"{SHOP}/commits/{head}" in urls and ONE + "/changes" in urls
    page(team, "rita", f"{SHOP}/commits/{head}")


@pytest.mark.parametrize("path", ["/pulls/2", "/pulls/x", "/pulls/01", "/pulls/2/changes",
                                  "/pulls/" + "9" * 40, "/pulls/%D9%A1"])
def test_an_unknown_number_is_404(team, head, path):
    page(team, "rita", SHOP + path, 404)


def test_each_person_gets_the_forms_they_may_use(team, head):
    paths = [ONE + "/" + end for end in ("comments", "reviews", "merge", "close")]
    for who, wanted in [("rita", "1000"), ("dan", "1111"), ("bob", "1011")]:
        reply = page(team, who)
        assert "".join(str(int(bool(forms(reply, path, ONE)))) for path in paths) == wanted, who


def test_who_is_kept_out(team, head):
    gets = ["/pulls", "/pulls/new", "/pulls/1", "/pulls/1/changes", "/rules"]
    posts = ["/pulls/new", "/pulls/1/comments", "/pulls/1/reviews", "/pulls/1/merge",
             "/pulls/1/close", "/rules"]
    for path in gets:
        assert_to_login(team.server.request("GET", SHOP + path), SHOP + path)
        page(team, "sam", SHOP + path, 404)
    for path in posts:
        assert_to_login(post(team.server, SHOP + path))
        check_page(post(team.server, SHOP + path, token=team.token["ada"], origin=None), 403)
        check_page(post(team.server, SHOP + path, token=team.token["sam"]), 404)
    for path in ["/pulls/new", "/pulls/1/reviews", "/pulls/1/merge", "/rules", "/pulls/1/close"]:
        check_page(post(team.server, SHOP + path, {"head": head}, team.token["rita"]), 403)
    page(team, "bob", SHOP + "/rules", 403)
    assert team.show()["state"] == "open"


def test_a_merge(team, head):
    assert_redirect(send(team, "bob", ONE + "/merge"), ONE)
    made = team.shop.branches()["main"]
    assert made != team.main
    reply = page(team, "dan")
    assert "merged" in words(reply)
    assert f"{SHOP}/commits/{made}" in [url for _, url in links(reply, ONE)]
    for end, there in [("merge", 0), ("close", 0), ("reviews", 0), ("comments", 1)]:
        assert bool(forms(reply, f"{ONE}/{end}", ONE)) == bool(there), end
    again = check_page(post(team.server, ONE + "/merge", {"head": head}, team.token["bob"]), 409)
    assert "merged or closed" in words(again)


def test_a_close(team, head):
    assert_redirect(send(team, "bob", ONE + "/close"), ONE)
    assert team.show()["state"] == "closed" and "closed" in words(page(team, "rita"))
    team.pushed(team.shop.push(None, head, "story-a"))
    reply = page(team, "rita")  # its commits are on no branch now: no links to 404 pages
    assert "The work" in words(reply)
    assert f"{SHOP}/commits/{head}" not in [url for _, url in links(reply, ONE)]


def test_the_page_says_what_is_missing(team, head):
    team.on_main({"f": plain(l15=b"m"), "g": b"g\n"})
    team.protect(2, ["tests", "lint"], up_to_date=True)
    team.review("dan", "approve", head)
    team.review("amy", "request changes", head, body="please not")
    reply = page(team, "bob")
    text = words(reply)
    assert not forms(reply, ONE + "/merge", ONE)
    for word in ["1 of 2", "amy", "please not", "tests", "lint", "1 commit"]:
        assert word in text, word
    refused = post(team.server, ONE + "/merge", {"head": head}, team.token["bob"])
    check_page(refused, 409)


def test_conflicts_name_the_files_and_the_way_out(team, head):
    team.on_main({"f": plain(l2=b"main"), "g": b"g\n"})
    reply = page(team, "bob")
    text = words(reply)
    assert not forms(reply, ONE + "/merge", ONE)
    assert "tgit merge origin/main" in text and "tgit switch story-a" in text
    assert "f" in [node.text().strip() for node in tree(reply).all("li")]


def test_a_gone_source_and_no_common_history(team, head):
    team.pushed(team.shop.push(None, head, "story-a"))
    assert "deleted" in words(page(team, "bob"))
    assert not forms(page(team, "bob"), ONE + "/comments", ONE)
    page(team, "bob", ONE + "/changes")
    lone = team.shop.commit({"f": b"lone\n"})
    team.pushed(team.shop.push(lone, None, "story-a"))
    assert "can't merge" in words(page(team, "bob"))
    page(team, "bob", ONE + "/changes")


# --- reviews and comments -----------------------------------------------------------


def test_a_review(team, head):
    team.protect(1)
    assert "0 of 1" in words(page(team, "bob"))
    form = form_for(page(team, "dan"), ONE + "/reviews")
    assert choices(form, "verdict") == {"approve", "request changes", "withdraw"}
    assert_redirect(send(team, "dan", ONE + "/reviews", verdict="approve", body="good\r\none"), ONE)
    assert team.show()["reviews"][0]["body"] == "good\none"
    assert forms(page(team, "bob"), ONE + "/merge", ONE)
    team.branch("story-a", {**WORK, "n": b"n\n"}, head, old=head)
    text = words(page(team, "bob"))
    assert "0 of 1" in text and "older commit" in text
    empty = send(team, "dan", ONE + "/reviews", verdict="request changes", body=" ")
    check_page(empty, 422)
    check_page(send(team, "dan", ONE + "/reviews", verdict="nonsense"), 422)


@pytest.mark.parametrize("action, typed", [
    ("reviews", {"verdict": "approve", "body": "my words"}), ("comments", {"body": "my words"}),
    ("merge", {}),
])
def test_a_branch_that_moved_since_the_page_was_opened(team, head, action, typed):
    """Nobody approves or merges commits that weren't on their page."""
    sent = values(form_for(page(team, "dan"), f"{ONE}/{action}")) | typed
    second = team.branch("story-a", {**WORK, "n": b"n\n"}, head, old=head, message="Sneaked in")
    reply = post(team.server, f"{ONE}/{action}", sent, team.token["dan"])
    check_page(reply, 409)
    text = words(reply)
    assert "moved" in text and "Sneaked in" in text
    if typed:
        kept = values(form_for(reply, f"{ONE}/{action}"))
        assert kept["body"] == "my words" and kept["commit"] == second
    shown = team.show()
    assert (shown["state"], shown["reviews"]) == ("open", [])


def test_a_comment_on_the_whole(team, head):
    assert_redirect(send(team, "rita", ONE + "/comments", body="hello\r\n  there"), ONE)
    assert "hello" in words(page(team, "bob"))
    check_page(send(team, "rita", ONE + "/comments", body=" \r\n"), 422)
    check_page(send(team, "rita", ONE + "/comments", body="x\x00"), 422)
    big = "\u00e9" * (32 * 1024)  # 64 KiB of text, 192 KiB on its way here
    assert_redirect(send(team, "rita", ONE + "/comments", body=big), ONE)
    check_page(send(team, "rita", ONE + "/comments", body=big + "x"), 422)
    check_page(send(team, "rita", ONE + "/comments", body=big * 2), 413)
    assert len(team.ok("rita", "GET", "/pulls/1/comments")["comments"]) == 2


def test_a_comment_on_a_line(team, head):
    at = ONE + "/changes"
    reply = page(team, "rita", at)
    assert not forms(reply, ONE + "/comments", at)
    opened = [url for _, url in links(reply, at) if "side=" in url]
    assert any("side=old" in url for url in opened)
    line = next(url for url in opened if "side=new" in url and "line=3" in url)
    form = form_for(page(team, "rita", line), ONE + "/comments", line)
    sent = values(form)
    assert (sent["path"], sent["side"], sent["line"], sent["commit"]) == ("f", "new", "3", head)
    reply = post(team.server, ONE + "/comments", sent | {"body": "why this?"}, team.token["rita"])
    assert reply.status == 303 and reply.headers["location"].split("#")[0] == at
    reply = page(team, "bob", at)
    assert words(reply).index("work") < words(reply).index("why this?") < words(
        reply).index("line 3")
    talk = page(team, "bob")
    assert "why this?" in words(talk) and "outdated" not in words(talk)

    refused = post(team.server, ONE + "/comments", sent | {"body": ""}, team.token["rita"])
    check_page(refused, 422)
    assert form_for(refused, ONE + "/comments", at)
    for bad in [{"line": "99"}, {"line": "x"}, {"side": "left"}, {"path": "g"}, {"line": ""},
                {"line": "9" * 5000}]:
        check_page(post(team.server, ONE + "/comments", sent | {"body": "x"} | bad,
                        team.token["rita"]), 422)

    team.branch("story-a", {**WORK, "n": b"n\n"}, head, old=head)
    assert "why this?" not in words(page(team, "bob", at))
    assert "outdated" in words(page(team, "bob"))


def test_the_changes_are_from_the_merge_base(team, head):
    team.on_main({"f": plain(l15=b"only on main"), "g": b"g\n"})
    text = words(page(team, "rita", ONE + "/changes"))
    assert "work" in text and "only on main" not in text
    for bad in ["?side=new&line=3", "?path=f&side=new&line=x", "?path=f&side=x&line=1",
                "?path=nowhere&side=new&line=1", "?path=%FF&side=new&line=1"]:
        page(team, "rita", ONE + "/changes" + bad)  # no form, and no fault


def test_a_binary_and_an_odd_name_in_the_changes(team):
    team.branch("story-a", {"f": plain(), "g": b"\0bin", "a &#%+'\u202e.txt": b"x\n"})
    team.open()
    reply = page(team, "rita", ONE + "/changes")
    text = words(reply)
    assert "Binary file" in text and "\\u202e" in text and "\u202e" not in text
    line = next(url for _, url in links(reply, ONE + "/changes") if "side=new" in url)
    sent = values(form_for(page(team, "rita", line), ONE + "/comments", line))
    assert sent["path"] == "a &#%+'\u202e.txt"
    assert post(team.server, ONE + "/comments", sent | {"body": "odd"},
                team.token["rita"]).status == 303
    assert "odd" in words(page(team, "rita", ONE + "/changes"))
    page(team, "rita")


def test_hostile_texts_are_only_texts(team):
    bad = "<zq onzq=1>{{ 7*7 }}\u202e"
    team.branch("story-a", WORK, message=bad)
    team.open(title=bad, body=bad + "\n</textarea><script>")
    head = team.show()["head"]
    team.ok("rita", "POST", "/pulls/1/comments", {
        "commit": head, "body": bad, "path": None, "side": None, "line": None})
    team.review("dan", "request changes", head, body=bad)
    team.protect(0, ["<zq>"])
    for path in [ONE, ONE + "/changes", SHOP + "/pulls"]:
        text = words(page(team, "ada", path))
        assert "49" not in text.replace(head, "") or path != SHOP + "/pulls"
        assert "\u202e" not in text and "<zq onzq=1>{{ 7*7 }}\\u202e" in text
    page(team, "ada", SHOP + "/rules")


# --- the rules for main -------------------------------------------------------------


def test_the_rules(team):
    at = SHOP + "/rules"
    assert at in [url for _, url in links(page(team, "ada", SHOP), SHOP)]
    assert at not in [url for _, url in links(page(team, "bob", SHOP), SHOP)]
    form = form_for(page(team, "amy", at), at, at)
    assert set(fields(form)) >= {"protect", "approvals", "checks", "up_to_date"}
    assert "protect" not in values(form)  # off

    def save(status=303, **sent):
        reply = post(team.server, at, sent, team.token["amy"])
        assert reply.status == status, reply.body[-1500:]
        return reply

    assert_redirect(save(protect="on", approvals="2", checks=" tests \r\n\r\nlint\r\n",
                         up_to_date="on"), at)
    assert team.ok("rita", "GET", "/protection")["protection"] == {
        "approvals": 2, "checks": ["tests", "lint"], "up_to_date": True}
    shown = values(form_for(page(team, "amy", at), at, at))
    assert (shown["protect"], shown["approvals"], shown["up_to_date"]) == ("on", "2", "on")
    assert shown["checks"].split() == ["tests", "lint"]

    for bad in [{"approvals": "11"}, {"approvals": "x"}, {"approvals": ""},
                {"approvals": "9" * 5000}, {"approvals": "1", "checks": "a\na"}]:
        check_page(save(422, protect="on", **bad), 422)
    assert team.ok("rita", "GET", "/protection")["protection"]["approvals"] == 2
    save(approvals="2")  # protect isn't ticked: off
    assert team.ok("rita", "GET", "/protection") == {"protection": None}


def test_rules_need_a_main(site, make_shop):
    shop = make_shop(site)
    reply = post(site, SHOP + "/rules", {"protect": "on", "approvals": "1"}, shop.ada)
    check_page(reply, 409)
    assert "push" in words(reply)
    see(site, SHOP + "/pulls", shop.ada)
    see(site, SHOP + "/pulls/new", shop.ada)


def test_the_pages_need_one_connection_at_a_time(make_site, small_pool, make_shop):
    team = Team(make_shop(make_site(small_pool)))
    team.branch("story-a", WORK)
    team.open()
    send(team, "dan", ONE + "/reviews", verdict="approve")
    page(team, "dan", ONE + "/changes")
    page(team, "ada", SHOP + "/rules")
    assert_redirect(send(team, "bob", ONE + "/merge"), ONE)


def test_the_query_is_read_as_bytes(team, head):
    path = ONE + "/changes?" + urlencode({"path": "f", "side": "new", "line": 3})
    assert address(ONE, path) == path
    assert form_for(page(team, "rita", path), ONE + "/comments", path)
