"""The deployer with real containers (m8.md, section 6).

Each test has a label, a repo number and ports of its own, and removes what it made. Nothing
else on this computer is touched, and nothing is downloaded.
"""

import http.client
import io
import json
import os
import random
import socket
import subprocess
import tarfile
import threading
import time
import uuid

import pytest

from deployer_helpers import Died, PretendServer

IMAGES = ["python:3.13-slim", "python:3.11-slim"]  # the first that is here
APP = b"""
import http.server, os, sys
how = open("how").read()
if how == "crash":
    sys.exit("cannot start")
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        bad = how == "bad" or how == "outside" and self.headers["Host"].startswith("127.")
        body = (open("version").read() + " " + os.environ.get("GREETING", "")).encode()
        self.send_response(500 if bad else 200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass
print("listening", flush=True)
http.server.ThreadingHTTPServer(("0.0.0.0", int(os.environ["PORT"])), Handler).serve_forever()
"""


def docker(*args, check=True):
    done = subprocess.run(["docker", *args], capture_output=True, timeout=60)
    assert not check or done.returncode == 0, done.stderr
    return done.stdout.decode().strip()


@pytest.fixture(scope="module")
def base():
    for image in IMAGES:
        try:
            if docker("image", "inspect", "--format", "{{.Id}}", image, check=False):
                return image
        except (OSError, subprocess.TimeoutExpired):
            break
    if os.environ.get("TINYFORGE_NEED_DOCKER") == "1":
        pytest.fail("Docker or the image is missing")
    pytest.skip("no Docker or no Python image")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.2", 0))
        return sock.getsockname()[1]


class Server(PretendServer):
    files_of = {}

    def files(self, task, to):
        content = {"serve.py": APP, "how": b"good", "aux.py": b"", "odd: name": b"x",
                   **self.files_of[task["id"]]}
        with tarfile.open(fileobj=to, mode="w", format=tarfile.GNU_FORMAT) as tar:
            folder = tarfile.TarInfo("work")
            folder.type, folder.mode = tarfile.DIRTYPE, 0o755
            tar.addfile(folder)
            for name, data in content.items():
                info = tarfile.TarInfo("work/" + name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))


class World:
    def __init__(self, base):
        self.base, self.server = base, Server()
        self.name, self.repo = f"pytest-{uuid.uuid4().hex}", random.randrange(10**9, 10**10)
        self.port, self.images = free_port(), {}
        self.config = {"image": base, "start": "python serve.py", "port": 8000, "smoke": "/health",
                       "settings": {"dev": {"GREETING": "it's \"dev\" $HOME é"}}}

    def do(self, task):
        from deployer import work

        return work.do(self.server, task, self.name, [self.base], self.base)

    def task(self, number, stage="dev", **more):
        return {"id": number, "key": "k", "repo": self.repo, "name": "ada/shop", "stage": stage,
                "commit": f"{number:040x}", "config": self.config,
                "image": self.images.get(number), "port": self.port, **more}

    def build(self, number, how="good"):
        self.server.files_of = {number: {"version": b"v%d" % number, "how": how.encode()}}
        text, clean = self.do(self.task(number, "build"))
        assert clean, (text, self.server.log)
        self.images[number] = self.server.results[-1][2]
        self.server.keep.add(self.images[number])

    def right(self):
        from deployer import right

        return right.put_right(self.name, self.server.state(), self.base)

    def ask(self, address="127.0.0.2"):
        connection = http.client.HTTPConnection(address, self.port, timeout=15)
        try:
            connection.request("GET", "/")
            return connection.getresponse().read().decode()
        finally:
            connection.close()

    def ls(self, *what):
        form = "{{.Name}}" if what[0] == "network" else "{{.Names}}"
        found = docker(*what, "--filter", f"label=tinyforge.deployer={self.name}", "--format", form)
        return sorted(found.split())

    def container(self, what, number=None):
        return f"tinyforge-{what}-{self.repo}-dev" + (f"-{number}" if number else "")

    def only(self, number):
        assert self.ls("ps", "-a") == [self.container("app", number), self.container("gateway")]
        assert self.ls("network", "ls") == [self.container("net")]

    def remove(self):
        mine = f"label=tinyforge.deployer={self.name}"
        for ls, rm in [(("ps", "-aq"), ("rm", "-f")), (("network", "ls", "-q"), ("network", "rm")),
                       (("image", "ls", "-q"), ("image", "rm", "-f"))]:
            if found := set(docker(*ls, "--filter", mine).split()):
                docker(*rm, *found)


@pytest.fixture
def world(base):
    one = World(base)
    yield one
    one.remove()


class Visitors:
    """Four of them ask all the time. What each heard, and every request that got no answer."""

    def __init__(self, world):
        self.world, self.heard, self.lost, self.over = world, [], [], threading.Event()
        self.threads = [threading.Thread(target=self.visit, daemon=True) for _ in range(4)]

    def visit(self):
        while not self.over.is_set():
            try:
                self.heard.append(self.world.ask()[:2])
            except (OSError, http.client.HTTPException) as error:
                self.lost.append(repr(error))

    def __enter__(self):
        for thread in self.threads:
            thread.start()
        return self

    def __exit__(self, *_):
        self.over.set()
        for thread in self.threads:
            thread.join(20)


def test_two_versions_one_after_the_other(world):
    world.build(1)
    world.build(2)
    assert world.images[1] != world.images[2]
    assert world.do(world.task(1)) == ("success", True), world.server.log
    assert world.ask() == "v1 it's \"dev\" $HOME é"
    with pytest.raises(OSError):
        world.ask("127.0.0.1")  # where the Forge login would come along
    with Visitors(world) as visitors:
        time.sleep(0.5)
        assert world.do(world.task(2)) == ("success", True), world.server.log
        time.sleep(0.5)
    assert visitors.lost == [] and {"v1", "v2"} == set(visitors.heard)
    assert world.ask().startswith("v2")
    world.only(2)

    app = json.loads(docker("inspect", world.container("app", 2)))[0]
    host = app["HostConfig"]
    assert app["Image"] == world.images[2] == app["Config"]["Image"]
    assert host["CapDrop"] == ["ALL"] and host["PidsLimit"] == 256 and not host["PortBindings"]
    assert host["Memory"] == host["MemorySwap"] == 512 * 1024 * 1024
    assert host["RestartPolicy"]["Name"] == "unless-stopped"
    assert app["Config"]["User"] == "1000:1000"
    script = (
        "import socket\n"
        "for host in ('example.com', '1.1.1.1', 'host.docker.internal', '192.168.65.254'):\n"
        "  for port in (80, 5434):\n"
        "    try: socket.create_connection((host, port), 2); print('reached', host, port)\n"
        "    except OSError: pass\n"
        "print('done')")
    assert docker("exec", world.container("app", 2), "python", "-c", script) == "done"
    assert docker("exec", world.container("app", 2), "ls", "/work").split("\n") == [
        "aux.py", "how", "odd: name", "serve.py", "version"]


@pytest.mark.parametrize("how, reason", [
    ("bad", "no good answer from /health"), ("crash", "the app stopped right away"),
    ("outside", "it failed after the switch, so the old version is back")])
def test_a_broken_version_changes_nothing_for_the_visitors(world, how, reason, monkeypatch):
    from deployer import work

    monkeypatch.setattr(work, "SMOKE_FOR", 3)
    world.build(1)
    world.build(2, how)
    world.do(world.task(1))
    with Visitors(world) as visitors:
        text, _ = world.do(world.task(2))
        time.sleep(0.3)
    assert reason in text, world.server.log
    assert visitors.lost == [] and visitors.heard[-1] == "v1"
    if how == "crash":
        assert b"cannot start" in world.server.log
    world.only(1)


@pytest.mark.parametrize("moment", ["before the switch", "after the switch"])
def test_a_deployer_that_dies_in_the_middle(world, moment, monkeypatch):
    from deployer import docker as module

    world.build(1)
    world.build(2)
    world.do(world.task(1))
    real, dead = module.run, []

    def run(argv, *args, **more):
        if dead:
            raise Died
        done = real(argv, *args, **more)
        if argv[1:2] == ["start"] if moment.startswith("before") else argv[-1].startswith(
                world.container("app", 2) + " "):
            dead.append(True)
            raise Died
        return done

    monkeypatch.setattr(module, "run", run)
    with pytest.raises(Died):
        world.do(world.task(2))
    monkeypatch.setattr(module, "run", real)
    assert world.container("app", 2) in world.ls("ps", "-a")
    assert world.right() == []
    assert world.ask().startswith("v1")
    world.only(1)
    assert world.do(world.task(2)) == ("success", True)
    assert world.ask().startswith("v2")
    world.only(2)


def test_putting_right_after_somebody_removed_or_stopped_things(world):
    world.build(1)
    world.build(2)
    world.do(world.task(1))
    app, gateway = world.container("app", 1), world.container("gateway")
    docker("restart", "-t", "1", app, gateway)  # as when the computer starts again
    end = time.monotonic() + 15
    while time.monotonic() < end:
        try:
            if world.ask().startswith("v1"):
                break
        except (OSError, http.client.HTTPException):
            time.sleep(0.2)
    assert world.ask().startswith("v1")
    started = docker("inspect", "--format", "{{.State.StartedAt}}", app, gateway)
    assert world.right() == []
    assert docker("inspect", "--format", "{{.State.StartedAt}}", app, gateway) == started
    docker("stop", "-t", "1", app)
    docker("rm", "-f", gateway)
    world.server.keep.remove(world.images[2])
    assert world.right() == []
    assert world.ask().startswith("v1")
    world.only(1)
    left = docker("image", "ls", "--no-trunc", "--filter",
                  f"label=tinyforge.deployer={world.name}", "--format", "{{.ID}}")
    assert left == world.images[1]
    world.server.live, world.server.keep = {}, set()
    assert world.right() == []
    assert world.ls("ps", "-a") == [] == world.ls("network", "ls")


def test_a_port_that_is_taken(world):
    world.build(1)
    with socket.socket() as sock:
        sock.bind(("127.0.0.2", world.port))
        sock.listen()
        text, _ = world.do(world.task(1))
    assert text == f"failure: the port {world.port} is taken"
    assert world.do(world.task(1)) == ("success", True)


def test_a_base_image_that_is_missing_is_not_downloaded(world):
    missing = f"tinyforge.invalid/absent:{uuid.uuid4().hex}"
    world.config["image"], world.server.files_of = missing, {1: {}}
    from deployer import work

    text, _ = work.do(world.server, world.task(1, "build"), world.name, [missing], world.base)
    assert text == f'failure: the image "{missing}" isn\'t on this computer'
