"""M7 `forge.jobs_db`: the life of a job (contract m7.md, sections 2 and 5)."""

import threading
import time

import pytest

from run_helpers import (add_bare_runner, change, checks, clean_runners, flow, jobs, rows, runs,
                         together, tx)

pytest_plugins = ["forge_fixtures"]

COMMIT = "a" * 40
CHAIN = {"a": [], "b": ["a"], "c": ["b"], "d": ["c"]}
DIAMOND = {"a": [], "b": ["a"], "c": ["a"], "d": ["b", "c"]}


class World:
    """A repo, a runner, and the functions of jobs_db, each call in its own transaction."""

    def __init__(self, pool, password_hash):
        from forge import db, jobs_db

        self.pool, self.db = pool, jobs_db
        self.Lost = jobs_db.Lost
        clean_runners(pool)
        with pool.connection() as conn:
            self.user = db.add_user(conn, "ada", password_hash).id
            self.repo = db.add_repo(conn, self.user, "shop").id
        self.runner = add_bare_runner(pool)

    def add(self, needs=None, commit=COMMIT, trigger="push", file="ci.yml", again_of=None,
            workflow=None, repo=None):
        if workflow is None:
            from forge import workflow as reader

            workflow = reader.read(flow("push", "workflow_dispatch", jobs=needs), file)
        return tx(self.pool, self.db.add_run, repo or self.repo, file, workflow, trigger, "main",
                  commit, self.user, again_of=again_of)

    def take(self):
        return tx(self.pool, self.db.take, self.runner)

    def finish(self, taken, state="success", reason=None):
        tx(self.pool, self.db.finish, taken.id, taken.key, state, reason)

    def beat(self, taken, start=None, data=b""):
        return tx(self.pool, self.db.heartbeat, taken.id, taken.key, start, data)

    def cancel(self, run_id):
        tx(self.pool, self.db.cancel_run, run_id)

    def dead(self):
        return tx(self.pool, self.db.dead_jobs)

    def silent(self, job_id, seconds):
        change(self.pool, "UPDATE jobs SET alive = now() - %s * interval '1 s' WHERE id = %s",
               seconds, job_id)

    def job(self, job_id):
        return rows(self.pool, "SELECT * FROM jobs WHERE id = %s", job_id)[0]

    def name(self, taken):
        """Which job this is: the order of jobs that need nothing of each other is free."""
        return self.job(taken.id)["name"]

    def states(self, run_id):
        return {name: job["state"] for name, job in jobs(self.pool, run_id).items()}

    def run(self, run_id):
        return rows(self.pool, "SELECT * FROM runs WHERE id = %s", run_id)[0]

    def log(self, taken):
        parts = rows(self.pool, "SELECT start, data FROM log_parts WHERE job_id = %s AND try = %s"
                     " ORDER BY start", taken.id, self.job(taken.id)["tries"])
        return b"".join(bytes(part["data"]) for part in parts)


@pytest.fixture
def world(pool, password_hash):
    return World(pool, password_hash)


# --- events and runs ------------------------------------------------------------


def test_add_event_saves_a_row_and_does_not_commit(world):
    with world.pool.connection() as conn:
        world.db.add_event(conn, world.repo, world.user, "push", "main", COMMIT)
        conn.rollback()
    assert rows(world.pool, "SELECT * FROM events") == []
    tx(world.pool, world.db.add_event, world.repo, world.user, "pull request", "story", COMMIT)
    [event] = rows(world.pool, "SELECT * FROM events")
    assert (event["repo_id"], event["user_id"], event["kind"], event["branch"], event["commit"]) == (
        world.repo, world.user, "pull request", "story", COMMIT)


def test_add_run_makes_the_run_its_jobs_and_pending_checks(world):
    run = world.run(world.add(DIAMOND))
    assert (run["number"], run["workflow"], run["title"], run["trigger"], run["branch"],
            run["commit"], run["user_id"], run["reports"], run["error"], run["ended"]) == (
        1, "ci.yml", "ci.yml", "push", "main", COMMIT, world.user, True, None, None)
    found = jobs(world.pool, run["id"])
    assert world.states(run["id"]) == {"a": "queued", "b": "waiting", "c": "waiting",
                                       "d": "waiting"}
    assert sorted(found["d"]["needs"]) == ["b", "c"]
    assert found["a"]["image"] == "tinyforge/job" and found["a"]["steps"] == ["pytest -q"]
    assert checks(world.pool, COMMIT) == {f"ci / {name}": "pending" for name in "abcd"}


@pytest.mark.parametrize("trigger", ["schedule", "manual"])
def test_a_run_of_a_schedule_or_the_button_writes_no_check(world, trigger):
    run = world.run(world.add(trigger=trigger))
    assert run["reports"] is False
    taken = world.take()
    world.finish(taken)
    assert checks(world.pool, COMMIT) == {}


def test_a_bad_workflow_is_a_finished_run_with_a_failed_check(world):
    from forge.workflow import BadWorkflow

    bad = BadWorkflow('jobs.test: unknown key "imge"')
    run = world.run(world.add(workflow=bad))
    assert run["error"] == 'jobs.test: unknown key "imge"' and run["ended"] is not None
    assert jobs(world.pool) == {}
    assert checks(world.pool, COMMIT) == {"ci / file": "failure"}
    assert world.add(workflow=bad, trigger="pull request") is None
    assert world.take() is None


def test_one_run_for_each_workflow_and_commit(world):
    first = world.add()
    assert world.add() is None and world.add(trigger="pull request") is None
    assert world.add(file="lint.yml") is not None
    world.finish(world.take())
    assert world.add() is None, "a finished one counts as well"
    assert [(run["number"], run["id"] == first) for run in runs(world.pool)] == [
        (1, True), (2, False)]
    assert checks(world.pool, COMMIT)["ci / test"] == "success"


def test_run_again_waits_until_the_one_going_has_ended(world):
    first = world.add()
    assert world.add(again_of=first) is None, "runs_going: at most one of them"
    world.finish(world.take(), "failure", "step 1 ended with 1")
    second = world.add(again_of=first)
    assert second is not None and world.run(second)["again_of"] == first
    assert checks(world.pool, COMMIT) == {"ci / test": "pending"}


def test_scheduled_runs_of_one_commit_may_be_many(world):
    assert world.add(trigger="schedule") != world.add(trigger="schedule")
    assert len(runs(world.pool)) == 2


@pytest.mark.parametrize("again_of, ended", [(False, "NULL"), (False, "now()"), (True, "NULL")])
def test_the_unique_indexes_refuse_a_second_row(world, again_of, ended):
    from psycopg.errors import UniqueViolation

    first = world.add()
    if again_of is False and ended == "now()":  # runs_once alone: both are finished
        world.finish(world.take())
    with pytest.raises(UniqueViolation):
        change(world.pool,
               "INSERT INTO runs (repo_id, number, workflow, title, trigger, again_of, branch,"
               f" commit, user_id, reports, ended) SELECT repo_id, 99, workflow, title, trigger,"
               f" %s::bigint, branch, commit, user_id, reports, {ended} FROM runs WHERE id = %s",
               first if again_of else None, first)


def test_runs_added_at_the_same_moment_get_their_own_numbers(world):
    made = together(*[lambda n=n: world.add(commit=f"{n}" * 40) for n in range(8)])
    assert all(isinstance(run, int) for run in made), made
    assert sorted(run["number"] for run in runs(world.pool)) == list(range(1, 9))


def test_the_same_run_added_at_the_same_moment_is_made_once(world):
    made = together(*[world.add for _ in range(6)])
    assert sorted(made, key=str)[1:] == [None] * 5 and len(runs(world.pool)) == 1, made


# --- take ------------------------------------------------------------------------


def test_take_hands_out_the_oldest_queued_job_with_a_key(world):
    world.add({"b": [], "a": []})
    first = min(jobs(world.pool).values(), key=lambda job: job["id"])
    taken = world.take()
    assert (taken.id, taken.repo_id, taken.commit, taken.image, list(taken.steps)) == (
        first["id"], world.repo, COMMIT, "tinyforge/job", ["pytest -q"])
    job = world.job(taken.id)
    assert (job["state"], job["tries"], job["runner_id"], job["used"].total_seconds(),
            job["log_size"]) == ("running", 1, world.runner, 0, 0)
    assert job["alive"] is not None
    assert job["key_hash"] and job["key_hash"] != taken.key, "only the key's hash is kept"
    other = world.take()
    assert other.id != taken.id and other.key != taken.key
    assert world.take() is None
    assert checks(world.pool, COMMIT) == {"ci / a": "pending", "ci / b": "pending"}


def test_run_number_21_waits_until_an_older_run_ends(world):
    made = [world.add(commit=f"{n:040x}") for n in range(1, 22)]
    taken = [world.take() for _ in range(20)]
    assert all(taken) and world.take() is None
    assert world.states(made[20]) == {"test": "queued"}, "it is saved and waits"
    world.finish(taken[7])
    last = world.take()
    assert last is not None and world.job(last.id)["run_id"] == made[20]


def test_the_limit_of_20_runs_is_for_each_repo(world):
    from forge import db

    with world.pool.connection() as conn:
        other = db.add_repo(conn, world.user, "tools").id
    for n in range(1, 22):
        world.add(commit=f"{n:040x}")
    mine = world.add(repo=other)
    taken = [world.take() for _ in range(21)]
    assert world.job(taken[-1].id)["run_id"] == mine and world.take() is None


def test_8_takers_and_40_jobs_each_is_taken_once(world):
    for n in range(1, 5):
        world.add({f"j{i}": [] for i in range(10)}, commit=f"{n}" * 40)
    runners = [add_bare_runner(world.pool, f"box{n}") for n in range(8)]

    def taker(runner):
        found = []
        while (taken := tx(world.pool, world.db.take, runner)) is not None:
            found.append(taken.id)
        return found

    results = together(*[lambda r=r: taker(r) for r in runners])
    assert all(isinstance(found, list) for found in results), results
    everything = [job for found in results for job in found]
    assert len(everything) == 40 and len(set(everything)) == 40
    assert all(job["tries"] == 1 for job in rows(world.pool, "SELECT tries FROM jobs"))


# --- heartbeat and the log -------------------------------------------------------


def test_used_grows_by_the_time_since_the_last_heartbeat(world):
    world.add()
    taken = world.take()
    world.silent(taken.id, 5)
    assert world.beat(taken) == 0
    job = world.job(taken.id)
    assert 5 <= job["used"].total_seconds() < 8
    world.silent(taken.id, 0)
    world.beat(taken)
    assert world.job(taken.id)["used"].total_seconds() < 9


def test_used_grows_by_at_most_15_seconds(world):
    world.add()
    taken = world.take()
    for total in (15, 30):
        world.silent(taken.id, 50)
        world.beat(taken)
        assert world.job(taken.id)["used"].total_seconds() == total


@pytest.mark.parametrize("used, over", [("10 minutes 30 seconds", False),
                                        ("10 minutes 59 seconds", True)])
def test_a_job_fails_over_11_minutes(world, used, over):
    run = world.add({"a": [], "b": ["a"]})
    taken = world.take()
    change(world.pool, "UPDATE jobs SET used = %s::interval WHERE id = %s", used, taken.id)
    world.silent(taken.id, 5)
    with world.pool.connection() as conn:  # commits, also if heartbeat says Lost
        try:
            world.db.heartbeat(conn, taken.id, taken.key)
        except world.Lost:
            assert over
    job = world.job(taken.id)
    if not over:
        assert job["state"] == "running"
        return
    assert (job["state"], job["reason"]) == ("failure", "took more than 10 minutes")
    assert world.states(run)["b"] == "skipped" and world.run(run)["ended"] is not None
    assert checks(world.pool, COMMIT) == {"ci / a": "failure", "ci / b": "failure"}
    with pytest.raises(world.Lost):
        world.beat(taken)


def test_the_log_is_added_piece_by_piece(world):
    world.add()
    taken = world.take()
    assert world.beat(taken, 0, b"one\x00\xff\n") == 6
    assert world.beat(taken, 6, b"two\n") == 10
    assert world.log(taken) == b"one\x00\xff\ntwo\n" and world.job(taken.id)["log_size"] == 10


@pytest.mark.parametrize("start, data", [(0, b"abcdef"), (3, b"defXYZ"), (0, b"abcdefghij")])
def test_a_piece_sent_twice_or_overlapping_stores_nothing(world, start, data):
    world.add()
    taken = world.take()
    world.beat(taken, 0, b"abcdef")
    assert world.beat(taken, start, data) == 6
    assert world.log(taken) == b"abcdef" and world.job(taken.id)["log_size"] == 6


def test_a_gap_in_the_log_is_refused(world):
    world.add()
    taken = world.take()
    world.beat(taken, 0, b"abc")
    try:  # the contract names no error for this; over HTTP it is 422
        world.beat(taken, 4, b"late")
    except Exception as error:
        assert not isinstance(error, world.Lost), "the key still counts"
    assert world.log(taken) == b"abc" and world.job(taken.id)["log_size"] == 3


def test_every_try_has_its_own_log(world):
    world.add()
    first = world.take()
    world.beat(first, 0, b"first try\n")
    world.silent(first.id, 61)
    world.dead()
    second = world.take()
    assert world.job(second.id)["log_size"] == 0
    assert world.beat(second, 0, b"second\n") == 7
    assert world.log(second) == b"second\n"
    kept = rows(world.pool, "SELECT try, data FROM log_parts ORDER BY try, start")
    assert [(part["try"], bytes(part["data"])) for part in kept] == [
        (1, b"first try\n"), (2, b"second\n")]


# --- silence ---------------------------------------------------------------------


def test_a_job_silent_for_less_than_60_seconds_stays(world):
    world.add()
    taken = world.take()
    world.silent(taken.id, 55)
    assert world.dead() == 0 and world.job(taken.id)["state"] == "running"


def test_a_silent_job_is_queued_again_and_fails_the_third_time(world):
    run = world.add({"a": [], "b": ["a"]})
    keys = []
    for attempt in (1, 2, 3):
        taken = world.take()
        keys.append(taken.key)
        assert world.job(taken.id)["tries"] == attempt
        world.silent(taken.id, 61)
        assert world.dead() == 1
        if attempt < 3:
            assert world.job(taken.id)["state"] == "queued"
            assert checks(world.pool, COMMIT)["ci / a"] == "pending"
    job = world.job(taken.id)
    assert (job["state"], job["reason"]) == ("failure", "the runner went silent 3 times")
    assert world.states(run)["b"] == "skipped" and world.run(run)["ended"] is not None
    assert checks(world.pool, COMMIT) == {"ci / a": "failure", "ci / b": "failure"}
    assert len(set(keys)) == 3 and world.take() is None and world.dead() == 0


def test_an_old_key_is_lost_after_a_new_hand_out(world):
    world.add()
    old = world.take()
    world.silent(old.id, 61)
    world.dead()
    new = world.take()
    with pytest.raises(world.Lost):
        world.beat(old, 0, b"from the old one")
    with pytest.raises(world.Lost):
        world.finish(old)
    assert world.job(new.id)["state"] == "running" and world.log(new) == b""
    world.finish(new)
    with pytest.raises(world.Lost):
        world.finish(old)


def test_forgive_gives_every_running_job_new_time(world):
    world.add()
    taken = world.take()
    world.silent(taken.id, 3600)
    tx(world.pool, world.db.forgive)
    assert world.dead() == 0 and world.job(taken.id)["state"] == "running"
    assert world.job(taken.id)["used"].total_seconds() == 0


# --- finish and what follows -----------------------------------------------------


@pytest.mark.parametrize("state, check", [("success", "success"), ("failure", "failure")])
def test_finish_writes_state_check_and_end(world, state, check):
    run = world.add()
    taken = world.take()
    world.finish(taken, state, None if state == "success" else "step 1 ended with 1")
    job = world.job(taken.id)
    assert job["state"] == state and job["ended"] is not None
    assert job["reason"] == (None if state == "success" else "step 1 ended with 1")
    assert checks(world.pool, COMMIT) == {"ci / test": check}
    assert world.run(run)["ended"] is not None


def test_finish_does_not_commit(world):
    run = world.add({"a": [], "b": ["a"]})
    taken = world.take()
    with world.pool.connection() as conn:
        world.db.finish(conn, taken.id, taken.key, "success")
        conn.rollback()
    assert world.states(run) == {"a": "running", "b": "waiting"}
    assert checks(world.pool, COMMIT) == {"ci / a": "pending", "ci / b": "pending"}


def test_finish_twice_with_the_same_key_changes_nothing(world):
    world.add()
    taken = world.take()
    world.finish(taken, "failure", "step 1 ended with 1")
    before = world.job(taken.id), rows(world.pool, "SELECT * FROM checks")
    world.finish(taken, "failure", "step 1 ended with 1")
    assert (world.job(taken.id), rows(world.pool, "SELECT * FROM checks")) == before
    with pytest.raises(world.Lost):
        world.finish(taken, "success")
    with pytest.raises(world.Lost):
        world.beat(taken)
    assert world.job(taken.id)["state"] == "failure"


def test_a_chain_is_queued_one_after_another(world):
    run = world.add(CHAIN)
    for name in "abcd":
        assert world.states(run)[name] == "queued"
        assert world.run(run)["ended"] is None
        taken = world.take()
        assert world.take() is None
        world.finish(taken)
    assert set(world.states(run).values()) == {"success"}
    assert world.run(run)["ended"] is not None


def test_a_failure_skips_the_whole_chain(world):
    run = world.add(CHAIN)
    world.finish(world.take(), "failure", "step 1 ended with 1")
    assert world.states(run) == {"a": "failure", "b": "skipped", "c": "skipped", "d": "skipped"}
    assert all(job["ended"] for job in jobs(world.pool, run).values())
    assert world.run(run)["ended"] is not None
    assert checks(world.pool, COMMIT) == {f"ci / {name}": "failure" for name in "abcd"}


def test_in_a_diamond_one_failure_skips_the_join_and_not_the_other_side(world):
    run = world.add(DIAMOND)
    world.finish(world.take())
    both = {world.name(taken): taken for taken in (world.take(), world.take())}
    first, second = both["b"], both["c"]
    world.finish(first, "failure", "step 1 ended with 1")
    assert world.states(run) == {"a": "success", "b": "failure", "c": "running", "d": "skipped"}
    assert world.run(run)["ended"] is None
    world.finish(second)
    assert world.run(run)["ended"] is not None
    assert checks(world.pool, COMMIT) == {
        "ci / a": "success", "ci / b": "failure", "ci / c": "success", "ci / d": "failure"}


def test_a_finish_waits_for_the_other_one_of_the_same_run(world):
    """Without the lock on the run each would think the other isn't done."""
    run = world.add({"a": [], "b": [], "c": ["a", "b"]})
    first, second = world.take(), world.take()
    failed = []

    def other():
        try:
            world.finish(second)
        except Exception as error:
            failed.append(error)

    thread = threading.Thread(target=other, daemon=True)
    with world.pool.connection() as conn:
        conn.execute("SET LOCAL lock_timeout = '10s'")
        world.db.finish(conn, first.id, first.key, "success")
        thread.start()
        thread.join(0.7)
        assert thread.is_alive(), "it didn't wait for the run's lock"
    thread.join(15)
    assert not thread.is_alive() and not failed, failed
    assert world.states(run)["c"] == "queued"


def test_two_jobs_that_finish_together_free_the_third(world):
    for n in range(1, 11):
        run = world.add({"a": [], "b": [], "c": ["a", "b"]}, commit=f"{n:040x}")
        first, second = world.take(), world.take()
        results = together(lambda: world.finish(first), lambda: world.finish(second))
        assert results == [None, None], results
        assert world.states(run)["c"] == "queued", f"round {n}"
        world.finish(world.take())
        assert world.run(run)["ended"] is not None


# --- cancel ----------------------------------------------------------------------


def test_cancel_ends_every_unfinished_job_and_leaves_the_finished(world):
    run = world.add({"a": [], "b": [], "c": [], "d": ["b"]})
    done, running = world.take(), world.take()
    world.finish(done)
    first = world.name(done)
    world.cancel(run)
    assert world.states(run) == {name: "success" if name == first else "cancelled"
                                 for name in "abcd"}
    assert world.run(run)["ended"] is not None and world.take() is None
    assert checks(world.pool, COMMIT) == {
        f"ci / {name}": "success" if name == first else "failure" for name in "abcd"}
    with pytest.raises(world.Lost):
        world.beat(running)
    with pytest.raises(world.Lost):
        world.finish(running)
    ended = world.run(run)["ended"]
    world.cancel(run)
    assert world.run(run)["ended"] == ended and world.states(run)[first] == "success"


def test_cancel_against_finish_one_of_them_wins(world):
    for n in range(1, 11):
        commit = f"{n:040x}"
        run = world.add({"a": [], "b": ["a"]}, commit=commit)
        taken = world.take()
        finished, cancelled = together(lambda: world.finish(taken), lambda: world.cancel(run))
        assert cancelled is None, cancelled
        states, found = world.states(run), checks(world.pool, commit)
        if finished is None:  # finish came first: b was queued and then cancelled
            assert states == {"a": "success", "b": "cancelled"}
            assert found == {"ci / a": "success", "ci / b": "failure"}
        else:
            assert isinstance(finished, world.Lost), finished
            assert states == {"a": "cancelled", "b": "cancelled"}
            assert found == {"ci / a": "failure", "ci / b": "failure"}
        assert world.run(run)["ended"] is not None


# --- locks ---------------------------------------------------------------------------


def blocked(pool, seconds=5):
    """Wait until some backend of the test database waits for a lock: no guessing by time."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if rows(pool, "SELECT 1 FROM pg_stat_activity WHERE datname = current_database()"
                " AND wait_event_type = 'Lock'"):
            return True
        time.sleep(0.01)
    return False


def in_thread(function):
    """Start it; returns the thread and the list that gets what it returned or raised."""
    result = []

    def call():
        try:
            result.append(function())
        except BaseException as error:
            result.append(error)

    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    return thread, result


def test_forgive_skips_a_locked_job_and_does_not_wait(world):
    world.add({"a": [], "b": []})
    held, free = world.take(), world.take()
    for taken in (held, free):
        world.silent(taken.id, 3600)
    with world.pool.connection() as holder:  # a heartbeat that isn't committed yet
        holder.execute("UPDATE jobs SET log_size = log_size WHERE id = %s", (held.id,))
        with world.pool.connection() as conn:
            conn.execute("SET LOCAL lock_timeout = '2s'")
            world.db.forgive(conn)
        fresh = "SELECT alive > now() - interval '30 s' AS fresh FROM jobs WHERE id = %s"
        assert rows(world.pool, fresh, free.id) == [{"fresh": True}]
        holder.rollback()
    assert rows(world.pool, fresh, held.id) == [{"fresh": False}]


def test_taking_again_starts_used_and_log_size_from_zero(world):
    world.add()
    first = world.take()
    world.silent(first.id, 10)
    world.beat(first, 0, b"some log")
    before = world.job(first.id)
    assert before["used"].total_seconds() >= 10 and before["log_size"] == 8
    world.silent(first.id, 61)
    world.dead()
    again = world.take()
    job = world.job(again.id)
    assert (again.id, job["used"].total_seconds(), job["log_size"]) == (first.id, 0, 0)


def test_dead_jobs_reads_the_job_again_once_it_has_the_lock(world):
    """It was silent when found, and finished while we waited for its run."""
    run = world.add()
    taken = world.take()
    world.silent(taken.id, 61)
    with world.pool.connection() as holder:
        world.db.finish(holder, taken.id, taken.key, "success")
        thread, result = in_thread(world.dead)
        assert blocked(world.pool), "dead_jobs didn't wait for the run's lock"
    thread.join(15)
    assert result == [0]
    assert world.states(run) == {"test": "success"}
    assert checks(world.pool, COMMIT) == {"ci / test": "success"}


def test_cancel_takes_the_runs_lock_before_it_touches_a_job(world):
    """Else a finish that holds the run could queue the next job beside the cancel."""
    run = world.add({"a": [], "b": ["a"]})
    with world.pool.connection() as holder:
        holder.execute("SELECT 1 FROM runs WHERE id = %s FOR NO KEY UPDATE", (run,))
        thread, result = in_thread(lambda: world.cancel(run))
        assert blocked(world.pool), "cancel_run didn't wait"
        with world.pool.connection() as conn:  # the jobs must still be free
            conn.execute("SELECT 1 FROM jobs WHERE run_id = %s FOR UPDATE NOWAIT", (run,))
            conn.rollback()
    thread.join(15)
    assert result == [None], result
    assert world.states(run) == {"a": "cancelled", "b": "cancelled"}
