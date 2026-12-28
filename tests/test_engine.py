"""M7 `forge.engine`: what one round does (contract m7.md, section 4).

Time is moved by changing rows. Two things live only in the engine's memory, so the tests
need them as attributes, both a datetime of the database's clock (None before the first):
`Engine.last_round` and `Engine.last_look`.
"""

import threading
from datetime import datetime, timedelta, timezone

import pytest

from pull_helpers import refused, team  # noqa: F401  (team is a fixture)
from run_helpers import (add_bare_runner, change, checks, clean_runners, files, flow, jobs,
                         rows, runs, tx)

pytest_plugins = ["forge_fixtures"]

BOTH = flow("push", "pull_request")
NIGHTLY = "0 2 * * *"


@pytest.fixture
def make_engine(pool):
    """make_engine(server) is a new Engine."""
    from forge.engine import Engine

    clean_runners(pool)
    return lambda server: Engine(server.pool, server.storage)


def started(make_engine, server):
    """An engine whose first round, with its look, is over: now only events count."""
    engine = make_engine(server)
    engine.round()
    return engine


def made(pool):
    """(branch, commit, trigger) of every run."""
    return [(run["branch"], run["commit"], run["trigger"]) for run in runs(pool)]


def who(pool, run):
    return rows(pool, "SELECT name FROM users WHERE id = %s", run["user_id"])[0]["name"]


def events(pool):
    return rows(pool, "SELECT * FROM events ORDER BY id")


def push(shop, content, *parents, old=None, branch="main", token=None):
    oid = shop.commit(content, *parents)
    reply = shop.push(oid, old, branch, token=token)
    assert reply.status == 200, reply.body
    return oid


def run_one(pool, state="success"):
    """Take the next job and finish it, as a runner would."""
    from forge import jobs_db

    found = rows(pool, "SELECT id FROM runners")
    runner = found[0]["id"] if found else add_bare_runner(pool)
    taken = tx(pool, jobs_db.take, runner)
    assert taken is not None
    tx(pool, jobs_db.finish, taken.id, taken.key, state, None)


# --- events -----------------------------------------------------------------------


def test_a_push_is_saved_with_its_event(make_engine, shop):
    head = push(shop, files(BOTH))
    [event] = events(shop.server.pool)
    assert (event["repo_id"], event["kind"], event["branch"], event["commit"]) == (
        shop.id, "push", "main", head)


def test_deleting_a_branch_makes_no_event(make_engine, shop):
    head = push(shop, files(BOTH))
    assert shop.push(head, None, "side").status == 200
    change(shop.server.pool, "DELETE FROM events")
    assert shop.push(None, head, "side").status == 200
    assert events(shop.server.pool) == []


def test_a_push_becomes_a_run_with_jobs_and_pending_checks(make_engine, shop):
    pool = shop.server.pool
    engine = started(make_engine, shop.server)
    head = push(shop, files(flow("push", jobs={"build": [], "test": ["build"]}, name="CI")))
    engine.round()
    assert events(pool) == []
    [run] = runs(pool)
    assert (run["repo_id"], run["number"], run["workflow"], run["title"], run["trigger"],
            run["branch"], run["commit"], run["reports"]) == (
        shop.id, 1, "ci.yml", "CI", "push", "main", head, True)
    assert who(pool, run) == "ada"
    assert {name: job["state"] for name, job in jobs(pool).items()} == {
        "build": "queued", "test": "waiting"}
    assert checks(pool, head) == {"ci / build": "pending", "ci / test": "pending"}
    engine.round()
    assert len(runs(pool)) == 1


def test_each_matching_file_gets_its_own_run(make_engine, shop):
    engine = started(make_engine, shop.server)
    push(shop, files(BOTH, **{".tinyforge/workflows/lint.yml": flow("push"),
                              ".tinyforge/workflows/pr.yml": flow("pull_request")}))
    engine.round()
    assert [run["workflow"] for run in runs(shop.server.pool)] == ["ci.yml", "lint.yml"]


@pytest.mark.parametrize("branch, expected", [("main", 1), ("story-a", 1), ("other", 0),
                                              ("story-a/x", 0)])
def test_push_filters_by_branch(make_engine, shop, branch, expected):
    engine = started(make_engine, shop.server)
    workflow = flow("push", branches=["main", "story-*"])
    push(shop, files(workflow), branch=branch)
    engine.round()
    assert len(runs(shop.server.pool)) == expected


def test_one_run_for_a_commit_pushed_to_two_branches(make_engine, shop):
    engine = started(make_engine, shop.server)
    head = push(shop, files(BOTH))
    assert shop.push(head, None, "copy").status == 200
    engine.round()
    assert made(shop.server.pool) == [("main", head, "push")]
    assert events(shop.server.pool) == []


@pytest.mark.parametrize("workflow, expected", [
    (flow("push"), "push"), (flow("pull_request"), None),
    (flow("workflow_dispatch"), None), (flow(crons=[NIGHTLY]), None)])
def test_a_push_without_a_pull_request_triggers_only_push(make_engine, team, workflow, expected):
    engine = started(make_engine, team.server)
    head = team.branch("story-a", files(workflow))
    engine.round()
    assert made(team.pool) == ([("story-a", head, expected)] if expected else [])
    assert events(team.pool) == []


@pytest.mark.parametrize("workflow, expected", [(flow("pull_request"), "pull request"),
                                                (BOTH, "push")])
def test_a_push_to_the_source_of_a_pull_request_triggers_both(make_engine, team, workflow,
                                                             expected):
    first = team.branch("story-a", files())
    team.open()
    engine = started(make_engine, team.server)
    head = team.branch("story-a", files(workflow), first, old=first)
    engine.round()
    assert made(team.pool) == [("story-a", head, expected)]


@pytest.mark.parametrize("workflow, expected", [(flow("pull_request"), 1), (flow("push"), 0)])
def test_opening_a_pull_request_triggers_pull_request(make_engine, team, workflow, expected):
    head = team.branch("story-a", files(workflow))
    change(team.pool, "DELETE FROM events")
    engine = make_engine(team.server)
    engine.round()
    before = len(runs(team.pool))
    team.open(who="bob")
    [event] = events(team.pool)
    assert (event["kind"], event["branch"], event["commit"]) == ("pull request", "story-a", head)
    engine.round()
    new = runs(team.pool)[before:]
    assert len(new) == expected and events(team.pool) == []
    if expected:
        assert (new[0]["trigger"], who(team.pool, new[0])) == ("pull request", "bob")


def test_a_merge_triggers_push_in_the_name_of_who_merged(make_engine, team):
    engine = started(make_engine, team.server)
    head = team.branch("story-a", files(BOTH))
    team.open()
    engine.round()
    reply = team.merge(head, who="dan")
    assert reply.status == 200, reply.body
    commit = reply.json["commit"]
    engine.round()
    [run] = [run for run in runs(team.pool) if run["commit"] == commit]
    assert (run["branch"], run["trigger"], who(team.pool, run)) == ("main", "push", "dan")


def test_a_pushed_run_carries_the_pushers_name(make_engine, team):
    engine = started(make_engine, team.server)
    push(team.shop, files(BOTH), team.base, branch="story-a", token=team.token["dan"])
    engine.round()
    assert who(team.pool, runs(team.pool)[0]) == "dan"


# --- broken files and damaged repos -----------------------------------------------


def test_a_broken_workflow_is_a_run_with_an_error_and_a_failed_check(make_engine, shop):
    pool = shop.server.pool
    engine = started(make_engine, shop.server)
    broken = flow("push").replace(b"    steps:", b"    imge: x\n    steps:")
    head = push(shop, files(broken, **{".tinyforge/workflows/lint.yml": flow("push")}))
    engine.round()
    bad, good = runs(pool)
    assert bad["workflow"] == "ci.yml" and "imge" in bad["error"] and bad["ended"] is not None
    assert rows(pool, "SELECT * FROM jobs WHERE run_id = %s", bad["id"]) == []
    assert good["workflow"] == "lint.yml" and good["error"] is None
    assert checks(pool, head) == {"ci / file": "failure", "lint / test": "pending"}
    assert shop.push(head, None, "copy").status == 200
    engine.round()
    assert len(runs(pool)) == 2


def damage(shop):
    for path in (shop.folder / "objects").glob("??/*"):
        path.chmod(0o666)
        path.write_bytes(b"junk")


def second_shop(shop, work):
    """The repo ada/tools on the same server."""
    from forge_fixtures import Shop

    from forge import db
    from tgit.repo import init

    reply = shop.server.request("POST", "/api/repos", json={"name": "tools"}, token=shop.ada)
    assert reply.status == 201, reply.body
    other = Shop.__new__(Shop)
    other.server, other.account, other.ada = shop.server, shop.account, shop.ada
    other.path = "/api/repos/ada/tools"
    with shop.server.pool.connection() as conn:
        other.id = db.find_repo(conn, "ada", "tools").id
    other.folder = shop.server.root / "repos" / str(other.id)
    other.local = init(work)
    return other


@pytest.mark.parametrize("by", ["event", "look"])
def test_a_damaged_repo_does_not_stop_the_others(make_engine, shop, tmp_path, by):
    pool = shop.server.pool
    other = second_shop(shop, tmp_path / "tools")
    engine = started(make_engine, shop.server)
    push(shop, files(BOTH))
    head = push(other, files(BOTH))
    damage(shop)
    if by == "look":
        change(pool, "DELETE FROM events")
        engine = make_engine(shop.server)
    engine.round()
    assert [(run["repo_id"], run["commit"]) for run in runs(pool)] == [(other.id, head)]
    assert events(pool) == [], "the event of a repo that can't be read is dropped"


# --- the look ----------------------------------------------------------------------


@pytest.mark.parametrize("workflow, expected", [(BOTH, "push"),
                                                (flow("pull_request"), "pull request")])
def test_the_look_finds_the_lost_event_of_a_pull_request(make_engine, team, workflow, expected):
    head = push(team.shop, files(workflow), team.base, branch="story-a", token=team.token["dan"])
    team.open(who="bob")
    change(team.pool, "DELETE FROM events")
    make_engine(team.server).round()
    [run] = runs(team.pool)
    assert (run["branch"], run["commit"], run["trigger"]) == ("story-a", head, expected)
    assert who(team.pool, run) == "dan", "whoever last moved the branch to this commit"


def test_the_look_uses_the_author_if_nobody_is_known_to_have_pushed(make_engine, team):
    team.branch("story-a", files(BOTH))
    team.open(who="bob")
    change(team.pool, "DELETE FROM events")
    change(team.pool, "DELETE FROM pushes")
    make_engine(team.server).round()
    assert who(team.pool, runs(team.pool)[0]) == "bob"


@pytest.mark.parametrize("known, name", [(True, "dan"), (False, "ada")])
def test_the_look_finds_the_lost_event_of_main(make_engine, team, known, name):
    head = push(team.shop, files(BOTH), team.base, old=team.base, token=team.token["dan"])
    change(team.pool, "DELETE FROM events")
    if not known:
        change(team.pool, "DELETE FROM pushes")
    make_engine(team.server).round()
    assert made(team.pool) == [("main", head, "push")]
    assert who(team.pool, runs(team.pool)[0]) == name


def test_the_look_covers_a_branch_without_a_pull_request(make_engine, team):
    """A lost push is made up on every branch, but only for `push`: nobody opened anything."""
    side = team.branch("side", files(BOTH))
    team.branch("other", files(flow("pull_request")))
    change(team.pool, "DELETE FROM events")
    make_engine(team.server).round()
    assert [(run["branch"], run["commit"], run["trigger"]) for run in runs(team.pool)] == [
        ("side", side, "push")]


def test_the_look_comes_every_minute(make_engine, shop):
    pool = shop.server.pool
    engine = started(make_engine, shop.server)
    push(shop, files(BOTH))
    change(pool, "DELETE FROM events")
    engine.round()
    assert runs(pool) == [], "less than a minute since the last look"
    engine.last_look -= timedelta(seconds=61)
    engine.round()
    assert len(runs(pool)) == 1


# --- schedules ----------------------------------------------------------------------


def schedules(pool):
    return rows(pool, "SELECT *, next > now() AS ahead FROM schedules ORDER BY workflow, cron")


def due(pool):
    change(pool, "UPDATE schedules SET next = now() - interval '3 days'")


def test_main_makes_its_schedules(make_engine, shop):
    pool = shop.server.pool
    engine = started(make_engine, shop.server)
    push(shop, files(flow(crons=[NIGHTLY, "30 4 * * 1"])))
    engine.round()
    assert [(row["repo_id"], row["workflow"], row["cron"], row["ahead"])
            for row in schedules(pool)] == [
        (shop.id, "ci.yml", NIGHTLY, True), (shop.id, "ci.yml", "30 4 * * 1", True)]
    assert runs(pool) == []


def test_another_branch_makes_no_schedule(make_engine, shop):
    engine = started(make_engine, shop.server)
    push(shop, files(flow(crons=[NIGHTLY])), branch="side")
    engine.round()
    assert schedules(shop.server.pool) == []


def test_a_missed_schedule_runs_once_on_main_in_the_owners_name(make_engine, team):
    pool = team.pool
    engine = started(make_engine, team.server)
    head = push(team.shop, files(flow(crons=[NIGHTLY])), team.base, old=team.base,
                token=team.token["bob"])
    engine.round()
    due(pool)
    engine.round()
    [run] = runs(pool)
    assert (run["branch"], run["commit"], run["trigger"], run["reports"]) == (
        "main", head, "schedule", False)
    assert who(pool, run) == "ada" and checks(pool, head) == {}
    assert [row["ahead"] for row in schedules(pool)] == [True]
    engine.round()
    assert len(runs(pool)) == 1


def test_no_second_scheduled_run_while_one_is_unfinished(make_engine, shop):
    pool = shop.server.pool
    engine = started(make_engine, shop.server)
    push(shop, files(flow(crons=[NIGHTLY])))
    engine.round()
    for _ in range(2):
        due(pool)
        engine.round()
    assert len(runs(pool)) == 1
    run_one(pool)
    due(pool)
    engine.round()
    assert len(runs(pool)) == 2


def test_schedules_follow_the_files_of_main(make_engine, shop):
    pool = shop.server.pool
    engine = started(make_engine, shop.server)
    head = push(shop, files(flow(crons=[NIGHTLY, "5 * * * *"])))
    engine.round()
    change(pool, "UPDATE schedules SET next = '2999-01-01Z' WHERE cron = %s", NIGHTLY)
    head = push(shop, files(flow(crons=[NIGHTLY, "*/15 * * * *"])), head, old=head)
    engine.round()
    found = {row["cron"]: row["next"] for row in schedules(pool)}
    assert sorted(found) == ["*/15 * * * *", NIGHTLY]
    assert found[NIGHTLY] == datetime(2999, 1, 1, tzinfo=timezone.utc), "its next stays"
    push(shop, files(), head, old=head)
    engine.round()
    assert schedules(pool) == []


# --- dead runners -------------------------------------------------------------------


def running_job(shop):
    """A job that is with a runner, without the help of an engine."""
    from forge import jobs_db, workflow

    pool = shop.server.pool
    user = rows(pool, "SELECT id FROM users WHERE name = 'ada'")[0]["id"]
    tx(pool, jobs_db.add_run, shop.id, "ci.yml", workflow.read(flow("push"), "ci.yml"), "push",
       "main", "a" * 40, user)
    assert tx(pool, jobs_db.take, add_bare_runner(pool)) is not None


def silent(pool, seconds):
    change(pool, "UPDATE jobs SET alive = now() - %s * interval '1 s'", seconds)


def state(pool):
    return jobs(pool)["test"]["state"]


def test_the_first_round_forgives_silence_and_a_later_one_does_not(make_engine, shop):
    pool = shop.server.pool
    running_job(shop)
    silent(pool, 3600)
    engine = started(make_engine, shop.server)
    assert state(pool) == "running"
    silent(pool, 55)
    engine.round()
    assert state(pool) == "running"
    silent(pool, 61)
    engine.round()
    assert state(pool) == "queued"


def test_a_gap_of_more_than_30_seconds_forgives_too(make_engine, shop):
    pool = shop.server.pool
    engine = started(make_engine, shop.server)
    running_job(shop)
    silent(pool, 3600)
    engine.last_round -= timedelta(seconds=31)
    engine.round()
    assert state(pool) == "running"
    silent(pool, 61)
    engine.round()
    assert state(pool) == "queued"


def test_run_ends_when_stop_is_set(make_engine, shop):
    stop = threading.Event()
    thread = threading.Thread(target=make_engine(shop.server).run, args=(stop,), daemon=True)
    thread.start()
    stop.set()
    thread.join(10)
    assert not thread.is_alive()


# --- checks of workflows and pull requests -----------------------------------------


@pytest.mark.parametrize("who_", ["ada", "amy"])
def test_nobody_reports_the_check_of_a_workflow_by_hand(team, who_):
    reply = team.ask(who_, "POST", f"/commits/{team.base}/checks",
                     {"name": "ci / test", "state": "success"})
    assert refused(reply, 422)
    assert reply.json["error"] == 'names with " / " belong to workflows'
    assert checks(team.pool, team.base) == {}


def test_a_name_with_a_slash_and_no_spaces_is_still_reported_by_hand(team):
    team.ok("ada", "POST", f"/commits/{team.base}/checks", {"name": "ci/test", "state": "success"})


def test_the_check_of_a_workflow_can_be_required(team):
    team.ok("ada", "PUT", "/protection", {"protection": {
        "approvals": 0, "checks": ["ci / test"], "up_to_date": False}})
    assert team.ok("rita", "GET", "/protection")["protection"]["checks"] == ["ci / test"]


@pytest.mark.parametrize("skipped", [False, True])
def test_a_merge_is_blocked_while_the_job_is_pending_or_skipped(make_engine, team, skipped):
    engine = started(make_engine, team.server)
    workflow = flow("push", "pull_request", jobs={"build": [], "test": ["build"]})
    head = team.branch("story-a", files(workflow))
    team.open()
    engine.round()
    assert team.protect(approvals=0, checks=["ci / test"]).status in (200, 204)
    assert refused(team.merge(head), 409, "checks")
    if skipped:
        run_one(team.pool, "failure")
        assert jobs(team.pool)["test"]["state"] == "skipped"
        assert refused(team.merge(head), 409, "checks")
    else:
        run_one(team.pool)
        assert refused(team.merge(head), 409, "checks")
        run_one(team.pool)
        assert team.merge(head).status == 200


# --- rules that nothing else would notice ------------------------------------------


def test_nobody_is_declared_dead_if_forgiving_after_a_pause_failed(make_engine, shop,
                                                                   monkeypatch):
    from forge import jobs_db

    pool = shop.server.pool
    engine = started(make_engine, shop.server)
    running_job(shop)
    silent(pool, 3600)
    engine.last_round -= timedelta(seconds=31)

    def broken(conn):
        raise RuntimeError("forgive failed")

    monkeypatch.setattr(jobs_db, "forgive", broken)
    engine.round()
    assert state(pool) == "running"


@pytest.mark.parametrize("by", ["event", "look"])
def test_a_closed_pull_request_is_not_open(make_engine, team, by):
    workflow = flow("pull_request")
    first = team.branch("story-a", files())
    team.open()
    team.ok("bob", "POST", "/pulls/1/close")
    engine = started(make_engine, team.server)
    head = team.branch("story-a", files(workflow), first, old=first)
    if by == "look":
        change(team.pool, "DELETE FROM events")
        engine = make_engine(team.server)
    engine.round()
    assert [run for run in made(team.pool) if run[1] == head] == []
    assert events(team.pool) == []


def test_a_late_event_of_an_older_commit_of_main_sets_no_schedules(make_engine, shop):
    from forge import jobs_db

    pool = shop.server.pool
    engine = started(make_engine, shop.server)
    old = push(shop, files(flow(crons=["5 * * * *"])))
    push(shop, files(flow(crons=[NIGHTLY])), old, old=old)
    change(pool, "DELETE FROM events WHERE commit = %s", old)
    engine.round()
    assert [row["cron"] for row in schedules(pool)] == [NIGHTLY]
    user = rows(pool, "SELECT id FROM users WHERE name = 'ada'")[0]["id"]
    tx(pool, jobs_db.add_event, shop.id, user, "push", "main", old)
    engine.round()
    assert events(pool) == []
    assert [row["cron"] for row in schedules(pool)] == [NIGHTLY]


def test_an_unfinished_manual_run_does_not_hold_back_the_schedule(make_engine, shop):
    from forge import jobs_db, workflow

    pool = shop.server.pool
    engine = started(make_engine, shop.server)
    content = flow("workflow_dispatch", crons=[NIGHTLY])
    head = push(shop, files(content))
    engine.round()
    user = rows(pool, "SELECT id FROM users WHERE name = 'ada'")[0]["id"]
    tx(pool, jobs_db.add_run, shop.id, "ci.yml", workflow.read(content, "ci.yml"), "manual",
       "main", head, user)
    due(pool)
    engine.round()
    assert [run["trigger"] for run in runs(pool)] == ["manual", "schedule"]


def test_a_branch_whose_look_failed_is_looked_at_again(make_engine, shop, monkeypatch):
    pool = shop.server.pool
    head = push(shop, files(BOTH))
    change(pool, "DELETE FROM events")
    engine = make_engine(shop.server)
    real, calls = engine._read, []

    def fails_once(folder, commit):
        calls.append(commit)
        if len(calls) == 1:
            raise OSError("the disk was busy")
        return real(folder, commit)

    monkeypatch.setattr(engine, "_read", fails_once)
    engine.round()
    assert runs(pool) == [] and calls == [head]
    engine.last_look -= timedelta(seconds=61)
    engine.round()
    assert made(pool) == [("main", head, "push")]
