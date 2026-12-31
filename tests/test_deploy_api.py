"""M8 `forge.deploy_api`: what the deployer may ask, and `add-deployer` (m8.md, section 5)."""

import io
import json
import tarfile

import pytest

from deploy_helpers import CONFIG, STAGES, clean_deployers, image_of, rules
from run_helpers import change, clean_runners, rows, tx
from test_runner_api import home, stopped  # noqa: F401  (home is a fixture)

pytest_plugins = ["forge_fixtures"]

URL = "http://127.0.0.1:8010"
FILE = "tinyforge-deployer.json"
FILES = {"README": b"hello\r\n", "app/serve.py": b"print()\n"}


def add(name="pc", url=URL, program="deployer"):
    from forge.__main__ import main

    return main([f"add-{program}", name, "--url", url])


def token_in(folder, file=FILE):
    return json.loads((folder / file).read_bytes())["token"]


class Stage:
    """ada/shop with deployment on and one release, and a deployer."""

    def __init__(self, shop, token):
        self.shop, self.server, self.pool, self.token = shop, shop.server, shop.server.pool, token
        self.commit = shop.commit(FILES)
        assert shop.push(self.commit).status == 200
        self.do("turn", shop.id, True, False)
        self.release = self.do("add_release", shop.id, self.commit, CONFIG)

    def do(self, name, *args):
        return tx(self.pool, getattr(rules(), name), *args)

    def ask(self, method, path, token=None, key=None, **sent):
        return self.server.request(method, "/api/deployer" + path, token=token or self.token,
                                   headers={} if key is None else {"Job-Key": key}, **sent)

    def take(self):
        reply = self.ask("POST", "/take")
        assert reply.status == 200, (reply.status, reply.body)
        return reply.json

    def files(self, task, key=None):
        return self.ask("GET", f"/tasks/{task['id']}/files", key=key or task["key"])

    def alive(self, task, log=b"", key=None):
        return self.ask("POST", f"/tasks/{task['id']}/alive", key=key or task["key"], body=log)

    def finish(self, task, state="success", reason=None, key=None, image=None):
        if image is None and task["stage"] == "build" and state == "success":
            image = image_of(1)
        return self.ask("POST", f"/tasks/{task['id']}/finish", key=key or task["key"],
                        json={"state": state, "reason": reason, "image": image})

    def run(self, *stages):
        for stage in stages:
            task = self.take()
            assert task["stage"] == stage
            assert self.finish(task).status == 204

    def state(self):
        reply = self.ask("GET", "/state")
        assert reply.status == 200, (reply.status, reply.body)
        return reply.json

    def row(self, task):
        return rows(self.pool, "SELECT * FROM deployments WHERE id = %s", task["id"])[0]


@pytest.fixture
def stage(shop, home):  # noqa: F811
    pool = shop.server.pool
    clean_deployers(pool)
    clean_runners(pool)
    assert add() == 0
    return Stage(shop, token_in(home))


def requests(task):
    done = {"state": "failure", "reason": None, "image": None}
    return [("POST", "/take", {}),
            ("GET", "/state", {}),
            ("GET", f"/tasks/{task['id']}/files", {}),
            ("POST", f"/tasks/{task['id']}/alive", {"body": b"x"}),
            ("POST", f"/tasks/{task['id']}/finish", {"json": done})]


# --- tokens and keys -----------------------------------------------------------------


@pytest.mark.parametrize("which", ["none", "of a user", "of a runner", "wrong"])
def test_every_request_needs_a_deployers_token(stage, home, which):  # noqa: F811
    task = stage.take()
    assert add("box", program="runner") == 0
    token = {"none": None, "of a user": stage.shop.ada, "wrong": "x" * 43,
             "of a runner": token_in(home, "tinyforge-runner.json")}[which]
    for method, path, sent in requests(task):
        reply = stage.server.request(method, "/api/deployer" + path, token=token,
                                     headers={"Job-Key": task["key"]}, **sent)
        assert reply.status == 401, (path, reply.status, reply.body)
    assert stage.row(task)["state"] == "running" and bytes(stage.row(task)["log"]) == b""


def test_a_deployers_token_works_nowhere_else(stage):
    for method, path in [("GET", "/api/repos/ada/shop"), ("GET", "/api/repos/ada/shop/refs"),
                         ("POST", "/api/runner/take")]:
        reply = stage.server.request(method, path, token=stage.token)
        assert reply.status == 401, (path, reply.status, reply.body)


def test_a_task_needs_its_own_newest_key(stage):
    old = stage.take()
    change(stage.pool, "UPDATE deployments SET alive = now() - interval '61 s'")
    stage.do("silent")
    new = stage.take()
    assert new["id"] == old["id"] and new["key"] != old["key"]
    for key in (old["key"], "wrong"):
        for method, path, sent in requests(new)[2:]:
            assert stopped(stage.ask(method, path, key=key, **sent))
    for method, path, sent in requests(new)[2:]:
        assert stage.ask(method, path, **sent).status == 422, path  # no key at all
    assert stage.row(new)["state"] == "running" and bytes(stage.row(new)["log"]) == b""
    assert stage.finish(new).status == 204


@pytest.mark.parametrize("number", ["0", "x", "-1", "9" * 30])
def test_a_number_that_is_none_is_404(stage, number):
    for method, path, sent in requests({"id": number})[2:]:
        assert stage.ask(method, path, key="k", **sent).status == 404, path


# --- take and files --------------------------------------------------------------------


def test_take_gives_the_task_or_204(stage):
    build = stage.take()
    assert build == {"id": build["id"], "key": build["key"], "repo": stage.shop.id,
                     "name": "ada/shop", "stage": "build", "commit": stage.commit,
                     "config": CONFIG, "image": None, "port": None}
    reply = stage.ask("POST", "/take")
    assert (reply.status, reply.body) == (204, b"")
    assert stage.finish(build).status == 204
    dev = stage.take()
    assert (dev["stage"], dev["image"], dev["port"]) == ("dev", image_of(1), 8001)
    assert dev["key"] != build["key"]


def test_only_a_build_gets_the_files(stage):
    build = stage.take()
    reply = stage.files(build)
    assert reply.status == 200 and reply.headers["content-type"] == "application/x-tar"
    with tarfile.open(fileobj=io.BytesIO(reply.body)) as tar:
        found = {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}
    assert found == {f"work/{name}": data for name, data in FILES.items()}
    stage.finish(build)
    assert stopped(stage.files(build))
    assert stage.files(stage.take()).status == 404


# --- alive -------------------------------------------------------------------------------


def test_alive_brings_the_whole_log_with_any_byte(stage):
    task = stage.take()
    for log in (b"one\n", b"one\n\x00\xff two\n", b"one\n\x00\xff two\n"):
        reply = stage.alive(task, log)
        assert (reply.status, reply.body) == (204, b"")
        assert bytes(stage.row(task)["log"]) == log


def test_a_log_has_at_most_64_kib(stage):
    task = stage.take()
    assert stage.alive(task, b"x" * 65536).status == 204
    assert stage.alive(task, b"y" * 65537).status == 413
    assert bytes(stage.row(task)["log"]) == b"x" * 65536


def test_after_15_minutes_it_is_stopped_and_that_is_saved(stage):
    task = stage.take()
    change(stage.pool, "UPDATE deployments SET used = '14 min 59 s',"
           " alive = now() - interval '5 s'")
    assert stopped(stage.alive(task, b"x"))
    assert (stage.row(task)["state"], stage.row(task)["reason"]) == (
        "failure", "took more than 15 minutes")


# --- finish ------------------------------------------------------------------------------


@pytest.mark.parametrize("state, reason", [("success", None), ("failure", "the build failed")])
def test_finish_is_safe_to_send_twice(stage, state, reason):
    task = stage.take()
    for _ in range(2):
        reply = stage.finish(task, state, reason)
        assert (reply.status, reply.body) == (204, b"")
    assert (stage.row(task)["state"], stage.row(task)["reason"]) == (state, reason)
    assert stopped(stage.finish(task, "failure" if state == "success" else "success"))
    assert stopped(stage.alive(task, b"late"))
    assert len(rows(stage.pool, "SELECT * FROM deployments")) == (2 if state == "success" else 1)


@pytest.mark.parametrize("sent", [
    {"state": "cancelled"}, {"state": "waiting"}, {"reason": "x" * 201}, {"reason": "a\nb"},
    {"reason": "a\x00b"}, {"image": "tinyforge/app-1:latest"}, {"image": image_of(1) + "\n"},
    {"image": 5}, {"image": image_of(1)}, {"state": "success"}, None,
    {"state": "success", "image": "tinyforge/app-1:latest"},
    {"state": "success", "image": image_of(1) + "\n"}])
def test_finish_refuses_what_a_deployer_may_not_say(stage, sent):
    task = stage.take()
    body = {"state": "failure", "reason": None, "image": None}
    body = body | sent if sent else {"state": "failure", "reason": None}
    reply = stage.ask("POST", f"/tasks/{task['id']}/finish", key=task["key"], json=body)
    assert reply.status == 422, (reply.status, reply.body)
    assert stage.row(task)["state"] == "running"


def test_only_a_build_brings_an_image(stage):
    stage.run("build")
    dev = stage.take()
    assert stage.finish(dev, image=image_of(2)).status == 422
    assert stage.finish(dev, reason="x" * 200).status == 204
    assert rows(stage.pool, "SELECT image_id FROM releases") == [{"image_id": image_of(1)}]


# --- the state ----------------------------------------------------------------------------


def test_the_state_says_what_runs_and_what_to_keep(stage):
    assert stage.state() == {"live": [], "keep": []}
    stage.run("build")
    assert stage.state() == {"live": [], "keep": [image_of(1)]}  # dev is queued
    stage.run("dev", "qa")
    state = stage.state()
    newest = {row["stage"]: row["id"] for row in rows(stage.pool, "SELECT * FROM deployments")}
    assert state["live"] == [
        {"repo": stage.shop.id, "stage": name, "deployment": newest[name],
         "commit": stage.commit, "config": CONFIG, "image": image_of(1),
         "port": 8000 + STAGES.index(name)} for name in ("dev", "qa")]
    assert state["keep"] == [image_of(1)]


def test_the_state_has_every_repo_also_when_it_was_turned_off(stage):
    from forge import db

    with stage.pool.connection() as conn:
        user = db.find_user(conn, "ada")[0].id
    other = tx(stage.pool, db.add_repo, user, "other").id
    stage.run("build", "dev")
    stage.do("turn", stage.shop.id, False, False)
    stage.do("turn", other, True, False)
    stage.do("add_release", other, "b" * 40, CONFIG)
    assert stage.finish(stage.take(), image=image_of(2)).status == 204
    stage.run("dev")
    state = stage.state()
    assert [(one["repo"], one["port"], one["image"]) for one in state["live"]] == [
        (stage.shop.id, 8001, image_of(1)), (other, 8011, image_of(2))]
    assert state["keep"] == sorted([image_of(1), image_of(2)])


def test_the_state_is_of_one_moment(stage, monkeypatch):
    stage.run("build")
    dev, real = stage.take(), rules().images

    def images(conn, repo_id):
        found = real(conn, repo_id)
        assert stage.finish(dev).status == 204  # while the state is being read
        return found

    monkeypatch.setattr(rules(), "images", images)
    assert stage.state()["live"] == []
    monkeypatch.undo()
    assert [one["stage"] for one in stage.state()["live"]] == ["dev"]


def test_the_deployer_itself_against_this_server(stage, monkeypatch):
    """Its client and all its steps with the real server. Only Docker is a pretend one."""
    from deployer import docker, right, work
    from deployer.client import Client
    from deployer_helpers import BASE, PretendDocker
    from runner.client import Rejected, Stop

    pretend = PretendDocker()
    monkeypatch.setattr(docker, "run", pretend.run)
    client = Client(f"http://127.0.0.1:{stage.server.port}", stage.token)
    change(stage.pool, "UPDATE releases SET config = jsonb_set(jsonb_set(config, '{image}',"
           " to_jsonb(%s::text)), '{smoke}', '\"/health\"')", BASE)
    done = []
    while task := client.take():
        assert work.do(client, task, "pc", [BASE], BASE) == ("success", True)
        done.append(task["stage"])
    assert done == ["build", "dev", "qa", "uat"]
    names = [name for name in pretend.build_input if pretend.build_input[name] is not None]
    assert sorted(names) == ["Dockerfile", "work/README", "work/app/serve.py"]
    assert right.put_right("pc", client.state(), BASE) == []
    assert [pretend.serving(port) for port in range(8001, 8005)] == [pretend.built] * 3 + [None]
    log = rows(stage.pool, "SELECT log FROM deployments WHERE stage = 'dev'")[0]["log"]
    assert b"switched to the new version" in bytes(log)
    for ask in (client.alive, lambda task, log: client.finish(task, "failure", None)):
        with pytest.raises(Stop):
            ask({"id": 1, "key": "old"}, b"")
    client.token = "x"
    with pytest.raises(Rejected):
        client.state()


# --- add-deployer --------------------------------------------------------------------------


def test_add_deployer_writes_the_file_and_keeps_only_a_hash(stage, home, capsys):  # noqa: F811
    written = json.loads((home / FILE).read_bytes())
    assert (written["url"], written["name"]) == (URL, "pc") and len(written["token"]) >= 32
    assert add() == 0
    said = "".join(capsys.readouterr())
    new = token_in(home)
    assert new != stage.token and new not in said and stage.token not in said
    [row] = rows(stage.pool, "SELECT * FROM deployers WHERE name = 'pc'")
    assert new not in row["token_hash"]
    assert stage.ask("GET", "/state").status == 401  # the old one stopped working
    assert stage.ask("GET", "/state", token=new).status == 200
    assert rows(stage.pool, "SELECT seen > now() - interval '9 s' AS seen FROM deployers"
                " WHERE name = 'pc'") == [{"seen": True}]


@pytest.mark.parametrize("name, url", [("other", URL), ("pc", "http://127.0.0.1:9999")])
def test_add_deployer_does_not_overwrite_another_file(stage, home, name, url):  # noqa: F811
    before = (home / FILE).read_bytes()
    assert add(name, url) == 1
    assert (home / FILE).read_bytes() == before
    assert stage.ask("GET", "/state").status == 200


@pytest.mark.parametrize("args", [["add-deployer"], ["add-deployer", "pc"],
                                  ["add-deployer", "--url", URL], ["setup", "pc"]])
def test_add_deployer_needs_a_name_and_an_address(args):
    from forge.__main__ import main

    with pytest.raises(SystemExit) as stop:
        main(args)
    assert stop.value.code == 2
