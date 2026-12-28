"""M5 `python -m forge`: setup, a missing password, and one server per data folder.

`main(argv)` returns the exit code. Nothing here may start to serve or reach a database.
"""

import os
import socket
import subprocess
import sys
import time
from unittest import mock

import pytest

SETTINGS = ("HOST", "PORT", "NAME", "USER", "PASSWORD")


@pytest.fixture(autouse=True)
def env_file(tmp_path, monkeypatch):
    """No FORGE_DB_* variable and a .env of our own; serving would fail, not block."""
    import uvicorn

    from forge import db

    for name in SETTINGS:
        monkeypatch.delenv("FORGE_DB_" + name, raising=False)
    path = tmp_path / ".env"
    monkeypatch.setattr(db, "ENV_FILE", path)
    served = AssertionError("main started to serve")
    monkeypatch.setattr(uvicorn, "run", mock.Mock(side_effect=served))
    monkeypatch.setattr(uvicorn.Server, "run", mock.Mock(side_effect=served))
    return path


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def serve(folder):
    from forge.__main__ import main

    return main(["--data", str(folder), "--port", str(free_port())])


def test_setup_writes_env_once(env_file):
    from forge.__main__ import main

    assert main(["setup"]) == 0
    first = env_file.read_bytes()
    assert first.startswith(b"FORGE_DB_PASSWORD=") and len(first.strip()) > 40
    assert main(["setup"]) == 0
    assert env_file.read_bytes() == first


def test_setup_never_changes_an_existing_env(env_file):
    from forge.__main__ import main

    env_file.write_bytes(b"# mine\nFORGE_DB_PORT=5999\n")
    assert main(["setup"]) == 0
    assert env_file.read_bytes() == b"# mine\nFORGE_DB_PORT=5999\n"


@pytest.mark.parametrize(
    "settings, told",
    [({}, "setup"), ({"FORGE_DB_PASSWORD": "zqsecret", "FORGE_DB_PORT": "5432"}, "5432")],
)
def test_not_ready_is_a_clear_message_and_exit_code_1(
    tmp_path, monkeypatch, capsys, settings, told
):
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    assert serve(tmp_path / "data") == 1
    said = "".join(capsys.readouterr())
    assert told in said
    assert "Traceback" not in said and "zqsecret" not in said


def test_main_serves_on_localhost_after_clean_up_under_the_lock(tmp_path, monkeypatch):
    import uvicorn

    from forge import db
    from forge.__main__ import only_server
    from forge.storage import Storage

    root, port, steps = tmp_path / "data", free_port(), []

    def locked():
        try:
            with only_server(root):
                return False
        except db.NotReady:
            return True

    monkeypatch.setenv("FORGE_DB_PASSWORD", "zqsecret")
    monkeypatch.setattr(db, "open_pool", mock.MagicMock())
    monkeypatch.setattr(db, "create_schema", mock.Mock())
    monkeypatch.setattr(Storage, "clean_up", lambda self: steps.append(("clean_up", locked())))
    run = mock.Mock(side_effect=lambda *a, **kw: steps.append(("run", locked())))
    monkeypatch.setattr(uvicorn, "run", run)
    from forge.__main__ import main

    assert main(["--data", str(root), "--port", str(port)]) == 0
    assert steps == [("clean_up", True), ("run", True)]
    told = run.call_args.kwargs
    assert (told["host"], told["port"]) == ("127.0.0.1", port)
    # Windows' default loop stops listening for good when a client resets a connection.
    assert told["loop"] == "asyncio:SelectorEventLoop"
    assert told["timeout_graceful_shutdown"] == 5


@pytest.mark.parametrize(
    "data, port, codes",
    [
        ("file", "8000", {1}),
        ("file/under", "8000", {1}),
        ("lock is a folder", "8000", {1}),
        ("data", "0", {1, 2}),
        ("data", "99999", {1, 2}),
        ("data", "x", {2}),
    ],
)
def test_a_bad_data_folder_or_port_is_a_clear_message(
    tmp_path, monkeypatch, capsys, data, port, codes
):
    from forge import db
    from forge.__main__ import main

    (tmp_path / "file").write_bytes(b"not a folder")
    (tmp_path / "lock is a folder" / "server.lock").mkdir(parents=True)
    monkeypatch.setenv("FORGE_DB_PASSWORD", "zqsecret")
    monkeypatch.setattr(db, "open_pool", mock.MagicMock())
    monkeypatch.setattr(db, "create_schema", mock.Mock())
    try:
        code = main(["--data", str(tmp_path / data), "--port", port])
    except SystemExit as stop:  # argparse
        code = stop.code
    said = "".join(capsys.readouterr())
    assert code in codes and said.strip()
    assert "Traceback" not in said and "zqsecret" not in said


HOLD = """
import sys, time
from forge.__main__ import only_server
with only_server(sys.argv[1]):
    print("ready", flush=True)
    time.sleep(60)
"""


@pytest.fixture
def other_server(tmp_path):
    """A second process that holds the lock on the data folder."""
    from forge.__main__ import only_server  # noqa: F401  (fail here if it is missing)

    root = tmp_path / "data"
    root.mkdir()
    environment = dict(os.environ)
    process = subprocess.Popen(
        [sys.executable, "-c", HOLD, str(root)], stdout=subprocess.PIPE, env=environment
    )
    try:
        assert process.stdout.readline().strip() == b"ready"
        yield process, root
    finally:
        process.kill()
        process.wait(10)
        process.stdout.close()


def test_the_lock_refuses_a_second_server_and_is_free_after_a_kill(other_server):
    from forge import db
    from forge.__main__ import only_server

    process, root = other_server
    with pytest.raises(db.NotReady):
        with only_server(root):
            pass
    assert (root / "server.lock").exists()
    process.kill()
    process.wait(10)
    for attempt in range(50):
        try:
            with only_server(root):
                return
        except db.NotReady:
            time.sleep(0.1)
    pytest.fail("the folder stayed locked after its server died")


def test_the_lock_is_free_again_after_the_block(tmp_path):
    from forge.__main__ import only_server

    for _ in range(2):
        with only_server(tmp_path):
            pass


def test_main_refuses_a_data_folder_in_use(other_server, monkeypatch, capsys):
    from forge import db

    monkeypatch.setenv("FORGE_DB_PASSWORD", "zqsecret")
    monkeypatch.setattr(db, "open_pool", mock.Mock())
    monkeypatch.setattr(db, "create_schema", mock.Mock())
    assert serve(other_server[1]) == 1
    said = "".join(capsys.readouterr())
    assert "server" in said.lower() and "Traceback" not in said and "zqsecret" not in said


def test_main_starts_the_engine_and_stops_it_with_the_server(tmp_path, monkeypatch):
    import threading

    import uvicorn

    import forge.__main__ as program
    from forge import db, pulls
    from forge.storage import Storage

    steps, running, engines = [], threading.Event(), []

    class FakeEngine:
        def __init__(self, pool, storage):
            pass

        def run(self, stop):
            engines.append((stop, threading.current_thread()))
            steps.append("engine")
            running.set()
            stop.wait(10)

    def served(*args, **kwargs):
        running.wait(2)
        steps.append("serve")
        assert engines and not engines[0][0].is_set(), "no engine is running beside the server"

    monkeypatch.setenv("FORGE_DB_PASSWORD", "zqsecret")
    monkeypatch.setattr(db, "open_pool", mock.MagicMock())
    monkeypatch.setattr(db, "create_schema", mock.Mock())
    monkeypatch.setattr(Storage, "clean_up", lambda self: None)
    monkeypatch.setattr(pulls, "settle_all", lambda *args: steps.append("settle"))
    monkeypatch.setattr(program, "Engine", FakeEngine)
    monkeypatch.setattr(uvicorn, "run", served)

    assert program.main(["--data", str(tmp_path / "data"), "--port", str(free_port())]) == 0
    assert steps == ["settle", "engine", "serve"]
    [(stop, thread)] = engines
    assert stop.is_set(), "the engine was not told to stop"
    thread.join(5)
    assert not thread.is_alive()
