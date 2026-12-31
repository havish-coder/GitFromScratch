"""`python -m deployer`: ask for deployments and do them, one at a time, until Ctrl-C.

Invariant: before the first task, and after one that didn't end well, Docker is brought in line
with the server's records. So a task always begins from a known state.
"""

import argparse
import contextlib
import sys
import tempfile
import time
from pathlib import Path

from deployer import docker, right, work
from deployer.client import Client
from runner.__main__ import IMAGES, NotReady, only_runner, read_settings, say
from runner.client import Rejected, Stop, Unreachable

SETTINGS = "tinyforge-deployer.json"  # in the home folder
LOCK = "tinyforge-deployer.lock"  # in the temp folder: one deployer for each computer
GATEWAY = "python:3.13-slim"
ASK_EVERY = 2  # seconds
QUIET = 60  # seconds without a task until things are looked at again


@contextlib.contextmanager
def only_deployer():
    path = Path(tempfile.gettempdir()) / LOCK
    lock = only_runner(path)
    try:
        lock.__enter__()
    except NotReady:
        raise NotReady(f"another deployer is already using {path}") from None
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


def one_task(client, task, name, images, gateway_image):
    """Whether Docker is sure to be as the records say."""
    try:
        result, clean = work.do(client, task, name, images, gateway_image)
    except Exception as error:  # the server hands it out again; the deployer goes on
        result, clean = f"the deployer failed: {type(error).__name__}", False
    say(f"{task.get('name')} {task.get('stage')} {str(task.get('commit'))[:7]}: {result}")
    return clean


def serve(client, name, images, gateway_image):
    clean, looked, said, problems = False, 0, [], []

    def tell(problems):
        for problem in problems:  # once, not every time
            if problem not in said:
                say(f"deployer: {problem}")
        said[:] = problems

    while True:
        try:
            if not docker.ready():
                clean = False  # who knows what is left when it comes back
                tell(["waiting for Docker"])
            else:
                if not clean or time.monotonic() - looked >= QUIET:
                    problems = right.put_right(name, client.state(), gateway_image)
                    clean, looked = True, time.monotonic()
                task = client.take()
                tell(problems)
                if task:
                    clean = one_task(client, task, name, images, gateway_image)
                    looked = time.monotonic()
                    continue
        except (Unreachable, Rejected, Stop, docker.Failed) as error:
            tell([str(error) or type(error).__name__])
        time.sleep(ASK_EVERY)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m deployer",
                                     description="The TinyForge deployer.")
    parser.add_argument("--image", action="append",
                        help="an allowed base image; may be repeated"
                             f" (default: {', '.join(IMAGES)})")
    parser.add_argument("--gateway", default=GATEWAY,
                        help="the image of the gateways, with Python in it (default: %(default)s)")
    args = parser.parse_args(argv)
    path = Path.home() / SETTINGS
    try:
        if not path.exists():
            raise NotReady(f"{path} is missing: make it with `python -m forge add-deployer`")
        url, name, token = read_settings(path)
        with only_deployer():
            say(f"deployer {name}: asking {url} for deployments, Ctrl-C ends it")
            serve(Client(url, token), name, args.image or IMAGES, args.gateway)
    except NotReady as error:
        print(f"deployer: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
