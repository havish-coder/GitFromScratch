"""The SQL and the rules of deployment (contract m8.md, sections 2 and 4).

Invariants: as in db.py, a function takes an open connection and never commits. Whoever
changes what is going on in a repo locks its `repos` row first, so each decision sees the
result of the one before it. Whether a release may follow in a stage is asked only here
(_newer), and the unique indexes refuse a second running, queued or waiting one even if
this file is wrong. What an environment runs is its newest success, and is stored nowhere.
"""

import secrets
from collections import namedtuple

from psycopg.types.json import Jsonb

from forge import auth
from forge.deploy_file import ENVIRONMENTS, BadDeployFile
from forge.storage import Rejected

STAGES = ("build", *ENVIRONMENTS)
SLOTS = 10
FIRST_PORT = 8001
KEPT = 5  # releases that each environment can go back to
TRIES = 3
OFF = "deployment was turned off"
GOING = "its workflows are still running"

Taken = namedtuple("Taken", "id key repo_id stage commit config image_id port")
Release = namedtuple("Release", "id number commit config image_id deployment")


class Lost(Exception):
    """This key doesn't count (any more)."""


class Missing(Exception):
    """This repo has no such deployment or environment."""


# --- turning it on ---------------------------------------------------------------


def turn(conn, repo_id, is_on, automatic):
    """Turn deployment on or off. A repo keeps its slot, and so its ports, for good."""
    _lock(conn, repo_id)
    # One at a time, or two repos would choose the same free slot. Before the UPDATE: two that
    # both hold its weaker lock and then ask for this one would wait for each other.
    conn.execute("LOCK TABLE targets IN SHARE ROW EXCLUSIVE MODE")
    known = conn.execute(
        "UPDATE targets SET is_on = %s, automatic = %s WHERE repo_id = %s",
        (is_on, automatic, repo_id),
    ).rowcount
    if not known and is_on:
        slot = conn.execute(
            "SELECT min(n) FROM generate_series(0, %s) n WHERE n NOT IN (SELECT slot FROM targets)",
            (SLOTS - 1,),
        ).fetchone()[0]
        if slot is None:
            raise Rejected("no room")
        conn.execute(
            "INSERT INTO targets (repo_id, slot, is_on, automatic) VALUES (%s, %s, true, %s)",
            (repo_id, slot, automatic),
        )
    if not is_on:
        conn.execute(
            "UPDATE deployments SET state = 'cancelled', reason = %s, ended = now()"
            " WHERE repo_id = %s AND state IN ('waiting', 'queued')",
            (OFF, repo_id),
        )


def _lock(conn, repo_id):
    conn.execute("SELECT 1 FROM repos WHERE id = %s FOR NO KEY UPDATE", (repo_id,))


def _target(conn, repo_id):
    """(is_on, automatic)"""
    return conn.execute(
        "SELECT is_on, automatic FROM targets WHERE repo_id = %s", (repo_id,)
    ).fetchone() or (False, False)


# --- releases ----------------------------------------------------------------------


def why_not(conn, repo_id, commit, needed=()):
    """Why the workflows of this commit don't allow a release yet, or None if they do.

    Of each workflow its newest reporting run counts, as for the checks. `needed` are the files
    of those that must have one: a run that isn't made yet counts as still running. All in one
    statement, so a run can't appear between two answers.
    """
    waits, runs, going, bad = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM events WHERE repo_id = %(repo)s AND commit = %(commit)s)"
        "   OR NOT %(needed)s::text[] <@ coalesce(array_agg(workflow), '{}'),"
        " count(*), count(*) FILTER (WHERE ended IS NULL), count(*) FILTER (WHERE error IS NOT"
        "   NULL OR EXISTS (SELECT 1 FROM jobs WHERE run_id = newest.id AND state IN"
        "   ('failure', 'skipped', 'cancelled')))"
        " FROM (SELECT DISTINCT ON (workflow) id, workflow, ended, error FROM runs"
        "   WHERE repo_id = %(repo)s AND commit = %(commit)s AND reports"
        "   ORDER BY workflow, number DESC) newest",
        {"repo": repo_id, "commit": commit, "needed": list(needed)},
    ).fetchone()
    if waits or going:
        return GOING
    if bad:
        return "a workflow failed"
    return None if runs else "no workflow ran for it"


def add_release(conn, repo_id, commit, made):
    """Make this commit a release and queue its build. `made` is the config, or the
    BadDeployFile. The release's id, or None if there is one already or it is turned off."""
    bad = isinstance(made, BadDeployFile)
    _lock(conn, repo_id)
    if not _target(conn, repo_id)[0]:
        return None
    row = conn.execute(
        "INSERT INTO releases (repo_id, number, commit, config, error)"
        " SELECT %(repo)s, coalesce(max(number), 0) + 1, %(commit)s, %(config)s::jsonb,"
        "   %(error)s::text FROM releases WHERE repo_id = %(repo)s"
        " ON CONFLICT (repo_id, commit) DO NOTHING RETURNING id, number",
        {"repo": repo_id, "commit": commit, "config": None if bad else Jsonb(made),
         "error": str(made) if bad else None},
    ).fetchone()
    if row is None:
        return None
    if not bad:
        _arrive(conn, repo_id, *row, "build")
    return row[0]


# --- from stage to stage --------------------------------------------------------------


def _newer(conn, repo_id, stage, number):
    """Whether a release from `number` on is or was in this stage. One that failed or was
    cancelled there never took the place. A rollback changes nothing here: it only brings back
    a release that was there before."""
    return conn.execute(
        "SELECT EXISTS (SELECT 1 FROM deployments d JOIN releases r ON r.id = d.release_id"
        " WHERE d.repo_id = %s AND d.stage = %s AND r.number >= %s"
        "   AND d.state IN ('waiting', 'queued', 'running', 'success'))",
        (repo_id, stage, number),
    ).fetchone()[0]


def _queued(conn, repo_id, stage):
    return conn.execute(
        "SELECT EXISTS (SELECT 1 FROM deployments"
        " WHERE repo_id = %s AND stage = %s AND state = 'queued')",
        (repo_id, stage),
    ).fetchone()[0]


def _going_back(conn, repo_id, stage):
    """Whether a rollback is queued or running there."""
    return conn.execute(
        "SELECT EXISTS (SELECT 1 FROM deployments WHERE repo_id = %s AND stage = %s"
        " AND kind = 'rollback' AND state IN ('queued', 'running'))",
        (repo_id, stage),
    ).fetchone()[0]


def _arrive(conn, repo_id, release_id, number, stage):
    """The release comes to this stage by itself. The caller holds the repo's lock."""
    if _newer(conn, repo_id, stage, number):
        return
    is_on, automatic = _target(conn, repo_id)
    state, reason = "waiting" if stage == "prod" and not automatic else "queued", None
    if not is_on:
        state, reason = "cancelled", OFF
    elif state == "queued" and _going_back(conn, repo_id, stage):
        state, reason = "cancelled", "a rollback was asked for"
    else:
        conn.execute(
            "UPDATE deployments SET state = 'cancelled', reason = %s, ended = now()"
            " WHERE repo_id = %s AND stage = %s AND state IN ('waiting', 'queued')"
            "   AND kind <> 'rollback'",
            (f"replaced by release {number}", repo_id, stage),
        )
    _add(conn, repo_id, release_id, stage, "next", state, None, reason)


def _add(conn, repo_id, release_id, stage, kind, state, user_id, reason=None):
    return conn.execute(
        "INSERT INTO deployments (repo_id, release_id, stage, kind, state, user_id, reason, ended)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, CASE WHEN %s THEN now() END) RETURNING id",
        (repo_id, release_id, stage, kind, state, user_id, reason, state == "cancelled"),
    ).fetchone()[0]


# --- a deployment's life ----------------------------------------------------------------


def take(conn, deployer_id):
    """Hand the oldest queued deployment whose stage is free to this deployer, or None.
    Rollbacks go first, of whichever repo: something is broken there now.

    A repo that somebody else has locked just now is passed over: the deployer asks again.
    """
    ready = (
        "SELECT d.id, d.repo_id FROM deployments d JOIN targets t ON t.repo_id = d.repo_id"
        " JOIN repos ON repos.id = d.repo_id"
        " WHERE d.state = 'queued' AND t.is_on AND NOT EXISTS (SELECT 1 FROM deployments other"
        "   WHERE other.repo_id = d.repo_id AND other.stage = d.stage AND other.state = 'running')"
    )
    found = conn.execute(
        ready + " ORDER BY d.kind <> 'rollback', d.id LIMIT 1"
        " FOR NO KEY UPDATE OF repos SKIP LOCKED").fetchone()
    # Asked again now that the lock is ours: the first answer may be older than the lock.
    if found is None or not conn.execute(ready + " AND d.id = %s", found[:1]).fetchone():
        return None
    key = secrets.token_urlsafe(32)
    conn.execute(
        "UPDATE deployments SET state = 'running', tries = tries + 1, deployer_id = %s,"
        " key_hash = %s, alive = now(), used = '0', log = '', started = now() WHERE id = %s",
        (deployer_id, auth._token_hash(key), found[0]),
    )
    repo_id, stage, commit, config, image_id, slot = conn.execute(
        "SELECT d.repo_id, d.stage, r.commit, r.config, r.image_id, t.slot FROM deployments d"
        " JOIN releases r ON r.id = d.release_id JOIN targets t ON t.repo_id = d.repo_id"
        " WHERE d.id = %s",
        found[:1],
    ).fetchone()
    return Taken(found[0], key, repo_id, stage, commit, config, image_id, port(slot, stage))


def port(slot, stage):
    """Where an environment is reached from outside. None for the build."""
    return None if stage == "build" else FIRST_PORT + 10 * slot + ENVIRONMENTS.index(stage)


def held(conn, deployment_id, key):
    """(repo id, stage, commit) of the running deployment that this key belongs to."""
    row = conn.execute(
        "SELECT d.repo_id, d.stage, r.commit FROM deployments d"
        " JOIN releases r ON r.id = d.release_id"
        " WHERE d.id = %s AND d.key_hash = %s AND d.state = 'running'",
        (deployment_id, auth._token_hash(key)),
    ).fetchone()
    if row is None:
        raise Lost()
    return row


def alive(conn, deployment_id, key, log):
    """The deployer is there, and `log` is its whole log so far.

    Running time grows as for jobs: at most 15 s for each sign of life. Past 15 minutes the
    deployment fails and this raises Lost: the caller has to commit also then.
    """
    spent = "used + least(greatest(now() - alive, '0'), '15 seconds')"
    mine = " WHERE id = %s AND key_hash = %s AND state = 'running'"
    who = (deployment_id, auth._token_hash(key))
    # Asked without a lock: ending it needs the repo's lock before the row's.
    over = conn.execute(f"SELECT {spent} > '15 minutes' FROM deployments" + mine, who).fetchone()
    if over and over[0]:
        finish(conn, deployment_id, key, "failure", "took more than 15 minutes")
        raise Lost()
    found = conn.execute(
        f"UPDATE deployments SET used = {spent}, alive = now(), log = %s" + mine, (log, *who))
    if not found.rowcount:
        raise Lost()


def finish(conn, deployment_id, key, state, reason=None, image=None):
    """End it as its deployer says, and send the release on after a success. The same key and
    state again changes nothing. ValueError: an image that belongs to no successful build, or
    a successful build without one."""
    row = conn.execute(
        "SELECT repo_id, release_id, stage, kind FROM deployments WHERE id = %s", (deployment_id,)
    ).fetchone()
    if row is None:
        raise Lost()
    repo_id, release_id, stage, kind = row  # these never change
    if (image is not None) != (stage == "build" and state == "success"):
        raise ValueError("image: only a successful build has one")
    _lock(conn, repo_id)
    now = conn.execute(
        "SELECT state FROM deployments WHERE id = %s AND key_hash = %s FOR UPDATE",
        (deployment_id, auth._token_hash(key)),
    ).fetchone()
    if now and now[0] == state:
        return
    if not now or now[0] != "running":
        raise Lost()
    _end(conn, deployment_id, state, reason)
    if state != "success":
        return
    number = conn.execute(
        "UPDATE releases SET image_id = coalesce(image_id, %s) WHERE id = %s RETURNING number",
        (image, release_id),
    ).fetchone()[0]
    if kind != "rollback" and stage != STAGES[-1]:
        _arrive(conn, repo_id, release_id, number, STAGES[STAGES.index(stage) + 1])


def _end(conn, deployment_id, state, reason, user_id=None):
    conn.execute(
        "UPDATE deployments SET state = %s, reason = %s, ended = now(),"
        " user_id = coalesce(%s, user_id) WHERE id = %s",
        (state, reason, user_id, deployment_id),
    )


def silent(conn):
    """Queue those again whose deployer is silent, or end them. Returns how many."""
    quiet = "state = 'running' AND alive < now() - interval '60 seconds'"
    found = conn.execute(
        f"SELECT id, repo_id FROM deployments WHERE {quiet} ORDER BY repo_id, id").fetchall()
    count = 0
    for deployment_id, repo_id in found:
        _lock(conn, repo_id)
        row = conn.execute(  # read again: it may have finished or spoken meanwhile
            f"SELECT tries, stage FROM deployments WHERE id = %s AND {quiet} FOR UPDATE",
            (deployment_id,),
        ).fetchone()
        if row is None:
            continue
        count += 1
        tries, stage = row
        if not _target(conn, repo_id)[0]:
            _end(conn, deployment_id, "cancelled", OFF)
        elif _queued(conn, repo_id, stage):
            _end(conn, deployment_id, "cancelled",
                 "the deployer went silent, and another one is queued")
        elif tries >= TRIES:
            _end(conn, deployment_id, "failure", f"the deployer went silent {TRIES} times")
        else:
            conn.execute("UPDATE deployments SET state = 'queued' WHERE id = %s", (deployment_id,))
    return count


def forgive(conn):
    """Every running one counts as heard just now: our silence was not the deployer's."""
    conn.execute(
        "UPDATE deployments SET alive = now() WHERE id IN"
        " (SELECT id FROM deployments WHERE state = 'running' FOR UPDATE SKIP LOCKED)"
    )


# --- what people can do ------------------------------------------------------------------


def _find(conn, repo_id, deployment_id):
    """(release id, its number, stage, state), or Missing. Whoever wants to change something
    holds the repo's lock before asking."""
    row = conn.execute(
        "SELECT d.release_id, r.number, d.stage, d.state FROM deployments d"
        " JOIN releases r ON r.id = d.release_id WHERE d.id = %s AND d.repo_id = %s",
        (deployment_id, repo_id),
    ).fetchone()
    if row is None:
        raise Missing()
    return row


def stage_of(conn, repo_id, deployment_id):
    """Never changes, so it can be asked before anything is locked. Missing: no such one."""
    return _find(conn, repo_id, deployment_id)[2]


def not_free(conn, repo_id, stage):
    """Why nothing can be asked for there now, or None."""
    if not _target(conn, repo_id)[0]:
        return "off"
    if conn.execute(
        "SELECT 1 FROM deployments WHERE repo_id = %s AND stage = %s"
        " AND state IN ('queued', 'running')",
        (repo_id, stage),
    ).fetchone():
        return "busy"
    return None


def not_approve(conn, repo_id, deployment_id):
    """Why Approve would be refused now, or None."""
    _, _, stage, state = _find(conn, repo_id, deployment_id)
    if state != "waiting":
        return "not waiting"
    return "busy" if _queued(conn, repo_id, stage) else None


def _refuse(reason):
    if reason:
        raise Rejected(reason)


def approve(conn, repo_id, deployment_id, user_id):
    _lock(conn, repo_id)
    _refuse(not_approve(conn, repo_id, deployment_id))
    conn.execute(
        "UPDATE deployments SET state = 'queued', user_id = %s WHERE id = %s",
        (user_id, deployment_id),
    )


def reject(conn, repo_id, deployment_id, user_id):
    _lock(conn, repo_id)
    if _find(conn, repo_id, deployment_id)[3] != "waiting":
        raise Rejected("not waiting")
    name = conn.execute("SELECT name FROM users WHERE id = %s", (user_id,)).fetchone()[0]
    _end(conn, deployment_id, "cancelled", f"rejected by {name}", user_id)


def not_again(conn, repo_id, deployment_id):
    """Why Try again would be refused now, or None."""
    release_id, number, stage, state = _find(conn, repo_id, deployment_id)
    if state not in ("failure", "cancelled"):
        return "not possible"
    if conn.execute(
        "SELECT 1 FROM deployments WHERE release_id = %s AND stage = %s AND id > %s",
        (release_id, stage, deployment_id),
    ).fetchone():
        return "not the last"
    if _newer(conn, repo_id, stage, number + 1):
        return "newer release"
    return not_free(conn, repo_id, stage)


def again(conn, repo_id, deployment_id, user_id):
    """Queue the release of a failed or cancelled deployment for the same stage once more.
    The new deployment's id."""
    _lock(conn, repo_id)
    _refuse(not_again(conn, repo_id, deployment_id))
    release_id, _, stage, _ = _find(conn, repo_id, deployment_id)
    return _add(conn, repo_id, release_id, stage, "again", "queued", user_id)


def rollback(conn, repo_id, stage, number, user_id):
    """Queue an earlier release for this environment. The new deployment's id."""
    if stage not in ENVIRONMENTS:
        raise Missing()
    _lock(conn, repo_id)
    _refuse(not_free(conn, repo_id, stage))
    wanted = [r for r in earlier(conn, repo_id, stage) if r.number == number]
    if not wanted:
        raise Rejected("not possible")
    return _add(conn, repo_id, wanted[0].id, stage, "rollback", "queued", user_id)


# --- what runs, and what has to be kept --------------------------------------------------


def kept(conn, repo_id, stage):
    """The last KEPT releases that were successful there, the newest success first."""
    rows = conn.execute(
        "SELECT * FROM (SELECT DISTINCT ON (r.id) r.id, r.number, r.commit, r.config, r.image_id,"
        "   d.id AS deployment, d.ended FROM deployments d JOIN releases r ON r.id = d.release_id"
        "   WHERE d.repo_id = %s AND d.stage = %s AND d.state = 'success'"
        "   ORDER BY r.id, d.ended DESC, d.id DESC) latest"
        " ORDER BY ended DESC, deployment DESC LIMIT %s",
        (repo_id, stage, KEPT),
    ).fetchall()
    return [Release(*row[:-1]) for row in rows]


def live(conn, repo_id, stage):
    """The Release that this environment runs, or None."""
    return next(iter(kept(conn, repo_id, stage)), None)


def earlier(conn, repo_id, stage):
    """The Releases that this environment can go back to: all that are kept but the live one,
    which is the first."""
    return kept(conn, repo_id, stage)[1:]


def images(conn, repo_id):
    """The images that may still be needed: what runs or can be rolled back to, what is on its
    way, and what Try again could use."""
    needed = {r.image_id for stage in ENVIRONMENTS for r in kept(conn, repo_id, stage)}
    rows = conn.execute(
        "SELECT DISTINCT ON (d.release_id, d.stage) r.image_id, r.number, d.stage, d.state"
        " FROM deployments d JOIN releases r ON r.id = d.release_id"
        " WHERE d.repo_id = %s AND r.image_id IS NOT NULL"
        " ORDER BY d.release_id, d.stage, d.id DESC",
        (repo_id,),
    ).fetchall()
    for image, number, stage, state in rows:
        if image in needed:
            continue
        if state in ("waiting", "queued", "running") or (
            state in ("failure", "cancelled") and not _newer(conn, repo_id, stage, number + 1)
        ):
            needed.add(image)
    return needed


def state(conn):
    """([(repo id, stage, port, Release)] of all that has to run, the images to keep).

    Also of repos where deployment was turned off: what runs there keeps running. All from
    one snapshot, so an image can't fall between two answers. First in its transaction.
    """
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    running, keep = [], set()
    for repo_id, slot in conn.execute(
            "SELECT repo_id, slot FROM targets ORDER BY slot").fetchall():
        keep |= images(conn, repo_id)
        for stage in ENVIRONMENTS:
            if release := live(conn, repo_id, stage):
                running.append((repo_id, stage, port(slot, stage), release))
    return running, keep


# --- deployers -----------------------------------------------------------------------------


def add_deployer(conn, name, token_hash):
    """A new deployer, or a new token for the one of this name: the old one stops working."""
    conn.execute(
        "INSERT INTO deployers (name, token_hash) VALUES (%s, %s)"
        " ON CONFLICT (name) DO UPDATE SET token_hash = excluded.token_hash",
        (name, token_hash),
    )


def see_deployer(conn, token_hash):
    """The id of the deployer with this token, noted as seen now, or None."""
    row = conn.execute(
        "UPDATE deployers SET seen = now() WHERE token_hash = %s RETURNING id", (token_hash,)
    ).fetchone()
    return row and row[0]
