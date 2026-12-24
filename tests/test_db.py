"""M5: the Forge database (`forge.db`, `schema.sql`, `compose.yaml`).

The first half needs no database. The second half uses the fixtures in `forge_fixtures.py`.
No test here may reach port 5432: that is another PostgreSQL on this machine.
"""

import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import psycopg_pool
import pytest
from psycopg import errors
from psycopg.conninfo import conninfo_to_dict

import forge.db as db

pytest_plugins = ["forge_fixtures"]

ROOT = Path(__file__).resolve().parents[1]

# Made-up values that fit the tables.
HASH = "scrypt$32768$8$3$" + "ab" * 16 + "$" + "cd" * 32
OTHER_HASH = "scrypt$32768$8$3$" + "12" * 16 + "$" + "34" * 32
TOKEN = hashlib.sha256(b"one").hexdigest()
OTHER_TOKEN = hashlib.sha256(b"two").hexdigest()
OID_A = "a" * 40
OID_B = "b" * 40
TABLES = ["users", "tokens", "repos", "collaborators", "pushes"]


# ---------------------------------------------------------------- helpers


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    """Point forge at a .env that doesn't exist yet, and clear FORGE_DB_*."""
    for key in list(os.environ):
        if key.upper().startswith("FORGE_DB_"):
            monkeypatch.delenv(key)
    path = tmp_path / ".env"
    monkeypatch.setattr(db, "ENV_FILE", path)
    return path


def patch_connect(monkeypatch, replacement):
    # The pool calls Connection.connect, other code calls psycopg.connect.
    monkeypatch.setattr(psycopg, "connect", replacement)
    monkeypatch.setattr(psycopg.Connection, "connect", replacement)


def connect_arguments(conninfo, kwargs):
    """What libpq would be given, whether it came as a string, as keywords, or both."""
    not_libpq = {"autocommit", "row_factory", "cursor_factory", "prepare_threshold", "context"}
    options = {k: v for k, v in kwargs.items() if k not in not_libpq}
    return {k: str(v) for k, v in conninfo_to_dict(conninfo, **options).items()}


def allow_only_port(monkeypatch, port):
    """Let real connections through, but only to this port. A guard for the tests.

    Returns the list of refused attempts: a pool thread can't fail the test by itself.
    """
    assert int(port) != 5432
    real = psycopg.connect
    refused = []

    def guarded(conninfo="", **kwargs):
        wanted = connect_arguments(conninfo, kwargs).get("port")
        if wanted != str(port):
            refused.append(wanted)
            pytest.fail(f"tried to connect to port {wanted}, not {port}")
        return real(conninfo, **kwargs)

    patch_connect(monkeypatch, guarded)
    return refused


def closed_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert port not in (5432, 5434)
    return port


@pytest.fixture
def listener():
    """A socket of our own that a wrong setting could point to."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        s.setblocking(False)
        assert s.getsockname()[1] not in (5432, 5434)
        yield s


def set_hostile_pg(monkeypatch, port):
    hostile = {
        "PGHOST": "hostile.invalid",
        "PGHOSTADDR": "127.0.0.1",
        "PGPORT": str(port),
        "PGUSER": "mallory",
        "PGPASSWORD": "not-the-password",
        "PGDATABASE": "hostile",
        "PGSERVICE": "hostile",
        "PGSERVICEFILE": "no-such-file",
        "PGPASSFILE": "no-such-file",
        "PGOPTIONS": "-c search_path=hostile",
        "PGSSLMODE": "require",
        "PGCONNECT_TIMEOUT": "1",
        "PGAPPNAME": "hostile",
        "PGTZ": "Asia/Kolkata",
    }
    for key, value in hostile.items():
        monkeypatch.setenv(key, value)


def pg_variables():
    return [k for k in os.environ if k.upper().startswith("PG")]


def child_env(settings):
    """The environment for a subprocess that must use this database."""
    drop = ("PG", "PYTEST", "FORGE_DB_", "COMPOSE_")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(drop)}
    env.update(
        FORGE_DB_HOST=settings.host,
        FORGE_DB_PORT=str(settings.port),
        FORGE_DB_NAME=settings.name,
        FORGE_DB_USER=settings.user,
        FORGE_DB_PASSWORD=settings.password,
    )
    return env


# ======================================================== without a database

# ---------------------------------------------------------------- settings


def test_env_file_is_dot_env_in_the_project_folder():
    assert db.ENV_FILE == ROOT / ".env"


def test_settings_defaults(env_file, monkeypatch):
    monkeypatch.setenv("FORGE_DB_PASSWORD", "made-up")
    settings = db.settings_from_env()
    assert tuple(settings) == ("127.0.0.1", 5434, "tinyforge", "tinyforge", "made-up")


def test_settings_come_from_the_env_file(env_file):
    # As Notepad writes it: a BOM, CRLF, comments and blank lines.
    env_file.write_bytes(
        b"\xef\xbb\xbfFORGE_DB_HOST=db.example\r\n"
        b"\r\n"
        b"# FORGE_DB_PASSWORD=commented-out\r\n"
        b"FORGE_DB_PORT=6000\r\n"
        b"FORGE_DB_NAME=forge\r\n"
        b"FORGE_DB_USER=eve\r\n"
        b"\r\n"
        b"FORGE_DB_PASSWORD=from-file\r\n"
    )
    assert tuple(db.settings_from_env()) == ("db.example", 6000, "forge", "eve", "from-file")


def test_environment_wins_over_the_env_file(env_file, monkeypatch):
    env_file.write_bytes(
        b"FORGE_DB_HOST=file-host\nFORGE_DB_PORT=6000\nFORGE_DB_NAME=file-name\n"
        b"FORGE_DB_USER=file-user\nFORGE_DB_PASSWORD=from-file\n"
    )
    monkeypatch.setenv("FORGE_DB_HOST", "env-host")
    monkeypatch.setenv("FORGE_DB_PORT", "7000")
    monkeypatch.setenv("FORGE_DB_PASSWORD", "from-env")
    assert tuple(db.settings_from_env()) == (
        "env-host", 7000, "file-name", "file-user", "from-env"
    )


def test_an_empty_variable_counts_as_not_set(env_file, monkeypatch):
    env_file.write_bytes(b"FORGE_DB_HOST=file-host\nFORGE_DB_PORT=\nFORGE_DB_PASSWORD=from-file\n")
    for key in ("FORGE_DB_HOST", "FORGE_DB_PORT", "FORGE_DB_NAME", "FORGE_DB_PASSWORD"):
        monkeypatch.setenv(key, "")
    assert tuple(db.settings_from_env()) == (
        "file-host", 5434, "tinyforge", "tinyforge", "from-file"
    )


@pytest.mark.parametrize(
    "content", [None, b"FORGE_DB_HOST=127.0.0.1\n", b"FORGE_DB_PASSWORD=\n"],
    ids=["no file", "no password line", "empty password"],
)
def test_no_password_is_not_ready_and_names_the_setup_command(env_file, content):
    if content is not None:
        env_file.write_bytes(content)
    with pytest.raises(db.NotReady, match="python -m forge setup"):
        db.settings_from_env()


@pytest.mark.parametrize("port", ["abc", "0", "65536", "-1", "5434.5"])
def test_a_bad_port_is_not_ready(env_file, monkeypatch, port):
    monkeypatch.setenv("FORGE_DB_PASSWORD", "made-up")
    monkeypatch.setenv("FORGE_DB_PORT", port)
    with pytest.raises(db.NotReady):
        db.settings_from_env()


def test_repr_of_settings_hides_the_password(env_file, monkeypatch):
    monkeypatch.setenv("FORGE_DB_PASSWORD", "s3cret-never-shown")
    settings = db.settings_from_env()
    for text in (repr(settings), str(settings), repr(settings._replace(name="other"))):
        assert "s3cret-never-shown" not in text
        assert "password='***'" in text
    assert settings.password == "s3cret-never-shown"


# Lines that tgit and Docker Compose might read differently. "zz9" stands for a secret.
UNREADABLE_LINES = {
    "double quotes": b'FORGE_DB_PASSWORD="zz9secret"',
    "single quote": b"FORGE_DB_PASSWORD=zz9'secret",
    "space in the value": b"FORGE_DB_PASSWORD=zz9 secret",
    "hash in the value": b"FORGE_DB_PASSWORD=zz9#secret",
    "comment after the value": b"FORGE_DB_PASSWORD=zz9secret # mine",
    "dollar": b"FORGE_DB_PASSWORD=zz9$secret",
    "NUL": b"FORGE_DB_PASSWORD=zz9\x00secret",
    "control character": b"FORGE_DB_PASSWORD=zz9\x01secret",
    "tab": b"FORGE_DB_PASSWORD=zz9\tsecret",
    "form feed": b"FORGE_DB_PASSWORD=zz9\x0csecret",
    "lone CR": b"FORGE_DB_PASSWORD=zz9\rsecret",
    "space before =": b"FORGE_DB_PASSWORD =zz9secret",
    "space after =": b"FORGE_DB_PASSWORD= zz9secret",
    "export": b"export FORGE_DB_PASSWORD=zz9secret",
    "no =": b"zz9secret",
}


@pytest.mark.parametrize("line", UNREADABLE_LINES.values(), ids=UNREADABLE_LINES.keys())
def test_an_env_line_compose_might_read_differently_is_not_ready(env_file, line):
    good = [b"# first", b"", b"FORGE_DB_PASSWORD=good", b"FORGE_DB_USER=eve", b"", b"# sixth"]
    env_file.write_bytes(b"\n".join([*good, line, b"FORGE_DB_NAME=forge", b""]))
    with pytest.raises(db.NotReady) as caught:
        db.settings_from_env()
    message = str(caught.value).replace(str(env_file), "")  # the path may hold digits
    assert re.search(r"\b7\b", message), "the message doesn't name line 7"
    assert "zz9" not in message
    assert "secret" not in message


def test_comments_and_blank_lines_may_hold_anything(env_file):
    env_file.write_bytes(
        b"  # indented, with \"quotes\", $ and #\r\n"
        b"\t# export X = 1\r\n"
        b"   \r\n"
        b"FORGE_DB_PASSWORD=made-up\r\n"
    )
    assert db.settings_from_env().password == "made-up"


@pytest.mark.parametrize(
    "content", [b"FORGE_DB_HOST=127.0.0.1\n", b"FORGE_DB_PASSWORD=\n"],
    ids=["no password line", "empty password"],
)
def test_an_env_file_without_a_password_says_to_add_the_line(env_file, content):
    env_file.write_bytes(content)
    with pytest.raises(db.NotReady) as caught:
        db.settings_from_env()
    message = str(caught.value).replace(str(env_file), "")
    assert "python -m forge setup" in message
    assert "FORGE_DB_PASSWORD=" in message  # setup leaves an existing file alone
    assert "add" in message.lower()


# ---------------------------------------------------------------- write_env_file


def test_write_env_file_writes_a_password_that_settings_reads(env_file):
    assert db.write_env_file() is True
    password = db.settings_from_env().password
    assert len(password) >= 43  # secrets.token_urlsafe(32)
    assert env_file.read_bytes().splitlines() == [b"FORGE_DB_PASSWORD=" + password.encode()]


def test_write_env_file_twice_changes_no_byte(env_file):
    db.write_env_file()
    before = env_file.read_bytes()
    assert db.write_env_file() is False
    assert env_file.read_bytes() == before


def test_write_env_file_leaves_a_hand_made_file_alone(env_file):
    env_file.write_bytes(b"# mine\r\nOTHER=1\r\n")
    assert db.write_env_file() is False
    assert env_file.read_bytes() == b"# mine\r\nOTHER=1\r\n"


def test_two_env_files_get_different_passwords(env_file, monkeypatch):
    db.write_env_file()
    monkeypatch.setattr(db, "ENV_FILE", env_file.with_name("second.env"))
    db.write_env_file()
    assert db.ENV_FILE.read_bytes() != env_file.read_bytes()


# ---------------------------------------------------------------- connect and open_pool


@pytest.fixture
def no_network(monkeypatch):
    attempts = []

    def refuse(*args, **kwargs):
        attempts.append(args)
        pytest.fail("tried to connect")

    patch_connect(monkeypatch, refuse)
    yield
    assert attempts == []  # also catches an attempt made in a pool thread


@pytest.mark.parametrize("port", [5432, "5432", "05432"])
@pytest.mark.parametrize("opener", ["connect", "open_pool"])
def test_port_5432_is_refused_before_any_network_use(no_network, opener, port):
    settings = db.Settings("127.0.0.1", port, "tinyforge", "tinyforge", "made-up")
    with pytest.raises(db.NotReady):
        getattr(db, opener)(settings)


@pytest.mark.parametrize("opener", ["connect", "open_pool"])
def test_an_empty_password_is_refused_before_any_network_use(no_network, opener):
    settings = db.Settings("127.0.0.1", 5434, "tinyforge", "tinyforge", "")
    with pytest.raises(db.NotReady):
        getattr(db, opener)(settings)


@pytest.fixture
def captured(monkeypatch):
    """Record every connect call, then fail it as an unreachable server would."""
    calls = []

    def fake(conninfo="", **kwargs):
        calls.append((connect_arguments(conninfo, kwargs), kwargs, pg_variables()))
        raise psycopg.OperationalError("reason-from-the-driver")

    patch_connect(monkeypatch, fake)
    return calls


@pytest.mark.parametrize("opener", ["connect", "open_pool"])
def test_hostile_pg_variables_are_deleted_and_everything_is_explicit(
    captured, listener, monkeypatch, opener
):
    set_hostile_pg(monkeypatch, listener.getsockname()[1])
    settings = db.Settings("localhost", 6543, "forge", "eve", "made-up")
    with pytest.raises(db.NotReady, match="reason-from-the-driver"):
        getattr(db, opener)(settings)

    assert captured, "psycopg.connect was never called"
    arguments, _, pg_at_call = captured[0]
    expected = {
        "host": "localhost",
        "hostaddr": "127.0.0.1",
        "port": "6543",
        "user": "eve",
        "password": "made-up",
        "dbname": "forge",
        "sslmode": "disable",
        "connect_timeout": "5",
        "options": "-c timezone=UTC",
    }
    assert {key: arguments.get(key) for key in expected} == expected
    assert pg_at_call == []
    assert pg_variables() == []


def test_a_lower_case_pg_variable_is_deleted_too(captured, listener, monkeypatch):
    monkeypatch.setenv("pgport", str(listener.getsockname()[1]))
    with pytest.raises(db.NotReady):
        db.connect(db.Settings("127.0.0.1", 6543, "forge", "eve", "made-up"))
    assert captured[0][0]["port"] == "6543"
    assert pg_variables() == []


def test_connect_passes_autocommit_on(captured):
    with pytest.raises(db.NotReady):
        db.connect(db.Settings("127.0.0.1", 6543, "forge", "eve", "made-up"), autocommit=True)
    assert captured[0][1]["autocommit"] is True


@pytest.mark.parametrize("opener", ["connect", "open_pool"])
def test_an_unreachable_database_is_not_ready_with_a_hint(monkeypatch, opener):
    port = closed_port()
    refused = allow_only_port(monkeypatch, port)
    settings = db.Settings("127.0.0.1", port, "tinyforge", "tinyforge", "s3cret-never-shown")
    with pytest.raises(db.NotReady) as caught:
        getattr(db, opener)(settings)
    text = str(caught.value)
    assert "127.0.0.1" in text
    assert str(port) in text
    assert "start Docker Desktop" in text
    assert "docker compose up -d" in text
    assert "s3cret-never-shown" not in text
    assert refused == []


@pytest.mark.parametrize("opener", ["connect", "open_pool"])
def test_hostile_pghostaddr_and_pgport_get_no_connection(monkeypatch, listener, opener):
    port = closed_port()
    refused = allow_only_port(monkeypatch, port)
    set_hostile_pg(monkeypatch, listener.getsockname()[1])
    with pytest.raises(db.NotReady):
        getattr(db, opener)(db.Settings("127.0.0.1", port, "forge", "eve", "made-up"))
    with pytest.raises(BlockingIOError):  # nothing is waiting to be accepted
        listener.accept()
    assert refused == []


@pytest.mark.parametrize("host", ["a\x00b", "x" * 70 + ".invalid"], ids=["NUL", "long label"])
@pytest.mark.parametrize("opener", ["connect", "open_pool"])
def test_a_host_that_cannot_be_looked_up_is_not_ready(no_network, opener, host):
    with pytest.raises(db.NotReady):
        getattr(db, opener)(db.Settings(host, 6543, "forge", "eve", "made-up"))


class OpenedConnection:
    """What connect returns in the tests that only look at the pool."""

    def close(self):
        pass


def replace_pool(monkeypatch, open_error=None):
    """Let the first connection succeed, and record what the pool is given."""
    seen = {"connect": [], "pool": []}

    def connect(conninfo="", **kwargs):
        seen["connect"].append(connect_arguments(conninfo, kwargs))
        return OpenedConnection()

    class RecordingPool:
        check_connection = psycopg_pool.ConnectionPool.check_connection

        def __init__(self, conninfo="", **options):
            seen["pool"].append((conninfo, options))

        def open(self, *args, **kwargs):
            if open_error is not None:
                raise open_error

        def wait(self, *args, **kwargs):
            pass

        def close(self, *args, **kwargs):
            pass

    patch_connect(monkeypatch, connect)
    monkeypatch.setattr(db, "ConnectionPool", RecordingPool)
    return seen


def test_the_pool_checks_its_connections_and_gets_the_same_arguments(monkeypatch):
    seen = replace_pool(monkeypatch)
    db.open_pool(db.Settings("localhost", 6543, "forge", "eve", "made-up"))
    [(conninfo, options)] = seen["pool"]
    assert options["check"] == psycopg_pool.ConnectionPool.check_connection
    given = connect_arguments(conninfo, options["kwargs"])
    assert given == seen["connect"][0]
    expected = {
        "host": "localhost", "hostaddr": "127.0.0.1", "port": "6543", "user": "eve",
        "password": "made-up", "dbname": "forge", "sslmode": "disable",
        "connect_timeout": "5", "options": "-c timezone=UTC",
    }
    assert given == expected


@pytest.mark.parametrize("fails_at", ["connect", "open_pool", "the pool's opening"])
def test_the_drivers_error_cannot_leak_the_password(monkeypatch, fails_at):
    secret = "s3cret-never-shown"
    driver_error = psycopg.OperationalError(f"bad connection: password={secret}")
    if fails_at == "the pool's opening":
        replace_pool(monkeypatch, open_error=driver_error)
    else:
        def fail(*args, **kwargs):
            raise driver_error

        patch_connect(monkeypatch, fail)
    opener = db.connect if fails_at == "connect" else db.open_pool
    with pytest.raises(db.NotReady) as caught:
        opener(db.Settings("127.0.0.1", 6543, "forge", "eve", secret))
    assert secret not in str(caught.value)
    # `from None` only hides the context in a traceback; the object still holds it.
    held = (caught.value.__cause__, caught.value.__context__)
    assert not any(isinstance(error, psycopg.Error) for error in held), "driver error kept"


# ---------------------------------------------------------------- compose.yaml


def compose_config(folder, password):
    """`docker compose config` on a copy, so the real .env is never read. Needs no daemon."""
    shutil.copy(ROOT / "compose.yaml", folder / "compose.yaml")
    env = {
        k: v for k, v in os.environ.items()
        if not k.upper().startswith(("COMPOSE_", "FORGE_DB_"))
    }
    if password is not None:
        env["FORGE_DB_PASSWORD"] = password
    return subprocess.run(
        ["docker", "compose", "-f", str(folder / "compose.yaml"),
         "--project-directory", str(folder), "config", "--format", "json"],
        cwd=folder, env=env, capture_output=True, timeout=60,
    )


def test_compose_runs_postgres_on_local_port_5434(tmp_path):
    result = compose_config(tmp_path, "made-up-password")
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    config = json.loads(result.stdout)

    [service] = config["services"].values()
    assert service["image"] == "postgres:18"

    [port] = service["ports"]
    assert (port["host_ip"], str(port["published"]), port["target"]) == ("127.0.0.1", "5434", 5432)

    [volume] = service["volumes"]
    assert (volume["type"], volume["target"]) == ("volume", "/var/lib/postgresql")
    assert volume["source"] in config["volumes"]  # a named volume

    check = " ".join(service["healthcheck"]["test"])
    assert "pg_isready" in check
    assert "-h 127.0.0.1" in check

    environment = service["environment"]
    assert environment["POSTGRES_USER"] == "tinyforge"
    assert environment.get("POSTGRES_DB", environment["POSTGRES_USER"]) == "tinyforge"
    assert environment["POSTGRES_PASSWORD"] == "made-up-password"


def test_compose_and_settings_read_the_same_password_from_env_file(env_file, tmp_path):
    db.write_env_file()  # tmp_path/.env, which Compose reads as the project's .env
    result = compose_config(tmp_path, None)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    [service] = json.loads(result.stdout)["services"].values()
    assert service["environment"]["POSTGRES_PASSWORD"] == db.settings_from_env().password


def test_compose_project_is_called_tinyforge_wherever_the_folder_is(tmp_path):
    folder = tmp_path / "renamed-folder"  # without `name:`, Compose would use this
    folder.mkdir()
    result = compose_config(folder, "made-up-password")
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert json.loads(result.stdout)["name"] == "tinyforge"


@pytest.mark.parametrize("password", [None, ""], ids=["unset", "empty"])
def test_compose_without_a_password_fails_and_says_what_to_run(tmp_path, password):
    result = compose_config(tmp_path, password)
    assert result.returncode != 0
    assert b"FORGE_DB_PASSWORD" in result.stderr
    assert b"python -m forge setup" in result.stderr


# =========================================================== with the database


def later(**delta):
    return datetime.now(timezone.utc) + timedelta(**delta)


def count(conn, table):
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


@pytest.fixture
def shop(conn):
    """ada owns the repo shop; bob is a stranger to it."""
    ada = db.add_user(conn, "ada", HASH)
    bob = db.add_user(conn, "bob", HASH)
    repo = db.add_repo(conn, ada.id, "shop")
    return ada, bob, repo


# ---------------------------------------------------------------- schema


def test_create_schema_is_safe_to_run_again(pool):
    with pool.connection() as c:
        ada = db.add_user(c, "ada", HASH)
    db.create_schema(pool)
    db.create_schema(pool)
    with pool.connection() as c:
        assert db.find_user(c, "ada") == (ada, HASH)


# Wait for "go" on stdin, so that both processes reach create_schema together.
CREATE_SCHEMA_CHILD = """
import sys
import forge.db as db
db.ENV_FILE = db.ENV_FILE.parent / "no-such-folder" / ".env"
pool = db.open_pool(db.settings_from_env())
try:
    print("ready", flush=True)
    sys.stdin.readline()
    db.create_schema(pool)
finally:
    pool.close()
"""


def test_create_schema_by_two_processes_at_once(db_settings):
    name = "test_" + secrets.token_hex(8)
    server = db_settings._replace(name="postgres")
    fresh = db_settings._replace(name=name)
    with db.connect(server, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    children = []
    try:
        for _ in range(2):
            children.append(subprocess.Popen(
                [sys.executable, "-c", CREATE_SCHEMA_CHILD], env=child_env(fresh),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ))
        for child in children:
            if child.stdout.readline().strip() != b"ready":
                pytest.fail(child.communicate(timeout=60)[1].decode(errors="replace"))
        for child in children:
            child.stdin.write(b"go\n")
            child.stdin.flush()
        for child in children:
            _, stderr = child.communicate(timeout=60)
            code = child.returncode
            assert code == 0, stderr.decode(errors="replace")
        with db.connect(fresh) as c:
            rows = c.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
            ).fetchall()
        assert {row[0] for row in rows} >= set(TABLES)
    finally:
        for child in children:
            child.kill()
            child.wait()
        with db.connect(server, autocommit=True) as c:
            c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_create_schema_waits_for_the_advisory_lock(pool):
    results = []

    def create():
        try:
            db.create_schema(pool)
            results.append("done")
        except Exception as error:
            results.append(error)

    thread = threading.Thread(target=create, daemon=True)
    with pool.connection() as holder:
        holder.execute("SELECT pg_advisory_xact_lock(%s)", (db.SCHEMA_LOCK,))
        thread.start()
        thread.join(timeout=2)
        waiting = holder.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
            " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
        ).fetchone()[0]
        early = list(results)
        holder.rollback()  # releases the lock
        thread.join(timeout=10)
    assert (waiting, early) == (1, [])
    assert not thread.is_alive()
    assert results == ["done"]


# ---------------------------------------------------------------- what the tables refuse


@pytest.fixture
def rows(conn):
    """One valid row in each table but pushes, and the values the statements below use."""
    insert_user = "INSERT INTO users (name, password_hash) VALUES (%s, %s) RETURNING id"
    ada = conn.execute(insert_user, ("ada", HASH)).fetchone()[0]
    bob = conn.execute(insert_user, ("bob", HASH)).fetchone()[0]
    dee = conn.execute(insert_user, ("dee", HASH)).fetchone()[0]
    repo = conn.execute(
        "INSERT INTO repos (owner_id, name) VALUES (%s, 'shop') RETURNING id", (ada,)
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO tokens (hash, user_id, expires) VALUES (%s, %s, now())", (TOKEN, ada)
    )
    conn.execute(
        "INSERT INTO collaborators (repo_id, user_id, role) VALUES (%s, %s, 'read')", (repo, bob)
    )
    return {
        "ada": ada, "bob": bob, "dee": dee, "repo": repo, "nobody": 999_999_999,
        "hash": HASH, "token": TOKEN, "new_token": OTHER_TOKEN, "a": OID_A, "b": OID_B,
    }


USERS = "INSERT INTO users (name, password_hash) VALUES "
TOKENS = "INSERT INTO tokens (hash, user_id, expires) VALUES "
REPOS = "INSERT INTO repos (owner_id, name) VALUES "
COLLABORATORS = "INSERT INTO collaborators (repo_id, user_id, role) VALUES "
PUSHES = "INSERT INTO pushes (repo_id, user_id, branch, old, new, forced) VALUES "

Check = errors.CheckViolation
ForeignKey = errors.ForeignKeyViolation
Unique = errors.UniqueViolation
NotNull = errors.NotNullViolation
ByHand = errors.GeneratedAlways

REFUSED = {
    "users": [
        (NotNull, USERS + "(NULL, %(hash)s)"),
        (NotNull, USERS + "('cyd', NULL)"),
        (NotNull, "INSERT INTO users (name, password_hash, created) VALUES ('cyd', %(hash)s, NULL)"),
        (Unique, USERS + "('ada', %(hash)s)"),
        (Check, USERS + "('cyd', 'hunter2')"),
        (Check, USERS + "('cyd', '')"),
        (ByHand, "INSERT INTO users (id, name, password_hash) VALUES (77, 'cyd', %(hash)s)"),
    ],
    "tokens": [
        (NotNull, TOKENS + "(NULL, %(ada)s, now())"),
        (NotNull, TOKENS + "(%(new_token)s, NULL, now())"),
        (NotNull, TOKENS + "(%(new_token)s, %(ada)s, NULL)"),
        (Unique, TOKENS + "(%(token)s, %(bob)s, now())"),
        (ForeignKey, TOKENS + "(%(new_token)s, %(nobody)s, now())"),
        (Check, TOKENS + "('abc', %(ada)s, now())"),
        (Check, TOKENS + "(repeat('g', 64), %(ada)s, now())"),
        (Check, TOKENS + "(repeat('A', 64), %(ada)s, now())"),
        (Check, TOKENS + "(repeat('a', 65), %(ada)s, now())"),
    ],
    "repos": [
        (NotNull, REPOS + "(NULL, 'tool')"),
        (NotNull, REPOS + "(%(ada)s, NULL)"),
        (NotNull, "INSERT INTO repos (owner_id, name, created) VALUES (%(ada)s, 'tool', NULL)"),
        (ForeignKey, REPOS + "(%(nobody)s, 'tool')"),
        (Unique, REPOS + "(%(ada)s, 'shop')"),
        (ByHand, "INSERT INTO repos (id, owner_id, name) VALUES (77, %(ada)s, 'tool')"),
    ],
    "collaborators": [
        (NotNull, COLLABORATORS + "(NULL, %(ada)s, 'read')"),
        (NotNull, COLLABORATORS + "(%(repo)s, NULL, 'read')"),
        (NotNull, COLLABORATORS + "(%(repo)s, %(ada)s, NULL)"),
        (Check, COLLABORATORS + "(%(repo)s, %(ada)s, 'owner')"),
        (Check, COLLABORATORS + "(%(repo)s, %(ada)s, 'Admin')"),
        (ForeignKey, COLLABORATORS + "(%(nobody)s, %(ada)s, 'read')"),
        (ForeignKey, COLLABORATORS + "(%(repo)s, %(nobody)s, 'read')"),
        (Unique, COLLABORATORS + "(%(repo)s, %(bob)s, 'write')"),
    ],
    "pushes": [
        (NotNull, PUSHES + "(NULL, %(ada)s, 'main', NULL, %(a)s, false)"),
        (NotNull, PUSHES + "(%(repo)s, NULL, 'main', NULL, %(a)s, false)"),
        (NotNull, PUSHES + "(%(repo)s, %(ada)s, NULL, NULL, %(a)s, false)"),
        (NotNull, PUSHES + "(%(repo)s, %(ada)s, 'main', NULL, %(a)s, NULL)"),
        (NotNull, "INSERT INTO pushes (repo_id, user_id, branch, old, new, forced, pushed)"
                  " VALUES (%(repo)s, %(ada)s, 'main', NULL, %(a)s, false, NULL)"),
        (ForeignKey, PUSHES + "(%(nobody)s, %(ada)s, 'main', NULL, %(a)s, false)"),
        (ForeignKey, PUSHES + "(%(repo)s, %(nobody)s, 'main', NULL, %(a)s, false)"),
        (Check, PUSHES + "(%(repo)s, %(ada)s, 'main', NULL, NULL, false)"),
        (Check, PUSHES + "(%(repo)s, %(ada)s, 'main', %(a)s, %(a)s, false)"),
        (Check, PUSHES + "(%(repo)s, %(ada)s, 'main', 'xyz', %(b)s, false)"),
        (Check, PUSHES + "(%(repo)s, %(ada)s, 'main', %(a)s, repeat('b', 39), false)"),
        (Check, PUSHES + "(%(repo)s, %(ada)s, 'main', NULL, repeat('g', 40), false)"),
        (ByHand, "INSERT INTO pushes (id, repo_id, user_id, branch, old, new, forced)"
                 " VALUES (77, %(repo)s, %(ada)s, 'main', NULL, %(a)s, false)"),
    ],
}


@pytest.mark.parametrize(
    "table, error, statement",
    [
        pytest.param(table, error, statement, id=f"{table}-{number}-{error.__name__}")
        for table, cases in REFUSED.items()
        for number, (error, statement) in enumerate(cases)
    ],
)
def test_the_table_refuses(conn, rows, table, error, statement):
    before = count(conn, table)
    with pytest.raises(error):
        with conn.transaction():  # a savepoint: the refusal undoes only this
            conn.execute(statement, rows)
    assert count(conn, table) == before


@pytest.mark.parametrize(
    "statement",
    [
        COLLABORATORS + "(%(repo)s, %(dee)s, 'write')",
        COLLABORATORS + "(%(repo)s, %(dee)s, 'admin')",
        TOKENS + "(%(new_token)s, %(ada)s, now())",
        REPOS + "(%(bob)s, 'shop')",
        PUSHES + "(%(repo)s, %(ada)s, 'main', NULL, %(a)s, false)",
        PUSHES + "(%(repo)s, %(ada)s, 'main', %(a)s, %(b)s, true)",
        PUSHES + "(%(repo)s, %(ada)s, 'main', %(a)s, NULL, false)",
    ],
)
def test_the_tables_accept_valid_rows(conn, rows, statement):
    assert conn.execute(statement, rows).rowcount == 1


def test_a_repo_id_is_not_reused_after_its_row_is_deleted(conn, shop):
    ada, _, repo = shop
    conn.execute("DELETE FROM repos WHERE id = %s", (repo.id,))
    assert db.add_repo(conn, ada.id, "shop").id > repo.id


def test_a_repo_id_is_not_reused_after_a_rollback(conn):
    first = db.add_repo(conn, db.add_user(conn, "ada", HASH).id, "shop")
    conn.rollback()
    second = db.add_repo(conn, db.add_user(conn, "ada", HASH).id, "shop")
    assert second.id > first.id


# ---------------------------------------------------------------- users and repos


def test_add_user_returns_the_user_that_find_user_finds(conn):
    ada = db.add_user(conn, "ada", HASH)
    assert isinstance(ada, db.User)
    assert isinstance(ada.id, int)
    assert ada.name == "ada"
    assert db.find_user(conn, "ada") == (ada, HASH)


def test_find_user_and_find_repo_return_none_for_unknown_names(conn, shop):
    assert db.find_user(conn, "cyd") is None
    assert db.find_repo(conn, "ada", "tool") is None
    assert db.find_repo(conn, "bob", "shop") is None
    assert db.find_repo(conn, "cyd", "shop") is None


def test_a_taken_user_name_leaves_the_transaction_usable(conn):
    ada = db.add_user(conn, "ada", HASH)
    with pytest.raises(db.Taken):
        db.add_user(conn, "ada", OTHER_HASH)
    bob = db.add_user(conn, "bob", HASH)
    assert db.find_user(conn, "ada") == (ada, HASH)
    assert db.find_user(conn, "bob") == (bob, HASH)


def test_add_repo_returns_the_repo_that_find_repo_finds(conn, shop):
    _, _, repo = shop
    assert isinstance(repo, db.Repo)
    assert isinstance(repo.id, int)
    assert (repo.owner, repo.name) == ("ada", "shop")  # the owner's name, as in the URL
    assert db.find_repo(conn, "ada", "shop") == repo


def test_a_taken_repo_name_leaves_the_transaction_usable(conn, shop):
    ada, _, repo = shop
    with pytest.raises(db.Taken):
        db.add_repo(conn, ada.id, "shop")
    tool = db.add_repo(conn, ada.id, "tool")
    assert db.find_repo(conn, "ada", "shop") == repo
    assert db.find_repo(conn, "ada", "tool") == tool


def test_two_owners_can_have_a_repo_of_the_same_name(conn, shop):
    _, bob, repo = shop
    other = db.add_repo(conn, bob.id, "shop")
    assert other.id != repo.id
    assert db.find_repo(conn, "bob", "shop") == other
    assert db.find_repo(conn, "ada", "shop") == repo


def test_two_simultaneous_add_user_give_one_user_and_one_taken(pool):
    barrier = threading.Barrier(2, timeout=10)
    results = []

    def sign_up(extra):
        try:
            with pool.connection() as c:  # commits when the block ends
                barrier.wait()
                try:
                    results.append(db.add_user(c, "ada", HASH))
                except db.Taken as taken:
                    results.append(taken)
                db.add_user(c, extra, HASH)  # both transactions must still work
        except Exception as error:
            results.append(error)

    extras = ["first", "second"]
    threads = [threading.Thread(target=sign_up, args=(e,), daemon=True) for e in extras]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not any(thread.is_alive() for thread in threads)
    assert sorted(type(result).__name__ for result in results) == ["Taken", "User"], results
    with pool.connection() as c:  # and both really committed
        assert count(c, "users") == 3
        assert all(db.find_user(c, extra) for extra in extras)


@pytest.mark.parametrize("first_ends_with, second_gets", [("commit", "Taken"), ("rollback", "User")])
def test_the_second_add_user_waits_for_the_first(pool, first_ends_with, second_gets):
    results = []
    with pool.connection() as first, pool.connection() as second:
        db.add_user(first, "ada", HASH)

        def sign_up():
            try:
                results.append(db.add_user(second, "ada", HASH))
            except Exception as error:
                results.append(error)

        thread = threading.Thread(target=sign_up, daemon=True)
        thread.start()
        thread.join(timeout=1)
        waited = thread.is_alive()
        getattr(first, first_ends_with)()
        thread.join(timeout=10)
        assert not thread.is_alive()
    assert waited
    assert [type(result).__name__ for result in results] == [second_gets], results


# ---------------------------------------------------------------- roles


def test_the_owner_is_admin_and_a_stranger_has_no_role(conn, shop):
    ada, bob, repo = shop
    assert db.role(conn, repo.id, ada.id) == "admin"
    assert db.role(conn, repo.id, bob.id) is None


def test_role_in_a_missing_repo_is_none(conn, shop):
    ada, _, _ = shop
    assert db.role(conn, 999_999_999, ada.id) is None


@pytest.mark.parametrize("given", ["read", "write", "admin"])
def test_set_role_adds_a_collaborator(conn, shop, given):
    _, bob, repo = shop
    db.set_role(conn, repo.id, bob.id, given)
    assert db.role(conn, repo.id, bob.id) == given


def test_set_role_changes_and_none_removes(conn, shop):
    ada, bob, repo = shop
    other = db.add_repo(conn, ada.id, "tool")
    db.set_role(conn, other.id, bob.id, "read")
    for given in ("read", "admin", "write", None):
        db.set_role(conn, repo.id, bob.id, given)
        assert db.role(conn, repo.id, bob.id) == given
    assert db.role(conn, other.id, bob.id) == "read"  # the other repo is untouched


def test_removing_a_stranger_is_harmless(conn, shop):
    _, bob, repo = shop
    db.set_role(conn, repo.id, bob.id, None)
    assert db.role(conn, repo.id, bob.id) is None


@pytest.mark.parametrize("given", ["read", "write", "admin", None])
def test_the_owners_role_cannot_be_changed(conn, shop, given):
    ada, _, repo = shop
    with pytest.raises(db.OwnerRole):
        db.set_role(conn, repo.id, ada.id, given)
    assert db.role(conn, repo.id, ada.id) == "admin"
    assert count(conn, "collaborators") == 0


# ---------------------------------------------------------------- tokens


def test_a_valid_token_names_its_user(conn, shop):
    ada, bob, _ = shop
    db.add_token(conn, ada.id, TOKEN, later(days=30))
    db.add_token(conn, bob.id, OTHER_TOKEN, later(days=30))
    assert db.user_by_token(conn, TOKEN) == ada
    assert db.user_by_token(conn, OTHER_TOKEN) == bob


@pytest.mark.parametrize("zone", [timezone.utc, timezone(timedelta(hours=5, minutes=30))])
def test_an_expired_token_is_none(conn, shop, zone):
    ada, _, _ = shop
    db.add_token(conn, ada.id, TOKEN, later(days=-1).astimezone(zone))
    assert db.user_by_token(conn, TOKEN) is None


def test_an_unknown_token_is_none(conn, shop):
    assert db.user_by_token(conn, TOKEN) is None


def test_drop_token_drops_only_that_token(conn, shop):
    ada, _, _ = shop
    db.add_token(conn, ada.id, TOKEN, later(days=30))
    db.add_token(conn, ada.id, OTHER_TOKEN, later(days=30))
    db.drop_token(conn, TOKEN)
    db.drop_token(conn, TOKEN)  # again: harmless
    assert db.user_by_token(conn, TOKEN) is None
    assert db.user_by_token(conn, OTHER_TOKEN) == ada


# ---------------------------------------------------------------- pushes


def test_add_push_records_and_the_ids_grow(conn, shop):
    ada, _, repo = shop
    pushes = [
        ("main", None, OID_A, False),  # new branch
        ("main", OID_A, OID_B, False),
        ("main", OID_B, OID_A, True),  # forced
        ("main", OID_A, None, False),  # delete
    ]
    ids = [db.add_push(conn, repo.id, ada.id, *push) for push in pushes]
    assert ids == sorted(set(ids))
    stored = conn.execute("SELECT id, branch, old, new, forced FROM pushes ORDER BY id").fetchall()
    assert stored == [(number, *push) for number, push in zip(ids, pushes)]


@pytest.mark.parametrize(
    "old, new",
    [(None, None), (OID_A, OID_A), ("xyz", OID_B), (OID_A, "b" * 39)],
    ids=["both null", "old equals new", "bad old", "short new"],
)
def test_add_push_is_refused_by_the_table(conn, shop, old, new):
    ada, _, repo = shop
    with pytest.raises(errors.CheckViolation):
        with conn.transaction():
            db.add_push(conn, repo.id, ada.id, "main", old, new, False)
    assert count(conn, "pushes") == 0


# ---------------------------------------------------------------- transactions


def test_no_function_commits(pool, conn):
    ada = db.add_user(conn, "ada", HASH)
    bob = db.add_user(conn, "bob", HASH)
    db.find_user(conn, "ada")
    db.add_token(conn, ada.id, TOKEN, later(days=1))
    db.add_token(conn, ada.id, OTHER_TOKEN, later(days=1))
    db.user_by_token(conn, TOKEN)
    db.drop_token(conn, TOKEN)
    repo = db.add_repo(conn, ada.id, "shop")
    db.find_repo(conn, "ada", "shop")
    db.set_role(conn, repo.id, bob.id, "read")
    db.set_role(conn, repo.id, bob.id, None)
    db.set_role(conn, repo.id, bob.id, "write")
    db.role(conn, repo.id, bob.id)
    db.add_push(conn, repo.id, ada.id, "main", None, OID_A, False)

    with pool.connection() as other:  # someone else sees nothing yet
        assert [count(other, table) for table in TABLES] == [0] * len(TABLES)
    conn.rollback()
    assert [count(conn, table) for table in TABLES] == [0] * len(TABLES)


def test_a_connection_block_that_raises_leaves_no_row(pool):
    with pytest.raises(RuntimeError):
        with pool.connection() as c:
            db.add_user(c, "ada", HASH)
            raise RuntimeError("something went wrong")
    with pool.connection() as c:
        assert db.find_user(c, "ada") is None


def test_a_connection_block_that_ends_normally_commits(pool):
    with pool.connection() as c:
        ada = db.add_user(c, "ada", HASH)
    with pool.connection() as c:
        assert db.find_user(c, "ada") == (ada, HASH)


# ---------------------------------------------------------------- hostile text


@pytest.mark.parametrize(
    "text",
    ["x'; DROP TABLE users; --", "%s %(name)s %", 'say "hi"', "back\\slash\\", "emoji \U0001f600"],
    ids=["sql", "percent", "quotes", "backslash", "emoji"],
)
def test_free_text_comes_back_unchanged(conn, shop, text):
    user = db.add_user(conn, text, HASH)
    repo = db.add_repo(conn, user.id, text)
    db.add_push(conn, repo.id, user.id, text, None, OID_A, False)

    assert user.name == text
    assert db.find_user(conn, text) == (user, HASH)
    assert repo.name == text
    assert db.find_repo(conn, text, text) == repo
    assert conn.execute("SELECT branch FROM pushes").fetchall() == [(text,)]
    assert [count(conn, table) for table in TABLES] == [3, 0, 2, 0, 1]
    assert db.find_user(conn, "ada")[0].name == "ada"


@pytest.mark.parametrize("bad", ["a\x00b", "a\ud800b"], ids=["NUL", "lone surrogate"])
def test_text_postgresql_cannot_hold_finds_nothing(conn, shop, bad):
    ada, _, repo = shop
    assert db.find_user(conn, bad) is None
    assert db.find_repo(conn, bad, "shop") is None
    assert db.find_repo(conn, "ada", bad) is None
    # The transaction still works, and still holds what it did before.
    assert db.find_user(conn, "ada") == (ada, HASH)
    assert db.find_repo(conn, "ada", "shop") == repo


# ---------------------------------------------------------------- hostile environment


def connection_facts(conn):
    row = conn.execute(
        "SELECT current_user, current_database(), current_setting('TimeZone'),"
        " current_setting('search_path')"
    ).fetchone()
    return (conn.info.host, conn.info.port, *row)


def test_hostile_pg_variables_change_nothing_about_a_real_connection(
    db_settings, listener, monkeypatch
):
    refused = allow_only_port(monkeypatch, db_settings.port)
    with db.connect(db_settings) as c:
        normal = connection_facts(c)
    assert normal[:5] == (
        db_settings.host, db_settings.port, db_settings.user, db_settings.name, "UTC"
    )

    set_hostile_pg(monkeypatch, listener.getsockname()[1])
    with db.connect(db_settings) as c:
        assert connection_facts(c) == normal

    set_hostile_pg(monkeypatch, listener.getsockname()[1])  # connect deleted them
    pool = db.open_pool(db_settings)
    try:
        with pool.connection() as c:
            assert connection_facts(c) == normal
    finally:
        pool.close()
    with pytest.raises(BlockingIOError):
        listener.accept()
    assert refused == []


# ---------------------------------------------------------------- the test database itself

FAILING_TEST = """
pytest_plugins = ["forge_fixtures"]

def test_fails(db_settings, conn):
    print("DATABASE", db_settings.name)
    assert False, "on purpose"
"""

FAILING_SCHEMA = """
import forge.db as db

pytest_plugins = ["forge_fixtures"]

def broken(pool):
    raise RuntimeError("on purpose")

db.create_schema = broken

def test_fails(db_settings, request):
    print("DATABASE", db_settings.name)
    request.getfixturevalue("conn")
"""


@pytest.mark.parametrize("source", [FAILING_TEST, FAILING_SCHEMA], ids=["test", "schema"])
def test_the_test_database_is_dropped_after_a_failed_run(db_settings, tmp_path, source):
    (tmp_path / "test_inner.py").write_bytes(source.encode())
    (tmp_path / "pytest.ini").write_bytes(b"[pytest]\n")
    env = child_env(db_settings)
    env["PYTHONPATH"] = str(ROOT / "tests")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-s", "-p", "no:cacheprovider",
         "-c", "pytest.ini", "--rootdir", str(tmp_path), "test_inner.py"],
        cwd=tmp_path, env=env, capture_output=True, timeout=90,
    )
    code = result.returncode  # not `result` itself: its repr holds all the output
    assert code == 1
    found = re.search(rb"DATABASE (test_[0-9a-f]+)", result.stdout)
    assert found, "the inner test printed no database name"
    name = found.group(1).decode()
    assert name != db_settings.name
    with db.connect(db_settings._replace(name="postgres"), autocommit=True) as c:
        left = c.execute("SELECT count(*) FROM pg_database WHERE datname = %s", (name,))
        assert left.fetchone()[0] == 0
