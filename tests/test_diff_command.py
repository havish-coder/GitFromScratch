"""M3 piece 2: the `tgit diff` command, byte for byte against `git diff --no-renames`.

The same steps (write, add, commit, branch) run in tgit on `scratch` and in Git on a twin
with a real .git, so both hold the same commits and the same objects. Every text file pair
has exactly one shortest edit script, so Git and tgit must agree on every byte.
Tests marked "tgit rule" are places where Git can't be the oracle.
"""

import _winapi
import hashlib
import os
import random
import shutil
import stat
import subprocess
import sys

import pytest

from conftest import PINNED
from test_diff import count_minimal_scripts, lf_lines
from test_status import init_twin, put, set_disk
from tgit.cli import main
from tgit.objects import tree_content, write_object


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
        finally:
            monkeypatch.chdir(cwd.anchor)  # never keep a test folder in use
        out, err = capsysbinary.readouterr()
        return code or 0, out, err

    return run


def ok(result):
    code, out, err = result
    assert code == 0, err
    return out


def everything(root):
    """Every file and folder under `root`, .tgit and its objects included."""
    return {
        p.relative_to(root).as_posix(): None if p.is_dir() else p.read_bytes()
        for p in root.rglob("*")
    }


def blob_name(data):
    return hashlib.sha1(b"blob %d\0%s" % (len(data), data)).hexdigest()


class Pair:
    def __init__(self, git, tgit, scratch, twin):
        self.git, self.tgit, self.scratch, self.twin = git, tgit, scratch, twin
        twin.mkdir()
        ok(tgit(scratch, "init"))
        init_twin(git, twin)
        self.roots = (scratch, twin)

    def files(self, files):
        """Make the folder of both repos hold exactly `files`."""
        for root in self.roots:
            set_disk(root, files)

    def add(self):
        ok(self.tgit(self.scratch, "add", "."))
        self.git("add", "-A", "-f", cwd=self.twin)

    def both(self, *args):
        ok(self.tgit(self.scratch, *args))
        self.git(*args, cwd=self.twin)

    def commit(self, files, message="c"):
        self.files(files)
        self.add()
        self.both("commit", "-m", message)

    def head(self):
        return self.git("rev-parse", "HEAD", cwd=self.twin).decode().strip()

    def git_diff(self, *args, cwd=".", **kwargs):
        options = ("diff", "--no-renames", "--no-indent-heuristic")
        return self.git(*options, *args, "--", cwd=self.twin / cwd, **kwargs)

    def assert_tgit_prints(self, expected, *args, cwd="."):
        """tgit's `diff` prints `expected`, exits 0 and changes no file anywhere."""
        before = everything(self.scratch)
        code, out, err = self.tgit(self.scratch / cwd, "diff", *args)
        assert (code, err) == (0, b""), err
        assert out == expected
        assert everything(self.scratch) == before

    def same(self, *args, cwd="."):
        expected = self.git_diff(*args, cwd=cwd)
        self.assert_tgit_prints(expected, *args, cwd=cwd)
        return expected


@pytest.fixture
def pair(git, tgit, scratch, tmp_path):
    return Pair(git, tgit, scratch, tmp_path / "twin")


# --- the three forms, file kind by file kind ------------------------------------------

BIG = b"".join(b"  line %d\n" % i for i in range(1, 21))

# name: (old files, new files, bytes Git's output must hold, to show the case is real)
STATES = {
    "changed-new-deleted": (
        {"keep": b"k\n", "mod": BIG, "gone": b"one\ntwo\n", "d/e/deep": b"a\n"},
        {
            "keep": b"k\n",
            "mod": BIG.replace(b"line 3\n", b"LINE 3\n").replace(b"line 17\n", b"LINE 17\n"),
            "d/e/deep": b"b\n",
            "new": b"fresh\nlines\n",
        },
        [b"deleted file mode 100644\n", b"@@ -1,6 +1,6 @@\n"],
    ),
    "empty-files": (
        {"gone-empty": b"", "fills": b"", "drains": b"x\n"},
        {"new-empty": b"", "fills": b"x\n", "drains": b""},
        [b"deleted file mode 100644\nindex e69de29..0000000\n", b"@@ -0,0 +1 @@\n"],
    ),
    "binary": (
        {"bin": b"\0one", "bin-gone": b"\0two", "to-bin": b"text\n", "to-text": b"\0three"},
        {
            "bin": b"\0ONE",
            "to-bin": b"text\0\n",
            "to-text": b"plain\n",
            "bin-new": bytes(range(256)),
        },
        [b"Binary files a/bin and b/bin differ\n", b"Binary files a/bin-gone and /dev/null"],
    ),
    "only-the-final-newline": (
        {"lost": b"a\nb\n", "gained": b"a\nb", "keep": b"k"},
        {"lost": b"a\nb", "gained": b"a\nb\n", "keep": b"k", "new": b"n"},
        [b"\\ No newline at end of file\n"],
    ),
    "names-and-order": (
        {n: b"1\n" for n in ("x", "x-", "x.y", "x0", "a b", "é.txt", "s p/q", "日本/é f", "Z")},
        {
            **{n: b"2\n" for n in ("x-", "x.y", "a b", "é.txt", "s p/q", "日本/é f", "Z")},
            "x/n": b"3\n",
            "0 new": b"",
            "ü new": b"u\n",
        },
        [b"diff --git a/a b b/a b\n", b"--- a/a b\t\n", b'"a/\\303\\251.txt"'],
    ),
}


@pytest.mark.parametrize("state", STATES)
def test_diff_matches_git(state, pair):
    """The three forms in turn, as the same change moves from the folder to a commit."""
    old, new, markers = STATES[state]
    for name in old.keys() & new.keys():
        if b"\0" not in old[name] + new[name]:
            assert count_minimal_scripts(lf_lines(old[name]), lf_lines(new[name])) == 1, name
    pair.commit(old, "old")
    pair.both("branch", "before")
    pair.files(new)
    assert pair.same().startswith(b"diff --git ")  # new files are untracked: not shown
    pair.add()
    staged = pair.same("--staged")
    pair.both("commit", "-m", "new")
    committed = pair.same("before", "main")
    for marker in markers:
        assert marker in staged and marker in committed


def test_a_nul_makes_a_file_binary_only_in_its_first_8000_bytes(pair):
    old = {"in": b"x" * 7999 + b"\0\nend\n", "out": b"x" * 8000 + b"\0\nend\n"}
    pair.commit(old)
    pair.files({name: data.replace(b"end", b"END") for name, data in old.items()})
    expected = pair.same()
    assert b"Binary files a/in and b/in differ\n" in expected
    assert b"+++ b/out\n" in expected


# --- the folder, HEAD and where the command runs ---------------------------------------

def test_a_file_and_a_folder_trading_places_matches_git(pair):
    pair.commit({"a": b"was a file\n", "d/x": b"x\n", "d/e/y": b"y\n", "k": b"k\n"}, "old")
    pair.both("branch", "before")
    pair.files({"a/in": b"inside\n", "d": b"now a file\n", "k": b"k\n"})
    assert pair.same().count(b"deleted file mode") == 3  # the new paths are untracked
    pair.add()
    assert pair.same("--staged").count(b"new file mode") == 2
    pair.both("commit", "-m", "new")
    pair.same("before", "main")
    pair.same("main", "before")


def test_on_an_unborn_branch_staged_shows_every_file_as_new(pair):
    pair.files({"a": b"a\n", "d/b": b"", "bin": b"\0"})
    pair.add()
    pair.files({"a": b"changed\n", "d/b": b"", "untracked": b"u\n"})
    assert pair.same("--staged").count(b"new file mode 100644\n") == 3
    assert b"deleted file mode" in pair.same()


def test_diff_on_a_detached_head_matches_git(pair):
    pair.commit({"a": b"1\n"}, "one")
    first = pair.head()
    pair.commit({"a": b"2\n"}, "two")
    ok(pair.tgit(pair.scratch, "checkout", first))
    pair.git("checkout", "-q", first, cwd=pair.twin)
    for root in pair.roots:
        put(root, "a", b"3\n")
    assert b"-1\n+3\n" in pair.same()
    assert b"-2\n+1\n" in pair.same("main", "HEAD")
    pair.add()
    assert b"-1\n+3\n" in pair.same("--staged")


def test_diff_from_a_subfolder_covers_the_whole_tree_from_the_root(pair):
    pair.commit({"top": b"1\n", "d/e/low": b"1\n"}, "one")
    pair.commit({"top": b"2\n", "d/e/low": b"2\n"}, "two")
    pair.both("branch", "two")
    pair.files({"top": b"3\n", "d/e/low": b"3\n"})
    assert b"a/top" in pair.same(cwd="d/e")
    pair.add()
    assert b"a/d/e/low" in pair.same("--staged", cwd="d/e")
    pair.both("commit", "-m", "three")
    pair.same("two", "HEAD", cwd="d/e")


def test_commits_can_be_named_by_head_branch_and_hash(pair):
    pair.commit({"a": b"1\n"}, "one")
    first = pair.head()
    pair.both("branch", "topic/first")
    pair.commit({"a": b"2\n", "main": b"a file named like the branch\n"}, "two")
    second = pair.head()
    names = [
        ("topic/first", "main"),
        ("topic/first", "HEAD"),
        (first[:7], second[:7]),
        (first, "main"),
        (first[:4], "HEAD"),
    ]
    expected = pair.git_diff("topic/first", "main")
    assert expected
    for old, new in names:
        pair.assert_tgit_prints(expected, old, new)
    assert pair.same("HEAD", "topic/first")


def colliding_blobs():
    """Two small files whose blob names share 7 digits, found by trying "n0\\n", "n1\\n", ...
    until a prefix repeats (the birthday paradox: some 16,000 tries)."""
    seen, number = {}, 0
    while True:
        data = b"n%d\n" % number
        prefix = blob_name(data)[:7]
        if prefix in seen:
            return seen[prefix], data
        seen[prefix] = data
        number += 1


def test_a_short_hash_grows_until_no_other_stored_object_shares_it(pair):
    first, second = colliding_blobs()
    a, b = blob_name(first), blob_name(second)
    pair.commit({"f": first})
    pair.files({"f": second})
    # The new blob is only in the folder: it is compared with what is stored, `first`.
    assert b"index %s..%s 100644\n" % (a[:7].encode(), b[:8].encode()) in pair.same()
    pair.add()
    assert b"index %s..%s 100644\n" % (a[:8].encode(), b[:8].encode()) in pair.same("--staged")


# --- nothing to show, and writing nothing ----------------------------------------------


def test_without_differences_every_form_prints_nothing_and_exits_0(pair):
    pair.assert_tgit_prints(b"")  # a new repository
    pair.assert_tgit_prints(b"", "--staged")
    pair.commit({"a": b"a\n", "d/b": b""})
    for root in pair.roots:
        put(root, "a", b"a\n")  # a new time, the same content
        put(root, "untracked", b"u\n")
        put(root, "d/also", b"u\n")
    for args in ((), ("--staged",), ("HEAD", "main")):
        assert pair.same(*args) == b""


def test_tgit_rule_a_same_size_edit_with_the_old_time_restored_is_shown(pair):
    """The twin's file has a new time, so Git looks at it; tgit must not trust the time."""
    pair.commit({"a": b"one\n"})
    path = pair.scratch / "a"
    before = path.stat()
    path.write_bytes(b"two\n")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    put(pair.twin, "a", b"two\n")
    expected = pair.git_diff()
    assert b"-one\n+two\n" in expected
    pair.assert_tgit_prints(expected)


@pytest.mark.parametrize("name", ["index.lock", "SWITCHING"])
def test_diff_works_during_a_lock_or_an_unfinished_switch(name, pair):
    pair.commit({"a": b"1\n"}, "one")
    pair.both("branch", "one")
    pair.commit({"a": b"2\n"}, "two")
    pair.files({"a": b"3\n"})
    pair.add()
    pair.files({"a": b"4\n"})
    expected = [pair.git_diff(*args) for args in ((), ("--staged",), ("one", "main"))]
    (pair.scratch / ".tgit" / name).write_bytes(b"one\n")
    for args, patch in zip(((), ("--staged",), ("one", "main")), expected):
        assert patch
        pair.assert_tgit_prints(patch, *args)


# --- errors ----------------------------------------------------------------------------


def assert_refused(result):
    """`fatal:` and 128, or argparse's usage error and 2; nothing on stdout either way."""
    code, out, err = result
    assert out == b""
    assert b"Traceback" not in err
    if code == 2:
        assert b"usage: tgit" in err and b"invalid choice" not in err, err
    else:
        assert code == 128, err
        assert err.startswith(b"fatal: "), err


BAD_ARGUMENTS = [
    ["nope", "HEAD"],
    ["HEAD", "nope"],
    ["HEAD", "1" * 40],  # no such object
    ["HEAD", blob_name(b"2\n")],  # a blob is not a commit
    # tgit rules: Git takes these (a combined diff; the index against that commit).
    ["HEAD", "HEAD", "HEAD"],
    ["--staged", "HEAD"],
    ["--staged", "HEAD", "HEAD"],
]


def test_diff_refuses_unknown_names_and_wrong_numbers_of_commits(pair):
    pair.commit({"a": b"1\n"})
    pair.files({"a": b"2\n"})
    pair.add()
    before = everything(pair.scratch)
    for args in BAD_ARGUMENTS:
        try:
            assert_refused(pair.tgit(pair.scratch, "diff", *args))
        except AssertionError as error:
            raise AssertionError(f"diff {args}: {error}") from None
    assert everything(pair.scratch) == before


def test_diff_with_an_unknown_option_is_a_usage_error(pair):
    code, out, err = pair.tgit(pair.scratch, "diff", "--stat")
    assert (code, out) == (2, b""), err
    assert b"usage: tgit" in err and b"invalid choice" not in err, err


def test_tgit_rule_one_commit_is_fatal_with_a_hint(pair):
    """Git compares that commit with the folder; tgit leaves that form out (ADR-013)."""
    pair.commit({"a": b"1\n"})
    pair.files({"a": b"2\n"})
    code, out, err = pair.tgit(pair.scratch, "diff", "HEAD")
    assert (code, out) == (128, b""), err
    assert err.startswith(b"fatal: "), err
    assert b"--staged" in err or b"two commits" in err.lower(), err


def test_diff_of_head_on_an_unborn_branch_is_fatal(pair):
    assert pair.git_diff("HEAD", "HEAD", check=False).returncode == 128
    assert_refused(pair.tgit(pair.scratch, "diff", "HEAD", "HEAD"))


@pytest.mark.parametrize("form", ["unstaged", "staged"])
@pytest.mark.parametrize("damage", ["missing", "damaged"])
def test_a_bad_blob_in_the_third_file_is_fatal_with_no_half_patch(damage, form, pair):
    old = {"a": b"a\n", "b": b"b\n", "c": b"c\n"}
    pair.commit(old)
    pair.files({name: data.upper() for name, data in old.items()})
    args = ()
    if form == "staged":
        pair.add()
        args = ("--staged",)
    oid = blob_name(old["c"])
    for folder in (pair.scratch / ".tgit", pair.twin / ".git"):
        path = folder / "objects" / oid[:2] / oid[2:]
        os.chmod(path, stat.S_IWRITE)
        if damage == "missing":
            path.unlink()
        else:
            path.write_bytes(path.read_bytes()[:-5])
    assert pair.git_diff(*args, check=False).returncode != 0
    before = everything(pair.scratch)
    code, out, err = pair.tgit(pair.scratch, "diff", *args)
    assert (code, out) == (128, b""), err
    assert err.startswith(b"fatal: "), err
    assert b"Traceback" not in err
    assert everything(pair.scratch) == before


def test_diff_of_a_tree_that_calls_a_folder_a_file_is_fatal(pair):
    """The entry says "file", the hash names a tree: its bytes must not be shown as lines."""
    pair.commit({"a": b"1\n"})
    repo = pair.scratch / ".tgit"
    folder = write_object(repo, "tree", tree_content([]))
    bad = write_object(repo, "tree", tree_content([(b"100644", b"a", folder)]))
    commit = ok(pair.tgit(pair.scratch, "commit-tree", bad, "-m", "bad")).decode().strip()
    code, out, err = pair.tgit(pair.scratch, "diff", "main", commit)
    assert (code, out) == (128, b"") and b"is a tree, not a blob" in err, err


def test_tgit_rule_diff_of_a_folder_with_a_junction_is_fatal(pair, tmp_path):
    pair.commit({"a": b"1\n"})
    pair.files({"a": b"2\n"})
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x").write_bytes(b"precious\n")
    _winapi.CreateJunction(str(outside), str(pair.scratch / "link"))
    try:
        code, out, err = pair.tgit(pair.scratch, "diff")
        assert (code, out) == (128, b""), err
        assert err.startswith(b"fatal: "), err
        assert everything(outside) == {"x": b"precious\n"}
    finally:
        os.rmdir(pair.scratch / "link")  # removes the junction, never what it points to


def test_diff_outside_a_repository_is_fatal(tgit, scratch):
    code, out, err = tgit(scratch, "diff")
    assert (code, out) == (128, b""), err
    assert err.startswith(b"fatal: "), err


# --- random projects -------------------------------------------------------------------

NAMES = ["a", "b c", "é", "d/x", "d/y", "d/e/z", "n", "n.txt", "日本/f g", "p/q"]
LINES = [b"\n", b"}\n", b"def f():\n", b"  x = 1\r\n", b"\xff\n", b"a\rb\n", b"+++ b/x\n", b"-- \n"]


def random_text(rng, old=None):
    """A new file, or an edit of `old`: lines that repeat, and unique ones."""

    def line():
        return rng.choice(LINES) if rng.random() < 0.5 else b"v%d\n" % rng.randrange(10**9)

    if old is None:
        lines = [line() for _ in range(rng.choice([0, 1, 3, 15, 40]))]
    else:
        lines = lf_lines(old)
        if lines and not lines[-1].endswith(b"\n"):
            lines[-1] += b"\n"
        for _ in range(rng.randint(1, 4)):
            at = rng.randint(0, len(lines))
            lines[at : at + rng.randint(0, 3)] = [line() for _ in range(rng.randint(0, 3))]
    data = b"".join(lines)
    return data[:-1] if data and rng.random() < 0.2 else data


def random_project(rng, old=None):
    """{name: bytes}; with `old`, some files are kept, edited, dropped or added."""
    files = {}
    for name in NAMES:
        if old and name in old:
            roll = rng.random()
            if roll < 0.3:
                files[name] = old[name]
            elif roll < 0.8:
                files[name] = random_text(rng, old[name])
        elif rng.random() < (0.3 if old else 0.6):
            files[name] = random_text(rng)
    return files


def test_git_apply_of_tgits_patch_turns_the_old_files_into_the_new(git, tgit, scratch, tmp_path):
    ok(tgit(scratch, "init"))
    rng = random.Random(13)
    applied = 0

    def check(number, form, old, expected, *args):
        nonlocal applied
        patch = ok(tgit(scratch, "diff", *args))
        copy = tmp_path / f"copy{number}-{form}"
        copy.mkdir()
        set_disk(copy, old)
        if patch:
            (tmp_path / "p.patch").write_bytes(patch)
            git("apply", "--whitespace=nowarn", str(tmp_path / "p.patch"), cwd=copy)
            applied += 1
        found = {name: data for name, data in everything(copy).items() if data is not None}
        assert found == expected, (number, form)

    for number in range(6):
        old = random_project(rng)
        old["serial"] = b"%d\n" % number  # so there is always something to commit
        new = random_project(rng, old)
        new["serial"] = old["serial"]
        set_disk(scratch, old)
        ok(tgit(scratch, "add", "."))
        ok(tgit(scratch, "commit", "-m", f"old {number}"))
        ok(tgit(scratch, "branch", f"old{number}"))
        set_disk(scratch, new)
        tracked = {name: data for name, data in new.items() if name in old}
        check(number, "unstaged", old, tracked)  # untracked files are not shown
        ok(tgit(scratch, "add", "."))
        check(number, "staged", old, new, "--staged")
        tgit(scratch, "commit", "-m", f"new {number}")  # exit 1 if nothing changed
        check(number, "two-commits", old, new, f"old{number}", "main")
    assert applied >= 15


# --- a reader that stops early ---------------------------------------------------------


def test_diff_stops_quietly_when_the_reader_closes_the_pipe(pair):
    pair.commit({"big": b"".join(b"old %d %s\n" % (i, b"x" * 60) for i in range(5000))})
    put(pair.scratch, "big", b"".join(b"new %d %s\n" % (i, b"y" * 60) for i in range(5000)))
    process = subprocess.Popen(
        [sys.executable, "-m", "tgit", "diff"],
        cwd=pair.scratch,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert process.stdout.readline() == b"diff --git a/big b/big\n"
        process.stdout.close()
        err = process.stderr.read()
        code = process.wait(timeout=30)
    finally:
        process.kill()
        process.stderr.close()
    assert err == b""
    assert code != 0
