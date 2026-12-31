"""The tables of deployment (docs/contracts/m8.md, section 2).

What must hold even if our own code is wrong is refused by the database itself.
"""

from datetime import timedelta

import psycopg
import pytest

from forge import db

pytest_plugins = ["forge_fixtures"]

COMMIT, IMAGE = "a" * 40, "sha256:" + "b" * 64


class World:
    """One repo with one release, in a transaction that is never committed."""

    def __init__(self, conn, user_id):
        self.conn, self.user = conn, user_id
        self.repo = db.add_repo(conn, user_id, "shop").id
        self.release = self.add_release()

    def insert(self, table, **values):
        names = ", ".join(values)
        marks = ", ".join(["%s"] * len(values))
        return self.conn.execute(
            f"INSERT INTO {table} ({names}) VALUES ({marks}) RETURNING *", list(values.values())
        ).fetchone()

    def add_release(self, **values):
        row = {"repo_id": self.repo, "number": 1, "commit": COMMIT, "config": "{}"} | values
        return self.insert("releases", **row)[0]

    def deploy(self, stage, state, **values):
        row = {"repo_id": self.repo, "release_id": self.release, "stage": stage, "kind": "next",
               "state": state}
        if state == "running":
            row |= {"key_hash": "k", "alive": "now"}
        if state in ("success", "failure", "cancelled"):
            row["ended"] = "now"
        return self.insert("deployments", **row | values)[0]

    def refuses(self, error, action, /, *args, **values):
        with pytest.raises(error), self.conn.transaction():
            action(*args, **values)


@pytest.fixture
def world(conn, password_hash):
    user = conn.execute(
        "INSERT INTO users (name, password_hash) VALUES ('ada', %s) RETURNING id",
        (password_hash,)).fetchone()[0]
    return World(conn, user)


UNIQUE, CHECK = psycopg.errors.UniqueViolation, psycopg.errors.CheckViolation
FOREIGN, MISSING = psycopg.errors.ForeignKeyViolation, psycopg.errors.NotNullViolation


@pytest.mark.parametrize("stage", ["build", "dev", "qa", "uat", "prod"])
def test_one_running_and_one_queued_for_each_stage(world, stage):
    world.deploy(stage, "running")
    world.deploy(stage, "queued")
    world.refuses(UNIQUE, world.deploy, stage, "running")
    world.refuses(UNIQUE, world.deploy, stage, "queued")


def test_a_release_that_waits_does_not_block_a_rollback(world):
    world.deploy("prod", "waiting")
    world.deploy("prod", "queued", kind="rollback")
    world.deploy("prod", "running")
    world.refuses(UNIQUE, world.deploy, "prod", "waiting")
    world.refuses(UNIQUE, world.deploy, "prod", "queued")


def test_a_log_may_hold_any_byte(world):
    data = bytes(range(256))
    made = world.deploy("dev", "failure", log=data)
    found = world.conn.execute("SELECT log, used FROM deployments WHERE id = %s", (made,))
    assert found.fetchone() == (data, timedelta(0))


def test_finished_ones_and_other_stages_and_repos_do_not_count(world):
    for state in ("success", "failure", "cancelled") * 2:
        world.deploy("dev", state)
    world.deploy("dev", "running")
    world.deploy("qa", "running")
    other = db.add_repo(world.conn, world.user, "other").id
    theirs = world.add_release(repo_id=other)
    world.deploy("dev", "running", repo_id=other, release_id=theirs)


def test_an_update_is_refused_like_an_insert(world):
    world.deploy("dev", "running")
    queued = world.deploy("dev", "queued")
    world.refuses(
        UNIQUE, world.conn.execute,
        "UPDATE deployments SET state = 'running', key_hash = 'k', alive = now() WHERE id = %s",
        (queued,))


def test_only_prod_waits_for_an_approval(world):
    for stage in ("build", "dev", "qa", "uat"):
        world.refuses(CHECK, world.deploy, stage, "waiting")


def test_a_running_one_has_a_key_and_was_heard(world):
    world.refuses(CHECK, world.deploy, "dev", "running", key_hash=None)
    world.refuses(CHECK, world.deploy, "dev", "running", alive=None)


def test_ended_belongs_to_the_finished_ones(world):
    for state in ("success", "failure", "cancelled"):
        world.refuses(CHECK, world.deploy, "dev", state, ended=None)
    for state in ("queued", "running"):
        world.refuses(CHECK, world.deploy, "dev", state, ended="now")
    world.refuses(CHECK, world.deploy, "prod", "waiting", ended="now")


def test_unknown_words(world):
    world.refuses(CHECK, world.deploy, "test", "queued")
    world.refuses(CHECK, world.deploy, "dev", "done")
    world.refuses(CHECK, world.deploy, "dev", "queued", kind="first")


def test_a_deployment_needs_its_release(world):
    world.refuses(FOREIGN, world.deploy, "dev", "queued", release_id=world.release + 1000)


def test_a_deployment_can_not_name_the_release_of_another_repo(world):
    other = db.add_repo(world.conn, world.user, "other").id
    world.refuses(FOREIGN, world.deploy, "dev", "queued", repo_id=other)


def test_one_release_for_each_commit_and_number(world):
    world.refuses(UNIQUE, world.add_release, number=2)
    world.refuses(UNIQUE, world.add_release, commit="c" * 40)
    world.add_release(number=2, commit="c" * 40)


def test_a_release_has_a_config_or_an_error(world):
    world.refuses(CHECK, world.add_release, number=2, commit="c" * 40, config=None)
    world.refuses(CHECK, world.add_release, number=2, commit="c" * 40, error="bad")
    world.add_release(number=2, commit="c" * 40, config=None, error="bad")


def test_images_and_commits_are_full_hashes(world):
    row = {"number": 2, "commit": "c" * 40}
    for bad in ("shop:latest", IMAGE[:-1], IMAGE + "b", IMAGE[7:], IMAGE.upper(), IMAGE + "\n"):
        world.refuses(CHECK, world.add_release, **row, image_id=bad)
    for bad in ("main", "c" * 39, "C" * 40):
        world.refuses(CHECK, world.add_release, number=2, commit=bad)
    world.refuses(CHECK, world.add_release, number=0, commit="c" * 40)
    world.add_release(**row, image_id=IMAGE)


def test_a_repo_has_one_slot_of_ten(world):
    for bad in (-1, 10, None):
        world.refuses((CHECK, MISSING), world.insert, "targets", repo_id=world.repo, slot=bad,
                      is_on=True)
    row = world.insert("targets", repo_id=world.repo, slot=0, is_on=True)
    assert row == (world.repo, 0, True, False)  # not automatic unless somebody says so
    world.refuses(UNIQUE, world.insert, "targets", repo_id=world.repo, slot=1, is_on=True)
    other = db.add_repo(world.conn, world.user, "other").id
    world.refuses(UNIQUE, world.insert, "targets", repo_id=other, slot=0, is_on=True)


def test_deployers_have_their_own_names_and_tokens(world):
    world.insert("deployers", name="mine", token_hash="t")
    world.refuses(UNIQUE, world.insert, "deployers", name="mine", token_hash="y")
    world.refuses(UNIQUE, world.insert, "deployers", name="other", token_hash="t")
