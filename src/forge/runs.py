"""What the pages of runs may ask and do (contract m7.md, section 9).

The invariant: every function checks the role itself, and a run is never changed here, only
made or cancelled through jobs_db. The state of a run isn't stored: it follows from its jobs.

`at` is (pool, storage, user, owner, name).
"""

import re
from contextlib import contextmanager
from datetime import timezone

from fastapi import HTTPException
from psycopg.rows import dict_row

from forge import jobs_db, workflow as workflows
from forge.app import RANK, find_access
from forge.storage import Rejected
from tgit import refs

PAGE = 50  # runs in one answer of the list                 (these three are read at call time)
LOG_LINES = 2000  # the most of a log that is shown
LOG_BYTES = 512 * 1024
COLOUR = re.compile(rb"\x1b\[[0-9;:]*m")
CODE_ROOM = 32  # bytes read above the limit, to see a colour code that the cut goes through
SHORT = """SELECT runs.id, runs.number, runs.workflow, runs.title, runs.trigger,
    (SELECT old.number FROM runs old WHERE old.id = runs.again_of) AS again_of,
    runs.branch, runs.commit, users.name AS user_name, runs.created, runs.ended,
    runs.error, runs.reports,
    ARRAY(SELECT jobs.state FROM jobs WHERE jobs.run_id = runs.id) AS states
    FROM runs JOIN users ON users.id = runs.user_id WHERE runs.repo_id = %s"""


# --- helpers -------------------------------------------------------------------


def _enter(pool, storage, user, owner, name, needed):
    """(the Access, the repo's folder), or 404 or 403."""
    access = find_access(pool, owner, name, user, needed)
    return access, storage.folder(access.repo.id)


@contextmanager
def _reading(pool):
    """A cursor that sees one moment: a run and its jobs can't contradict each other."""
    with pool.connection() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        yield conn.cursor(row_factory=dict_row)


def _time(moment):
    return moment and moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _state(error, states):
    """The table of the contract, read from top to bottom."""
    states = set(states)
    if error is not None:
        return "failure"
    if states <= {"waiting", "queued"}:
        return "queued"
    if states & {"waiting", "queued", "running"}:
        return "running"
    if states <= {"success"}:
        return "success"
    return "cancelled" if "cancelled" in states else "failure"


def _short(row):
    return {
        "number": row["number"], "workflow": row["workflow"], "title": row["title"],
        "trigger": row["trigger"], "again_of": row["again_of"], "branch": row["branch"],
        "commit": row["commit"], "user": row["user_name"],
        "state": _state(row["error"], row["states"]),
        "created": _time(row["created"]), "ended": _time(row["ended"]),
    }


def _run(cursor, repo_id, number):
    row = cursor.execute(SHORT + " AND runs.number = %s", (repo_id, number)).fetchone()
    if row is None:
        raise HTTPException(404, "no such run")
    return row


def _jobs(cursor, run_id):
    """In the order they were added, which is each after those it needs."""
    return cursor.execute(
        "SELECT id, name, needs, image, steps, state, reason, tries, started, ended"
        " FROM jobs WHERE run_id = %s ORDER BY id", (run_id,)
    ).fetchall()


def _job(row):
    return {key: row[key] for key in ("name", "needs", "image", "steps", "state", "reason",
                                      "tries")} | {
        "started": _time(row["started"]), "ended": _time(row["ended"])}


def _runner(cursor):
    """Whether a runner was heard in the last minute, by the database's clock."""
    return cursor.execute(
        "SELECT EXISTS (SELECT 1 FROM runners WHERE seen > now() - interval '60 seconds')"
        " AS heard"
    ).fetchone()["heard"]


def _newer(cursor, repo_id, run):
    """Whether a newer run writes the checks that this one would write."""
    return run["reports"] and cursor.execute(
        "SELECT EXISTS (SELECT 1 FROM runs WHERE repo_id = %s AND workflow = %s"
        " AND commit = %s AND reports AND number > %s) AS newer",
        (repo_id, run["workflow"], run["commit"], run["number"]),
    ).fetchone()["newer"]


def _not_again(cursor, repo_id, run):
    """Why "Run again" would be refused now, or None."""
    if run["ended"] is None:
        return "not finished"
    if run["error"] is not None:
        return "nothing to run"
    return "newer run" if _newer(cursor, repo_id, run) else None


# --- reading -------------------------------------------------------------------


def list_runs(pool, storage, user, owner, name, before=None):
    repo = _enter(pool, storage, user, owner, name, "read")[0].repo
    with _reading(pool) as cursor:
        rows = cursor.execute(
            SHORT + " AND (%s::bigint IS NULL OR runs.number < %s)"
            " ORDER BY runs.number DESC LIMIT %s",
            (repo.id, before, before, PAGE + 1),
        ).fetchall()
        runner = _runner(cursor)
    return {"runs": [_short(row) for row in rows[:PAGE]], "more": len(rows) > PAGE,
            "runner": runner}


def waits(pool, storage, user, owner, name, *, numbers):
    """Whether a job of the runs with these numbers is waiting or queued."""
    repo = _enter(pool, storage, user, owner, name, "read")[0].repo
    with _reading(pool) as cursor:
        return cursor.execute(
            "SELECT EXISTS (SELECT 1 FROM jobs JOIN runs ON runs.id = jobs.run_id"
            " WHERE runs.repo_id = %s AND runs.number = ANY(%s)"
            " AND jobs.state IN ('waiting', 'queued')) AS waits",
            (repo.id, list(numbers)),
        ).fetchone()["waits"]


def show_run(pool, storage, user, owner, name, *, number):
    access = _enter(pool, storage, user, owner, name, "read")[0]
    writes = RANK[access.role] >= RANK["write"]
    with _reading(pool) as cursor:
        run = _run(cursor, access.repo.id, number)
        return _short(run) | {
            "error": run["error"],
            "jobs": [_job(row) for row in _jobs(cursor, run["id"])],
            "again": writes and _not_again(cursor, access.repo.id, run) is None,
            "cancel": writes and run["ended"] is None,
            "runner": _runner(cursor),
        }


def show_job(pool, storage, user, owner, name, *, number, job, attempt=None):
    repo = _enter(pool, storage, user, owner, name, "read")[0].repo
    with _reading(pool) as cursor:
        run = _run(cursor, repo.id, number)
        found = [row for row in _jobs(cursor, run["id"]) if row["name"] == job]
        if not found:
            raise HTTPException(404, "no such job")
        [row] = found
        if attempt is not None and not 1 <= attempt <= row["tries"]:
            raise HTTPException(404, "no such try")
        attempt = row["tries"] if attempt is None else attempt
        log, left_out = _tail(_end_of_log(cursor, row["id"], attempt))
    return {"run": _short(run), "job": _job(row), "try": attempt, "log": log,
            "left_out": left_out}


def _end_of_log(cursor, job_id, attempt):
    """The last pieces of a try's log, joined: the whole log, or more than LOG_BYTES of it.
    So a long log is never read as a whole."""
    of_try = "FROM log_parts WHERE job_id = %(job)s AND try = %(try)s"
    rows = cursor.execute(
        f"SELECT data {of_try} AND start + length(data) >= (SELECT start + length(data)"
        f" {of_try} ORDER BY start DESC LIMIT 1) - %(most)s ORDER BY start",
        {"job": job_id, "try": attempt, "most": LOG_BYTES + CODE_ROOM},
    ).fetchall()
    return b"".join(row["data"] for row in rows)


def _tail(data):
    """(the end of `data` within both limits, whether something is missing above it).

    The cut is at the start of a line; a single line that is too long is cut inside, but never
    inside a colour code: its rest would be shown as text.
    """
    left_out = len(data) > LOG_BYTES
    if left_out:
        cut = len(data) - LOG_BYTES
        newline = data.find(b"\n", cut - 1)
        if 0 <= newline < len(data) - 1:
            cut = newline + 1
        else:
            escape = data.rfind(b"\x1b", 0, cut)
            code = COLOUR.match(data, escape) if escape >= 0 else None
            cut = max(cut, code.end()) if code else cut
        data = data[cut:]
    at = len(data) - data.endswith(b"\n")  # where the last line ends
    for _ in range(LOG_LINES):  # one newline back for each line that stays
        at = data.rfind(b"\n", 0, at)
        if at < 0:
            return data, left_out
    return data[at + 1:], True


def check_links(pool, storage, user, owner, name, *, commit):
    """{check name: (run number, job name, or None for a file that couldn't be used)}."""
    repo = _enter(pool, storage, user, owner, name, "read")[0].repo
    with _reading(pool) as cursor:
        rows = cursor.execute(
            "SELECT newest.workflow, newest.number, jobs.name FROM ("
            "   SELECT DISTINCT ON (workflow) id, workflow, number FROM runs"
            "   WHERE repo_id = %s AND commit = %s AND reports"
            "   ORDER BY workflow, number DESC"
            " ) newest LEFT JOIN jobs ON jobs.run_id = newest.id",
            (repo.id, commit),
        ).fetchall()
    return {
        f"{row['workflow'].removesuffix('.yml')} / {row['name'] or 'file'}":
            (row["number"], row["name"])
        for row in rows
    }


# --- starting and cancelling ----------------------------------------------------


def _read(data, file):
    """The Workflow of a file, or None if it can't be used."""
    if isinstance(data, workflows.BadWorkflow):
        return None
    try:
        return workflows.read(data, file)
    except workflows.BadWorkflow:
        return None


def manual(pool, storage, user, owner, name):
    """What the Run form offers: main's workflows that may be started by hand."""
    folder = _enter(pool, storage, user, owner, name, "read")[1]
    main, tips = refs.read_head(folder)[0], refs.branches(folder)
    found = workflows.files(folder, tips[main]) if main in tips else {}
    read = [(file, _read(data, file)) for file, data in found.items()]
    return {
        "workflows": [{"file": file, "title": made.title}
                      for file, made in read if made and made.manual],
        "branches": sorted(tips),
    }


def start_run(pool, storage, user, owner, name, *, workflow, branch):
    """A run of the file as it is on the chosen branch. It reports no checks."""
    access, folder = _enter(pool, storage, user, owner, name, "write")
    commit = refs.branches(folder).get(branch)
    if commit is None:
        raise Rejected("no branch")
    found = workflows.files(folder, commit)
    if workflow not in found:
        raise Rejected("no workflow")
    made = _read(found[workflow], workflow)
    if not made or not made.manual:
        raise Rejected("not manual")
    with pool.connection() as conn:
        run_id = jobs_db.add_run(
            conn, access.repo.id, workflow, made, "manual", branch, commit, user.id)
        return conn.execute("SELECT number FROM runs WHERE id = %s", (run_id,)).fetchone()[0]


def run_again(pool, storage, user, owner, name, *, number):
    """A new run with the jobs of the old one's rows, not of the file.

    The rules are checked after the lock of the repos row, in the transaction that adds the
    run, so of two clicks the second sees the first one's run.
    """
    repo = _enter(pool, storage, user, owner, name, "write")[0].repo
    with pool.connection() as conn:
        conn.execute("SELECT 1 FROM repos WHERE id = %s FOR NO KEY UPDATE", (repo.id,))
        cursor = conn.cursor(row_factory=dict_row)
        run = _run(cursor, repo.id, number)
        reason = _not_again(cursor, repo.id, run)
        if reason:
            raise Rejected(reason)
        jobs = tuple(
            workflows.Job(row["name"], row["image"], tuple(row["needs"]), tuple(row["steps"]))
            for row in _jobs(cursor, run["id"]))
        # add_run takes only the title and the jobs; the triggers are not used again.
        made = workflows.Workflow(run["title"], None, False, (), False, jobs)
        run_id = jobs_db.add_run(
            conn, repo.id, run["workflow"], made, run["trigger"], run["branch"], run["commit"],
            user.id, again_of=run["id"])
        if run_id is None:  # the unique index: somebody else's run of this commit is going
            raise Rejected("newer run")
        return conn.execute("SELECT number FROM runs WHERE id = %s", (run_id,)).fetchone()[0]


def cancel_run(pool, storage, user, owner, name, *, number):
    repo = _enter(pool, storage, user, owner, name, "write")[0].repo
    with pool.connection() as conn:
        # Locked first, so that the run can't finish between the question and the change.
        row = conn.execute(
            "SELECT id, ended FROM runs WHERE repo_id = %s AND number = %s FOR NO KEY UPDATE",
            (repo.id, number),
        ).fetchone()
        if row is None:
            raise HTTPException(404, "no such run")
        if row[1] is not None:
            raise Rejected("finished")
        jobs_db.cancel_run(conn, row[0])
