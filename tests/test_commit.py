"""M2 piece 2: `tgit commit -m`, checked against a real `git commit` in a twin repo.

Most tests stage without `tgit add`: the blobs are stored by real Git and the index is
written by the small writer below, so a failure here is about `commit`.
"""

import hashlib
import os
import struct
import subprocess
import sys

import pytest

from conftest import PINNED
from tgit.cli import main

ABORT = b"Aborting commit due to empty commit message.\n"


@pytest.fixture(autouse=True)
def pinned_env(monkeypatch):
    for key in list(os.environ):
        if key.upper().startswith("GIT_"):
            monkeypatch.delenv(key)
    for key, value in PINNED.items():
        monkeypatch.setenv(key, value)


@pytest.fixture
def tgit(monkeypatch, capsysbinary):
    """Run tgit in-process: tgit(cwd, *args) -> (exit code, stdout, stderr)."""

    def run(cwd, *args):
        monkeypatch.chdir(cwd)
        capsysbinary.readouterr()
        try:
            code = main(list(args))
        except SystemExit as exc:
            code = exc.code
        out, err = capsysbinary.readouterr()
        return code or 0, out, err

    return run


def ok(result):
    code, out, err = result
    assert code == 0, err
    return out


def ours(git, scratch, *args, **kwargs):
    return git(
        "--no-optional-locks",
        "--git-dir=.tgit",
        f"--work-tree={scratch}",
        *args,
        cwd=scratch,
        **kwargs,
    )


def index_bytes(entries):
    """A version 2 index from {path bytes: blob name}."""
    body = b"DIRC" + struct.pack(">II", 2, len(entries))
    for path, oid in sorted(entries.items()):
        fixed = struct.pack(
            ">10I20sH", 1, 0, 1, 0, 0, 0, 0o100644, 0, 0, 0, bytes.fromhex(oid), len(path)
        )
        body += (fixed + path).ljust((len(fixed) + len(path) + 8) // 8 * 8, b"\0")
    return body + hashlib.sha1(body).digest()


class Pair:
    """tgit's repo in `scratch` and Git's repo in `twin`, given the same staged files."""

    def __init__(self, git, tgit, scratch, twin):
        self.git, self.tgit, self.root, self.twin = git, tgit, scratch, twin
        self.dir = scratch / ".tgit"

    def stage(self, files):
        """Make exactly `files` ({path: bytes}) the staged content of both repos."""
        entries = {}
        for name, data in files.items():
            args = ("hash-object", "-w", "--stdin")
            entries[name.encode()] = ours(self.git, self.root, *args, input=data).decode().strip()
            path = self.twin / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        for path in [p for p in self.twin.rglob("*") if p.is_file()]:
            if ".git" not in path.parts and path.relative_to(self.twin).as_posix() not in files:
                path.unlink()
        self.git("add", "-A", cwd=self.twin)
        (self.dir / "index").write_bytes(index_bytes(entries))

    def commit(self, message, sub=".", env=None):
        """Commit on both sides; the hash and the whole output must be Git's."""
        (self.root / sub).mkdir(exist_ok=True)
        (self.twin / sub).mkdir(exist_ok=True)
        told = self.git("commit", "-m", message, cwd=self.twin / sub, env=env)
        expected = self.git("rev-parse", "HEAD", cwd=self.twin)
        index = (self.dir / "index").read_bytes()
        out = ok(self.tgit(self.root / sub, "commit", "-m", message))
        assert b"\n rename " not in told  # tgit has no renames: see the test of that exception
        assert out == told
        assert ours(self.git, self.root, "rev-parse", "HEAD") == expected
        assert (self.dir / "index").read_bytes() == index
        assert not list(self.dir.rglob("*.lock"))
        self.told = told
        return expected.decode().strip()

    def state(self):
        """HEAD, the index and every ref or lock file: what a refusal must not change."""
        found = [self.dir / "HEAD", *self.dir.glob("*.lock"), *self.dir.glob("index")]
        found += [p for p in (self.dir / "refs").rglob("*") if p.is_file()]
        return {p.relative_to(self.dir).as_posix(): p.read_bytes() for p in found}

    def refused(self, message="m"):
        """Run `commit`, require that nothing moved, and return (code, stdout, stderr)."""
        before = self.state()
        code, out, err = self.tgit(self.root, "commit", "-m", message)
        assert b"Traceback" not in err
        assert self.state() == before
        return code, out, err

    def git_refuses(self, message="m", env=None):
        return self.git("commit", "-m", message, cwd=self.twin, env=env, check=False)


@pytest.fixture
def pair(git, tgit, scratch, tmp_path):
    folder = tmp_path / "twin"
    folder.mkdir()
    git("init", "-q", cwd=folder)
    ok(tgit(scratch, "init"))
    return Pair(git, tgit, scratch, folder)


def later(monkeypatch, seconds, zone="+0530"):
    env = {
        "GIT_AUTHOR_DATE": f"{seconds} {zone}",
        "GIT_COMMITTER_DATE": f"{seconds + 60} -0330",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return env


# --- the same commits as Git --------------------------------------------------


def test_add_then_commit_gives_gits_hash(git, tgit, scratch, tmp_path):
    """The milestone proof, end to end."""
    twin = tmp_path / "twin"
    twin.mkdir()
    git("init", "-q", cwd=twin)
    ok(tgit(scratch, "init"))
    for root in (scratch, twin):
        (root / "d").mkdir()
        (root / "a.txt").write_bytes(b"one\r\n")
        (root / "d" / "bin").write_bytes(bytes(range(256)))
    git("add", ".", cwd=twin)
    git("commit", "-m", "first", cwd=twin)
    ok(tgit(scratch, "add", "."))
    ok(tgit(scratch, "commit", "-m", "first"))
    assert ours(git, scratch, "rev-parse", "HEAD") == git("rev-parse", "HEAD", cwd=twin)
    ours(git, scratch, "fsck", "--strict")


def test_a_chain_of_three_commits_matches_git(pair, git, monkeypatch):
    pair.stage({"a": b"1", "d/e/f": b""})
    pair.commit("root")
    pair.stage({"a": b"2", "d/e/f": b""})
    pair.commit("second", env=later(monkeypatch, 1700000100))
    pair.stage({"a": b"2", "bin": b"\0\xff"})
    pair.commit("third", env=later(monkeypatch, 1700000200, "-1200"))
    ours(git, pair.root, "fsck", "--strict")
    assert (pair.dir / "HEAD").read_bytes() == b"ref: refs/heads/main\n"


def test_commit_from_a_subfolder_takes_the_whole_index(pair):
    pair.stage({"top": b"t", "sub/x": b"x"})
    pair.commit("from below", sub="sub")


def test_commit_on_a_detached_head_moves_only_head(pair, git):
    pair.stage({"a": b"1"})
    first = pair.commit("root")
    (pair.dir / "HEAD").write_bytes(first.encode() + b"\n")
    git("checkout", "-q", "--detach", cwd=pair.twin)
    pair.stage({"a": b"2"})
    second = pair.commit("loose")
    assert (pair.dir / "HEAD").read_bytes() == second.encode() + b"\n"
    assert (pair.dir / "refs" / "heads" / "main").read_bytes() == first.encode() + b"\n"


def test_commit_on_a_nested_unborn_branch(pair, git):
    (pair.dir / "HEAD").write_bytes(b"ref: refs/heads/topic/one\n")
    git("symbolic-ref", "HEAD", "refs/heads/topic/one", cwd=pair.twin)
    pair.stage({"a": b"1"})
    pair.commit("root")


def test_commit_may_empty_the_tree(pair):
    pair.stage({"a": b"1"})
    pair.commit("root")
    pair.stage({})
    pair.commit("remove everything")


MESSAGES = {
    "crlf-and-trailing-blanks": ("s \t\r\nsame paragraph\r\n\r\n\r\n\r\nbody  \r\n\r\n", None),
    "blank-ends-and-indent": ("\n\n  indented\n\tbody\n\n\n", "  indented\n\tbody\n"),
    "comment-lines-stay": ("# not a comment\n#2", "# not a comment\n#2\n"),
    "vtab-formfeed-nbsp-stay": ("a\v\nb\f\nc\xa0\nd\u2028e", "a\v\nb\f\nc\xa0\nd\u2028e\n"),
    "two-line-subject": ("é one\ntwo\n\nbody", "é one\ntwo\n\nbody\n"),
}


@pytest.mark.parametrize("message, cleaned", MESSAGES.values(), ids=MESSAGES.keys())
def test_commit_cleans_the_message_like_git(message, cleaned, pair, git):
    cleaned = cleaned or "s\nsame paragraph\n\nbody\n"
    pair.stage({"a": b"1"})
    git("commit", "-m", message, cwd=pair.twin)
    stored = git("cat-file", "commit", "HEAD", cwd=pair.twin)
    assert stored.split(b"\n\n", 1)[1] == cleaned.encode()  # the argument arrived intact
    git("update-ref", "-d", "HEAD", cwd=pair.twin)
    pair.commit(message)


def test_commit_tree_still_does_not_clean_the_message(pair, git):
    pair.stage({"a": b"1"})
    tree = git("write-tree", cwd=pair.twin).decode().strip()
    listing = git("ls-tree", tree, cwd=pair.twin)
    assert ours(git, pair.root, "mktree", input=listing).decode().strip() == tree
    message = "  s  \n\n\n\nbody  "
    expected = git("commit-tree", tree, "-m", message, cwd=pair.twin)
    assert ok(pair.tgit(pair.root, "commit-tree", tree, "-m", message)) == expected


# --- the summary under the first line -----------------------------------------

TEN = b"".join(b"%d\n" % i for i in range(10))


def one(files, insertions, deletions):
    """Git's stat line, written by hand to show that each case is what its name says."""
    text = f" {files} file{'s' if files > 1 else ''} changed"
    if insertions or not deletions:
        text += f", {insertions} insertion{'' if insertions == 1 else 's'}(+)"
    if deletions or not insertions:
        text += f", {deletions} deletion{'' if deletions == 1 else 's'}(-)"
    return text.encode() + b"\n"


# name: (files before, or None for a root commit; files after; stat line; mode lines)
SUMMARIES = {
    "one-insertion": ({"a": TEN}, {"a": TEN + b"new\n"}, one(1, 1, 0), []),
    "one-deletion": ({"a": TEN}, {"a": TEN[2:]}, one(1, 0, 1), []),
    "one-of-each": ({"a": b"x\n"}, {"a": b"y\n"}, one(1, 1, 1), []),
    "plural": ({"a": TEN, "b": TEN}, {"a": b"x\ny\n", "b": TEN}, one(1, 2, 10), []),
    "only-insertions-in-two": (
        {"a": b"1\n", "b": b"2\n"},
        {"a": b"1\nx\n", "b": b"2\ny\n"},
        one(2, 2, 0),
        [],
    ),
    "only-deletions-in-two": (
        {"a": b"1\nx\n", "b": b"2\ny\n"},
        {"a": b"1\n", "b": b"2\n"},
        one(2, 0, 2),
        [],
    ),
    "new-empty-file": (
        {"a": b"a\n"},
        {"a": b"a\n", "e": b""},
        one(1, 0, 0),
        [b" create mode 100644 e"],
    ),
    "deleted-empty-file": (
        {"a": b"a\n", "e": b""},
        {"a": b"a\n"},
        one(1, 0, 0),
        [b" delete mode 100644 e"],
    ),
    "binary-and-text-to-binary": (
        {"bin": b"\0a\n", "t": b"text\n"},
        {"bin": b"\0b\nc\n", "t": b"\0\n"},
        one(2, 0, 0),
        [],
    ),
    "binary-to-text": ({"t": b"\0\n"}, {"t": b"text\n"}, one(1, 0, 0), []),
    "only-the-final-newline": ({"a": b"a\nb"}, {"a": b"a\nb\n"}, one(1, 1, 1), []),
    "create-and-delete-in-path-order": (
        {"b": b"first\n", "d/y": b"second\n"},
        {"a": b"third\n", "c/x": b"fourth\n"},
        one(4, 2, 2),
        [
            b" create mode 100644 a",
            b" delete mode 100644 b",
            b" create mode 100644 c/x",
            b" delete mode 100644 d/y",
        ],
    ),
    "quoted-and-spaced-names": (
        {"k": b"k\n", "old \u00e9": b"was here\n"},
        {"k": b"k\n", "a b": b"spaced\n", "s p/\u65e5": b"quoted\n"},
        one(3, 2, 1),
        [
            b" create mode 100644 a b",
            b' delete mode 100644 "old \\303\\251"',
            b' create mode 100644 "s p/\\346\\227\\245"',
        ],
    ),
    "root-commit": (
        None,
        {"a": b"1\n2\n", "d/e": b"", "bin": b"\0"},
        one(3, 2, 0),
        [b" create mode 100644 a", b" create mode 100644 bin", b" create mode 100644 d/e"],
    ),
}


@pytest.mark.parametrize("before, after, stat, modes", SUMMARIES.values(), ids=SUMMARIES.keys())
def test_commit_prints_gits_summary(before, after, stat, modes, pair):
    if before is not None:
        pair.stage(before)
        pair.commit("before")
    pair.stage(after)
    pair.commit("after")
    assert pair.told.split(b"\n")[1:-1] == [stat[:-1], *modes]


@pytest.mark.parametrize("where", ["detached-head", "subfolder"])
def test_commit_prints_the_summary_on(where, pair, git):
    pair.stage({"a": b"1\n"})
    first = pair.commit("root")
    if where == "detached-head":
        (pair.dir / "HEAD").write_bytes(first.encode() + b"\n")
        git("checkout", "-q", "--detach", cwd=pair.twin)
    pair.stage({"a": b"2\n", "sub/n": b"n\n"})
    pair.commit("second", sub="sub" if where == "subfolder" else ".")
    assert pair.told.endswith(one(2, 2, 1) + b" create mode 100644 sub/n\n")


# name: (what differs between author and committer, whether Git prints ` Author:`)
IDENTITIES = {
    "name": ({"GIT_AUTHOR_NAME": "Bob"}, b" Author: Bob <ada@example.com>"),
    "email": ({"GIT_AUTHOR_EMAIL": "bob@x"}, b" Author: Ada <bob@x>"),
    "date-only": ({"GIT_AUTHOR_DATE": "1600000000 +0100"}, None),
}


@pytest.mark.parametrize("env, line", IDENTITIES.values(), ids=IDENTITIES.keys())
def test_commit_names_an_author_who_is_not_the_committer(env, line, pair, monkeypatch):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    pair.stage({"a": b"1\n"})
    pair.commit("root", env=env)
    lines = pair.told.split(b"\n")
    assert lines[1] == (line or one(1, 1, 0)[:-1])


def test_tgit_rule_a_renamed_file_is_shown_as_a_deletion_and_a_creation(pair, git):
    """Recorded exception (ADR-013): `git commit` always looks for renames; tgit has none."""
    pair.stage({"old": TEN})
    pair.commit("root")
    pair.stage({"new": TEN})
    told = git("commit", "-m", "move", cwd=pair.twin)
    assert b" rename old => new (100%)\n" in told
    args = ("show", "--root", "--format=", "--shortstat", "--summary", "--no-renames", "HEAD")
    block = git(*args, cwd=pair.twin)
    assert block == one(2, 10, 10) + b" create mode 100644 new\n delete mode 100644 old\n"
    out = ok(pair.tgit(pair.root, "commit", "-m", "move"))
    assert out == told.split(b"\n")[0] + b"\n" + block


# --- refusals -----------------------------------------------------------------


def test_commit_with_nothing_staged_in_a_new_repo_exits_1(pair):
    assert pair.git_refuses().returncode == 1
    code, out, err = pair.refused()
    assert (code, err) == (1, b"")
    assert out


def test_commit_of_an_unchanged_tree_exits_1(pair):
    pair.stage({"a": b"1"})
    pair.commit("root")
    assert pair.git_refuses("again").returncode == 1
    code, out, err = pair.refused("again")
    assert (code, err) == (1, b"")
    assert out


@pytest.mark.parametrize("message", ["", " \t\r\n\n  "], ids=["empty", "blank"])
def test_commit_with_an_empty_message_exits_1(message, pair):
    pair.stage({"a": b"1"})
    told = pair.git_refuses(message)
    assert (told.returncode, told.stdout, told.stderr) == (1, b"", ABORT)
    assert pair.refused(message) == (1, b"", ABORT)


def test_a_bad_identity_is_reported_before_the_unchanged_tree(pair, monkeypatch):
    pair.stage({"a": b"1"})
    pair.commit("root")
    assert pair.git_refuses(env={"GIT_AUTHOR_NAME": ""}).returncode == 128
    monkeypatch.setenv("GIT_AUTHOR_NAME", "")
    code, out, err = pair.refused()
    assert (code, out) == (128, b""), err
    assert err.startswith(b"fatal: ")


@pytest.mark.parametrize("lock", ["index.lock", "HEAD.lock", "refs/heads/main.lock"])
def test_commit_with_a_stale_lock_is_fatal_and_leaves_it(lock, pair):
    pair.stage({"a": b"1"})
    pair.commit("root")
    pair.stage({"a": b"2"})
    (pair.dir / lock).write_bytes(b"someone else")
    (pair.twin / ".git" / lock).write_bytes(b"someone else")
    assert pair.git_refuses().returncode == 128
    code, out, err = pair.refused()  # the snapshot also proves the lock survived
    assert (code, out) == (128, b""), err
    assert err.startswith(b"fatal: ")


def missing_blob(pair):
    """tgit rule: Git exits 1 here."""
    (pair.dir / "index").write_bytes(index_bytes({b"a": "1" * 40}))


def packed_refs(pair):
    """tgit rule."""
    (pair.dir / "packed-refs").write_bytes(b"")


def head_in_the_wrong_case(pair):
    """tgit rule. HEAD says MAIN, only `main` exists: tgit would make a root commit."""
    (pair.dir / "HEAD").write_bytes(b"ref: refs/heads/MAIN\n")


@pytest.mark.parametrize("damage", [missing_blob, packed_refs, head_in_the_wrong_case])
def test_commit_is_fatal_on(damage, pair):
    pair.stage({"a": b"1"})
    pair.commit("root")
    pair.stage({"a": b"2"})
    damage(pair)
    code, out, err = pair.refused()
    assert (code, out) == (128, b""), err
    assert err.startswith(b"fatal: ")


def test_commit_that_cannot_rename_the_branch_leaves_it_and_no_lock(pair, monkeypatch):
    pair.stage({"a": b"1"})
    pair.commit("root")
    pair.stage({"a": b"2"})
    real = os.replace

    def fail_on_main(source, target, *args, **kwargs):
        if os.path.basename(target) == "main":
            raise PermissionError("in use")
        return real(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "replace", fail_on_main)
    code, out, err = pair.refused()
    assert (code, out) == (128, b""), err
    assert err.startswith(b"fatal: ")


# --- several processes at once ------------------------------------------------


def run_together(folder, commands):
    """Start `python -m tgit ...` for every command before waiting for any of them."""
    processes = [
        subprocess.Popen(
            [sys.executable, "-m", "tgit", *command],
            cwd=folder,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for command in commands
    ]
    results = []
    for process in processes:
        out, err = process.communicate(timeout=60)
        assert b"Traceback" not in err, err
        results.append((process.returncode, out, err))
    return results


def test_concurrent_commits_lose_no_successful_commit(pair, git):
    succeeded = []
    for round_number in range(4):
        pair.stage({"a": b"%d" % round_number})
        messages = [f"r{round_number}p{n}" for n in range(6)]
        results = run_together(pair.root, [("commit", "-m", m) for m in messages])
        assert {code for code, _, _ in results} <= {0, 1, 128}, results
        winners = [m for m, (code, _, _) in zip(messages, results) if code == 0]
        assert winners, results
        succeeded += winners
    history = ours(git, pair.root, "log", "--format=%s").decode().split()
    assert sorted(history) == sorted(succeeded)
    assert not list(pair.dir.rglob("*.lock"))


def test_concurrent_adds_lose_no_successfully_added_file(pair, git):
    added = []
    for round_number in range(3):
        names = [f"f{round_number}-{n}" for n in range(6)]
        for name in names:
            (pair.root / name).write_bytes(name.encode())
        results = run_together(pair.root, [("add", name) for name in names])
        assert {code for code, _, _ in results} <= {0, 128}, results
        winners = [name for name, (code, _, _) in zip(names, results) if code == 0]
        assert winners, results
        added += winners
    listed = ours(git, pair.root, "ls-files").decode().split()
    assert listed == sorted(added)
    assert not list(pair.dir.rglob("*.lock"))


@pytest.mark.parametrize(
    "error, reason", [(KeyboardInterrupt(), b"interrupted"), (MemoryError(), b"MemoryError")]
)
def test_a_summary_that_stops_still_says_that_the_commit_exists(
    error, reason, tgit, scratch, monkeypatch
):
    """The branch has moved already; without its line the user would commit again."""

    def interrupted(*args):
        raise error

    ok(tgit(scratch, "init"))
    (scratch / "a").write_bytes(b"1\n")
    ok(tgit(scratch, "add", "a"))
    monkeypatch.setattr("tgit.cli.commit_summary", interrupted)
    code, out, err = tgit(scratch, "commit", "-m", "first")
    head = (scratch / ".tgit" / "refs" / "heads" / "main").read_bytes()
    assert out == b"[main (root-commit) %s] first\n" % head[:7]
    assert code == 0 and err == b"warning: committed, but the summary could not be made: %s\n" % reason
