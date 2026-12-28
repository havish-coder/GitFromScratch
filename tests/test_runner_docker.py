"""box.Box and the whole runner with real containers (M7 contract, section 8).

One container at a time. Every container made here has a label of its own and is removed at the
end. Nothing else on this computer is touched. Docker is called from Python, never from a shell.
"""

import importlib
import inspect
import io
import json
import os
import subprocess
import tarfile
import threading
import time
import uuid
from types import SimpleNamespace

import pytest

from test_runner import KEY, TOKEN, Pretend, a_job, start_runner, stop_runner

IMAGE = "python:3.13-slim"
BINARY = bytes(range(256)) * 64
FILES = {"hello.py": b"print('hello')\n", "empty": b"", "deep/er/data.bin": BINARY}


def docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, timeout=60)


def ids(name):
    out = docker("ps", "-aq", "--no-trunc", "--filter", f"label=tinyforge.runner={name}")
    assert out.returncode == 0, out.stderr
    return out.stdout.decode().split()


def remove(name):
    found = ids(name)
    if found:
        docker("rm", "-f", *found)


@pytest.fixture(scope="module")
def docker_there():
    try:
        there = docker("image", "inspect", IMAGE).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        there = False
    if not there:
        if os.environ.get("TINYFORGE_NEED_DOCKER") == "1":
            pytest.fail(f"Docker or the image {IMAGE} is missing")
        pytest.skip(f"no Docker or no image {IMAGE}")


@pytest.fixture
def name(docker_there):
    """The runner's name, and so the label, of one test."""
    label = f"pytest-{uuid.uuid4().hex}"
    yield label
    remove(label)


@pytest.fixture
def box_module(name, monkeypatch):
    module = importlib.import_module("runner.box")
    monkeypatch.setattr(module, "MEMORY", "128m")
    monkeypatch.setattr(module, "PIDS", 64)
    return module


def make_tar(files):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as tar:
        folders = {"work"}
        for path in files:
            parts = ("work/" + path).split("/")[:-1]
            folders.update("/".join(parts[: n + 1]) for n in range(len(parts)))
        for path in sorted(folders) + sorted(files):
            is_file = path in files
            info = tarfile.TarInfo("work/" + path if is_file else path)
            info.uid = info.gid = 1000
            info.mtime = 1700000000
            info.mode = 0o644 if is_file else 0o755
            if is_file:
                info.size = len(files[path])
                tar.addfile(info, io.BytesIO(files[path]))
            else:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
    return data.getvalue()


@pytest.fixture
def new_box(box_module, name, tmp_path):
    """new_box() makes a Box. The files are given as a tar in an open binary file."""
    opened = []

    def make(files=FILES, image=IMAGE):
        path = tmp_path / "files.tar"
        path.write_bytes(make_tar(files))
        handle = open(path, "rb")
        opened.append(handle)
        return box_module.Box(name, a_job("true", image=image), handle)

    yield make
    for handle in opened:
        handle.close()


def run(box, command, timeout=40):
    """Exit code and output. In a thread, so that a step that never ends fails the test."""
    output = bytearray()
    result = []
    thread = threading.Thread(target=lambda: result.append(box.run(command, output.extend)),
                              daemon=True)
    thread.start()
    thread.join(timeout)
    assert not thread.is_alive(), f"the step did not end: {command}"
    assert result, "run raised"
    return result[0], bytes(output)


def why(box, code):
    """The contract doesn't say whether why() takes the exit code."""
    return box.why(code) if inspect.signature(box.why).parameters else box.why()


def test_the_files_are_there_owned_by_1000_and_writable(new_box):
    box = new_box()
    code, out = run(box, "id -u; id -g; pwd; stat -c '%u:%g %n' . hello.py empty deep/er/data.bin")
    assert code == 0, out
    assert out.decode().splitlines() == [
        "1000", "1000", "/work", "1000:1000 .", "1000:1000 hello.py", "1000:1000 empty",
        "1000:1000 deep/er/data.bin",
    ]
    assert run(box, "cat deep/er/data.bin") == (0, BINARY)
    assert run(box, "cat empty") == (0, b"")
    assert run(box, "python hello.py") == (0, b"hello\n")
    code, out = run(box, "echo more >> hello.py && touch new deep/er/new && echo x > $HOME/x")
    assert code == 0, out


def test_exit_codes_and_the_first_error_ends_a_step(new_box):
    box = new_box()
    assert run(box, "true")[0] == 0
    assert run(box, "exit 3")[0] == 3
    code, out = run(box, "false\necho not-reached")
    assert code == 1 and out == b""
    assert run(box, "cd deep\ncd er\nls")[1] == b"data.bin\n"


def test_stdout_and_stderr_come_in_order(new_box):
    box = new_box()
    assert run(box, "echo one\necho two >&2\necho three") == (0, b"one\ntwo\nthree\n")


def test_no_name_and_no_address_can_be_reached(new_box):
    box = new_box()
    script = (
        "import socket\n"
        "for host in ('example.com', 'host.docker.internal', '1.1.1.1', '192.168.65.254'):\n"
        "    try:\n"
        "        socket.create_connection((host, 80), 3)\n"
        "        print('reached', host)\n"
        "    except OSError:\n"
        "        print('no', host)\n"
    )
    code, out = run(box, f'python -c "{script}"')
    assert code == 0, out
    assert [line.split()[0] for line in out.decode().splitlines()] == ["no"] * 4


def test_the_container_has_the_limits_of_the_contract(new_box, name):
    new_box()
    [container] = ids(name)
    info = json.loads(docker("inspect", container).stdout)[0]
    host, config = info["HostConfig"], info["Config"]
    assert host["NetworkMode"] == "none"
    assert host["CapDrop"] == ["ALL"]
    assert "no-new-privileges" in " ".join(host["SecurityOpt"])
    assert host["Memory"] == host["MemorySwap"] == 128 * 1024 * 1024
    assert host["NanoCpus"] == 2_000_000_000
    assert host["PidsLimit"] == 64
    assert host["Init"] is True
    assert not host["Binds"] and not info["Mounts"] and not host["Privileged"]
    assert config["User"] == "1000:1000"
    assert config["WorkingDir"] == "/work"


def test_no_key_or_token_in_the_container(new_box, name):
    box = new_box()
    code, out = run(box, "env")
    assert code == 0
    env = dict(line.split("=", 1) for line in out.decode().splitlines() if "=" in line)
    assert env["HOME"] == "/tmp"
    assert env["CI"] == "true"
    assert env["PYTHONUNBUFFERED"] == "1"
    assert env["TINYFORGE_COMMIT"] == a_job()["commit"]
    assert not [v for v in env if "TOKEN" in v or "JOB_KEY" in v or v.startswith("TINYFORGE_KEY")]
    everything = out + docker("inspect", *ids(name)).stdout
    assert KEY.encode() not in everything
    assert TOKEN.encode() not in everything


def test_too_much_memory_gives_the_reason(new_box):
    box = new_box()
    code, out = run(box, 'python -c "x = b\'x\' * (400 << 20); print(len(x))"')
    assert code != 0, out
    assert "ran out of memory" in why(box, code)


def test_too_many_processes_are_refused(new_box):
    box = new_box()
    script = (
        "import subprocess\n"
        "for n in range(200):\n"
        "    subprocess.Popen(['sleep', '20'], stdout=subprocess.DEVNULL, "
        "stderr=subprocess.DEVNULL)\n"
        "print('all started')\n"
    )
    code, out = run(box, f'python -c "{script}"')
    assert code != 0
    assert b"all started" not in out
    assert b"Resource temporarily unavailable" in out


def test_close_ends_an_endless_loop_within_seconds(new_box, name):
    box = new_box()
    started = threading.Event()
    seen = bytearray()

    def write(data):
        seen.extend(data)
        if b"started" in seen:
            started.set()

    raised = []

    def endless():
        try:
            box.run("echo started\nwhile true; do :; done", write)
        except Exception as error:  # a closed box may raise, but not Gone: we closed it
            raised.append(type(error).__name__)

    thread = threading.Thread(target=endless, daemon=True)
    thread.start()
    assert started.wait(20), "the output doesn't arrive while the step runs"
    before = time.monotonic()
    box.close()
    thread.join(10)
    assert not thread.is_alive()
    assert time.monotonic() - before < 10
    assert ids(name) == []
    assert "Gone" not in raised


def test_an_image_that_is_not_there_is_not_downloaded(new_box, name):
    missing = f"tinyforge.invalid/absent:{uuid.uuid4().hex}"
    reason = ""
    try:
        box = new_box(image=missing)
        code, _ = run(box, "true")
        assert code != 0
        reason = why(box, code)
    except AssertionError:
        raise
    except Exception as error:  # how Box says it isn't in the contract, only the words
        reason = str(error)
    assert f'the image "{missing}" isn\'t on this runner' in reason
    assert docker("image", "inspect", missing).returncode != 0
    assert ids(name) == []


def test_clean_up_removes_only_its_own_label(box_module, name):
    other = name + "-2"  # begins the same: the label has to match exactly
    try:
        for label in (name, name, other):
            made = docker("create", "--pull", "never", "--label", f"tinyforge.runner={label}",
                          "--network", "none", IMAGE, "true")
            assert made.returncode == 0, made.stderr
        kept = ids(other)
        box_module.clean_up(name)
        assert ids(name) == []
        assert ids(other) == kept and len(kept) == 1
    finally:
        remove(other)


def test_ready_says_docker_is_there(box_module):
    assert box_module.ready()


def test_a_container_removed_by_somebody_else_gives_gone(box_module, new_box, name):
    box = new_box()
    seen, outcome, started = bytearray(), [], threading.Event()

    def write(data):
        seen.extend(data)
        if b"started" in seen:
            started.set()

    def step():
        try:
            outcome.append(box.run("echo started\nsleep 30", write))
        except Exception as error:
            outcome.append(error)

    thread = threading.Thread(target=step, daemon=True)
    thread.start()
    assert started.wait(20)
    remove(name)
    thread.join(20)
    assert not thread.is_alive() and outcome
    assert type(outcome[0]).__name__ == "Gone", f"run gave {outcome[0]!r}"
    assert isinstance(outcome[0], box_module.Gone)


@pytest.mark.skipif(os.name != "nt", reason="the limit of Windows' command line")
def test_a_step_of_16_kib_of_quotes_fails_with_its_reason(box_module, name, monkeypatch):
    work = importlib.import_module("runner.work")
    client = importlib.import_module("runner.client")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(work, "SEND_EVERY", 0.05)
    server = Pretend()
    server.tar = make_tar(FILES)
    result = []
    job = a_job('"' * (16 * 1024), image=IMAGE)

    def one():
        try:
            result.append(work.do(client.Client(server.url, TOKEN), job,
                                  lambda job, files: box_module.Box(name, job, files)))
        except Exception as error:  # shown by the assertion below
            result.append(error)

    try:
        thread = threading.Thread(target=one, daemon=True)
        thread.start()
        thread.join(60)
    finally:
        server.close()
    assert server.results == [("failure", "step 1 is too long for this computer")], result
    assert ids(name) == []


# --- the whole program -----------------------------------------------------------------------

def one_job(tmp_path, name, job, *args, tar=None):
    """Start `python -m runner`, hand it one job, wait until it is done, then kill it."""
    server = Pretend()
    server.jobs.append(job)
    if tar:
        server.tar = tar
    settings = {"url": server.url, "name": name, "token": TOKEN}
    (tmp_path / "tinyforge-runner.json").write_bytes(json.dumps(settings).encode())
    process = start_runner(tmp_path, *args)
    try:
        end = time.monotonic() + 60
        while process.poll() is None and time.monotonic() < end:
            if server.results and "ada/shop" in process.printed() and not ids(name):
                break
            time.sleep(0.2)
    finally:
        printed = stop_runner(process)
        server.close()
    assert server.results, printed
    assert server.broken == []
    assert "ada/shop" in printed
    assert TOKEN not in printed and KEY not in printed
    return server


def docker_time():
    """Docker's own clock: its virtual machine may differ from this computer's."""
    return docker("info", "--format", "{{.SystemTime}}").stdout.decode().strip()


def events_since(since, name):
    """Everything Docker did to containers with this label, also ones that are gone again."""
    out = docker("events", "--since", since, "--until", docker_time(),
                 "--filter", f"label=tinyforge.runner={name}")
    assert out.returncode == 0, out.stderr
    return out.stdout.decode()


def wait_until(condition, seconds=30):
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        time.sleep(0.1)
    return condition()


@pytest.mark.parametrize("homes", ["one home", "two homes"])
def test_two_runners_with_one_name_cannot_run_at_once(tmp_path, name, monkeypatch, homes):
    server = Pretend()
    settings = {"url": server.url, "name": name, "token": TOKEN}
    temp = tmp_path / "temp"  # the computer's temp folder of both, so nothing is left behind
    temp.mkdir()
    for variable in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(variable, str(temp))
    folders = [tmp_path / "a", tmp_path / ("a" if homes == "one home" else "b")]
    for folder in folders:
        folder.mkdir(exist_ok=True)
        (folder / "tinyforge-runner.json").write_bytes(json.dumps(settings).encode())
    first, second = start_runner(folders[0]), None
    try:
        assert wait_until(lambda: server.count("take") or first.poll() is not None)
        assert first.poll() is None, first.printed()
        # Stands for a job of the first one: the second must not clean it away.
        made = docker("create", "--pull", "never", "--label", f"tinyforge.runner={name}",
                      "--network", "none", IMAGE, "true")
        assert made.returncode == 0, made.stderr
        second = start_runner(folders[1])
        assert wait_until(lambda: second.poll() is not None, 15), (
            "the second runner started:\n" + second.printed())
        assert second.poll() != 0
        assert first.poll() is None, "the first one must go on"
        assert len(ids(name)) == 1
        text = second.printed()
        assert text.strip() and "Traceback" not in text, text
        assert TOKEN not in text
    finally:
        if second:
            stop_runner(second)
        printed = stop_runner(first)
        server.close()
    assert TOKEN not in printed


def test_the_program_runs_a_job_and_removes_its_container(tmp_path, name):
    job = a_job("python hello.py", "exit 4", "echo never")
    server = one_job(tmp_path, name, job, tar=make_tar(FILES))
    assert server.results == [("failure", "step 2 ended with 4")]
    assert b"$ python hello.py" in server.log
    assert b"hello\n" in server.log
    assert b"$ echo never" not in server.log
    assert ids(name) == []


def test_an_image_not_on_the_list_never_reaches_docker(tmp_path, name):
    # The image is on this computer, so only the list can refuse it.
    job = a_job("true", image=IMAGE)
    since = docker_time()
    server = one_job(tmp_path, name, job, "--image", "tinyforge/job")
    assert server.results == [
        ("failure", f'the image "{IMAGE}" isn\'t allowed on this runner')
    ]
    assert events_since(since, name) == ""  # not even created and removed again


def test_an_allowed_image_that_is_missing_gives_the_reason(tmp_path, name):
    missing = f"tinyforge.invalid/absent:{uuid.uuid4().hex}"
    server = one_job(tmp_path, name, a_job("true", image=missing), "--image", missing)
    assert server.results == [(
        "failure",
        f'the image "{missing}" isn\'t on this runner: its owner has to pull or build it',
    )]
    assert docker("image", "inspect", missing).returncode != 0
    assert ids(name) == []


def test_the_runner_removes_its_old_container_at_the_start(tmp_path, name):
    made = docker("create", "--pull", "never", "--label", f"tinyforge.runner={name}",
                  "--network", "none", IMAGE, "true")
    assert made.returncode == 0, made.stderr
    server = Pretend()
    settings = {"url": server.url, "name": name, "token": TOKEN}
    (tmp_path / "tinyforge-runner.json").write_bytes(json.dumps(settings).encode())
    process = start_runner(tmp_path)
    try:
        assert wait_until(lambda: server.count("take") or process.poll() is not None)
        assert server.count("take"), process.printed()
        assert ids(name) == []  # before the first job is asked for
    finally:
        stop_runner(process)
        server.close()


def test_ctrl_c_sends_no_result_and_removes_the_container(box_module, name, monkeypatch):
    """`serve` in this process: the sleep of its loop raises what Ctrl-C would."""
    work = importlib.import_module("runner.work")
    program = importlib.import_module("runner.__main__")
    client = importlib.import_module("runner.client")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(work, "SEND_EVERY", 0.05)
    monkeypatch.setattr(work, "QUIT", threading.Event())  # it is set only once in a process
    server = Pretend()
    server.tar = make_tar(FILES)
    server.jobs.append(a_job("echo started\nsleep 5", image=IMAGE))
    end = time.monotonic() + 40

    def sleep(seconds):
        time.sleep(0.05)
        if b"\nstarted\n" in server.log:  # printed by the step, not the line "$ echo"
            raise KeyboardInterrupt
        assert time.monotonic() < end, "the step never started"

    monkeypatch.setattr(program, "time", SimpleNamespace(sleep=sleep))
    try:
        with pytest.raises(KeyboardInterrupt):
            program.serve(client.Client(server.url, TOKEN), name, [IMAGE], 1)
        assert server.results == []
        assert ids(name) == []
    finally:
        server.close()
