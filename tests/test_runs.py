"""M7 `forge.runs`: what the pages of runs may ask and do (contract m7.md, section 9).

Runs are made with `jobs_db.add_run` and moved with `jobs_db`, which are built already, so only
`forge.runs` is new here. It is imported inside `mod()`, so each test fails by itself.
"""

import re

import pytest

from pull_helpers import Team, team  # noqa: F401  (team is a fixture)
from run_helpers import (add_bare_runner, change, checks, clean_runners, files, flow, rows,
                         runs as run_rows, together, tx)

pytest_plugins = ["forge_fixtures"]

SHORT = {"number", "workflow", "title", "trigger", "again_of", "branch", "commit", "user",
         "state", "created", "ended"}
JOB = {"name", "needs", "image", "steps", "state", "reason", "tries", "started", "ended"}
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
KIB = 1024


@pytest.fixture(autouse=True)
def no_runners(pool):
    clean_runners(pool)


def mod():
    from forge import runs

    return runs


def parsed(*on, file="ci.yml", **options):
    from forge import workflow

    return workflow.read(flow(*(on or ("push",)), **options), file)


def broken(file="ci.yml"):
    from forge.workflow import BadWorkflow

    return BadWorkflow("jobs: this file is broken")


def user_id(team, who):
    return team.at(who)[2].id


def add(team, made=None, trigger="push", commit=None, file="ci.yml", branch="main", who="bob"):
    """(id, number) of a new run."""
    from forge import jobs_db

    run_id = tx(team.pool, jobs_db.add_run, team.shop.id, file, made or parsed(file=file),
                trigger, branch, commit or team.base, user_id(team, who))
    assert run_id is not None
    return run_id, rows(team.pool, "SELECT number FROM runs WHERE id = %s", run_id)[0]["number"]


def take(team):
    from forge import jobs_db

    found = rows(team.pool, "SELECT id FROM runners")
    runner = found[0]["id"] if found else add_bare_runner(team.pool)
    taken = tx(team.pool, jobs_db.take, runner)
    assert taken is not None
    return taken


def finish(team, taken, state="success", reason=None):
    from forge import jobs_db

    tx(team.pool, jobs_db.finish, taken.id, taken.key, state, reason)


def cancel(team, run_id):
    from forge import jobs_db

    tx(team.pool, jobs_db.cancel_run, run_id)


def say(team, taken, data):
    """Append to the log, as a runner would."""
    from forge import jobs_db

    size = rows(team.pool, "SELECT log_size FROM jobs WHERE id = %s", taken.id)[0]["log_size"]
    tx(team.pool, jobs_db.heartbeat, taken.id, taken.key, size, data)


def silence(team):
    from forge import jobs_db

    change(team.pool, "UPDATE jobs SET alive = now() - interval '61 seconds'"
                      " WHERE state = 'running'")
    assert tx(team.pool, jobs_db.dead_jobs) == 1


def status(error_info):
    return error_info.value.status_code


def assert_status(code, function, *args, **kwargs):
    from starlette.exceptions import HTTPException

    with pytest.raises(HTTPException) as error:
        function(*args, **kwargs)
    assert status(error) == code


def assert_refused(reason, function, *args, **kwargs):
    from forge.storage import Rejected

    with pytest.raises(Rejected) as error:
        function(*args, **kwargs)
    assert error.value.reason == reason


def manual_main(team, **extra):
    """main gets a ci.yml with workflow_dispatch; its hash."""
    return team.on_main(files(flow("workflow_dispatch", name="By hand"), **extra))


# --- who may call it ----------------------------------------------------------------


def test_a_reader_reads_and_may_not_change(team):
    runs = mod()
    manual_main(team)
    add(team)
    at = team.at("rita")
    assert [r["number"] for r in runs.list_runs(*at)["runs"]] == [1]
    assert runs.show_run(*at, number=1)["number"] == 1
    assert runs.show_job(*at, number=1, job="test")["job"]["name"] == "test"
    assert set(runs.check_links(*at, commit=team.base)) == {"ci / test"}
    assert_status(403, runs.start_run, *at, workflow="ci.yml", branch="main")
    assert_status(403, runs.run_again, *at, number=1)
    assert_status(403, runs.cancel_run, *at, number=1)
    assert [r["state"] for r in [runs.show_run(*at, number=1)]] == ["queued"]
    assert len(run_rows(team.pool)) == 1


@pytest.mark.parametrize("who", ["bob", "amy", "ada"])
def test_writers_and_admins_start_cancel_and_run_again(team, who):
    runs = mod()
    manual_main(team)
    at = team.at(who)
    number = runs.start_run(*at, workflow="ci.yml", branch="main")
    assert runs.cancel_run(*at, number=number) is None
    again = runs.run_again(*at, number=number)
    assert (number, again) == (1, 2)
    assert runs.show_run(*at, number=2)["user"] == who


def test_a_stranger_finds_nothing(team):
    runs = mod()
    manual_main(team)
    add(team)
    assert runs.list_runs(*team.at("rita"))["runs"]
    at = team.at("sam")
    for function, extra in [
        (runs.list_runs, {}), (runs.show_run, {"number": 1}),
        (runs.show_job, {"number": 1, "job": "test"}), (runs.manual, {}),
        (runs.start_run, {"workflow": "ci.yml", "branch": "main"}),
        (runs.run_again, {"number": 1}), (runs.cancel_run, {"number": 1}),
        (runs.check_links, {"commit": team.base}),
    ]:
        assert_status(404, function, *at, **extra)
    assert len(run_rows(team.pool)) == 1


def test_an_unknown_run_job_or_try_is_404(team):
    runs = mod()
    add(team)
    at = team.at("bob")
    assert runs.show_run(*at, number=1)
    assert_status(404, runs.show_run, *at, number=2)
    assert_status(404, runs.run_again, *at, number=2)
    assert_status(404, runs.cancel_run, *at, number=2)
    assert_status(404, runs.show_job, *at, number=2, job="test")
    assert_status(404, runs.show_job, *at, number=1, job="nothing")
    take(team)
    assert runs.show_job(*at, number=1, job="test", attempt=1)["try"] == 1
    assert_status(404, runs.show_job, *at, number=1, job="test", attempt=2)
    assert_status(404, runs.show_job, *at, number=1, job="test", attempt=0)


# --- what a run and a job say --------------------------------------------------------


def test_the_short_form_of_a_run(team):
    runs = mod()
    add(team, parsed(name="The title"))
    found = runs.list_runs(*team.at("rita"))
    assert set(found) == {"runs", "more", "runner"}
    [short] = found["runs"]
    assert set(short) == SHORT
    assert (short["number"], short["workflow"], short["title"]) == (1, "ci.yml", "The title")
    assert (short["trigger"], short["again_of"], short["branch"]) == ("push", None, "main")
    assert (short["commit"], short["user"], short["state"]) == (team.base, "bob", "queued")
    assert TIME.fullmatch(short["created"]) and short["ended"] is None
    shown = runs.show_run(*team.at("rita"), number=1)
    assert set(shown) == SHORT | {"error", "jobs", "again", "cancel", "runner"}
    assert shown["error"] is None and {k: shown[k] for k in SHORT} == short


def test_a_broken_file_is_a_finished_failure_without_jobs(team):
    runs = mod()
    add(team, broken())
    shown = runs.show_run(*team.at("rita"), number=1)
    assert shown["error"] == "jobs: this file is broken"
    assert (shown["state"], shown["jobs"], shown["title"]) == ("failure", [], "ci.yml")
    assert TIME.fullmatch(shown["ended"])
    assert (shown["again"], shown["cancel"]) == (False, False)


def two(team, needs=False):
    return add(team, parsed(jobs={"a": [], "b": ["a"] if needs else []}))


def fresh(team):
    two(team)


def one_waits(team):
    two(team, needs=True)


def one_taken(team):
    two(team)
    take(team)


def one_done_one_queued(team):
    two(team)
    finish(team, take(team))


def all_success(team):
    two(team)
    finish(team, take(team))
    finish(team, take(team))


def one_failed_one_queued(team):
    two(team)
    finish(team, take(team), "failure")


def one_failed(team):
    two(team)
    finish(team, take(team), "failure")
    finish(team, take(team))


def skipped(team):
    two(team, needs=True)
    finish(team, take(team), "failure")


def cancelled(team):
    cancel(team, two(team)[0])


def failed_and_then_cancelled(team):
    run_id = two(team)[0]
    finish(team, take(team), "failure")
    cancel(team, run_id)


def queued_again(team):
    add(team)
    take(team)
    silence(team)


@pytest.mark.parametrize("build, state", [
    (fresh, "queued"), (one_waits, "queued"), (queued_again, "queued"),
    (one_taken, "running"), (one_done_one_queued, "running"), (one_failed_one_queued, "running"),
    (all_success, "success"), (one_failed, "failure"), (skipped, "failure"),
    (cancelled, "cancelled"), (failed_and_then_cancelled, "cancelled"),
])
def test_the_state_of_a_run_follows_from_its_jobs(team, build, state):
    runs = mod()
    build(team)
    at = team.at("rita")
    shown = runs.show_run(*at, number=1)
    assert shown["state"] == state
    assert runs.list_runs(*at)["runs"][0]["state"] == state
    assert runs.show_job(*at, number=1, job=shown["jobs"][0]["name"])["run"]["state"] == state


def test_jobs_come_in_the_order_of_the_file_with_all_their_fields(team):
    # Only a file whose order already respects `needs`: the rows keep no other order.
    runs = mod()
    add(team, parsed(jobs={"zeta": [], "mid": [], "alpha": ["zeta"]}))
    finish(team, take(team), "failure", "step 1 ended with 1")
    jobs = runs.show_run(*team.at("rita"), number=1)["jobs"]
    assert [job["name"] for job in jobs] == ["zeta", "mid", "alpha"]
    assert all(set(job) == JOB for job in jobs)
    first, mid, last = jobs
    assert (first["state"], first["reason"], first["tries"]) == (
        "failure", "step 1 ended with 1", 1)
    assert TIME.fullmatch(first["started"]) and TIME.fullmatch(first["ended"])
    assert (first["image"], list(first["steps"]), list(first["needs"])) == (
        "tinyforge/job", ["pytest -q"], [])
    assert (mid["state"], mid["tries"], mid["started"], mid["ended"]) == ("queued", 0, None, None)
    assert (last["state"], list(last["needs"])) == ("skipped", ["zeta"])


def test_runner_says_whether_one_was_heard_in_the_last_minute(team):
    runs = mod()
    add(team)
    at = team.at("rita")

    def heard():
        return (runs.list_runs(*at)["runner"], runs.show_run(*at, number=1)["runner"])

    assert heard() == (False, False)
    add_bare_runner(team.pool)
    assert heard() == (False, False)  # registered, never heard
    change(team.pool, "UPDATE runners SET seen = now() - interval '61 seconds'")
    assert heard() == (False, False)
    change(team.pool, "UPDATE runners SET seen = now() - interval '30 seconds'")
    assert heard() == (True, True)


# --- the log --------------------------------------------------------------------------


def running(team):
    add(team)
    return take(team)


def logged(team, attempt=None):
    found = mod().show_job(*team.at("rita"), number=1, job="test", attempt=attempt)
    assert set(found) == {"run", "job", "try", "log", "left_out"}
    return found


def test_the_log_is_the_bytes_as_they_came(team):
    mod()
    taken = running(team)
    assert (logged(team)["log"], logged(team)["left_out"]) == (b"", False)
    say(team, taken, b"one\n\x00\xff\x1b[31m")
    say(team, taken, b"two\r\nno end")
    found = logged(team)
    assert found["log"] == b"one\n\x00\xff\x1b[31mtwo\r\nno end"
    assert (found["left_out"], found["try"]) == (False, 1)
    assert (found["run"]["number"], found["job"]["name"]) == (1, "test")


def test_a_job_that_was_never_taken_has_no_log(team):
    mod()
    add(team)
    found = logged(team)
    assert (found["log"], found["left_out"]) == (b"", False)


@pytest.mark.parametrize("count, kept, left_out", [(2000, 2000, False), (2001, 2000, True),
                                                   (5000, 2000, True)])
def test_the_log_is_the_last_2000_lines(team, count, kept, left_out):
    mod()
    lines = [b"line %d\n" % n for n in range(count)]
    taken = running(team)
    say(team, taken, b"".join(lines[: count // 2]))
    say(team, taken, b"".join(lines[count // 2:]))
    found = logged(team)
    assert found["log"] == b"".join(lines[-kept:])
    assert found["left_out"] is left_out


def tail(team, whole, piece, slack):
    """The log `whole`, sent in pieces, must come back as its end of about 512 KiB."""
    mod()
    taken = running(team)
    for start in range(0, len(whole), piece):
        say(team, taken, whole[start:start + piece])
    found = logged(team)
    assert found["left_out"] is True
    assert 512 * KIB - slack <= len(found["log"]) <= 512 * KIB
    assert whole.endswith(found["log"])


def test_the_log_is_at_most_512_kib_cut_in_the_middle_of_a_line(team):
    line = b"x" * 999 + b"\n"
    tail(team, line * 700, 60_001, len(line))


def test_the_cut_may_fall_inside_a_utf_8_character(team):
    whole = b"a" + "\u20ac".encode() * 200_000 + b"\n"  # no character starts at the cut
    assert (whole[-512 * KIB] & 0xC0) == 0x80
    tail(team, whole, 64 * KIB, 3)


def cut(team, monkeypatch, limit, *pieces):
    """(log, left_out) of a log sent in `pieces`, with `limit` as LOG_BYTES."""
    monkeypatch.setattr(mod(), "LOG_BYTES", limit)
    taken = running(team)
    for piece in pieces:
        say(team, taken, piece)
    found = logged(team)
    return found["log"], found["left_out"]


def test_a_log_of_exactly_the_limit_leaves_nothing_out(team, monkeypatch):
    assert cut(team, monkeypatch, 10, b"abcd\n", b"efgh\n") == (b"abcd\nefgh\n", False)


def test_one_byte_more_than_the_limit_leaves_it_out(team, monkeypatch):
    assert cut(team, monkeypatch, 10, b"a", b"bcde\nfghi\n") == (b"fghi\n", True)


def test_one_long_line_one_byte_over_the_limit_loses_its_first_byte(team, monkeypatch):
    assert cut(team, monkeypatch, 10, b"a", b"bcdefghij\n") == (b"bcdefghij\n", True)


def test_a_cut_on_the_start_of_a_line_keeps_that_line(team, monkeypatch):
    found = cut(team, monkeypatch, 10, b"pre\n", b"bbbb\n", b"cccc\n")
    assert found == (b"bbbb\ncccc\n", True)


def test_an_older_try_keeps_its_own_log(team):
    runs = mod()
    taken = running(team)
    say(team, taken, b"first try\n")
    silence(team)
    say(team, take(team), b"second try\n")
    at = team.at("rita")
    assert (logged(team)["try"], logged(team)["log"]) == (2, b"second try\n")
    assert logged(team, 1)["log"] == b"first try\n"
    assert logged(team, 2)["log"] == b"second try\n"
    assert runs.show_job(*at, number=1, job="test", attempt=1)["try"] == 1
    assert_status(404, runs.show_job, *at, number=1, job="test", attempt=3)


# --- the Run button -------------------------------------------------------------------


def test_manual_lists_the_manual_workflows_of_main_and_the_branches(team):
    runs = mod()
    team.on_main(files(flow("workflow_dispatch", name="By hand"), **{
        ".tinyforge/workflows/lint.yml": flow("push"),
        ".tinyforge/workflows/bad.yml": b"on: [",
    }))
    team.branch("story-a", files())
    found = runs.manual(*team.at("bob"))
    assert set(found) == {"workflows", "branches"}
    assert found["workflows"] == [{"file": "ci.yml", "title": "By hand"}]
    assert sorted(found["branches"]) == ["main", "story-a"]


def test_start_run_takes_the_file_of_the_chosen_branch(team):
    runs = mod()
    assert team.base == team.main  # main has no workflow at all
    head = team.branch("story-a", files(
        flow("workflow_dispatch", name="Branch only", jobs={"a": [], "b": ["a"]})))
    at = team.at("bob")
    number = runs.start_run(*at, workflow="ci.yml", branch="story-a")
    shown = runs.show_run(*at, number=number)
    assert number == 1
    assert (shown["trigger"], shown["branch"], shown["commit"]) == ("manual", "story-a", head)
    assert (shown["title"], shown["user"], shown["again_of"]) == ("Branch only", "bob", None)
    assert [(job["name"], job["state"]) for job in shown["jobs"]] == [
        ("a", "queued"), ("b", "waiting")]
    assert run_rows(team.pool)[0]["reports"] is False
    assert checks(team.pool, head) == {}


@pytest.mark.parametrize("workflow, branch, reason", [
    ("ci.yml", "nothing", "no branch"),
    ("other.yml", "main", "no workflow"),
    ("ci.yml", "bare", "no workflow"),
    ("ci.yml", "pushed-only", "not manual"),
    ("ci.yml", "broken", "not manual"),
])
def test_start_run_refuses_with_its_reason(team, workflow, branch, reason):
    runs = mod()
    manual_main(team)
    team.branch("bare", files())
    team.branch("pushed-only", files(flow("push")))
    team.branch("broken", files(b"on: ["))
    assert_refused(reason, runs.start_run, *team.at("bob"), workflow=workflow, branch=branch)
    assert run_rows(team.pool) == []


# --- Run again and Cancel -------------------------------------------------------------


def test_cancel_ends_what_is_unfinished(team):
    runs = mod()
    add(team, parsed(jobs={"a": [], "b": [], "c": ["b"]}))
    finish(team, take(team))
    take(team)
    at = team.at("bob")
    assert runs.cancel_run(*at, number=1) is None
    shown = runs.show_run(*at, number=1)
    assert [job["state"] for job in shown["jobs"]] == ["success", "cancelled", "cancelled"]
    assert shown["state"] == "cancelled" and shown["ended"]
    assert checks(team.pool, team.base) == {
        "ci / a": "success", "ci / b": "failure", "ci / c": "failure"}
    assert_refused("finished", runs.cancel_run, *at, number=1)


@pytest.mark.parametrize("made", ["success", "broken"])
def test_cancel_of_a_finished_run_is_refused(team, made):
    runs = mod()
    add(team, broken() if made == "broken" else None)
    if made == "success":
        finish(team, take(team))
    assert_refused("finished", runs.cancel_run, *team.at("bob"), number=1)


def test_run_again_is_refused_while_going(team):
    runs = mod()
    add(team)
    at = team.at("bob")
    assert_refused("not finished", runs.run_again, *at, number=1)
    take(team)
    assert_refused("not finished", runs.run_again, *at, number=1)
    assert len(run_rows(team.pool)) == 1


def test_run_again_of_a_broken_file_is_nothing_to_run(team):
    runs = mod()
    add(team, broken())
    assert_refused("nothing to run", runs.run_again, *team.at("bob"), number=1)


def test_run_again_of_a_reporting_run_with_a_newer_one_is_refused(team):
    runs = mod()
    cancel(team, add(team)[0])
    at = team.at("bob")
    assert runs.run_again(*at, number=1) == 2
    runs.cancel_run(*at, number=2)
    assert_refused("newer run", runs.run_again, *at, number=1)
    assert runs.run_again(*at, number=2) == 3


def test_other_workflows_commits_and_manual_runs_are_not_newer(team):
    runs = mod()
    head = team.branch("story-a", files())
    cancel(team, add(team)[0])
    cancel(team, add(team, file="lint.yml")[0])
    cancel(team, add(team, commit=head)[0])
    cancel(team, add(team, parsed("workflow_dispatch"), "manual")[0])
    at = team.at("bob")
    assert runs.run_again(*at, number=1) == 5
    # A manual run has no check, so a newer run doesn't stop it.
    assert runs.run_again(*at, number=4) == 6
    runs.cancel_run(*at, number=6)
    assert runs.run_again(*at, number=4) == 7


def test_run_again_copies_the_rows_and_takes_who_clicked(team):
    runs = mod()
    run_id, _ = add(team, parsed(jobs={"a": [], "b": ["a"]}), "pull request", branch="story-a")
    finish(team, take(team), "failure")
    change(team.pool, "UPDATE runs SET title = 'from the row' WHERE id = %s", run_id)
    change(team.pool, "UPDATE jobs SET image = 'row/image', steps = ARRAY['from the row']"
                      " WHERE run_id = %s", run_id)
    at = team.at("amy")
    assert runs.run_again(*at, number=1) == 2
    old, new = runs.show_run(*at, number=1), runs.show_run(*at, number=2)
    for key in ("workflow", "title", "trigger", "branch", "commit"):
        assert new[key] == old[key], key
    assert (new["title"], new["again_of"], new["user"], new["state"]) == (
        "from the row", 1, "amy", "queued")
    assert [(j["name"], list(j["needs"]), j["image"], list(j["steps"]), j["state"], j["tries"],
             j["reason"]) for j in new["jobs"]] == [
        ("a", [], "row/image", ["from the row"], "queued", 0, None),
        ("b", ["a"], "row/image", ["from the row"], "waiting", 0, None)]
    assert run_rows(team.pool)[1]["reports"] is True
    assert checks(team.pool, team.base) == {"ci / a": "pending", "ci / b": "pending"}
    assert old["state"] == "failure"


def test_run_again_of_a_run_that_reports_nothing_writes_no_check(team):
    runs = mod()
    cancel(team, add(team, parsed("workflow_dispatch"), "manual")[0])
    assert runs.run_again(*team.at("bob"), number=1) == 2
    assert checks(team.pool, team.base) == {}
    assert run_rows(team.pool)[1]["reports"] is False


def test_two_clicks_on_run_again_at_the_same_moment_make_one_run(team):
    from forge.storage import Rejected

    runs = mod()
    cancel(team, add(team)[0])
    first, second = team.at("bob"), team.at("amy")
    for number in (1, 2, 3):
        results = together(
            lambda: runs.run_again(*first, number=number),
            lambda: runs.run_again(*second, number=number))
        made = [r for r in results if isinstance(r, int)]
        refused = [r for r in results if isinstance(r, Rejected)]
        assert (made, len(refused)) == ([number + 1], 1), results
        assert refused[0].reason in ("not finished", "newer run")
        assert len(run_rows(team.pool)) == number + 1
        runs.cancel_run(*first, number=number + 1)


def test_the_buttons_say_whether_they_would_work(team):
    runs = mod()
    run_id, _ = add(team)
    at = team.at("bob")

    def buttons(number):
        shown = runs.show_run(*at, number=number)
        return shown["again"], shown["cancel"]

    assert buttons(1) == (False, True)
    cancel(team, run_id)
    assert buttons(1) == (True, False)
    runs.run_again(*at, number=1)
    assert buttons(1) == (False, False)  # there is a newer run
    assert buttons(2) == (False, True)


# --- the links of checks --------------------------------------------------------------


def test_check_links_looks_at_the_newest_reporting_run_of_each_workflow(team):
    runs = mod()
    head = team.branch("story-a", files())
    cancel(team, add(team, parsed(jobs={"test": [], "old": []}))[0])  # 1
    cancel(team, add(team, file="lint.yml")[0])  # 2
    add(team, broken("bad.yml"), file="bad.yml")  # 3
    add(team, commit=head)  # 4: another commit
    add(team, parsed("workflow_dispatch"), "manual")  # 5: reports nothing
    at = team.at("rita")
    assert runs.check_links(*at, commit=team.base) == {
        "ci / test": (1, "test"), "ci / old": (1, "old"),
        "lint / test": (2, "test"), "bad / file": (3, None)}
    runs.run_again(*team.at("bob"), number=1)  # 6
    found = runs.check_links(*at, commit=team.base)
    assert found["ci / test"] == (6, "test") and found["ci / old"] == (6, "old")
    assert found["lint / test"] == (2, "test")
    assert runs.check_links(*at, commit=head) == {"ci / test": (4, "test")}
    assert runs.check_links(*at, commit="0" * 40) == {}


# --- the list -------------------------------------------------------------------------


def test_an_empty_list(team):
    assert mod().list_runs(*team.at("rita")) == {"runs": [], "more": False, "runner": False}


def test_the_list_is_newest_first_50_at_a_time(team):
    runs = mod()
    made = parsed("workflow_dispatch")
    for _ in range(51):
        add(team, made, "manual")
    at = team.at("rita")

    def page(**kwargs):
        found = runs.list_runs(*at, **kwargs)
        return [run["number"] for run in found["runs"]], found["more"]

    assert page() == (list(range(51, 1, -1)), True)
    assert page(before=2) == ([1], False)
    assert page(before=51) == (list(range(50, 0, -1)), False)  # exactly 50 are left
    assert page(before=1) == ([], False)
