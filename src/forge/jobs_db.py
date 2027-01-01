"""The SQL of the workflow engine: events, runs, jobs, logs and runners.

Invariants: as in db.py, a function takes an open connection and never commits. A job's
state and its check are written together. Locks are taken in the order repos row, runs row,
jobs rows: `take` and the heartbeat lock only the job, and whoever ends a job locks its run
first. A finished job or run never changes again. The only clock is the database's now().
"""

import secrets
from collections import namedtuple

from forge import auth, pulls_db
from forge.workflow import BadWorkflow

MAX_LOG = 4 * 1024 * 1024  # bytes of one try, read at call time
RUNS_AT_ONCE = 20  # of one repo: only the jobs of its oldest unfinished runs are handed out
TRIES = 3

Taken = namedtuple("Taken", "id key repo_id commit image steps")


class Lost(Exception):
    """This key doesn't count (any more), also if it is another job's."""


class BadPart(Exception):
    """A piece of log that starts too late, or (`too_much`) more log than a try may have."""

    def __init__(self, text, too_much=False):
        super().__init__(text)
        self.too_much = too_much


# --- events and runs -------------------------------------------------------------


def add_event(conn, repo_id, user_id, kind, branch, commit):
    conn.execute(
        "INSERT INTO events (repo_id, user_id, kind, branch, commit) VALUES (%s, %s, %s, %s, %s)",
        (repo_id, user_id, kind, branch, commit),
    )


def add_run(conn, repo_id, file, workflow, trigger, branch, commit, user_id, again_of=None):
    """Make a run of `workflow` (a Workflow or a BadWorkflow) with its jobs and checks, and
    return its id, or None if the unique indexes say that there is one already.

    The number is the repo's highest plus one, read under the lock of the repos row, by a
    statement of its own (see issues_db.next_number).
    """
    bad = isinstance(workflow, BadWorkflow)
    reports = trigger in ("push", "pull request")
    conn.execute("SELECT 1 FROM repos WHERE id = %s FOR NO KEY UPDATE", (repo_id,))
    row = conn.execute(
        "INSERT INTO runs (repo_id, number, workflow, title, trigger, again_of, branch, commit,"
        "   user_id, reports, error, ended)"
        " SELECT %(repo)s, coalesce(max(number), 0) + 1, %(file)s, %(title)s, %(trigger)s,"
        "   %(again)s::bigint, %(branch)s, %(commit)s, %(user)s, %(reports)s::boolean,"
        "   %(error)s::text, CASE WHEN %(error)s::text IS NOT NULL THEN now() END"
        " FROM runs WHERE repo_id = %(repo)s"
        " ON CONFLICT DO NOTHING RETURNING id",
        {"repo": repo_id, "file": file, "title": file if bad else workflow.title,
         "trigger": trigger, "again": again_of, "branch": branch, "commit": commit,
         "user": user_id, "reports": reports, "error": str(workflow) if bad else None},
    ).fetchone()
    if row is None:
        return None
    for job in () if bad else workflow.jobs:
        conn.execute(
            "INSERT INTO jobs (run_id, name, needs, image, steps, state)"
            " VALUES (%s, %s, %s, %s, %s, %s)",
            (row[0], job.name, list(job.needs), job.image, list(job.steps),
             "waiting" if job.needs else "queued"),
        )
    if reports:
        for name in ["file"] if bad else [job.name for job in workflow.jobs]:
            _check(conn, repo_id, commit, file, name, "failure" if bad else "pending", user_id)
    return row[0]


def _check(conn, repo_id, commit, file, job, state, user_id):
    name = f"{file.removesuffix('.yml')} / {job}"
    pulls_db.add_check(conn, repo_id, commit, name, state, user_id)


# --- a job's life ------------------------------------------------------------------


def take(conn, runner_id):
    """Hand the oldest queued job that may run to `runner_id` with a new key, or None.

    SKIP LOCKED: runners that ask at the same moment get different jobs and none waits.
    """
    row = conn.execute(
        "SELECT jobs.id, runs.repo_id, runs.commit, jobs.image, jobs.steps"
        " FROM jobs JOIN runs ON runs.id = jobs.run_id"
        " WHERE jobs.state = 'queued' AND runs.id IN ("
        "   SELECT id FROM runs oldest WHERE oldest.repo_id = runs.repo_id AND ended IS NULL"
        "   ORDER BY id LIMIT %s)"
        " ORDER BY jobs.id LIMIT 1 FOR UPDATE OF jobs SKIP LOCKED",
        (RUNS_AT_ONCE,),
    ).fetchone()
    if row is None:
        return None
    job_id, repo_id, commit, image, steps = row
    key = secrets.token_urlsafe(32)
    conn.execute(
        "UPDATE jobs SET state = 'running', tries = tries + 1, runner_id = %s, key_hash = %s,"
        " alive = now(), used = '0', log_size = 0, started = now() WHERE id = %s",
        (runner_id, auth._token_hash(key), job_id),
    )
    return Taken(job_id, key, repo_id, commit, image, steps)


def held(conn, job_id, key):
    """(repo_id, commit) of the running job that `key` is for, or Lost."""
    row = conn.execute(
        "SELECT runs.repo_id, runs.commit FROM jobs JOIN runs ON runs.id = jobs.run_id"
        " WHERE jobs.id = %s AND jobs.key_hash = %s AND jobs.state = 'running'",
        (job_id, auth._token_hash(key)),
    ).fetchone()
    if row is None:
        raise Lost()
    return row


def heartbeat(conn, job_id, key, start=None, data=b""):
    """The runner is there, and `data` is its log from position `start`. The log's size.

    Running time grows by the time since the last heartbeat, but at most 15 s, so a gap
    doesn't count. Past 11 minutes the job fails and this raises Lost: the caller has to
    commit also then.
    """
    spent = "used + least(greatest(now() - alive, '0'), '15 seconds')"
    mine = " WHERE id = %s AND key_hash = %s AND state = 'running'"
    who = (job_id, auth._token_hash(key))
    # Asked without a lock: ending the job needs the run's lock before the job's.
    over = conn.execute(f"SELECT {spent} > '11 minutes' FROM jobs" + mine, who).fetchone()
    if over and over[0]:
        finish(conn, job_id, key, "failure", "took more than 10 minutes")
        raise Lost()
    row = conn.execute(
        f"UPDATE jobs SET used = {spent}, alive = now()" + mine + " RETURNING log_size, tries",
        who,
    ).fetchone()
    if row is None:
        raise Lost()
    size, attempt = row
    if start is not None and start > size:
        raise BadPart("the piece starts after the end of the log")
    if not data or (start is not None and start < size):  # sent before: nothing to store
        return size
    if size + len(data) > MAX_LOG:
        raise BadPart("the log is too large", too_much=True)
    conn.execute(
        "INSERT INTO log_parts (job_id, try, start, data) VALUES (%s, %s, %s, %s)",
        (job_id, attempt, size, data),
    )
    conn.execute("UPDATE jobs SET log_size = %s WHERE id = %s", (size + len(data), job_id))
    return size + len(data)


def finish(conn, job_id, key, state, reason=None):
    """End the job as its runner says. The same key and state again changes nothing."""
    run_id = _lock_run_of(conn, job_id)
    row = conn.execute(
        "SELECT state FROM jobs WHERE id = %s AND key_hash = %s FOR UPDATE",
        (job_id, auth._token_hash(key)),
    ).fetchone()
    if row and row[0] == state:
        return
    if not row or row[0] != "running":
        raise Lost()
    _end(conn, run_id, [job_id], state, reason)


def cancel_run(conn, run_id):
    """Cancel every unfinished job of the run."""
    conn.execute("SELECT 1 FROM runs WHERE id = %s FOR NO KEY UPDATE", (run_id,))
    _end(conn, run_id, None, "cancelled")


def dead_jobs(conn):
    """Queue the jobs again whose runner is silent, or fail them after the last try.
    Returns how many."""
    silent = "state = 'running' AND alive < now() - interval '60 seconds'"
    found = conn.execute(f"SELECT id FROM jobs WHERE {silent} ORDER BY run_id, id").fetchall()
    count = 0
    for (job_id,) in found:
        run_id = _lock_run_of(conn, job_id)
        row = conn.execute(  # read again: it may have finished or spoken meanwhile
            f"SELECT tries FROM jobs WHERE id = %s AND {silent} FOR UPDATE", (job_id,)
        ).fetchone()
        if row is None:
            continue
        count += 1
        if row[0] < TRIES:
            conn.execute("UPDATE jobs SET state = 'queued' WHERE id = %s", (job_id,))
        else:
            _end(conn, run_id, [job_id], "failure", f"the runner went silent {TRIES} times")
    return count


def forgive(conn):
    """Every running job counts as heard just now: our silence was not the runner's.

    A locked job is skipped, not waited for: who holds it is alive or is ending the job.
    """
    conn.execute(
        "UPDATE jobs SET alive = now() WHERE id IN"
        " (SELECT id FROM jobs WHERE state = 'running' FOR UPDATE SKIP LOCKED)"
    )


def _lock_run_of(conn, job_id):
    """Lock the run of the job and return its id (None: no such job)."""
    row = conn.execute(
        "SELECT id FROM runs WHERE id = (SELECT run_id FROM jobs WHERE id = %s)"
        " FOR NO KEY UPDATE",
        (job_id,),
    ).fetchone()
    return row and row[0]


def _end(conn, run_id, job_ids, state, reason=None):
    """The one way a job ends. The caller holds the run's lock.

    The unfinished jobs among `job_ids` (None: all) get `state` and their check. What needs a
    job that didn't succeed is skipped, and so on until nothing changes. What waited only
    for successes is queued, and a run without unfinished jobs is ended. Because of the
    run's lock, of two jobs that end together the second sees what the first did.
    """
    run = conn.execute(
        "SELECT repo_id, commit, workflow, user_id, reports FROM runs WHERE id = %s", (run_id,)
    ).fetchone()
    if run is None:
        return
    repo_id, commit, file, user_id, reports = run
    ended = conn.execute(
        "UPDATE jobs SET state = %(state)s, reason = %(reason)s, ended = now()"
        " WHERE run_id = %(run)s AND ended IS NULL"
        "   AND (%(jobs)s::bigint[] IS NULL OR id = ANY(%(jobs)s::bigint[]))"
        " RETURNING name, state",
        {"state": state, "reason": reason, "run": run_id, "jobs": job_ids},
    ).fetchall()
    needed = "SELECT 1 FROM jobs n WHERE n.run_id = jobs.run_id AND n.name = ANY(jobs.needs)"
    while ended:
        if reports:
            for name, how in ended:
                _check(conn, repo_id, commit, file, name,
                       "success" if how == "success" else "failure", user_id)
        ended = conn.execute(
            "UPDATE jobs SET state = 'skipped', ended = now()"
            " WHERE run_id = %s AND state = 'waiting'"
            f"  AND EXISTS ({needed} AND n.state IN ('failure', 'skipped', 'cancelled'))"
            " RETURNING name, state",
            (run_id,),
        ).fetchall()
    conn.execute(
        "UPDATE jobs SET state = 'queued' WHERE run_id = %s AND state = 'waiting'"
        f" AND NOT EXISTS ({needed} AND n.state <> 'success')",
        (run_id,),
    )
    conn.execute(
        "UPDATE runs SET ended = now() WHERE id = %(run)s AND ended IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM jobs WHERE run_id = %(run)s AND ended IS NULL)",
        {"run": run_id},
    )


# --- runners -------------------------------------------------------------------------


def add_runner(conn, name, token_hash):
    """A new runner, or a new token for the one of this name: the old one stops working."""
    conn.execute(
        "INSERT INTO runners (name, token_hash) VALUES (%s, %s)"
        " ON CONFLICT (name) DO UPDATE SET token_hash = EXCLUDED.token_hash",
        (name, token_hash),
    )


def see_runner(conn, token_hash):
    """The id of the runner with this token, noted as seen now, or None."""
    row = conn.execute(
        "UPDATE runners SET seen = now() WHERE token_hash = %s RETURNING id", (token_hash,)
    ).fetchone()
    return row and row[0]
