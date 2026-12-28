"""`python -m forge`: start the server, or `python -m forge setup` once before the first start.

Invariant: one data folder has at most one server, so start-up may delete leftover locks.
"""

import argparse
import contextlib
import msvcrt
import sys
from pathlib import Path

import uvicorn

from forge import db, pulls
from forge.app import create_app
from forge.storage import Storage
from forge.web import create_site

DATA = Path.home() / "tinyforge-data"  # outside the project: no repo is made in there


@contextlib.contextmanager
def only_server(root):
    """Hold an operating-system lock on <root>/server.lock, or raise db.NotReady.

    Unlike a lock file that merely exists, Windows frees this lock when the process dies,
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
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise db.NotReady(f"another server is already using {root}") from None
        try:
            yield
        finally:
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)


def serve(root, port):
    with only_server(root):  # first: clean_up must not run beside another server
        pool = db.open_pool(db.settings_from_env())
        try:
            db.create_schema(pool)
            storage = Storage(root)
            storage.clean_up()
            pulls.settle_all(pool, storage)
            # Not Windows' default loop (Proactor): there a client that connects and resets
            # makes `accept` fail once (WinError 64), and the server never listens again.
            # The time limit keeps Ctrl-C from waiting for a half-sent body.
            uvicorn.run(
                create_site(create_app(pool, storage), pool, storage), host="127.0.0.1", port=port,
                loop="asyncio:SelectorEventLoop", timeout_graceful_shutdown=5,
            )
        finally:
            pool.close()


def port_number(text):
    port = int(text)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("must be 1 to 65535")
    return port


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m forge", description="The Forge server.")
    parser.add_argument("command", nargs="?", choices=["setup"], help="write .env, once")
    parser.add_argument("--data", type=Path, default=DATA, help="folder for the repos (default: %(default)s)")
    parser.add_argument("--port", type=port_number, default=8000)
    args = parser.parse_args(argv)
    try:
        if args.command == "setup":
            made = db.write_env_file()
            print(f"{'wrote' if made else 'kept the existing'} {db.ENV_FILE}")
            print("next: start Docker Desktop, `docker compose up -d`, `python -m forge`")
        else:
            serve(args.data, args.port)
    except db.NotReady as error:
        print(f"forge: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
