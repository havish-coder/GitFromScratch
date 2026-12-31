"""Every command of the deployer goes through `run`, and none runs without a time limit."""

import os
import signal
import subprocess
import threading
import time
from collections import namedtuple

from runner.box import APART

TIMEOUT = 60  # seconds for every command but the build
DAEMON = "Error response from daemon:"

Done = namedtuple("Done", "code out err")


class Failed(Exception):
    """A step didn't work. The text is the reason that people read."""


def run(argv, stdin=None, timeout=TIMEOUT, write=None, stopped=None):
    """Run a program without a shell. With `write`, its output goes there as it comes.

    TimeoutExpired after `timeout` seconds; `stopped()` ends it early. Its children are ended
    too: `docker build` is one, and it would hold the output open.
    """
    process = subprocess.Popen(
        argv, stdin=stdin or subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if write else subprocess.PIPE, **APART)
    if write is None:
        try:
            out, err = process.communicate(timeout=timeout)
        except BaseException:
            _end(process)
            process.communicate()
            raise
        return Done(process.returncode, out, err)

    end, late = time.monotonic() + timeout, threading.Event()

    def watch():
        while process.poll() is None:
            if time.monotonic() > end:
                late.set()
            if late.is_set() or (stopped and stopped()):
                _end(process)
                return
            time.sleep(0.05)

    with process:
        threading.Thread(target=watch, daemon=True).start()
        try:
            while data := process.stdout.read1(65536):
                write(data)
            code = process.wait()
        except BaseException:
            _end(process)
            raise
    if late.is_set():
        raise subprocess.TimeoutExpired(argv, timeout)
    return Done(code, b"", b"")


def _end(process):
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.kill()  # does nothing once it has ended


def call(*args, check=True, **more):
    """One docker command. Failed if Docker says no (unless check=False), hangs or is missing."""
    try:
        done = run(["docker", *args], **more)
    except subprocess.TimeoutExpired:
        raise Failed(f"Docker didn't answer within {TIMEOUT} seconds") from None
    except OSError as error:
        raise Failed(f"Docker can't be started: {type(error).__name__}") from None
    if check and done.code:
        said = done.err.decode(errors="replace").strip().splitlines() or [str(done.code)]
        # `start` says after it only which container it was.
        said = [line for line in said if line.startswith(DAEMON)] or said[-1:]
        raise Failed(f"Docker refused: {said[0].removeprefix(DAEMON).strip()}")
    return done


def lines(*args):
    return call(*args).out.decode(errors="replace").splitlines()


def ready():
    try:
        return call("version", "--format", "{{.Server.Version}}", check=False).code == 0
    except Failed:
        return False


def image_hash(image):
    """The hash of an image that is on this computer, or None. Never downloads anything."""
    done = call("image", "inspect", "--format", "{{.Id}}", "--", image, check=False)
    return None if done.code else done.out.decode().strip()
