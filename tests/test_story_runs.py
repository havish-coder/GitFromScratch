"""M7 acceptance story: a red check blocks, a fix turns it green, the merge goes through.

A real server, `Engine.round()` by hand, and the real `runner.work.do` and `runner.client.Client`.
Only the container is pretend: it reads the tar it is given, and "fails the tests" if the file
`test_story` in it says so.
"""

import tarfile

import pytest

from pull_helpers import refused, team  # noqa: F401  (team is a fixture)
from run_helpers import change, checks, clean_runners, files, flow, jobs, rows, runs, tx

pytest_plugins = ["forge_fixtures"]

WORKFLOW = flow("push", "pull_request")
FAILING, PASSING = b"assert False\n", b"assert True\n"


@pytest.fixture(autouse=True)
def quiet_start(pool, monkeypatch):
    clean_runners(pool)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")


class PretendBox:
    """One container. `script` is called for each step, with `write`, and gives the exit code."""

    def __init__(self, script):
        self.script = script

    def run(self, command, write):
        return self.script(command, write)

    def why(self, *args):
        return None

    def close(self):
        pass


def open_box(job, files):
    with tarfile.open(fileobj=files) as tar:
        test = tar.extractfile("work/test_story").read()

    def script(command, write):
        write(b"1 failed\n" if test == FAILING else b"1 passed\n")
        return 1 if test == FAILING else 0

    return PretendBox(script)


def client(team, name="box"):
    from forge import auth, jobs_db
    from runner.client import Client

    token = f"token-of-{name}"
    tx(team.pool, jobs_db.add_runner, name, auth._token_hash(token))
    return Client(f"http://127.0.0.1:{team.server.port}", token)


def work_off(runner):
    """Do every queued job; what the runner said about each."""
    from runner import work

    said = []
    while (job := runner.take()) is not None:
        said.append(work.do(runner, job, open_box))
        assert len(said) < 20, "the queue never empties"
    return said


def engine_of(team):
    from forge.engine import Engine

    return Engine(team.pool, team.server.storage)


def story(content):
    return files(WORKFLOW, test_story=content)


def check_of(team):
    [check] = team.show()["checks"]
    assert (check["name"], check["required"]) == ("ci / test", True)
    return check["state"]


def test_a_red_check_blocks_and_a_fix_lets_the_merge_through(team):
    engine, runner = engine_of(team), client(team)
    team.on_main(story(PASSING))
    engine.round()
    assert work_off(runner) == ["success"]
    assert team.protect(0, ["ci / test"]).status in (200, 204)

    head = team.branch("story-a", story(FAILING), team.main)
    team.open()
    engine.round()
    assert check_of(team) == "pending"
    refused(team.merge(head), 409, "checks")
    assert work_off(runner) == ["failure: step 1 ended with 1"]
    assert check_of(team) == "failure"
    refused(team.merge(head), 409, "checks")
    assert team.shop.branches()["main"] == team.main

    fixed = team.branch("story-a", story(PASSING), head, old=head)
    engine.round()
    assert check_of(team) == "pending"
    assert work_off(runner) == ["success"]
    assert check_of(team) == "success"
    reply = team.merge(fixed)
    assert reply.status == 200, reply.body

    merged = team.shop.branches()["main"]
    assert merged not in (team.main, fixed)
    engine.round()
    [last] = [run for run in runs(team.pool) if run["commit"] == merged]
    assert (last["branch"], last["trigger"]) == ("main", "push")
    assert checks(team.pool, merged) == {"ci / test": "pending"}
    assert work_off(runner) == ["success"]
    assert checks(team.pool, merged) == {"ci / test": "success"}


def test_a_runner_that_vanishes_loses_its_job_and_its_late_result(team):
    from runner import work
    from runner.client import Stop

    engine, first, second = engine_of(team), client(team, "one"), client(team, "two")
    team.on_main(story(PASSING))
    engine.round()
    job = first.take()

    def vanishing(job, files):
        def script(command, write):
            change(team.pool, "UPDATE jobs SET alive = now() - interval '61 seconds'")
            engine.round()  # the same engine: a new one would forgive the silence
            assert jobs(team.pool)["test"]["state"] == "queued"
            assert work_off(second) == ["success"]
            return 1  # the first runner would now report a failure

        return PretendBox(script)

    assert work.do(first, job, vanishing) == "stop"
    with pytest.raises(Stop):
        first.finish(job, "failure", "too late")
    with pytest.raises(Stop):
        first.log(job, 0, b"too late")
    found = jobs(team.pool)["test"]
    assert (found["state"], found["tries"], found["reason"]) == ("success", 2, None)
    assert checks(team.pool, team.main) == {"ci / test": "success"}
    assert rows(team.pool, "SELECT count(*) AS n FROM runs WHERE ended IS NULL")[0]["n"] == 0
