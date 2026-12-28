"""The Forge database: settings, the connection pool and every SQL statement.

Invariant: no function that takes a connection commits. The caller owns the transaction, so
several calls succeed or fail together. create_schema takes the pool and does commit.
"""

import os
import re
import secrets
import socket
from collections import namedtuple
from pathlib import Path

import psycopg
from psycopg_pool import ConnectionPool

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
SCHEMA_FILE = Path(__file__).with_name("schema.sql")
SCHEMA_LOCK = 0x74666F726765  # any fixed number: everyone creating the schema waits on it
# NAME=value with nothing that Docker Compose would change: printable ASCII but space " # $ '
ENV_LINE = r"[A-Za-z_][A-Za-z0-9_]*=[!%-&(-~]*"

User = namedtuple("User", "id name")
Repo = namedtuple("Repo", "id owner name")


class Settings(namedtuple("Settings", "host port name user password")):
    """Where the database is. Printing it never shows the password."""

    __slots__ = ()

    def __repr__(self):
        return (
            f"Settings(host={self.host!r}, port={self.port!r}, name={self.name!r}, "
            f"user={self.user!r}, password='***')"
        )


class NotReady(Exception):
    """The server can't start. The text says what to do and never holds the password."""


class Taken(Exception):
    """The name is in use. The transaction is still good."""


class OwnerRole(Exception):
    """The owner of a repo is its admin, and that can't be changed."""


# --- settings ------------------------------------------------------------------


def _env_file():
    """The NAME=value lines of .env, or nothing if there is no such file.

    Compose reads the same file, so a line the two might read differently is refused.
    """
    try:
        text = ENV_FILE.read_bytes().decode("utf-8-sig")  # Notepad may add a BOM
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError):
        raise NotReady(f"can't read {ENV_FILE}: save it as a UTF-8 text file") from None
    values = {}
    # Only "\n" ends a line, as for Compose: splitlines() would also split at a form feed.
    for number, line in enumerate(text.split("\n"), 1):
        line = line.removesuffix("\r")
        if not line.strip() or line.strip().startswith("#"):
            continue
        if not re.fullmatch(ENV_LINE, line):  # the line may hold the password: not shown
            raise NotReady(
                f"{ENV_FILE}, line {number}: write it as NAME=value, "
                "without spaces, quotes, # or $"
            )
        name, _, value = line.partition("=")
        values[name] = value
    return values


def settings_from_env():
    """Each setting from the environment, else .env, else the default. Empty is not set."""
    file = _env_file()

    def setting(name, default=""):
        key = "FORGE_DB_" + name
        return os.environ.get(key) or file.get(key) or default

    password = setting("PASSWORD")
    if not password:
        hint = "no database password: run `python -m forge setup`"
        if ENV_FILE.exists():
            hint += f", or add a line FORGE_DB_PASSWORD=... to {ENV_FILE} (setup keeps it as is)"
        raise NotReady(hint)
    return Settings(
        setting("HOST", "127.0.0.1"),
        _port(setting("PORT", "5434")),
        setting("NAME", "tinyforge"),
        setting("USER", "tinyforge"),
        password,
    )


def _port(value):
    try:
        port = int(value)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise NotReady(f"FORGE_DB_PORT must be a number from 1 to 65535, not {value!r}")
    return port


def write_env_file():
    """Create .env with a random password. An existing file is never changed.

    The database volume keeps the password it was made with, so a new one would lock us out.
    """
    line = f"FORGE_DB_PASSWORD={secrets.token_urlsafe(32)}\n".encode()
    try:
        with open(ENV_FILE, "xb") as file:  # x: fails if the file exists
            file.write(line)
    except FileExistsError:
        return False
    except OSError as error:
        raise NotReady(f"can't write {ENV_FILE}: {error.strerror}") from None
    return True


# --- connecting ----------------------------------------------------------------


def _unreachable(settings, reason):
    reason = str(reason).replace(settings.password, "***")
    return NotReady(
        f"can't reach the database at {settings.host}:{settings.port}: {reason}\n"
        "start Docker Desktop, then `docker compose up -d`"
    )


def _arguments(settings):
    """What libpq is given. Nothing is left for it to take from somewhere else.

    Port 5432 is another PostgreSQL on this computer. An empty password would make libpq
    look in its password file. Both are refused before the network is touched.
    """
    port = _port(settings.port)
    if port == 5432:
        raise NotReady("port 5432 belongs to another PostgreSQL: set FORGE_DB_PORT (5434)")
    if not settings.password:
        raise NotReady("no database password: run `python -m forge setup`")
    for name in list(os.environ):
        if name.upper().startswith("PG"):  # PGHOSTADDR, PGSERVICE, PGOPTIONS, ...
            del os.environ[name]
    try:
        address = socket.gethostbyname(settings.host)  # IPv4
    except (OSError, TypeError, ValueError) as error:  # the last two: NUL, a bad label
        address, reason = None, str(error)
    if address is None:  # raised out here, as in connect
        raise _unreachable(settings, reason)
    return {
        "host": settings.host,
        "hostaddr": address,
        "port": port,
        "user": settings.user,
        "password": settings.password,
        "dbname": settings.name,
        "sslmode": "disable",
        "connect_timeout": 5,
        "options": "-c timezone=UTC",
    }


def connect(settings, **extra):
    """One new connection, or NotReady."""
    arguments = _arguments(settings)
    try:
        return psycopg.connect(**arguments, **extra)
    except psycopg.Error as error:
        reason = str(error)
    # Outside the except block: inside, the driver's error would stay on ours as
    # __context__, and it can hold the password.
    raise _unreachable(settings, reason)


def open_pool(settings):
    """A pool of connections that is known to work when this returns."""
    connect(settings).close()  # a clear reason now; the pool would only say "timeout"
    pool = ConnectionPool(
        kwargs=_arguments(settings),
        min_size=1,
        max_size=10,
        timeout=5,
        check=ConnectionPool.check_connection,  # replace a connection that has died
        open=False,
    )
    try:
        pool.open(wait=True, timeout=10)
        return pool
    except psycopg.Error as error:
        reason = str(error)
    pool.close()
    raise _unreachable(settings, reason)  # outside the except block, as in connect


def create_schema(pool):
    """Create the missing tables, in one transaction, one process at a time.

    IF NOT EXISTS alone is not enough: two processes can both see "not there" and then
    collide. The advisory lock makes the second wait until the first has committed.
    """
    schema = SCHEMA_FILE.read_bytes()
    with pool.connection() as conn:  # commits when the block ends
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK,))
        conn.execute(schema)  # no parameters, so it may hold several statements


# --- users and tokens ----------------------------------------------------------


def _storable(text):
    """PostgreSQL text holds neither NUL nor a lone surrogate, so no row can match such."""
    return "\x00" not in text and not any("\ud800" <= char <= "\udfff" for char in text)


def add_user(conn, name, password_hash):
    """The new User. Waits for a sign-up of the same name that hasn't committed yet."""
    row = conn.execute(
        "INSERT INTO users (name, password_hash) VALUES (%s, %s)"
        " ON CONFLICT (name) DO NOTHING RETURNING id",
        (name, password_hash),
    ).fetchone()
    if row is None:
        raise Taken(name)
    return User(row[0], name)


def find_user(conn, name):
    """(User, password_hash), or None."""
    if not _storable(name):
        return None
    row = conn.execute(
        "SELECT id, name, password_hash FROM users WHERE name = %s", (name,)
    ).fetchone()
    return None if row is None else (User(row[0], row[1]), row[2])


def add_token(conn, user_id, token_hash, expires):
    conn.execute(
        "INSERT INTO tokens (hash, user_id, expires) VALUES (%s, %s, %s)",
        (token_hash, user_id, expires),
    )


def user_by_token(conn, token_hash):
    """The User of a token that hasn't expired, or None."""
    row = conn.execute(
        "SELECT users.id, users.name FROM tokens JOIN users ON users.id = tokens.user_id"
        " WHERE tokens.hash = %s AND tokens.expires > now()",
        (token_hash,),
    ).fetchone()
    return None if row is None else User(*row)


def drop_token(conn, token_hash):
    conn.execute("DELETE FROM tokens WHERE hash = %s", (token_hash,))


# --- repos, roles and pushes ---------------------------------------------------


def add_repo(conn, owner_id, name):
    """The new Repo, or Taken if this owner has one of that name."""
    row = conn.execute(
        "INSERT INTO repos (owner_id, name) VALUES (%s, %s)"
        " ON CONFLICT (owner_id, name) DO NOTHING RETURNING id",
        (owner_id, name),
    ).fetchone()
    if row is None:
        raise Taken(name)
    owner = conn.execute("SELECT name FROM users WHERE id = %s", (owner_id,)).fetchone()
    return Repo(row[0], owner[0], name)


def find_repo(conn, owner, name):
    """The Repo at owner/name, or None."""
    if not (_storable(owner) and _storable(name)):
        return None
    row = conn.execute(
        "SELECT repos.id, users.name, repos.name"
        " FROM repos JOIN users ON users.id = repos.owner_id"
        " WHERE users.name = %s AND repos.name = %s",
        (owner, name),
    ).fetchone()
    return None if row is None else Repo(*row)


def role(conn, repo_id, user_id):
    """ "admin", "write", "read" or None. The owner is admin."""
    row = conn.execute(
        "SELECT CASE WHEN repos.owner_id = %(user)s THEN 'admin' ELSE collaborators.role END"
        " FROM repos LEFT JOIN collaborators"
        "   ON collaborators.repo_id = repos.id AND collaborators.user_id = %(user)s"
        " WHERE repos.id = %(repo)s",
        {"repo": repo_id, "user": user_id},
    ).fetchone()
    return None if row is None else row[0]


def set_role(conn, repo_id, user_id, role):
    """Give the user this role, or with None take theirs away. Never the owner's."""
    owner = conn.execute("SELECT owner_id FROM repos WHERE id = %s", (repo_id,)).fetchone()
    if owner is not None and owner[0] == user_id:  # an owner never changes, so no race
        raise OwnerRole()
    if role is None:
        conn.execute(
            "DELETE FROM collaborators WHERE repo_id = %s AND user_id = %s",
            (repo_id, user_id),
        )
    else:
        conn.execute(
            "INSERT INTO collaborators (repo_id, user_id, role) VALUES (%s, %s, %s)"
            " ON CONFLICT (repo_id, user_id) DO UPDATE SET role = EXCLUDED.role",
            (repo_id, user_id, role),
        )


def add_push(conn, repo_id, user_id, branch, old, new, forced):
    """Log a push and return its id. Unless the branch is deleted, the engine hears of it in
    the same transaction."""
    if new is not None:
        from forge import jobs_db  # here, as jobs_db.py imports this module

        jobs_db.add_event(conn, repo_id, user_id, "push", branch, new)
    return conn.execute(
        "INSERT INTO pushes (repo_id, user_id, branch, old, new, forced)"
        " VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (repo_id, user_id, branch, old, new, forced),
    ).fetchone()[0]
