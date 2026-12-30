"""How a commit of main becomes a release, with the real server and engine (m8.md, section 4)."""

import pytest

from deploy_helpers import rules
from run_helpers import change, clean_runners, files, flow, rows, tx
from test_engine import push, run_one

pytest_plugins = ["forge_fixtures"]

DEPLOY = b"image: tinyforge/job\nstart: run\nport: 8000\nsmoke: /\n"
PATH = ".tinyforge/deploy.yml"
PUSH = flow("push")


class World:
    def __init__(self, shop):
        from forge.engine import Engine

        self.shop, self.pool = shop, shop.server.pool
        clean_runners(self.pool)
        self.engine = Engine(self.pool, shop.server.storage)
        self.repo = rows(self.pool, "SELECT id FROM repos")[0]["id"]
        self.folder = shop.server.storage.folder(self.repo)
        self.turn(True)

    def turn(self, is_on):
        tx(self.pool, rules().turn, self.repo, is_on, False)

    def push(self, *parents, old=None, branch="main", workflow=PUSH, deploy=DEPLOY, **more):
        content = files(workflow, **{PATH: deploy}, **more)
        if deploy is None:
            del content[PATH]
        return push(self.shop, content, *parents, old=old, branch=branch)

    def why(self):
        from forge import deploys

        with self.pool.connection() as conn:
            return deploys.candidate(conn, self.folder, self.repo, deploys.newest(self.folder))[1]

    def releases(self):
        self.engine.round()
        return [row["commit"] for row in rows(self.pool, "SELECT * FROM releases ORDER BY number")]


@pytest.fixture
def world(shop):
    return World(shop)


def test_a_green_commit_of_main_becomes_a_release(world):
    assert world.why() == "there is no commit yet"
    assert world.releases() == []
    head = world.push()
    assert world.why() == "its workflows are still running"  # not even looked at
    assert world.releases() == []
    assert world.why() == "its workflows are still running"
    run_one(world.pool)
    assert world.why() is None
    assert world.releases() == [head] == world.releases()
    [build] = rows(world.pool, "SELECT * FROM deployments")
    assert (build["stage"], build["state"]) == ("build", "queued")


@pytest.mark.parametrize("workflow, deploy, why", [
    (PUSH, None, "this commit has no .tinyforge/deploy.yml"),
    (None, DEPLOY, "no workflow ran for it"),
    (b"broken", DEPLOY, "a workflow failed"),
    (flow("workflow_dispatch"), DEPLOY, "no workflow ran for it"),
])
def test_why_there_is_no_release(world, workflow, deploy, why):
    world.push(workflow=workflow, deploy=deploy)
    assert world.releases() == []
    assert world.why() == why


def test_a_red_commit_is_no_release_until_it_is_green(world):
    from forge import jobs_db, workflow

    head = world.push()
    world.releases()
    run_one(world.pool, "failure")
    assert world.releases() == [] and world.why() == "a workflow failed"
    [old] = rows(world.pool, "SELECT * FROM runs")
    tx(world.pool, jobs_db.add_run, world.repo, "ci.yml", workflow.read(PUSH, "ci.yml"), "push",
       "main", head, old["user_id"], old["id"])  # Run again
    assert world.releases() == [] and world.why() == "its workflows are still running"
    run_one(world.pool)
    assert world.releases() == [head]


def test_every_workflow_has_to_be_green(world):
    head = world.push(**{".tinyforge/workflows/lint.yml": PUSH})
    world.releases()
    run_one(world.pool)
    assert world.releases() == [] and world.why() == "its workflows are still running"
    run_one(world.pool)
    assert world.releases() == [head]


MAIN_ONLY = {".tinyforge/workflows/main.yml": flow("push", branches=["main"])}


def test_a_commit_that_was_green_on_a_branch_waits_for_the_workflows_of_main(world):
    base = world.push()
    world.releases()
    run_one(world.pool)
    assert world.releases() == [base]
    head = world.push(base, branch="story", **MAIN_ONLY)
    world.releases()
    run_one(world.pool)  # only ci.yml ran: main.yml is not for this branch
    assert world.shop.push(head, base, "main").status == 200
    change(world.pool, "DELETE FROM events")  # main has moved, and its event isn't there yet
    assert world.releases() == [base] and world.why() == "its workflows are still running"
    world.engine.last_look = None  # finds what the event would have made
    assert world.releases() == [base] and world.why() == "its workflows are still running"
    run_one(world.pool)
    assert world.releases() == [base, head]


def test_a_workflow_that_is_not_for_main_is_not_waited_for(world):
    head = world.push(**{".tinyforge/workflows/other.yml": flow("push", branches=["x"]),
                         ".tinyforge/workflows/pr.yml": flow("pull_request"),
                         ".tinyforge/workflows/hand.yml": flow("workflow_dispatch")})
    world.releases()
    run_one(world.pool)
    assert world.why() is None and world.releases() == [head]


def test_only_main_and_only_its_newest_commit(world):
    first = world.push()
    world.releases()
    second = world.push(first, old=first, g=b"2\n")
    story = world.push(second, branch="story", g=b"3\n")
    world.engine.round()
    for _ in range(3):
        run_one(world.pool)
    assert world.releases() == [second]
    assert story != second


def test_a_bad_deploy_file_is_a_release_with_an_error(world):
    world.push(deploy=b"image: x\n")
    world.releases()
    run_one(world.pool)
    assert len(world.releases()) == 1
    assert "start" in rows(world.pool, "SELECT error FROM releases")[0]["error"]
    assert rows(world.pool, "SELECT * FROM deployments") == []


def test_nothing_happens_while_it_is_off(world):
    head = world.push()
    world.releases()
    run_one(world.pool)
    world.turn(False)
    assert world.releases() == []
    world.turn(True)
    assert world.releases() == [head]


def test_the_round_notices_silence_and_forgives_after_a_start(world):
    from deploy_helpers import clean_deployers
    from forge.engine import Engine

    deployer = clean_deployers(world.pool)  # first: it empties the deployments too
    world.push()
    world.releases()
    run_one(world.pool)
    world.releases()
    tx(world.pool, rules().take, deployer)

    def state(engine):
        change(world.pool, "UPDATE deployments SET alive = now() - interval '61 seconds'"
               " WHERE state = 'running'")
        engine.round()
        return rows(world.pool, "SELECT state FROM deployments")[0]["state"]

    assert state(Engine(world.pool, world.engine.storage)) == "running"  # its first round
    assert state(world.engine) == "queued"


def test_a_repo_that_can_not_be_read_stops_nobody_and_is_logged_once(world, caplog):
    head = world.push()
    world.releases()
    run_one(world.pool)
    path = world.folder / "objects" / head[:2] / head[2:]
    data = path.read_bytes()
    path.chmod(0o666)
    path.write_bytes(b"broken")
    for _ in range(3):
        assert world.releases() == []
    assert sum("release of repo" in record.getMessage() for record in caplog.records) == 1
    path.write_bytes(data)
    assert world.releases() == [head]
