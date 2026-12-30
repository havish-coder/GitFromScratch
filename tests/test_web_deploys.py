"""M8: the pages of deployments (m8.md, section 7), checked by meaning as the others are."""

from urllib.parse import urlsplit

import pytest

from deploy_helpers import CONFIG, Shop, clean_deployers, commit_of, rules
from pull_helpers import Team
from run_helpers import CI, change, clean_runners, files, flow, rows, together, tx
from test_web_account import assert_redirect, assert_to_login, choices, fields, forms, post
from test_web_pages import check_page, links, see, words

pytest_plugins = ["forge_fixtures"]

SHOP = "/ada/shop"
PAGE = SHOP + "/deployments"
SETTINGS = PAGE + "/settings"
RLO = "\u202e"
EVIL = f'"><zq onload=x></zq><script>zq()</script>\x1b[2J{RLO}evil'
DEPLOY = b"image: tinyforge/job\nstart: run\nport: 8000\nsmoke: /\n"


class Deploys(Shop):
    """The Shop of the rules' tests, for the Team's repo, with its pages."""

    def __init__(self, team, automatic=False):
        self.team, self.pool, self.repo = team, team.pool, team.shop.id
        self.deployer = clean_deployers(self.pool)
        self.user = team.at("ada")[2].id
        self.do("turn", self.repo, True, automatic)

    def page(self, who="rita", path=PAGE, status=200):
        return see(self.team.server, path, self.team.token[who], status)

    def send(self, who, path, data=None, **options):
        return post(self.team.server, path, data or {}, self.team.token[who], **options)

    def one(self, stage, **which):
        return f"{PAGE}/{self.find(stage, **which)['id']}"

    def buttons(self, who, at=PAGE):
        """The ends of the addresses of all forms, e.g. {"approve", "prod/rollback"}."""
        found = {urlsplit(form.attrs["action"]).path for form in forms(self.page(who, at), None)}
        return {path.removeprefix(PAGE + "/").removeprefix(SHOP + "/environments/")
                for path in found if path != "/logout"}


@pytest.fixture
def team(site, make_shop):
    clean_runners(site.pool)
    clean_deployers(site.pool)
    return Team(make_shop(site))


@pytest.fixture
def deploys(team):
    return Deploys(team)


def urls(reply, at=PAGE):
    return [url for _, url in links(reply, at)]


def outside(reply):
    """The addresses of the apps that the page links to."""
    return [node.attrs["href"] for node, _ in links(reply, PAGE)
            if node.attrs["href"].startswith("http")]


# --- the overview ----------------------------------------------------------------------------


def test_the_tab_stands_after_actions_for_every_reader(team):
    for who in ("rita", "ada"):
        found = links(see(team.server, SHOP, team.token[who]), SHOP)
        order = [url for _, url in found]
        assert order.index(PAGE) == order.index(SHOP + "/runs") + 1
        assert found[order.index(PAGE)][0].text().strip() == "Deployments"
        here = [url for node, url in links(see(team.server, PAGE, team.token[who]), PAGE)
                if node.attrs.get("aria-current") == "page"]
        assert here == [PAGE]


def test_before_it_is_turned_on(team):
    for who in ("rita", "bob", "ada"):
        reply = see(team.server, PAGE, team.token[who])
        assert "off" in words(reply) and "refresh" not in reply.headers
        assert bool(forms(reply, SETTINGS, PAGE)) == (who == "ada")
        assert ".tinyforge/deploy.yml" in words(reply)


def test_what_runs_where(deploys):
    deploys.deploy(1)
    deploys.release(2)
    deploys.run_all()
    reply = deploys.page()
    text = words(reply)
    assert outside(reply) == [f"http://127.0.0.2:{port}/" for port in range(8001, 8005)]
    for part in ("dev Release 2", "qa Release 2", "uat Release 2", "prod Release 1"):
        assert part in text, (part, text)
    assert "Release 2 waits for an approval" in text
    assert commit_of(2)[:7] in text
    assert "refresh" not in reply.headers
    newest = [url for url in urls(reply) if url.startswith(PAGE + "/")]
    assert deploys.one("prod") in newest and deploys.one("build", number=1) in newest


def test_an_environment_without_a_release(deploys):
    reply = deploys.page()
    assert words(reply).count("nothing yet") == 4 and outside(reply) == []


def test_after_turning_off_what_runs_is_still_shown(deploys):
    deploys.deploy(1)
    deploys.do("turn", deploys.repo, False, False)
    reply = deploys.page("ada")
    assert len(outside(reply)) == 4 and "off" in words(reply)
    assert deploys.buttons("ada") == {"settings"}


def test_the_page_loads_again_only_while_something_happens(deploys):
    deploys.release(1)
    assert deploys.page().headers["refresh"] == "3"
    taken = deploys.take()
    build = deploys.one("build")
    assert deploys.page().headers["refresh"] == deploys.page(path=build).headers["refresh"] == "3"
    deploys.finish(taken)
    assert "refresh" not in deploys.page(path=build).headers
    deploys.run_all()
    assert deploys.find("prod")["state"] == "waiting"
    assert "refresh" not in deploys.page().headers
    assert "refresh" not in deploys.page(path=deploys.one("prod")).headers


def test_it_says_when_no_deployer_is_there(deploys):
    hint = "python -m deployer"
    assert hint not in words(deploys.page())  # nothing waits for one
    deploys.release(1)
    assert hint in words(deploys.page()) and hint in words(deploys.page(path=deploys.one("build")))
    change(deploys.pool, "UPDATE deployers SET seen = now() - interval '61 seconds'")
    assert hint in words(deploys.page())
    change(deploys.pool, "UPDATE deployers SET seen = now()")
    assert hint not in words(deploys.page())
    assert hint not in words(deploys.page(path=deploys.one("build")))
    deploys.run_all()  # now only an approval is missing, and that needs no deployer
    change(deploys.pool, "UPDATE deployers SET seen = now() - interval '61 seconds'")
    for path in (PAGE, deploys.one("prod"), deploys.one("build")):
        assert hint not in words(deploys.page(path=path)), path


def test_only_the_last_50_are_listed(deploys, monkeypatch):
    from forge import deploys as module

    assert module.LAST == 50
    monkeypatch.setattr(module, "LAST", 3)
    deploys.deploy(1)
    reply = deploys.page()
    listed = [url for node, url in links(reply, PAGE)
              if url.startswith(PAGE + "/") and ": " in node.text()]  # "Release 1: dev"
    every = [row["id"] for row in deploys.all()]
    assert listed == [f"{PAGE}/{number}" for number in every[:-4:-1]]


# --- why there is no release yet -----------------------------------------------------------------


def newest(deploys, workflow=flow("push"), deploy=DEPLOY):
    more = {} if deploy is None else {".tinyforge/deploy.yml": deploy}
    return deploys.team.on_main(files(workflow, **more))


def test_the_newest_commit_and_why_it_has_no_release_yet(deploys):
    """The engine doesn't run here, so each step is made by hand."""
    from forge import deploy_file, jobs_db, workflow
    from test_engine import run_one

    assert "this commit has no .tinyforge/deploy.yml" in words(deploys.page())
    commit = newest(deploys)
    text = words(deploys.page())
    assert commit[:7] in text and "its workflows are still running" in text
    change(deploys.pool, "DELETE FROM events")
    assert "no workflow ran for it" in words(deploys.page())
    made = workflow.read(flow("push"), "ci.yml")
    tx(deploys.pool, jobs_db.add_run, deploys.repo, "ci.yml", made, "push", "main", commit,
       deploys.user)
    run_one(deploys.pool, "failure")
    assert "a workflow failed" in words(deploys.page())
    change(deploys.pool, "UPDATE jobs SET state = 'success'")
    assert "becomes a release in a moment" in words(deploys.page())
    tx(deploys.pool, rules().add_release, deploys.repo, commit, deploy_file.read(DEPLOY))
    text = words(deploys.page())
    assert "is release 1" in text and "in a moment" not in text


def test_the_page_loads_again_while_the_newest_commit_is_on_its_way(deploys):
    from forge import jobs_db, workflow
    from test_engine import run_one

    assert "refresh" not in deploys.page().headers  # no deploy.yml
    commit = newest(deploys)
    assert deploys.page().headers["refresh"] == "3"  # still running
    change(deploys.pool, "DELETE FROM events")
    assert "refresh" not in deploys.page().headers  # no workflow ran
    made = workflow.read(flow("push"), "ci.yml")
    tx(deploys.pool, jobs_db.add_run, deploys.repo, "ci.yml", made, "push", "main", commit,
       deploys.user)
    assert deploys.page().headers["refresh"] == "3"
    run_one(deploys.pool)
    assert "in a moment" in words(deploys.page())
    assert deploys.page().headers["refresh"] == "3"
    change(deploys.pool, "UPDATE jobs SET state = 'failure'")
    assert "refresh" not in deploys.page().headers  # a workflow failed
    change(deploys.pool, "UPDATE jobs SET state = 'success'")
    deploys.do("turn", deploys.repo, False, False)
    assert "refresh" not in deploys.page().headers


def test_a_file_that_cannot_be_used_is_explained(deploys):
    from forge import deploy_file

    bad = b'image: tinyforge/job\n"<zq>\\e[2J": 1\n'
    commit = newest(deploys, deploy=bad)
    assert "can't be used" in words(deploys.page())  # already before it is a release
    with pytest.raises(deploy_file.BadDeployFile) as error:
        deploy_file.read(bad)
    tx(deploys.pool, rules().add_release, deploys.repo, commit, error.value)
    text = words(deploys.page())
    assert "can't be used" in text and "zq" in text
    commit = newest(deploys, deploy=bad + b"\n")
    tx(deploys.pool, rules().add_release, deploys.repo, commit, deploy_file.BadDeployFile(EVIL))
    assert "\\x1b[2J" in words(deploys.page())  # whatever the reader of the file lets through


def test_while_it_is_off_nobody_is_told_to_wait(deploys):
    newest(deploys)
    deploys.do("turn", deploys.repo, False, False)
    assert "still running" not in words(deploys.page())


# --- approving ----------------------------------------------------------------------------------


@pytest.fixture
def waiting(deploys):
    deploys.deploy(1)
    deploys.release(2)
    deploys.run_all()
    return deploys


def test_an_admin_approves_or_rejects(waiting):
    at = waiting.one("prod")
    number = at.rsplit("/", 1)[1]
    ends = {f"{number}/approve", f"{number}/reject"}
    for who in ("ada", "amy"):
        assert ends <= waiting.buttons(who) and waiting.buttons(who, at) == ends
    for who in ("bob", "rita"):
        assert not ends & (waiting.buttons(who) | waiting.buttons(who, at))
        assert "An admin of this repo decides" in words(waiting.page(who))
    assert_redirect(waiting.send("amy", at + "/approve"), PAGE)
    assert waiting.find("prod")["state"] == "queued"
    assert "approved by amy" in words(waiting.page(path=at))
    waiting.run_all()
    assert waiting.live("prod") == 2
    waiting.release(3)
    waiting.run_all()
    assert_redirect(waiting.send("ada", waiting.one("prod") + "/reject"), PAGE)
    text = words(waiting.page(path=waiting.one("prod")))
    assert "cancelled" in text and "rejected by ada" in text and "approved by" not in text


def test_what_was_replaced_meanwhile_is_not_approved(waiting):
    seen = waiting.one("prod")
    waiting.release(3)
    waiting.run_all()
    for end in ("approve", "reject"):
        reply = check_page(waiting.send("ada", f"{seen}/{end}"), 409)
        assert "doesn't wait" in words(reply) and "refresh" not in reply.headers
    assert waiting.find("prod", number=3)["state"] == "waiting"
    waiting.do("rollback", waiting.repo, "dev", 1, waiting.user)  # so it would load again
    reply = check_page(waiting.send("ada", f"{seen}/approve"), 409)
    assert "refresh" not in reply.headers


def test_no_approval_beside_a_queued_rollback(waiting):
    waiting.deploy(3)
    waiting.release(4)
    waiting.run_all()
    waiting.do("rollback", waiting.repo, "prod", 1, waiting.user)
    at = waiting.one("prod", state="waiting")
    assert not any("approve" in end for end in waiting.buttons("ada"))
    assert any("reject" in end for end in waiting.buttons("ada"))
    assert waiting.buttons("ada", at) == {at.rsplit("/", 1)[1] + "/reject"}
    check_page(waiting.send("ada", at + "/approve"), 409)


# --- rolling back ---------------------------------------------------------------------------------


def test_a_rollback_offers_what_ran_there_before(deploys):
    deploys.deploy(1, 2, 3)
    dev, prod = (f"{SHOP}/environments/{stage}/rollback" for stage in ("dev", "prod"))
    [form] = forms(deploys.page("bob"), dev, PAGE)
    assert choices(form, "release") == {"1", "2"} and "Roll back" in words(deploys.page("bob"))
    assert deploys.buttons("bob") == {f"{stage}/rollback" for stage in ("dev", "qa", "uat")}
    assert "prod/rollback" in deploys.buttons("ada") and deploys.buttons("rita") == set()
    check_page(deploys.send("bob", prod, {"release": "1"}), 403)
    assert_redirect(deploys.send("ada", prod, {"release": "1"}), PAGE)
    assert_redirect(deploys.send("bob", dev, {"release": "2"}), PAGE)
    assert [d["kind"] for d in deploys.all()[-2:]] == ["rollback", "rollback"]
    assert "rolled back by bob" in words(deploys.page(path=deploys.one("dev")))
    assert deploys.buttons("bob") == {"qa/rollback", "uat/rollback"}  # one is queued in dev
    reply = check_page(deploys.send("bob", dev, {"release": "1"}), 409)
    assert "running or queued" in words(reply)
    deploys.run_all()
    assert (deploys.live("prod"), deploys.live("dev")) == (1, 2)
    text = words(deploys.page())
    assert "dev Release 2" in text and "prod Release 1" in text


@pytest.mark.parametrize("stage, release, status", [
    ("dev", "2", 409), ("dev", "9", 409), ("dev", "x", 404), ("dev", "", 404), ("dev", "0", 404),
    ("build", "1", 404), ("test", "1", 404)])
def test_a_rollback_that_is_not_possible(deploys, stage, release, status):
    deploys.deploy(1, 2)
    count = len(deploys.all())
    path = f"{SHOP}/environments/{stage}/rollback"
    check_page(deploys.send("ada", path, {"release": release}), status)
    assert len(deploys.all()) == count


# --- one deployment -----------------------------------------------------------------------------------


def test_one_deployment_with_its_log_and_reason(deploys):
    deploys.release(1)
    taken = deploys.take()
    log = f"first\r\n\x1b[31mred\x1b[0m {EVIL}\nnot utf-8: ".encode() + b"\x00\xff\nlast\n"
    deploys.do("alive", taken.id, taken.key, log)
    deploys.finish(taken, "failure", f"no {EVIL}"[:200])
    reply = deploys.page(path=deploys.one("build"))  # check_page finds what isn't escaped
    text = words(reply)
    for part in ("Release 1", "build", "failure", "first", "red", "last", "<zq", "\\x00"):
        assert part in text, part
    assert "[31m" not in text and commit_of(1)[:7] in text


def test_the_commit_is_a_link_only_if_a_branch_has_it(deploys):
    base = deploys.team.base
    tx(deploys.pool, rules().add_release, deploys.repo, base, CONFIG)
    deploys.release(2)
    here, gone = (f"{SHOP}/commits/{commit}" for commit in (base, commit_of(2)))
    assert here in urls(deploys.page(path=deploys.one("build", number=1)))
    assert gone not in urls(deploys.page(path=deploys.one("build", number=2)))
    deploys.run_all()
    assert here in urls(deploys.page(path=deploys.one("build", number=1)))
    assert gone not in urls(deploys.page(path=deploys.one("build", number=2)))


def test_try_again(deploys):
    deploys.deploy(1)
    deploys.release(2)
    deploys.run()
    deploys.run("failure")
    failed = deploys.one("dev")
    number = failed.rsplit("/", 1)[1]
    assert deploys.buttons("bob", failed) == {f"{number}/again"}
    assert deploys.buttons("rita", failed) == set()
    reply = deploys.send("bob", failed + "/again")
    assert_redirect(reply, deploys.one("dev"))
    assert deploys.one("dev") != failed and deploys.find("dev")["kind"] == "again"
    assert "tried again by bob" in words(deploys.page(path=deploys.one("dev")))
    assert deploys.buttons("bob", failed) == set()
    reply = check_page(deploys.send("bob", failed + "/again"), 409)
    assert "newer try" in words(reply)
    queued = deploys.one("dev")
    assert "refresh" in deploys.page(path=queued).headers
    assert "refresh" not in check_page(deploys.send("bob", queued + "/again"), 409).headers


def test_try_again_in_prod_is_for_admins(waiting):
    at = waiting.one("prod")
    waiting.do("reject", waiting.repo, int(at.rsplit("/", 1)[1]), waiting.user)
    assert waiting.buttons("bob", at) == set()
    check_page(waiting.send("bob", at + "/again"), 403)
    assert len(waiting.buttons("amy", at)) == 1
    assert waiting.send("amy", at + "/again").status == 303
    assert waiting.find("prod")["state"] == "queued"


def test_no_button_that_would_be_refused(deploys):
    deploys.release(1)
    deploys.run()
    deploys.run("failure")
    old = deploys.one("dev", number=1)
    deploys.release(2)
    deploys.run_all()
    assert deploys.buttons("ada", old) == set()  # a newer release is there
    assert "newer release" in words(check_page(deploys.send("ada", old + "/again"), 409))
    good = deploys.one("dev", number=2)
    assert deploys.buttons("ada", good) == set()
    check_page(deploys.send("ada", good + "/again"), 409)


def test_unknown_numbers_and_those_of_another_repo_are_404(deploys):
    from forge import db

    other = tx(deploys.pool, db.add_repo, deploys.user, "other").id
    deploys.do("turn", other, True, False)
    deploys.release(1, other)
    theirs = deploys.all(other)[0]["id"]
    for number in (theirs, "0", "01", "x", "9" * 9, "9" * 40, "%D9%A1"):
        deploys.page("ada", f"{PAGE}/{number}", 404)
        for end in ("approve", "reject", "again"):
            check_page(deploys.send("ada", f"{PAGE}/{number}/{end}"), 404)
    assert deploys.all(other)[0]["state"] == "queued"


# --- settings ------------------------------------------------------------------------------------------


def test_an_admin_turns_it_on_and_off(team):
    def target():
        found = rows(team.pool, "SELECT is_on, automatic FROM targets")
        return found and tuple(found[0].values())

    def send(who, **data):
        return post(team.server, SETTINGS, data, team.token[who])

    [form] = forms(see(team.server, PAGE, team.token["amy"]), SETTINGS, PAGE)
    assert fields(form) == {"on": "checkbox", "automatic": "checkbox"}
    check_page(send("bob", on="on"), 403)
    assert target() == []
    for sent, saved in [({"on": "on"}, (True, False)),
                        ({"on": "on", "automatic": "on"}, (True, True)), ({}, (False, False))]:
        assert_redirect(send("amy", **sent), PAGE)
        assert target() == saved
        [form] = forms(see(team.server, PAGE, team.token["amy"]), SETTINGS, PAGE)
        ticked = tuple("checked" in node.attrs for name in ("on", "automatic")
                       for node in form.all("input") if node.attrs["name"] == name)
        assert ticked == saved


def test_no_room_for_an_eleventh_repo(team):
    from forge import db

    for number in range(10):
        repo = tx(team.pool, db.add_repo, team.at("ada")[2].id, f"repo-{number}").id
        tx(team.pool, rules().turn, repo, True, False)
    reply = check_page(post(team.server, SETTINGS, {"on": "on"}, team.token["ada"]), 409)
    assert "ten" in words(reply)


# --- who is kept out -----------------------------------------------------------------------------------


def test_who_is_kept_out(waiting):
    team, prod = waiting.team, waiting.one("prod")
    for path in (PAGE, prod):
        waiting.page("rita", path)
        waiting.page("sam", path, 404)
        assert_to_login(team.server.request("GET", path), path)
    before = waiting.now()
    for path in (prod + "/approve", prod + "/reject", prod + "/again", SETTINGS,
                 SHOP + "/environments/dev/rollback"):
        assert_to_login(post(team.server, path, {"release": "1"}))
        check_page(waiting.send("ada", path, {"release": "1"}, origin=None), 403)
        check_page(waiting.send("ada", path, {"release": "1"}, origin="http://127.0.0.2:8001"), 403)
        check_page(waiting.send("rita", path, {"release": "1"}), 403)
        check_page(waiting.send("sam", path, {"release": "1"}), 404)
    for path in (prod + "/approve", prod + "/reject", SETTINGS):
        check_page(waiting.send("bob", path), 403)
    assert waiting.now() == before


def test_every_function_checks_the_role_itself(waiting):
    from fastapi import HTTPException

    from forge import deploys as module

    number = int(waiting.one("prod").rsplit("/", 1)[1])
    before = waiting.now()
    for who, code in [("sam", 404), ("rita", 403), ("bob", 403)]:
        at = waiting.team.at(who)
        for act, what in [
            (module.approve, {"number": number}), (module.reject, {"number": number}),
            (module.again, {"number": number}),
            (module.rollback, {"stage": "prod", "release": 1}),
            (module.save_settings, {"is_on": False, "automatic": True}),
        ]:
            with pytest.raises(HTTPException) as error:
                act(*at, **what)
            assert error.value.status_code == code, (who, act.__name__)
    for act, what in [(module.overview, {}), (module.show, {"number": number})]:
        with pytest.raises(HTTPException) as error:
            act(*waiting.team.at("sam"), **what)
        assert error.value.status_code == 404
    assert waiting.now() == before


def test_two_admins_click_at_the_same_moment(waiting):
    at = waiting.one("prod")
    found = together(lambda: waiting.send("ada", at + "/approve"),
                     lambda: waiting.send("amy", at + "/reject"))
    assert sorted(reply.status for reply in found) == [303, 409]
