"""M5: the client commands that use remotes, against real Git (docs/contracts/m5.md, section 7).

One history is built once, in `twin/.git` and `work/.tgit`, and copied for every test. The
remote refs and `[remote]` config are loose, as the commands leave them. No network is used.
"""

import re
import shutil

import pytest

from conftest import run_git
from test_merge import assert_like_git as assert_merge_like_git
from test_status import assert_fatal, ok, put, snapshot
from test_switch import (  # noqa: F401
    Die,
    assert_same_state,
    disk_steps,
    locks,
    pinned_env,
    refs,
    restore,
    tgit,
    work_files,
)
from tgit.index import add
from tgit.repo import init

URL = "http://127.0.0.1:8000/ada/shop"
URL2 = "http://127.0.0.1:8000/bob/shop"

# (server branch, parents, files); `main` and `old` also become local branches.
BASE = {"f": b"1\n2\n3\n", "g": b"g\n", "d/e": b"e\n"}
HISTORY = [
    ("old", [], BASE),
    ("main", ["old"], {**BASE, "f": b"1\nmain\n3\n", "m": b"m\n"}),
    ("theirs-main", ["old"], {**BASE, "r": b"r\n"}),
    ("x", ["old"], {**BASE, "f": b"1\nx\n3\n", "n": b"n\n"}),
    ("feat", ["old"], {**BASE, "feat": bytes(range(256)), "empty": b""}),
    ("mg", ["theirs-main", "feat"], {**BASE, "r": b"r\n", "feat": bytes(range(256))}),
]
# remote branch: the history branch it points at
REMOTE_REFS = {
    "origin/main": "theirs-main",
    "origin/x": "x",
    "origin/feat/x": "feat",
    "origin/base": "old",
    "origin/mg": "mg",
    "origin-2/y": "feat",
    "origin-2/dir/z": "old",
}


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    root = tmp_path_factory.mktemp("remote-commands")
    twin, work = root / "twin", root / "work"
    twin.mkdir()
    work.mkdir()

    def git(*args, **kwargs):
        return run_git(*args, cwd=twin, **kwargs)

    git("init", "-q", "--template=")  # no sample hooks to copy for every test
    marks, stream = {}, []
    for number, (branch, parents, files) in enumerate(HISTORY, 1):
        message = f"on {branch}\n".encode()
        stream.append(b"commit refs/heads/%s\nmark :%d\n" % (branch.encode(), number))
        stream.append(b"committer Ada <ada@example.com> 1700000000 +0000\n")
        stream.append(b"data %d\n%s" % (len(message), message))
        for at, parent in enumerate(parents):
            stream.append(b"%s :%d\n" % (b"merge" if at else b"from", marks[parent]))
        stream.append(b"deleteall\n")
        for path, data in files.items():
            stream.append(b"M 100644 inline %s\ndata %d\n%s\n" % (path.encode(), len(data), data))
        stream.append(b"\n")
        marks[branch] = number
    git("-c", "fastimport.unpackLimit=100000", "fast-import", "--quiet", input=b"".join(stream))
    git("remote", "add", "origin", URL)
    git("remote", "add", "origin-2", URL2)
    oids = {name: git("rev-parse", name).decode().strip() for name, _, _ in HISTORY}
    for ref, source in REMOTE_REFS.items():
        git("update-ref", f"refs/remotes/{ref}", oids[source])
    git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    git("symbolic-ref", "refs/remotes/origin-2/HEAD", "refs/remotes/origin-2/gone")
    git("config", "branch.main.remote", "origin")
    git("config", "branch.main.merge", "refs/heads/main")
    git("checkout", "-q", "-f", "main")
    shutil.rmtree(twin / ".git" / "logs", ignore_errors=True)
    git("branch", "-q", "-D", "theirs-main", "x", "feat", "mg")

    repo = init(work)
    for name in ("objects", "refs"):
        shutil.copytree(twin / ".git" / name, repo / name, dirs_exist_ok=True)
    for name in ("HEAD", "config"):
        shutil.copyfile(twin / ".git" / name, repo / name)
    for path, data in HISTORY[1][2].items():
        put(work, path, data)
    add(repo, work, ["."])
    git("repack", "-q", "-a", "-d")  # .tgit has its loose copies; fewer files to copy
    return root, oids


class Twins:
    def __init__(self, git, tgit, scratch, twin, oids):
        self.git, self.tgit, self.scratch, self.twin = git, tgit, scratch, twin
        self.roots, self.oids = (scratch, twin), oids
        self.repo, self.gitdir = scratch / ".tgit", twin / ".git"

    def theirs(self, *args, check=True):
        return self.git("-c", "advice.detachedHead=false", *args, cwd=self.twin, check=check)

    def git_status(self):
        return self.theirs("status", "--porcelain", "--no-renames")

    def write(self, path, data):
        """The same file in .git and .tgit; None deletes it."""
        for folder in (self.repo, self.gitdir):
            target = folder / path
            if data is None:
                target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)

    def ref(self, name, branch):
        self.write(f"refs/{name}", self.oids[branch].encode() + b"\n")

    def files(self, changes):
        for root in self.roots:
            for name, data in changes.items():
                put(root, name, data)

    def sync(self):
        """Give .tgit the refs and config that Git has just written."""
        shutil.rmtree(self.repo / "refs")
        shutil.copytree(self.gitdir / "refs", self.repo / "refs")
        shutil.copyfile(self.gitdir / "config", self.repo / "config")

    def config(self):
        return (self.repo / "config").read_bytes(), (self.gitdir / "config").read_bytes()

    def same_config(self):
        mine, gits = self.config()
        assert mine == gits


@pytest.fixture
def twins(built, git, tgit, scratch, tmp_path):
    root, oids = built
    shutil.copytree(root / "work", scratch, dirs_exist_ok=True)
    shutil.copytree(root / "twin", tmp_path / "twin")
    return Twins(git, tgit, scratch, tmp_path / "twin", oids)


def without_tracking_status(out):
    """`Your branch is up to date with ...` and its like are not part of M5."""
    told = (b"Your branch ", b"and have ", b'  (use "git ')
    return b"".join(x for x in out.splitlines(True) if not x.startswith(told))


def like_git(twins, *args, stderr=True):
    """Same stdout, stderr, refs, HEAD, index, files and config as Git."""
    theirs = twins.theirs(*args, check=False)
    assert theirs.returncode == 0, theirs.stderr  # the oracle half
    code, out, err = twins.tgit(twins.scratch, *args)
    assert code == 0, (args, err)
    assert out == without_tracking_status(theirs.stdout), args
    if stderr:
        assert err == theirs.stderr, args
    assert_same_state(twins)
    twins.same_config()
    return out


def refused(twins, *args, needle=b""):
    before = snapshot(twins.scratch)
    result = twins.tgit(twins.scratch, *args)
    assert_fatal(result)
    assert needle in result[2], result[2]
    assert snapshot(twins.scratch) == before
    return result[2]


# --- 1. remote ----------------------------------------------------------------------


def test_remote_add_and_listing_match_git(twins):
    for args in (
        ("remote",),
        ("remote", "-v"),
        ("remote", "add", "zed", "https://host/a b#c;d"),
        ("remote", "add", "Up.stream", "C:\\Users\\x\\repo"),
        ("remote",),
        ("remote", "-v"),
    ):
        like_git(twins, *args)


def test_remote_without_any_remote_prints_nothing(git, tgit, scratch):
    ok(tgit(scratch, "init"))
    assert tgit(scratch, "remote") == (0, b"", b"")
    assert tgit(scratch, "remote", "-v") == (0, b"", b"")


@pytest.mark.parametrize(
    "name, url",
    [
        ("origin", URL),
        ("Origin", URL),
        ("a/b", URL),
        ("..", URL),
        ("HEAD", URL),
        ("con", URL),
        ("two", ""),
        ("two", "http://ada:s3cr3t@host/r"),
    ],
    ids=ascii,
)
def test_remote_add_refuses_and_keeps_the_config(name, url, twins):
    assert b"s3cr3t" not in refused(twins, "remote", "add", name, url)


@pytest.mark.parametrize("key", ["pushurl", "url"])
def test_tgit_rule_remote_v_refuses_what_it_would_show_wrong(key, twins):
    path = twins.repo / "config"
    path.write_bytes(path.read_bytes() + f'[remote "origin"]\n\t{key} = http://h/o\n'.encode())
    refused(twins, "remote", "-v", needle=key.encode())
    assert ok(twins.tgit(twins.scratch, "remote")) == b"origin\norigin-2\n"


# --- 2. branch -r -------------------------------------------------------------------


def test_branch_r_matches_git(twins):
    out = like_git(twins, "branch", "-r")
    assert b"  origin/HEAD -> origin/main\n" in out
    like_git(twins, "branch")  # still only the local ones


def test_branch_r_without_remote_refs_prints_nothing(git, tgit, scratch):
    ok(tgit(scratch, "init"))
    assert tgit(scratch, "branch", "-r") == (0, b"", b"")


def test_branch_r_takes_no_name(twins):
    refused(twins, "branch", "-r", "new")


# --- 3. switch <x> creates x from the one remote that has it -----------------------------

CARRY = {"g": b"my edit\n", "mine": b"untracked\n"}


@pytest.mark.parametrize(
    "name, work, detached",
    [
        ("x", {}, False),
        ("x", CARRY, False),
        ("feat/x", {}, False),
        ("y", {}, False),  # only origin-2 has it
        ("dir/z", {}, False),
        ("x", {}, True),
    ],
    ids=["plain", "keeps-changes", "folder-name", "second-remote", "dir-z", "from-detached"],
)
def test_switch_creates_a_tracking_branch_as_git_does(name, work, detached, twins):
    if detached:
        twins.write("HEAD", twins.oids["main"].encode() + b"\n")
    twins.files(work)
    like_git(twins, "switch", name)


REFUSALS = {  # name: (file to make, its bytes, what the message must say)
    "dirty-file": ("f", b"mine\n", b"would lose work"),
    "untracked-in-the-way": ("n", b"mine\n", b"would lose work"),
    "merge-in-progress": (".tgit/MERGE_HEAD", None, b"merging"),
    "index-lock": (".tgit/index.lock", b"", b"index.lock"),
    "head-lock": (".tgit/HEAD.lock", b"", b"HEAD.lock"),
    "config-lock": (".tgit/config.lock", b"", b"config.lock"),
    "bad-config": (".tgit/config", b"[broken\n", b"config"),
}


@pytest.mark.parametrize("name", REFUSALS)
def test_a_refused_switch_leaves_no_branch_and_no_config(name, twins):
    path, data, needle = REFUSALS[name]
    target = twins.scratch / path
    before = target.read_bytes() if target.exists() else None
    target.write_bytes(data if data is not None else twins.oids["x"].encode() + b"\n")
    refused(twins, "switch", "x", needle=needle)
    # With the cause gone, the same command does all of it.
    if before is None:
        target.unlink()
    else:
        target.write_bytes(before)
    like_git(twins, "switch", "x")


def test_two_remotes_with_the_name_are_ambiguous_but_a_local_branch_wins(twins):
    twins.ref("remotes/origin-2/x", "feat")
    theirs = twins.theirs("switch", "x", check=False)
    last = theirs.stderr.splitlines()[-1]
    assert (theirs.returncode, last) == (
        128,
        b"fatal: 'x' matched multiple (2) remote tracking branches",
    )
    err = refused(twins, "switch", "x")
    assert err.splitlines()[-1] == last
    twins.ref("heads/x", "old")
    config = twins.config()
    like_git(twins, "switch", "x")
    assert twins.config() == config


def test_only_a_remote_branch_name_is_created(twins):
    refused(twins, "switch", "nosuch")
    refused(twins, "switch", "origin/x")
    refused(twins, "switch", "origin")
    refused(twins, "checkout", "x")  # tgit rule: Git would create it
    like_git(twins, "switch", "x")


@pytest.mark.parametrize("how", ["error", "ctrl-c", "death"])
def test_a_switch_stopped_at_any_step_can_be_finished(how, twins, monkeypatch, capsysbinary):
    twins.files(CARRY)
    scratch, repo = twins.scratch, twins.repo
    before = snapshot(scratch)
    twins.theirs("switch", "x")

    def state(root, dotgit):
        return (
            work_files(root),
            (dotgit / "HEAD").read_bytes(),
            refs(dotgit),
            (dotgit / "config").read_bytes(),
        )

    wanted_state = state(twins.twin, twins.gitdir)  # asked once: the loop starts no git
    stage = twins.theirs("ls-files", "--stage")
    with disk_steps(monkeypatch, scratch) as log:
        ok(twins.tgit(scratch, "switch", "x"))
    assert state(scratch, repo) == wanted_state
    assert ok(twins.tgit(scratch, "ls-files", "--stage")) == stage
    paths = [path for _, path, _ in log]
    for wanted in (".tgit/config", ".tgit/refs/heads/x", ".tgit/index", ".tgit/HEAD", "f", "n"):
        assert wanted in paths, paths

    for number in range(len(paths)):
        restore(scratch, before)
        error = {"error": OSError(5, "injected"), "ctrl-c": KeyboardInterrupt(), "death": Die()}[how]
        monkeypatch.chdir(scratch)
        with disk_steps(monkeypatch, scratch, number, error) as log:
            try:
                twins.tgit(scratch, "switch", "x")
            except (KeyboardInterrupt, Die):
                pass
        where = f"step {number}: {log[number][:2]}"
        if how == "death":
            for lock in repo.rglob("*.lock"):
                lock.unlink()
        assert locks(repo) == [], where
        said = ok(twins.tgit(scratch, "status"))
        named = re.search(rb"finish it with `tgit ([^`]+)`", said)
        args = named[1].decode().split() if named else ["switch", "x"]
        code, _, err = twins.tgit(scratch, *args)
        assert code == 0, (where, args, err)
        assert state(scratch, repo) == wanted_state, where
        assert ok(twins.tgit(scratch, "ls-files", "--stage")) == stage, where
        assert locks(repo) == [] and not (repo / "SWITCHING").exists(), where


# --- 4. branch sets and removes the upstream ----------------------------------------


def test_branch_from_a_remote_branch_sets_the_upstream_as_git_does(twins):
    for args in (
        ("plain", "main"),
        ("hashed", twins.oids["x"]),
        ("x", "origin/x"),
        ("from-head", "origin"),
        ("feat/x", "origin/feat/x"),
        ("y", "origin-2/y"),
    ):
        like_git(twins, "branch", *args)


def test_branch_d_removes_the_branch_section_as_git_does(twins):
    twins.theirs("branch", "plain", "main")
    twins.theirs("branch", "x", "origin/base")
    twins.theirs("branch", "keep", "origin/base")
    twins.theirs("update-ref", "refs/heads/keep", twins.oids["x"])  # now merged nowhere
    twins.sync()
    twins.same_config()
    like_git(twins, "branch", "-d", "plain")  # no section: no failure
    refused(twins, "branch", "-d", "keep")
    like_git(twins, "branch", "-d", "x")
    assert b'[branch "x"]' not in twins.config()[0]
    assert b'[branch "keep"]' in twins.config()[0]


def test_branch_d_asks_the_upstream_not_head_as_git_does(twins):
    twins.theirs("branch", "ahead", "origin/x")  # in its upstream, not in HEAD
    twins.theirs("branch", "behind", "main")  # in HEAD, not in its upstream
    twins.theirs("branch", "--set-upstream-to=origin/base", "behind")
    twins.sync()
    like_git(twins, "branch", "-d", "ahead", stderr=False)  # Git also warns
    assert twins.theirs("branch", "-d", "behind", check=False).returncode == 1  # the oracle
    refused(twins, "branch", "-d", "behind", needle=b"not fully merged")


def test_branch_d_with_a_config_that_cannot_be_parsed_deletes_nothing(twins):
    (twins.repo / "config").write_bytes(b"[broken\n")
    refused(twins, "branch", "-d", "old", needle=b"config")


# --- 5. log <commit> and log --all ----------------------------------------------------


@pytest.mark.parametrize("flags", [(), ("--oneline",), ("--graph",)], ids=["full", "oneline", "graph"])
def test_log_of_a_named_commit_matches_git(flags, twins):
    for start in ("origin/mg", "main", "origin", twins.oids["x"], twins.oids["mg"][:8]):
        like_git(twins, "log", *flags, start)


@pytest.mark.parametrize(
    "flags",
    [(), ("--oneline",), ("--graph",), ("--graph", "--oneline")],
    ids=["full", "oneline", "graph", "graph-oneline"],
)
def test_log_all_includes_remote_refs_in_gits_order(flags, twins):
    like_git(twins, "log", "--all", *flags)
    twins.write("HEAD", twins.oids["x"].encode() + b"\n")
    like_git(twins, "log", "--all", *flags)


def test_log_of_an_unknown_name_is_fatal(twins):
    refused(twins, "log", "nosuch", needle=b"nosuch")


# --- 6. merge ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, branch, code",
    [
        ("origin/x", "main", 1),
        ("origin/feat/x", "main", 0),
        ("origin", "main", 0),
        ("origin/feat/x", "y", 0),
        ("origin/x", "y", 1),
    ],
    ids=["conflict", "clean", "remote-head", "into-y", "conflict-into-y"],
)
def test_merge_of_a_remote_branch_matches_git(name, branch, code, twins):
    if branch != "main":
        twins.ref(f"heads/{branch}", "main")
        twins.write("HEAD", f"ref: refs/heads/{branch}\n".encode())
    assert_merge_like_git(twins, "merge", name, code=code)


def test_merge_prefers_a_local_branch_and_fast_forwards(twins):
    twins.ref("heads/origin/x", "feat")  # a local branch spelled like the remote one
    assert_merge_like_git(twins, "merge", "origin/x")
    assert_merge_like_git(twins, "merge", "origin/base")  # already up to date
    twins.write("HEAD", b"ref: refs/heads/old\n")
    for root in twins.roots:
        for name in ("m", "feat", "empty"):
            (root / name).unlink()
        put(root, "f", BASE["f"])
    twins.theirs("add", "-A")
    ok(twins.tgit(twins.scratch, "add", "."))
    assert_merge_like_git(twins, "merge", "origin/feat/x")  # fast-forward
    assert_merge_like_git(twins, "merge", "origin/main", code=0)


# --- 7. other commands given a remote branch ------------------------------------------


def test_other_commands_take_a_remote_branch_as_git_does(twins):
    scratch = twins.scratch
    wanted = twins.theirs("diff", "--no-indent-heuristic", "main", "origin/x")
    assert ok(twins.tgit(scratch, "diff", "main", "origin/x")) == wanted
    like_git(twins, "checkout", "origin/x", stderr=False)
    assert (twins.repo / "HEAD").read_bytes() == twins.oids["x"].encode() + b"\n"
    like_git(twins, "switch", "main", stderr=False)
    ok(twins.tgit(scratch, "reset", "--hard", "origin/feat/x"))
    twins.theirs("reset", "--hard", "origin/feat/x")
    assert_same_state(twins)
    like_git(twins, "branch", "from-remote", "origin/x")
