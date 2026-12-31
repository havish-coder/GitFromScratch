"""One task from start to end: a build, or bringing an image to an environment (m8.md, 6).

Invariant: the old version stays behind the gateway until the new one has passed its smoke test,
and whatever goes wrong before the server knows of the success, the old one is back and the new
one gone. Where even that fails, or the program dies, `right.put_right` does it later.
"""

import io
import json
import subprocess
import tarfile
import tempfile
import threading
from pathlib import Path
from time import monotonic

from deployer import docker
from deployer.docker import Failed
from deployer.place import LABEL, Place
from runner.client import Rejected, Stop, Unreachable

BUILD_LIMIT = 600  # seconds
DEPLOY_LIMIT = 300
SMOKE_FOR = 30
SMOKE_EVERY = 1
BEAT_EVERY = 10
RETRY_EVERY = 5
MAX_LOG = 64 * 1024
CUT = b"[the beginning is left out]\n"


class Log:
    """The end of all output: that is where the mistakes are."""

    def __init__(self):
        self._data = bytearray()
        self._cut = False
        self._lock = threading.Lock()

    def write(self, data):
        with self._lock:
            self._data += data
            over = len(self._data) - (MAX_LOG - len(CUT))
            if over > 0:
                self._cut = True
                del self._data[:over]

    def line(self, text):
        self.write(text.encode(errors="replace") + b"\n")

    def data(self):
        with self._lock:
            return (CUT if self._cut else b"") + bytes(self._data)


class Task:
    def __init__(self, client, task, deployer, images, gateway_image):
        self.client, self.task, self.deployer = client, task, deployer
        self.images, self.gateway_image = images, gateway_image
        self.log = Log()
        self.stopped = threading.Event()  # the server said that our key doesn't count
        self.done = threading.Event()
        self.sending = threading.Lock()  # so an older log never arrives after a newer one
        build = task["stage"] == "build"
        self.end = monotonic() + (BUILD_LIMIT if build else DEPLOY_LIMIT)
        self.too_long = ("the build took more than 10 minutes" if build
                         else "the deployment took more than 5 minutes")

    def check(self):
        if self.stopped.is_set():
            raise Stop
        if monotonic() > self.end:
            raise Failed(self.too_long)

    # --- the server ------------------------------------------------------------------------

    def alive(self):
        with self.sending:
            self.client.alive(self.task, self.log.data())

    def beat(self):
        """In a thread of its own: signs of life while Docker works."""
        while not self.done.wait(BEAT_EVERY):
            try:
                self.alive()
            except Unreachable:
                pass  # the next one comes soon
            except (Stop, Rejected):
                self.stopped.set()
                return

    def insist(self, ask, check=lambda: None):
        """Ask the server until it answers."""
        while True:
            check()
            try:
                return ask()
            except Unreachable:
                self.done.wait(RETRY_EVERY)

    def report(self, state, reason=None, image=None):
        """The last log, then the result. There is no limit: an answer has to come, as only the
        server knows whether a success still counts."""
        self.insist(self.alive)
        self.insist(lambda: self.client.finish(self.task, state, reason, image))
        self.done.set()

    # --- building -----------------------------------------------------------------------------

    def build(self):
        """The new image's hash."""
        base = self.task["config"]["image"]
        if base not in self.images:  # before Docker hears of it
            raise Failed(f'the image "{base}" isn\'t allowed on this deployer')
        if not docker.image_hash(base):  # Docker would try to download it
            raise Failed(f'the image "{base}" isn\'t on this computer')
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "files.tar"
            with open(path, "w+b") as files:
                try:
                    self.insist(lambda: self.client.files(self.task, files), self.check)
                except Rejected as error:
                    raise Failed(error.reason) from None
            self.add_dockerfile(path, base)
            self.check()
            with open(path, "rb") as files:
                return self.docker_build(files)

    def add_dockerfile(self, path, base):
        """Beside work/, where the repo has no say. All files of the repo are below work/."""
        start = json.dumps(["sh", "-c", "exec " + self.task["config"]["start"]])
        text = (f"FROM {base}\nCOPY --chown=1000:1000 work /work\nWORKDIR /work\n"
                f"USER 1000:1000\nCMD {start}\n").encode()
        with tarfile.open(path, "a", encoding="utf-8", errors="surrogateescape") as tar:
            info = tarfile.TarInfo("Dockerfile")
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text))

    def docker_build(self, files):
        tag = f"tinyforge/app-{self.task['repo']}:{self.task['commit']}"
        try:
            done = docker.run(
                ["docker", "build", "--network", "none", "--progress", "plain",
                 "--provenance=false", "--label", f"{LABEL}={self.deployer}", "--tag", tag,
                 "-"],
                stdin=files, timeout=max(self.end - monotonic(), 1), write=self.log.write,
                stopped=self.stopped.is_set)
        except subprocess.TimeoutExpired:
            raise Failed(self.too_long) from None
        except OSError as error:
            raise Failed(f"Docker can't be started: {type(error).__name__}") from None
        if self.stopped.is_set():
            raise Stop
        if done.code:
            raise Failed("the build failed")
        # Asked by our tag: what the build itself reports is, with Docker's newer image store,
        # another hash than the one that images are found by.
        image = docker.image_hash(tag)
        if not image:
            raise Failed("the build failed: its image isn't there")
        return image

    # --- deploying -----------------------------------------------------------------------------

    def deploy(self):
        place = Place(self.deployer, self.task, self.task["id"], self.gateway_image, self.check)
        place.prepare()
        before = place.points_at()
        switched = False
        try:
            self.log.line("starting the new version beside the old one")
            place.start()
            self.smoke(place)
            self.insist(self.alive, self.check)  # does our key still count?
            switched = True  # before it: a switch that hangs may have happened
            place.point(place.target)
            self.log.line("switched to the new version")
            for _ in range(3):
                good, said = place.answers_outside()
                self.log.line(f"through the port: {said}")
                if not good:
                    raise Failed("no good answer through the port")
            self.report("success")
        except BaseException as error:
            back = self.undo(place, before if switched else None)
            if not switched or not isinstance(error, Failed):
                raise
            self.log.line(str(error))
            raise Failed("it failed after the switch, " + (
                "and the old version isn't back yet" if not back
                else "so the old version is back" if before
                else "and there is no old version")) from None
        place.check = lambda: None  # it has succeeded, so no limit can end it any more
        place.retire(before)

    def smoke(self, place):
        path = self.task["config"]["smoke"]
        end, last = monotonic() + SMOKE_FOR, None
        while True:
            good, said = place.answers()
            if said != last:
                self.log.line(f"{path}: {said}")
                last = said
            if good:
                return
            if place.stopped():
                raise Failed("the app stopped right away")
            if monotonic() > end:
                raise Failed(f"no good answer from {path} within 30 seconds")
            self.stopped.wait(SMOKE_EVERY)

    def undo(self, place, before):
        """The old one back, unless `before` is None, and the new one gone. Whether that
        worked; if not, the new one stays where it is until things are put right."""
        place.check = lambda: None  # also when the time is over
        try:
            if before is not None:
                place.point(before)
            self.log.write(place.last_lines())
            place.remove(place.app)
        except Failed as error:
            self.log.line(f"cleaning up: {error}")
            return False
        return True


def do(client, task, deployer, images, gateway_image):
    """Do one task and tell the server. (what happened, whether Docker is sure to be as the
    records say)"""
    this = Task(client, task, deployer, images, gateway_image)
    threading.Thread(target=this.beat, daemon=True).start()
    try:
        try:
            if task["stage"] == "build":
                this.report("success", image=this.build())
            else:
                this.deploy()
            return "success", True
        except Failed as error:
            if this.done.is_set():  # the server has the success; only the old one is still there
                return f"success, but: {error}", False
            reason = " ".join(str(error).split())[:200]
            this.log.line(reason)
            this.report("failure", reason)
            return f"failure: {reason}", False
    except Stop:
        return "stopped: it doesn't count any more", False
    except Rejected as error:
        return f"given up: {error}", False
    finally:
        this.done.set()
