"""What the deployer may ask over HTTP (contract m8.md, section 5): take a deployment, fetch
the files of a build, say that it is alive, finish it, and ask what has to run.

The same invariant as in runner_api: every request needs a deployer's token, and one about a
deployment also its newest key. A key that no longer counts gets 409 "stop".
"""

import io
import re
from functools import partial
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import Field

from forge import auth, db, deploys_db, runner_api
from forge.app import closing, json_body, read_body

LOG_LIMIT = 64 * 1024


class Finish(runner_api.Finish):
    image: Annotated[str, Field(pattern="^sha256:[0-9a-f]{64}$")] | None


def add_routes(app, pool, storage, bearer):
    base = "/api/deployer"
    one = base + "/tasks/{task}"

    def deployer(token: str = Depends(bearer)):
        """The id of the deployer. Users and runners have their tokens in other tables."""
        with pool.connection() as conn:
            found = deploys_db.see_deployer(conn, auth._token_hash(token))
        if found is None:
            raise HTTPException(401, "login needed", {"WWW-Authenticate": "Bearer"})
        return found

    def keyed(request: Request, task: str, _=Depends(deployer)):
        """(the deployment's id, its key) as sent; whether they fit is asked where they are
        used."""
        key = request.headers.get("job-key")
        if key is None:
            raise HTTPException(422, "Job-Key: the header is missing")
        if not re.fullmatch("[1-9][0-9]{0,17}", task):
            raise HTTPException(404, "no such task")
        return int(task), key

    async def whole_log(request: Request, _=Depends(keyed)):
        buffer = io.BytesIO()
        await read_body(request, buffer, LOG_LIMIT)
        return buffer.getvalue()

    def stop():
        return HTTPException(409, "stop")

    @app.post(base + "/take")
    def take_deployment(deployer_id=Depends(deployer)):
        with pool.connection() as conn:
            taken = deploys_db.take(conn, deployer_id)
            if taken is None:
                return Response(status_code=204)
            owner, name = conn.execute(
                "SELECT users.name, repos.name FROM repos JOIN users ON users.id = owner_id"
                " WHERE repos.id = %s",
                (taken.repo_id,),
            ).fetchone()
        return {"id": taken.id, "key": taken.key, "repo": taken.repo_id,
                "name": f"{owner}/{name}", "stage": taken.stage, "commit": taken.commit,
                "config": taken.config, "image": taken.image_id, "port": taken.port}

    @app.get(one + "/files")
    def build_files(held=Depends(keyed), streams=Depends(closing)):
        try:
            with pool.connection() as conn:
                repo_id, stage, commit = deploys_db.held(conn, *held)
        except deploys_db.Lost:
            raise stop() from None
        if stage != "build":
            raise HTTPException(404, "only a build has files")
        tar = runner_api.pack(storage.folder(repo_id), commit)
        streams.append(tar)
        return StreamingResponse(
            iter(partial(tar.read, 64 * 1024), b""), media_type="application/x-tar")

    @app.post(one + "/alive", status_code=204)
    def deployment_alive(held=Depends(keyed), log=Depends(whole_log)):
        lost = False
        with pool.connection() as conn:
            try:
                deploys_db.alive(conn, *held, log)
            except deploys_db.Lost:
                lost = True  # caught in here: the end of one that took too long is committed
        if lost:
            raise stop()
        return Response(status_code=204)

    @app.post(one + "/finish", status_code=204)
    def finish_deployment(held=Depends(keyed), sent=Depends(json_body(Finish, keyed))):
        reason = sent.reason
        if reason is not None and (
            len(reason) > 200 or reason.splitlines() not in ([], [reason])
            or not db._storable(reason)
        ):
            raise HTTPException(422, "reason: a line of at most 200 characters")
        try:
            with pool.connection() as conn:
                deploys_db.finish(conn, *held, sent.state, reason, sent.image)
        except deploys_db.Lost:
            raise stop() from None
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        return Response(status_code=204)

    @app.get(base + "/state")
    def deployer_state(_=Depends(deployer)):
        with pool.connection() as conn:
            live, keep = deploys_db.state(conn)
        return {
            "live": [
                {"repo": repo_id, "stage": stage, "deployment": release.deployment,
                 "commit": release.commit, "config": release.config,
                 "image": release.image_id, "port": port}
                for repo_id, stage, port, release in live
            ],
            "keep": sorted(keep),
        }
