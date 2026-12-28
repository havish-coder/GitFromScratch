"""The SQL of pull requests: the rows, their reviews, comments and checks, the protection.

Invariant: as in db.py, a function takes an open connection and never commits. A merged or
closed pull request never changes again: every UPDATE here asks for an open one.
"""

from collections import namedtuple

from forge.db import Taken, User
from forge.protection import Protection

# author and ended_by are Users. For an open one, ended_by, base, head and made are the
# planned merge, or None.
Pull = namedtuple(
    "Pull", "id repo_id number author source title body state opened ended ended_by base head made")
Short = namedtuple("Short", "number title author source state opened")  # author: the name
# The first four fields are what `protection.blocked` reads. role: the person's role now.
Review = namedtuple("Review", "user verdict commit role body created")
Comment = namedtuple("Comment", "id user commit path side line body created")
Check = namedtuple("Check", "name state user created")

PULL = (
    "SELECT pulls.id, repo_id, number, author.id, author.name, source, title, body, state,"
    " opened, ended, ender.id, ender.name, base, head, made"
    " FROM pulls JOIN users author ON author.id = author_id"
    " LEFT JOIN users ender ON ender.id = ended_by"
)


class NotOpen(Exception):
    """The pull request is merged or closed already. Nothing was changed."""


# --- pull requests -------------------------------------------------------------


def _pull(row):
    row = list(row)
    row[11:13] = [User(*row[11:13]) if row[11] else None]
    row[3:5] = [User(*row[3:5])]
    return Pull(*row)


def add_pull(conn, repo_id, author_id, source, title, body):
    """The new Pull, or Taken if the source already has an open one.

    The repo's row is locked first, by a statement of its own: a statement sees the rows as
    they were when it began, so only the next one sees the number of whoever had the lock
    before. NO KEY, because the push log only needs the repo to stay there.
    """
    conn.execute("SELECT 1 FROM repos WHERE id = %s FOR NO KEY UPDATE", (repo_id,))
    row = conn.execute(
        "INSERT INTO pulls (repo_id, number, author_id, source, title, body)"
        " SELECT %(repo)s, coalesce(max(number), 0) + 1, %(author)s, %(source)s, %(title)s,"
        "   %(body)s FROM pulls WHERE repo_id = %(repo)s"
        " ON CONFLICT (repo_id, source) WHERE state = 'open' DO NOTHING RETURNING number",
        {"repo": repo_id, "author": author_id, "source": source, "title": title, "body": body},
    ).fetchone()
    if row is None:
        raise Taken(source)
    return find_pull(conn, repo_id, row[0])


def find_pull(conn, repo_id, number, lock=False):
    """The Pull, or None. With `lock` nobody else changes it until the transaction ends.

    FOR UPDATE also keeps new reviews out, as they point to this row. So whoever reads the
    reviews after this sees all there will be. The lock is a statement of its own: joined
    with the names in one, a row that changed meanwhile would come with its old ended_by.
    """
    if lock:
        conn.execute(
            "SELECT 1 FROM pulls WHERE repo_id = %s AND number = %s FOR UPDATE",
            (repo_id, number),
        )
    row = conn.execute(PULL + " WHERE repo_id = %s AND number = %s", (repo_id, number)).fetchone()
    return None if row is None else _pull(row)


def list_pulls(conn, repo_id, state, before, limit, happened=()):
    """At most `limit` Shorts, newest first: those with this state ("all": any), and with a
    number below `before` unless it is None. The ids in `happened` count as merged: main has
    their merge, only the row doesn't say so yet."""
    rows = conn.execute(
        "SELECT number, title, users.name, source, now.state, opened"
        " FROM pulls JOIN users ON users.id = author_id, LATERAL (SELECT"
        "   CASE WHEN pulls.id = ANY(%(happened)s) THEN 'merged' ELSE pulls.state END) now(state)"
        " WHERE repo_id = %(repo)s AND %(state)s IN (now.state, 'all')"
        "   AND (%(before)s::numeric IS NULL OR number < %(before)s::numeric)"
        " ORDER BY number DESC LIMIT %(limit)s",
        {"repo": repo_id, "state": state, "before": before, "limit": limit,
         "happened": list(happened)},
    ).fetchall()
    return [Short(*row) for row in rows]


def planned(conn, repo_id):
    """The open Pulls with a planned merge: `settle` has to look whether it happened."""
    rows = conn.execute(
        PULL + " WHERE repo_id = %s AND state = 'open' AND made IS NOT NULL ORDER BY number",
        (repo_id,),
    ).fetchall()
    return [_pull(row) for row in rows]


def _change(conn, pull_id, changes, **values):
    """Change an open pull request, or raise NotOpen."""
    done = conn.execute(
        f"UPDATE pulls SET {changes} WHERE id = %(id)s AND state = 'open'",
        {"id": pull_id, **values},
    )
    if not done.rowcount:
        raise NotOpen(pull_id)


def plan_merge(conn, pull_id, user_id, base, head, made):
    """Save what is about to happen: main moves from `base` to `made`, which merges `head`."""
    _change(
        conn, pull_id, "ended_by = %(user)s, base = %(base)s, head = %(head)s, made = %(made)s",
        user=user_id, base=base, head=head, made=made)


def clear_plan(conn, pull_id):
    _change(conn, pull_id, "ended_by = NULL, base = NULL, head = NULL, made = NULL")


def finish_merge(conn, pull_id):
    """The planned merge has happened. Without a plan, the table refuses."""
    _change(conn, pull_id, "state = 'merged', ended = now()")


def close_pull(conn, pull_id, user_id, base, head):
    """`base` and `head` are where main and the source are; both None if the source is gone.
    With a plan, the table refuses: that merge may have happened, so settle it first."""
    _change(
        conn, pull_id,
        "state = 'closed', ended = now(), ended_by = %(user)s, base = %(base)s, head = %(head)s",
        user=user_id, base=base, head=head)


# --- reviews and comments ------------------------------------------------------


def add_review(conn, pull_id, user_id, commit, verdict, body):
    """The new Review. It waits while someone holds the pull request with `lock`."""
    conn.execute(
        "INSERT INTO reviews (pull_id, user_id, commit, verdict, body)"
        " VALUES (%s, %s, %s, %s, %s)",
        (pull_id, user_id, commit, verdict, body),
    )
    return _reviews(conn, pull_id, user_id)[0]


def reviews_of(conn, pull_id):
    """The newest Review of each person, in the order they were written."""
    return _reviews(conn, pull_id, None)


def _reviews(conn, pull_id, user_id):
    rows = conn.execute(
        "SELECT users.name, verdict, commit,"
        "  CASE WHEN repos.owner_id = newest.user_id THEN 'admin' ELSE collaborators.role END,"
        "  newest.body, newest.created"
        " FROM (SELECT DISTINCT ON (user_id) * FROM reviews"
        "       WHERE pull_id = %(pull)s AND (%(user)s::bigint IS NULL OR user_id = %(user)s)"
        "       ORDER BY user_id, id DESC) newest"
        " JOIN users ON users.id = newest.user_id"
        " JOIN pulls ON pulls.id = newest.pull_id JOIN repos ON repos.id = pulls.repo_id"
        " LEFT JOIN collaborators ON collaborators.repo_id = repos.id"
        "   AND collaborators.user_id = newest.user_id"
        " ORDER BY newest.id",
        {"pull": pull_id, "user": user_id},
    ).fetchall()
    return [Review(*row) for row in rows]


def add_comment(conn, pull_id, user_id, commit, body, path=None, side=None, line=None):
    """The new Comment: on a line, or without path, side and line on the whole."""
    row = conn.execute(
        "INSERT INTO comments (pull_id, user_id, commit, path, side, line, body)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s)"
        " RETURNING id, (SELECT name FROM users WHERE users.id = user_id), commit, path, side,"
        "   line, body, created",
        (pull_id, user_id, commit, path, side, line, body),
    ).fetchone()
    return Comment(*row)


def comments_of(conn, pull_id):
    """Every Comment, in the order they were written."""
    rows = conn.execute(
        "SELECT comments.id, users.name, commit, path, side, line, body, comments.created"
        " FROM comments JOIN users ON users.id = user_id WHERE pull_id = %s ORDER BY comments.id",
        (pull_id,),
    ).fetchall()
    return [Comment(*row) for row in rows]


# --- checks and the protection -------------------------------------------------


def add_check(conn, repo_id, commit, name, state, user_id):
    """The new Check. Older results of the same name stay, but no longer count."""
    row = conn.execute(
        "INSERT INTO checks (repo_id, commit, name, state, user_id) VALUES (%s, %s, %s, %s, %s)"
        " RETURNING name, state, (SELECT users.name FROM users WHERE users.id = user_id), created",
        (repo_id, commit, name, state, user_id),
    ).fetchone()
    return Check(*row)


def checks_of(conn, repo_id, commit):
    """{name: newest state} of a commit, by name."""
    return dict(conn.execute(
        'SELECT DISTINCT ON (name COLLATE "C") name, state FROM checks'
        ' WHERE repo_id = %s AND commit = %s ORDER BY name COLLATE "C", id DESC',
        (repo_id, commit),
    ).fetchall())


def find_protection(conn, repo_id):
    """The Protection of main, or None if there is none."""
    row = conn.execute(
        "SELECT approvals, checks, up_to_date FROM protections WHERE repo_id = %s", (repo_id,)
    ).fetchone()
    return None if row is None else Protection(*row)


def set_protection(conn, repo_id, protection):
    """Save it, or with None take it away. The caller holds main's lock."""
    if protection is None:
        conn.execute("DELETE FROM protections WHERE repo_id = %s", (repo_id,))
        return
    conn.execute(
        "INSERT INTO protections (repo_id, approvals, checks, up_to_date)"
        " VALUES (%s, %s, %s, %s) ON CONFLICT (repo_id) DO UPDATE SET"
        " approvals = EXCLUDED.approvals, checks = EXCLUDED.checks,"
        " up_to_date = EXCLUDED.up_to_date",
        (repo_id, *protection),
    )
