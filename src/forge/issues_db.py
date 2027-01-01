"""The SQL of issues: the rows and their notes, and the numbers shared with pull requests.

Invariants: as in db.py, a function takes an open connection and never commits. An issue's
state and the note about its change are written together. The database can't compare the
numbers of two tables, so `next_number` is the only place that gives one.
"""

import re
from collections import namedtuple

MOST_FIXED = 20  # issues that one pull request can close
# The sides are checked because "prefixes #1" and "fixes #1a" don't mean issue 1.
FIXES = re.compile(
    r"(?<!\w)(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)[ \t]+#([1-9][0-9]{0,8})(?!\w)", re.I)

Issue = namedtuple("Issue", "id number author title body state opened")  # author: the name
Short = namedtuple("Short", "number title author state opened")
Note = namedtuple("Note", "id user kind body pull created")  # pull: the number of the merged one
Link = namedtuple("Link", "number title state")  # an issue or a pull request, seen from the other

MENTION = re.compile(r"(?<!\w)#([1-9][0-9]{0,8})(?!\w)")  # "#12" in a text


def next_number(conn, repo_id):
    """The number of the repo's next issue or pull request.

    The repo's row stays locked until the transaction ends. That is a statement of its own: a
    statement sees the rows as they were when it began, so only the next one sees the number
    of whoever had the lock before. NO KEY, because the push log only needs the repo to stay.
    """
    conn.execute("SELECT 1 FROM repos WHERE id = %s FOR NO KEY UPDATE", (repo_id,))
    return conn.execute(
        "SELECT coalesce(max(number), 0) + 1 FROM ("
        " SELECT number FROM issues WHERE repo_id = %(repo)s"
        " UNION ALL SELECT number FROM pulls WHERE repo_id = %(repo)s) taken",
        {"repo": repo_id},
    ).fetchone()[0]


def add_issue(conn, repo_id, author_id, title, body):
    """The new issue's number."""
    number = next_number(conn, repo_id)
    conn.execute(
        "INSERT INTO issues (repo_id, number, author_id, title, body) VALUES (%s, %s, %s, %s, %s)",
        (repo_id, number, author_id, title, body),
    )
    return number


def find_issue(conn, repo_id, number, lock=False):
    """The Issue, or None. With `lock` nobody else changes it until the transaction ends."""
    row = conn.execute(
        "SELECT issues.id, number, users.name, title, body, state, opened"
        " FROM issues JOIN users ON users.id = author_id WHERE repo_id = %s AND number = %s"
        + (" FOR NO KEY UPDATE OF issues" if lock else ""),
        (repo_id, number),
    ).fetchone()
    return row and Issue(*row)


def list_issues(conn, repo_id, state, before, limit):
    """At most `limit` Shorts, newest first: those with this state ("all": any), and with a
    number below `before` unless it is None."""
    rows = conn.execute(
        "SELECT number, title, users.name, state, opened"
        " FROM issues JOIN users ON users.id = author_id"
        " WHERE repo_id = %(repo)s AND %(state)s IN (state, 'all')"
        "   AND (%(before)s::integer IS NULL OR number < %(before)s::integer)"
        " ORDER BY number DESC LIMIT %(limit)s",
        {"repo": repo_id, "state": state, "before": before, "limit": limit},
    ).fetchall()
    return [Short(*row) for row in rows]


def add_note(conn, issue_id, user_id, kind, body=""):
    row = conn.execute(
        "INSERT INTO issue_notes (issue_id, user_id, kind, body) VALUES (%s, %s, %s, %s)"
        " RETURNING id, (SELECT name FROM users WHERE users.id = user_id), kind, body,"
        "   NULL::integer, created",
        (issue_id, user_id, kind, body),
    ).fetchone()
    return Note(*row)


def notes_of(conn, issue_id, limit):
    """The newest `limit` Notes, in the order they were written."""
    rows = conn.execute(
        "SELECT note.id, users.name, kind, note.body, pulls.number, note.created"
        " FROM issue_notes note JOIN users ON users.id = user_id"
        " LEFT JOIN pulls ON pulls.id = pull_id"
        " WHERE issue_id = %s ORDER BY note.id DESC LIMIT %s",
        (issue_id, limit),
    ).fetchall()
    return [Note(*row) for row in reversed(rows)]


def change(conn, issue_id, user_id, kind):
    """Close it or open it again, with the note. The caller holds the issue and has looked
    whether that makes sense."""
    state = {"close": "closed", "reopen": "open"}[kind]
    conn.execute("UPDATE issues SET state = %s WHERE id = %s", (state, issue_id))
    add_note(conn, issue_id, user_id, kind)


# --- what a pull request fixes -------------------------------------------------


def fixed_numbers(*texts):
    """The numbers after "Fixes #12" and its like, each once, in order."""
    found = (int(number) for text in texts for number in FIXES.findall(text))
    return list(dict.fromkeys(found))[:MOST_FIXED]


def link(conn, repo_id, pull_id, numbers):
    """Remember that this pull request fixes those of the issues that exist."""
    conn.execute(
        "INSERT INTO fixes (pull_id, issue_id)"
        " SELECT %s, id FROM issues WHERE repo_id = %s AND number = ANY(%s::integer[])",
        (pull_id, repo_id, numbers),
    )


def close_fixed(conn, pull_id, user_id):
    """Close the open issues that this pull request fixes, in the transaction that says it is
    merged. Somebody may be closing one just now: the lock waits, and then looks again."""
    conn.execute(
        "WITH mine AS (SELECT issues.id FROM issues JOIN fixes ON issue_id = issues.id"
        "   WHERE pull_id = %(pull)s AND state = 'open'"
        "   ORDER BY issues.id FOR NO KEY UPDATE OF issues),"
        " closed AS (UPDATE issues SET state = 'closed' FROM mine WHERE issues.id = mine.id)"
        " INSERT INTO issue_notes (issue_id, user_id, kind, pull_id)"
        " SELECT id, %(user)s, 'close', %(pull)s FROM mine",
        {"pull": pull_id, "user": user_id},
    )


def kinds(conn, repo_id, numbers):
    """{number: "issues" or "pulls"} for those of the numbers that this repo has given."""
    return dict(conn.execute(
        "SELECT number, 'issues' FROM issues WHERE repo_id = %(repo)s AND number = ANY(%(all)s)"
        " UNION ALL"
        " SELECT number, 'pulls' FROM pulls WHERE repo_id = %(repo)s AND number = ANY(%(all)s)",
        {"repo": repo_id, "all": list(numbers)},
    ).fetchall())


def fixed_by(conn, pull_id):
    """Links to the issues that this pull request fixes, by number."""
    rows = conn.execute(
        "SELECT number, title, state FROM fixes JOIN issues ON issues.id = issue_id"
        " WHERE pull_id = %s ORDER BY number",
        (pull_id,),
    ).fetchall()
    return [Link(*row) for row in rows]


def fixing(conn, issue_id, limit):
    """Links to the newest `limit` pull requests that fix this issue."""
    rows = conn.execute(
        "SELECT number, title, state FROM fixes JOIN pulls ON pulls.id = pull_id"
        " WHERE issue_id = %s ORDER BY number DESC LIMIT %s",
        (issue_id, limit),
    ).fetchall()
    return [Link(*row) for row in rows]
