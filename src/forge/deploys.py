"""Deployment as seen from a repo: which commit is next, why it isn't deployed yet, and what the
pages may ask and do (contract m8.md, sections 4 and 7). The rules themselves are in deploys_db.

The invariant of the second half: every function checks the role itself, and whether a button
is shown and whether it works is asked with the same function of deploys_db.

`at` is (pool, storage, user, owner, name).
"""

from contextlib import contextmanager

from fastapi import HTTPException
from psycopg.rows import dict_row

from forge import deploy_file, deploys_db, workflow
from forge.app import RANK, find_access
from forge.runs import _time
from tgit import refs

LAST = 50  # deployments in the list, read at call time
ADDRESS = "127.0.0.2"  # where the deployer publishes the apps


def newest(folder):
    """The newest commit of main, or None."""
    return refs.branches(folder).get(refs.read_head(folder)[0])


def is_release(conn, repo_id, commit):
    return conn.execute(
        "SELECT 1 FROM releases WHERE repo_id = %s AND commit = %s", (repo_id, commit)
    ).fetchone() is not None


def candidate(conn, folder, repo_id, commit):
    """(made, why): what add_release needs for this commit, or why it can't be a release yet.

    The engine and the page ask the same question here, so they can't disagree.
    """
    if commit is None:
        return None, "there is no commit yet"
    try:
        made = deploy_file.find(folder, commit)
    except deploy_file.BadDeployFile as bad:
        made = bad
    if made is None:
        return None, "this commit has no .tinyforge/deploy.yml"
    why = deploys_db.why_not(conn, repo_id, commit)
    if why is None:  # only now, because reading the files costs more than asking
        why = deploys_db.why_not(conn, repo_id, commit, _for_main(folder, commit))
    return made, why


def _for_main(folder, commit):
    """The workflow files that a push of this commit to main starts. A commit that was green on
    another branch may lack the runs of some: main moves before its event is saved."""
    main = refs.read_head(folder)[0]
    return [name for name, made in workflow.read_all(folder, commit).items()
            if isinstance(made, workflow.BadWorkflow) or workflow.matches(made, "push", main)]


# --- for the pages -------------------------------------------------------------------


def _missing():
    return HTTPException(404, "no such deployment")


def _role_for(stage):
    """Who may roll back or try again there."""
    return "admin" if stage == "prod" else "write"


def _may(access, stage):
    return RANK[access.role] >= RANK[_role_for(stage)]


@contextmanager
def _reading(pool):
    """A connection that sees one moment, so the parts of a page can't contradict each other."""
    with pool.connection() as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        yield conn


def _rows(conn, repo_id, more, *args, columns=""):
    rows = conn.cursor(row_factory=dict_row).execute(
        "SELECT d.id, d.stage, d.kind, d.state, d.reason, d.tries, d.created, d.started, d.ended,"
        f" r.number, r.commit, users.name AS user{columns} FROM deployments d"
        " JOIN releases r ON r.id = d.release_id LEFT JOIN users ON users.id = d.user_id"
        f" WHERE d.repo_id = %s {more}",
        (repo_id, *args),
    ).fetchall()
    for row in rows:
        row |= {key: _time(row[key]) for key in ("created", "started", "ended")}
    return rows


def _heard(conn):
    """Whether a deployer was there in the last minute, by the database's clock."""
    return conn.execute(
        "SELECT EXISTS (SELECT 1 FROM deployers WHERE seen > now() - interval '60 seconds')"
    ).fetchone()[0]


def overview(pool, storage, user, owner, name):
    """What runs where, what is going on, and what this user may do about it."""
    access = find_access(pool, owner, name, user, "read")
    repo_id, folder = access.repo.id, storage.folder(access.repo.id)
    commit = newest(folder)
    with _reading(pool) as conn:
        found = conn.execute(
            "SELECT is_on, automatic, slot FROM targets WHERE repo_id = %s", (repo_id,)
        ).fetchone()
        is_on, automatic, slot = found or (False, False, None)
        going = _rows(conn, repo_id, "AND d.state IN ('waiting', 'queued', 'running')"
                      " ORDER BY d.id")
        recent = _rows(conn, repo_id, "ORDER BY d.id DESC LIMIT %s", LAST + 1)
        places = []
        for stage in deploy_file.ENVIRONMENTS:
            live = deploys_db.live(conn, repo_id, stage)
            offers = _may(access, stage) and not deploys_db.not_free(conn, repo_id, stage)
            places.append({
                "stage": stage,
                "live": live and _rows(conn, repo_id, "AND d.id = %s", live.deployment)[0],
                "address": live and f"http://{ADDRESS}:{deploys_db.port(slot, stage)}/",
                "going": [one for one in going if one["stage"] == stage],
                "earlier": [(r.number, r.commit) for r in deploys_db.earlier(
                    conn, repo_id, stage)] if offers else [],
            })
        admin = RANK[access.role] >= RANK["admin"]
        for one in going:
            one["reject"] = admin and one["state"] == "waiting"
            one["approve"] = one["reject"] and not deploys_db.not_approve(
                conn, repo_id, one["id"])
        tip = _newest(conn, folder, repo_id, commit) if is_on else None
        coming = tip and not tip["number"] and tip["why"] in (None, deploys_db.GOING)
        return {
            "is_on": is_on, "automatic": automatic, "admin": admin, "places": places,
            "waiting": [one for one in going if one["state"] == "waiting"],
            "busy": coming or any(one["state"] != "waiting" for one in going),
            "nobody": any(one["state"] == "queued" for one in going) and not _heard(conn),
            "recent": recent[:LAST], "more": len(recent) > LAST,
            "newest": tip,
        }


def _newest(conn, folder, repo_id, commit):
    """The newest commit of main: its release's number, why it has none, and what is wrong with
    its deploy.yml. Without all three the engine makes the release in its next round."""
    row = conn.execute(
        "SELECT number, error FROM releases WHERE repo_id = %s AND commit = %s",
        (repo_id, commit),
    ).fetchone()
    if row:
        return {"commit": commit, "number": row[0], "error": row[1], "why": None}
    made, why = candidate(conn, folder, repo_id, commit)
    error = str(made) if isinstance(made, deploy_file.BadDeployFile) else None
    return {"commit": commit, "number": None, "error": error, "why": why}


def show(pool, storage, user, owner, name, *, number):
    access = find_access(pool, owner, name, user, "read")
    repo_id = access.repo.id
    with _reading(pool) as conn:
        rows = _rows(conn, repo_id, "AND d.id = %s", number, columns=", d.log")
        if not rows:
            raise _missing()
        [one] = rows
        waits = RANK[access.role] >= RANK["admin"] and one["state"] == "waiting"
        return one | {
            "log": bytes(one["log"]),
            "again": _may(access, one["stage"])
            and not deploys_db.not_again(conn, repo_id, number),
            "reject": waits,
            "approve": waits and not deploys_db.not_approve(conn, repo_id, number),
            "nobody": one["state"] == "queued" and not _heard(conn),
        }


def approve(pool, storage, user, owner, name, *, number):
    _change(pool, find_access(pool, owner, name, user, "admin"), deploys_db.approve, number)


def reject(pool, storage, user, owner, name, *, number):
    _change(pool, find_access(pool, owner, name, user, "admin"), deploys_db.reject, number)


def _change(pool, access, function, *args):
    """function(conn, repo, ..., user) in a transaction, and 404 for what isn't there."""
    try:
        with pool.connection() as conn:
            return function(conn, access.repo.id, *args, access.user.id)
    except deploys_db.Missing:
        raise _missing() from None


def again(pool, storage, user, owner, name, *, number):
    """The new deployment's number. Which role it needs depends on the stage."""
    access = find_access(pool, owner, name, user, "write")
    try:
        with pool.connection() as conn:
            stage = deploys_db.stage_of(conn, access.repo.id, number)
    except deploys_db.Missing:
        raise _missing() from None
    access = find_access(pool, owner, name, user, _role_for(stage))
    return _change(pool, access, deploys_db.again, number)


def rollback(pool, storage, user, owner, name, *, stage, release):
    access = find_access(pool, owner, name, user, _role_for(stage))
    return _change(pool, access, deploys_db.rollback, stage, release)


def save_settings(pool, storage, user, owner, name, *, is_on, automatic):
    access = find_access(pool, owner, name, user, "admin")
    with pool.connection() as conn:
        deploys_db.turn(conn, access.repo.id, is_on, automatic)
