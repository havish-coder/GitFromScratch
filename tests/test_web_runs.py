"""M7 pages of workflow runs (contract m7.md, section 9).

Pages are checked by meaning: status, headers, links, forms and words. The contract gives no
texts for reasons and hints, so these tests don't invent sentences.
"""

import pytest

from pull_helpers import Team
from run_helpers import (add_bare_runner, change, clean_runners, files, flow, rows,
                         runs as run_rows, tx)
from test_web_account import assert_redirect, assert_to_login, choices, fields, forms, post
from test_web_pages import check_page, links, query, see, to, words

pytest_plugins = ["forge_fixtures"]

SHOP = "/ada/shop"
RUNS = SHOP + "/runs"
ONE = RUNS + "/1"
JOB = ONE + "/test"
RLO = "\u202e"
EVIL = f'"><zq onload=x></zq><script>zq()</script>\x1b[2J{RLO}evil'


@pytest.fixture
def team(site, make_shop):
    clean_runners(site.pool)
    return Team(make_shop(site))


def parsed(*on, **options):
    from forge import workflow

    return workflow.read(flow(*(on or ("push",)), **options), "ci.yml")


def add(team, made=None, trigger="push", commit=None, file="ci.yml", branch="main"):
    from forge import jobs_db

    return tx(team.pool, jobs_db.add_run, team.shop.id, file, made or parsed(), trigger, branch,
              commit or team.base, team.at("bob")[2].id)


def broken(team, file="ci.yml"):
    from forge.workflow import BadWorkflow

    return add(team, BadWorkflow("jobs: this file is broken"), file=file)


def take(team):
    from forge import jobs_db

    found = rows(team.pool, "SELECT id FROM runners")
    runner = found[0]["id"] if found else add_bare_runner(team.pool)
    return tx(team.pool, jobs_db.take, runner)


def finish(team, taken, state="success", reason=None):
    from forge import jobs_db

    tx(team.pool, jobs_db.finish, taken.id, taken.key, state, reason)


def say(team, taken, data):
    from forge import jobs_db

    tx(team.pool, jobs_db.heartbeat, taken.id, taken.key, None, data)


def cancel(team, run_id):
    from forge import jobs_db

    tx(team.pool, jobs_db.cancel_run, run_id)


def page(team, who, path, status=200):
    return see(team.server, path, team.token[who], status)


def urls(reply, at):
    return [url for _, url in links(reply, at)]


def send(team, who, path, data=None, **options):
    return post(team.server, path, data or {}, team.token[who], **options)


def manual_main(team):
    return team.on_main(files(flow("workflow_dispatch", name="By hand")))


# --- the pages ------------------------------------------------------------------------


def test_the_actions_tab_stands_after_pull_requests_for_every_reader(team):
    for who in ("rita", "bob"):
        found = urls(page(team, who, SHOP), SHOP)
        assert RUNS in found, who
        assert found.index(RUNS) > found.index(SHOP + "/pulls")
        tab = [node for node, url in links(page(team, who, SHOP), SHOP) if url == RUNS][0]
        assert tab.text().strip() == "Actions"
    page(team, "rita", RUNS)


def test_the_list_shows_each_run_newest_first(team):
    add(team, parsed(name="First title"))
    add(team, parsed(name="Second title"), file="lint.yml", branch="story-a")
    reply = page(team, "rita", RUNS)
    text = words(reply)
    assert text.index("Second title") < text.index("First title")
    assert "story-a" in text and "bob" in text and "queued" in text
    found = [url for url in urls(reply, RUNS) if url.startswith(RUNS + "/")]
    assert list(dict.fromkeys(found)) == [RUNS + "/2", ONE]


def test_the_list_goes_on_after_50(team):
    made = parsed("workflow_dispatch")
    for _ in range(51):
        add(team, made, "manual")
    reply = page(team, "rita", RUNS)
    assert ONE not in urls(reply, RUNS) and RUNS + "/51" in urls(reply, RUNS)
    older = [url for url in urls(reply, RUNS) if to(url) == RUNS and "before" in query(url)]
    assert set(older) == {RUNS + "?before=2"}
    reply = page(team, "rita", older[0])
    assert ONE in urls(reply, older[0]) and RUNS + "/2" not in urls(reply, older[0])
    page(team, "rita", RUNS + "?before=x", 404)
    page(team, "rita", RUNS + "?before=0", 404)


def test_a_run_shows_its_jobs_and_what_they_need(team):
    add(team, parsed(name="The title", jobs={"build": [], "deploy": ["build"]}))
    reply = page(team, "rita", ONE)
    text = words(reply)
    for word in ["The title", "build", "deploy", "queued", "waiting", "main", "bob"]:
        assert word in text, word
    assert ONE + "/build" in urls(reply, ONE) and ONE + "/deploy" in urls(reply, ONE)
    page(team, "rita", ONE + "/deploy")


def test_a_broken_file_shows_why(team):
    broken(team)
    reply = page(team, "bob", ONE)
    assert "this file is broken" in words(reply) and "failure" in words(reply)
    assert "refresh" not in reply.headers
    assert not forms(reply, ONE + "/again", ONE) and not forms(reply, ONE + "/cancel", ONE)


def test_a_job_shows_steps_log_reason_and_its_other_tries(team):
    from forge import jobs_db

    add(team)
    taken = take(team)
    say(team, taken, b"$ pytest -q\nfrom the first try\n")
    change(team.pool, "UPDATE jobs SET alive = now() - interval '61 seconds'")
    tx(team.pool, jobs_db.dead_jobs)
    taken = take(team)
    say(team, taken, b"$ pytest -q\n\x1b[31mred words\x1b[0m\x1b[1;32m\nlast line\n")
    finish(team, taken, "failure", "step 1 ended with 7")
    reply = page(team, "rita", JOB)
    text = words(reply)
    for word in ["pytest -q", "red words", "last line", "step 1 ended with 7", "failure"]:
        assert word in text, word
    assert "from the first try" not in text
    assert "[31m" not in text and "[0m" not in text and "[1;32m" not in text
    assert JOB + "?try=1" in urls(reply, JOB)
    older = page(team, "rita", JOB + "?try=1")
    assert "from the first try" in words(older) and "red words" not in words(older)
    page(team, "rita", JOB + "?try=2")


def test_a_long_log_cut_inside_a_character_still_makes_a_page(team):
    add(team)
    taken = take(team)
    say(team, taken, b"a" + "\u20ac".encode() * 200_000 + b"\nthe end\n")
    assert "the end" in words(page(team, "rita", JOB))


@pytest.mark.parametrize("name", ["cancel", "again"])
def test_a_job_may_be_called_like_a_button(team, name):
    add(team, parsed(jobs={name: []}))
    assert "pytest -q" in words(page(team, "rita", f"{ONE}/{name}"))


@pytest.mark.parametrize("path", [
    "/runs/2", "/runs/x", "/runs/01", "/runs/0", "/runs/" + "9" * 40, "/runs/%D9%A1",
    "/runs/1/nothing", "/runs/2/test", "/runs/1/test?try=2", "/runs/1/test?try=0",
    "/runs/1/test?try=x",
])
def test_unknown_numbers_jobs_and_tries_are_404(team, path):
    add(team)
    take(team)
    page(team, "rita", ONE)
    page(team, "rita", JOB)
    page(team, "rita", SHOP + path, 404)


# --- who may do what -------------------------------------------------------------------


def test_who_is_kept_out(team):
    manual_main(team)
    add(team)
    for path in [RUNS, ONE, JOB]:
        page(team, "rita", path)
        assert_to_login(team.server.request("GET", path), path)
        page(team, "sam", path, 404)
    posts = [RUNS, ONE + "/cancel", ONE + "/again"]
    sent = {"workflow": "ci.yml", "branch": "main"}
    for path in posts:
        assert_to_login(post(team.server, path, sent))
        check_page(send(team, "bob", path, sent, origin=None), 403)
        check_page(send(team, "bob", path, sent, origin="http://127.0.0.1:1"), 403)
        check_page(send(team, "rita", path, sent), 403)
        check_page(send(team, "sam", path, sent), 404)
    [run] = run_rows(team.pool)
    assert run["ended"] is None


def test_writers_get_the_buttons_that_would_work(team):
    add(team)
    cancel_at, again_at = ONE + "/cancel", ONE + "/again"

    def buttons(who):
        reply = page(team, who, ONE)
        return bool(forms(reply, cancel_at, ONE)), bool(forms(reply, again_at, ONE))

    for who in ("bob", "amy", "ada"):
        assert buttons(who) == (True, False), who
    assert buttons("rita") == (False, False)
    assert_redirect(send(team, "bob", cancel_at), ONE)
    assert buttons("bob") == (False, True)
    assert buttons("rita") == (False, False)
    assert_redirect(send(team, "bob", again_at), RUNS + "/2")
    assert buttons("bob") == (False, False)  # a newer run exists
    assert "cancelled" in words(page(team, "rita", ONE))


# --- the Run form ----------------------------------------------------------------------


def test_the_run_form_is_for_writers_when_main_has_a_manual_workflow(team):
    add(team)
    assert not forms(page(team, "bob", RUNS), RUNS, RUNS)  # main has no such workflow
    manual_main(team)
    team.branch("story-a", files())
    assert not forms(page(team, "rita", RUNS), RUNS, RUNS)
    [form] = forms(page(team, "bob", RUNS), RUNS, RUNS)
    assert {"workflow", "branch"} <= set(fields(form))
    assert choices(form, "workflow") == {"ci.yml"}
    assert choices(form, "branch") == {"main", "story-a"}


def test_the_run_form_starts_a_run(team):
    manual_main(team)
    reply = send(team, "bob", RUNS, {"workflow": "ci.yml", "branch": "main"})
    assert reply.status == 303
    assert reply.headers["location"] in (ONE, RUNS)  # the contract doesn't say which
    [run] = run_rows(team.pool)
    assert (run["trigger"], run["branch"], run["commit"]) == ("manual", "main", team.main)
    assert "By hand" in words(page(team, "rita", ONE))


@pytest.mark.parametrize("workflow, branch", [
    ("ci.yml", "nothing"), ("other.yml", "main"), ("ci.yml", "pushed-only"),
    ("<zq>", "main"), ("ci.yml", '"><zq onload=x>'),
])
def test_a_refused_run_form_says_why_and_stays(team, workflow, branch):
    manual_main(team)
    add(team)  # an unfinished run is on the list
    team.branch("pushed-only", files(flow("push")))
    plain = page(team, "bob", RUNS)
    reply = check_page(send(team, "bob", RUNS, {"workflow": workflow, "branch": branch}), 409)
    assert "refresh" not in reply.headers
    assert words(reply) != words(plain)
    assert len(run_rows(team.pool)) == 1


def test_a_refused_button_says_why_and_has_no_refresh(team):
    add(team)
    plain = page(team, "bob", ONE)
    assert plain.headers["refresh"] == "3"
    reply = check_page(send(team, "bob", ONE + "/again"), 409)  # not finished
    assert "refresh" not in reply.headers and words(reply) != words(plain)
    assert_redirect(send(team, "bob", ONE + "/cancel"), ONE)
    plain = page(team, "bob", ONE)
    reply = check_page(send(team, "bob", ONE + "/cancel"), 409)  # finished
    assert "refresh" not in reply.headers and words(reply) != words(plain)
    broken(team, "bad.yml")
    plain = page(team, "bob", RUNS + "/2")
    reply = check_page(send(team, "bob", RUNS + "/2/again"), 409)  # nothing to run
    assert words(reply) != words(plain)
    assert len(run_rows(team.pool)) == 2


# --- Refresh and the hint ---------------------------------------------------------------


def test_only_pages_of_unfinished_things_refresh(team):
    add(team)
    assert page(team, "rita", ONE).headers.get("refresh") == "3"
    assert page(team, "rita", JOB).headers.get("refresh") == "3"
    taken = take(team)
    assert page(team, "rita", ONE).headers.get("refresh") == "3"
    assert page(team, "rita", JOB).headers.get("refresh") == "3"
    finish(team, taken)
    for path in [RUNS, ONE, JOB, SHOP]:
        assert "refresh" not in page(team, "rita", path).headers, path


def test_what_waits_says_that_no_runner_is_there(team):
    add(team)
    for path in [ONE, JOB]:
        assert "runner" in words(page(team, "rita", path)).lower(), path
    add_bare_runner(team.pool)
    change(team.pool, "UPDATE runners SET seen = now()")
    for path in [ONE, JOB]:
        assert "runner" not in words(page(team, "rita", path)).lower(), path
    change(team.pool, "UPDATE runners SET seen = now() - interval '61 seconds'")
    assert "runner" in words(page(team, "rita", ONE)).lower()
    cancel(team, run_rows(team.pool)[0]["id"])
    for path in [ONE, JOB]:  # nothing waits any more
        assert "runner" not in words(page(team, "rita", path)).lower(), path


# --- words from strangers ---------------------------------------------------------------


def test_hostile_texts_are_only_text(team):
    add(team)
    taken = take(team)
    say(team, taken, f"{EVIL}\n\x00\x07\x7f\xff".encode()
        + b"\xfe\xc0 log end\n")
    finish(team, taken, "failure", EVIL)
    change(team.pool, "UPDATE runs SET title = %s, branch = %s", EVIL, EVIL)
    change(team.pool, "UPDATE jobs SET steps = %s", [EVIL, "two\nlines"])
    for path in [RUNS, ONE, JOB]:
        reply = page(team, "bob", path)  # check_page: no script, no tag, no control character
        assert "evil" in words(reply), path
        assert RLO.encode() not in reply.body, path
    assert "log end" in words(page(team, "bob", JOB))


def test_a_hostile_reason_of_a_broken_file_is_only_text(team):
    from forge.workflow import BadWorkflow

    add(team, BadWorkflow(EVIL))
    reply = page(team, "bob", ONE)
    assert "evil" in words(reply) and RLO.encode() not in reply.body


# --- the links on a pull request ---------------------------------------------------------


def test_the_checks_of_a_pull_request_link_to_job_and_run(team):
    from forge.engine import Engine

    team.branch("story-a", files(flow("push", "pull_request"), **{
        ".tinyforge/workflows/bad.yml": b"on: ["}))
    team.open()
    Engine(team.pool, team.server.storage).round()
    made = {run["workflow"]: run["number"] for run in run_rows(team.pool)}
    assert set(made) == {"ci.yml", "bad.yml"}
    team.ok("ada", "POST", f"/commits/{run_rows(team.pool)[0]['commit']}/checks",
            {"name": "outside", "state": "success"})
    at = SHOP + "/pulls/1"
    reply = page(team, "rita", at)
    expected = {
        f"{RUNS}/{made['ci.yml']}/test": "ci / test",
        f"{RUNS}/{made['bad.yml']}": "bad / file"}
    found = {}  # address: the words of the list item around the link
    for node, url in links(reply, at):
        if url.startswith(RUNS + "/"):
            while node.tag != "li" and node.parent is not None:
                node = node.parent
            found[url] = " ".join(node.text().split())
    assert set(found) == set(expected)
    for url, name in expected.items():
        assert name in found[url], url
    assert "outside" in words(reply)
    for url in found:
        page(team, "rita", url)
