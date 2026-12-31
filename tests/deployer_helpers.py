"""A pretend Docker and a pretend server for the tests of the deployer (m8.md, section 6).

Both live in memory. The deployer reaches Docker only through `docker.run`, so a test can let
any single command fail, hang, or be the last thing before the program dies.
"""

import io
import json
import subprocess
import sys
import tarfile
from collections import namedtuple

NAME = "pytest"
LABEL = f"tinyforge.deployer={NAME}"
BASE = "python:3.13-slim"
CONFIG = {"image": BASE, "start": "python -m app", "port": 8000, "smoke": "/health",
          "settings": {"dev": {"GREETING": "Hello  = you "}}}
Done = namedtuple("Done", "code out err")


def image_of(number):
    return f"sha256:{number:064x}"


def a_task(stage="dev", number=2, **more):
    """Deployment `number` of repo 7, with the image of the same number."""
    build = stage == "build"
    return {"id": number, "key": f"key-{number}", "repo": 7, "name": "ada/shop", "stage": stage,
            "commit": f"{number:040x}", "config": CONFIG,
            "image": None if build else image_of(number),
            "port": None if build else 8001, **more}


class Died(BaseException):
    """The deployer was killed: from here on it does nothing at all."""


class PretendDocker:
    """`how` says how an image behaves: "good", "bad" (500), "crash", or "outside": good until
    it is asked through the port."""

    def __init__(self):
        self.containers, self.networks, self.calls, self.served = {}, {}, [], []
        self.images = {BASE: {"tags": {BASE}, "label": None}}
        self.how, self.built, self.build_input = {}, image_of(99), None
        self.fault = lambda number, argv: None
        self.dead, self.start_error, self.port = False, None, 8001

    def add_image(self, number, label=LABEL, tags=None):
        tags = {f"tinyforge/app-7:{number:040x}"} if tags is None else tags
        self.images[image_of(number)] = {"tags": set(tags), "label": label}

    def serving(self, port=None):
        """The image that answers at this port now, or None."""
        app = self._behind(port or self.port)
        return app and app["image"]

    def _behind(self, port):
        for one in self.containers.values():
            if one["port"] == port and one["state"] == "running" and one["target"]:
                app = self.containers.get(one["target"].split()[0])
                if app and app["state"] == "running":
                    return app
        return None

    def run(self, argv, stdin=None, timeout=60, write=None, stopped=None):
        if self.dead:
            raise Died
        self.calls.append(argv)
        fault = self.fault(len(self.calls), argv)
        if fault == "die":
            self.dead = True
            raise Died
        if fault == "fail":
            return Done(1, b"", b"Error response from daemon: pretend\n")
        if fault == "hang":
            raise subprocess.TimeoutExpired(argv, timeout)
        code, out = self._do(argv, stdin, write)
        self.served.append(self.serving())
        if fault == "die after":
            self.dead = True
            raise Died
        if fault == "hang after":
            raise subprocess.TimeoutExpired(argv, timeout)
        return Done(code, b"" if code else out.encode(), out.encode() if code else b"")

    def _do(self, argv, stdin, write):
        if argv[0] == sys.executable:  # the smoke test from outside
            address, port, path = argv[-3:]
            assert (address, path) == ("127.0.0.2", "/health")
            app = self._behind(int(port))
            good = app and self.how.get(app["image"], "good") == "good"
            return (0, "status 200") if good else (1, "status 500")
        assert argv[0] == "docker"
        words = argv[1:]
        name = words[0] if words[0] not in ("image", "network") else " ".join(words[:2])
        rest = words[len(name.split()):]
        return getattr(self, "_" + name.replace(" ", "_"))(rest, stdin, write)

    @staticmethod
    def _option(args, name):
        return [args[n + 1] for n, arg in enumerate(args) if arg == name]

    def _version(self, args, *_):
        return 0, "29"

    def _image_inspect(self, args, *_):
        wanted = args[-1]
        for oid, image in self.images.items():
            if wanted == oid or wanted in image["tags"]:
                return 0, oid
        return 1, f"Error response from daemon: No such image: {wanted}"

    def _image_ls(self, args, *_):
        [label] = self._option(args, "--filter")
        lines = []
        for oid, image in self.images.items():
            if f"label={image['label']}" == label:
                lines += [f"{oid} {tag}" for tag in image["tags"] or {"<none>:<none>"}]
        return 0, "\n".join(lines)

    def _image_rm(self, args, *_):
        oid = next(o for o, i in self.images.items() if args[-1] == o or args[-1] in i["tags"])
        if any(c["image"] == oid for c in self.containers.values()):
            return 1, "conflict: a container uses it"
        self.images[oid]["tags"].discard(args[-1])
        if not self.images[oid]["tags"]:
            del self.images[oid]
        return 0, ""

    def _build(self, args, stdin, write):
        stdin.seek(0)
        with tarfile.open(fileobj=io.BytesIO(stdin.read())) as tar:
            self.build_input = {m.name: tar.extractfile(m).read() if m.isfile() else None
                                for m in tar.getmembers()}
        write(b"#1 building\n")
        if self.how.get("build") == "bad":
            write(b"no such folder\n")
            return 1, ""
        [tag], [label] = self._option(args, "--tag"), self._option(args, "--label")
        self.images[self.built] = {"tags": {tag}, "label": label}
        return 0, image_of(98)  # not the hash that it is found by, as with the real one

    def _network_ls(self, args, *_):
        [label] = self._option(args, "--filter")
        return 0, "\n".join(n for n, own in self.networks.items() if f"label={own}" == label)

    def _network_create(self, args, *_):
        if args[-1] in self.networks:
            return 1, "network already exists"
        assert "--internal" in args
        [self.networks[args[-1]]] = self._option(args, "--label")
        return 0, ""

    def _network_connect(self, args, *_):
        self.containers[args[-1]]["networks"].append(args[-2])
        return 0, ""

    def _network_rm(self, args, *_):
        if any(args[-1] in c["networks"] for c in self.containers.values()):
            return 1, "network has active endpoints"
        del self.networks[args[-1]]
        return 0, ""

    def _create(self, args, *_):
        [name] = self._option(args, "--name")
        if name in self.containers:
            return 1, "Conflict. The container name is already in use"
        labels = dict(label.split("=", 1) for label in self._option(args, "--label"))
        image = args[args.index("--") + 1]
        code, oid = self._image_inspect([image])
        if code:
            return code, oid
        env = {}
        for path in self._option(args, "--env-file"):
            with open(path, "rb") as file:
                env = dict(line.split("=", 1) for line in file.read().decode().split("\n") if line)
        published = self._option(args, "--publish")
        self.containers[name] = {
            "state": "created", "image": oid, "labels": labels, "env": env, "args": args,
            "networks": self._option(args, "--network"), "target": None, "restarts": 0,
            "port": int(published[0].split(":")[1]) if published else None}
        return 0, ""

    def _start(self, args, *_):
        one = self.containers[args[-1]]
        if one["port"] and self.start_error:
            return 1, f"{self.start_error}\nfailed to start containers: {args[-1]}\n"
        one["state"] = "running"
        if self.how.get(one["image"]) == "crash":
            one["state"], one["restarts"] = "restarting", 1
        return 0, ""

    def _ps(self, args, *_):
        [label] = self._option(args, "--filter")
        key, value = label.removeprefix("label=").split("=", 1)
        return 0, "\n".join(f"{name} {one['state']}" for name, one in self.containers.items()
                            if one["labels"].get(key) == value)

    def _inspect(self, args, *_):
        if args[-1] not in self.containers:
            return 1, "No such container"
        one = self.containers[args[-1]]
        [wanted] = self._option(args, "--format")
        if "RestartCount" in wanted:
            return 0, f"{one['state']} {one['restarts']}"
        return 0, one["labels"].get("tinyforge.gateway", "")

    def _exec(self, args, *_):
        one = self.containers.get(args[0])
        if not one or one["state"] != "running":
            return 1, "container is not running"
        if args[-1].startswith("if "):
            return 0, one["target"] or ""
        if args[1] == "sh":
            one["target"] = args[-1]
            return 0, ""
        host, port = args[-3:-1]
        if host == "127.0.0.1":  # is the gateway itself there?
            return 0, ""
        app = self.containers.get(host)
        good = app and app["state"] == "running" and port == "8000"
        good = good and self.how.get(app["image"], "good") in ("good", "outside")
        return (0, "status 200") if good else (1, "status 500")

    def _logs(self, args, *_):
        return (0, "last words\n") if args[-1] in self.containers else (1, "No such container")

    def _stop(self, args, *_):
        self.containers[args[-1]]["state"] = "exited"
        return 0, ""

    def _rm(self, args, *_):
        return (0, "") if self.containers.pop(args[-1], None) else (1, "No such container")


class PretendServer:
    """What the server records. `fault(kind, number)` may raise what the client would."""

    def __init__(self):
        self.live, self.keep, self.results, self.asked, self.tasks = {}, set(), [], [], []
        self.log = b""
        self.fault = lambda kind, number: None

    def _ask(self, kind):
        self.asked.append(kind)
        self.fault(kind, self.asked.count(kind))

    def records(self, task):
        self.live[task["stage"]] = {
            "deployment": task["id"],
            **{key: task[key] for key in ("repo", "stage", "commit", "config", "image", "port")}}
        self.keep.add(task["image"])

    def take(self):
        self._ask("take")
        return self.tasks.pop(0) if self.tasks else None

    def files(self, task, to):
        self._ask("files")
        with tarfile.open(fileobj=to, mode="w") as tar:
            for name, data in {"work": None, "work/Dockerfile": b"FROM evil\n"}.items():
                info = tarfile.TarInfo(name)
                if data is None:
                    info.type = tarfile.DIRTYPE
                else:
                    info.size = len(data)
                tar.addfile(info, io.BytesIO(data or b""))

    def alive(self, task, log):
        self._ask("alive")
        assert len(log) <= 64 * 1024
        self.log = log

    def finish(self, task, state, reason, image=None):
        self._ask("finish")
        json.dumps([state, reason, image])
        assert reason is None or (len(reason) <= 200 and "\n" not in reason)
        self.results.append((state, reason, image))
        if state == "success" and task["stage"] != "build":
            self.records(task)

    def state(self):
        self._ask("state")
        return {"live": list(self.live.values()), "keep": sorted(self.keep)}
