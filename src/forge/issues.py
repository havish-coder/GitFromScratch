"""Issues: who may write, close and open them again (contract m9-issues.md).

The invariant: every function checks the role and the limits itself, so the pages, which call
the same functions, can't do more than the API. Nothing here touches a file or a branch.

`at` is (pool, storage, user, owner, name), as in pulls.py.
"""

import re

from fastapi import Depends, HTTPException, Request
from fastapi.responses import Response

from forge import issues_db
from forge.app import Body, check_role, find_access, json_body
from forge.pulls import _one_line, _one_of, _text, _time
from forge.storage import Rejected

# They are read at call time.
PAGE = 50  # issues in one answer of the list
NOTES = 500  # notes shown of one issue
PULLS = 50  # pull requests shown that fix it


def _found(issue):
    if issue is None:
        raise HTTPException(404, "no such issue")
    return issue


def _note(note):
    return note._asdict() | {"created": _time(note.created)}


# --- the functions of the contract ---------------------------------------------


def open_issue(pool, storage, user, owner, name, *, title, body):
    """A new issue, as `show_issue` gives it."""
    repo = find_access(pool, owner, name, user, "read").repo
    _one_line("title", title, 200)
    _text("body", body)
    with pool.connection() as conn:
        number = issues_db.add_issue(conn, repo.id, user.id, title, body)
    return show_issue(pool, storage, user, owner, name, number=number)


def list_issues(pool, storage, user, owner, name, *, state="open", before=None):
    """The newest PAGE issues of this state, or those older than number `before`."""
    repo = find_access(pool, owner, name, user, "read").repo
    _one_of("state", state, ("open", "closed", "all"))
    with pool.connection() as conn:
        found = issues_db.list_issues(conn, repo.id, state, before, PAGE + 1)
    return {
        "issues": [issue._asdict() | {"opened": _time(issue.opened)} for issue in found[:PAGE]],
        "more": len(found) > PAGE,
    }


def show_issue(pool, storage, user, owner, name, *, number):
    repo = find_access(pool, owner, name, user, "read").repo
    with pool.connection() as conn:
        issue = _found(issues_db.find_issue(conn, repo.id, number))
        notes = issues_db.notes_of(conn, issue.id, NOTES + 1)
        pulls = issues_db.fixing(conn, issue.id, PULLS)
    return {
        "number": issue.number, "title": issue.title, "body": issue.body,
        "author": issue.author, "state": issue.state, "opened": _time(issue.opened),
        "notes": [_note(note) for note in notes[-NOTES:]], "more": len(notes) > NOTES,
        "pulls": [pull._asdict() for pull in pulls],
    }


def add_comment(pool, storage, user, owner, name, *, number, body):
    repo = find_access(pool, owner, name, user, "read").repo
    _text("body", body)
    if not body.strip():
        raise HTTPException(422, "body: write something first")
    with pool.connection() as conn:
        issue = _found(issues_db.find_issue(conn, repo.id, number))
        return _note(issues_db.add_note(conn, issue.id, user.id, "comment", body))


def close_issue(*at, number):
    _change(*at, number, "close", "closed")


def reopen_issue(*at, number):
    _change(*at, number, "reopen", "open")


def _change(pool, storage, user, owner, name, number, kind, wanted):
    """Readers may do this only with their own issues."""
    repo = find_access(pool, owner, name, user, "read").repo
    with pool.connection() as conn:
        issue = _found(issues_db.find_issue(conn, repo.id, number, lock=True))
        check_role(conn, repo, user, "read" if user.name == issue.author else "write")
        if issue.state == wanted:
            raise Rejected(wanted)
        issues_db.change(conn, issue.id, user.id, kind)


def kinds(pool, storage, user, owner, name, *, numbers):
    """{number: "issues" or "pulls"}: what each number is in this repo. For links on pages."""
    repo = find_access(pool, owner, name, user, "read").repo
    with pool.connection() as conn:
        return issues_db.kinds(conn, repo.id, numbers)


# --- the routes ----------------------------------------------------------------


class NewIssue(Body):
    title: str
    body: str


class NewNote(Body):
    body: str


def add_routes(app, pool, storage, access):
    """The routes: each reads the request, and one function above does the work."""
    can_read = access("read")  # what needs more depends on the issue: the functions ask
    base = "/api/repos/{owner}/{name}/issues"

    def at(found):
        return pool, storage, found.user, found.repo.owner, found.repo.name

    def numbered(number: str):
        if not re.fullmatch("[1-9][0-9]{0,8}", number):
            raise HTTPException(404, "no such issue")
        return int(number)

    @app.post(base, status_code=201)
    def post_issue(found=Depends(can_read), sent=Depends(json_body(NewIssue, can_read))):
        return open_issue(*at(found), **sent.model_dump())

    @app.get(base)
    def get_issues(request: Request, found=Depends(can_read)):
        before = request.query_params.get("before")
        if before is not None and not re.fullmatch("[1-9][0-9]{0,8}", before):
            raise HTTPException(422, "before: the number of an issue")
        state = request.query_params.get("state", "open")
        return list_issues(*at(found), state=state, before=before and int(before))

    @app.get(base + "/{number}")
    def get_issue(found=Depends(can_read), number=Depends(numbered)):
        return show_issue(*at(found), number=number)

    @app.post(base + "/{number}/comments", status_code=201)
    def post_note(
        found=Depends(can_read), number=Depends(numbered),
        sent=Depends(json_body(NewNote, can_read)),
    ):
        return add_comment(*at(found), number=number, body=sent.body)

    @app.post(base + "/{number}/close", status_code=204)
    def post_close(found=Depends(can_read), number=Depends(numbered)):
        close_issue(*at(found), number=number)
        return Response(status_code=204)

    @app.post(base + "/{number}/reopen", status_code=204)
    def post_reopen(found=Depends(can_read), number=Depends(numbered)):
        reopen_issue(*at(found), number=number)
        return Response(status_code=204)
