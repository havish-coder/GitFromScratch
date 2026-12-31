"""One environment of one repo on this computer: a closed network, a gateway that holds the
port, and the app's container behind it (m8.md, section 6).

Invariant: everything made here has our label, and nothing without it is ever changed. A
container's name holds the number of its deployment, so a second try finds what the first left.
"""

import hashlib
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from deployer import docker, gateway
from deployer.docker import Failed

ADDRESS = "127.0.0.2"  # not 127.0.0.1: there a browser would send the Forge login along
LABEL = "tinyforge.deployer"
SCRIPT = Path(gateway.__file__).read_text(encoding="utf-8")
GATEWAY_WAIT = 10  # seconds until it listens
LAST_LINES = "100"

# GET a path, exit code 0 for a 200. Ends after 8 s, however slowly an answer drips in.
SMOKE = """
import http.client, os, sys, threading
timer = threading.Timer(8, lambda: os._exit(1))
timer.daemon = True
timer.start()
try:
    connection = http.client.HTTPConnection(sys.argv[1], int(sys.argv[2]), timeout=5)
    connection.request("GET", sys.argv[3])
    status = connection.getresponse().status
except Exception as error:
    print("no answer:", type(error).__name__)
    sys.exit(1)
print("status", status)
sys.exit(status != 200)
"""
LISTENS = "import socket, sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), 5)"

LIMITS = ["--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", "1000:1000",
          "--init", "--restart", "unless-stopped", "--log-driver", "json-file",
          "--log-opt", "max-size=10m", "--pull", "never"]


def containers(deployer):
    """{name: state} of all containers of this deployer."""
    found = docker.lines("ps", "-a", "--filter", f"label={LABEL}={deployer}",
                         "--format", "{{.Names}} {{.State}}")
    return dict(line.split(" ", 1) for line in found)


def networks(deployer):
    return docker.lines("network", "ls", "--filter", f"label={LABEL}={deployer}",
                        "--format", "{{.Name}}")


class Place:
    """`one` is a task, or an entry of the server's state with its deployment's number."""

    def __init__(self, deployer, one, number, gateway_image, check=lambda: None):
        self.deployer, self.gateway_image = deployer, gateway_image
        self.stage, self.commit, self.image = one["stage"], one["commit"], one["image"]
        self.config, self.port = one["config"], one["port"]
        self.check = check  # called before every step: may it still go on?
        where = f"{one['repo']}-{self.stage}"
        self.network = f"tinyforge-net-{where}"
        self.gateway = f"tinyforge-gateway-{where}"
        self.app = f"tinyforge-app-{where}-{number}"
        self.target = f"{self.app} {self.config['port']}"  # what the gateway has to point at

    def call(self, *args, **more):
        self.check()
        return docker.call(*args, **more)

    def _label(self):
        return ["--label", f"{LABEL}={self.deployer}"]

    # --- the network and the gateway ---------------------------------------------------

    def prepare(self):
        """The closed network and the gateway are there. A gateway that is as it should be is
        never touched: it is what holds the port."""
        if self.network not in networks(self.deployer):
            self.call("network", "create", "--internal", *self._label(), self.network)
        state = containers(self.deployer).get(self.gateway)
        digest = hashlib.sha256(
            f"{self.gateway_image} {self.port} {SCRIPT}".encode()).hexdigest()[:16]
        if state == "running" and self._gateway_digest() == digest:
            return
        self.remove(self.gateway)
        if not docker.image_hash(self.gateway_image):
            raise Failed(f'the image "{self.gateway_image}" for the gateway '
                         "isn't on this computer")
        self.call(
            "create", "--name", self.gateway, *self._label(),
            "--label", f"tinyforge.gateway={digest}", *LIMITS, "--memory", "128m",
            "--memory-swap", "128m", "--pids-limit", "128", "--network", "bridge",
            "--publish", f"{ADDRESS}:{self.port}:{gateway.PORT}",
            "--", self.gateway_image, "python", "-c", SCRIPT)
        # Before the start: so a gateway that runs is always in both networks.
        self.call("network", "connect", self.network, self.gateway)
        try:
            self.call("start", self.gateway)
        except Failed as error:
            raise Failed(self._why_no_port(str(error))) from None
        end = time.monotonic() + GATEWAY_WAIT
        while self.call("exec", self.gateway, "python", "-c", LISTENS, "127.0.0.1",
                        str(gateway.PORT), "", check=False).code:
            if time.monotonic() > end:
                raise Failed("the gateway didn't start")
            time.sleep(0.2)

    def _gateway_digest(self):
        form = '{{index .Config.Labels "tinyforge.gateway"}}'
        return self.call("inspect", "--format", form, self.gateway).out.decode().strip()

    def _why_no_port(self, said):
        text = said.lower()
        if "assign requested address" in text:
            return f"this computer has no address {ADDRESS}: on a Mac, first run " \
                   f"`sudo ifconfig lo0 alias {ADDRESS}`"
        taken = ("already allocated", "already in use", "only one usage", "not available")
        return f"the port {self.port} is taken" if any(t in text for t in taken) else said

    def points_at(self):
        """What the gateway's file says, or "" if there is none yet. If Docker can't say, that
        is Failed: taking it for "none" would forget the old version."""
        done = self.call("exec", self.gateway, "sh", "-c",
                         f"if [ -e {gateway.TARGET} ]; then cat {gateway.TARGET}; fi")
        return done.out.decode().strip()

    def point(self, target):
        """The switch. A rename, so that no connection reads half a name."""
        self.call("exec", self.gateway, "sh", "-c",
                  f'printf %s "$1" > {gateway.TARGET}.new && '
                  f"mv {gateway.TARGET}.new {gateway.TARGET}", "sh", target)

    # --- the app -------------------------------------------------------------------------

    def start(self):
        """The app's container, in the closed network only."""
        self.remove(self.app)
        if not docker.image_hash(self.image):
            raise Failed("the image of this release isn't on this computer any more")
        env = {"HOME": "/tmp", "PYTHONUNBUFFERED": "1",
               **self.config.get("settings", {}).get(self.stage, {}),
               "PORT": self.config["port"], "TINYFORGE_ENV": self.stage,
               "TINYFORGE_COMMIT": self.commit}
        # A file, because all settings together can be longer than a command line may be.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "env"
            path.write_bytes("".join(f"{k}={v}\n" for k, v in env.items()).encode())
            self.call(
                "create", "--name", self.app, *self._label(), *LIMITS, "--memory", "512m",
                "--memory-swap", "512m", "--cpus", "1", "--pids-limit", "256",
                "--network", self.network, "--env-file", str(path), "--", self.image)
        self.call("start", self.app)

    def stopped(self):
        """Whether the app has ended, also if Docker has already started it again."""
        done = self.call("inspect", "--format", "{{.State.Status}} {{.RestartCount}}", self.app)
        return done.out.decode().split() != ["running", "0"]

    def answers(self):
        """(good, what it said): from the gateway to the app, past the file."""
        done = self.call("exec", self.gateway, "python", "-c", SMOKE, self.app,
                         str(self.config["port"]), self.config["smoke"], check=False)
        return done.code == 0, (done.out or done.err).decode(errors="replace").strip()

    def answers_outside(self):
        """The same through the real port, as a visitor would ask."""
        self.check()
        try:
            done = docker.run([sys.executable, "-I", "-c", SMOKE, ADDRESS, str(self.port),
                               self.config["smoke"]])
        except (OSError, subprocess.TimeoutExpired) as error:
            return False, type(error).__name__
        return done.code == 0, done.out.decode(errors="replace").strip()

    def last_lines(self):
        done = self.call("logs", "--tail", LAST_LINES, self.app, check=False)
        return b"" if done.code else done.out + done.err

    # --- removing --------------------------------------------------------------------------

    def remove(self, name):
        """Remove a container, if it is there and ours."""
        if name in containers(self.deployer):
            self.call("rm", "-f", name)

    def retire(self, target):
        """End the app that was behind the gateway before. Its last requests get 10 s."""
        name = target.partition(" ")[0]
        if name and name != self.app and name in containers(self.deployer):
            self.call("stop", "-t", "10", name)
            self.call("rm", "-f", name)
