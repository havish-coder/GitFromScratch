"""`python -m runner`: ask for jobs and run them until Ctrl-C.

Invariant: one name has at most one runner on a computer, so at the start every container with
its label is a leftover and may be removed.
"""

import argparse
import contextlib
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from runner import box, work
from runner.client import Client, Rejected, Stop, Unreachable

SETTINGS = "tinyforge-runner.json"  # in the home folder
IMAGES = ["python:3.13-slim", "tinyforge/job"]
ASK_EVERY = 2  # seconds


class NotReady(Exception):
    """The runner can't start; the text is for its owner."""


def read_settings(path):
    """url, name and token. No message repeats what is in the file: it holds the token."""
    try:
        settings = json.loads(path.read_bytes())
        url, name, token = (settings[key] for key in ("url", "name", "token"))
    except FileNotFoundError:
        raise NotReady(f"{path} is missing: make it with `python -m forge add-runner`") from None
    except (OSError, ValueError, TypeError, KeyError):
        raise NotReady(f'{path} can\'t be used: it needs "url", "name" and "token"') from None
    if not all(isinstance(value, str) and value for value in (url, name, token)):
        raise NotReady(f'{path} can\'t be used: "url", "name" and "token" must be text')
    if not url.startswith(("http://", "https://")):
        raise NotReady(f'{path} can\'t be used: "url" must begin with http:// or https://')
    return url, name, token


def lock_path(name):
    """One file for each name on this computer, wherever the settings lie. A name may hold
    what a file name can't, so it is hashed."""
    digest = hashlib.sha256(name.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"tinyforge-runner-{digest}.lock"


@contextlib.contextmanager
def only_runner(path):
    """Hold an operating-system lock on `path`: it is freed however the process dies."""
    try:
        file = open(path, "ab")
    except OSError as error:
        raise NotReady(f"can't use {path}: {error}") from None
    with file:
        file.seek(0)  # everyone locks the same byte, the first
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise NotReady(f"another runner is already using {path}") from None
        yield  # closing the file frees the lock


def say(text):
    """One line. Parts of it come from a repo, so no control characters reach the terminal."""
    print("".join(c if c.isprintable() else "?" for c in text), flush=True)


def one_job(client, job, open_box):
    try:
        result = work.do(client, job, open_box)
    except Exception as error:  # the job goes back in the queue; the runner goes on
        result = f"the runner failed: {type(error).__name__}"
    say(f"job {job['id']} {job['repo']}: {result}")


def serve(client, name, images, places):
    def open_box(job, files):
        if job["image"] not in images:  # before Docker hears of it
            raise box.Refused(f'the image "{job["image"]}" isn\'t allowed on this runner')
        return box.Box(name, job, files)

    running, cleaned, problem = [], False, None
    try:
        while True:
            running = [thread for thread in running if thread.is_alive()]
            if len(running) < places and box.ready():
                try:
                    if not cleaned:  # before the first job, so nothing of ours is in use
                        box.clean_up(name)
                        cleaned = True
                    while len(running) < places and (job := client.take()):
                        running.append(threading.Thread(
                            target=one_job, args=(client, job, open_box), daemon=True))
                        running[-1].start()
                    problem = None
                except (Unreachable, Rejected, Stop, OSError, subprocess.TimeoutExpired) as error:
                    if type(error) is not problem:  # once, not every 2 s
                        problem = type(error)
                        say(f"runner: no job: {error or problem.__name__}")
            time.sleep(ASK_EVERY)
    finally:
        work.QUIT.set()  # each job closes its box and reports nothing
        for thread in running:
            thread.join(box.TIMEOUT)


def places_number(text):
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m runner", description="The TinyForge runner.")
    parser.add_argument("--jobs", type=places_number, default=1, help="jobs at the same time")
    parser.add_argument("--image", action="append",
                        help=f"an allowed image; may be repeated (default: {', '.join(IMAGES)})")
    args = parser.parse_args(argv)
    path = Path.home() / SETTINGS
    try:
        url, name, token = read_settings(path)
        with only_runner(lock_path(name)):
            say(f"runner {name}: asking {url} for jobs, Ctrl-C ends it")
            serve(Client(url, token), name, args.image or IMAGES, args.jobs)
    except NotReady as error:
        print(f"runner: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
