"""M7 `forge.runner_api`: what a runner may ask, and `add-runner` (contract m7.md, section 6)."""

import io
import json
import tarfile
from pathlib import Path

import pytest

from run_helpers import CI, change, checks, clean_runners, flow, jobs, rows, tx

pytest_plugins = ["forge_fixtures"]

FILES = {
    CI: flow("push", jobs={"test": [], "after": ["test"]}),
    "README": b"hello\r\n",
    "empty": b"",
    "data/raw/blob.bin": bytes(range(256)) * 300,
    "data/x y.csv": b"a,b\n",
}


@pytest.fixture
def api(pool):
    """The module under test is there, and no runner is left from another test."""
    import forge.runner_api  # noqa: F401

    clean_runners(pool)


@pytest.fixture
def home(tmp_path, monkeypatch, db_settings):
    """`add-runner` writes into a home of its own and into the test database."""
    folder = tmp_path / "home"
    folder.mkdir()
    monkeypatch.setenv("USERPROFILE", str(folder))
    monkeypatch.setenv("HOME", str(folder))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: folder))
    monkeypatch.setenv("FORGE_DB_NAME", db_settings.name)
    return folder


def add_runner(name, url="http://127.0.0.1:8010"):
    from forge.__main__ import main

    return main(["add-runner", name, "--url", url])


@pytest.fixture
def new_runner(api, home):
    """new_runner("box") is its token. The file is removed, so another name can follow."""

    def make(name="box"):
        assert add_runner(name) == 0
        path = home / "tinyforge-runner.json"
        token = json.loads(path.read_bytes())["token"]
        path.unlink()
        return token

    return make


class Stage:
    """ada/shop with one run of two jobs, and a runner."""

    def __init__(self, shop, token):
        from forge import db, jobs_db, workflow

        self.shop, self.server, self.pool, self.token = shop, shop.server, shop.server.pool, token
        self.commit = shop.commit(FILES)
        assert shop.push(self.commit).status == 200
        with self.pool.connection() as conn:
            user = db.find_user(conn, "ada")[0].id
        self.run = tx(self.pool, jobs_db.add_run, shop.id, "ci.yml",
                      workflow.read(FILES[CI], "ci.yml"), "push", "main", self.commit, user)

    def ask(self, method, path, token=None, key=None, json=None, body=None):
        headers = {} if key is None else {"Job-Key": key}
        return self.server.request(method, "/api/runner" + path, json=json, body=body,
                                   token=token or self.token, headers=headers)

    def take(self, token=None):
        reply = self.ask("POST", "/take", token)
        assert reply.status == 200, (reply.status, reply.body)
        return reply.json

    def files(self, job, key=None):
        return self.ask("GET", f"/jobs/{job['id']}/files", key=key or job["key"])

    def log(self, job, start, data, key=None):
        return self.ask("POST", f"/jobs/{job['id']}/log?start={start}",
                        key=key or job["key"], body=data)

    def finish(self, job, state="success", reason=None, key=None):
        return self.ask("POST", f"/jobs/{job['id']}/finish", key=key or job["key"],
                        json={"state": state, "reason": reason})

    def job(self, name="test"):
        return jobs(self.pool, self.run)[name]

    def stored(self):
        parts = rows(self.pool, "SELECT data FROM log_parts ORDER BY job_id, try, start")
        return b"".join(bytes(part["data"]) for part in parts)

    def hand_out_again(self):
        """The runner goes silent, and another try is taken."""
        from forge import jobs_db

        change(self.pool, "UPDATE jobs SET alive = now() - interval '61 s' WHERE state = 'running'")
        tx(self.pool, jobs_db.dead_jobs)
        return self.take()


@pytest.fixture
def stage(new_runner, shop):
    return Stage(shop, new_runner())


def stopped(reply):
    assert reply.status == 409 and b"stop" in reply.body, (reply.status, reply.body)
    return True


def requests(job):
    return [("POST", "/take", None, None),
            ("GET", f"/jobs/{job['id']}/files", None, None),
            ("POST", f"/jobs/{job['id']}/log?start=0", b"x", None),
            ("POST", f"/jobs/{job['id']}/finish", None, {"state": "success", "reason": None})]


# --- tokens and keys ----------------------------------------------------------------


@pytest.mark.parametrize("which", ["none", "of a user", "wrong"])
def test_every_request_needs_a_runners_token(stage, which):
    job = stage.take()
    token = {"none": None, "of a user": stage.shop.ada, "wrong": "x" * 43}[which]
    for method, path, body, data in requests(job):
        reply = stage.server.request(method, "/api/runner" + path, body=body, json=data,
                                     token=token, headers={"Job-Key": job["key"]})
        assert reply.status in (401, 403), (path, reply.status, reply.body)
    assert stage.job()["state"] == "running" and stage.job("after")["state"] == "waiting"
    assert stage.stored() == b""


def test_a_runners_token_works_nowhere_else(stage):
    for method, path, body in [("GET", "/api/repos/ada/shop", None),
                               ("GET", "/api/repos/ada/shop/refs", None),
                               ("POST", "/api/repos", {"name": "mine"})]:
        reply = stage.server.request(method, path, json=body, token=stage.token)
        assert reply.status == 401, (path, reply.status, reply.body)


@pytest.mark.parametrize("key", [None, "wrong", "other job"])
def test_a_job_needs_its_own_key(stage, key):
    job = stage.take()
    if key == "other job":
        from forge import jobs_db, workflow

        user = rows(stage.pool, "SELECT user_id FROM runs")[0]["user_id"]
        tx(stage.pool, jobs_db.add_run, stage.shop.id, "other.yml",
           workflow.read(flow("push"), "other.yml"), "push", "main", stage.commit, user)
        key = stage.take()["key"]
    for method, path, body, data in requests(job)[1:]:
        reply = stage.ask(method, path, key=key, body=body, json=data)
        if key is None:  # the contract names no code for a missing header
            assert 400 <= reply.status < 500, (path, reply.status, reply.body)
        else:
            assert stopped(reply)
    assert stage.job()["state"] == "running" and stage.stored() == b""


def test_an_old_key_is_stopped_after_a_new_hand_out(stage):
    old = stage.take()
    new = stage.hand_out_again()
    assert new["id"] == old["id"] and new["key"] != old["key"]
    assert stopped(stage.files(old))
    assert stopped(stage.log(old, 0, b"old"))
    assert stopped(stage.log(old, 0, b""))
    assert stopped(stage.finish(old))
    assert stage.job()["state"] == "running" and stage.stored() == b""
    assert stage.finish(new).status == 204


def test_a_cancelled_job_is_stopped(stage):
    from forge import jobs_db

    job = stage.take()
    tx(stage.pool, jobs_db.cancel_run, stage.run)
    assert stopped(stage.log(job, 0, b""))
    assert stopped(stage.files(job))
    assert stopped(stage.finish(job))
    assert stage.job()["state"] == "cancelled"


# --- take ---------------------------------------------------------------------------


def test_take_gives_the_job_or_204(stage):
    job = stage.take()
    assert job == {"id": stage.job()["id"], "key": job["key"], "repo": "ada/shop",
                   "commit": stage.commit, "image": "tinyforge/job", "steps": ["pytest -q"]}
    assert isinstance(job["key"], str) and job["key"]
    reply = stage.ask("POST", "/take")  # `after` waits for `test`
    assert (reply.status, reply.body) == (204, b"")
    assert stage.finish(job).status == 204
    assert stage.take()["id"] == stage.job("after")["id"]


# --- files --------------------------------------------------------------------------


def test_the_files_are_a_tar_of_the_commit(stage, git, scratch):
    job = stage.take()
    reply = stage.files(job)
    assert reply.status == 200, reply.body
    assert reply.headers["content-type"] == "application/x-tar"

    local = f"--git-dir={stage.shop.local}"
    listed = git(local, "ls-tree", "-r", "-z", "--name-only", stage.commit, cwd=scratch)
    paths = [path.decode() for path in listed.split(b"\0") if path]
    folders = git(local, "ls-tree", "-r", "-d", "-z", "--name-only", stage.commit, cwd=scratch)
    folders = {"work"} | {f"work/{path.decode()}" for path in folders.split(b"\0") if path}
    seconds = int(git(local, "log", "-1", "--format=%ct", stage.commit, cwd=scratch))

    with tarfile.open(fileobj=io.BytesIO(reply.body)) as tar:
        members = tar.getmembers()
        found = {member.name.rstrip("/"): member for member in members}
        assert len(found) == len(members)
        assert set(found) == folders | {f"work/{path}" for path in paths}
        for name, member in found.items():
            assert (member.uid, member.gid, member.mtime) == (1000, 1000, seconds), name
            if name in folders:
                assert member.isdir() and member.mode == 0o755, name
            else:
                assert member.isfile() and member.mode == 0o644, name
        for path in paths:
            expected = git(local, "cat-file", "blob", f"{stage.commit}:{path}", cwd=scratch)
            assert tar.extractfile(found[f"work/{path}"]).read() == expected, path
    with tarfile.open(fileobj=io.BytesIO(stage.files(job).body)) as tar:  # asked twice
        assert [member.name.rstrip("/") for member in tar.getmembers()] == list(found)


def test_files_that_cannot_be_read_are_422(stage):
    from tgit.objects import hash_object

    job = stage.take()
    oid = hash_object("blob", FILES["README"])
    path = stage.shop.folder / "objects" / oid[:2] / oid[2:]
    path.chmod(0o666)
    path.unlink()
    reply = stage.files(job)
    assert reply.status == 422, (reply.status, reply.body)


# --- the log ------------------------------------------------------------------------


def test_the_log_is_safe_to_send_twice(stage):
    job = stage.take()
    first = stage.log(job, 0, b"$ pytest\n\x00\xff")
    assert (first.status, first.json) == (200, {"size": 11})
    for start, data in [(0, b"$ pytest\n\x00\xff"), (5, b"something longer")]:
        reply = stage.log(job, start, data)
        assert (reply.status, reply.json) == (200, {"size": 11})
    assert stage.log(job, 11, b"ok\n").json == {"size": 14}
    assert stage.stored() == b"$ pytest\n\x00\xffok\n"


def test_an_empty_piece_is_a_heartbeat(stage):
    job = stage.take()
    change(stage.pool, "UPDATE jobs SET alive = now() - interval '12 s' WHERE state = 'running'")
    reply = stage.log(job, 0, b"")
    assert (reply.status, reply.json) == (200, {"size": 0})
    assert 12 <= stage.job()["used"].total_seconds() <= 15
    assert rows(stage.pool, "SELECT now() - alive < interval '5 s' AS fresh FROM jobs"
                " WHERE state = 'running'") == [{"fresh": True}]


def test_a_gap_is_422(stage):
    job = stage.take()
    stage.log(job, 0, b"abc")
    reply = stage.log(job, 4, b"late")
    assert reply.status == 422, (reply.status, reply.body)
    assert stage.stored() == b"abc"


def test_a_piece_of_more_than_64_kib_is_refused(stage):
    job = stage.take()
    reply = stage.log(job, 0, b"x" * (64 * 1024 + 1))
    assert reply.status in (413, 422), (reply.status, reply.body)
    assert stage.stored() == b""


def test_the_log_of_a_try_has_at_most_4_mib(stage):
    job = stage.take()
    piece = b"x" * (64 * 1024)
    for number in range(64):
        reply = stage.log(job, number * len(piece), piece)
        assert reply.status == 200, (number, reply.body)
    assert reply.json == {"size": 4 * 1024 * 1024}
    reply = stage.log(job, 4 * 1024 * 1024, b"y")
    assert reply.status == 413, (reply.status, reply.body)
    assert len(stage.stored()) == 4 * 1024 * 1024
    assert stage.log(job, 4 * 1024 * 1024, b"").status == 200, "it goes on"


def test_the_11th_minute_fails_the_job(stage):
    job = stage.take()
    change(stage.pool, "UPDATE jobs SET used = interval '10 min 59 s',"
           " alive = now() - interval '5 s' WHERE state = 'running'")
    stage.log(job, 0, b"")  # the contract names no answer for this one
    assert (stage.job()["state"], stage.job()["reason"]) == (
        "failure", "took more than 10 minutes")
    assert stopped(stage.log(job, 0, b""))


# --- finish -------------------------------------------------------------------------


@pytest.mark.parametrize("state, reason", [("success", None),
                                           ("failure", "step 1 ended with 1")])
def test_finish_is_safe_to_send_twice(stage, state, reason):
    job = stage.take()
    for _ in range(2):
        reply = stage.finish(job, state, reason)
        assert (reply.status, reply.body) == (204, b"")
    assert (stage.job()["state"], stage.job()["reason"]) == (state, reason)
    assert checks(stage.pool, stage.commit)["ci / test"] == state
    assert stopped(stage.finish(job, "failure" if state == "success" else "success"))
    assert stopped(stage.log(job, 0, b""))
    assert stopped(stage.files(job))
    assert stage.job()["state"] == state


@pytest.mark.parametrize("state, reason", [
    ("cancelled", None), ("skipped", None), ("running", None),
    ("failure", "x" * 201), ("failure", "two\nlines")])
def test_finish_refuses_what_a_runner_may_not_say(stage, state, reason):
    job = stage.take()
    reply = stage.finish(job, state, reason)
    assert reply.status == 422, (reply.status, reply.body)
    assert stage.job()["state"] == "running"


def test_a_reason_of_200_characters_is_taken(stage):
    job = stage.take()
    assert stage.finish(job, "failure", "x" * 200).status == 204


# --- add-runner ---------------------------------------------------------------------


def test_add_runner_writes_the_file_and_keeps_only_a_hash(api, home, capsys):
    assert add_runner("box") == 0
    written = json.loads((home / "tinyforge-runner.json").read_bytes())
    assert set(written) == {"url", "name", "token"}
    assert (written["url"], written["name"]) == ("http://127.0.0.1:8010", "box")
    assert len(written["token"]) >= 32
    said = "".join(capsys.readouterr())
    assert written["token"] not in said
    from forge import db

    with db.connect(db.settings_from_env()) as conn:
        [row] = conn.execute("SELECT name, token_hash FROM runners").fetchall()
    assert row[0] == "box" and written["token"] not in row[1]


def test_add_runner_again_replaces_the_token(api, home, server):
    path = home / "tinyforge-runner.json"
    tokens = []
    for _ in range(2):
        assert add_runner("box") == 0
        tokens.append(json.loads(path.read_bytes())["token"])
    old, new = tokens
    assert old != new
    take = lambda token: server.request("POST", "/api/runner/take", token=token).status
    assert take(old) in (401, 403) and take(new) == 204
    assert len(rows(server.pool, "SELECT * FROM runners")) == 1


@pytest.mark.parametrize("name, url", [("other", "http://127.0.0.1:8010"),
                                       ("box", "http://127.0.0.1:9999")])
def test_add_runner_does_not_overwrite_another_file(api, home, name, url):
    assert add_runner("box") == 0
    path = home / "tinyforge-runner.json"
    before = path.read_bytes()
    add_runner(name, url)  # the contract names no exit code
    assert path.read_bytes() == before


# --- the runner's Client against the real server ------------------------------------


def test_the_client_gets_the_reason_of_a_422(stage, tmp_path, monkeypatch):
    from runner import client
    from tgit.objects import hash_object

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    job = stage.take()
    oid = hash_object("blob", FILES["README"])
    path = stage.shop.folder / "objects" / oid[:2] / oid[2:]
    path.chmod(0o666)
    path.write_bytes(b"junk")
    reply = stage.files(job)
    assert reply.status == 422, (reply.status, reply.body)
    said = reply.json["error"]
    real = client.Client(f"http://127.0.0.1:{stage.server.port}", stage.token)
    with open(tmp_path / "files.tar", "w+b") as to, pytest.raises(client.Rejected) as caught:
        real.files(job, to)
    assert (caught.value.status, caught.value.reason) == (422, said)


def test_names_that_windows_cannot_hold_arrive_in_the_tar(stage, git, scratch):
    from forge import db, jobs_db, workflow
    from tgit import objects

    names = [b"aux.py", b"a:b", b"x.", b"what?.txt", b"caf\xff.txt", b"dir./con"]
    local = stage.shop.local
    stored = {name: objects.write_object(local, "blob", b"of " + name) for name in names}
    stored[CI.encode()] = objects.write_object(local, "blob", FILES[CI])
    who = "Ada <ada@example.com> 1700000000 +0000"
    text = (f"tree {objects.write_tree(local, stored)}\nauthor {who}\ncommitter {who}\n\nm\n")
    commit = objects.write_object(local, "commit", text.encode())
    listed = git(f"--git-dir={local}", "ls-tree", "-r", "-z", "--name-only", commit, cwd=scratch)
    listed = {path for path in listed.split(b"\0") if path}
    assert set(names) <= listed
    reply = stage.shop.push(commit, None, "odd")
    assert reply.status == 200, reply.body
    with stage.pool.connection() as conn:
        user = db.find_user(conn, "ada")[0].id
    tx(stage.pool, jobs_db.cancel_run, stage.run)  # so the next job is of this commit
    tx(stage.pool, jobs_db.add_run, stage.shop.id, "ci.yml",
       workflow.read(FILES[CI], "ci.yml"), "push", "odd", commit, user)
    job = stage.take()
    reply = stage.files(job)
    assert reply.status == 200, reply.body
    found = {}
    with tarfile.open(fileobj=io.BytesIO(reply.body), encoding="utf-8",
                      errors="surrogateescape") as tar:
        for member in tar.getmembers():
            if member.isfile():
                name = member.name.encode("utf-8", "surrogateescape")
                found[name] = tar.extractfile(member).read()
    assert set(found) == {b"work/" + path for path in listed}
    for name in names:
        assert found[b"work/" + name] == b"of " + name, name
