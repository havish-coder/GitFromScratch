"""The HTTP API: who may do what, reading bodies safely, and which fault gets which code.

Invariant: nothing a client sends is read before the client is known to be allowed to send
it, and no database connection is held while a body arrives or a lock is awaited.
"""

import contextlib
import io
import json
import logging
import tempfile
from collections import namedtuple
from functools import partial
from typing import Annotated, Literal

import anyio
import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect

from forge import auth, db, protection
from forge.storage import BadBranch, Rejected
from tgit import refs
from tgit.repo import Busy, TgitError
from tgit.transfer import BadStream, TooLarge

PUSH_LIMIT = 100 * 1024 * 1024  # all three are read at call time
JSON_LIMIT = 1024 * 1024
STALL = 30  # seconds without a single byte of a body
LINE_LIMIT = 64 * 1024  # the JSON line in front of a push

RANK = {"read": 1, "write": 2, "admin": 3}
INTERNAL = "something went wrong on the server"
log = logging.getLogger("forge")

Access = namedtuple("Access", "user repo role")


# --- bodies ----------------------------------------------------------------------

Oid = Annotated[str, Field(pattern="^[0-9a-f]{40}$")]


class Body(BaseModel):
    model_config = ConfigDict(strict=True)  # "yes" is not true, 5 is not "5"


class Account(Body):
    name: str
    password: str


class RepoName(Body):
    name: str


class Role(Body):
    role: Literal["read", "write", "admin"] | None  # no default: {} must not remove a role


class Wants(Body):
    want: list[Oid]
    have: list[Oid]


class PushLine(Body):
    branch: str
    old: Oid | None
    new: Oid | None
    force: bool


def parse(model, data):
    """`data` as a `model`, or 422. The text names field and rule, never what was sent."""
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):  # RecursionError: "[[[[[[..."
        raise HTTPException(422, "body: not valid JSON") from None
    try:
        return model.model_validate(value)
    except ValidationError as error:
        first = error.errors()[0]
        field = ".".join(str(part) for part in first["loc"]) or "body"
        raise HTTPException(422, f"{field}: {first['msg']}") from None


async def read_body(request, file, limit):
    """Copy the body into `file`, counting as it arrives: Content-Length may lie."""
    chunks = request.stream()
    total = 0
    while True:
        try:
            with anyio.fail_after(STALL):  # per chunk: slow is fine, silent is not
                chunk = await anext(chunks, None)
        except TimeoutError:
            raise HTTPException(408, "no data received for too long") from None
        if chunk is None:
            return
        total += len(chunk)
        if total > limit:
            raise HTTPException(413, "the body is too large")
        file.write(chunk)


def json_body(model, guard):
    """A dependency that reads the body only after `guard` (login or role) has passed.

    A body declared as a route parameter would be read by FastAPI before any check, so a
    stranger could make the server take in and parse whatever they like.
    """

    async def read(request: Request, _=Depends(guard)):
        buffer = io.BytesIO()
        await read_body(request, buffer, JSON_LIMIT)
        return parse(model, buffer.getvalue())

    return read


def anyone():
    """The guard of the two routes that need no login."""


def closing():
    """Close the streams put in this list when the answer is over, also if the client left."""
    streams = []
    try:
        yield streams
    finally:
        for stream in streams:
            stream.close()


# --- faults ----------------------------------------------------------------------

# exception: (code, text or None for the exception's own, reason)
FAULTS = {
    TooLarge: (413, "the push, or an object in it, is too large", None),
    BadStream: (422, "the object stream is not valid", None),
    BadBranch: (422, "branch: not a valid name, or it clashes with another branch", None),
    auth.BadName: (422, None, None),  # these two name the rule, never the input
    auth.BadPassword: (422, None, None),
    Busy: (503, "the repository is busy: try again", None),  # its own text shows a path
    db.Taken: (409, "that name is taken", "taken"),
    db.OwnerRole: (409, "the owner's role can't be changed", "owner"),
    psycopg.OperationalError: (503, "the database can't be reached: try again", None),
    psycopg.Error: (500, INTERNAL, None),  # handled here so no traceback shows its text
    TgitError: (500, INTERNAL, None),  # damage in our files
    Exception: (500, INTERNAL, None),  # uvicorn logs the traceback
    ClientDisconnect: (400, "the client went away", None),  # nobody reads this
}


def error_reply(code, text, reason=None, headers=None):
    content = {"error": text} if reason is None else {"error": text, "reason": reason}
    return JSONResponse(content, code, headers)


def add_handlers(app):
    def fixed(code, text, reason):
        def handle(request, error):
            if isinstance(error, psycopg.Error):
                log.error("database error: %s", type(error).__name__)  # never its text
            elif code == 500 and isinstance(error, TgitError):
                log.error("repository error: %s", error)
            return error_reply(code, text or str(error), reason)

        return handle

    for kind, fault in FAULTS.items():  # the most specific class of an error wins
        app.add_exception_handler(kind, fixed(*fault))
    app.add_exception_handler(
        Rejected,
        lambda request, error: error_reply(409, f"rejected: {error.reason}", error.reason),
    )
    app.add_exception_handler(
        StarletteHTTPException,  # ours, and the router's 404 and 405
        lambda request, error: error_reply(
            error.status_code, error.detail, headers=error.headers
        ),
    )


def check_role(conn, repo, user, needed):
    """The user's role on `repo` (None: no such repo), or 404 or 403 below `needed`."""
    role = repo and db.role(conn, repo.id, user.id)
    # 404 and not 403, so that nobody can learn which private repos exist.
    if role is None:
        raise HTTPException(404, "no such repository")
    if RANK[role] < RANK[needed]:
        raise HTTPException(403, f"this needs the {needed} role")
    return role


def find_access(pool, owner, name, user, needed):
    """Access to owner/name for `user`, or 404 or 403. The API and the pages both ask here."""
    with pool.connection() as conn:
        repo = db.find_repo(conn, owner, name)
        role = check_role(conn, repo, user, needed)
    return Access(user, repo, role)


# --- the app ---------------------------------------------------------------------


def create_app(pool, storage):
    from forge import deploy_api, issues, pulls, runner_api  # here, as they import this module

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    add_handlers(app)

    # The dependencies that use the database are plain `def`, so they run in a thread, and
    # they give the connection back before they return.

    def bearer(request: Request):
        """The token. Only the header counts: a browser sends cookies on its own."""
        parts = request.headers.get("authorization", "").split()
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].isascii():
            raise HTTPException(401, "login needed", {"WWW-Authenticate": "Bearer"})
        return parts[1]

    def current_user(token: str = Depends(bearer)):
        with pool.connection() as conn:
            user = auth.who(conn, token)
        if user is None:
            raise HTTPException(401, "login needed", {"WWW-Authenticate": "Bearer"})
        return user

    def access(needed):
        def check(owner: str, name: str, user=Depends(current_user)):
            return find_access(pool, owner, name, user, needed)

        return check

    can_read, can_write, can_admin = access("read"), access("write"), access("admin")

    async def received(request: Request, _=Depends(can_write)):
        """The body of a push, in a temporary file that is gone after the request."""
        with tempfile.TemporaryFile() as file:
            await read_body(request, file, PUSH_LIMIT)
            file.seek(0)
            yield file

    @contextlib.contextmanager
    def recording(found, sent, current):
        """The log row around a branch move: written before it, committed after it.

        If main is about to move, a merge that was cut off is put right first and saved at
        once: after a forced push nobody could see any more that it had happened.

        The right to push is checked again first, as the body may have taken long.
        If the move fails, the row is undone. If only the commit fails, the branch has
        moved already and it counts, so the push succeeds and we log what was lost.
        """
        moved = False
        try:
            with pool.connection() as conn:  # commits when the block ends
                repo = storage.folder(found.repo.id)
                main = refs.read_head(repo)[0]
                if sent.branch == main:
                    pulls.settle(conn, repo, found.repo.id, current)
                    conn.commit()
                check_role(conn, found.repo, found.user, "write")
                protection.check_push(conn, found.repo.id, sent.branch, main)
                db.add_push(
                    conn, found.repo.id, found.user.id, sent.branch, sent.old, sent.new,
                    sent.force,
                )
                yield
                moved = True
        except psycopg.Error as error:
            if not moved:
                raise
            log.error(
                "push of repo %s moved a branch from %s to %s, but its log row was lost (%s)",
                found.repo.id, sent.old, sent.new, type(error).__name__,
            )

    # --- accounts ----------------------------------------------------------------

    @app.post("/api/users", status_code=201)
    def sign_up(sent=Depends(json_body(Account, anyone))):
        with pool.connection() as conn:
            user = auth.sign_up(conn, sent.name, sent.password)
        return {"name": user.name}

    @app.post("/api/login")
    def log_in(sent=Depends(json_body(Account, anyone))):
        with pool.connection() as conn:
            token = auth.log_in(conn, sent.name, sent.password)
        if token is None:  # one answer for both, so names can't be found out
            raise HTTPException(401, "wrong name or password")
        return {"token": token}

    @app.post("/api/logout", status_code=204)
    def log_out(token=Depends(bearer), _=Depends(current_user)):
        with pool.connection() as conn:
            auth.log_out(conn, token)
        return Response(status_code=204)

    # --- repos -------------------------------------------------------------------

    @app.post("/api/repos", status_code=201)
    def create_repo(
        user=Depends(current_user), sent=Depends(json_body(RepoName, current_user))
    ):
        auth.check_repo_name(sent.name)
        with pool.connection() as conn:  # row and folder: if the folder fails, no row stays
            repo = db.add_repo(conn, user.id, sent.name)
            storage.create(repo.id)
        return {"owner": repo.owner, "name": repo.name}

    @app.get("/api/repos/{owner}/{name}")
    def show_repo(found=Depends(can_read)):
        return {"owner": found.repo.owner, "name": found.repo.name, "role": found.role}

    @app.put("/api/repos/{owner}/{name}/collaborators/{user}", status_code=204)
    def set_collaborator(
        user: str, found=Depends(can_admin), sent=Depends(json_body(Role, can_admin))
    ):
        with pool.connection() as conn:
            other = db.find_user(conn, user)
            if other is None:
                raise HTTPException(404, "no such user")
            db.set_role(conn, found.repo.id, other[0].id, sent.role)
        return Response(status_code=204)

    # --- transfer ----------------------------------------------------------------

    @app.get("/api/repos/{owner}/{name}/refs")
    def show_refs(found=Depends(can_read)):
        return storage.refs(found.repo.id)

    @app.post("/api/repos/{owner}/{name}/fetch")
    def fetch(
        found=Depends(can_read),
        sent=Depends(json_body(Wants, can_read)),
        streams=Depends(closing),
    ):
        stream = storage.fetch(found.repo.id, sent.want, sent.have)  # refuses before a 200
        streams.append(stream)
        return StreamingResponse(stream, media_type="application/octet-stream")

    @app.post("/api/repos/{owner}/{name}/push")
    def push(found=Depends(can_write), file=Depends(received)):
        line = file.readline(LINE_LIMIT + 1)
        if len(line) > LINE_LIMIT or not line.endswith(b"\n"):
            raise HTTPException(422, "body: the first line must be JSON of at most 64 KiB")
        sent = parse(PushLine, line)
        if sent.old is None and sent.new is None:
            raise HTTPException(422, "old, new: they can't both be null")
        # Asked again just before the move. Here it saves storing objects for nothing; what
        # doesn't move main has answers of its own.
        if sent.new not in (None, sent.old):
            main = refs.read_head(storage.folder(found.repo.id))[0]
            with pool.connection() as conn:
                protection.check_push(conn, found.repo.id, sent.branch, main)
        storage.push(
            found.repo.id, file, sent.branch, sent.old, sent.new, sent.force,
            partial(recording, found, sent),
        )
        return {"branch": sent.branch, "old": sent.old, "new": sent.new}

    pulls.add_routes(app, pool, storage, access)
    issues.add_routes(app, pool, storage, access)
    runner_api.add_routes(app, pool, storage, bearer)
    deploy_api.add_routes(app, pool, storage, bearer)
    return app
