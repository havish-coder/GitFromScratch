"""The deployer against a pretend Docker and a pretend server (m8.md, section 6)."""

import importlib
import json
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from deployer_helpers import (BASE, CONFIG, LABEL, NAME, Died, PretendDocker, PretendServer,
                              a_task, image_of)

APP = "tinyforge-app-7-dev-{}"
GATEWAY = "tinyforge-gateway-7-dev"
FAILED_AFTER = "it failed after the switch, so the old version is back"


def mod(name):
    return importlib.import_module(f"deployer.{name}")


class World:
    """Release 1 runs in dev, and deployment 2 is to follow."""

    def __init__(self, monkeypatch, old=True):
        self.docker, self.server, self.monkeypatch = PretendDocker(), PretendServer(), monkeypatch
        for name, value in {"RETRY_EVERY": 0.01, "SMOKE_EVERY": 0.01, "SMOKE_FOR": 0.05}.items():
            monkeypatch.setattr(mod("work"), name, value)
        monkeypatch.setattr(mod("docker"), "run", self.docker.run)
        self.docker.add_image(1)
        self.docker.add_image(2)
        self.server.keep = {image_of(1), image_of(2)}
        if old:
            assert self.do(a_task(number=1)) == ("success", True)
            self.docker.calls.clear()
            self.docker.served.clear()
            self.server.results.clear()
            self.server.asked.clear()

    def do(self, task):
        return mod("work").do(self.server, task, NAME, [BASE], BASE)

    def right(self):
        return mod("right").put_right(NAME, self.server.state(), BASE)

    def check(self):
        """Docker is as the records say, with nothing left over."""
        live = self.server.live.get("dev")
        assert self.docker.serving() == (live and live["image"])
        names = {GATEWAY, APP.format(live["deployment"])} if live else set()
        assert set(self.docker.containers) == names
        assert len(self.docker.networks) == (1 if live else 0)

    def result(self):
        [result] = self.server.results
        return result


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


@pytest.fixture
def empty(monkeypatch):
    return World(monkeypatch, old=False)


# --- building ---------------------------------------------------------------------------


def test_a_build_makes_one_tagged_image_from_our_dockerfile(world):
    start = 'python -c "print(\'$HOME\\\\\')" é'
    task = a_task("build", 9, config=CONFIG | {"start": start})
    assert world.do(task) == ("success", True)
    assert world.result() == ("success", None, world.docker.built)
    [build] = [call for call in world.docker.calls if call[1] == "build"]
    assert build[-1] == "-" and "none" == build[build.index("--network") + 1]
    assert world.docker.images[world.docker.built] == {
        "tags": {f"tinyforge/app-7:{9:040x}"}, "label": LABEL}
    lines = world.docker.build_input["Dockerfile"].decode().splitlines()
    assert lines[:4] == [f"FROM {BASE}", "COPY --chown=1000:1000 work /work", "WORKDIR /work",
                         "USER 1000:1000"]
    assert len(lines) == 5 and lines[4].startswith("CMD ")
    assert json.loads(lines[4][4:]) == ["sh", "-c", "exec " + start]
    assert world.docker.build_input["work/Dockerfile"] == b"FROM evil\n"
    assert b"#1 building" in world.server.log


def test_an_image_that_is_not_on_the_list_never_reaches_docker(world):
    task = a_task("build", config=CONFIG | {"image": "evil/one"})
    reason = 'the image "evil/one" isn\'t allowed on this deployer'
    assert world.do(task) == (f"failure: {reason}", False)
    assert world.result() == ("failure", reason, None) and world.docker.calls == []


def test_a_missing_base_image_is_not_downloaded(world):
    del world.docker.images[BASE]
    world.do(a_task("build"))
    assert world.result()[1] == f'the image "{BASE}" isn\'t on this computer'
    assert not [call for call in world.docker.calls if call[1] == "build"]


def test_a_build_that_fails(world):
    world.docker.how["build"] = "bad"
    world.do(a_task("build"))
    assert world.result() == ("failure", "the build failed", None)
    assert b"no such folder" in world.server.log


def test_files_that_the_server_cannot_pack(world):
    from runner.client import Rejected, Unreachable

    def fault(kind, number):
        if kind == "files":
            raise Unreachable("gone") if number == 1 else Rejected(422, "too large")

    world.server.fault = fault
    world.do(a_task("build"))
    assert world.result() == ("failure", "too large", None)


# --- deploying ----------------------------------------------------------------------------


def test_the_new_version_takes_over_without_a_moment_in_between(world):
    assert world.do(a_task()) == ("success", True)
    assert world.result() == ("success", None, None)
    world.check()
    served = world.docker.served
    assert None not in served
    change = served.index(image_of(2))
    assert set(served[:change]) == {image_of(1)} and set(served[change:]) == {image_of(2)}
    outside = [n for n, call in enumerate(world.docker.calls) if call[0] == sys.executable]
    assert len(outside) == 3
    stops = [n for n, call in enumerate(world.docker.calls) if call[1:3] == ["stop", "-t"]]
    assert stops and stops[0] > outside[-1]


def test_the_container_has_the_limits_and_settings_of_the_contract(world):
    world.do(a_task())
    app = world.docker.containers[APP.format(2)]
    args = " ".join(app["args"])
    for part in ("--cap-drop ALL", "--security-opt no-new-privileges", "--user 1000:1000",
                 "--memory 512m", "--memory-swap 512m", "--cpus 1", "--pids-limit 256",
                 "--restart unless-stopped", "--log-opt max-size=10m", "--pull never", "--init"):
        assert part in args, part
    assert app["networks"] == ["tinyforge-net-7-dev"] and "--publish" not in args
    assert args.endswith("-- " + image_of(2))  # by its hash, never by a tag
    assert app["env"] == {
        "HOME": "/tmp", "PYTHONUNBUFFERED": "1", "GREETING": "Hello  = you ", "PORT": "8000",
        "TINYFORGE_ENV": "dev", "TINYFORGE_COMMIT": f"{2:040x}"}
    gateway = world.docker.containers[GATEWAY]
    assert "--publish 127.0.0.2:8001:8000" in " ".join(gateway["args"])
    assert gateway["networks"] == ["bridge", "tinyforge-net-7-dev"]


def test_settings_cannot_replace_ours(world):
    task = a_task(config=CONFIG | {"settings": {"dev": {"HOME": "/work"}, "prod": {"X": "1"}}})
    world.do(task)
    env = world.docker.containers[APP.format(2)]["env"]
    assert env["HOME"] == "/work" and "X" not in env and env["PORT"] == "8000"


@pytest.mark.parametrize("how, reason", [
    ("bad", "no good answer from /health within 30 seconds"),
    ("crash", "the app stopped right away"),
    ("outside", FAILED_AFTER)])
def test_a_broken_version_never_stays(world, how, reason, monkeypatch):
    world.docker.how[image_of(2)] = how
    assert world.do(a_task()) == (f"failure: {reason}", False)
    assert world.result() == ("failure", reason, None)
    world.check()  # at once, also without putting right
    assert None not in world.docker.served
    assert b"last words" in world.server.log and reason.encode() in world.server.log
    if how != "outside":
        assert set(world.docker.served) == {image_of(1)}


def test_a_first_version_that_fails_leaves_nothing_behind(empty):
    empty.docker.how[image_of(2)] = "outside"
    empty.do(a_task())
    assert empty.result()[1] == "it failed after the switch, and there is no old version"
    assert empty.docker.serving() is None
    assert empty.right() == []
    empty.check()


@pytest.mark.parametrize("error, reason", [
    ("Bind for 127.0.0.2:8001 failed: port is already allocated", "the port 8001 is taken"),
    ("listen tcp4 127.0.0.2:8001: bind: Only one usage of each socket address",
     "the port 8001 is taken"),
    ("ports are not available: exposing port TCP 127.0.0.2:8001", "the port 8001 is taken"),
    ("bind: can't assign requested address", "sudo ifconfig lo0 alias 127.0.0.2"),
    ("something else", "Docker refused: something else")])
def test_a_port_that_cannot_be_used(empty, error, reason):
    empty.docker.start_error = "Error response from daemon: " + error
    empty.do(a_task())
    assert reason in empty.result()[1]


def test_an_image_that_has_vanished(world):
    del world.docker.images[image_of(2)]
    world.do(a_task())
    assert world.result()[1] == "the image of this release isn't on this computer any more"
    world.check()


def test_a_second_try_replaces_what_the_first_one_left(world):
    world.docker.containers[APP.format(2)] = {
        **world.docker.containers[APP.format(1)], "state": "exited"}
    assert world.do(a_task()) == ("success", True)
    world.check()


def test_a_container_of_somebody_else_with_our_name_is_not_removed(world):
    theirs = {**world.docker.containers[APP.format(1)], "labels": {}}
    world.docker.containers[APP.format(2)] = theirs
    world.do(a_task())
    assert world.result()[0] == "failure"
    assert world.docker.containers[APP.format(2)] is theirs


def test_an_old_version_that_cannot_be_asked_for_is_not_forgotten(world):
    world.docker.how[image_of(2)] = "outside"
    world.docker.fault = lambda number, argv: "fail" if argv[-1].startswith("if ") else None
    world.do(a_task())
    assert world.result()[0] == "failure"
    world.docker.fault = lambda number, argv: None
    world.check()


def test_a_success_stays_one_when_the_old_version_cannot_be_removed(world, monkeypatch):
    def fault(kind, number):
        if kind == "finish":  # the time is over just now
            monkeypatch.setattr(mod("work"), "monotonic", lambda: 1e12)

    world.server.fault = fault
    assert world.do(a_task()) == ("success", True)
    world.check()
    world.docker.fault = lambda number, argv: "fail" if argv[1] == "stop" else None
    text, clean = world.do(a_task(number=1))
    assert not clean and len(world.server.results) == 2


# --- a key that no longer counts, and a server that is away -----------------------------------


def test_stop_right_before_the_switch(world):
    from runner.client import Stop

    def fault(kind, number):
        if kind == "alive":
            raise Stop

    world.server.fault = fault
    assert world.do(a_task())[1] is False
    assert world.server.results == [] and set(world.docker.served) == {image_of(1)}
    world.check()


def test_stop_at_the_end_brings_the_old_one_back(world):
    from runner.client import Stop

    def fault(kind, number):
        if kind == "finish":
            raise Stop

    world.server.fault = fault
    assert world.do(a_task())[1] is False
    assert image_of(2) in world.docker.served
    world.check()


@pytest.mark.parametrize("stage", ["build", "dev"])
def test_the_result_is_sent_until_the_server_has_it(world, stage):
    from runner.client import Unreachable

    def fault(kind, number):
        if number <= 3:
            raise Unreachable("away")

    world.server.fault = fault
    assert world.do(a_task(stage)) == ("success", True)
    assert world.result()[0] == "success"


def test_signs_of_life_while_a_command_runs(world, monkeypatch):
    from runner.client import Stop

    monkeypatch.setattr(mod("work"), "BEAT_EVERY", 0.02)
    real, seen = world.docker.run, []

    def run(argv, stdin=None, timeout=60, write=None, stopped=None):
        if argv[1] != "build":
            return real(argv, stdin, timeout, write, stopped)
        write(b"hello\n")
        end = time.monotonic() + 10
        while not stopped() and time.monotonic() < end:
            time.sleep(0.01)
        seen.append(stopped())
        return SimpleNamespace(code=1, out=b"", err=b"")

    def fault(kind, number):
        if kind == "alive" and number == 4:
            assert b"hello" in world.server.log
            raise Stop

    monkeypatch.setattr(mod("docker"), "run", run)
    world.server.fault = fault
    assert world.do(a_task("build"))[1] is False
    assert seen == [True] and world.server.results == []


@pytest.mark.parametrize("stage, limit, reason", [
    ("build", "BUILD_LIMIT", "the build took more than 10 minutes"),
    ("dev", "DEPLOY_LIMIT", "the deployment took more than 5 minutes")])
def test_the_time_limits(world, monkeypatch, stage, limit, reason):
    assert getattr(mod("work"), limit) == {"build": 600, "dev": 300}[stage]
    monkeypatch.setattr(mod("work"), limit, -1)
    world.do(a_task(stage))
    assert world.result() == ("failure", reason, None)
    world.check()


def test_the_old_version_comes_back_also_when_the_time_is_over(world, monkeypatch):
    def fault(number, argv):
        if argv[0] == sys.executable:  # after the switch
            monkeypatch.setattr(mod("work"), "monotonic", lambda: 1e12)

    world.docker.fault = fault
    world.do(a_task())
    assert world.result()[1] == FAILED_AFTER
    world.check()


def test_a_long_reason_is_cut(world):
    world.docker.how[image_of(2)] = "bad"
    world.do(a_task(config=CONFIG | {"smoke": "/" + "x" * 199}))
    assert world.result()[1].startswith("no good answer from /xxx")


def test_a_build_that_hangs_is_ended_by_its_limit(world):
    world.docker.fault = lambda number, argv: "hang" if argv[1] == "build" else None
    world.do(a_task("build"))
    assert world.result()[1] == "the build took more than 10 minutes"


def test_the_log_keeps_its_end():
    log = mod("work").Log()
    for number in range(20000):
        log.write(b"line %d\n" % number)
    data = log.data()
    assert len(data) <= 64 * 1024 and data.endswith(b"line 19999\n")
    assert b"left out" in data[:100]


# --- every point in turn ------------------------------------------------------------------------


@pytest.mark.parametrize("old", [True, False])
@pytest.mark.parametrize("how", ["fail", "hang", "hang after", "die", "die after"])
def test_whatever_command_breaks_docker_ends_as_the_records_say(monkeypatch, how, old):
    """The heart of it: after a failure or a crash anywhere, putting right is enough."""
    clean = World(monkeypatch, old)
    clean.do(a_task())
    count = len(clean.docker.calls)
    assert count > 10
    for broken in range(1, count + 1):
        world = World(monkeypatch, old)
        world.docker.fault = lambda number, argv: how if number == broken else None
        try:
            world.do(a_task())
        except Died:
            assert how.startswith("die")
        where = f"{how} at {broken}: {world.docker.calls[broken - 1][:4]}"
        if old:
            assert None not in world.docker.served, where
        state = [result[0] for result in world.server.results]
        assert len(state) <= 1, where
        world.docker.dead, world.docker.fault = False, lambda number, argv: None
        assert world.right() == [], where
        try:
            world.check()
        except AssertionError as error:
            raise AssertionError(where) from error
        if state != ["success"]:  # the same deployment is handed out again
            assert world.do(a_task()) == ("success", True), where
            world.check()


# --- putting right --------------------------------------------------------------------------------


def test_what_is_right_is_left_alone(world):
    before = dict(world.docker.containers)
    assert world.right() == []
    assert world.docker.containers == before
    world.check()


@pytest.mark.parametrize("wrong", ["no app", "app stopped", "no gateway", "gateway stopped",
                                   "points elsewhere", "old gateway", "nothing at all"])
def test_what_is_wrong_is_put_right(world, wrong):
    docker, app = world.docker, APP.format(1)
    if wrong in ("no app", "nothing at all"):
        del docker.containers[app]
    if wrong in ("no gateway", "nothing at all"):
        del docker.containers[GATEWAY]
    if wrong == "nothing at all":
        docker.networks.clear()
    if wrong.endswith("stopped"):
        docker.containers[app if wrong == "app stopped" else GATEWAY]["state"] = "exited"
    if wrong == "points elsewhere":
        docker.containers[GATEWAY]["target"] = "tinyforge-app-7-dev-55 8000"
    if wrong == "old gateway":
        docker.containers[GATEWAY]["labels"]["tinyforge.gateway"] = "an older script"
    assert world.right() == []
    world.check()
    assert docker.containers[GATEWAY]["labels"]["tinyforge.gateway"] != "an older script"


def test_leftovers_go_and_strangers_stay(world):
    docker = world.docker
    app = docker.containers[APP.format(1)]
    docker.containers |= {
        APP.format(8): dict(app), "tinyforge-gateway-9-qa": dict(app),
        "their-db": {**app, "labels": {}, "image": image_of(50)},
        "other": {**app, "labels": {"tinyforge.deployer": NAME + "-2"}, "image": image_of(50)}}
    docker.networks |= {"tinyforge-net-9-qa": LABEL, "theirs": None}
    docker.add_image(3)
    docker.add_image(4, tags=[])
    docker.add_image(5, tags=["mine/kept:1"])  # somebody gave it a name of their own
    docker.add_image(6, label=None, tags=[])
    docker.add_image(7, label=LABEL + "-2")
    docker.add_image(50, label=None)
    assert world.right() == []
    assert set(docker.containers) == {APP.format(1), GATEWAY, "their-db", "other"}
    assert set(docker.networks) == {"tinyforge-net-7-dev", "theirs"}
    assert set(docker.images) == {BASE, *map(image_of, (1, 2, 5, 6, 7, 50))}


def test_one_environment_that_cannot_be_put_right_stops_no_other(world):
    world.docker.add_image(3)
    world.server.keep.add(image_of(3))
    assert world.do(a_task("qa", 3, port=8002)) == ("success", True)
    world.docker.containers.pop(APP.format(1))
    world.docker.containers.pop("tinyforge-app-7-qa-3")
    del world.docker.images[image_of(1)]
    [problem] = world.right()
    assert "dev" in problem and "isn't on this computer any more" in problem
    assert world.docker.serving(8002) == image_of(3)


# --- the program ----------------------------------------------------------------------------------


class Enough(Exception):
    pass


def serve(world, monkeypatch, rounds, clock=None):
    program, left = mod("__main__"), [rounds]
    now = [1000.0]

    def sleep(seconds):
        left[0] -= 1
        now[0] += clock or seconds
        if left[0] < 0:
            raise Enough

    monkeypatch.setattr(program, "time", SimpleNamespace(sleep=sleep, monotonic=lambda: now[0]))
    with pytest.raises(Enough):
        program.serve(world.server, NAME, [BASE], BASE)


def test_it_puts_right_first_and_again_after_a_failure(world, monkeypatch):
    world.docker.how[image_of(2)] = "bad"
    world.server.tasks = [a_task(), a_task("build", 3)]
    serve(world, monkeypatch, 3)
    asked = [kind for kind in world.server.asked if kind in ("take", "state")]
    assert asked[:4] == ["state", "take", "state", "take"]
    assert [result[0] for result in world.server.results] == ["failure", "success"]


def test_it_puts_right_after_a_quiet_minute(world, monkeypatch):
    serve(world, monkeypatch, 5, clock=20)
    assert world.server.asked == (["state"] + ["take"] * 3 + ["state"] + ["take"] * 3)[
        :len(world.server.asked)]
    assert world.server.asked.count("state") == 2


def test_without_docker_or_server_it_waits_and_says_so_once(world, monkeypatch, capsys):
    from runner.client import Unreachable

    world.docker.fault = lambda number, argv: "fail"
    serve(world, monkeypatch, 4)
    assert world.server.asked == []
    assert capsys.readouterr().out.count("Docker") == 1
    world.docker.fault = lambda number, argv: None

    def away(kind, number):
        raise Unreachable("away")

    world.server.fault = away
    serve(world, monkeypatch, 4)
    assert "take" not in world.server.asked  # never before it has put things right
    assert capsys.readouterr().out.count("away") == 1


def test_a_second_outage_is_said_again_and_docker_is_looked_at_again(world, monkeypatch, capsys):
    from runner.client import Unreachable

    def fault(number, argv):
        versions = sum(call[1] == "version" for call in world.docker.calls)
        return "fail" if argv[1] == "version" and versions in (2, 3, 5) else None

    world.docker.fault = fault
    serve(world, monkeypatch, 6)
    assert capsys.readouterr().out.count("waiting for Docker") == 2
    assert world.server.asked.count("state") == 3

    def away(kind, number):
        if kind == "take" and number % 2:
            raise Unreachable("away")

    world.docker.fault, world.server.fault = lambda number, argv: None, away
    serve(world, monkeypatch, 5)
    assert capsys.readouterr().out.count("away") >= 2


def test_a_surprise_ends_one_task_and_not_the_program(world, monkeypatch, capsys):
    world.server.tasks = [{"id": 5, "name": "x"}, a_task()]
    serve(world, monkeypatch, 4)
    assert world.server.results == [("success", None, None)]
    assert "KeyError" in capsys.readouterr().out


def start(monkeypatch, home, settings, *args):
    program = mod("__main__")
    monkeypatch.setattr(program.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(program.tempfile, "gettempdir", lambda: str(home))
    if settings is not None:
        (home / "tinyforge-deployer.json").write_bytes(json.dumps(settings).encode())
    started = []

    def pretend(client, *rest):
        started.append((client.url, *rest))
        started.append(program.main([]))  # a second one meanwhile

    monkeypatch.setattr(program, "serve", pretend)
    return program.main(list(args)), started


def test_the_program_reads_its_settings_and_runs_only_once(tmp_path, monkeypatch, capsys):
    settings = {"url": "http://127.0.0.1:8010", "name": NAME, "token": "zqsecret"}
    code, started = start(monkeypatch, tmp_path, settings, "--image", "my/base")
    assert code == 0
    assert started == [("http://127.0.0.1:8010", NAME, ["my/base"], BASE), 1]
    said = "".join(capsys.readouterr())
    assert "another deployer" in said and "zqsecret" not in said


def test_without_settings_it_says_how_to_make_them(tmp_path, monkeypatch, capsys):
    assert start(monkeypatch, tmp_path, None) == (1, [])
    assert "add-deployer" in capsys.readouterr().err


# --- running a command ---------------------------------------------------------------------------

CHILD = "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', " \
        "'import time; time.sleep(20)']); print('up', flush=True); time.sleep(20)"


def test_a_command_gives_code_and_output():
    run = mod("docker").run
    done = run([sys.executable, "-c", "import sys; print('a'); print('b', file=sys.stderr); "
                "sys.exit(3)"])
    assert (done.code, done.out.split(), done.err.split()) == (3, [b"a"], [b"b"])
    seen = []
    done = run([sys.executable, "-c", "import sys; print(sys.stdin.read()); sys.exit(2)"],
               write=seen.append)
    assert done.code == 2 and b"".join(seen).strip() == b""


@pytest.mark.parametrize("streamed", [True, False])
def test_a_hanging_command_is_ended_with_its_children(streamed):
    before = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        mod("docker").run([sys.executable, "-c", CHILD], timeout=2,
                          write=(lambda data: None) if streamed else None)
    assert time.monotonic() - before < 10  # the child holds the pipe open for 20 s


def test_a_stop_ends_a_running_build():
    stopped = threading.Event()
    before = time.monotonic()
    mod("docker").run([sys.executable, "-c", CHILD], write=lambda data: stopped.set(),
                      stopped=stopped.is_set)
    assert time.monotonic() - before < 10
