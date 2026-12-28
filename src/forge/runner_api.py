"""What a runner may ask over HTTP: take a job, fetch its files, send its log, finish it.

The invariant: every request needs a runner's token, and one about a job also the job's
newest key. A key that no longer counts gets 409 "stop", whatever the reason.
"""

import io
import re
import tarfile
import tempfile
from functools import partial
from typing import Literal

from fastapi import Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from forge import auth, db, jobs_db
from forge.app import Body, closing, json_body, read_body
from forge.web_read import blob_size
from tgit import worktree
from tgit.history import read_commit
from tgit.objects import FILE_MODE, FOLDER_MODE, parse_tree, read_blob, read_object
from tgit.repo import TgitError

MAX_FILES = 512 * 1024 * 1024  # bytes of a job's files, read at call time
LOG_PIECE = 64 * 1024
IN_MEMORY = 1024 * 1024  # of a tar, the rest goes to disk
OWNER = 1000  # the user of the container


def walk(folder, tree):
    """(folders, [(path, blob)]) of `tree` below work/, names as the bytes in the tree. Each
    folder comes after the one it is in.

    Only a name that could leave work/ is refused: the files go into a Linux container, so
    what Windows can't hold is fine. The limits are needed because one tree can be in
    many places: a few small objects could name billions of files.
    """
    folders, files = [b"work"], []
    count = size = 0
    pending = [(tree, b"work")]
    while pending:
        oid, above = pending.pop()
        kind, data = read_object(folder, oid)
        if kind != "tree":
            raise TgitError(f"{oid} is a {kind}, not a tree")
        for mode, name, child in parse_tree(data):  # which refuses an empty name, and NUL
            if name in (b".", b"..") or b"/" in name:
                raise TgitError(f"unsupported tree {oid}: a name that leaves its folder")
            path = above + b"/" + name
            count, size = count + 1, size + len(path)
            if count > worktree.MAX_FILES or size > worktree.MAX_PATHS:  # entries, not bytes
                raise TgitError(f"tree {tree} is too large")
            if mode == FOLDER_MODE:
                folders.append(path)
                pending.append((child, path))
            elif mode == FILE_MODE:
                files.append((path, child))
            else:
                raise TgitError(f"unsupported tree {oid}: mode {mode.decode()}")
    return folders, files


def pack(folder, commit):
    """A file with the tar of the commit's files below work/, or 422.

    Blob by blob into a temporary file, so the repo is never in memory as a whole. A blob's
    size is read from its header first, so one that is too large is never unpacked.
    """
    file = tempfile.SpooledTemporaryFile(IN_MEMORY)
    try:
        found = read_commit(folder, commit)
        seconds = found.committer.seconds
        folders, files = walk(folder, found.tree)
        # GNU format and surrogateescape: a name's bytes arrive as they are, UTF-8 or not.
        with tarfile.open(fileobj=file, mode="w", format=tarfile.GNU_FORMAT,
                          encoding="utf-8", errors="surrogateescape") as tar:

            def member(name, mode, size=0, kind=tarfile.REGTYPE, data=None):
                info = tarfile.TarInfo(name)
                info.type, info.mode, info.size, info.mtime = kind, mode, size, seconds
                info.uid = info.gid = OWNER
                tar.addfile(info, data)

            def text(path):
                return path.decode("utf-8", "surrogateescape")

            for path in folders:  # a folder before what is in it
                member(text(path), 0o755, kind=tarfile.DIRTYPE)
            total = 0
            for path, oid in files:
                total += blob_size(folder, oid)
                if total > MAX_FILES:
                    raise HTTPException(422, "the files of this commit are too large")
                data = read_blob(folder, oid)
                member(text(path), 0o644, len(data), data=io.BytesIO(data))
    except (TgitError, OSError, ValueError, OverflowError):
        file.close()
        raise HTTPException(422, "the files of this commit can't be read") from None
    except BaseException:
        file.close()
        raise
    file.seek(0)
    return file


class Finish(Body):
    state: Literal["success", "failure"]
    reason: str | None


def add_routes(app, pool, storage, bearer):
    base = "/api/runner"

    def runner(token: str = Depends(bearer)):
        """The id of the runner. A user's token is in another table, so it is no good here."""
        with pool.connection() as conn:
            found = jobs_db.see_runner(conn, auth._token_hash(token))
        if found is None:
            raise HTTPException(401, "login needed", {"WWW-Authenticate": "Bearer"})
        return found

    def keyed(request: Request, job: str, _=Depends(runner)):
        """(the job's id, its key) as sent; whether they fit is asked where they are used."""
        key = request.headers.get("job-key")
        if key is None:
            raise HTTPException(422, "Job-Key: the header is missing")
        if not re.fullmatch("[1-9][0-9]{0,17}", job):
            raise HTTPException(404, "no such job")
        return int(job), key

    async def piece(request: Request, _=Depends(keyed)):
        buffer = io.BytesIO()
        await read_body(request, buffer, LOG_PIECE)
        return buffer.getvalue()

    def stop():
        return HTTPException(409, "stop")

    @app.post(base + "/take")
    def take(runner_id=Depends(runner)):
        with pool.connection() as conn:
            taken = jobs_db.take(conn, runner_id)
            if taken is None:
                return Response(status_code=204)
            owner, name = conn.execute(
                "SELECT users.name, repos.name FROM repos JOIN users ON users.id = owner_id"
                " WHERE repos.id = %s",
                (taken.repo_id,),
            ).fetchone()
        return {"id": taken.id, "key": taken.key, "repo": f"{owner}/{name}",
                "commit": taken.commit, "image": taken.image, "steps": taken.steps}

    @app.get(base + "/jobs/{job}/files")
    def files(held=Depends(keyed), streams=Depends(closing)):
        try:
            with pool.connection() as conn:
                repo_id, commit = jobs_db.held(conn, *held)
        except jobs_db.Lost:
            raise stop() from None
        tar = pack(storage.folder(repo_id), commit)
        streams.append(tar)
        return StreamingResponse(
            iter(partial(tar.read, 64 * 1024), b""), media_type="application/x-tar")

    @app.post(base + "/jobs/{job}/log")
    def log_piece(request: Request, held=Depends(keyed), data=Depends(piece)):
        start = request.query_params.get("start", "")
        if not re.fullmatch("[0-9]{1,9}", start):
            raise HTTPException(422, "start: a position in the log")
        size = None
        try:
            with pool.connection() as conn:
                try:
                    size = jobs_db.heartbeat(conn, *held, int(start), data)
                except jobs_db.Lost:
                    pass  # caught in here: the end of a job that took too long is committed
        except jobs_db.BadPart as error:
            raise HTTPException(413 if error.too_much else 422, str(error)) from None
        if size is None:
            raise stop()
        return {"size": size}

    @app.post(base + "/jobs/{job}/finish", status_code=204)
    def finish(held=Depends(keyed), sent=Depends(json_body(Finish, keyed))):
        reason = sent.reason
        if reason is not None and (
            len(reason) > 200 or reason.splitlines() not in ([], [reason])
            or not db._storable(reason)
        ):
            raise HTTPException(422, "reason: a line of at most 200 characters")
        try:
            with pool.connection() as conn:
                jobs_db.finish(conn, *held, sent.state, reason)
        except jobs_db.Lost:
            raise stop() from None
        return Response(status_code=204)
