"""M5 acceptance story (docs/BRIEF.md 1.5, points 1 to 3), end to end.

Three people, each with a folder, an account and a TINYFORGE_HOME of their own, run the real
`tgit` commands as programs against the real Forge app on a local port and a real database.
Real Git is the oracle: merged and conflicted files, the history, and `fsck`.
"""

import os
import subprocess
import sys

import pytest

from conftest import PINNED, run_git

pytest_plugins = ["forge_fixtures"]

PASSWORD = "a-password-for-the-story"

# `login` hides the password with getpass, which reads the Windows console and not stdin.
# This runs the same command, with only the hidden prompt read from stdin instead.
LOGIN = (
    "import getpass, sys\n"
    "getpass.getpass = lambda prompt='': sys.stdin.readline().rstrip('\\n')\n"
    "from tgit.cli import main\n"
    "sys.exit(main())\n"
)


def shop_py(changed=()):
    """About 30 lines; `changed` maps line numbers to their new text."""
    changed = dict(changed)
    return b"".join(changed.get(n, b"line %02d" % n) + b"\n" for n in range(1, 31))


A = {2: b"line 02 from story A", 3: b"line 03 from story A"}
B = {2: b"line 02 from story B", 3: b"line 03 from story B"}
# bob keeps both: the lines of A, each followed by his own.
RESOLVED = {n: A[n] + b"\n" + B[n] for n in A}
C = {25: b"line 25 from story C"}

BASE = shop_py()
WITH_A = shop_py(A)
WITH_B = shop_py(B)
WITH_C = shop_py(C)
WITH_AB = shop_py(RESOLVED)
FINAL = shop_py({**RESOLVED, **C})


class Person:
    """One developer: a name, a home folder for the token, and a folder to work in."""

    def __init__(self, root, name, server):
        self.name, self.server = name, server
        self.home = root / name / "home"
        self.work = root / name / "shop"
        self.home.mkdir(parents=True)
        self.url = f"http://127.0.0.1:{server.port}/ada/shop"
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.upper().startswith("GIT_")
            and not key.upper().endswith("_PROXY")
            and key.upper() != "EMAIL"
        }
        self.env.update(PINNED)
        for role in ("AUTHOR", "COMMITTER"):
            self.env[f"GIT_{role}_NAME"] = name
            self.env[f"GIT_{role}_EMAIL"] = f"{name}@example.com"
        self.env.update(
            TINYFORGE_HOME=str(self.home / ".tinyforge"),
            HOME=str(self.home),
            USERPROFILE=str(self.home),
        )

    def tgit(self, *args, code=0, cwd=None, program=("-m", "tgit"), typed=b""):
        """Run tgit, check its exit code, return (stdout, stderr)."""
        done = subprocess.run(
            [sys.executable, *program, *args],
            cwd=cwd or self.work,
            env=self.env,
            input=typed,
            capture_output=True,
            timeout=60,
            check=False,
        )
        assert done.returncode == code, (
            f"{self.name}: tgit {' '.join(args)} exited {done.returncode}, not {code}\n"
            f"stdout: {done.stdout!r}\nstderr: {done.stderr.decode(errors='replace')}"
        )
        return done.stdout, done.stderr

    def api(self, method, path, json=None, token=None, status=200):
        reply = self.server.request(method, path, json=json, token=token)
        assert reply.status == status, (method, path, reply.status, reply.body)
        return reply

    def sign_up(self):
        account = {"name": self.name, "password": PASSWORD}
        self.api("POST", "/api/users", account, status=201)

    def token(self):
        account = {"name": self.name, "password": PASSWORD}
        return self.api("POST", "/api/login", account).json["token"]

    def login(self):
        server = f"http://127.0.0.1:{self.server.port}"
        typed = f"{self.name}\n{PASSWORD}\n".encode()
        self.tgit("login", server, cwd=self.home, program=("-c", LOGIN), typed=typed)

    def clone(self):
        self.tgit("clone", self.url, str(self.work), cwd=self.home.parent)

    def write(self, data):
        (self.work / "shop.py").write_bytes(data)

    def read(self):
        return (self.work / "shop.py").read_bytes()

    def commit(self, data, message):
        self.write(data)
        self.tgit("add", "shop.py")
        self.tgit("commit", "-m", message)
        return self.rev("HEAD")

    def git(self, *args):
        """Real Git on this person's .tgit (reading only)."""
        return run_git(f"--git-dir={self.work / '.tgit'}", *args, cwd=self.home)

    def rev(self, name):
        return self.git("rev-parse", "--verify", name).decode().strip()

    def parents(self, oid):
        return self.git("rev-list", "--parents", "-n", "1", oid).decode().split()[1:]


class Forge:
    """What the server has: its refs over the API, and its repo folder for real Git."""

    def __init__(self, server, token):
        self.server, self.token = server, token

    def branches(self):
        reply = self.server.request("GET", "/api/repos/ada/shop/refs", token=self.token)
        assert reply.status == 200, reply.body
        return reply.json["branches"]

    def folder(self):
        (only,) = (self.server.root / "repos").iterdir()
        return only

    def git(self, *args):
        return run_git(f"--git-dir={self.folder()}", *args, cwd=self.server.root)


def start(server, tmp_path, roles):
    """ada signs up, creates ada/shop, gives the others their roles and pushes `main`."""
    people = [Person(tmp_path, name, server) for name in ("ada", *roles)]
    for person in people:
        person.sign_up()
        person.login()
    ada = people[0]
    token = ada.token()
    ada.api("POST", "/api/repos", {"name": "shop"}, token=token, status=201)
    for name, role in roles.items():
        path = f"/api/repos/ada/shop/collaborators/{name}"
        ada.api("PUT", path, {"role": role}, token=token, status=204)

    ada.work.mkdir()
    ada.tgit("init")
    ada.tgit("remote", "add", "origin", ada.url)
    first = ada.commit(BASE, "first")
    ada.tgit("push", "-u", "origin", "main")
    return Forge(server, token), first, people


def merge_file(folder, ours, base, theirs, labels):
    """What `git merge-file` makes of one file: (number of conflicts, content)."""
    folder.mkdir()
    for name, data in (("ours", ours), ("base", base), ("theirs", theirs)):
        (folder / name).write_bytes(data)
    args = ["merge-file", "-p"]
    for label in labels:
        args += ["-L", label]
    done = run_git(*args, "ours", "base", "theirs", cwd=folder, check=False)
    return done.returncode, done.stdout


def test_three_people_three_stories_one_file(server, pushes, tmp_path):
    # 1. ada makes the repo and pushes; bob and cleo clone it.
    forge, first, (ada, bob, cleo) = start(
        server, tmp_path, {"bob": "write", "cleo": "write"}
    )
    for person in (bob, cleo):
        person.clone()
        assert person.rev("HEAD") == first
        assert person.read() == BASE

    # 2. Story A: a branch, pushed, merged into main, main pushed.
    ada.tgit("switch", "-c", "story-a")
    story_a = ada.commit(WITH_A, "story A")
    ada.tgit("push", "-u", "origin", "story-a")
    ada.tgit("switch", "main")
    ada.tgit("merge", "--no-ff", "-m", "Merge story-a", "story-a")
    merge_a = ada.rev("HEAD")
    assert ada.parents(merge_a) == [first, story_a]
    ada.tgit("push")
    assert forge.branches() == {"main": merge_a, "story-a": story_a}

    # 3. Story B: the same lines, from the old main.
    bob.tgit("switch", "-c", "story-b")
    story_b = bob.commit(WITH_B, "story B")
    bob.tgit("push", "-u", "origin", "story-b")
    bob.tgit("switch", "main")
    bob.tgit("merge", "story-b")
    assert bob.rev("HEAD") == story_b

    out, err = bob.tgit("push", code=1)
    assert out == b""
    lines = err.decode().splitlines()
    assert lines[:3] == [
        f"To {bob.url}",
        " ! [rejected]        main -> main (fetch first)",
        f"error: failed to push some refs to '{bob.url}'",
    ]
    assert lines[3].startswith("hint: Updates were rejected because the remote contains work")
    assert forge.branches() == {"main": merge_a, "story-a": story_a, "story-b": story_b}
    assert bob.rev("HEAD") == story_b
    assert bob.rev("refs/remotes/origin/main") == first

    out, err = bob.tgit("pull", code=1)
    assert b"CONFLICT (content): Merge conflict in shop.py" in out + err
    conflicts, marked = merge_file(
        tmp_path / "oracle-b", WITH_B, BASE, WITH_A, ("HEAD", "base", merge_a)
    )
    assert conflicts == 1
    assert b"<<<<<<< HEAD\n" in marked
    assert bob.read() == marked

    bob.write(WITH_AB)
    bob.tgit("add", "shop.py")
    bob.tgit("commit", "--no-edit")
    merge_b = bob.rev("HEAD")
    assert bob.parents(merge_b) == [story_b, merge_a]
    bob.tgit("push")
    assert forge.branches()["main"] == merge_b

    # 4. Story C: lines far away, from the old main. The merge is clean.
    cleo.tgit("switch", "-c", "story-c")
    story_c = cleo.commit(WITH_C, "story C")
    cleo.tgit("push", "-u", "origin", "story-c")
    cleo.tgit("fetch")
    assert cleo.rev("refs/remotes/origin/main") == merge_b
    cleo.tgit("merge", "origin/main")
    merge_c = cleo.rev("HEAD")
    assert cleo.parents(merge_c) == [story_c, merge_b]
    conflicts, merged = merge_file(
        tmp_path / "oracle-c", WITH_C, BASE, WITH_AB, ("HEAD", "base", "origin/main")
    )
    assert (conflicts, merged) == (0, FINAL)
    assert cleo.read() == FINAL
    cleo.tgit("push")
    cleo.tgit("switch", "main")
    cleo.tgit("pull")
    cleo.tgit("merge", "story-c")
    assert cleo.rev("HEAD") == merge_c
    cleo.tgit("push")

    # 5. Everyone fetches and sees the same history.
    assert forge.branches() == {
        "main": merge_c,
        "story-a": story_a,
        "story-b": story_b,
        "story-c": merge_c,
    }
    for person in (ada, bob, cleo):
        person.tgit("fetch")
        assert person.rev("refs/remotes/origin/main") == merge_c, person.name
        assert person.git("show", "origin/main:shop.py") == FINAL, person.name

    everything = {first, story_a, merge_a, story_b, merge_b, story_c, merge_c}
    assert set(forge.git("rev-list", "main").decode().split()) == everything
    assert forge.git("show", "main:shop.py") == FINAL
    for line in (A[2], A[3], B[2], B[3], C[25]):
        assert line + b"\n" in FINAL
    for repo_git in (forge.git, ada.git, bob.git, cleo.git):
        repo_git("fsck", "--strict")

    # One row per accepted move of a branch, and none for the refused push.
    assert pushes() == [
        ("ada", "main", None, first, False),
        ("ada", "story-a", None, story_a, False),
        ("ada", "main", first, merge_a, False),
        ("bob", "story-b", None, story_b, False),
        ("bob", "main", merge_a, merge_b, False),
        ("cleo", "story-c", None, story_c, False),
        ("cleo", "story-c", story_c, merge_c, False),
        ("cleo", "main", merge_b, merge_c, False),
    ]


def test_a_reader_can_clone_and_fetch_but_not_push(server, pushes, tmp_path):
    forge, first, (ada, cleo) = start(server, tmp_path, {"cleo": "read"})
    cleo.clone()
    assert cleo.read() == BASE

    second = ada.commit(WITH_A, "story A")
    ada.tgit("push")
    cleo.tgit("fetch")
    assert cleo.rev("refs/remotes/origin/main") == second
    cleo.tgit("pull")
    assert cleo.read() == WITH_A

    cleo.commit(shop_py({**A, **C}), "story C")
    stored = sorted(p for p in (forge.folder() / "objects").rglob("*") if p.is_file())
    before = pushes()

    def refused(*words):
        out, err = cleo.tgit("push", *words, code=128)
        assert out == b""
        assert err.startswith(b"fatal: ") and b"write role" in err, err

    refused()
    refused("--force")
    cleo.tgit("switch", "-c", "elsewhere")
    refused("-u", "origin", "elsewhere")

    assert forge.branches() == {"main": second}
    assert sorted(p for p in (forge.folder() / "objects").rglob("*") if p.is_file()) == stored
    assert pushes() == before
    assert cleo.rev("refs/remotes/origin/main") == second
