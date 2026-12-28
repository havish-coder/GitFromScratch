"""The runner against a pretend server and a pretend box (M7 contract, sections 6 and 8).

No database and no Docker. `runner` is imported inside the tests, so each fails on its own.
"""

import errno
import importlib
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import ModuleType
from urllib.parse import parse_qs, urlsplit

import pytest

TOKEN = "runner-token-5f0c9d2e7a1b"
KEY = "job-key-93be1a6c4d80"
MIB = 1024 * 1024


def mod(name):
    return importlib.import_module(f"runner.{name}")


def a_job(*steps, image="python:3.13-slim", number=7):
    return {"id": number, "key": KEY, "repo": "ada/shop", "commit": "0123456789" * 4,
            "image": image, "steps": list(steps) or ["true"]}


# --- the pretend server ----------------------------------------------------------------------

class Pretend:
    """Section 6 in memory. `fault(kind, nth)` may answer "stop", "drop", "lose", "late" or
    ("reject", reason): a 422.

    drop: nothing is stored and no reply. lose: stored, and no reply. late: no reply in time.
    """

    def __init__(self):
        self.log = bytearray()
        self.results = []          # accepted (state, reason)
        self.seen = []             # (kind, headers, query, body), in order of arrival
        self.broken = []           # things a real server would refuse
        self.jobs = []             # handed out by take
        self.tar = b"\0" * 10240   # an empty tar
        self.down = False
        self.fault = lambda kind, nth: None
        self.release = threading.Event()
        self.lock = threading.Lock()
        pretend = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                pretend.serve(self)

            do_POST = do_GET

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.handle_error = lambda *args: None
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()

    def count(self, kind):
        return sum(1 for seen in self.seen if seen[0] == kind)

    def serve(self, h):
        url = urlsplit(h.path)
        kind = url.path.rsplit("/", 1)[-1]
        body = h.rfile.read(int(h.headers.get("Content-Length") or 0))
        query = parse_qs(url.query)
        with self.lock:
            self.seen.append((kind, dict(h.headers), query, body))
            nth = self.count(kind)
        fault = "drop" if self.down else self.fault(kind, nth)
        if fault == "drop":
            h.close_connection = True
            return
        if fault == "late":
            self.release.wait(10)
            h.close_connection = True
            return
        if fault == "stop":
            return self.reply(h, 409, b'{"error":"stop"}', "application/json")
        if isinstance(fault, tuple):
            answer = json.dumps({"error": fault[1]}).encode()
            return self.reply(h, 422, answer, "application/json")
        if h.headers.get("Authorization") != f"Bearer {TOKEN}":
            self.broken.append(f"{kind}: wrong token")
            return self.reply(h, 401)
        if kind != "take" and h.headers.get("Job-Key") != KEY:
            self.broken.append(f"{kind}: wrong Job-Key")
            return self.reply(h, 409)
        with self.lock:
            status, answer, content = self.answer(kind, query, body)
        if fault == "lose":
            h.close_connection = True
            return
        self.reply(h, status, answer, content)

    def answer(self, kind, query, body):
        if kind == "take":
            if not self.jobs:
                return 204, b"", None
            return 200, json.dumps(self.jobs.pop(0)).encode(), "application/json"
        if kind == "files":
            return 200, self.tar, "application/x-tar"
        if kind == "log":
            start = int(query["start"][0])
            if len(body) > 64 * 1024:
                self.broken.append(f"a piece of {len(body)} bytes")
                return 413, b"", None
            if start > len(self.log):
                self.broken.append(f"a piece starts at {start}, the log has {len(self.log)}")
                return 422, b"", None
            if start == len(self.log):
                if len(self.log) + len(body) > 4 * MIB:
                    self.broken.append("more than 4 MiB of log")
                    return 413, b"", None
                self.log += body
            return 200, json.dumps({"size": len(self.log)}).encode(), "application/json"
        sent = json.loads(body)
        result = (sent["state"], sent.get("reason"))
        if not self.results:
            self.results.append(result)
        elif self.results[0][0] != result[0]:
            return 409, b"", None
        return 204, b"", None

    def reply(self, h, status, answer=b"", content=None):
        h.send_response(status)
        if content:
            h.send_header("Content-Type", content)
        if status != 204:
            h.send_header("Content-Length", str(len(answer)))
        h.end_headers()
        h.wfile.write(answer)


@pytest.fixture
def server():
    pretend = Pretend()
    yield pretend
    pretend.close()


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")


# --- the pretend box -------------------------------------------------------------------------

class PretendBox:
    """`script` maps a step to an exit code, to bytes to print, or to a function(write, box)."""

    def __init__(self, script=None):
        self.script = script or {}
        self.opened = 0
        self.ran = []
        self.closed = threading.Event()

    def open(self, *args, **kwargs):
        self.opened += 1
        return self

    def run(self, command, write):
        self.ran.append(command)
        what = self.script.get(command, 0)
        if callable(what):
            return what(write, self)
        if isinstance(what, bytes):
            write(what)
            return 0
        return what

    def why(self, *args):
        return None

    def close(self):
        self.closed.set()


@pytest.fixture
def work(monkeypatch):
    """runner.work with its numbers made small. They must be read when they are used."""
    module = mod("work")
    for name, seconds in [("SEND_EVERY", 0.05), ("BEAT_EVERY", 0.15), ("RETRY_EVERY", 0.05),
                          ("GIVE_UP_AFTER", 10), ("LIMIT", 10), ("MAX_TICK", 1)]:
        monkeypatch.setattr(module, name, seconds)
    return module


def do(work, server, box, job=None, timeout=15):
    """work.do in a thread, so that a runner that never returns fails instead of hanging."""
    client = mod("client").Client(server.url, TOKEN)
    errors = []

    def target():
        try:
            work.do(client, job or a_job(*box.script), box.open)
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout)
    hung = thread.is_alive()
    if hung:
        server.down = False
        box.close()
    assert not hung, "work.do did not return"
    if errors:
        raise errors[0]


def in_order(data, *parts):
    at = 0
    for part in parts:
        found = data.find(part, at)
        assert found >= 0, f"{part!r} is missing or out of order in {bytes(data[:500])!r}"
        at = found + len(part)


# --- imports ---------------------------------------------------------------------------------

def test_runner_uses_only_the_standard_library_and_not_forge_or_tgit():
    code = (
        "import sys\n"
        "before = set(sys.modules)\n"
        "import runner.client, runner.box, runner.work\n"
        "new = {m.split('.')[0] for m in set(sys.modules) - before}\n"
        "print(sorted(new - set(sys.stdlib_module_names) - {'runner'}))\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            timeout=30)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"


def test_the_numbers_are_the_contracts():
    work, box, client = mod("work"), mod("box"), mod("client")
    assert (work.SEND_EVERY, work.BEAT_EVERY, work.RETRY_EVERY) == (2, 10, 5)
    assert (work.GIVE_UP_AFTER, work.LIMIT, work.MAX_TICK) == (3600, 600, 5)
    assert work.MAX_LOG == 4 * MIB
    assert (box.MEMORY, box.PIDS) == ("1g", 256)
    assert client.TIMEOUT > 0


# --- the client ------------------------------------------------------------------------------

def test_take_gives_the_job_and_none_when_there_is_nothing(server):
    client = mod("client").Client(server.url, TOKEN)
    server.jobs.append(a_job("echo hi"))
    assert client.take() == a_job("echo hi")
    assert client.take() is None
    assert server.broken == []


def test_files_writes_the_tar_to_an_open_file(server, tmp_path):
    client = mod("client").Client(server.url, TOKEN)
    server.tar = bytes(range(256)) * 1000
    with open(tmp_path / "files.tar", "w+b") as to:
        client.files(a_job(), to)
    assert (tmp_path / "files.tar").read_bytes() == server.tar
    assert server.broken == []


def test_log_and_finish_send_the_key_and_the_bytes(server):
    client = mod("client").Client(server.url, TOKEN)
    client.log(a_job(), 0, b"\x00\xffbinary\r\n")
    client.log(a_job(), 0, b"\x00\xffbinary\r\n")  # twice is safe
    client.finish(a_job(), "failure", "step 1 ended with 2")
    client.finish(a_job(), "failure", "step 1 ended with 2")
    assert bytes(server.log) == b"\x00\xffbinary\r\n"
    assert server.results == [("failure", "step 1 ended with 2")]
    assert server.broken == []


@pytest.mark.parametrize("call", ["files", "log", "finish"])
def test_409_raises_stop(server, tmp_path, call):
    module = mod("client")
    client = module.Client(server.url, TOKEN)
    server.fault = lambda kind, nth: "stop"
    with open(tmp_path / "to", "w+b") as to, pytest.raises(module.Stop):
        if call == "files":
            client.files(a_job(), to)
        elif call == "log":
            client.log(a_job(), 0, b"x")
        else:
            client.finish(a_job(), "success", None)


@pytest.mark.parametrize("fault", ["drop", "lose", "late"])
def test_no_answer_raises_unreachable(server, monkeypatch, fault):
    module = mod("client")
    monkeypatch.setattr(module, "TIMEOUT", 0.3)
    client = module.Client(server.url, TOKEN)
    server.fault = lambda kind, nth: fault
    with pytest.raises(module.Unreachable):
        client.log(a_job(), 0, b"x")


def test_a_server_that_is_not_there_raises_unreachable():
    module = mod("client")
    gone = Pretend()
    gone.close()
    with pytest.raises(module.Unreachable):
        module.Client(gone.url, TOKEN).take()


# --- one job ---------------------------------------------------------------------------------

def test_all_steps_good(work, server):
    box = PretendBox({"make one": b"output one\n", "make two": b"output two\n"})
    do(work, server, box)
    assert server.results == [("success", None)]
    assert box.ran == ["make one", "make two"]
    in_order(server.log, b"$ make one", b"output one\n", b"$ make two", b"output two\n")
    assert server.count("files") == 1
    assert box.closed.is_set()
    assert server.broken == []


def test_a_failed_step_ends_the_job(work, server):
    box = PretendBox({"first": 0, "second": 1, "third": 0})
    do(work, server, box)
    assert box.ran == ["first", "second"]
    assert server.results == [("failure", "step 2 ended with 1")]
    assert b"$ third" not in server.log
    assert box.closed.is_set()


def test_binary_output_arrives_unchanged_in_pieces(work, server):
    output = bytes(range(256)) * 1000  # more than three pieces
    box = PretendBox({"dump": output})
    do(work, server, box)
    assert output in bytes(server.log)
    assert server.results == [("success", None)]
    assert server.broken == []


def numbered(first, last):
    return b"".join(b"line %05d\n" % n for n in range(first, last))


def printing_slowly(write, box):
    for block in range(6):
        write(numbered(block * 100, (block + 1) * 100))
        box.closed.wait(0.1)
    return 0


@pytest.mark.parametrize("fault", ["lose", "drop"])
def test_the_log_is_complete_and_in_order_when_replies_get_lost(work, server, fault):
    server.fault = lambda kind, nth: fault if kind in ("log", "finish") and nth % 2 else None
    box = PretendBox({"count": printing_slowly})
    do(work, server, box)
    assert bytes(server.log).count(b"line ") == 600
    assert numbered(0, 600) in bytes(server.log)
    assert server.results == [("success", None)]
    assert server.broken == []


def test_an_empty_piece_when_there_is_nothing_to_say(work, server):
    def quiet(write, box):
        box.closed.wait(0.8)
        return 0

    do(work, server, PretendBox({"sleep": quiet}))
    empty = [s for s in server.seen if s[0] == "log" and s[3] == b""]
    assert len(empty) >= 2


def test_stop_closes_the_box_at_once_and_nothing_more_is_sent(work, server):
    closed_in_time = []

    def long_step(write, box):
        write(b"working\n")
        closed_in_time.append(box.closed.wait(5))
        write(b"after the end\n")
        return 137

    server.fault = lambda kind, nth: "stop" if kind == "log" else None
    box = PretendBox({"long": long_step, "next": 0})
    do(work, server, box)
    assert closed_in_time in ([], [True])  # the stop may come before the step starts
    assert "next" not in box.ran
    assert box.closed.is_set()
    assert server.count("log") == 1
    assert server.count("finish") == 0


def test_stop_on_the_files_ends_the_job_without_a_step(work, server):
    server.fault = lambda kind, nth: "stop" if kind == "files" else None
    box = PretendBox({"first": 0})
    do(work, server, box)
    assert box.ran == []
    assert server.count("finish") == 0
    assert box.opened == 0 or box.closed.is_set()


def test_the_result_arrives_after_the_server_was_away(work, server):
    def while_away(write, box):
        server.down = True
        write(b"said while away\n")
        threading.Timer(0.6, lambda: setattr(server, "down", False)).start()
        return 0

    box = PretendBox({"go": while_away, "more": b"and more\n"})
    do(work, server, box)
    assert box.ran == ["go", "more"]  # the job goes on
    assert server.results == [("success", None)]
    in_order(server.log, b"$ go", b"said while away\n", b"$ more", b"and more\n")
    assert server.broken == []


def test_the_job_is_given_up_when_the_server_never_answers(work, server, monkeypatch):
    monkeypatch.setattr(work, "GIVE_UP_AFTER", 0.5)

    def away(write, box):
        server.down = True
        return 0

    box = PretendBox({"go": away})
    do(work, server, box, timeout=8)
    assert server.results == []
    assert box.closed.is_set()


def test_4_mib_of_log_then_a_note_and_the_job_goes_on(work, server):
    def flood(write, box):
        for _ in range(80):  # 5 MiB
            write(b"x" * 65536)
        return 0

    box = PretendBox({"flood": flood, "after": b"AFTER-THE-FLOOD\n"})
    do(work, server, box, timeout=40)
    log = bytes(server.log)
    assert 4 * MIB - 1024 <= len(log) <= 4 * MIB
    assert not log.endswith(b"x" * 20), "there is no note at the end"
    assert b"AFTER-THE-FLOOD" not in log
    assert box.ran == ["flood", "after"]
    assert server.results == [("success", None)]
    assert server.broken == []


def test_the_time_limit_ends_the_job(work, server, monkeypatch):
    monkeypatch.setattr(work, "LIMIT", 0.4)
    closed_in_time = []

    def forever(write, box):
        closed_in_time.append(box.closed.wait(5))
        return 137

    box = PretendBox({"forever": forever, "next": 0})
    do(work, server, box)
    assert closed_in_time == [True]
    assert box.ran == ["forever"]
    assert server.results == [("failure", "took more than 10 minutes")]


def test_a_gap_does_not_count_as_running_time(work, server, monkeypatch):
    jumped = [0.0]
    monkeypatch.setattr(work, "monotonic", lambda: time.monotonic() + jumped[0])
    monkeypatch.setattr(work, "LIMIT", 5)
    monkeypatch.setattr(work, "MAX_TICK", 0.1)
    monkeypatch.setattr(work, "GIVE_UP_AFTER", 10**6)  # the jump is not about the server

    def the_computer_sleeps(write, box):
        box.closed.wait(0.2)
        jumped[0] = 1000.0
        box.closed.wait(0.4)
        return 0

    do(work, server, PretendBox({"nap": the_computer_sleeps}))
    assert server.results == [("success", None)]


@pytest.mark.parametrize("where", ["run", "open"])
def test_the_box_is_closed_when_something_raises(work, server, where):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    box = PretendBox({"go": boom})
    if where == "open":
        box.open = boom
    try:
        do(work, server, box)
    except RuntimeError as error:
        assert str(error) == "boom"  # raising it or reporting it: the contract doesn't say
    assert where == "open" or box.closed.is_set()
    assert ("success", None) not in server.results


def test_token_and_key_are_never_printed(work, server, capfd, caplog):
    caplog.set_level(1)
    server.fault = lambda kind, nth: "drop" if nth == 1 else None
    do(work, server, PretendBox({"ok": b"fine\n", "bad": 1}))
    server.fault = lambda kind, nth: "stop"
    do(work, server, PretendBox({"ok": 0}))
    printed = "".join(capfd.readouterr()) + caplog.text
    assert TOKEN not in printed
    assert KEY not in printed


# --- the settings ----------------------------------------------------------------------------

def home_env(home):
    """On Windows the home folder is USERPROFILE, so both are set: never the user's own file."""
    env = dict(os.environ)
    env.update(HOME=str(home), USERPROFILE=str(home), PYTHONUNBUFFERED="1",
               NO_PROXY="127.0.0.1,localhost")
    real = os.path.join(os.path.expanduser("~"), ".docker")
    env.setdefault("DOCKER_CONFIG", real)  # the docker command still finds its settings
    return env


def start_runner(home, *args):
    path = home / f"out-{uuid.uuid4().hex}.txt"
    out = open(path, "wb")
    process = subprocess.Popen([sys.executable, "-m", "runner", *args], env=home_env(home),
                               cwd=home, stdout=out, stderr=subprocess.STDOUT,
                               stdin=subprocess.DEVNULL)
    # Read through another handle: seeking the child's own would move where it writes.
    process.printed = lambda: path.read_bytes().decode(errors="replace")
    process.out = out
    return process


def stop_runner(process):
    process.kill()
    process.wait(10)
    text = process.printed()
    process.out.close()
    return text


BROKEN = {
    "missing": None,
    "not_json": b"{ not json " + TOKEN.encode(),
    "empty_file": b"",
    "not_an_object": b"[1, 2]",
    "a_key_is_missing": json.dumps({"token": TOKEN, "name": "pc"}).encode(),
}


@pytest.mark.parametrize("case", BROKEN)
def test_missing_or_broken_settings_give_a_clear_sentence(tmp_path, case):
    if BROKEN[case] is not None:
        (tmp_path / "tinyforge-runner.json").write_bytes(BROKEN[case])
    process = start_runner(tmp_path)
    try:
        code = process.wait(20)
    finally:
        text = stop_runner(process)
    assert code != 0
    assert "No module named" not in text, text
    assert "Traceback" not in text, text
    assert "tinyforge-runner.json" in text
    assert TOKEN not in text


# --- what the server says reaches the job ----------------------------------------------------

def test_the_reason_of_a_422_on_the_files_is_the_reason_of_the_job(work, server):
    said = "the files of this commit can't be read"
    server.fault = lambda kind, nth: ("reject", said) if kind == "files" else None
    box = PretendBox({"first": 0})
    do(work, server, box)
    assert server.results == [("failure", said)]
    assert box.ran == []


# --- a container that is gone, and a step that can't be started ------------------------------

def test_a_container_that_is_gone_reports_nothing(work, server):
    def removed(write, box):
        write(b"working\n")
        raise mod("box").Gone()

    box = PretendBox({"go": removed, "next": 0})
    do(work, server, box)
    assert server.count("finish") == 0
    assert box.ran == ["go"]
    assert box.closed.is_set()


def test_a_step_too_long_for_the_command_line_says_so(work, server, monkeypatch):
    """The real Box.run, with a `docker exec` that the system refuses to start."""
    module = mod("box")
    real_popen = subprocess.Popen

    def popen(command, **kwargs):
        if len(command[-1]) > 1000:
            if os.name == "nt":  # what CreateProcess says: WinError 206
                raise OSError(0, "The filename or extension is too long", None, 206)
            raise OSError(errno.E2BIG, "Argument list too long")
        return real_popen([sys.executable, "-c", "pass"], **kwargs)

    fake = ModuleType("subprocess")  # all of the real one, only Popen swapped
    fake.__dict__.update(vars(subprocess))
    fake.Popen = popen
    monkeypatch.setattr(module, "subprocess", fake)
    monkeypatch.setattr(module, "_docker", lambda *args, **kwargs: None)  # close()
    box = module.Box.__new__(module.Box)
    box.name, box._exec = "tinyforge-pretend", None
    pretend = PretendBox()
    pretend.open = lambda *args: box
    do(work, server, pretend, job=a_job("true", '"' * (16 * 1024)))
    assert server.results == [("failure", "step 2 is too long for this computer")]


# --- no proxy --------------------------------------------------------------------------------

def test_the_client_uses_no_proxy(server, monkeypatch):
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")  # nothing listens there
    # urlopen builds its opener once and keeps it: an earlier test must not decide this one.
    monkeypatch.setattr(urllib.request, "_opener", None)
    server.jobs.append(a_job("true"))
    assert mod("client").Client(server.url, TOKEN).take() == a_job("true")
