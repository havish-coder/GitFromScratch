"""Fixtures for the Forge database (a test file writes `pytest_plugins = ["forge_fixtures"]`).

`forge` is imported inside the fixtures, so that importing this file never breaks other tests.
"""

import secrets

import pytest

START_HINT = "start Docker Desktop, then `docker compose up -d`"


@pytest.fixture(scope="session")
def db_settings():
    """Settings for a new, empty database in our container. It is dropped after the run."""
    import psycopg

    from forge import db

    name = "test_" + secrets.token_hex(8)
    reason = None
    try:
        server = db.settings_from_env()._replace(name="postgres")
        with db.connect(server, autocommit=True) as conn:
            conn.execute(f'CREATE DATABASE "{name}"')
    except (db.NotReady, psycopg.Error) as error:
        reason = str(error)
    if reason:  # outside the except block, so the message is shown once
        pytest.fail(f"no database: {START_HINT}\n{reason}", pytrace=False)
    try:
        yield server._replace(name=name)
    finally:
        with db.connect(server, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(scope="session")
def _session_pool(db_settings):
    from forge import db

    pool = db.open_pool(db_settings)
    try:
        db.create_schema(pool)
        yield pool
    finally:
        pool.close()


@pytest.fixture
def pool(_session_pool):
    """The run's pool, with every table empty. For tests that commit."""
    # No RESTART IDENTITY: an id is never given twice.
    with _session_pool.connection() as connection:
        connection.execute("SET LOCAL lock_timeout = '10s'")  # fail instead of hanging
        connection.execute("TRUNCATE users, tokens, repos, collaborators, pushes CASCADE")
    return _session_pool


@pytest.fixture
def conn(pool):
    """One connection. Whatever the test did on it is rolled back."""
    with pool.connection() as connection:
        yield connection
        connection.rollback()  # without this, leaving the block would commit


# --- the server (added by the Server team) --------------------------------------

import contextlib  # noqa: E402
import http.client  # noqa: E402
import json  # noqa: E402
import socket  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402

PASSWORD = "correct horse"


class Reply:
    def __init__(self, status, headers, body):
        self.status, self.headers, self.body = status, headers, body
        self.json = None
        if body and headers.get("content-type", "").startswith("application/json"):
            self.json = json.loads(body)


class Server:
    """A running Forge: its port, its storage, its pool, and a small client."""

    def __init__(self, port, storage, pool, root):
        self.port, self.storage, self.pool, self.root = port, storage, pool, root

    def connect(self):
        return http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)

    def request(self, method, path, json=None, body=None, token=None, headers=None):
        """`body` is bytes, or an iterator of bytes, which is sent chunked."""
        headers = dict(headers or {})
        if json is not None:
            body = _json.dumps(json).encode()
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        connection = self.connect()
        try:
            connection.request(method, path, body=body, headers=headers)
            answer = connection.getresponse()
            found = {name.lower(): value for name, value in answer.getheaders()}
            return Reply(answer.status, found, answer.read())
        finally:
            connection.close()


_json = json  # `request` has a parameter of that name


@contextlib.contextmanager
def _serving(app):
    """The app under uvicorn in a thread, on a port that is ours before it starts."""
    import uvicorn

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            loop="asyncio:SelectorEventLoop",  # as `python -m forge` (see test_forge_main.py)
            log_config=None,
            log_level="warning",
            timeout_graceful_shutdown=2,
        )
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        end = time.monotonic() + 10
        while not server.started:
            assert thread.is_alive() and time.monotonic() < end, "the server did not start"
            time.sleep(0.005)
        yield sock.getsockname()[1]
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()
        assert not thread.is_alive(), "the server did not stop"


@pytest.fixture
def make_server(pool, tmp_path):
    """Call it for a running server; patch limits first. `use` replaces the pool."""
    with contextlib.ExitStack() as running:

        def make(use=None):
            from forge.app import create_app
            from forge.storage import Storage

            root = tmp_path / "data"
            root.mkdir(exist_ok=True)
            storage, chosen = Storage(root), use or pool
            port = running.enter_context(_serving(create_app(chosen, storage)))
            return Server(port, storage, chosen, root)

        yield make


@pytest.fixture
def server(make_server):
    return make_server()


@pytest.fixture(scope="session")
def password_hash():
    """One scrypt hash of PASSWORD for the run: making one takes about 0.3 s."""
    from forge import auth

    return auth.hash_password(PASSWORD)


@pytest.fixture
def account(pool, password_hash):
    """account("ada") is a new login token of ada, who is created if need be."""
    from forge import auth, db

    def make(name, expired=False):
        with pool.connection() as connection:
            found = db.find_user(connection, name)
            user = found[0] if found else db.add_user(connection, name, password_hash)
            token = secrets.token_urlsafe(32)
            expires = datetime.now(timezone.utc) + timedelta(days=-1 if expired else 30)
            db.add_token(connection, user.id, auth._token_hash(token), expires)
        return token

    return make


@pytest.fixture
def pushes(pool):
    """pushes() is the push log, oldest first: (user, branch, old, new, forced)."""

    def rows():
        with pool.connection() as connection:
            found = connection.execute(
                "SELECT users.name, branch, old, new, forced FROM pushes"
                " JOIN users ON users.id = pushes.user_id ORDER BY pushes.id"
            ).fetchall()
        return [tuple(row) for row in found]

    return rows


@pytest.fixture
def small_pool(pool, db_settings):
    """A pool with ONE connection, on the same (emptied) database."""
    from psycopg_pool import ConnectionPool

    from forge import db

    one = ConnectionPool(
        kwargs=db._arguments(db_settings), min_size=1, max_size=1, timeout=2, open=False
    )
    one.open(wait=True, timeout=10)
    yield one
    one.close()


class Shop:
    """The repo ada/shop on a running server, and a local repo to push from."""

    path = "/api/repos/ada/shop"

    def __init__(self, server, account, work):
        from forge import db
        from tgit.repo import init

        self.server, self.account = server, account
        self.ada = account("ada")
        made = server.request("POST", "/api/repos", json={"name": "shop"}, token=self.ada)
        assert made.status == 201, made.body
        with server.pool.connection() as connection:
            self.id = db.find_repo(connection, "ada", "shop").id
        self.folder = server.root / "repos" / str(self.id)
        self.local = init(work)

    def member(self, name, role):
        """A token of `name`, who gets this role (None: a stranger)."""
        from forge import db

        token = self.account(name)
        if role and name != "ada":
            with self.server.pool.connection() as connection:
                db.set_role(connection, self.id, db.find_user(connection, name)[0].id, role)
        return token

    def commit(self, files, *parents, message="m"):
        from tgit import objects

        stored = {p.encode(): objects.write_object(self.local, "blob", d) for p, d in files.items()}
        lines = [f"tree {objects.write_tree(self.local, stored)}"]
        lines += [f"parent {parent}" for parent in parents]
        who = "Ada <ada@example.com> 1700000000 +0000"
        lines += [f"author {who}", f"committer {who}", "", message, ""]
        return objects.write_object(self.local, "commit", "\n".join(lines).encode())

    def body(self, new, old=None, branch="main", force=False):
        """The body of a push: the JSON line, then the objects unless it is a delete."""
        from tgit import transfer

        line = _json.dumps({"branch": branch, "old": old, "new": new, "force": force})
        if new is None:
            return line.encode() + b"\n"
        oids = transfer.missing(self.local, [new], [old] if old else [])
        return line.encode() + b"\n" + b"".join(transfer.pack(self.local, oids))

    def push(self, new, old=None, branch="main", force=False, token=None):
        body = self.body(new, old, branch, force)
        return self.server.request("POST", self.path + "/push", body=body, token=token or self.ada)

    def branches(self):
        reply = self.server.request("GET", self.path + "/refs", token=self.ada)
        assert reply.status == 200, reply.body
        return reply.json["branches"]


@pytest.fixture
def shop(server, account, tmp_path):
    return Shop(server, account, tmp_path / "work")


@pytest.fixture
def make_shop(account, tmp_path):
    """For a server that had to be made first."""
    return lambda server: Shop(server, account, tmp_path / "work")


@pytest.fixture
def make_site(pool, tmp_path):
    """Like `make_server`, with the web pages around the API."""
    with contextlib.ExitStack() as running:

        def make(use=None):
            from forge.app import create_app
            from forge.storage import Storage
            from forge.web import create_site

            root = tmp_path / "data"
            root.mkdir(exist_ok=True)
            storage, chosen = Storage(root), use or pool
            app = create_site(create_app(chosen, storage), chosen, storage)
            return Server(running.enter_context(_serving(app)), storage, chosen, root)

        yield make


@pytest.fixture
def site(make_site):
    return make_site()
