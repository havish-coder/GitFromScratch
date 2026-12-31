"""`python -m forge`: start the server. `setup` once before the first start, `add-runner`
for each new runner and `add-deployer` for each new deployer.

Invariant: one data folder has at most one server, so start-up may delete leftover locks.
"""

import argparse
import contextlib
import json
import os
import secrets
import sys
import threading
from pathlib import Path

import psycopg
import uvicorn

from forge import auth, db, deploys_db, jobs_db, pulls
from forge.app import create_app
from forge.engine import Engine
from forge.storage import Storage
from forge.web import create_site

DATA = Path.home() / "tinyforge-data"  # outside the project: no repo is made in there
ADD = {  # which program: how the database learns its token. The file is in the home folder.
    "runner": jobs_db.add_runner,
    "deployer": deploys_db.add_deployer,
}


if os.name == "nt":
    import msvcrt

    def _lock(file):
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock(file):
        msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)
else:  # GitHub's Linux machine, which runs the tests with containers
    import fcntl

    def _lock(file):
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(file):
        fcntl.flock(file, fcntl.LOCK_UN)


@contextlib.contextmanager
def only_server(root):
    """Hold an operating-system lock on <root>/server.lock, or raise db.NotReady.

    Unlike a lock file that merely exists, the system frees this lock when the process dies,
    however it dies. The file itself stays.
    """
    root = Path(root)
    try:
        root.mkdir(parents=True, exist_ok=True)
        file = open(root / "server.lock", "ab")
    except OSError as error:  # not around the block: the server's own errors are not these
        raise db.NotReady(f"can't use the data folder {root}: {error}") from None
    with file:
        file.seek(0)  # everyone locks the same byte, the first
        try:
            _lock(file)
        except OSError:
            raise db.NotReady(f"another server is already using {root}") from None
        try:
            yield
        finally:
            file.seek(0)
            _unlock(file)


def serve(root, port):
    with only_server(root):  # first: clean_up must not run beside another server
        pool = db.open_pool(db.settings_from_env())
        try:
            db.create_schema(pool)
            storage = Storage(root)
            storage.clean_up()
            pulls.settle_all(pool, storage)
            stop = threading.Event()
            engine = threading.Thread(target=Engine(pool, storage).run, args=(stop,), daemon=True)
            engine.start()
            # Not Windows' default loop (Proactor): there a client that connects and resets
            # makes `accept` fail once (WinError 64), and the server never listens again.
            # The time limit keeps Ctrl-C from waiting for a half-sent body.
            try:
                uvicorn.run(
                    create_site(create_app(pool, storage), pool, storage), host="127.0.0.1",
                    port=port, loop="asyncio:SelectorEventLoop", timeout_graceful_shutdown=5,
                )
            finally:
                stop.set()
                engine.join(2)  # a daemon: one that waits for the database doesn't hold us up
        finally:
            pool.close()


def add_program(kind, name, url):
    """Give the runner or deployer `name` a new token: its hash to the database, itself to
    the file.

    A file of another name or server is refused before anything changes. The file is
    written inside the transaction, so if that fails the old token stays good.
    """
    path = Path.home() / f"tinyforge-{kind}.json"
    if path.exists():
        try:
            old = json.loads(path.read_bytes())
            same = (old["name"], old["url"]) == (name, url)
        except (OSError, ValueError, KeyError, TypeError):
            same = False
        if not same:
            raise db.NotReady(f"{path} is for another {kind} or address: move it away first")
    token = secrets.token_urlsafe(32)
    written = json.dumps({"url": url, "name": name, "token": token}).encode()
    try:
        with db.connect(db.settings_from_env()) as conn:  # commits when the block ends
            ADD[kind](conn, name, auth._token_hash(token))
            beside = path.with_name(path.name + ".new")
            beside.write_bytes(written)
            os.replace(beside, path)
    except psycopg.errors.UndefinedTable:
        raise db.NotReady("the database has no tables yet: start `python -m forge` once") from None
    except psycopg.Error as error:  # its text may repeat the row
        raise db.NotReady(f"the database refused: {type(error).__name__}") from None
    except OSError as error:
        raise db.NotReady(f"can't write {path}: {error.strerror}") from None
    print(f"wrote {path} for the {kind} {name}")


def port_number(text):
    port = int(text)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("must be 1 to 65535")
    return port


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m forge", description="The Forge server.")
    parser.add_argument(
        "command", nargs="?", choices=["setup", *(f"add-{kind}" for kind in ADD)],
        help="setup: write .env, once. add-...: make its token and file")
    parser.add_argument("name", nargs="?", help="of the runner or deployer, for add-...")
    parser.add_argument("--url", help="of the server, for add-...")
    parser.add_argument("--data", type=Path, default=DATA, help="folder for the repos (default: %(default)s)")
    parser.add_argument("--port", type=port_number, default=8000)
    args = parser.parse_args(argv)
    adds = (args.command or "").startswith("add-")
    if adds and not (args.name and args.url):
        parser.error(f"{args.command} needs a name and --url")
    if not adds and (args.name or args.url):
        parser.error("a name and --url are only for add-runner and add-deployer")
    try:
        if args.command == "setup":
            made = db.write_env_file()
            print(f"{'wrote' if made else 'kept the existing'} {db.ENV_FILE}")
            print("next: start Docker Desktop, `docker compose up -d`, `python -m forge`")
        elif adds:
            add_program(args.command.removeprefix("add-"), args.name, args.url)
        else:
            serve(args.data, args.port)
    except db.NotReady as error:
        print(f"forge: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
