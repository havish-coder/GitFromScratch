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
NEW = RUNS + "/new"  # the Run form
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


def manual_main(team, **extra):
    return team.on_main(files(flow("workflow_dispatch", name="By hand"), **extra))


def selected(form, name):
    """The values of `name` that the form has chosen already."""
    return [option.attrs.get("value", option.text().strip())
            for node in form.walk() if node.tag == "select" and node.attrs.get("name") == name
            for option in node.all("option") if "selected" in option.attrs]


def forbid(monkeypatch, where, *names):
    """The server runs in a thread of this process, so it gets the patched functions."""
    def forbidden(*args, **kwargs):
        raise AssertionError("this page must not call this")

    for name in names:
        monkeypatch.setattr(where, name, forbidden)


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
    page(team, "bob", NEW)
    page(team, "rita", NEW, 403)
    assert_to_login(team.server.request("GET", NEW), NEW)
    page(team, "sam", NEW, 404)
    posts = [NEW, ONE + "/cancel", ONE + "/again"]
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


def test_the_list_links_writers_to_the_run_form_and_has_no_form(team):
    add(team)  # main has no manual workflow: the list can't know, so the link is there
    for who in ("bob", "amy", "ada"):
        reply = page(team, who, RUNS)
        assert NEW in urls(reply, RUNS), who
        assert not forms(reply, NEW, RUNS) and not forms(reply, RUNS, RUNS), who
    assert NEW not in urls(page(team, "rita", RUNS), RUNS)


def test_the_list_never_reads_a_workflow_file(team, monkeypatch):
    from forge import workflow

    manual_main(team)
    add(team)
    forbid(monkeypatch, workflow, "files", "read")
    assert NEW in urls(page(team, "bob", RUNS), RUNS)


def test_the_run_form_offers_manual_workflows_of_main_and_the_branches(team):
    for form in forms(page(team, "bob", NEW)):  # main has no such workflow
        assert not choices(form, "workflow")
    manual_main(team)
    team.branch("story-a", files())
    [form] = forms(page(team, "bob", NEW), NEW, NEW)
    assert {"workflow", "branch"} <= set(fields(form))
    assert choices(form, "workflow") == {"ci.yml"}
    assert choices(form, "branch") == {"main", "story-a"}


def test_the_run_form_never_reloads_itself(team):
    manual_main(team)
    add(team)
    assert "refresh" not in page(team, "bob", NEW).headers
    take(team)
    assert "refresh" not in page(team, "bob", NEW).headers


def test_the_run_form_starts_a_run(team):
    manual_main(team)
    assert_redirect(send(team, "bob", NEW, {"workflow": "ci.yml", "branch": "main"}), ONE)
    [run] = run_rows(team.pool)
    assert (run["trigger"], run["branch"], run["commit"]) == ("manual", "main", team.main)
    assert "By hand" in words(page(team, "rita", ONE))


@pytest.mark.parametrize("workflow, branch", [
    ("ci.yml", "nothing"), ("other.yml", "main"), ("ci.yml", "pushed-only"),
    ("zz.yml", "pushed-only"), ("<zq>", "main"), ("ci.yml", '"><zq onload=x>'),
])
def test_a_refused_run_form_says_why_and_keeps_what_was_chosen(team, workflow, branch):
    manual_main(team, **{".tinyforge/workflows/zz.yml": flow("workflow_dispatch")})
    add(team)  # an unfinished run
    team.branch("pushed-only", files(flow("push")))
    plain = page(team, "bob", NEW)
    reply = check_page(send(team, "bob", NEW, {"workflow": workflow, "branch": branch}), 409)
    assert "refresh" not in reply.headers
    assert words(reply) != words(plain)
    [form] = forms(reply, NEW, NEW)
    for name, value in (("workflow", workflow), ("branch", branch)):
        if value in choices(form, name):
            assert selected(form, name) == [value], name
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


def silent_runner(team):
    change(team.pool, "UPDATE runners SET seen = now() - interval '61 seconds'")


def hinted(team):
    return "runner" in words(page(team, "rita", RUNS)).lower()


def test_the_list_says_that_no_runner_is_there_for_a_queued_run(team):
    add(team)
    assert hinted(team)
    add_bare_runner(team.pool)
    change(team.pool, "UPDATE runners SET seen = now()")
    assert not hinted(team)
    silent_runner(team)
    assert hinted(team)


def test_the_list_has_no_runner_hint_if_a_job_only_runs(team):
    add(team)
    take(team)
    silent_runner(team)
    assert not hinted(team)


def test_the_list_has_the_runner_hint_for_a_job_waiting_in_a_running_run(team):
    add(team, parsed(jobs={"build": [], "deploy": ["build"]}))
    take(team)
    silent_runner(team)
    assert hinted(team)


def test_only_the_first_page_of_the_list_refreshes_while_a_run_is_unfinished(team):
    made = parsed("workflow_dispatch")
    ids = [add(team, made, "manual") for _ in range(51)]
    for run_id in ids[1:-1]:
        cancel(team, run_id)
    assert page(team, "rita", RUNS).headers.get("refresh") == "3"  # run 51 is queued
    older = page(team, "rita", RUNS + "?before=2")  # run 1 is queued too
    assert ONE in urls(older, RUNS) and "refresh" not in older.headers
    cancel(team, ids[-1])
    assert "refresh" not in page(team, "rita", RUNS).headers  # run 1 is not on this page
    cancel(team, ids[0])
    assert_redirect(send(team, "bob", RUNS + "/51/again"), RUNS + "/52")
    take(team)
    assert page(team, "rita", RUNS).headers.get("refresh") == "3"
    cancel(team, run_rows(team.pool)[-1]["id"])
    assert "refresh" not in page(team, "rita", RUNS).headers


# --- the commit of a run ----------------------------------------------------------------


def commit_is_linked(team, run_page, commit):
    return f"{SHOP}/commits/{commit}" in urls(page(team, "rita", run_page), run_page)


def test_the_commit_of_a_run_links_to_its_page_if_it_may(team, monkeypatch):
    from forge import web_read

    old, tip, gone = team.base, team.on_main(files()), "f" * 40
    add(team, commit=tip)
    add(team, commit=old, file="old.yml")
    add(team, commit=gone, file="gone.yml")
    add(team, commit=tip, file="lost.yml", branch="no-such-branch")
    with monkeypatch.context() as patch:
        forbid(patch, web_read, "reaches")  # unfinished: only the branch's tip is compared
        assert commit_is_linked(team, ONE, tip)
        assert not commit_is_linked(team, RUNS + "/2", old)
        assert not commit_is_linked(team, RUNS + "/3", gone)
        assert not commit_is_linked(team, RUNS + "/4", tip)
    for run in run_rows(team.pool):
        cancel(team, run["id"])
    assert commit_is_linked(team, ONE, tip)
    assert commit_is_linked(team, RUNS + "/2", old)
    assert not commit_is_linked(team, RUNS + "/3", gone)


# --- the log cut by its limit -----------------------------------------------------------


def shown_log(team, monkeypatch, data, limit):
    from forge import runs

    monkeypatch.setattr(runs, "LOG_BYTES", limit)
    add(team)
    say(team, take(team), data)
    return words(page(team, "rita", JOB))


@pytest.mark.parametrize("rest", [b"[1;31m", b"1;31m", b";31m", b"31m"])
def test_a_colour_code_cut_by_the_limit_leaves_no_rest(team, monkeypatch, rest):
    data = b"x" * 20 + b"\x1b[1;31m" + b"red words\n"
    text = shown_log(team, monkeypatch, data, len(rest + b"red words\n"))
    assert "red words" in text
    assert rest.decode() + "red words" not in text


def test_a_first_line_that_begins_like_a_rest_stays_if_nothing_was_cut(team, monkeypatch):
    assert "31m stays here" in shown_log(team, monkeypatch, b"31m stays here\n", 1000)


def test_a_whole_line_that_begins_like_a_rest_stays_after_a_cut_above_it(team, monkeypatch):
    text = shown_log(team, monkeypatch, b"pre\n31m stays here\n", len(b"31m stays here\n"))
    assert "31m stays here" in text and "pre 31m" not in text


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
